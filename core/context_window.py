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
        "压缩完成前不要再发起新的探索性工具调用。\n"
        f"</{CONTEXT_HINT_TAG}>\n"
        "</system-reminder>"
    )
