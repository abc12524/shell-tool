"""Responses API 适配器（DeepSeek 官方 Responses 协议）。

事件语义：
- response.output_item.added（function_call / web_search_call）
- response.function_call_arguments.delta
- response.reasoning_text.delta / response.reasoning_summary_text.delta（及 .done 兜底）
- response.output_text.delta
- response.web_search_call.*
- response.completed（usage + 可回传 output_items）
- response.failed → ProtocolError
"""
from .base import ProtocolError, StreamResult
from .convert import extract_output_items, split_instructions, to_responses_tools
from .http import iter_sse_data
from .usage import normalize_responses_usage


class ResponsesAccumulator:
    """Responses 流式事件累加器。

    feed(event) 返回中性增量列表（reasoning_delta / text_delta / web_search）；
    result() 给出最终归一化结果。
    """

    def __init__(self):
        self._content = ""
        self._reasoning = ""
        self._usage = None
        self._output_items = []
        # output_index → 累积中的 function_call
        self._fc_by_idx = {}

    def feed(self, event):
        deltas = []
        ctype = event.get("type", "")

        if ctype == "response.output_item.added":
            item = event.get("item") or {}
            itype = item.get("type")
            if itype == "function_call":
                idx = event.get("output_index")
                self._fc_by_idx[idx] = {
                    "id": item.get("call_id"),
                    "name": item.get("name"),
                    "arguments": "",
                }
            elif itype == "web_search_call":
                deltas.append({"type": "web_search", "status": "call",
                               "id": item.get("id", "")})

        elif ctype.startswith("response.web_search_call."):
            deltas.append({"type": "web_search", "status": ctype.split(".")[-1]})

        elif ctype == "response.function_call_arguments.delta":
            idx = event.get("output_index")
            if idx in self._fc_by_idx:
                self._fc_by_idx[idx]["arguments"] += event.get("delta", "") or ""

        elif ctype in ("response.reasoning_text.delta",
                       "response.reasoning_summary_text.delta"):
            # reasoning_text：DeepSeek 官方 Responses API 输出思维链正文；
            # reasoning_summary_text：LiteLLM 等网关把思维链放在 reasoning.summary 里。
            delta = event.get("delta", "") or ""
            if delta:
                self._reasoning += delta
                deltas.append({"type": "reasoning_delta", "text": delta})

        elif ctype in ("response.reasoning_text.done",
                       "response.reasoning_summary_text.done"):
            # 兜底：个别网关不逐字发送 delta，只在 done 里给完整文本
            delta = event.get("text", "") or ""
            if delta and not self._reasoning:
                self._reasoning = delta
                deltas.append({"type": "reasoning_delta", "text": delta})

        elif ctype == "response.output_text.delta":
            delta = event.get("delta", "") or ""
            if delta:
                self._content += delta
                deltas.append({"type": "text_delta", "text": delta})

        elif ctype == "response.completed":
            final = event.get("response") or {}
            self._usage = normalize_responses_usage(final.get("usage"))
            self._output_items = extract_output_items(final.get("output"))

        elif ctype == "response.failed":
            err_obj = (event.get("response") or {}).get("error") or {}
            if isinstance(err_obj, dict):
                err = err_obj.get("message", "") or str(err_obj)
            else:
                err = str(err_obj)
            raise ProtocolError("Responses API 请求失败: %s" % err)

        return deltas

    def result(self):
        tool_calls = []
        for idx in sorted(k for k in self._fc_by_idx if k is not None):
            fc = self._fc_by_idx[idx]
            tool_calls.append({
                "id": fc["id"],
                "type": "function",
                "function": {"name": fc["name"], "arguments": fc["arguments"]},
            })
        return StreamResult(
            content=self._content,
            reasoning=self._reasoning,
            tool_calls=tool_calls,
            output_items=self._output_items,
            usage=self._usage,
        )


class ResponsesAdapter:
    protocol = "responses"
    endpoint = "responses"

    def build_payload(self, messages, tools=None, *, model, **extra):
        instructions, input_items = split_instructions(messages)
        payload = {
            "model": model,
            "input": input_items,
            "tools": to_responses_tools(tools or []),
            "tool_choice": "auto",
            "stream": True,
        }
        # system 消息需通过 instructions 参数传回（Responses API 会插入为首条 system 消息）
        if instructions:
            payload["instructions"] = instructions
        if extra:
            payload.update(extra)
        return payload

    def new_accumulator(self):
        return ResponsesAccumulator()

    def iter_events(self, resp):
        return iter_sse_data(resp)
