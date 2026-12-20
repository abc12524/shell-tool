"""Anthropic Messages 适配器（Chat Completions 之外的 Claude 系协议）。

从 chat-demo 的流处理中抬出协议无关部分：
- 请求头（x-api-key + 非官方时 Bearer + Files beta + 自定义头大小写不敏感覆盖）
- 需要 Files beta 头的判定（引用上游 file_id 的 image/document 块）
- 流式事件累加：content_block_start / content_block_delta / content_block_stop /
  message_start / message_delta / message_stop / error / ping
- tool_use 的 input_json_delta 跨片拼接与非法参数 parse_error 保留
- usage 四字段（input_tokens / cache_creation_input_tokens /
  cache_read_input_tokens / output_tokens）采集并归一化

不包含（留在宿主）：本地工具循环、插话/排队、标题生成、文件内联、前端事件直通。
输入 messages 沿用 Anthropic content blocks 结构（chat-demo 原生格式）。
"""
import json

from .base import StreamResult
from .convert import to_messages_tools
from .http import iter_sse_events, merge_extra_headers
from .usage import normalize_messages_usage

ANTHROPIC_USAGE_KEYS = (
    'input_tokens',
    'cache_creation_input_tokens',
    'cache_read_input_tokens',
    'output_tokens',
)


def _num(value):
    """usage 计数容错：非数字 / 负数一律按 0。"""
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def parse_tool_input(raw):
    """解析 tool_use 的 input JSON，返回 (dict, error_str|None)。

    解析失败不静默当成空对象：保留错误信息，宿主执行阶段直接作为结果回传让模型自纠。
    """
    text = (raw or '').strip()
    if not text:
        return {}, None
    try:
        value = json.loads(text)
    except ValueError as exc:
        return {}, str(exc)
    if not isinstance(value, dict):
        return {}, "参数不是 JSON 对象（收到 %s）" % type(value).__name__
    return value, None


# 旧名兼容（内部与既有调用方）
_parse_tool_input = parse_tool_input


def messages_needs_files(messages):
    """只有引用上游 file_id 的块才需要 Files API 的 beta 头（base64 块不需要）。"""
    for message in messages or []:
        content = message.get('content')
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get('type') not in ('image', 'document'):
                continue
            source = block.get('source')
            if isinstance(source, dict) and source.get('type') == 'file':
                return True
    return False


def build_messages_headers(api_key, *, official=True, needs_files=False, stream=True,
                           extra_headers=None, beta_header="", empty="delete"):
    """构造 Anthropic Messages 请求头（chat-demo 口径）。

    - x-api-key + content-type + accept
    - 非官方端点（LiteLLM 等网关）同时带 Authorization: Bearer
    - 官方端点且引用上游文件时带 anthropic-beta
    - 自定义头大小写不敏感地覆盖/删除内置头；empty="delete"（默认）空串删头，
      empty="keep" 空串保留为空值头
    """
    headers = {
        'x-api-key': api_key,
        'content-type': 'application/json',
        'accept': 'text/event-stream' if stream else 'application/json',
    }
    if not official:
        headers['Authorization'] = 'Bearer %s' % api_key
    if needs_files and official and beta_header:
        headers['anthropic-beta'] = beta_header
    if extra_headers:
        merge_extra_headers(headers, extra_headers, case_insensitive=True, token=None,
                            empty=empty)
    return headers


class MessagesAccumulator:
    """Anthropic Messages 流式事件累加器。

    feed(event) 返回中性增量列表（text_delta / reasoning_delta / error）。
    result() 给出统一 StreamResult；usage 同时保留原始四字段 dict（usage_raw）供
    宿主做跨轮累计。
    """

    def __init__(self):
        self._blocks = {}        # index → {'kind', 'block', 'json', 'parts'}
        self._usage = None       # Anthropic 四字段原始 dict
        self._stop_reason = None
        self._error = None

    def feed(self, event):
        etype = event.get('type')
        if etype == 'ping':
            return []

        if etype == 'message_start':
            usage = (event.get('message') or {}).get('usage')
            if isinstance(usage, dict):
                self._usage = {key: _num(usage.get(key)) for key in ANTHROPIC_USAGE_KEYS}
            return []

        if etype == 'error':
            payload = event.get('error') or {'message': '模型服务返回错误'}
            if isinstance(payload, dict):
                self._error = payload.get('message') or '模型服务返回错误'
            else:
                self._error = str(payload)
            return [{'type': 'error', 'error': payload}]

        if etype == 'content_block_start':
            index = event.get('index')
            block = event.get('content_block') or {}
            kind = 'tool' if block.get('type') == 'tool_use' else 'content'
            self._blocks[index] = {
                'kind': kind,
                'block': dict(block),
                'json': [],
                'parts': {},
            }
            return []

        if etype == 'content_block_delta':
            index = event.get('index')
            delta = event.get('delta') or {}
            entry = self._blocks.get(index)
            if not entry:
                return []
            if entry['kind'] == 'tool':
                if delta.get('type') == 'input_json_delta':
                    entry['json'].append(delta.get('partial_json') or '')
                return []
            kind = delta.get('type')
            if kind == 'text_delta':
                text = delta.get('text') or ''
                if text:
                    entry['parts'].setdefault('text', []).append(text)
                    return [{'type': 'text_delta', 'text': text}]
            elif kind == 'thinking_delta':
                text = delta.get('thinking') or ''
                if text:
                    entry['parts'].setdefault('thinking', []).append(text)
                    return [{'type': 'reasoning_delta', 'text': text}]
            elif kind == 'signature_delta':
                entry['parts'].setdefault('signature', []).append(delta.get('signature') or '')
            elif kind == 'citations_delta':
                entry.setdefault('citations', []).append(delta.get('citation'))
            return []

        if etype == 'content_block_stop':
            index = event.get('index')
            entry = self._blocks.get(index)
            if entry and entry['kind'] == 'tool':
                raw = ''.join(entry.get('json') or [])
                arguments, parse_error = parse_tool_input(raw)
                entry['block']['input'] = arguments
                entry['raw'] = raw
                entry['parse_error'] = parse_error
            return []

        if etype == 'message_delta':
            usage = event.get('usage')
            if isinstance(usage, dict):
                if self._usage is None:
                    self._usage = {key: 0 for key in ANTHROPIC_USAGE_KEYS}
                # message_delta.usage.output_tokens 是本条消息的最终值，不是增量
                output = _num(usage.get('output_tokens'))
                if output:
                    self._usage['output_tokens'] = output
                for key in ANTHROPIC_USAGE_KEYS[:3]:
                    if key in usage and not self._usage.get(key):
                        self._usage[key] = _num(usage[key])
            delta = event.get('delta') or {}
            if delta.get('stop_reason'):
                self._stop_reason = delta['stop_reason']
            return []

        return []

    @property
    def usage_raw(self):
        """最近一次请求的 Anthropic 原始四字段 usage（副本）；未收到时为 None。"""
        return dict(self._usage) if self._usage is not None else None

    def result(self):
        content_parts = []
        reasoning_parts = []
        tool_calls = []
        for index in sorted(i for i in self._blocks if i is not None):
            entry = self._blocks[index]
            if entry['kind'] == 'tool':
                block = entry['block']
                raw = entry.get('raw')
                if raw is None:
                    raw = ''.join(entry.get('json') or [])
                call = {
                    "id": block.get('id'),
                    "type": "function",
                    "function": {"name": block.get('name'), "arguments": raw or '{}'},
                }
                _arguments, parse_error = parse_tool_input(raw)
                if parse_error:
                    call["parse_error"] = parse_error
                tool_calls.append(call)
                continue
            parts = entry.get('parts') or {}
            if parts.get('text'):
                content_parts.append(''.join(parts['text']))
            if parts.get('thinking'):
                reasoning_parts.append(''.join(parts['thinking']))
        return StreamResult(
            content=''.join(content_parts),
            reasoning=''.join(reasoning_parts),
            tool_calls=tool_calls,
            output_items=[],
            usage=normalize_messages_usage(self._usage),
            stop_reason=self._stop_reason,
            error=self._error,
        )


class MessagesAdapter:
    protocol = "messages"
    endpoint = "messages"

    def build_payload(self, messages, tools=None, *, model, system=None,
                      max_tokens=None, thinking=None, **extra):
        payload = {
            "model": model,
            "messages": messages,
            "stream": True,
        }
        if system:
            payload["system"] = system
        messages_tools = to_messages_tools(tools or [])
        if messages_tools:
            payload["tools"] = messages_tools
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if thinking is not None:
            payload["thinking"] = thinking
        if extra:
            payload.update(extra)
        return payload

    def new_accumulator(self):
        return MessagesAccumulator()

    def iter_events(self, resp):
        for _name, data in iter_sse_events(resp):
            try:
                event = json.loads(data)
            except (ValueError, TypeError):
                continue
            if isinstance(event, dict):
                yield event
