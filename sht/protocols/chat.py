"""Chat Completions 适配器（OpenAI 兼容网关：OpenCode Zen / OpenCode Go 等）。

流式 chunk 结构：choices[0].delta（content / reasoning_content|reasoning /
tool_calls 分片）+ 末尾 chunk.usage；跨 chunk 的 tool_calls 按 index 聚合。
"""
from .base import StreamResult
from .convert import to_chat_messages, to_chat_tools
from .http import iter_sse_data
from .usage import normalize_chat_usage


def delta_reasoning(delta):
    """读取思考增量：DeepSeek 返回 reasoning_content，部分网关（LiteLLM / vLLM / SGLang）
    返回 reasoning；兼容 dict 与对象两种承载。"""
    if isinstance(delta, dict):
        return delta.get('reasoning_content') or delta.get('reasoning') or ''
    value = getattr(delta, 'reasoning_content', None)
    if value is None:
        value = getattr(delta, 'reasoning', None)
    if value is None:
        extra = getattr(delta, 'model_extra', None) or {}
        value = extra.get('reasoning_content') or extra.get('reasoning')
    return value or ''


class ChatAccumulator:
    """Chat Completions chunk 累加器。

    feed(chunk) 返回中性增量列表（reasoning_delta / text_delta）；
    result() 给出最终归一化结果（output_items 恒为空，stop_reason 为 finish_reason）。
    """

    def __init__(self):
        self._content = ""
        self._reasoning = ""
        self._usage = None
        self._finish_reason = None
        self._tool_acc = {}  # index → {'id', 'name', 'arguments'}

    def feed(self, chunk):
        deltas = []
        chunk_usage = chunk.get("usage")
        if chunk_usage is not None:
            self._usage = normalize_chat_usage(chunk_usage)

        choices = chunk.get("choices") or []
        if not choices:
            return deltas
        choice = choices[0]
        if choice.get("finish_reason"):
            self._finish_reason = choice["finish_reason"]
        delta = choice.get("delta") or {}

        r = delta_reasoning(delta)
        if r:
            self._reasoning += r
            deltas.append({"type": "reasoning_delta", "text": r})

        dcontent = delta.get("content")
        if dcontent:
            self._content += dcontent
            deltas.append({"type": "text_delta", "text": dcontent})

        for tc in (delta.get("tool_calls") or []):
            idx = tc.get("index", 0)
            slot = self._tool_acc.setdefault(
                idx, {"id": None, "name": "", "arguments": ""})
            if tc.get("id"):
                slot["id"] = tc["id"]
            fn = tc.get("function") or {}
            if fn.get("name"):
                slot["name"] = fn["name"]
            if fn.get("arguments"):
                slot["arguments"] += fn["arguments"]

        return deltas

    def result(self):
        tool_calls = []
        for idx in sorted(k for k in self._tool_acc if k is not None):
            fc = self._tool_acc[idx]
            tool_calls.append({
                "id": fc["id"],
                "type": "function",
                "function": {"name": fc["name"], "arguments": fc["arguments"]},
            })
        return StreamResult(
            content=self._content,
            reasoning=self._reasoning,
            tool_calls=tool_calls,
            output_items=[],
            usage=self._usage,
            stop_reason=self._finish_reason,
        )


class ChatAdapter:
    protocol = "chat"
    endpoint = "chat/completions"

    def build_payload(self, messages, tools=None, *, model, **extra):
        payload = {
            "model": model,
            "messages": to_chat_messages(messages),
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        chat_tools = to_chat_tools(tools or [])
        if chat_tools:
            payload["tools"] = chat_tools
            payload["tool_choice"] = "auto"
        if extra:
            payload.update(extra)
        return payload

    def new_accumulator(self):
        return ChatAccumulator()

    def iter_events(self, resp):
        return iter_sse_data(resp)
