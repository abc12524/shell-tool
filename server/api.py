#!/usr/bin/env python3
"""Flask HTTP API：异步任务队列 + SSE 可续传 /chat/stream + 同步 /chat + /tasks + /health

任务模型：每次对话提交为 Task（queued → running → done/error/cancelled），由固定 worker
线程池拉起 dp.py 子进程执行；事件写入每任务有界 ring buffer（单调递增 event id），
SSE 连接只读 buffer，支持 Last-Event-ID 断线续传，客户端断开不影响任务继续执行。

协议（服务端只转发“变化的数据”，展示格式由客户端自行构建）：
  {"type":"start"}     会话开始
  {"type":"done"}      正常结束
  {"type":"error","error":"...","code":"..."}  出错（客户端应非零退出）
  其余为语义事件，字段与 core/events.py 一一对应，例如：
    {"type":"content","content":"..."}    正文增量
    {"type":"reasoning","content":"..."}  思考过程增量
    {"type":"tool_call","name":...,"arguments":...,"id":...}
    {"type":"tool_result","name":...,"id":...,"output":...,"truncated":...}
    {"type":"usage","model":...,"hit":...,"miss":...,"out":...,"total":...,"balance":...}
    {"type":"question"/"db"/"session"/"memory"/"tool_round"/"continuing"/"warning"/"log", ...}
  以 ':' 开头的行（如 ": heartbeat"）为注释/心跳，客户端忽略

子进程（DP_API_MODE=1）stdout 为一行一个 JSON 事件 {"t":<type>,...}；
本模块仅把 t 改名为 type 后原样转发，不理解具体格式。SSE 事件带 `id: <n>` 行，
JSON 中额外带 task_id 字段（向后兼容）。

注：Windows 上 select 仅支持 socket，不支持管道，故用线程 + 队列读取子进程
stdout；同时单独 drain stderr，避免双管道缓冲区打满造成死锁。
"""
import codecs
import json
import os
import queue
import secrets
import signal
import subprocess
import sys
import threading
import time
from collections import deque

from flask import Flask, request, jsonify, Response, stream_with_context

app = Flask(__name__)
# server/ 的上一级即项目根目录
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEEPSEEK_PATH = os.path.join(PROJECT_ROOT, "dp.py")
# 使用当前解释器（原先硬编码 ~/.venv/bin/python 是 Linux 路径）
PYTHON = sys.executable

# 以 `python server/api.py` 启动时 sys.path[0] 是 server/，需显式加入项目根，
# 才能复用 core.config（读取 .env 里的 API_ACCESS_KEY 等）
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)
try:
    from core import config as core_config
    from core import db as core_db
except Exception:  # 依赖缺失时退回只读 os.environ
    core_config = None
    core_db = None

def _env_int(name, default):
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return int(float(str(raw).strip()))
    except (TypeError, ValueError):
        return default


def _env_float(name, default):
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return float(str(raw).strip())
    except (TypeError, ValueError):
        return default


def _env_bool(name, default=True):
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


HEARTBEAT_INTERVAL = max(1.0, _env_float("SSE_HEARTBEAT_INTERVAL", 15.0))
SYNC_TIMEOUT = max(1.0, _env_float("CHAT_SYNC_TIMEOUT", 120.0))
# 异步任务队列配置（见 .env.example）
TASK_MAX_WORKERS = max(1, _env_int("TASK_MAX_WORKERS", 2))
TASK_MAX_QUEUE = max(1, _env_int("TASK_MAX_QUEUE", 16))
TASK_EVENT_BUFFER = max(10, _env_int("TASK_EVENT_BUFFER", 2000))
TASK_TTL_SECONDS = max(1.0, _env_float("TASK_TTL_SECONDS", 1800.0))
TASK_MAX_RETAINED = max(1, _env_int("TASK_MAX_RETAINED", 100))
TASK_CONTINUE_ON_DISCONNECT = _env_bool("TASK_CONTINUE_ON_DISCONNECT", True)

# 请求体 "args" 允许透传给 dp.py 的选项：白名单 -> 取值个数。
# 不放 -u（git 更新）、-U（更新技能）、-I / -D / -S（装 / 卸 / 改技能）、-k（覆盖 .env 里的 key）：
# HTTP 层不该成为任意 CLI 的入口，否则拿到 8000 端口就能删技能、装任意代码。
_ALLOWED_ARGS = {"-n": 0, "-s": 1, "-m": 1}


def _sanitize_args(raw):
    """校验透传参数，非法则抛 ValueError（由路由转 400）。"""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("args 必须是字符串数组")
    out, i = [], 0
    while i < len(raw):
        flag = raw[i]
        if not isinstance(flag, str) or flag not in _ALLOWED_ARGS:
            raise ValueError(f"args 含不允许的参数：{flag!r}")
        n = _ALLOWED_ARGS[flag]
        if n:
            if i + n >= len(raw):
                raise ValueError(f"参数 {flag} 缺少取值")
            value = raw[i + 1]
            if not isinstance(value, str) or not value.strip() or value.startswith("-"):
                raise ValueError(f"参数 {flag} 的取值非法")
            out += [flag, value.strip()]
            i += n + 1
        else:
            out.append(flag)
            i += 1
    return out


def build_args(data):
    """根据请求参数构建传给 dp.py 的命令行参数（透传部分按白名单校验）"""
    args = []
    if data.get("new"):
        args.append("-n")
    if data.get("key"):
        args += ["-k", str(data["key"])]
    if data.get("model"):
        args += ["-m", str(data["model"])]
    args += _sanitize_args(data.get("args"))
    return args


def _access_key():
    """服务端访问验证码；未配置时为空串（不校验，保持旧用法）。"""
    key = (os.environ.get("API_ACCESS_KEY") or "").strip()
    if key:
        return key
    return (getattr(core_config, "API_ACCESS_KEY", "") or "").strip() if core_config else ""


def _deny_if_unauthorized():
    """校验 Authorization: Bearer <API_ACCESS_KEY>；不通过返回 401 响应，通过返回 None。"""
    key = _access_key()
    if not key:
        return None
    got = (request.headers.get("Authorization") or "").strip()
    if got.lower().startswith("bearer "):
        got = got[7:].strip()
    if secrets.compare_digest(got, key):
        return None
    return jsonify({"status": "error", "error": "缺少或错误的访问验证码",
                    "code": "access_code_required"}), 401


def build_env(data):
    """构造子进程环境变量。

    除统一的 UTF-8 / API 模式外，还透传通道上下文：
      tips    → USER_TIPS           让模型知道「这条消息来自 QQ，须用 qq_reply 回复」
      openid  → QQ_CURRENT_OPENID   qq_reply 据此决定接收人（不接受参数指定，防越权）

    注意 core/config.py 的 load_dotenv 默认 override=False，所以这里的值优先级
    高于 .env 里的同名项，CLI 场景（不传 tips）则完全不受影响。
    """
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    # Windows 管道默认 locale(GBK) 编码会使 Rich 中文/边框乱码，统一 UTF-8
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    # 告知子进程：stdout 会被当作模型正文转发，诊断输出请走 stderr
    env["DP_API_MODE"] = "1"
    tips = data.get("tips")
    if tips:
        env["USER_TIPS"] = str(tips)
    openid = data.get("openid")
    if openid:
        env["QQ_CURRENT_OPENID"] = str(openid)
    return env


def _sse(event_type, event_id=None, **fields):
    """构造一个 SSE 事件块；event_id 非空时带 `id: <n>` 行。"""
    payload = {"type": event_type}
    payload.update(fields)
    return _format_sse(event_id, payload)


def _format_sse(event_id, payload):
    """SSE 事件块：可选 `id: <n>` + 单行 `data: <json>` + 空行。"""
    data = "data: %s\n\n" % json.dumps(payload, ensure_ascii=False)
    if event_id is None:
        return data
    return "id: %s\n%s" % (event_id, data)


def _child_line_to_event(line):
    """子进程一行 stdout -> 语义事件 dict（{"type": ...}）。

    子进程在 API 模式下输出 {"t":<type>, ...}；这里只把 t 改名为 type 原样透传。
    非 JSON 行兜底为 log 事件。
    """
    try:
        evt = json.loads(line)
    except (ValueError, TypeError):
        return {"type": "log", "text": line}
    if not isinstance(evt, dict) or "t" not in evt:
        return {"type": "log", "text": line}
    payload = {"type": evt["t"]}
    for k, v in evt.items():
        if k != "t":
            payload[k] = v
    return payload


def _child_event_to_sse(line):
    """子进程一行 -> SSE 事件块（无 event id 的兼容旧辅助函数）。"""
    payload = _child_line_to_event(line)
    event_type = payload.pop("type")
    return _sse(event_type, **payload)


def _child_stdout_to_text(raw):
    """把子进程语义事件 stdout 还原成纯文本（供同步 /chat 接口）"""
    parts = []
    for line in raw.splitlines():
        try:
            evt = json.loads(line)
        except (ValueError, TypeError):
            parts.append(line)
            continue
        if not isinstance(evt, dict) or "t" not in evt:
            parts.append(line)
        elif evt["t"] in ("content", "reasoning"):
            parts.append(evt.get("content", ""))
        elif evt["t"] == "log":
            parts.append(evt.get("text", ""))
    return "".join(parts)


# ===== 中途插话（对齐 go-shell 的 /interject 契约）=====
# 一轮正在跑时用户又想补一句：不杀、不排队，写进那一轮子进程的 stdin，等它走到
# 工具边界（core/llm.py 里整批 tool 结果落库之后）才落地。落点约束详见 core/interject.py。
#
#   {"status":"injected"} 已写进上下文并落库，客户端不必再发新消息
#   {"status":"timeout"}  这一轮还没走到工具边界（多卡在一条长命令上），按新消息重发
#   {"status":"expired"}  这一轮已经结束，同上
#   {"status":"idle"}     当前没有正在跑的轮次，直接发新消息即可
_INTERJECT_GRACE = float(os.environ.get("INTERJECT_GRACE") or 20)
_TURNS = {}                 # turn_id -> _Turn
_TURN_ORDER = []            # 注册顺序，最后一个即默认插话目标
_TURN_LOCK = threading.Lock()
_TURN_SEQ = 0
_INJ_SEQ = 0


class _Turn:
    """一个正在跑的轮次：唯一作用是持有子进程 stdin 和「等回执」的槽位。"""

    def __init__(self, process, session="", turn_id=None, task_id=""):
        global _TURN_SEQ
        if turn_id is None:
            _TURN_SEQ += 1
            turn_id = "t%d" % _TURN_SEQ
        self.id = turn_id
        self.task_id = task_id or ""
        self.proc = process
        self.session = session or ""
        self.lock = threading.Lock()
        self.stdin_lock = threading.Lock()
        self.waiters = {}       # id -> [threading.Event, status]
        self.ended = False

    def add_waiter(self, item_id):
        ev = threading.Event()
        with self.lock:
            if self.ended:
                return ev, None
            self.waiters[item_id] = [ev, None]
        return ev, self.waiters[item_id]

    def done(self, item_id, status):
        """回执到账 / 轮次结束：唤醒等待方。status 已写过则不覆盖。"""
        with self.lock:
            slot = self.waiters.pop(item_id, None)
        if slot and slot[1] is None:
            slot[1] = status
            slot[0].set()

    def end(self):
        with self.lock:
            self.ended = True
            slots = list(self.waiters.items())
            self.waiters.clear()
        for _item_id, slot in slots:
            if slot[1] is None:
                slot[1] = "expired"
                slot[0].set()


def _register_turn(process, session="", turn_id=None, task_id=""):
    turn = _Turn(process, session, turn_id, task_id)
    with _TURN_LOCK:
        _TURNS[turn.id] = turn
        _TURN_ORDER.append(turn.id)
    return turn


def _next_turn_id():
    """先取号再 Popen：DP_TURN_ID 必须在环境变量里带进子进程。"""
    global _TURN_SEQ
    with _TURN_LOCK:
        _TURN_SEQ += 1
        return "t%d" % _TURN_SEQ


def _unregister_turn(turn):
    if turn is None:
        return
    turn.end()
    with _TURN_LOCK:
        _TURNS.pop(turn.id, None)
        if turn.id in _TURN_ORDER:
            _TURN_ORDER.remove(turn.id)


def _pick_turn(turn_id="", session="", task_id=""):
    """按 turn_id / task_id / session 选目标；都没给就用最近开始的那一轮。"""
    with _TURN_LOCK:
        if turn_id:
            return _TURNS.get(str(turn_id))
        if task_id:
            for tid in reversed(_TURN_ORDER):
                t = _TURNS.get(tid)
                if t and t.task_id == str(task_id):
                    return t
            return None
        if session:
            for tid in reversed(_TURN_ORDER):
                t = _TURNS.get(tid)
                if t and t.session == session:
                    return t
            return None
        for tid in reversed(_TURN_ORDER):
            t = _TURNS.get(tid)
            if t:
                return t
    return None


def _take_ack(line, turn):
    """拦下子进程的 inject_ack 事件（通道私有，不转发给 SSE 客户端）。"""
    try:
        evt = json.loads(line)
    except (ValueError, TypeError):
        return False
    if not isinstance(evt, dict) or evt.get("t") != "inject_ack":
        return False
    turn.done(str(evt.get("id") or ""), "injected")
    return True


@app.route("/interject", methods=["POST"])
def interject_route():
    deny = _deny_if_unauthorized()
    if deny:
        return deny

    data = request.get_json(silent=True) or {}
    text = str(data.get("text") or "").strip()
    if not text:
        return jsonify({"status": "error", "error": "text 不能为空", "code": "bad_request"}), 400

    turn = _pick_turn(data.get("turn_id"), data.get("session"), data.get("task_id"))
    if turn is None:
        return jsonify({"status": "idle", "code": "no_active_turn",
                        "error": "当前没有正在运行的对话轮次，请直接发新消息"}), 409

    global _INJ_SEQ
    with _TURN_LOCK:
        _INJ_SEQ += 1
        seq = _INJ_SEQ
    item_id = str(data.get("id") or "").strip() or "inj%d" % seq
    with turn.lock:
        if not turn.ended and item_id in turn.waiters:
            return jsonify({"status": "error", "error": "插话 id 重复，请换一个 id",
                            "code": "duplicate_id", "id": item_id,
                            "turn_id": turn.id}), 409
    ev, slot = turn.add_waiter(item_id)
    if slot is None:
        return jsonify({"status": "expired", "id": item_id, "turn_id": turn.id}), 200

    line = json.dumps({"t": "inject", "id": item_id, "text": text}, ensure_ascii=False) + "\n"
    try:
        with turn.stdin_lock:
            turn.proc.stdin.write(line.encode("utf-8"))
            turn.proc.stdin.flush()
    except Exception as e:  # 子进程已退出 / 管道已关
        turn.done(item_id, "expired")
        return jsonify({"status": "expired", "id": item_id, "turn_id": turn.id,
                        "error": "写不进子进程 stdin：%s" % e}), 200

    try:
        grace = float(data.get("wait") or _INTERJECT_GRACE)
    except (TypeError, ValueError):
        grace = _INTERJECT_GRACE
    ev.wait(max(0.0, grace))
    status = slot[1] or "timeout"
    if status != "injected":
        turn.done(item_id, status)   # 清掉槽位，防泄漏
        status = slot[1] or "timeout"
    return jsonify({"status": status, "id": item_id, "turn_id": turn.id}), 200


@app.route("/interject/status", methods=["GET"])
def interject_status():
    deny = _deny_if_unauthorized()
    if deny:
        return deny
    turn = _pick_turn(
        request.args.get("turn_id", ""),
        request.args.get("session", ""),
        request.args.get("task_id", ""),
    )
    return jsonify({
        "access_required": bool(_access_key()),
        "grace": _INTERJECT_GRACE,
        "turn_id": turn.id if turn else "",
        "task_id": turn.task_id if turn else "",
        "session": turn.session if turn else "",
    })


# ===== 子进程台账（供 PID 1 兜底回收避让）=====
# 本进程 Popen 出来的子进程 pid。作为 1 号进程时的兜底回收必须跳过它们：
# 一旦被 waitpid(-1) 抢走，Popen.wait() 会拿到 ECHILD，CPython 按 returncode=0
# 处理，于是子进程 traceback 退出却被当成正常结束。
_CHILD_PIDS = set()
_CHILD_PIDS_LOCK = threading.Lock()
# 兜底回收实际收走的退出码：万一抢在登记之前收走了自家子进程，用它还原真实码。
_REAPED_STATUS = {}


def _track_child(process):
    with _CHILD_PIDS_LOCK:
        _REAPED_STATUS.pop(process.pid, None)  # 清掉 pid 复用时可能残留的旧状态
        _CHILD_PIDS.add(process.pid)


def _untrack_child(process):
    with _CHILD_PIDS_LOCK:
        _CHILD_PIDS.discard(process.pid)


def _reaped_rc(process):
    """子进程真实退出码：被兜底回收抢先收走时用记录的状态还原。"""
    with _CHILD_PIDS_LOCK:
        stolen = _REAPED_STATUS.pop(process.pid, None)
    return process.returncode if stolen is None else stolen


def _reap(process):
    """杀掉子进程（含子孙）并回收，杜绝僵尸/孤儿（客户端断开或异常时调用）。

    Windows 没有进程组信号——os.getpgid / os.killpg / os.WNOHANG / signal.SIGKILL
    在 Windows 上都不存在（调用即 AttributeError），改用 taskkill /F /T 按父子链
    杀整棵树；POSIX 则杀子进程所在的整个进程组。
    """
    if os.name == 'nt':
        try:
            subprocess.run(
                ['taskkill', '/F', '/T', '/PID', str(process.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
        except Exception:
            pass
        try:
            process.kill()
        except Exception:
            pass
        try:
            process.wait(timeout=5)
        except Exception:
            pass
    else:
        try:
            pgid = os.getpgid(process.pid)
        except (ProcessLookupError, OSError):
            pgid = None
        if pgid is not None:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, OSError):
                pass
            else:
                deadline = time.time() + 5
                while time.time() < deadline:
                    try:
                        pid, _ = os.waitpid(-pgid, os.WNOHANG)
                    except ChildProcessError:
                        break
                    if pid == 0:
                        time.sleep(0.05)
                        continue
                    break
        try:
            process.wait(timeout=2)
        except Exception:
            pass
    for stream in (process.stdout, process.stderr):
        try:
            stream.close()
        except Exception:
            pass
    _untrack_child(process)


# ===== 异步任务 / 回合队列 + SSE 可续传 =====
TERMINAL_STATUSES = ("done", "error", "cancelled")


class TaskQueueFull(Exception):
    """任务队列已满（并发上限 + 排队上限）。"""


class Task:
    """一个 HTTP 对话任务/回合：生命周期 queued → running → done/error/cancelled。

    - 事件写入有界 ring buffer（deque maxlen），每条事件带单调递增 id；
    - SSE 连接只读取 buffer，与子进程执行解耦，断开后可凭 Last-Event-ID 续传；
    - 完成后保留 TASK_TTL_SECONDS，按 TASK_MAX_RETAINED 上限淘汰。
    """

    def __init__(self, task_id, data=None, args=None, question="", session="",
                 capture_text=False, max_events=None):
        self.id = task_id
        self.data = dict(data or {})
        self.args = list(args or [])
        self.question = question or ""
        self.session = session or ""
        self.capture_text = bool(capture_text)
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        max_events = int(max_events if max_events is not None else TASK_EVENT_BUFFER)
        self.events = deque(maxlen=max(1, max_events))
        self.next_event_id = 1
        self.last_event_id = 0
        self.status = "queued"
        self.created_at = time.time()
        self.started_at = None
        self.finished_at = None
        self.error = None
        self.cancel_requested = False
        self.process = None
        self.process_terminated = False
        self.turn = None
        self.text_parts = []
        self.stderr_parts = []
        self._stderr_len = 0
        with self.cond:
            self._emit_locked(payload={"type": "start"})

    def _emit_locked(self, event_type=None, payload=None, fields=None):
        if event_type is not None:
            ev = {"type": event_type}
            if payload:
                ev.update(payload)
        else:
            ev = dict(payload or {})
        if fields:
            ev.update(fields)
        ev["task_id"] = self.id
        eid = self.next_event_id
        self.next_event_id += 1
        self.events.append({"id": eid, "event": ev})
        self.last_event_id = eid
        if self.capture_text:
            etype = ev.get("type")
            if etype in ("content", "reasoning"):
                self.text_parts.append(ev.get("content") or "")
            elif etype == "log":
                self.text_parts.append(ev.get("text") or "")
        self.cond.notify_all()
        return eid

    def emit(self, event_type=None, payload=None, **fields):
        with self.cond:
            if self.status in TERMINAL_STATUSES:
                return None
            return self._emit_locked(event_type, payload, fields)

    def add_stderr(self, text):
        if not text:
            return
        with self.cond:
            self.stderr_parts.append(text)
            self._stderr_len += len(text)
            # 有界保留尾部，避免异常进程疯狂输出撑爆内存
            while self._stderr_len > 200000 and len(self.stderr_parts) > 1:
                dropped = self.stderr_parts.pop(0)
                self._stderr_len -= len(dropped)

    def stderr_text(self):
        with self.cond:
            return "".join(self.stderr_parts)

    def mark_running(self):
        with self.cond:
            if self.status in TERMINAL_STATUSES or self.cancel_requested:
                return False
            self.status = "running"
            self.started_at = time.time()
            self.cond.notify_all()
            return True

    def finish(self, status, event_type=None, payload=None, error=None):
        with self.cond:
            if self.status in TERMINAL_STATUSES:
                return False
            self.status = status
            self.finished_at = time.time()
            if error is not None:
                self.error = error
            if event_type is not None:
                self._emit_locked(event_type, payload)
            else:
                self.cond.notify_all()
            return True

    def is_terminal(self):
        with self.cond:
            return self.status in TERMINAL_STATUSES

    def info(self):
        with self.cond:
            first_id = self.events[0]["id"] if self.events else 0
            return {
                "task_id": self.id,
                "status": self.status,
                "session": self.session,
                "created_at": self.created_at,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "last_event_id": self.last_event_id,
                "first_event_id": first_id,
                "event_count": len(self.events),
                "error": self.error,
            }


class TaskManager:
    """有界任务队列 + 固定 worker 线程池（子进程隔离保留）。"""

    def __init__(self, max_workers=None, max_queue=None, event_buffer=None,
                 ttl_seconds=None, max_retained=None, continue_on_disconnect=None):
        self.max_workers = max(1, int(
            max_workers if max_workers is not None else TASK_MAX_WORKERS))
        self.max_queue = max(1, int(
            max_queue if max_queue is not None else TASK_MAX_QUEUE))
        self.event_buffer = max(10, int(
            event_buffer if event_buffer is not None else TASK_EVENT_BUFFER))
        self.ttl_seconds = max(1.0, float(
            ttl_seconds if ttl_seconds is not None else TASK_TTL_SECONDS))
        self.max_retained = max(1, int(
            max_retained if max_retained is not None else TASK_MAX_RETAINED))
        if continue_on_disconnect is None:
            continue_on_disconnect = TASK_CONTINUE_ON_DISCONNECT
        self.continue_on_disconnect = bool(continue_on_disconnect)
        self.lock = threading.RLock()
        self.tasks = {}
        self.order = deque()
        self.queue = queue.Queue(maxsize=self.max_queue)
        self._seq = 0
        self._stop = threading.Event()
        self._workers = []
        for i in range(self.max_workers):
            t = threading.Thread(target=self._worker_loop,
                                 name="api-task-worker-%d" % i, daemon=True)
            t.start()
            self._workers.append(t)

    def _evict_locked(self):
        now = time.time()
        # 过期完成项
        for tid in list(self.order):
            task = self.tasks.get(tid)
            if task is None:
                try:
                    self.order.remove(tid)
                except ValueError:
                    pass
                continue
            with task.cond:
                terminal = task.status in TERMINAL_STATUSES
                finished_at = task.finished_at
            if terminal and finished_at and now - finished_at > self.ttl_seconds:
                self.tasks.pop(tid, None)
                try:
                    self.order.remove(tid)
                except ValueError:
                    pass
        # 保留上限：优先淘汰最老的已结束任务
        while len(self.tasks) >= self.max_retained:
            victim = None
            for tid in self.order:
                task = self.tasks.get(tid)
                if task is None:
                    victim = tid
                    break
                if task.is_terminal():
                    victim = tid
                    break
            if victim is None:
                break
            self.tasks.pop(victim, None)
            try:
                self.order.remove(victim)
            except ValueError:
                pass

    def submit(self, data, args, question="", capture_text=False):
        with self.lock:
            self._evict_locked()
            if self.queue.qsize() >= self.max_queue:
                raise TaskQueueFull("任务队列已满，请稍后重试")
            self._seq += 1
            task_id = "task-%d" % self._seq
            task = Task(
                task_id, data=data, args=args, question=question,
                session=str((data or {}).get("session") or ""),
                capture_text=capture_text, max_events=self.event_buffer)
            self.tasks[task_id] = task
            self.order.append(task_id)
            try:
                self.queue.put_nowait(task)
            except queue.Full:
                self.tasks.pop(task_id, None)
                try:
                    self.order.remove(task_id)
                except ValueError:
                    pass
                raise TaskQueueFull("任务队列已满，请稍后重试")
            return task

    def get_task(self, task_id, cleanup=False):
        with self.lock:
            if cleanup:
                self._evict_locked()
            return self.tasks.get(str(task_id or ""))

    def list_tasks(self):
        with self.lock:
            self._evict_locked()
            items = []
            for tid in self.order:
                task = self.tasks.get(tid)
                if task is not None:
                    items.append(task.info())
            return items

    def cancel(self, task_id):
        task = self.get_task(task_id)
        if task is None:
            return None
        proc = None
        finalize = False
        with task.cond:
            if task.status in TERMINAL_STATUSES:
                return task
            task.cancel_requested = True
            if task.status == "queued":
                finalize = True
            else:
                proc = task.process
                finalize = True
        if proc is not None:
            _terminate_task_process(task)
        if finalize:
            task.finish(
                "cancelled", "error",
                {"type": "error", "error": "任务已取消", "code": "cancelled"},
                error="任务已取消")
        return task

    def shutdown(self):
        self._stop.set()
        for _ in self._workers:
            try:
                self.queue.put_nowait(None)
            except queue.Full:
                pass

    def _worker_loop(self):
        while not self._stop.is_set():
            try:
                task = self.queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if task is None:
                try:
                    self.queue.task_done()
                except ValueError:
                    pass
                return
            try:
                self._run_task(task)
            except Exception as e:
                task.finish("error", "error",
                            {"type": "error", "error": "任务执行异常：%s" % e,
                             "code": "internal"}, error=str(e))
            finally:
                try:
                    self.queue.task_done()
                except ValueError:
                    pass

    def _run_task(self, task):
        if not task.mark_running():
            if task.status == "queued":   # 已被取消但尚未收尾
                task.finish("cancelled", "error",
                            {"type": "error", "error": "任务已取消",
                             "code": "cancelled"}, error="任务已取消")
            return
        data = task.data
        env = build_env(data)
        turn_id = _next_turn_id()
        env["DP_INTERJECT"] = "1"
        env["DP_TURN_ID"] = turn_id
        cmd = [PYTHON, DEEPSEEK_PATH] + list(task.args) + (
            [task.question] if task.question else [])
        popen_kwargs = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "cwd": os.path.dirname(DEEPSEEK_PATH),
            "env": env,
            "bufsize": 0,
        }
        if os.name != "nt":
            popen_kwargs["start_new_session"] = True
        try:
            process = subprocess.Popen(cmd, **popen_kwargs)
        except Exception as e:
            task.finish("error", "error",
                        {"type": "error", "error": str(e), "code": "internal"},
                        error=str(e))
            return
        _track_child(process)
        with task.cond:
            task.process = process
            cancelled = task.cancel_requested
        turn = _register_turn(process, task.session, turn_id, task.id)
        with task.cond:
            task.turn = turn
        if cancelled:
            _terminate_task_process(task)
            _unregister_turn(turn)
            try:
                if process.stdin:
                    process.stdin.close()
            except Exception:
                pass
            task.finish("cancelled", "error",
                        {"type": "error", "error": "任务已取消",
                         "code": "cancelled"}, error="任务已取消")
            return

        def pump_stderr():
            try:
                fd = process.stderr.fileno()
                dec = codecs.getincrementaldecoder("utf-8")("replace")
                while True:
                    chunk = os.read(fd, 4096)
                    if not chunk:
                        break
                    text = dec.decode(chunk)
                    if text:
                        task.add_stderr(text)
                tail = dec.decode(b"", final=True)
                if tail:
                    task.add_stderr(tail)
            except Exception:
                pass
            try:
                process.stderr.close()
            except Exception:
                pass

        t_err = threading.Thread(target=pump_stderr, daemon=True)
        t_err.start()
        try:
            fd = process.stdout.fileno()
            dec = codecs.getincrementaldecoder("utf-8")("replace")
            buf = ""
            try:
                while True:
                    chunk = os.read(fd, 4096)
                    if not chunk:
                        break
                    text = dec.decode(chunk)
                    if not text:
                        continue
                    buf += text
                    while "\n" in buf:
                        line, buf = buf.split("\n", 1)
                        if _take_ack(line, turn):
                            continue
                        _handle_child_line(task, turn, line)
                rest = dec.decode(b"", final=True)
                buf += rest
                if buf:
                    if not _take_ack(buf, turn):
                        _handle_child_line(task, turn, buf)
            except Exception:
                pass
            finally:
                try:
                    process.stdout.close()
                except Exception:
                    pass

            t_err.join(timeout=2)
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            rc = _reaped_rc(process)
            err_text = task.stderr_text().strip()
            with task.cond:
                cancelled = task.cancel_requested
            if cancelled:
                task.finish("cancelled", "error",
                            {"type": "error", "error": "任务已取消",
                             "code": "cancelled"}, error="任务已取消")
            elif rc and rc != 0:
                err = err_text or ("进程退出码 %s" % rc)
                task.finish("error", "error",
                            {"type": "error", "error": err,
                             "code": "process_error"}, error=err)
            else:
                task.finish("done", "done", {})
        finally:
            _unregister_turn(turn)
            try:
                if process.stdin:
                    process.stdin.close()
            except Exception:
                pass
            _terminate_task_process(task)


def _handle_child_line(task, turn, line):
    """处理子进程一行输出：还原语义事件、更新真实 session、写入任务 buffer。"""
    evt = _child_line_to_event(line)
    if evt.get("type") == "session" and evt.get("id"):
        sid = str(evt["id"])
        with task.cond:
            task.session = sid
            if turn is not None:
                turn.session = sid
    task.emit(payload=evt)


def _terminate_task_process(task):
    with task.cond:
        proc = task.process
        if proc is None or task.process_terminated:
            return
        task.process_terminated = True
    try:
        _reap(proc)
    except Exception:
        pass


TASK_MANAGER = TaskManager()


def _parse_last_event_id(data=None):
    """取续传游标：HTTP 头 Last-Event-ID 优先于查询参数/请求体，非法按 0。"""
    raw = request.headers.get("Last-Event-ID")
    if raw is None or not str(raw).strip():
        raw = request.args.get("last_event_id")
    if (raw is None or not str(raw).strip()) and isinstance(data, dict):
        raw = data.get("last_event_id")
    if raw is None or not str(raw).strip():
        return 0
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return 0
    return value if value > 0 else 0


def _task_sse_generator(task, last_event_id=0):
    """从 task ring buffer 读取事件生成 SSE；支持 Last-Event-ID 重放后实时推送。"""
    cursor = max(0, int(last_event_id or 0))
    sent_gap_warning = False
    try:
        while True:
            heartbeat = False
            gap = False
            pending = []
            with task.cond:
                first_id = task.events[0]["id"] if task.events else 0
                if (not sent_gap_warning and task.events
                        and first_id > cursor + 1):
                    gap = True
                else:
                    pending = [(e["id"], dict(e["event"]))
                               for e in task.events if e["id"] > cursor]
                    if not pending:
                        if task.status in TERMINAL_STATUSES:
                            break
                        notified = task.cond.wait(timeout=HEARTBEAT_INTERVAL)
                        pending = [(e["id"], dict(e["event"]))
                                   for e in task.events if e["id"] > cursor]
                        if not pending:
                            if task.status in TERMINAL_STATUSES:
                                break
                            if notified:
                                continue
                            heartbeat = True
            if gap:
                sent_gap_warning = True
                warn = {
                    "type": "warning",
                    "message": "部分早期事件已因缓冲区上限被丢弃，无法重放",
                    "code": "events_missed",
                    "task_id": task.id,
                }
                yield "data: %s\n\n" % json.dumps(warn, ensure_ascii=False)
                continue
            if heartbeat:
                yield ": heartbeat\n\n"
                continue
            for eid, payload in pending:
                cursor = eid
                yield _format_sse(eid, payload)
    finally:
        continue_after_disconnect = (
            TASK_CONTINUE_ON_DISCONNECT
            and getattr(TASK_MANAGER, "continue_on_disconnect", True))
        if not continue_after_disconnect:
            try:
                TASK_MANAGER.cancel(task.id)
            except Exception:
                pass


def _sse_response(task, last_event_id=0):
    headers = {
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
        "X-Task-Id": task.id,
    }
    return Response(
        stream_with_context(_task_sse_generator(task, last_event_id)),
        mimetype="text/event-stream",
        headers=headers,
    )


def _validate_chat_data(data):
    if not data:
        return None, (jsonify({"status": "error", "error": "请提供 question 参数",
                               "code": "bad_request"}), 400)
    question = (data.get("question") or "").strip()
    if not question and not data.get("new"):
        return None, (jsonify({"status": "error", "error": "question 不能为空",
                               "code": "bad_request"}), 400)
    try:
        args = build_args(data)
    except ValueError as e:
        return None, (jsonify({"status": "error", "error": str(e),
                               "code": "bad_request"}), 400)
    return (question, args), None


@app.route("/chat", methods=["POST"])
def chat():
    deny = _deny_if_unauthorized()
    if deny:
        return deny

    data = request.get_json(silent=True)
    parsed, error_resp = _validate_chat_data(data)
    if error_resp:
        return error_resp
    question, args = parsed
    try:
        task = TASK_MANAGER.submit(data, args, question=question,
                                   capture_text=True)
    except TaskQueueFull as e:
        return jsonify({"status": "error", "error": str(e),
                        "code": "task_queue_full"}), 429

    deadline = time.time() + SYNC_TIMEOUT
    timed_out = False
    with task.cond:
        while task.status not in TERMINAL_STATUSES:
            remaining = deadline - time.time()
            if remaining <= 0:
                timed_out = True
                break
            task.cond.wait(timeout=min(remaining, 1.0))
    if timed_out:
        TASK_MANAGER.cancel(task.id)
        return jsonify({"status": "error", "error": "请求超时",
                        "code": "timeout"}), 504

    with task.cond:
        status = task.status
        reply = "".join(task.text_parts)
        task_error = task.error
    err = task_error if status in ("error", "cancelled") else None
    return jsonify({
        "status": "ok",
        "result": {
            "question": question,
            "reply": reply,
            "error": err,
            "task_id": task.id,
        },
    })


@app.route("/chat/stream", methods=["POST", "GET"])
def chat_stream():
    deny = _deny_if_unauthorized()
    if deny:
        return deny

    if request.method == "GET":
        task_id = (request.args.get("task_id") or "").strip()
        if not task_id:
            return jsonify({"status": "error", "error": "缺少 task_id",
                            "code": "bad_request"}), 400
        task = TASK_MANAGER.get_task(task_id)
        if task is None:
            return jsonify({"status": "error", "error": "任务不存在",
                            "code": "not_found"}), 404
        return _sse_response(task, _parse_last_event_id())

    data = request.get_json(silent=True)
    if isinstance(data, dict):
        resume_task_id = str(data.get("task_id") or "").strip()
        if resume_task_id:
            task = TASK_MANAGER.get_task(resume_task_id)
            if task is None:
                return jsonify({"status": "error", "error": "任务不存在",
                                "code": "not_found"}), 404
            return _sse_response(task, _parse_last_event_id(data))

    parsed, error_resp = _validate_chat_data(data)
    if error_resp:
        return error_resp
    question, args = parsed
    try:
        task = TASK_MANAGER.submit(data, args, question=question,
                                   capture_text=False)
    except TaskQueueFull as e:
        return jsonify({"status": "error", "error": str(e),
                        "code": "task_queue_full"}), 429
    return _sse_response(task, 0)


@app.route("/tasks", methods=["GET"])
def tasks_list():
    deny = _deny_if_unauthorized()
    if deny:
        return deny
    return jsonify({"status": "ok", "tasks": TASK_MANAGER.list_tasks()})


@app.route("/tasks/<task_id>", methods=["GET"])
def task_status(task_id):
    deny = _deny_if_unauthorized()
    if deny:
        return deny
    task = TASK_MANAGER.get_task(task_id, cleanup=True)
    if task is None:
        return jsonify({"status": "error", "error": "任务不存在",
                        "code": "not_found"}), 404
    return jsonify(task.info())


@app.route("/tasks/<task_id>/cancel", methods=["POST"])
def task_cancel(task_id):
    deny = _deny_if_unauthorized()
    if deny:
        return deny
    task = TASK_MANAGER.cancel(task_id)
    if task is None:
        return jsonify({"status": "error", "error": "任务不存在",
                        "code": "not_found"}), 404
    info = task.info()
    info["cancelled"] = bool(task.cancel_requested or info.get("status") == "cancelled")
    return jsonify(info)


# ===== 工作状态：todo / 摘要版本（按会话或线程；写接口沿用鉴权） =====
def _work_error_response(e):
    status = 409 if getattr(e, "code", "") == "version_conflict" else (
        404 if getattr(e, "code", "") in ("not_found",) else 400)
    payload = {"status": "error", "error": getattr(e, "message", str(e)),
               "code": getattr(e, "code", "error")}
    payload.update(getattr(e, "extra", {}) or {})
    return jsonify(payload), status


def _workspace_error(msg, code, status=400, **extra):
    payload = {"status": "error", "error": msg, "code": code}
    payload.update(extra)
    return jsonify(payload), status


def _ensure_work_db():
    if core_db is None:
        return False
    try:
        core_db.resolve_backend()
    except Exception:
        return False
    return True


def _thread_from_session(session_id):
    if not _ensure_work_db():
        return None, _workspace_error("数据库不可用", "db_unavailable", 503)
    if not core_db.session_exists(session_id):
        return None, _workspace_error("会话不存在", "session_not_found", 404)
    try:
        return core_db.get_thread_id_for_session(session_id, create=True), None
    except Exception as e:
        return None, _workspace_error(str(e), "internal", 500)


def _thread_from_id(thread_id):
    if not _ensure_work_db():
        return None, _workspace_error("数据库不可用", "db_unavailable", 503)
    if core_db.get_thread(thread_id) is None:
        return None, _workspace_error("线程不存在", "thread_not_found", 404)
    return thread_id, None


def _todo_list_response(thread_id):
    data = core_db.list_todo_items(thread_id)
    return jsonify({"status": "ok", "result": data})


def _todo_add_response(thread_id, data):
    data = data or {}
    items = data.get("items")
    if items is None and data.get("content") is not None:
        items = [{"content": data.get("content")}]
    if not isinstance(items, list) or not items:
        return _workspace_error("需要 content 或非空 items", "bad_request", 400)
    try:
        res = core_db.add_todo_items(thread_id, items,
                                     base_version=data.get("base_version"))
    except core_db.WorkStateError as e:
        return _work_error_response(e)
    return jsonify({"status": "ok", "result": res})


def _todo_update_response(thread_id, item_id, data, delete=False):
    data = data or {}
    try:
        if delete:
            res = core_db.delete_todo_item(
                thread_id, item_id, base_version=data.get("base_version"))
        else:
            update = {"id": item_id}
            if "content" in data and data.get("content") is not None:
                update["content"] = data.get("content")
            if "status" in data and data.get("status") is not None:
                update["status"] = data.get("status")
            res = core_db.update_todo_items(
                thread_id, [update], base_version=data.get("base_version"),
                require_base=False)
    except core_db.WorkStateError as e:
        return _work_error_response(e)
    return jsonify({"status": "ok", "result": res})


def _summary_get_response(thread_id, version_override=None):
    version_raw = request.args.get("version")
    if version_override is not None:
        version_raw = str(version_override)
    latest = core_db.get_current_summary(thread_id)
    latest_version = int(latest["version"]) if latest else 0
    if version_raw is not None and str(version_raw).strip() != "":
        try:
            version = int(str(version_raw).lstrip("#"))
        except ValueError:
            return _workspace_error("version 必须是整数", "bad_request", 400)
    else:
        version = latest_version
    try:
        offset = int(request.args.get("offset") or 0)
        max_chars = int(request.args.get("max_chars") or
                        getattr(core_config, "SUMMARY_PAGE_CHARS", 4000))
    except (TypeError, ValueError):
        return _workspace_error("offset / max_chars 必须是整数", "bad_request", 400)
    if offset < 0 or max_chars <= 0:
        return _workspace_error("offset 不能为负且 max_chars 必须大于 0",
                                "bad_request", 400)
    if version <= 0:
        return jsonify({"status": "ok", "result": {
            "kind": "summary", "thread_id": thread_id, "version": 0,
            "latest_version": latest_version, "total_chars": 0,
            "length": 0, "offset": 0, "content": "", "next_offset": None,
            "source": "", "created_at": None,
        }})
    row = core_db.get_summary_version(thread_id, version)
    if row is None:
        return _workspace_error("摘要版本不存在", "not_found", 404,
                                version=version, latest_version=latest_version)
    content = row.get("content") or ""
    page = content[offset:offset + max_chars]
    end = offset + len(page)
    return jsonify({"status": "ok", "result": {
        "kind": "summary", "thread_id": thread_id, "version": int(row["version"]),
        "latest_version": latest_version, "total_chars": len(content),
        "length": len(content), "offset": offset, "content": page,
        "next_offset": end if end < len(content) else None,
        "source": row.get("source") or "", "created_at": row.get("created_at"),
    }})


def _summary_put_response(thread_id, session_id="", data=None):
    data = data or {}
    base = data.get("base_version")
    if base is None or str(base) == "":
        return _workspace_error("需要 base_version（期望的当前摘要版本）",
                                "missing_base_version", 400)
    try:
        base = int(base)
    except (TypeError, ValueError):
        return _workspace_error("base_version 必须是整数", "bad_request", 400)
    content = data.get("content")
    try:
        if content is None and ("old_text" in data or "new_text" in data):
            # 局部替换/追加（用户编辑）：沿用同一套版本锁与匹配规则
            current = core_db.get_current_summary(thread_id)
            cur_ver = int(current["version"]) if current else 0
            if cur_ver != base:
                raise core_db.VersionConflict(cur_ver, base)
            old_content = (current.get("content") if current else "") or ""
            old_text = data.get("old_text")
            new_text = data.get("new_text")
            if old_text is not None and str(old_text) != "":
                cnt = old_content.count(str(old_text))
                if cnt != 1:
                    code = "old_text_not_found" if cnt == 0 else "old_text_not_unique"
                    raise core_db.WorkStateError(
                        "old_text 未找到" if cnt == 0 else "old_text 匹配不唯一", code=code)
                content = old_content.replace(str(old_text),
                                              "" if new_text is None else str(new_text), 1)
            else:
                if new_text is None or str(new_text) == "":
                    raise core_db.WorkStateError("需要 content 或 old_text/new_text",
                                                 code="bad_request")
                content = (old_content + ("" if old_content.endswith("\n") or not old_content
                                          else "\n") + str(new_text))
        if content is None:
            return _workspace_error("需要 content", "bad_request", 400)
        saved = core_db.save_summary(
            thread_id, content, source=core_db.SOURCE_USER_EDIT,
            session_id=session_id or "", expected_version=base)
    except core_db.WorkStateError as e:
        return _work_error_response(e)
    return jsonify({"status": "ok", "result": {
        "kind": "summary", "thread_id": thread_id,
        "version": saved["version"], "base_version": base,
        "source": saved["source"], "length": saved["length"],
        "note": "新摘要版本已保存（未触发压缩）；后续会话或下一次压缩使用最新版本。",
    }})


@app.route("/sessions/<session_id>/todo", methods=["GET", "POST"])
@app.route("/sessions/<session_id>/todos", methods=["GET", "POST"])
def session_todo(session_id):
    deny = _deny_if_unauthorized()
    if deny:
        return deny
    thread_id, err = _thread_from_session(session_id)
    if err:
        return err
    if request.method == "GET":
        return _todo_list_response(thread_id)
    return _todo_add_response(thread_id, request.get_json(silent=True) or {})


@app.route("/sessions/<session_id>/todo/<item_id>", methods=["PATCH", "PUT", "DELETE"])
@app.route("/sessions/<session_id>/todos/<item_id>", methods=["PATCH", "PUT", "DELETE"])
def session_todo_item(session_id, item_id):
    deny = _deny_if_unauthorized()
    if deny:
        return deny
    thread_id, err = _thread_from_session(session_id)
    if err:
        return err
    return _todo_update_response(
        thread_id, item_id, request.get_json(silent=True) or {},
        delete=(request.method == "DELETE"))


@app.route("/sessions/<session_id>/summary", methods=["GET", "PUT", "POST", "PATCH"])
@app.route("/sessions/<session_id>/summaries", methods=["GET", "PUT", "POST", "PATCH"])
def session_summary(session_id):
    deny = _deny_if_unauthorized()
    if deny:
        return deny
    thread_id, err = _thread_from_session(session_id)
    if err:
        return err
    if request.method == "GET":
        return _summary_get_response(thread_id)
    return _summary_put_response(thread_id, session_id=session_id,
                                 data=request.get_json(silent=True) or {})


@app.route("/sessions/<session_id>/summary/<int:version>", methods=["GET"])
def session_summary_version(session_id, version):
    deny = _deny_if_unauthorized()
    if deny:
        return deny
    thread_id, err = _thread_from_session(session_id)
    if err:
        return err
    return _summary_get_response(thread_id, version_override=version)


@app.route("/threads/<thread_id>/todo", methods=["GET", "POST"])
@app.route("/threads/<thread_id>/todos", methods=["GET", "POST"])
def thread_todo(thread_id):
    deny = _deny_if_unauthorized()
    if deny:
        return deny
    thread_id, err = _thread_from_id(thread_id)
    if err:
        return err
    if request.method == "GET":
        return _todo_list_response(thread_id)
    return _todo_add_response(thread_id, request.get_json(silent=True) or {})


@app.route("/threads/<thread_id>/todo/<item_id>", methods=["PATCH", "PUT", "DELETE"])
@app.route("/threads/<thread_id>/todos/<item_id>", methods=["PATCH", "PUT", "DELETE"])
def thread_todo_item(thread_id, item_id):
    deny = _deny_if_unauthorized()
    if deny:
        return deny
    thread_id, err = _thread_from_id(thread_id)
    if err:
        return err
    return _todo_update_response(
        thread_id, item_id, request.get_json(silent=True) or {},
        delete=(request.method == "DELETE"))


@app.route("/threads/<thread_id>/summary", methods=["GET", "PUT", "POST", "PATCH"])
@app.route("/threads/<thread_id>/summaries", methods=["GET", "PUT", "POST", "PATCH"])
def thread_summary(thread_id):
    deny = _deny_if_unauthorized()
    if deny:
        return deny
    thread_id, err = _thread_from_id(thread_id)
    if err:
        return err
    if request.method == "GET":
        return _summary_get_response(thread_id)
    return _summary_put_response(thread_id,
                                 data=request.get_json(silent=True) or {})


@app.route("/threads/<thread_id>/summary/<int:version>", methods=["GET"])
def thread_summary_version(thread_id, version):
    deny = _deny_if_unauthorized()
    if deny:
        return deny
    thread_id, err = _thread_from_id(thread_id)
    if err:
        return err
    return _summary_get_response(thread_id, version_override=version)


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "service": "shell-tool-api"})


def _reap_orphans(*_args):
    """PID 1 兜底回收：只收「不是本进程 Popen 出来的」孤儿进程。

    容器内本进程是 1 号进程，被遗弃的子孙会收养到它名下，不回收就是永久僵尸。
    但绝不能无条件 waitpid(-1)：那会把在跑的 Popen 子进程提前收走，使
    Popen.wait() 拿到 ECHILD 并被 CPython 当成 returncode=0——崩溃就此被误判为
    正常结束。这里用 waitid(WNOWAIT) 先探后收：命中自家子进程就直接返回（它仍是
    waitable，重复探测会一直返回同一个 pid，继续循环只会空转），留给 subprocess 收。
    """
    if os.name == 'nt':
        return
    while True:
        try:
            info = os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        except (ChildProcessError, OSError):
            return
        if info is None:
            return
        # 信号处理函数里不能拿锁：主线程可能正是在 _track_child 的临界区内被
        # 中断的，再 acquire 同一把锁会直接死锁。这里只读集合，GIL 下足够安全。
        if info.si_pid in _CHILD_PIDS:
            return
        try:
            pid, status = os.waitpid(info.si_pid, os.WNOHANG)
        except ChildProcessError:
            return
        if pid != info.si_pid:
            return
        # 记下真实退出码：若该 pid 其实是抢在 _track_child 之前被收走的自家子进程，
        # 调用方还能据此还原，不至于把失败当成功。
        if len(_REAPED_STATUS) < 128:
            _REAPED_STATUS[pid] = os.waitstatus_to_exitcode(status)


if __name__ == "__main__":
    # 仅在作为 1 号进程（容器入口）时注册兜底回收。Windows 无 SIGCHLD，且
    # waitid(WNOWAIT) 不可用时宁可留僵尸，也不能退回「见谁收谁」——那会抢收自家子进程。
    if (os.name != 'nt' and os.getpid() == 1
            and hasattr(os, 'waitid') and hasattr(os, 'WNOWAIT')):
        signal.signal(signal.SIGCHLD, _reap_orphans)
    app.run(host="0.0.0.0", port=8000, debug=False)
