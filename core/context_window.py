#!/usr/bin/env python3
"""上下文窗口水位：占用快照、展示格式与 30% 压缩提醒。

真实占用以 API usage 为准：
  prompt_tokens + completion_tokens + 尚未进入 usage 的新增消息估算
估算只用于刚追加 tool 结果、还没发起下一次请求的窗口；不参与计费。
"""
import json
import re

from . import config

CONTEXT_HINT_TAG = "context_budget"
_HINT_PCT_RE = re.compile(rf"<{CONTEXT_HINT_TAG}>.*?(\d+(?:\.\d+)?)%", re.S)


def estimate_tokens(text: str) -> int:
    """粗略 token 估算：中英文混合按 3.5 字符/token 保守估计。"""
    return max(1, int(len(text or "") / 3.5) + 1)


def estimate_messages_tokens(messages) -> int:
    """估算一批尚未纳入 API usage 的消息 token。"""
    total = 0
    for msg in messages or []:
        try:
            total += estimate_tokens(json.dumps(msg, ensure_ascii=False))
        except (TypeError, ValueError):
            total += estimate_tokens(str(msg))
    return total


def context_snapshot(prompt_tokens=0, completion_tokens=0, extra_tokens=0, limit=None):
    """返回当前窗口快照：used / limit / percent。"""
    limit = int(limit or config.CONTEXT_WINDOW_TOKENS or 0)
    used = max(0, int(prompt_tokens or 0) + int(completion_tokens or 0)
               + int(extra_tokens or 0))
    percent = used / limit if limit > 0 else 0.0
    return {"used": used, "limit": limit, "percent": percent}


def format_snapshot(snap) -> str:
    """统一展示：123,456 / 1,000,000 (12.3%)。"""
    return f"{snap['used']:,} / {snap['limit']:,} ({snap['percent'] * 100:.1f}%)"


def last_hint_percent(messages):
    """最近一次压缩提醒时记录的水位；没有返回 None。"""
    for msg in reversed(messages or []):
        content = msg.get("content") or ""
        if f"<{CONTEXT_HINT_TAG}>" not in content:
            continue
        match = _HINT_PCT_RE.search(content)
        if match:
            return float(match.group(1)) / 100.0
    return None


def hint_due(messages, snap) -> bool:
    """是否应发压缩提醒：达到阈值，且比上次提醒至少高 repeat_step。"""
    threshold = config.CONTEXT_COMPACT_THRESHOLD
    if threshold <= 0 or snap["percent"] < threshold:
        return False
    last = last_hint_percent(messages)
    if last is None:
        return True
    # 浮点边界：31% + 10% 的二进制表示可能略大于 41%
    return snap["percent"] + 1e-9 >= last + config.CONTEXT_COMPACT_REPEAT_STEP


def build_hint(snap) -> str:
    """生成与现有 skill / OV / user_tips 相同格式的 insert_user 提醒。"""
    return (
        "<system-reminder>\n"
        f"<{CONTEXT_HINT_TAG}>\n"
        f"上下文已占用模型窗口约 {snap['percent'] * 100:.1f}%"
        f"（{snap['used']:,} / {snap['limit']:,} tokens），"
        f"已达到 {config.CONTEXT_COMPACT_THRESHOLD * 100:.0f}% 压缩水位。\n"
        "请优先调用 compress_context 把当前工作整理成交接文档；"
        "写摘要前先核对 todo 是否与当前进度一致，摘要需包含已完成工作与关键决策、"
        "关键结论 / 文件路径 / 约束与用户偏好、未完成或下一步（只指向最新 "
        "<todo version=N>，不要复制待办正文）、关键数据 / 示例 / 引用；"
        "若上下文已有旧 <history> 摘要，应合并仍为真的事实，不要丢弃；"
        "摘要只写背景、结论与注意事项，不要复制待办正文（todo 不随摘要压缩或改写）；"
        "压缩完成前不要再发起新的探索性工具调用。\n"
        f"</{CONTEXT_HINT_TAG}>\n"
        "</system-reminder>"
    )


HARD_HINT_TAG = "context_hard_watermark"


def build_hard_hint(snap) -> str:
    """硬水位触发时注入主对话的压缩指令（insert_user），不另起模型请求。"""
    hard = float(getattr(config, "CONTEXT_HARD_PERCENT", 0.50) or 0.50)
    return (
        "<system-reminder>\n"
        f"<{HARD_HINT_TAG}>\n"
        f"上下文已占用模型窗口约 {snap['percent'] * 100:.1f}%"
        f"（{snap['used']:,} / {snap['limit']:,} tokens），"
        f"已达到 {hard * 100:.0f}% 硬水位。\n"
        "请先核对线程 todo（该取消的标为 cancelled、已完成的标为 done），"
        "再立即调用 compress_context 把当前工作整理成交接文档："
        "摘要需包含已完成工作与关键决策、关键结论 / 文件路径 / 约束与用户偏好、"
        "未完成或下一步（只指向最新 <todo version=N>，不要复制待办正文）、"
        "关键数据 / 示例 / 引用；若上下文已有旧 <history> 摘要，应合并仍为真的事实，"
        "不要丢弃；摘要只写背景、结论与注意事项，不要复制 todo 待办正文"
        "（待办留在 todo 中独立维护），然后继续完成用户任务；"
        "压缩完成前不要发起新的探索性工具调用。\n"
        f"</{HARD_HINT_TAG}>\n"
        "</system-reminder>"
    )


# ===== 硬水位自动压缩 =====
INSERT_USER_ROLE = "insert_user"
AUTO_COMPRESS_TAG = "context_auto_compressed"


def hard_due(snap) -> bool:
    """是否已到硬水位：默认 0.50（CONTEXT_HARD_PERCENT），达到即强制压缩。"""
    if not getattr(config, "CONTEXT_AUTO_COMPRESS", True):
        return False
    hard = float(getattr(config, "CONTEXT_HARD_PERCENT", 0.50) or 0)
    if hard <= 0 or hard > 1:
        return False
    return snap["percent"] + 1e-9 >= hard


def snapshot_for_context(messages=None, usage=None, extra_messages=None, limit=None):
    """计算当前上下文快照。

    有 API usage 时以 usage（prompt+completion）为基线，再加尚未进入 usage 的新增消息
    估算；没有 usage（首次请求前）时直接估算整批 messages。
    """
    extra_tokens = estimate_messages_tokens(extra_messages or [])
    if usage is not None:
        return context_snapshot(
            getattr(usage, "prompt_tokens", 0) or 0,
            getattr(usage, "completion_tokens", 0) or 0,
            extra_tokens,
            limit=limit,
        )
    total = estimate_messages_tokens(messages or []) + extra_tokens
    return context_snapshot(0, 0, total, limit=limit)


def _content_text(msg):
    content = msg.get("content") if isinstance(msg, dict) else ""
    if content is None:
        return ""
    if isinstance(content, (list, dict)):
        try:
            return json.dumps(content, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(content)
    return str(content)


def _clip(text, limit):
    text = (text or "").strip()
    if limit <= 0 or len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def is_todo_block_message(msg):
    """是否是 <todo version=...> 块消息（不进入本地摘要，压缩重建时丢弃）。

    按内容识别：role=insert_user 且以 '<todo version=' 开头，从而兼容
    从数据库重放回来的历史块；同时兼容旧版内存 _attach 标记。
    """
    if not isinstance(msg, dict):
        return False
    content = msg.get("content")
    if (msg.get("role") == INSERT_USER_ROLE
            and isinstance(content, str)
            and content.startswith("<todo version=")):
        return True
    return msg.get("_attach") == "todo"


# 兼容旧调用名
is_todo_attach_message = is_todo_block_message


def _is_any_attach_message(msg):
    return isinstance(msg, dict) and bool(msg.get("_attach"))


def _tool_call_names(messages):
    """call_id -> 工具名，供摘要里还原工具结果来源。"""
    names = {}
    for m in messages or []:
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        for tc in (m.get("tool_calls") or []):
            try:
                if isinstance(tc, dict):
                    cid = tc.get("id")
                    fn = tc.get("function") or {}
                    name = fn.get("name") if isinstance(fn, dict) else getattr(fn, "name", "")
                else:
                    cid = getattr(tc, "id", None)
                    fn = getattr(tc, "function", None)
                    name = getattr(fn, "name", "") if fn is not None else ""
            except Exception:
                continue
            if cid:
                names[str(cid)] = name or "tool"
    return names


def _tool_call_actions(messages):
    """call_id -> work_state action（仅解析 work_state 调用，用于本地摘要排除 todo 结果）。"""
    actions = {}
    for m in messages or []:
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        for tc in (m.get("tool_calls") or []):
            try:
                if isinstance(tc, dict):
                    cid = tc.get("id")
                    fn = tc.get("function") or {}
                    name = fn.get("name") if isinstance(fn, dict) else ""
                    raw = fn.get("arguments") if isinstance(fn, dict) else ""
                else:
                    cid = getattr(tc, "id", None)
                    fn = getattr(tc, "function", None)
                    name = getattr(fn, "name", "") if fn is not None else ""
                    raw = getattr(fn, "arguments", "") if fn is not None else ""
            except Exception:
                continue
            if not cid or name != "work_state":
                continue
            try:
                args = json.loads(raw) if isinstance(raw, str) else (raw or {})
                if isinstance(args, dict):
                    actions[str(cid)] = str(args.get("action") or "")
            except (TypeError, ValueError):
                pass
    return actions


def _is_todo_tool_content(content):
    """判断工具结果是否是 todo 相关结果（避免旧清单被扫进本地摘要）。"""
    raw = _content_text({"content": content}).lstrip()
    if raw.startswith("<todo") or "<todo version=" in raw:
        return True
    try:
        env = json.loads(raw)
    except (TypeError, ValueError):
        return False
    if not isinstance(env, dict):
        return False
    result = env.get("result") if isinstance(env, dict) else None
    if isinstance(result, dict) and result.get("kind") == "todo":
        return True
    return False


def build_local_summary(messages, snap=None, max_chars=8000):
    """确定性本地摘要：不依赖模型，保留最近请求、进展与关键工具结果摘要。"""
    messages = list(messages or [])
    lines = ["## 自动上下文压缩摘要"]
    if snap:
        lines.append(
            "- 触发水位：%.1f%%（约 %d / %d tokens），原消息数 %d"
            % (snap.get("percent", 0) * 100, snap.get("used", 0),
               snap.get("limit", 0), len(messages)))
    else:
        lines.append("- 原消息数：%d" % len(messages))

    # 上一份交接/压缩摘要若在当前消息里，保留其尾部要点，避免多次压缩丢线索
    previous = ""
    for m in reversed(messages):
        if not isinstance(m, dict) or _is_any_attach_message(m) \
                or is_todo_block_message(m):
            continue
        text = _content_text(m)
        if text.lstrip().startswith("<todo"):
            continue
        if any(tag in text for tag in ("<history>", "<context_auto_compressed>")):
            previous = _clip(text, 2000)
            break
    if previous:
        lines.append("\n### 已有交接摘要（节选）")
        lines.append(previous)

    users = []
    for m in reversed(messages):
        if not isinstance(m, dict) or _is_any_attach_message(m) \
                or is_todo_block_message(m):
            continue
        if m.get("role") != "user":
            continue
        text = _content_text(m)
        if not text.strip() or text.lstrip().startswith("<todo"):
            continue
        if "<todo version=" in text:
            continue
        if text.lstrip().startswith("<history"):
            continue
        users.append(_clip(text, 500))
        if len(users) >= 4:
            break
    users.reverse()
    if users:
        lines.append("\n### 最近用户请求")
        for i, text in enumerate(users, 1):
            lines.append("%d. %s" % (i, text.replace("\n", " ")))

    # 关键工具结果摘要：最近 6 条工具结果（排除 todo 注入块与 todo 查看/修改结果）
    names = _tool_call_names(messages)
    actions = _tool_call_actions(messages)
    tools = []
    for m in reversed(messages):
        if not isinstance(m, dict) or m.get("role") != "tool":
            continue
        cid = str(m.get("tool_call_id") or "")
        name = names.get(cid, "tool")
        action = actions.get(cid, "")
        body = _content_text(m)
        if _is_todo_tool_content(body):
            continue
        if name == "work_state" and action in ("todo_list", "todo_add", "todo_update"):
            continue
        tools.append((name, _clip(body, 400)))
        if len(tools) >= 6:
            break
    tools.reverse()
    if tools:
        lines.append("\n### 关键工具结果摘要")
        for name, body in tools:
            lines.append("- `%s`: %s" % (name, body.replace("\n", " ")))

    assistants = []
    for m in reversed(messages):
        if (isinstance(m, dict) and m.get("role") == "assistant"
                and not m.get("tool_calls") and _content_text(m).strip()):
            assistants.append(_clip(_content_text(m), 500))
            if len(assistants) >= 3:
                break
    assistants.reverse()
    if assistants:
        lines.append("\n### 最近助手进展")
        for text in assistants:
            lines.append("- " + text.replace("\n", " "))

    lines.append("\n（以上为系统自动生成的上下文摘要，继续基于它完成当前任务。）")
    text = "\n".join(lines)
    return _clip(text, max_chars)


HISTORY_PREAMBLE = (
    "以下为系统自动生成的上下文交接摘要（checkpoint），用于释放上下文空间："
    "请把它当作已确立的背景，直接基于它和后续消息继续任务，不要复述或确认本摘要。"
    "未完成待办保存在独立的 〈todo version=N〉 块中（以版本号最大的最新块为准），"
    "压缩不会改写或合并 todo；本摘要不要复制待办正文，只保留背景、已完成工作、"
    "关键决策/结论/文件路径/约束与注意事项、未完成方向与关键数据引用，"
    "若已有旧摘要应合并仍为真的事实。"
)


def format_history_message(summary_text):
    """生成固定 <history> 框架的摘要消息内容。"""
    body = (summary_text or "").strip()
    return "<history>\n%s\n%s\n</history>" % (HISTORY_PREAMBLE, body)


def format_compressed_message(summary_text, reason="auto", meta=None):
    """生成替换进内存 messages 的压缩摘要消息内容（insert_user，独立 <history> 块）。

    摘要块不与 <todo> 块合并（两者各自独立成消息），自身不写入 chat_messages；
    meta 仅保留在函数签名中供旧调用方兼容。
    """
    return format_history_message(summary_text)


def _message_units(messages):
    """把消息切成不可拆分的单元：assistant(tool_calls) + 紧随其后的 tool 结果为一组。

    压缩截断只能按单元保留/丢弃，不能把 tool_calls 与 tool 结果拆散，否则下一轮
    请求会被协议拒绝（400）。孤立的 tool 消息（前面没有对应 assistant）直接丢弃。
    """
    units = []
    i = 0
    n = len(messages)
    while i < n:
        m = messages[i]
        if not isinstance(m, dict):
            units.append([m])
            i += 1
            continue
        role = m.get("role")
        if role == "assistant" and (m.get("tool_calls") or []):
            unit = [m]
            j = i + 1
            while j < n and isinstance(messages[j], dict) and messages[j].get("role") == "tool":
                unit.append(messages[j])
                j += 1
            units.append(unit)
            i = j
            continue
        if role == "tool":
            # 孤儿 tool（没有紧邻的 assistant tool_calls）不进入可保留单元
            i += 1
            continue
        units.append([m])
        i += 1
    return units


def _truncate_tool_text(text, max_chars, tail_chars=None):
    if not isinstance(text, str) or len(text) <= max_chars:
        return text
    if tail_chars is None:
        tail_chars = getattr(config, "CONTEXT_KEEP_TOOL_TAIL_CHARS", 800)
    try:
        tail_chars = max(0, int(tail_chars))
    except (TypeError, ValueError):
        tail_chars = 800
    marker = "\n…（上下文压缩：工具结果已截断，原 %d 字符，保留头尾）\n" % len(text)
    if max_chars <= len(marker) + 2:
        return text[:max(0, max_chars)]
    avail = max_chars - len(marker)
    tail = min(tail_chars, avail // 2)
    head = avail - tail
    if head < 1:
        head = 1
        tail = avail - head
    if tail > 0:
        return text[:head] + marker + text[-tail:]
    return text[:head] + marker


def prune_tool_results(messages, max_chars=None, tail_chars=None):
    """硬水位前确定性裁剪超长工具结果：只改超长 tool str，跳过 todo/非 str。

    返回被改写的工具消息数量；不修改原 dict，用新 dict 替换列表元素。
    """
    if max_chars is None:
        max_chars = getattr(config, "CONTEXT_KEEP_TOOL_CHARS", 4000)
    if not isinstance(messages, list):
        return 0
    changed = 0
    for i, m in enumerate(messages):
        if not isinstance(m, dict) or m.get("role") != "tool":
            continue
        content = m.get("content")
        if not isinstance(content, str) or len(content) <= max_chars:
            continue
        if _is_todo_tool_content(content):
            continue
        new_content = _truncate_tool_text(content, max_chars, tail_chars=tail_chars)
        if new_content == content:
            continue
        new_msg = dict(m)
        new_msg["content"] = new_content
        messages[i] = new_msg
        changed += 1
    return changed


def estimate_compression_gain(before_messages, after_messages) -> int:
    """压缩前后 token 估算差（正数表示变小）。"""
    return (estimate_messages_tokens(before_messages)
            - estimate_messages_tokens(after_messages))


def rebuild_messages(messages, summary_text, keep_recent=None, max_tool_chars=None,
                     reason="auto", meta=None, limit=None, extra_messages=None):
    """压缩重建 messages：system + 摘要 + 最近若干完整消息单元。

    - 只保留 system 消息在最前，其余旧消息按「完整工具调用组」为单位截断；
    - 旧 <todo> 块消息（含已落库重放的历史块）全部丢弃，由调用方重建后重新附加当前 todo；
    - 保留的 tool 结果单条超长时截断；
    - 若压缩后估算仍超过目标水位（硬水位的 80%），继续从最早的单元丢弃；
      extra_messages 用于给即将重新附加的 todo 等预留 token 预算；
    - 返回新的 messages 列表（不修改入参）。
    """
    keep_recent = (config.CONTEXT_KEEP_MESSAGES if keep_recent is None else keep_recent)
    max_tool_chars = (config.CONTEXT_KEEP_TOOL_CHARS
                      if max_tool_chars is None else max_tool_chars)
    messages = [m for m in list(messages or [])
                if not _is_any_attach_message(m) and not is_todo_block_message(m)]
    extra_tokens = estimate_messages_tokens(extra_messages or [])
    system_msgs = [dict(m) for m in messages
                   if isinstance(m, dict) and m.get("role") == "system"]
    rest = [m for m in messages
            if not (isinstance(m, dict) and m.get("role") == "system")]
    units = _message_units(rest)
    keep_units = units[-keep_recent:] if keep_recent > 0 else []
    summary_text = (summary_text or "").strip()

    def assemble(tail_units, text):
        out = list(system_msgs)
        out.append({
            "role": INSERT_USER_ROLE,
            "content": format_compressed_message(text, reason=reason, meta=meta),
        })
        for unit in tail_units:
            for m in unit:
                if isinstance(m, dict):
                    copy = dict(m)
                    if copy.get("role") == "tool":
                        copy["content"] = _truncate_tool_text(
                            copy.get("content"), max_tool_chars)
                    out.append(copy)
                else:
                    out.append(m)
        return out

    new_msgs = assemble(keep_units, summary_text)
    limit = int(limit or getattr(config, "CONTEXT_WINDOW_TOKENS", 0) or 0)
    hard = float(getattr(config, "CONTEXT_HARD_PERCENT", 0.50) or 0)
    target = int(limit * hard * 0.8) if limit > 0 and hard > 0 else 0
    if target > 0:
        while keep_units and estimate_messages_tokens(new_msgs) + extra_tokens > target:
            keep_units = keep_units[1:]
            new_msgs = assemble(keep_units, summary_text)
        if estimate_messages_tokens(new_msgs) + extra_tokens > target:
            other = estimate_messages_tokens(system_msgs) + extra_tokens
            for unit in keep_units:
                other += estimate_messages_tokens(unit)
            remaining = target - other
            if remaining > 20:
                max_summary_chars = max(120, int(remaining * 3.5) - 160)
                if len(summary_text) > max_summary_chars:
                    summary_text = summary_text[:max_summary_chars].rstrip() + "\n…（摘要已截断）"
                    new_msgs = assemble(keep_units, summary_text)
    return new_msgs
