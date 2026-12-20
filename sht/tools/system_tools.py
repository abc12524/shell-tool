"""系统类工具：get_system_info / execute_system_command。

不依赖全局配置：超时、输出修剪器与字符上限均由调用方传入。
"""
import base64
import locale
import os
import platform
import shutil
import signal
import subprocess
import time

from .envelope import ok, error

_OUTPUT_HEAD_RATIO = 0.6
_COMMAND_TIMEOUT = 3600


def get_system_info():
    """获取系统信息。"""
    return {
        "os": platform.system(),
        "os_release": platform.release(),
        "machine": platform.machine(),
        "processor": platform.processor(),
        "python_version": platform.python_version(),
    }


def _ps_encode_command(command):
    """PowerShell 命令编码：含 $ 符号时用 Base64 避免转义丢失。"""
    cmd = command.strip()
    stripped = cmd
    lower = cmd.lower()
    for wrapper in ("powershell.exe ", "powershell "):
        if lower.startswith(wrapper):
            rest = cmd[len(wrapper):].strip()
            while rest and not rest.startswith("-Command") and not rest.startswith("-command"):
                parts = rest.split(None, 1)
                if len(parts) == 2:
                    rest = parts[1].strip()
                else:
                    rest = ""
                    break
            if rest:
                rest = rest[8:].strip()
                if len(rest) >= 2 and rest[0] == rest[-1] and rest[0] in ('"', "'"):
                    rest = rest[1:-1]
                if rest:
                    stripped = rest
            break
    if "$" in stripped or "`" in stripped or "@(" in stripped:
        encoded = base64.b64encode(stripped.encode("utf-16-le")).decode("ascii")
        return ["powershell.exe", "-EncodedCommand", encoded]
    return ["powershell.exe", "-Command", stripped]


_IS_WINDOWS = (os.name == "nt")
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _kill_process_tree(proc):
    """强制结束子进程及其全部子孙进程（跨平台）。"""
    if _IS_WINDOWS:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                creationflags=_CREATE_NO_WINDOW,
            )
        except Exception:
            pass
        try:
            proc.kill()
        except Exception:
            pass
        return

    try:
        pgid = os.getpgid(proc.pid)
    except (ProcessLookupError, OSError):
        return
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, OSError):
        return
    deadline = time.time() + 5
    while time.time() < deadline:
        try:
            pid, _ = os.waitpid(-pgid, os.WNOHANG)
            if pid == 0:
                time.sleep(0.05)
                continue
        except ChildProcessError:
            break


def run_cmd_reap(cmd_args, timeout):
    """运行子进程，超时时杀掉整棵进程树并回收，避免僵尸/孤儿。"""
    kwargs = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
    if not _IS_WINDOWS:
        kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd_args, **kwargs)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        return proc.returncode, stdout, stderr
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc)
        try:
            proc.communicate(timeout=10)
        except Exception:
            pass
        raise


def _decode_output(data):
    """尝试用 UTF-8 -> GBK -> 系统编码 逐级解码。"""
    if not data:
        return ""
    for enc in ["utf-8", "gbk", "cp936"]:
        try:
            return data.decode(enc).strip()
        except (UnicodeDecodeError, LookupError):
            continue
    sys_enc = locale.getpreferredencoding() or "utf-8"
    return data.decode(sys_enc, errors="replace").strip()


def _truncate_keep_ends(text, limit):
    """超长输出保留头尾、省略中间，返回 (新文本, 是否截断)。"""
    if limit <= 0 or len(text) <= limit:
        return text, False
    if limit < 200:
        tag = "...[%d字省略]" % (len(text) - limit)
        return text[:max(0, limit - len(tag))] + tag, True

    budget = limit - 80
    head_len = int(budget * _OUTPUT_HEAD_RATIO)
    tail_len = budget - head_len
    head, tail = text[:head_len], text[-tail_len:]

    cut = head.rfind("\n")
    if cut > head_len * 0.7:
        head = head[:cut]
    cut = tail.find("\n")
    if 0 <= cut < tail_len * 0.3:
        tail = tail[cut + 1:]

    marker = "\n... [中间省略 %d 字符 / 原长度 %d 字符] ...\n" % (
        len(text) - len(head) - len(tail), len(text))
    result = head + marker + tail
    if len(result) > limit:
        excess = len(result) - limit
        head = head[:max(0, len(head) - excess)]
        result = head + marker + tail
    return result, True


def _run_trimmer(trimmer, text, command):
    """调用宿主注入的输出修剪器；失败/异常一律忽略（不影响命令本身的执行结果）。

    支持两种形态：
    - 带 `.trim_text(text, command)` 的对象（如 sht.tools.output_trim.OutputTrimmer）；
    - 直接可调用对象 `trimmer(text, command)`。
    返回 (trimmed_text, stats) 或 None。
    """
    if trimmer is None:
        return None
    try:
        fn = getattr(trimmer, "trim_text", None)
        result = fn(text, command) if callable(fn) else trimmer(text, command)
    except Exception:
        return None
    if isinstance(result, tuple) and len(result) == 2 and result[0]:
        return result
    return None


def execute_system_command(command, settings, trimmer=None):
    """执行系统命令并返回规范信封（跨平台）。"""
    os_type = platform.system().lower()
    try:
        if os_type == "windows":
            if shutil.which("powershell.exe"):
                cmd_args = _ps_encode_command(command)
            else:
                cmd_args = ["cmd.exe", "/c", command]
        else:
            if shutil.which("bash"):
                cmd_args = ["/bin/bash", "-c", command]
            else:
                cmd_args = ["/bin/sh", "-c", command]

        returncode, stdout, stderr = run_cmd_reap(cmd_args, timeout=_COMMAND_TIMEOUT)

        if stdout:
            output = _decode_output(stdout)
        elif stderr:
            output = _decode_output(stderr)
        else:
            output = "命令执行成功（无输出）"

        trim_info = None
        if (stdout or stderr):
            trimmed = _run_trimmer(trimmer, output, command)
            if trimmed:
                output, trim_info = trimmed

        output, truncated = _truncate_keep_ends(output, settings.output_trim_max_chars)
        result = {
            "output": output,
            "exit_code": returncode,
            "truncated": truncated,
        }
        if trim_info:
            result["trim"] = trim_info
        return ok(result)
    except subprocess.TimeoutExpired:
        return error("命令执行超时（1小时）", code="timeout")
    except Exception as e:
        return error("执行失败 - %s" % e, code="internal")
