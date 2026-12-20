"""协议适配层：把 Responses / Chat Completions / Anthropic Messages 的共同部分
（端点拼接、请求头、SSE 解析、重试退避、请求体转换、usage 归一化、流累加）抽成
独立包。

约定：
- 每个 adapter 提供 `build_payload()`、`iter_events(resp)`、`new_accumulator()`；
- `iter_events` 产出协议原生事件（dict），宿主可直接透传 / 渲染；
- accumulator 的 `feed(event)` 同时把原生事件归并成中性增量（text_delta /
  reasoning_delta / web_search / error），`result()` 给出统一的 StreamResult
  （content / reasoning / tool_calls / output_items / usage / stop_reason / error）。
"""
from .base import ProtocolError, StreamResult
from .responses import ResponsesAccumulator, ResponsesAdapter
from .chat import ChatAccumulator, ChatAdapter, delta_reasoning
from .messages import (ANTHROPIC_USAGE_KEYS, MessagesAccumulator, MessagesAdapter,
                       build_messages_headers, messages_needs_files, parse_tool_input)

ADAPTERS = {
    "responses": ResponsesAdapter,
    "chat": ChatAdapter,
    "messages": MessagesAdapter,
}


def get_adapter(protocol):
    """按协议名（responses / chat / messages）返回 adapter 实例。"""
    key = (protocol or "responses").strip().lower()
    cls = ADAPTERS.get(key)
    if cls is None:
        raise ValueError("不支持的协议：%r（可用：responses / chat / messages）" % (protocol,))
    return cls()


__all__ = [
    "ProtocolError", "StreamResult",
    "ResponsesAdapter", "ResponsesAccumulator",
    "ChatAdapter", "ChatAccumulator", "delta_reasoning",
    "MessagesAdapter", "MessagesAccumulator", "ANTHROPIC_USAGE_KEYS",
    "build_messages_headers", "messages_needs_files", "parse_tool_input",
    "ADAPTERS", "get_adapter",
]
