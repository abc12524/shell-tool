#!/usr/bin/env python3
"""原生 ask_user：向用户提问并返回选择；answer / answers 可直接给出答案。

能力：
- 单个问题：`question` + `options`（兼容旧用法）。
- 多个问题：`questions=[{question, header?, options, default?}, ...]`，按顺序提问。
- 分支追问：选项对象可带 `next=[...]`，该选项被选中后继续问 `next` 里的问题（最多 4 层）。
- 回填答案：`answers` 按**实际提问顺序**排列，分支未触发时跳过对应答案；单问题也可用 `answer`。
"""
import os
import sys

from .envelope import ok, error

try:  # pi-shell-tool 自带交互选择器；shell-tool 等宿主没有就退回读行
    from .. import interactive as _interactive
except Exception:  # noqa: BLE001 - 任何导入失败都按"没有选择器"处理
    _interactive = None

MAX_OPTIONS = 20
MAX_QUESTIONS = 12          # 同一层最多几个问题
MAX_TOTAL_QUESTIONS = 40    # 整棵问题树（含分支）最多几个问题
MAX_DEPTH = 4               # 分支追问最多几层
MAX_ATTEMPTS = 3
CUSTOM_LABEL = "自定义输入…"
# 非交互模式等 stdin 数据的余量：被 agent 调用时通常是空管道，等一小会儿就返回
STDIN_WAIT_SECONDS = 2.0


class _Cancel(Exception):
    """用户主动取消 / 输入无效：整体取消，不返回部分答案。"""
    code = "cancelled"


class _NoInput(_Cancel):
    """拿不到答案（不是终端且无 stdin 数据，或回填的答案不够用）。"""
    code = "not_interactive"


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


def _norm_default(raw, count, where):
    """default 归一化为 1-based 序号；非法输入抛 ValueError。"""
    if raw in (None, ""):
        return None
    try:
        index = int(str(raw).strip())
    except (TypeError, ValueError):
        raise ValueError(f"{where}.default 必须是序号（1-{count}），收到: {raw!r}")
    if not 1 <= index <= count:
        raise ValueError(f"{where}.default 超出范围（1-{count}）: {index}")
    return index


def _norm_options(raw, where, depth, total):
    """归一化为 [{label, value, description, next}]；next 为分支问题列表。"""
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"{where}.options 必须是非空数组")
    if len(raw) > MAX_OPTIONS:
        raise ValueError(f"{where}.options 最多 {MAX_OPTIONS} 项（收到 {len(raw)} 项）")
    items = []
    for i, item in enumerate(raw, 1):
        item_where = f"{where}.options[{i}]"
        branch_raw = None
        if isinstance(item, str):
            label = item.strip()
            value, desc = None, ""
        elif isinstance(item, dict):
            label = str(item.get("label") or item.get("name") or item.get("value") or "").strip()
            value = item.get("value")
            desc = str(item.get("description") or item.get("desc") or "").strip()
            branch_raw = item.get("next", item.get("followups"))
        else:
            raise ValueError(f"第 {i} 项既不是字符串也不是对象")
        if not label:
            raise ValueError(f"第 {i} 项缺少 label")

        branch = []
        if branch_raw is not None:
            if isinstance(branch_raw, dict):
                branch_raw = [branch_raw]
            if not isinstance(branch_raw, list) or not branch_raw:
                raise ValueError(f"{item_where}.next 必须是非空问题数组")
            if depth >= MAX_DEPTH:
                raise ValueError(f"分支追问最多 {MAX_DEPTH} 层（{item_where}.next 超限）")
            branch = _norm_questions(branch_raw, f"{item_where}.next", depth + 1, total,
                                     require_text=False)
        items.append({"label": label, "value": value, "description": desc, "next": branch})
    return items


def _norm_questions(raw, where, depth, total, require_text=True):
    """归一化问题数组；total 为单元素列表，用于统计整棵树的提问数。"""
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"{where} 必须是非空问题数组")
    if len(raw) > MAX_QUESTIONS:
        raise ValueError(f"{where} 最多 {MAX_QUESTIONS} 个问题（收到 {len(raw)} 个）")
    questions = []
    for i, item in enumerate(raw, 1):
        q_where = f"{where}[{i}]"
        if not isinstance(item, dict):
            raise ValueError(f"{q_where} 必须是对象，形如 {{question, options}}")
        text = str(item.get("question") or item.get("prompt") or "").strip()
        header = str(item.get("header") or item.get("title") or "").strip()
        if require_text and not text and not header:
            raise ValueError(f"{q_where} 缺少 question")
        items = _norm_options(item.get("options"), q_where, depth, total)
        total[0] += 1
        if total[0] > MAX_TOTAL_QUESTIONS:
            raise ValueError(f"问题总数超过上限 {MAX_TOTAL_QUESTIONS} 个（含分支）")
        questions.append({
            "question": text,
            "header": header,
            "options": items,
            "default": _norm_default(item.get("default"), len(items), q_where),
        })
    return questions


def _parse_questions(args):
    """解析参数为问题树：questions 优先，其次兼容单个 question + options。"""
    raw = args.get("questions")
    total = [0]
    if raw is not None:
        return _norm_questions(raw, "questions", 1, total)
    if args.get("options") is None:
        raise ValueError("缺少 options：单个问题用 question + options，多个问题用 questions")
    single = {
        "question": args.get("question"),
        "options": args.get("options"),
        "default": args.get("default"),
    }
    # 旧用法里 question 可选，只有 options 也能弹选择
    return _norm_questions([single], "question", 1, total, require_text=False)


def _parse_answers(args):
    """解析回填答案：answers 数组优先，其次兼容单个 answer。"""
    answers = []
    raw = args.get("answers")
    if raw is not None:
        if not isinstance(raw, list):
            raise ValueError("answers 必须是数组（按实际提问顺序排列）")
        for i, value in enumerate(raw, 1):
            # 空字符串表示“用 default（等价回车）”，保留位置不影响后续答案对齐
            answers.append("" if value is None else str(value).strip())
    if not answers and args.get("answer") is not None:
        text = str(args.get("answer")).strip()
        if not text:
            raise ValueError("answer 不能为空")
        answers.append(text)
    return answers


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
    for i, item in enumerate(items):
        if text == item["label"]:
            return ("option", i)
    for i, item in enumerate(items):
        if item["value"] is not None and text == str(item["value"]):
            return ("option", i)
    return ("custom_text", None)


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


def _render_tree(questions, indent=0):
    """把问题树摊成可读文本（非交互时交给模型/用户）。"""
    pad = "  " * indent
    lines = []
    for q in questions:
        title = q["question"] or q["header"] or "请选择"
        if q["header"] and q["question"]:
            title = f"{q['header']}：{title}"
        lines.append(f"{pad}❓ {title}")
        count = len(q["options"])
        for i, opt in enumerate(q["options"], 1):
            desc = f" — {opt['description']}" if opt["description"] else ""
            mark = "（默认）" if q["default"] == i else ""
            lines.append(f"{pad}  {i}) {opt['label']}{desc}{mark}")
            if opt["next"]:
                lines.append(f"{pad}     ↳ 选「{opt['label']}」后追问：")
                lines.extend(_render_tree(opt["next"], indent + 2))
        lines.append(f"{pad}  {count + 1}) {CUSTOM_LABEL}")
    return lines


def _need_input_message(questions, head=None):
    head = head or "当前没有可读的输入（不是终端，stdin 也没有可用数据）"
    lines = [
        f"{head}：请把下面的问题原样发给用户，"
        "拿到回复后再调用 ask_user 并传 answers=按实际提问顺序排列的回复数组"
        "（单问题也可用 answer），或用管道把答案喂给 stdin。",
        "",
    ]
    lines.extend(_render_tree(questions))
    return "\n".join(lines)


def _print_choices(question, seq):
    title = question["question"] or question["header"] or "请选择"
    _write(f"\n❓ [{seq}] {title}\n")
    for i, item in enumerate(question["options"], 1):
        desc = f" — {item['description']}" if item["description"] else ""
        _write(f"  {i}) {item['label']}{desc}\n")
    _write(f"  {len(question['options']) + 1}) {CUSTOM_LABEL}\n")


def _ask_readline(question, seq, interactive):
    """序号 / 文本输入路径（shell-tool，以及 pi 的非 tty 降级）。"""
    items = question["options"]
    default_index = question["default"]
    n = len(items)
    _print_choices(question, seq)
    prompt = f"请选择 [1-{n + 1}]: " if interactive else None
    if interactive and default_index:
        prompt = f"请选择 [1-{n + 1}，回车默认 {default_index}]: "

    for attempt in range(MAX_ATTEMPTS):
        text = _read_line(prompt)
        if text is None:
            if interactive:
                raise _Cancel("没有读到输入（stdin 已关闭），已取消")
            raise _NoInput("stdin 里没有更多答案了：请把剩余问题发给用户，"
                           "拿到回复后带 answers 再调用")
        target = _classify(text, items, default_index)
        if target is None:
            if attempt + 1 < MAX_ATTEMPTS:
                _write(f"  序号超出范围，请输入 1-{n + 1}，或直接输入自定义内容。\n")
                if not interactive and not _stdin_ready(STDIN_WAIT_SECONDS):
                    raise _NoInput("stdin 里没有更多答案了：请把剩余问题发给用户，"
                                   "拿到回复后带 answers 再调用")
                continue
            raise _Cancel("输入无效次数过多，已取消")

        kind, idx = target
        if kind == "option":
            return ("option", idx, None)
        if kind == "custom_text":
            return ("custom_text", None, text)

        # 「自定义输入」：继续读一行
        for _ in range(MAX_ATTEMPTS):
            custom = _read_line("请输入自定义内容: " if interactive else None)
            if custom is None:
                if interactive:
                    raise _Cancel("自定义输入为空或已中断，已取消")
                raise _NoInput("stdin 里没有更多答案了：请把剩余问题发给用户，"
                               "拿到回复后带 answers 再调用")
            if custom:
                return ("custom_text", None, custom)
            _write("  内容不能为空，请重新输入。\n")
        raise _Cancel("自定义输入为空或已中断，已取消")

    raise _Cancel("输入无效次数过多，已取消")


def _ask_selector(question, seq):
    """pi-shell-tool：用 core.interactive 的 ↑↓ 选择器。"""
    items = question["options"]
    labels = []
    for item in items:
        desc = f" — {item['description']}" if item["description"] else ""
        labels.append(f"{item['label']}{desc}")
    labels.append(CUSTOM_LABEL)
    title = f"❓ [{seq}] {question['question'] or question['header'] or '请选择'}"
    default_index = question["default"]
    index = _interactive.select(
        title, labels,
        default=(default_index - 1) if default_index else 0,
        footer="↑↓ 选择 · Enter 确认 · q 取消",
        free_hint=True,
    )
    if index is None:
        raise _Cancel("用户取消")
    if index == len(items) or index == -1:
        text = (_interactive.ask_text("请输入自定义内容: ") or "").strip()
        if not text:
            raise _Cancel("自定义输入为空，已取消")
        return ("custom_text", None, text)
    return ("option", index, None)


def _pick(question, state):
    """为单个问题取答案：优先回填答案，其次交互选择 / 读行。"""
    state["seq"] += 1
    seq = state["seq"]
    if state["interactive"] and _interactive is not None and _interactive.available():
        return _ask_selector(question, seq)
    if not state["interactive"] and not state["pipe"]:
        raise _NoInput(_need_input_message([question]))
    return _ask_readline(question, seq, state["interactive"])


def _resolve(text, question):
    """把回填文本解析成 ('option', idx, None) / ('custom_text', None, text)。"""
    target = _classify(text, question["options"], question["default"])
    where = question["question"] or question["header"] or "该问题"
    n = len(question["options"])
    if target is None:
        raise ValueError(f"答案 {text!r} 不匹配问题「{where}」的序号（1-{n + 1}）或选项原文")
    kind, idx = target
    if kind == "custom":
        raise ValueError(f"答案 {text!r} 命中了「{where}」的「自定义输入」项，请直接传自定义内容")
    if kind == "custom_text":
        return ("custom_text", None, text)
    return ("option", idx, None)


def _entry(question, kind, idx, text, followups):
    if kind == "option":
        item = question["options"][idx]
        entry = {"index": idx + 1, "answer": item["label"], "custom": False}
        if item["value"] is not None and str(item["value"]) != item["label"]:
            entry["value"] = str(item["value"])
    else:
        entry = {"index": len(question["options"]) + 1, "answer": text, "custom": True}
    if question["question"]:
        entry["question"] = question["question"]
    if question["header"]:
        entry["header"] = question["header"]
    if followups:
        entry["followups"] = followups
    return entry


def _run(questions, state):
    """按顺序提问；选中带 next 的选项后先问完分支，再继续后面的问题。"""
    entries = []
    for pos, question in enumerate(questions):
        text = None
        if state["answers"]:
            text = state["answers"].pop(0)
        if text is not None:
            kind, idx, text = _resolve(text, question)
        else:
            if state["strict"]:
                raise _NoInput(_need_input_message(
                    questions[pos:], head="answers 不够用（回填模式下不会再去读终端）"))
            try:
                kind, idx, text = _pick(question, state)
            except _NoInput as exc:
                raise _NoInput(f"{exc}\n\n还需要回答：\n" +
                               "\n".join(_render_tree(questions[pos:])))

        followups = []
        if kind == "option":
            branch = question["options"][idx]["next"]
            if branch:
                followups = _run(branch, state)
        entries.append(_entry(question, kind, idx, text, followups))
    return entries


def _count(entries):
    return sum(1 + _count(entry.get("followups") or []) for entry in entries)


def _ok(entries):
    # 单个问题且没有触发分支：保持旧的扁平结构，兼容既有调用方
    if len(entries) == 1 and not entries[0].get("followups"):
        entry = entries[0]
        result = {"index": entry["index"], "answer": entry["answer"], "custom": entry["custom"]}
        if entry.get("question"):
            result["question"] = entry["question"]
        if entry.get("value"):
            result["value"] = entry["value"]
        return ok(result)
    return ok({"count": _count(entries), "answers": entries})


def ask_user(arguments):
    """原生 ask_user 工具入口。

    单个问题：question / options / default / answer。
    多个问题：questions=[{question, header?, options, default?}]，选项可带 next 分支。
    回填：answers=[...]（按实际提问顺序；分支未触发时跳过对应答案）。
    """
    args = arguments or {}
    try:
        questions = _parse_questions(args)
        answers = _parse_answers(args)
    except ValueError as exc:
        return error(str(exc), code="invalid_argument")

    interactive = _is_tty()
    state = {
        "answers": answers,
        "interactive": interactive,
        "pipe": (not interactive) and _stdin_ready(STDIN_WAIT_SECONDS),
        "strict": bool(answers),
        "seq": 0,
    }
    if not interactive and not state["pipe"] and not state["strict"]:
        return error(_need_input_message(questions), code="not_interactive")

    try:
        entries = _run(questions, state)
    except _NoInput as exc:
        return error(str(exc), code=exc.code)
    except _Cancel as exc:
        return error(str(exc), code=exc.code)
    except ValueError as exc:
        return error(str(exc), code="invalid_argument")
    except KeyboardInterrupt:
        _write("\n")
        return error("用户取消（Ctrl+C）", code="cancelled")
    return _ok(entries)
