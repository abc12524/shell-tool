#!/usr/bin/env python3
"""原生 ask_user：终端列选项读键盘；stdin 有数据时读一行；都没有返回 not_interactive。

API 模式（DP_API_MODE=1）不读 stdin，只接受 answer。
"""
import os
import sys

from .envelope import ok, error

try:  # pi-shell-tool 自带交互选择器；shell-tool 等宿主没有就退回读行
    from .. import interactive as _interactive
except Exception:  # noqa: BLE001 - 任何导入失败都按"没有选择器"处理
    _interactive = None

MAX_OPTIONS = 20
MAX_ATTEMPTS = 3
CUSTOM_LABEL = "自定义输入…"
# 非交互模式等 stdin 数据的余量：被 agent 调用时通常是空管道，等一小会儿就返回
STDIN_WAIT_SECONDS = 2.0


def _api_mode():
    return os.environ.get("DP_API_MODE") == "1"


def _is_tty():
    if _api_mode():
        return False
    try:
        if not (sys.stdin and sys.stdin.isatty()):
            return False
    except (AttributeError, ValueError, OSError):
        return False
    if os.name == "nt":
        # Git Bash 的 /dev/null 会让 isatty() 误报 True；再确认一次确实是控制台
        try:
            import ctypes
            import msvcrt

            handle = msvcrt.get_osfhandle(sys.stdin.fileno())
            mode = ctypes.c_uint32()
            if not ctypes.windll.kernel32.GetConsoleMode(
                    ctypes.c_void_p(handle), ctypes.byref(mode)):
                return False
        except Exception:  # noqa: BLE001 - 判断不了就当需要交互，交给 readline 处理
            pass
    return True


def _norm_options(raw):
    """归一化为 [{label, value, description}]；非法输入抛 ValueError。"""
    if not isinstance(raw, list) or not raw:
        raise ValueError("options 必须是非空数组")
    if len(raw) > MAX_OPTIONS:
        raise ValueError(f"options 最多 {MAX_OPTIONS} 项（收到 {len(raw)} 项）")
    items = []
    for i, item in enumerate(raw, 1):
        if isinstance(item, str):
            label = item.strip()
            value, desc = None, ""
        elif isinstance(item, dict):
            label = str(item.get("label") or item.get("name") or item.get("value") or "").strip()
            value = item.get("value")
            desc = str(item.get("description") or item.get("desc") or "").strip()
        else:
            raise ValueError(f"第 {i} 项既不是字符串也不是对象")
        if not label:
            raise ValueError(f"第 {i} 项缺少 label")
        items.append({"label": label, "value": value, "description": desc})
    return items


def _classify(text, items, default_index):
    """解析输入：('option', idx) / ('custom', None) / ('custom_text', None) / None。"""
    n = len(items)
    if not text:
        if default_index:
            return ("option", default_index - 1)
        return None
    if text.isdigit():
        k = int(text)
        if 1 <= k <= n:
            return ("option", k - 1)
        if k == n + 1:
            return ("custom", None)
        return None
    for i, item in enumerate(items):
        if text == item["label"]:
            return ("option", i)
    return ("custom_text", None)


def _result(question, index, answer, custom, value=None):
    result = {"index": index, "answer": answer, "custom": custom}
    if question:
        result["question"] = question
    if value is not None and str(value) != answer:
        result["value"] = str(value)
    return ok(result)


def _option_result(question, items, idx):
    item = items[idx]
    return _result(question, idx + 1, item["label"], False, item["value"])


def _custom_result(question, items, text):
    return _result(question, len(items) + 1, text, True)


def _write(text):
    """提示写 stderr：终端可见，脚本里也不污染 stdout。"""
    try:
        sys.stderr.write(text)
        sys.stderr.flush()
    except (AttributeError, ValueError, OSError):
        pass


def _read_line(prompt=None):
    """读一行；EOF / 异常返回 None。"""
    if prompt:
        _write(prompt)
    try:
        line = sys.stdin.readline()
    except (AttributeError, ValueError, OSError):
        return None
    if line == "":
        return None
    return line.strip()


def _stdin_ready(timeout):
    """非交互模式：stdin 里是否已有数据可读（不阻塞、不抢键盘）。"""
    if _api_mode() or sys.stdin is None:
        return False
    try:
        if sys.stdin.isatty():
            return False
    except (AttributeError, ValueError, OSError):
        return False

    if os.name == "nt":
        try:
            import ctypes
            import msvcrt
            import time

            kernel32 = ctypes.windll.kernel32
            handle = msvcrt.get_osfhandle(sys.stdin.fileno())
            file_type = kernel32.GetFileType(ctypes.c_void_p(handle))
            if file_type == 1:                       # FILE_TYPE_DISK：常规文件重定向
                return True
            if file_type != 3:                       # 非管道（NUL / 控制台）不读
                return False
            waited = 0.0
            while True:
                avail = ctypes.c_ulong(0)
                # PeekNamedPipe 失败一般是写端全关：当成 EOF，让 readline 立即返回
                ok_peek = kernel32.PeekNamedPipe(
                    ctypes.c_void_p(handle), None, 0, None, ctypes.byref(avail), None)
                if not ok_peek or avail.value > 0:
                    return True
                if waited >= timeout:
                    return False
                time.sleep(0.05)
                waited += 0.05
        except Exception:  # noqa: BLE001 - 拿不到句柄就按"没有输入"处理
            return False

    try:
        import select as _select

        readable, _, _ = _select.select([sys.stdin], [], [], timeout)
    except Exception:  # noqa: BLE001 - 某些平台对非套接字不支持
        return False
    return bool(readable)


def _print_choices(question, items):
    if question:
        _write(f"\n❓ {question}\n")
    else:
        _write("\n")
    for i, item in enumerate(items, 1):
        desc = f" — {item['description']}" if item["description"] else ""
        _write(f"  {i}) {item['label']}{desc}\n")
    _write(f"  {len(items) + 1}) {CUSTOM_LABEL}\n")


def _ask_readline(question, items, default_index, interactive):
    """序号 / 文本输入路径（shell-tool，以及 pi 的非 tty 降级）。"""
    n = len(items)
    _print_choices(question, items)
    prompt = f"请选择 [1-{n + 1}]: " if interactive else None
    if interactive and default_index:
        prompt = f"请选择 [1-{n + 1}，回车默认 {default_index}]: "

    for attempt in range(MAX_ATTEMPTS):
        text = _read_line(prompt)
        if text is None:
            return error("没有读到输入（stdin 已关闭），已取消" if interactive else
                         "stdin 里没有可读的答案：请把这些选项发给用户，拿到回复后带 answer 再调用",
                         code="cancelled" if interactive else "not_interactive")
        target = _classify(text, items, default_index)
        if target is None:
            if attempt + 1 < MAX_ATTEMPTS:
                _write(f"  序号超出范围，请输入 1-{n + 1}，或直接输入自定义内容。\n")
                if not interactive and not _stdin_ready(STDIN_WAIT_SECONDS):
                    return error("stdin 里没有更多答案了：请把选项发给用户，拿到回复后带 answer 再调用",
                                 code="not_interactive")
                continue
            return error("输入无效次数过多，已取消", code="cancelled")

        kind, idx = target
        if kind == "option":
            return _option_result(question, items, idx)
        if kind == "custom_text":
            return _custom_result(question, items, text)

        # 「自定义输入」：继续读一行
        for _ in range(MAX_ATTEMPTS):
            custom = _read_line("请输入自定义内容: " if interactive else None)
            if custom is None:
                return error("自定义输入为空或已中断，已取消", code="cancelled")
            if custom:
                return _custom_result(question, items, custom)
            _write("  内容不能为空，请重新输入。\n")
        return error("自定义输入为空或已中断，已取消", code="cancelled")

    return error("输入无效次数过多，已取消", code="cancelled")


def _ask_selector(question, items, default_index):
    """pi-shell-tool：用 core.interactive 的 ↑↓ 选择器。"""
    labels = []
    for item in items:
        desc = f" — {item['description']}" if item["description"] else ""
        labels.append(f"{item['label']}{desc}")
    labels.append(CUSTOM_LABEL)
    title = f"❓ {question}" if question else "❓ 请选择"
    index = _interactive.select(
        title, labels,
        default=(default_index - 1) if default_index else 0,
        footer="↑↓ 选择 · Enter 确认 · q 取消",
        free_hint=True,
    )
    if index is None:
        return error("用户取消", code="cancelled")
    if index == len(items) or index == -1:
        text = (_interactive.ask_text("请输入自定义内容: ") or "").strip()
        if not text:
            return error("自定义输入为空，已取消", code="cancelled")
        return _custom_result(question, items, text)
    return _option_result(question, items, index)


def ask_user(arguments):
    """原生 ask_user 工具入口。arguments: question / options / default / answer。"""
    args = arguments or {}
    question = str(args.get("question") or "").strip()
    try:
        items = _norm_options(args.get("options"))
    except ValueError as exc:
        return error(str(exc), code="invalid_argument")

    default_index = None
    raw_default = args.get("default")
    if raw_default not in (None, ""):
        try:
            default_index = int(str(raw_default).strip())
        except (TypeError, ValueError):
            return error(f"default 必须是序号（1-{len(items)}），收到: {raw_default!r}",
                         code="invalid_argument")
        if not 1 <= default_index <= len(items):
            return error(f"default 超出范围（1-{len(items)}）: {default_index}",
                         code="invalid_argument")

    # 预置答案：非交互、agent 转发用户回复都用它，不碰终端
    if args.get("answer") is not None:
        text = str(args.get("answer")).strip()
        if not text:
            return error("answer 不能为空", code="invalid_argument")
        target = _classify(text, items, default_index)
        if target is None:
            return error(f"answer 序号超出范围（1-{len(items) + 1}）: {text}",
                         code="invalid_argument")
        kind, idx = target
        if kind == "option":
            return _option_result(question, items, idx)
        if kind == "custom":
            return error("answer 命中了「自定义输入」项，请直接传自定义内容",
                         code="invalid_argument")
        return _custom_result(question, items, text)

    interactive = _is_tty()
    if not interactive and not _stdin_ready(STDIN_WAIT_SECONDS):
        return error(
            "当前没有可读的输入（不是终端，stdin 也没有数据）：请把这些选项直接发给用户，"
            "拿到回复后再调用 ask_user 并传 answer=用户原话（序号或文本），"
            "或用管道把答案喂给 stdin",
            code="not_interactive",
        )

    try:
        if interactive and _interactive is not None and _interactive.available():
            return _ask_selector(question, items, default_index)
        return _ask_readline(question, items, default_index, interactive)
    except KeyboardInterrupt:
        _write("\n")
        return error("用户取消（Ctrl+C）", code="cancelled")
