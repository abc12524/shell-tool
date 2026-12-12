#!/usr/bin/env python3
"""Flask HTTP API：同步 /chat + SSE 流式 /chat/stream + /health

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
本模块仅把 t 改名为 type 后原样转发，不理解具体格式。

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
except Exception:  # 依赖缺失时退回只读 os.environ
    core_config = None

HEARTBEAT_INTERVAL = 15  # 秒：超过该时间无输出则发心跳注释保活
SYNC_TIMEOUT = 120      # 秒：/chat 同步接口等待子进程的上限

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


def _sse(event_type, **fields):
    """构造一个 SSE 事件块（data: <json>\\n\\n）"""
    payload = {"type": event_type}
    payload.update(fields)
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _child_event_to_sse(line):
    """子进程一行 -> SSE 事件块。

    子进程在 API 模式下输出 {"t":<type>, ...} 的语义事件；这里只做字段重命名
    （t -> type）原样透传，不该由服务端理解具体格式。非 JSON 行兜底为 log 事件。
    """
    try:
        evt = json.loads(line)
    except (ValueError, TypeError):
        return _sse("log", text=line)
    if not isinstance(evt, dict) or "t" not in evt:
        return _sse("log", text=line)
    fields = {k: v for k, v in evt.items() if k != "t"}
    return _sse(evt["t"], **fields)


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

    def __init__(self, process, session="", turn_id=None):
        global _TURN_SEQ
        if turn_id is None:
            _TURN_SEQ += 1
            turn_id = "t%d" % _TURN_SEQ
        self.id = turn_id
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


def _register_turn(process, session="", turn_id=None):
    turn = _Turn(process, session, turn_id)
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


def _pick_turn(turn_id="", session=""):
    """按 turn_id / session 选目标；都没给就用最近开始的那一轮。"""
    with _TURN_LOCK:
        if turn_id:
            return _TURNS.get(str(turn_id))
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

    turn = _pick_turn(data.get("turn_id"), data.get("session"))
    if turn is None:
        return jsonify({"status": "idle", "code": "no_active_turn",
                        "error": "当前没有正在运行的对话轮次，请直接发新消息"}), 409

    global _INJ_SEQ
    _INJ_SEQ += 1
    item_id = str(data.get("id") or "").strip() or "inj%d" % _INJ_SEQ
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
    turn = _pick_turn()
    return jsonify({
        "access_required": bool(_access_key()),
        "grace": _INTERJECT_GRACE,
        "turn_id": turn.id if turn else "",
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


@app.route("/chat", methods=["POST"])
def chat():
    deny = _deny_if_unauthorized()
    if deny:
        return deny

    data = request.get_json(silent=True)
    if not data:
        return jsonify({"status": "error", "error": "请提供 question 参数", "code": "bad_request"}), 400

    # question 允许为空，但仅限 new=true：用于"只开新会话、不对话"（对应 dp.py -n 无问题）
    question = (data.get("question") or "").strip()
    if not question and not data.get("new"):
        return jsonify({"status": "error", "error": "question 不能为空", "code": "bad_request"}), 400

    try:
        args = build_args(data)
    except ValueError as e:
        return jsonify({"status": "error", "error": str(e), "code": "bad_request"}), 400
    cmd = [PYTHON, DEEPSEEK_PATH] + args + ([question] if question else [])

    # 强制子进程以 UTF-8 输出：Windows 下管道默认 locale 编码(GBK)，
    # 会让 Rich 边框/中文乱码；这里统一按 UTF-8 编码与解码。
    env = build_env(data)
    popen_kwargs = {
        'stdout': subprocess.PIPE,
        'stderr': subprocess.PIPE,
        'cwd': os.path.dirname(DEEPSEEK_PATH),
        'env': env,
    }
    if os.name != 'nt':
        # POSIX：独立进程组，超时才能 killpg 连带子孙（Windows 用 taskkill /T）
        popen_kwargs['start_new_session'] = True
    try:
        process = subprocess.Popen(cmd, **popen_kwargs)
    except Exception as e:
        return jsonify({"status": "error", "error": str(e), "code": "internal"}), 500

    _track_child(process)
    try:
        out_bytes, err_bytes = process.communicate(timeout=SYNC_TIMEOUT)
    except subprocess.TimeoutExpired:
        # run() 的 timeout 只杀直接子进程；这里走统一回收，连子孙一起清掉
        _reap(process)
        return jsonify({"status": "error", "error": "请求超时", "code": "timeout"}), 504
    finally:
        _untrack_child(process)

    stdout = out_bytes.decode("utf-8", errors="replace") if out_bytes else ""
    stderr = err_bytes.decode("utf-8", errors="replace") if err_bytes else ""
    # DP_API_MODE 下 stderr 是诊断日志（非错误）；仅在进程失败时当作错误返回
    rc = _reaped_rc(process)
    error = (stderr or "").strip() if rc else None
    return jsonify({
        "status": "ok",
        "result": {
            "question": question,
            "reply": _child_stdout_to_text(stdout),
            "error": error,
        },
    })


@app.route("/chat/stream", methods=["POST"])
def chat_stream():
    deny = _deny_if_unauthorized()
    if deny:
        return deny

    data = request.get_json(silent=True)
    if not data:
        return jsonify({"status": "error", "error": "请提供 question 参数", "code": "bad_request"}), 400

    # question 允许为空，但仅限 new=true：用于"只开新会话、不对话"（对应 dp.py -n 无问题）
    question = (data.get("question") or "").strip()
    if not question and not data.get("new"):
        return jsonify({"status": "error", "error": "question 不能为空", "code": "bad_request"}), 400

    try:
        args = build_args(data)
    except ValueError as e:
        return jsonify({"status": "error", "error": str(e), "code": "bad_request"}), 400

    def generate():
        env = build_env(data)
        cmd = [PYTHON, DEEPSEEK_PATH] + args + ([question] if question else [])

        # 插话通道：把 stdin 改成管道，子进程按行收 {"t":"inject",...}。
        # ask_user 在 API 模式下不读 stdin（_api_mode() 直接返回），所以改管道是安全的。
        turn_id = _next_turn_id()
        env["DP_INTERJECT"] = "1"
        env["DP_TURN_ID"] = turn_id

        # start_new_session：让子进程成为独立进程组 leader，断开时能干净回收
        process = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=os.path.dirname(DEEPSEEK_PATH),
            env=env,
            bufsize=0,
            start_new_session=True,
        )
        _track_child(process)
        turn = _register_turn(process, str(data.get("session") or ""), turn_id)

        q = queue.Queue()
        stderr_buf = []

        def pump_stdout():
            # 逐字节读取：管道 read(n) 在 Windows 上会一直阻塞到凑满 n 字节，
            # 用 read(1) 才能让每个事件立刻上屏，避免 4KB 缓冲造成的流式卡顿。
            # 子进程在 API 模式下一行一个 JSON 事件，按行切分后 put 到队列。
            fd = process.stdout.fileno()
            dec = codecs.getincrementaldecoder("utf-8")("replace")
            buf = ""
            try:
                while True:
                    chunk = os.read(fd, 1)
                    if not chunk:
                        break
                    text = dec.decode(chunk)
                    if not text:
                        continue
                    buf += text
                    while "\n" in buf:
                        line, buf = buf.split("\n", 1)
                        if _take_ack(line, turn):
                            continue        # inject_ack 是通道私有事件，不发给客户端
                        q.put(line)
                rest = dec.decode(b"", final=True)
                buf += rest
                if buf:
                    q.put(buf)
            except Exception:
                pass
            finally:
                q.put(None)  # EOF 哨兵
                try:
                    process.stdout.close()
                except Exception:
                    pass

        def pump_stderr():
            # 持续 drain stderr，避免子进程 stderr 缓冲区打满导致死锁
            fd = process.stderr.fileno()
            try:
                while True:
                    chunk = os.read(fd, 4096)
                    if not chunk:
                        break
                    stderr_buf.append(chunk.decode("utf-8", errors="replace"))
            except Exception:
                pass
            try:
                process.stderr.close()
            except Exception:
                pass

        t_out = threading.Thread(target=pump_stdout, daemon=True)
        t_err = threading.Thread(target=pump_stderr, daemon=True)
        t_out.start()
        t_err.start()

        # finally 兜底回收：客户端断开时 Flask 会关闭生成器（GeneratorExit 抛在 yield 处），
        # 走不到函数末尾，若不在 finally 里杀子进程，它会继续把这一轮 token 烧完。
        try:
            yield _sse("start")

            while True:
                try:
                    item = q.get(timeout=HEARTBEAT_INTERVAL)
                except queue.Empty:
                    # 心跳保活；读取线程已结束时（且无更多数据）即可停止
                    if not t_out.is_alive():
                        break
                    yield ": heartbeat\n\n"
                    continue
                if item is None:  # EOF
                    break
                if item:
                    yield _child_event_to_sse(item)

            t_out.join(timeout=2)
            t_err.join(timeout=2)
            # stdout 已 EOF 说明子进程基本结束，但进程本身可能还没被回收：
            # 此时 poll() 会返回 None，导致崩溃被误判成正常结束（客户端只收到 done，
            # 看不到 traceback）。先等它真正退出，超时再退回 poll() 的瞬时结果。
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            rc = _reaped_rc(process)
            err_text = "".join(stderr_buf).strip()
            if rc and rc != 0:
                err = err_text or f"进程退出码 {rc}"
                yield _sse("error", error=err, code="process_error")
            else:
                yield _sse("done")
        finally:
            # 先注销轮次：还在等回执的 /interject 立刻拿到 expired，不用空等到 grace
            _unregister_turn(turn)
            try:
                if process.stdin:
                    process.stdin.close()
            except Exception:
                pass
            _reap(process)

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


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
