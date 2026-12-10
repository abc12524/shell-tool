#!/usr/bin/env python3
"""中途插话：把「干活期间新来的那句用户消息」递进正在跑的 turn。

为什么要有这条通道：
  一轮对话跑到一半（工具轮之间）用户又想补一句，此时只有三种下场——等这一轮
  结束再说（可能几分钟）、硬杀这一轮（中途工作全丢）、或者插话。插话是第三条路：
  不杀、不排队，等这一轮走到 **工具边界** 时把话递进上下文，模型下一步就能看见。

为什么只能落在工具边界：
  `user` 消息必须出现在**整批** tool 结果之后。掺在两个并行 tool 结果中间会造出
  没有 output 的孤立 `function_call`，Responses 与 Chat Completions 都会 400，而且
  写进历史后每轮重放都会再错一次。

通道形态（不新增进程内队列——父进程和子进程本来就有一条管道）：
  父进程 → 子进程 stdin：`{"t":"inject","id":"inj1","text":"..."}`  一行一条
  子进程 → 父进程 stdout：`{"t":"inject_ack","id":"inj1","turn_id":"t3"}` 落库后才回

本模块只做「收 / 取 / 回执」三件事，不做判断：什么时候取用由 core/llm.py 在工具
边界决定。DP_INTERJECT=1 时才起读取线程（server 拉起的子进程会设），CLI 不碰 stdin。
"""
import json
import os
import queue
import sys
import threading

from .console import emit

# 待插话队列：(token, text)。进程内单消费者，不需要跨进程共享。
_QUEUE = queue.Queue()

_INTERJECT_OPEN = "<user_interjection>"
_INTERJECT_CLOSE = "</user_interjection>"

# 提示写在这条消息自己身上，而不是塞进 system prompt：只有真的发生插话才花这几十
# 个 token，也不影响前缀缓存。
_INTERJECT_NOTE = (
    "（上面是你在处理上一件事期间，用户又发来的一句。先回应这句；"
    "如果它和手头正在做的事冲突，就停下当前任务，说清做到哪一步了，再按新要求来。）"
)

# 原始 fd + 未消费的字节。刻意绕开 sys.stdin 的缓冲层：
#   1) 缓冲层会把「多读到的插话」存进自己的缓冲区，os.read 就再也看不到；
#   2) 守护线程卡在 BufferedReader.readline() 上持着缓冲区锁，解释器退出时会直接
#      fatal（_enter_buffered_busy）——os.read 不碰那把锁。
_FD = None
_BUF = b""
_LOCK = threading.Lock()


def enabled():
    """是否启用插话通道：由拉起方显式开启（server 设 DP_INTERJECT=1）。"""
    return (os.environ.get("DP_INTERJECT") or "").strip() == "1"


def wrap(text):
    """把插话包成一条能自解释的 user 消息。"""
    body = (text or "").strip()
    return f"{_INTERJECT_OPEN}\n{body}\n{_INTERJECT_CLOSE}\n{_INTERJECT_NOTE}"


def push(token, text):
    """收到一条插话，入队（由读取线程调用）。"""
    text = (text or "").strip()
    if not text:
        return None
    token = str(token or "") or f"inj{_QUEUE.qsize() + 1}"
    _QUEUE.put((token, text))
    return token


def drain():
    """取走当前所有插话（只允许在工具边界调用）。返回 [(token, text), ...]。"""
    out = []
    while True:
        try:
            out.append(_QUEUE.get_nowait())
        except queue.Empty:
            return out


def pending():
    return _QUEUE.qsize()


def ack(token, turn_id=None):
    """插话已写进上下文并落库，回执给父进程（必须在 _persist 之后调用）。"""
    if turn_id is None:
        turn_id = os.environ.get("DP_TURN_ID") or ""
    emit("inject_ack", id=str(token or ""), turn_id=turn_id)


def _fd(fd=None):
    global _FD
    with _LOCK:
        if fd is not None:
            _FD = fd
        elif _FD is None:
            _FD = sys.stdin.fileno()
        return _FD


def _consume_line(line):
    try:
        msg = json.loads(line.decode("utf-8", errors="replace").strip() or "{}")
    except ValueError:
        return          # 不是 JSON 就跳过，插话通道不该让整轮挂掉
    if isinstance(msg, dict) and msg.get("t") == "inject":
        push(msg.get("id"), msg.get("text"))


def _reader(handle):
    """后台线程：持续读 stdin 的每一行（stdin 已被 server 改成管道）。"""
    global _BUF
    while True:
        while b"\n" in _BUF:
            line, _, _BUF = _BUF.partition(b"\n")
            _consume_line(line)
        try:
            chunk = os.read(handle, 4096)
        except (OSError, ValueError):
            return      # 管道被关（turn 结束或被杀），正常退出
        if not chunk:
            return      # EOF：父进程关掉了 stdin
        _BUF += chunk


def start_reader(fd=None):
    """起读取线程（daemon），返回它；未启用或 stdin 不可用返回 None。

    用 `os.read` 而不是 `sys.stdin.buffer.readline()`：解释器退出时缓冲层会因为
    「守护线程还持着缓冲区锁」直接 fatal，os.read 不碰那把锁，被回收即可。
    """
    if not enabled():
        return None
    try:
        handle = _fd(fd)
    except (AttributeError, ValueError, OSError):
        return None     # stdin 已被关闭（服务化常驻进程），不启用
    t = threading.Thread(target=_reader, args=(handle,), daemon=True,
                         name="shell-tool-inject-reader")
    t.start()
    return t


def reset():
    """清空队列（测试用；运行中不该调用——会把没落库的插话丢掉）。"""
    global _FD, _BUF
    _FD, _BUF = None, b""
    while True:
        try:
            _QUEUE.get_nowait()
        except queue.Empty:
            return


__all__ = ["enabled", "wrap", "push", "drain", "pending", "ack",
           "start_reader", "reset"]
