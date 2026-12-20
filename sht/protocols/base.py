"""协议适配公共类型：中性流结果与协议错误。"""


class ProtocolError(RuntimeError):
    """上游协议层返回的失败（response.failed / error 事件等）。"""


class StreamResult:
    """一次流式请求的归一化结果（三协议统一）。

    tool_calls 为聊天格式：{"id", "type": "function", "function": {"name", "arguments"}}；
    Messages 协议解析出的非法参数会在调用上附 `parse_error`（字符串），由宿主决定
    是直接作为工具错误回传还是先修复。
    """

    __slots__ = ("content", "reasoning", "tool_calls", "output_items",
                 "usage", "stop_reason", "error")

    def __init__(self, content="", reasoning="", tool_calls=None, output_items=None,
                 usage=None, stop_reason=None, error=None):
        self.content = content
        self.reasoning = reasoning
        self.tool_calls = list(tool_calls or [])
        self.output_items = list(output_items or [])
        self.usage = usage
        self.stop_reason = stop_reason
        self.error = error

    def as_tuple(self):
        """旧 Responses/Chat 接口的返回元组（content, reasoning, tool_calls, output_items, usage）。"""
        return (self.content, self.reasoning, self.tool_calls,
                self.output_items, self.usage)
