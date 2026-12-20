"""消息 / 工具格式转换与可重放参数兜底（三协议共用）。

内部消息统一为聊天格式（role=user/assistant/tool + tool_calls）；各协议在此转换：
- Responses：input items + 提升到顶层的 function 工具
- Chat Completions：原样规整（丢弃 output_items 等 Responses 专属字段）
- Anthropic Messages：to_messages_tools 转成 input_schema 工具格式
"""
import json

# 宿主内部用于合成注入消息（skill 名单 / 记忆块 / 插话 / 提醒）的角色标记，
# 发送给模型前统一按 user 处理。
INSERT_USER_ROLE = 'insert_user'


def sanitize_tool_arguments(raw):
    """把工具调用 arguments 规整为合法 JSON 字符串。

    模型偶尔会生成损坏的工具参数（例如复杂 anyOf schema 下漏/多转义引号）。
    执行侧会把这类调用按"参数不合法"回传错误让模型自纠；但原始坏串若随
    tool_calls / output_items 回放，严格网关会在下一轮直接 400，整会话报废。
    所以落库和发送前统一兜底：合法字符串原样保留，dict/list 序列化，其它
    非法值替换为 "{}"。这里只保证协议可重放，不改变本次工具执行语义。
    """
    if isinstance(raw, str):
        try:
            json.loads(raw)
            return raw
        except (ValueError, TypeError):
            return "{}"
    if isinstance(raw, (dict, list)):
        try:
            return json.dumps(raw, ensure_ascii=False)
        except (TypeError, ValueError):
            return "{}"
    return "{}"


def sanitize_output_items(output_items):
    """复制 output_items，并把 function_call 的 arguments 兜底成合法 JSON。

    服务端返回的 output_items 下一轮会原样回放；坏串留在历史里会让严格网关直接 400。
    """
    out = []
    for oi in output_items or []:
        if isinstance(oi, dict) and oi.get('type') == 'function_call':
            clean = sanitize_tool_arguments(oi.get('arguments'))
            if clean != oi.get('arguments'):
                oi = dict(oi)
                oi['arguments'] = clean
        out.append(oi)
    return out


def to_responses_input(messages, insert_role=INSERT_USER_ROLE):
    """将聊天格式消息序列转换为 Responses API 的 input item 列表。

    - system/user/assistant 消息 → message item（丢弃 reasoning_content，
      Responses API 不接受回传，thinking 会由模型自动重新生成）
    - assistant 的 tool_calls   → function_call item（拆分到相邻 message 之后）
    - tool 结果                → function_call_output item
    """
    items = []
    for m in messages:
        role = m.get('role')
        if role == insert_role:
            # 合成注入消息（skill 名单 / 记忆块等）落库与内存都用该标记，
            # 发给模型前统一按 user 处理。
            role = 'user'
        if role in ('system', 'user'):
            items.append({"type": "message", "role": role, "content": m.get('content') or ''})
        elif role == 'assistant':
            tool_calls = m.get('tool_calls') or []
            output_items = m.get('output_items')
            if output_items:
                # 服务端原始输出序列按原文透传（保序）；仅对坏掉的 function_call.arguments
                # 做合法性兜底，避免历史里的不可解析参数让下一轮整请求 400。
                for oi in sanitize_output_items(output_items):
                    items.append(oi)
            else:
                # 旧格式（无 output_items）fallback：拆分 message + function_call
                if m.get('content'):
                    items.append({"type": "message", "role": "assistant", "content": m['content']})
                if m.get('reasoning_content'):
                    items.append({"type": "reasoning",
                                  "content": [{"type": "reasoning_text",
                                               "text": m['reasoning_content']}]})
                for tc in tool_calls:
                    fn = tc.get('function', {}) if isinstance(tc, dict) else tc.function
                    items.append({
                        "type": "function_call",
                        "call_id": tc.get('id') if isinstance(tc, dict) else tc.id,
                        "name": fn.get('name') if isinstance(fn, dict) else fn.name,
                        "arguments": sanitize_tool_arguments(
                            fn.get('arguments', '') if isinstance(fn, dict) else fn.arguments),
                    })
        elif role == 'tool':
            items.append({
                "type": "function_call_output",
                "call_id": m.get('tool_call_id'),
                "output": m.get('content') or '',
            })
    return items


def to_responses_tools(tools):
    """将聊天格式 tool schema 转换为 Responses API 格式。

    - function：name 嵌套在 function 下，Responses API 要求提升到工具顶层：
      {"type": "function", "function": {"name", "description", "parameters"}}
      → {"type": "function", "name", "description", "parameters"}
    - web_search：服务端内置工具，原样透传
    """
    out = []
    for t in tools or []:
        if t.get('type') == 'function':
            fn = t.get('function', {})
            item = {"type": "function", "name": fn.get('name')}
            if fn.get('description'):
                item['description'] = fn['description']
            if fn.get('parameters'):
                item['parameters'] = fn['parameters']
            out.append(item)
        elif t.get('type') == 'web_search':
            out.append({"type": "web_search"})
    return out


def to_chat_messages(messages, insert_role=INSERT_USER_ROLE):
    """将内部聊天格式消息规整为 Chat Completions 请求消息。

    - 丢弃 Responses 专属字段（output_items）
    - 保留 user/system/assistant(含 tool_calls)/tool 的聊天结构，无需转换协议
    - assistant 的 reasoning_content 需原样回传：请求携带 tools 时，DeepSeek 思考模式
      要求历史轮次的 reasoning_content 完整回传，否则返回 400
      （见官方 thinking_mode#tool-calls）；未携带 tools 时该字段会被 API 忽略
    """
    out = []
    for m in messages:
        role = m.get('role')
        if role == insert_role:
            role = 'user'
        if role in ('system', 'user'):
            out.append({"role": role, "content": m.get('content') or ''})
        elif role == 'assistant':
            msg = {"role": "assistant", "content": m.get('content') or ''}
            reasoning_content = m.get('reasoning_content')
            if reasoning_content:
                msg['reasoning_content'] = reasoning_content
            tool_calls = m.get('tool_calls') or []
            if tool_calls:
                serialized = []
                for tc in tool_calls:
                    if isinstance(tc, dict):
                        fn = tc.get('function', {})
                        serialized.append({
                            "id": tc.get('id'),
                            "type": "function",
                            "function": {"name": fn.get('name'),
                                         "arguments": sanitize_tool_arguments(fn.get('arguments'))},
                        })
                    else:
                        serialized.append({
                            "id": tc.id,
                            "type": "function",
                            "function": {"name": tc.function.name,
                                         "arguments": sanitize_tool_arguments(tc.function.arguments)},
                        })
                msg['tool_calls'] = serialized
            out.append(msg)
        elif role == 'tool':
            out.append({
                "role": "tool",
                "tool_call_id": m.get('tool_call_id'),
                "content": m.get('content') or '',
            })
    return out


def to_chat_tools(tools):
    """将聊天格式 tool schema 转换为 Chat Completions 格式。

    聊天格式与 OpenAI function 格式一致，原样返回 function 工具；
    web_search 为 Responses API 服务端内置工具，Chat Completions 不支持，直接丢弃。
    """
    return [t for t in (tools or []) if t.get('type') == 'function']


def to_messages_tools(tools):
    """将工具 schema 转换为 Anthropic Messages 的 input_schema 格式。

    兼容三种输入：已是 Anthropic 格式（含 input_schema，原样保留）、
    OpenAI function 格式、中性 ToolSpec（name/description/parameters）。
    """
    out = []
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        if 'input_schema' in t:
            out.append(t)
            continue
        if isinstance(t.get('function'), dict):
            fn = t['function']
            name = fn.get('name')
            description = fn.get('description', '')
            schema = fn.get('parameters')
        elif t.get('name'):
            name = t['name']
            description = t.get('description', '')
            schema = t.get('parameters')
        else:
            continue
        if not name:
            continue
        if not schema:
            schema = {"type": "object", "properties": {}}
        out.append({"name": name, "description": description or "", "input_schema": schema})
    return out


def _uget(obj, key, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def extract_output_items(output):
    """从 Responses 最终 response.output 提取全部可回传 items

    （message/reasoning/web_search_call/function_call），保持原始交错顺序。
    DeepSeek thinking 模式要求 reasoning_text 与 web_search_call 按原始顺序原样回传
    （校验按原文与顺序比对），因此回传段必须是服务端 output 的忠实子序列。
    """
    out = []
    for item in output or []:
        itype = _uget(item, 'type')
        if itype not in ('message', 'reasoning', 'web_search_call', 'function_call'):
            continue
        if isinstance(item, dict):
            d = {k: v for k, v in item.items() if v is not None}
        else:
            d = {k: v for k, v in item.model_dump().items() if v is not None}
        out.append(d)
    return out


def split_instructions(messages):
    """把第一条 system 消息提取为 instructions 参数，其余转为 input items。"""
    input_items = to_responses_input(messages)
    instructions = None
    if input_items and input_items[0].get('role') == 'system':
        instructions = input_items.pop(0)['content']
    return instructions, input_items
