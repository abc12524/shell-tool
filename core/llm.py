#!/usr/bin/env python3
"""API 调用层：流式请求 + 工具调用循环（原生 requests 实现，双协议）

- responses：DeepSeek 官方 Responses API（默认；支持服务端内置 web_search）
- chat：OpenAI 兼容 Chat Completions API（OpenCode Zen / OpenCode Go 等网关）

按 config.DEEPSEEK_API_TYPE 由 stream_llm 分发；两种协议返回签名一致，
上层工具循环无差别复用。

两条协议都只依赖 `requests`：直接发 HTTP、自己解析 SSE，
因此不需要 openai SDK，最低支持 Python 3.8。

内部消息序列统一保持"聊天格式"（role=user/assistant/tool + tool_calls）：
- chat 协议直接规整后发送（to_chat_messages / to_chat_tools）
- responses 协议仅在发送时转换为 Responses API 的 input item 列表（to_responses_input），
  因此 DB 存储、会话重建、工具分发等下游逻辑无需改动。
"""
import asyncio
import hashlib
import json
import os
import time
from types import SimpleNamespace

import requests

from . import db
from . import config
from . import context_window
from . import events
from . import interject
from . import notify
from .console import LiveMarkdown, LiveReasoning
from .tools import TOOLS, process_tool_calls
from .recall import openviking_load_context, wrap_recall_block, openviking_capture


def _sanitize_output_items(output_items):
    """复制 output_items，并把 function_call 的 arguments 兜底成合法 JSON。

    服务端返回的 output_items 下一轮会原样回放；模型偶发坏参数时，执行侧虽然
    已用 tool 错误让模型自纠，但坏串留在历史里会让严格网关直接 400。
    """
    out = []
    for oi in output_items or []:
        if isinstance(oi, dict) and oi.get('type') == 'function_call':
            clean = db.sanitize_tool_arguments(oi.get('arguments'))
            if clean != oi.get('arguments'):
                oi = dict(oi)
                oi['arguments'] = clean
        out.append(oi)
    return out


def to_responses_input(messages):
    """将聊天格式消息序列转换为 Responses API 的 input item 列表。

    - system/user/assistant 消息 → message item（丢弃 reasoning_content，
      Responses API 不接受回传，thinking 会由模型自动重新生成）
    - assistant 的 tool_calls   → function_call item（拆分到相邻 message 之后）
    - tool 结果                → function_call_output item
    """
    items = []
    for m in messages:
        role = m.get('role')
        if role == db.INSERT_USER_ROLE:
            # 合成注入消息（skill 名单 / OV 块）落库与内存都用该标记，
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
                for oi in _sanitize_output_items(output_items):
                    items.append(oi)
            else:
                # 旧格式（无 output_items）fallback：拆分 message + function_call
                if m.get('content'):
                    items.append({"type": "message", "role": "assistant", "content": m['content']})
                if m.get('reasoning_content'):
                    items.append({"type": "reasoning", "content": [{"type": "reasoning_text", "text": m['reasoning_content']}]})
                for tc in tool_calls:
                    fn = tc.get('function', {}) if isinstance(tc, dict) else tc.function
                    items.append({
                        "type": "function_call",
                        "call_id": tc.get('id') if isinstance(tc, dict) else tc.id,
                        "name": fn.get('name') if isinstance(fn, dict) else fn.name,
                        "arguments": db.sanitize_tool_arguments(fn.get('arguments', '') if isinstance(fn, dict) else fn.arguments),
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


def to_chat_messages(messages):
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
        if role == db.INSERT_USER_ROLE:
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
                                         "arguments": db.sanitize_tool_arguments(fn.get('arguments'))},
                        })
                    else:
                        serialized.append({
                            "id": tc.id,
                            "type": "function",
                            "function": {"name": tc.function.name,
                                         "arguments": db.sanitize_tool_arguments(tc.function.arguments)},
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


def _get_api_url(path):
    """按 base_url 拼接端点路径；base_url 已含该路径时直接使用。

    path 为 'responses' 或 'chat/completions'。
    """
    base_url = (config.DEEPSEEK_BASE_URL or '').rstrip('/')
    if base_url.endswith('/' + path):
        return base_url
    return f"{base_url}/{path}"


def _session_token(session_id):
    """会话 id 的对外令牌：本地 id 是日期时间，直接发送会暴露创建时刻。

    同一会话稳定、不同会话不可预测；32 位小写十六进制满足网关对
    session 头（>=8 字符，仅字母数字连字符下划线）的格式要求。
    """
    if not session_id:
        return ''
    return hashlib.sha256(f'shell-tool:{session_id}'.encode('utf-8')).hexdigest()[:32]


def _get_headers(session_id=None):
    """构造请求头：鉴权 + UA + 会话标识 + 自定义请求头。

    自定义头来自 config.LLM_EXTRA_HEADERS（任意 k=v，含 x-*），供网关路由 / 归因 /
    灰度按需附加；值里的 {session} 会替换成当前会话 id 的哈希令牌。显式配置的键
    优先级最高，因此可以用空值覆盖掉服务商默认带出的头。
    """
    api_key = config.DEEPSEEK_API_KEY
    if not api_key:
        raise ValueError("DEEPSEEK_API_KEY 未设置")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    if config.LLM_USER_AGENT:
        headers['User-Agent'] = config.LLM_USER_AGENT
    token = _session_token(session_id)
    if config.LLM_SESSION_HEADER and token:
        headers[config.LLM_SESSION_HEADER] = token
    for name, value in config.LLM_EXTRA_HEADERS.items():
        # 空值 = 删除该头（含服务商默认带出的会话头）
        if value == '':
            headers.pop(name, None)
            continue
        headers[name] = value.replace('{session}', token)
    return headers


# 瞬时错误状态码（限流 / 服务过载 / 网关抖动）：自动重试
_TRANSIENT_STATUS = (429, 500, 502, 503, 504)
# 瞬时错误最大尝试次数（含首次；默认 4 次，退避 2s/4s/8s）。0/1 = 不重试。
MAX_API_ATTEMPTS = max(1, int(os.environ.get('MAX_API_ATTEMPTS', '4')))


def _extract_api_message(body, fallback):
    """从错误响应体提取可读信息：优先 JSON 的 error.message，退回原文截断 / 异常串。

    DeepSeek 过载时返回 {"error":{"message":"Service is too busy. ..."}}，
    直接透传原文比让用户面对整段 JSON 更容易看懂。
    """
    try:
        err = json.loads(body).get('error')
        if isinstance(err, dict) and err.get('message'):
            return err['message']
    except (ValueError, AttributeError):
        pass
    return (body or '').strip()[:300] or fallback


def _post_stream(path, headers, payload):
    """发起流式 POST 并返回响应对象。

    - 网关不支持 stream_options 时去掉该字段重试一次
    - 429/5xx 等瞬时错误（限流、服务过载）按指数退避自动重试，
      每次重试在终端打印警告；重试耗尽后抛出带可读原因的 RuntimeError
    """
    url = _get_api_url(path)
    for attempt in range(1, MAX_API_ATTEMPTS + 1):
        try:
            resp = requests.post(url, headers=headers, json=payload, stream=True,
                                 timeout=(15, 600))
            resp.raise_for_status()
            return resp
        except requests.exceptions.HTTPError as e:
            body = ''
            if e.response is not None:
                try:
                    body = e.response.text or ''
                except Exception:
                    body = ''
            status = e.response.status_code if e.response is not None else '?'
            if 'stream_options' in body.lower() and 'stream_options' in payload:
                payload.pop('stream_options', None)
                continue
            # 瞬时错误（限流/过载）→ 指数退避重试；最后一次不再等
            if status in _TRANSIENT_STATUS and attempt < MAX_API_ATTEMPTS:
                delay = 2 ** attempt
                events.ev_warning(
                    f"API {status}（服务繁忙/限流），{delay}s 后自动重试"
                    f"（第 {attempt}/{MAX_API_ATTEMPTS - 1} 次）",
                    code="api_retry")
                time.sleep(delay)
                continue
            raise RuntimeError(f"API {status}: {_extract_api_message(body, str(e))}")
        except requests.exceptions.Timeout:
            raise RuntimeError("API 请求超时，请稍后重试")
        except requests.exceptions.ConnectionError:
            raise RuntimeError("API 连接失败，请检查网络")
        except requests.exceptions.RequestException as e:
            raise RuntimeError(f"API 请求异常: {str(e)}")
    raise RuntimeError("API 请求失败")


def _iter_sse(resp):
    """逐条解析 SSE 的 data: 行，产出已解析的字典事件；遇 [DONE] 结束。"""
    for line in resp.iter_lines(decode_unicode=False):
        if not line:
            continue
        text = line.decode("utf-8", errors="replace")
        if not text.startswith("data:"):
            continue
        data_str = text[5:].strip()
        if data_str == "[DONE]":
            break
        try:
            yield json.loads(data_str)
        except json.JSONDecodeError:
            continue


def _uget(obj, key, default=None):
    """统一读取字段：兼容 dict 与对象两种承载（SDK 已移除，主要是 dict）。"""
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _normalize_usage(usage):
    """把 Responses API 的 usage 归一化为聊天格式属性对象（兼容 print_usage_stats）

    入参可能是 dict（原生 requests 解析）或对象（历史路径），统一用 _uget 读取。
    """
    if not usage:
        return None
    input_tokens = _uget(usage, 'input_tokens', 0) or 0
    output_tokens = _uget(usage, 'output_tokens', 0) or 0

    cached = 0
    input_details = _uget(usage, 'input_tokens_details')
    if input_details is not None:
        cached = _uget(input_details, 'cached_tokens', 0) or 0

    reasoning_tokens = 0
    output_details = _uget(usage, 'output_tokens_details')
    if output_details is not None:
        reasoning_tokens = _uget(output_details, 'reasoning_tokens', 0) or 0

    return SimpleNamespace(
        prompt_tokens=input_tokens,
        completion_tokens=output_tokens,
        prompt_cache_hit_tokens=cached,
        prompt_cache_miss_tokens=input_tokens - cached,
        total_tokens=input_tokens + output_tokens,
        reasoning_tokens=reasoning_tokens,
    )


def _normalize_chat_usage(usage):
    """把 Chat Completions 的 usage 归一化为聊天格式属性对象（兼容 print_usage_stats）

    兼容两种缓存字段表达：
    - DeepSeek 直出 prompt_cache_hit_tokens / prompt_cache_miss_tokens
    - OpenAI 标准 prompt_tokens_details.cached_tokens（miss = input - cached）
    """
    if not usage:
        return None
    input_tokens = _uget(usage, 'prompt_tokens', 0) or 0
    output_tokens = _uget(usage, 'completion_tokens', 0) or 0

    hit = _uget(usage, 'prompt_cache_hit_tokens')
    miss = _uget(usage, 'prompt_cache_miss_tokens')
    if hit is None:
        cached = 0
        input_details = _uget(usage, 'prompt_tokens_details')
        if input_details is not None:
            cached = _uget(input_details, 'cached_tokens', 0) or 0
        hit = cached
        miss = input_tokens - cached
    else:
        hit = hit or 0
        if miss is None:
            miss = input_tokens - hit

    reasoning_tokens = 0
    output_details = _uget(usage, 'completion_tokens_details')
    if output_details is not None:
        reasoning_tokens = _uget(output_details, 'reasoning_tokens', 0) or 0

    return SimpleNamespace(
        prompt_tokens=input_tokens,
        completion_tokens=output_tokens,
        prompt_cache_hit_tokens=hit,
        prompt_cache_miss_tokens=miss,
        total_tokens=_uget(usage, 'total_tokens') or (input_tokens + output_tokens),
        reasoning_tokens=reasoning_tokens,
    )


_USAGE_FIELDS = (
    'prompt_tokens',
    'completion_tokens',
    'prompt_cache_hit_tokens',
    'prompt_cache_miss_tokens',
    'total_tokens',
    'reasoning_tokens',
)


def _add_usage(total, usage):
    """把单次请求的 usage 逐项累加到总计，返回覆盖整轮对话的总用量。

    工具调用循环中每次请求都会返回各自独立的 usage，首次调用创建累计对象，
    之后每轮相加，避免只保留最后一次请求、导致统计与官方账单对不上。
    """
    if usage is None:
        return total
    if total is None:
        total = SimpleNamespace(**{f: 0 for f in _USAGE_FIELDS})
    for f in _USAGE_FIELDS:
        setattr(total, f, getattr(total, f, 0) + (getattr(usage, f, 0) or 0))
    return total


def _set_context_metrics(total_usage, usage):
    """把最近一次请求的窗口水位挂到累计 usage 上，供末尾展示。"""
    if total_usage is None or usage is None:
        return total_usage
    snap = context_window.context_snapshot(
        getattr(usage, 'prompt_tokens', 0) or 0,
        getattr(usage, 'completion_tokens', 0) or 0,
    )
    total_usage.context_used_tokens = snap['used']
    total_usage.context_window_tokens = snap['limit']
    total_usage.context_percent = snap['percent']
    return total_usage


def _maybe_context_hint(messages, usage, session_id, ov_session_id,
                        new_history_messages, extra_messages=None):
    """达到水位时复用 insert_user 注入压缩提醒；同一水位带只提醒一次。"""
    if usage is None or config.CONTEXT_COMPACT_THRESHOLD <= 0:
        return False
    snap = context_window.context_snapshot(
        getattr(usage, 'prompt_tokens', 0) or 0,
        getattr(usage, 'completion_tokens', 0) or 0,
        context_window.estimate_messages_tokens(extra_messages or []),
    )
    if not context_window.hint_due(messages, snap):
        return False
    hint_msg = {
        "role": db.INSERT_USER_ROLE,
        "content": context_window.build_hint(snap),
    }
    messages.append(hint_msg)
    new_history_messages.append(hint_msg)
    _persist(session_id, ov_session_id, [hint_msg])
    events.ev_warning(
        f"上下文约 {snap['percent'] * 100:.1f}%"
        f"（{snap['used']:,}/{snap['limit']:,} tokens），"
        "已提示模型调用 compress_context",
        code="context_compact_hint",
    )
    return True


# ===== 硬水位自动压缩 =====
_COMPRESS_MAX_CHARS = 60000


def _build_todo_attach_message(session_id):
    """按当前 todo 状态生成独立 <todo> 消息；空清单返回 None。"""
    if not session_id:
        return None
    try:
        from .tools.work_state import todo_block_for_session
        block, _version = todo_block_for_session(session_id)
    except Exception:
        block = None
    if not block:
        return None
    return {"role": db.INSERT_USER_ROLE, "content": block}


def _latest_todo_block_content(messages):
    """返回 messages 中最新一条 <todo> 块的内容；没有返回 None。

    按内容识别（role=insert_user 且以 '<todo version=' 开头），
    因此从数据库重放回来的历史块同样能被识别。
    """
    for m in reversed(messages or []):
        if context_window.is_todo_block_message(m):
            return m.get("content") or ""
    return None


def _attach_todo_block(messages, session_id, ov_session_id=None, msg=None):
    """把当前 todo 块作为独立消息追加到请求尾部并按原样落库。

    - 与 messages 中最新已存在的 todo 块内容一致时不重复追加；
    - 新追加的块与模型实际看到的内容逐字节一致，经 _persist 落库为
      role=insert_user 消息，保持与 assistant/tool 消息的交错顺序，
      使下一轮 db.load_messages 能完整重放。
    返回本次新追加的消息（None 表示无需追加）。
    """
    if msg is None:
        msg = _build_todo_attach_message(session_id)
    if not msg:
        return None
    if _latest_todo_block_content(messages) == msg["content"]:
        return None
    messages.append(msg)
    _persist(session_id, ov_session_id, [msg])
    return msg


def _compress_messages_in_place(messages, summary_text, reason, snap,
                                session_id, ov_session_id, new_history_messages,
                                mode="local", persist=True):
    """重建 messages 并在需要时持久化交接文档（供当前轮与下次调用恢复）。

    重建会丢弃全部旧 todo 块消息，并为当前 todo 预留预算后重新附加/落库；本地确定性
    兜底摘要（mode=local）只作用于当前内存上下文，不生成摘要版本、不写正式文档。
    """
    summary_text = (summary_text or "").strip()
    if not summary_text:
        return None
    if len(summary_text) > _COMPRESS_MAX_CHARS:
        summary_text = (summary_text[:_COMPRESS_MAX_CHARS].rstrip()
                        + "\n…（超出上限，已截断）")

    uid = None
    if persist and session_id and mode == "local":
        # 兼容旧测试/调用：save_handoff 不再创建摘要版本或 chat_messages 记录
        try:
            uid, _chars = db.save_handoff(session_id, summary_text)
        except Exception as e:
            events.ev_warning(
                f"自动压缩摘要已生效，但持久化交接文档失败：{e}",
                code="context_compress_save_failed", silent=True)

    before_count = len(messages)
    before_snap = snap or context_window.snapshot_for_context(
        messages, usage=None)
    meta = {
        "mode": mode,
        "reason": reason,
        "trigger_percent": round(float(before_snap.get("percent", 0)), 4),
    }
    todo_msg = _build_todo_attach_message(session_id)
    new_messages = context_window.rebuild_messages(
        messages, summary_text, reason=reason, meta=meta,
        limit=before_snap.get("limit"),
        extra_messages=[todo_msg] if todo_msg else None)
    # 原地替换：调用方持有的 messages 列表引用同步更新
    messages[:] = new_messages
    # 压缩重建后旧 todo 块已随旧消息丢弃，重新附加当前 todo（独立消息并按原样落库）
    if todo_msg:
        _attach_todo_block(messages, session_id, ov_session_id, msg=todo_msg)
    after_snap = context_window.snapshot_for_context(messages, usage=None)

    if reason == "manual":
        msg = (
            "已按 compress_context 交接文档压缩当前上下文：%d → %d 条消息，"
            "估算 %d tokens（%.1f%%）"
            % (before_count, len(messages), after_snap["used"],
               after_snap["percent"] * 100))
        code = "context_manual_compressed"
    else:
        msg = (
            "上下文达到硬水位 %.0f%%（约 %d tokens），已自动压缩（本地规则）："
            "%d → %d 条消息，现约 %d tokens（%.1f%%）"
            % (float(getattr(config, "CONTEXT_HARD_PERCENT", 0.50)) * 100,
               int(before_snap.get("used", 0)),
               before_count, len(messages), after_snap["used"],
               after_snap["percent"] * 100))
        code = "context_auto_compressed"
    events.ev_warning(msg, code=code)
    return {
        "uid": uid,
        "mode": mode,
        "before_count": before_count,
        "after_count": len(messages),
        "after_tokens": after_snap["used"],
        "summary": summary_text,
    }


def _inject_hard_reminder(messages, snap, session_id, ov_session_id,
                          new_history_messages):
    """把硬水位压缩指令作为 insert_user 注入主对话，让主模型自己调用 compress_context。"""
    hint_msg = {
        "role": db.INSERT_USER_ROLE,
        "content": context_window.build_hard_hint(snap),
    }
    messages.append(hint_msg)
    if new_history_messages is not None:
        new_history_messages.append(hint_msg)
    _persist(session_id, ov_session_id, [hint_msg])
    events.ev_warning(
        f"上下文约 {snap['percent'] * 100:.1f}%"
        f"（{snap['used']:,}/{snap['limit']:,} tokens）已达硬水位，"
        "已注入 compress_context 压缩指令",
        code="context_hard_watermark",
    )
    return hint_msg


async def _maybe_auto_compress(messages, usage, session_id, ov_session_id,
                               new_history_messages, extra_messages=None,
                               state=None, allow_remind=True):
    """硬水位检查点处理，返回 "compressed" / "reminded" / None。

    首次达到硬水位时不再另起独立模型摘要请求，而是向主对话注入压缩指令，
    由主模型调用 compress_context 走当前轮 manual handoff 链路；
    若已提醒过（同一水位带只提醒一次）或调用方不允许再次提醒（收尾检查点），
    仍未压缩则回退到确定性本地摘要 + 截断，确保硬上限兜底。
    """
    snap = context_window.snapshot_for_context(
        messages, usage=usage, extra_messages=extra_messages)
    if not context_window.hard_due(snap):
        return None
    if state is None:
        state = {}
    if not state.get("reminded") and allow_remind:
        _inject_hard_reminder(messages, snap, session_id, ov_session_id,
                              new_history_messages)
        state["reminded"] = True
        return "reminded"
    summary = context_window.build_local_summary(messages, snap=snap)
    if not summary.strip():
        return None
    _compress_messages_in_place(
        messages, summary, reason="auto", snap=snap,
        session_id=session_id, ov_session_id=ov_session_id,
        new_history_messages=new_history_messages, mode="local", persist=True)
    state["reminded"] = False
    return "compressed"


def _find_compress_handoff(assistant_msg, tool_results, session_id=None):
    """从本轮工具结果里找出显式请求压缩的摘要正文。

    优先读取 compress_context 返回信封中的 requested_compress / summary_version
    显式标记（不再靠扫描工具名和消息内容）；旧格式结果（仅有 saved/uid）保留
    兼容回退。
    """
    explicit = None
    legacy_uid = None
    for tr in tool_results or []:
        if not isinstance(tr, dict) or tr.get("role") != "tool":
            continue
        try:
            env = json.loads(tr.get("content") or "")
        except (ValueError, TypeError):
            continue
        if not isinstance(env, dict) or env.get("status") != "ok":
            continue
        result = env.get("result") or {}
        if not isinstance(result, dict):
            continue
        if result.get("requested_compress") or result.get("compress_requested"):
            explicit = result
        elif result.get("saved") and result.get("uid") and "summary_version" not in result:
            legacy_uid = result.get("uid")
    if explicit is not None:
        text = None
        thread_id = explicit.get("thread_id")
        version = explicit.get("summary_version")
        if thread_id and version:
            try:
                row = db.get_summary_version(thread_id, version)
                if row:
                    text = row.get("content")
            except Exception:
                text = None
        if not text:
            uid = explicit.get("summary_uid") or explicit.get("uid")
            if uid:
                content = db.get_message_content(uid)
                if not content:
                    try:
                        from .tools import handoff as handoff_mod
                        content = handoff_mod.get_last_saved_text(
                            uid=uid, session_id=session_id)
                    except Exception:
                        content = None
                if content:
                    text = content
        if text:
            text = str(text).strip()
            if text.startswith(db.HANDOFF_OPEN):
                text = text[len(db.HANDOFF_OPEN):].strip()
            if text.endswith(db.HANDOFF_CLOSE):
                text = text[:-len(db.HANDOFF_CLOSE)].rstrip()
            if text:
                return text

    if not legacy_uid:
        return None
    content = db.get_message_content(legacy_uid) if legacy_uid else None
    if not content:
        try:
            from .tools import handoff as handoff_mod
            content = handoff_mod.get_last_saved_text(
                uid=legacy_uid, session_id=session_id)
        except Exception:
            content = None
    if not content:
        return None
    text = str(content).strip()
    if text.startswith(db.HANDOFF_OPEN):
        text = text[len(db.HANDOFF_OPEN):].strip()
    if text.endswith(db.HANDOFF_CLOSE):
        text = text[:-len(db.HANDOFF_CLOSE)].rstrip()
    return text or None


def _apply_manual_handoff(messages, summary_text, snap, session_id,
                          ov_session_id, new_history_messages):
    """模型主动调用 compress_context 成功：当前轮内立即用交接文档重建上下文。"""
    return _compress_messages_in_place(
        messages, summary_text, reason="manual", snap=snap,
        session_id=session_id, ov_session_id=ov_session_id,
        new_history_messages=new_history_messages, mode="manual",
        persist=False)


async def stream_responses_api(messages, session_id=None):
    """调用 Responses API 流式接口，返回 (content, reasoning, tool_calls, output_items, usage)

    tool_calls 为聊天格式 dict 列表（兼容 DB 存储与 process_tool_calls），
    output_items 为服务端 output 中可回传 items 的原始顺序序列
    （message/reasoning/web_search_call/function_call，按原文回传），
    usage 为聊天格式属性对象（prompt_tokens/completion_tokens/...）。
    会话标识通过请求头携带（如 OpenCode 系 /responses 模型）。
    """
    instructions, input_items = _split_instructions(messages)

    if config.DEBUG_SEND_SEQ:
        _dbg = []
        for _m in input_items:
            _role = _m.get('role', _m.get('type', '?'))
            _blob = json.dumps(_m, ensure_ascii=False, sort_keys=True)
            _dbg.append(f"{_role}:{hashlib.md5(_blob.encode()).hexdigest()[:6]}")
        print("DBGSEQ> " + " | ".join(_dbg))

    payload = {
        "model": config.DEEPSEEK_MODEL,
        "input": input_items,
        "tools": to_responses_tools(TOOLS),
        "tool_choice": "auto",
        "stream": True,
    }
    # system 消息需通过 instructions 参数传回（Responses API 会插入为首条 system 消息）
    if instructions:
        payload["instructions"] = instructions
    resp = _post_stream('responses', _get_headers(session_id), payload)

    content = ""
    reasoning = ""
    usage = None
    output_items = []
    search_header_shown = False
    # output_index → 累积中的 function_call
    fc_by_idx = {}

    live_reasoning = LiveReasoning().start()
    live_md = None  # 思考结束后再启动

    for ev in _iter_sse(resp):
        ctype = ev.get('type', '')

        if ctype == 'response.output_item.added':
            item = ev.get('item') or {}
            itype = item.get('type')
            if itype == 'function_call':
                idx = ev.get('output_index')
                fc_by_idx[idx] = {
                    'id': item.get('call_id'),
                    'name': item.get('name'),
                    'arguments': '',
                }
            elif itype == 'web_search_call':
                events.ev_search("call", item.get('id', ''), first=not search_header_shown)
                search_header_shown = True

        elif ctype.startswith('response.web_search_call.'):
            events.ev_search(ctype.split('.')[-1])

        elif ctype == 'response.function_call_arguments.delta':
            idx = ev.get('output_index')
            if idx in fc_by_idx:
                fc_by_idx[idx]['arguments'] += ev.get('delta', '') or ''

        elif ctype in ('response.reasoning_text.delta', 'response.reasoning_summary_text.delta'):
            # reasoning_text：DeepSeek 官方 Responses API 输出思维链正文；
            # reasoning_summary_text：LiteLLM 等网关把思维链放在 reasoning.summary 里（摘要文本）。
            # 两者语义相同（模型的思考过程），统一累积并流式渲染。
            delta = ev.get('delta', '') or ''
            if delta:
                reasoning += delta
                live_reasoning.feed(delta)

        elif ctype in ('response.reasoning_text.done', 'response.reasoning_summary_text.done'):
            # 兜底：个别网关不逐字发送 delta，只在 done 里给完整文本
            delta = ev.get('text', '') or ''
            if delta and not reasoning:
                reasoning = delta
                live_reasoning.feed(delta)

        elif ctype == 'response.output_text.delta':
            delta = ev.get('delta', '') or ''
            if delta:
                content += delta
                if live_md is None:
                    # 思考结束，切换到 Markdown 渲染
                    live_reasoning.finish()
                    if reasoning:
                        events.ev_reasoning_header()
                    live_md = LiveMarkdown().start()
                live_md.feed(delta)

        elif ctype == 'response.completed':
            final = ev.get('response') or {}
            usage = _normalize_usage(final.get('usage'))
            output_items = _extract_output_items(final.get('output'))

        elif ctype == 'response.failed':
            err_obj = (ev.get('response') or {}).get('error') or {}
            if isinstance(err_obj, dict):
                err = err_obj.get('message', '') or str(err_obj)
            else:
                err = str(err_obj)
            raise RuntimeError(f"Responses API 请求失败: {err}")

    # 流式结束，关闭 Live 渲染
    if live_md is not None:
        live_md.finish()
    else:
        live_reasoning.finish()

    tool_calls = []
    for idx in sorted(k for k in fc_by_idx if k is not None):
        fc = fc_by_idx[idx]
        tool_calls.append({
            "id": fc['id'],
            "type": "function",
            "function": {"name": fc['name'], "arguments": fc['arguments']},
        })

    return content, reasoning, tool_calls, output_items, usage


def _delta_reasoning(delta):
    """读取思考增量：DeepSeek 返回 reasoning_content，部分网关（LiteLLM / vLLM / SGLang）
    返回 reasoning；兼容 dict 与对象两种承载"""
    if isinstance(delta, dict):
        return delta.get('reasoning_content') or delta.get('reasoning') or ''
    value = getattr(delta, 'reasoning_content', None)
    if value is None:
        value = getattr(delta, 'reasoning', None)
    if value is None:
        extra = getattr(delta, 'model_extra', None) or {}
        value = extra.get('reasoning_content') or extra.get('reasoning')
    return value or ''


async def stream_chat_completions(messages, session_id=None):
    """调用 OpenAI 兼容 Chat Completions 流式接口（OpenCode Zen / OpenCode Go 等）。

    返回签名与 stream_responses_api 完全一致，便于上层工具循环无差别复用：
    - tool_calls 为聊天格式 dict 列表（跨 delta 按 index 聚合）
    - output_items 恒为空列表（Chat Completions 无服务端 output items 概念）
    - usage 已归一化为聊天格式属性对象
    会话标识通过请求头携带（config.LLM_SESSION_HEADER，如 x-opencode-session）。
    """
    chat_messages = to_chat_messages(messages)

    payload = {
        "model": config.DEEPSEEK_MODEL,
        "messages": chat_messages,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    tools = to_chat_tools(TOOLS)
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"

    if config.DEBUG_SEND_SEQ:
        _dbg = []
        for _m in chat_messages:
            _blob = json.dumps(_m, ensure_ascii=False, sort_keys=True)
            _dbg.append(f"{_m.get('role', '?')}:{hashlib.md5(_blob.encode()).hexdigest()[:6]}")
        print("DBGSEQ> " + " | ".join(_dbg))

    resp = _post_stream('chat/completions', _get_headers(session_id), payload)

    content = ""
    reasoning = ""
    usage = None
    tool_acc = {}  # index → {'id', 'name', 'arguments'}

    live_reasoning = LiveReasoning().start()
    live_md = None  # 思考结束后再启动

    for chunk in _iter_sse(resp):
        chunk_usage = chunk.get('usage')
        if chunk_usage is not None:
            usage = _normalize_chat_usage(chunk_usage)

        choices = chunk.get('choices') or []
        if not choices:
            continue
        delta = choices[0].get('delta') or {}

        r = _delta_reasoning(delta)
        if r:
            reasoning += r
            live_reasoning.feed(r)

        dcontent = delta.get('content')
        if dcontent:
            content += dcontent
            if live_md is None:
                # 思考结束，切换到 Markdown 渲染
                live_reasoning.finish()
                if reasoning:
                    events.ev_reasoning_header()
                live_md = LiveMarkdown().start()
            live_md.feed(dcontent)

        for tc in (delta.get('tool_calls') or []):
            idx = tc.get('index', 0)
            slot = tool_acc.setdefault(idx, {'id': None, 'name': '', 'arguments': ''})
            if tc.get('id'):
                slot['id'] = tc['id']
            fn = tc.get('function') or {}
            if fn.get('name'):
                slot['name'] = fn['name']
            if fn.get('arguments'):
                slot['arguments'] += fn['arguments']

    # 流式结束，关闭 Live 渲染
    if live_md is not None:
        live_md.finish()
    else:
        live_reasoning.finish()

    tool_calls = []
    for idx in sorted(k for k in tool_acc if k is not None):
        fc = tool_acc[idx]
        tool_calls.append({
            "id": fc['id'],
            "type": "function",
            "function": {"name": fc['name'], "arguments": fc['arguments']},
        })

    return content, reasoning, tool_calls, [], usage


async def stream_llm(messages, session_id=None):
    """按 config.DEEPSEEK_API_TYPE 分发到对应协议的流式实现：

    responses = DeepSeek 官方 Responses API；chat = OpenAI 兼容 Chat Completions。
    两者返回签名一致，上层工具调用循环无需感知协议差异。
    """
    if config.DEEPSEEK_API_TYPE == 'chat':
        return await stream_chat_completions(messages, session_id=session_id)
    return await stream_responses_api(messages, session_id=session_id)


def _extract_output_items(output):
    """从最终 response.output 提取全部可回传 items（message/reasoning/web_search_call/function_call），
    保持原始交错顺序。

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


def _split_instructions(messages):
    """把第一条 system 消息提取为 instructions 参数，其余转为 input items"""
    input_items = to_responses_input(messages)
    instructions = None
    if input_items and input_items[0].get('role') == 'system':
        instructions = input_items.pop(0)['content']
    return instructions, input_items


def build_assistant_msg(content, reasoning, tool_calls_list, output_items=None):
    """构建可序列化的 assistant 消息（兼容 dict 与对象两种 tool_calls）

    output_items 为服务端原始输出序列，下一轮回传时优先原样透传（保证顺序与原文）。
    """
    msg = {"role": "assistant", "content": content if content else ""}
    if reasoning:
        msg["reasoning_content"] = reasoning
    if output_items:
        msg["output_items"] = _sanitize_output_items(output_items)
    if tool_calls_list:
        serialized = []
        for tc in tool_calls_list:
            if isinstance(tc, dict):
                fn = tc.get('function', {})
                serialized.append({
                    "id": tc.get("id"),
                    "type": "function",
                    "function": {
                        "name": fn.get("name"),
                        "arguments": db.sanitize_tool_arguments(fn.get("arguments")),
                    }
                })
            else:
                serialized.append({
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.function.name,
                        "arguments": db.sanitize_tool_arguments(tc.function.arguments)
                    }
                })
        msg["tool_calls"] = serialized
    return msg


def _reminder(tag, text):
    """把运行时注入内容统一包进 <system-reminder><tag>…</tag></system-reminder>。"""
    return f"<system-reminder>\n<{tag}>\n{text}\n</{tag}>\n</system-reminder>"


# 工具轮预算耗尽时注入给模型的强制收尾提示（仅 MAX_TOOL_ROUNDS > 0 时使用）
FORCE_FINAL_WARNING = _reminder(
    "user_warning",
    "本轮已达到工具调用次数上限，请不要再调用工具，直接基于已有信息给出最终回答。",
)

# 工具轮数较多时的软提醒：只建议先总结，不限制后续调用（config.TOOL_ROUNDS_HINT）
TOOL_ROUNDS_HINT_TEXT = (
    "本轮已连续执行 {n} 轮工具调用。若现有信息已足够回答，可以先给出阶段性总结或最终回答；"
    "若还需要继续调用工具，照常继续即可，不设上限。"
)


def _persist(session_id, ov_session_id, msgs):
    """统一持久化出口：写本地库 + 同步 OV 会话，保证每条消息只落一次。

    OV 会话同步（openviking_capture）由 config.OV_CAPTURE 控制，未开启时不执行；
    本地入库不受影响。
    """
    if session_id:
        db.append_messages(session_id, msgs)
    if config.OV_CAPTURE and ov_session_id:
        openviking_capture(ov_session_id, msgs)


def _inject_background(messages, session_id, ov_session_id, new_history_messages=None):
    """把 skill 留下的后台事件（core/notify.py）注入上下文并落库。

    只注入摘要（id / state / exit_code / 耗时 / 日志路径），日志正文一律不给——
    要看就自己调 skill(nohup_run, {action:log})，否则长任务的几万行输出会直接吃掉上下文。
    返回注入的条数（0 表示没有待处理事件）。
    """
    block = notify.take(session_id)
    if not block:
        return 0
    msg = {"role": db.INSERT_USER_ROLE, "content": block}
    messages.append(msg)
    if new_history_messages is not None:
        new_history_messages.append(msg)
    _persist(session_id, ov_session_id, [msg])
    events.ev_warning("已注入后台任务状态更新", code="background_task", silent=True)
    return 1


async def chat_completion_with_tools(messages, session_id=None, ov_session_id=None):
    """工具调用循环（协议无关，底层为 requests 流式请求）：

      请求 1.1  输入[工具, 问题1]      → 输出 思维链1.1 + 工具调用1.1
      请求 1.2  输入[工具, 问题1, 思维链1.1, 工具调用1.1, 调用结果1.1]
                                   → 输出 思维链1.2 + 回答1

      工具只在开始时批量调用一次，
      一次拿到的所有工具调用并行执行（asyncio 并发，无同步屏障），
      结果一次性回传，之后直接输出最终回答。
      若模型在最终回答轮仍请求调用工具（依赖链场景），可继续执行：
      MAX_TOOL_ROUNDS = 0 时不设上限，> 0（默认 12）时超出预算强制基于已有结果作答；
      轮数累计到 TOOL_ROUNDS_HINT（默认 60，配 0 不限轮数时用来提醒工具用得过度）
      时只注入一条「可先总结」的软提醒，不限制调用。

      返回: (content, reasoning, total_usage, assistant_msg, all_tool_results, new_history_messages)
      total_usage 为整轮对话内所有请求 usage 的累计值，用于准确的 token/费用统计。
    """
    # 累计整轮对话（含所有工具轮）的 token 用量
    total_usage = None

    # todo 块按原样落库并随历史重放；不再每轮剥离内存附加层。
    # 注入逻辑按 messages 中最新的 <todo> 块内容决定是否追加，避免重复。

    # ---- 轮次开始：排空 skill 留下的后台事件（跨轮，主战场就在这里）----
    # 场景：上一轮 run 出去的长任务跑完了，用户这次开口时模型应该直接看到结果，
    # 而不是等它自己想起来去 status。取走即消费，不会重复注入。
    _inject_background(messages, session_id, ov_session_id)

    # ---- 请求前硬水位检查：历史本身已超过硬水位时注入压缩指令/本地兜底 ----
    hard_state = {"reminded": False}
    early_history = []
    _attach_todo_block(messages, session_id, ov_session_id)
    await _maybe_auto_compress(
        messages, None, session_id, ov_session_id, early_history,
        state=hard_state)

    # ---- 请求 1.1：工具 + 问题 → 思维链 + 工具调用 ----
    content, reasoning, tool_calls, output_items, usage = await stream_llm(messages, session_id=session_id)
    total_usage = _set_context_metrics(_add_usage(total_usage, usage), usage)
    web_search_calls = [oi for oi in output_items if oi.get('type') == 'web_search_call']
    assistant_msg = build_assistant_msg(content, reasoning, tool_calls, output_items)

    # 无工具调用 → 直接返回最终回答（先落库，避免简单问答的回复丢失）
    if not tool_calls and not web_search_calls:
        _persist(session_id, ov_session_id, [assistant_msg])
        # 压缩提醒走 insert_user；本轮无工具轮，提醒留给下一轮模型看到
        no_tool_history = list(early_history) + [assistant_msg]
        source = list(messages) + [assistant_msg]
        compressed = await _maybe_auto_compress(
            source, usage, session_id, ov_session_id, no_tool_history,
            state=hard_state, allow_remind=False)
        if compressed == "compressed":
            messages[:] = source
        else:
            _maybe_context_hint(messages, usage, session_id, ov_session_id,
                                no_tool_history)
        return content, reasoning, total_usage, assistant_msg, [], no_tool_history

    all_tool_results = []
    new_history_messages = list(early_history)
    tool_rounds = 0
    forced_final = False

    while tool_calls or web_search_calls:
        tool_rounds += 1
        if config.MAX_TOOL_ROUNDS > 0 and tool_rounds > config.MAX_TOOL_ROUNDS:
            # 工具预算耗尽（0=不限制）→ 强制转入最终回答
            forced_final = True
            break

        events.ev_tool_round(tool_rounds, len(tool_calls), len(web_search_calls))

        # 一次并发执行本轮全部 function 调用（异步无同步屏障），结果一次性回传；
        # web_search_call 由服务端自动执行，仅随 assistant 消息原样回传供恢复结果
        tool_results = await process_tool_calls(tool_calls, session_id=session_id)
        all_tool_results.extend(tool_results)

        new_history_messages.append(assistant_msg)
        new_history_messages.extend(tool_results)
        messages.append(assistant_msg)
        messages.extend(tool_results)
        _persist(session_id, ov_session_id, [assistant_msg] + tool_results)

        # ---- 中途插话：整批工具结果落库之后才取用 ----
        # 落点硬约束（改之前先读 core/interject.py）：必须在整批 tool 结果之后，
        # 夹在两条并行 tool 结果中间会留下没有 output 的孤立 function_call，历史直接 400。
        # 插话按「新任务」处理：落地后工具预算重置，否则剩两轮时插进来的要求来不及做。
        drained = interject.drain() if interject.enabled() else []
        if drained:
            for token, text in drained:
                imsg = {"role": db.INSERT_USER_ROLE, "content": interject.wrap(text)}
                messages.append(imsg)
                new_history_messages.append(imsg)
                _persist(session_id, ov_session_id, [imsg])
                interject.ack(token)          # 落库之后才回执，父进程才敢说「已插入」
            tool_rounds = 0
            events.ev_warning(f"已把 {len(drained)} 条中途插话递进上下文，工具预算重置",
                              code="interjected", silent=True)

        # ---- 后台事件：本轮跑到一半，之前 run 的任务完成了 ----
        _inject_background(messages, session_id, ov_session_id, new_history_messages)

        # ---- 模型主动 compress_context：当前轮内立即生效 ----
        # 工具已成功把交接文档落库，这里回读摘要并重建内存 messages，
        # 不必等到下一轮用户请求；当前工具结果仍保留在尾部，任务继续完成。
        manual_summary = _find_compress_handoff(
            assistant_msg, tool_results, session_id=session_id)
        compressed = False
        hard_action = None
        step_extra = list(tool_results)
        if manual_summary:
            manual_snap = context_window.snapshot_for_context(messages, usage=usage)
            _apply_manual_handoff(
                messages, manual_summary, manual_snap, session_id,
                ov_session_id, new_history_messages)
            compressed = True
            hard_state["reminded"] = False
        else:
            # todo 状态若在本轮工具调用中变化，下一次模型请求前追加一个新的独立块
            todo_new = _attach_todo_block(messages, session_id, ov_session_id)
            if todo_new:
                step_extra.append(todo_new)
            # ---- 硬水位：首次注入 compress_context 指令，已提醒仍未压缩则本地兜底 ----
            hard_action = await _maybe_auto_compress(
                messages, usage, session_id, ov_session_id,
                new_history_messages, extra_messages=step_extra,
                state=hard_state)
            if hard_action == "compressed":
                compressed = True
        if compressed:
            # 替换后旧 usage 已不再代表新上下文，重置基线，等下一次响应重新计算
            usage = None
            _attach_todo_block(messages, session_id, ov_session_id)
        elif hard_action != "reminded":
            # ---- 压缩软提醒：达到阈值时复用 insert_user 注入提醒 ----
            _maybe_context_hint(messages, usage, session_id, ov_session_id,
                                new_history_messages, extra_messages=step_extra)

        # ---- 每步召回：工具结果回来后，基于完整批次重新检索相关记忆并注入 ----
        # 对齐官方 pre-step recall：query 含工具结果，下一次模型调用即带上新线索
        # 由 config.OV_INJECT 控制（step/both 时启用）
        if config.OV_INJECT in ('step', 'both'):
            step_recall = openviking_load_context(messages, session_id=session_id)
            if step_recall:
                recall_msg = {"role": db.INSERT_USER_ROLE, "content": wrap_recall_block(step_recall)}
                messages.append(recall_msg)
                _persist(session_id, ov_session_id, [recall_msg])

        # ---- 软提醒：轮数较多时建议先总结，但不限制、不终结 ----
        # 到点与之后每次满 TOOL_ROUNDS_HINT 轮各提醒一次，避免每轮刷屏
        hint = config.TOOL_ROUNDS_HINT
        if hint > 0 and tool_rounds >= hint and tool_rounds % hint == 0:
            hint_msg = {
                "role": db.INSERT_USER_ROLE,
                "content": _reminder("user_hint", TOOL_ROUNDS_HINT_TEXT.format(n=tool_rounds)),
            }
            events.ev_warning(f"工具调用已 {tool_rounds} 轮，提示模型可先总结",
                              code="tool_rounds_hint")
            messages.append(hint_msg)
            new_history_messages.append(hint_msg)
            _persist(session_id, ov_session_id, [hint_msg])

        # ---- 请求 1.N+1：思维链 + 工具调用 + 调用结果 → 回答或继续 ----
        events.ev_continuing(tool_rounds)
        content, reasoning, tool_calls, output_items, usage = await stream_llm(messages, session_id=session_id)
        total_usage = _set_context_metrics(_add_usage(total_usage, usage), usage)
        web_search_calls = [oi for oi in output_items if oi.get('type') == 'web_search_call']
        assistant_msg = build_assistant_msg(content, reasoning, tool_calls, output_items)

    # ---- 预算耗尽但仍想调工具 → 强制给出最终回答 ----
    if forced_final:
        force_msg = {
            "role": db.INSERT_USER_ROLE,
            "content": FORCE_FINAL_WARNING,
        }
        events.ev_warning("工具调用次数已达上限，强制基于已有结果给出最终回答",
                          code="max_tool_rounds", silent=True)
        messages.append(force_msg)
        _persist(session_id, ov_session_id, [force_msg])
        if await _maybe_auto_compress(
                messages, usage, session_id, ov_session_id,
                new_history_messages, extra_messages=[force_msg],
                state=hard_state) == "compressed":
            usage = None
        # 由 config.OV_INJECT 控制（step/both 时启用）
        if config.OV_INJECT in ('step', 'both'):
            step_recall = openviking_load_context(messages, session_id=session_id)
            if step_recall:
                recall_msg = {"role": db.INSERT_USER_ROLE, "content": wrap_recall_block(step_recall)}
                messages.append(recall_msg)
                _persist(session_id, ov_session_id, [recall_msg])
        content, reasoning, tool_calls, output_items, usage = await stream_llm(messages, session_id=session_id)
        total_usage = _set_context_metrics(_add_usage(total_usage, usage), usage)
        web_search_calls = [oi for oi in output_items if oi.get('type') == 'web_search_call']
        assistant_msg = build_assistant_msg(content, reasoning, tool_calls, output_items)
        new_history_messages.append(force_msg)

    # 落库前最后一道关：预算耗尽后的最后一次响应若仍带工具调用，这些调用已不会再执行，
    # 原样入库会让下一轮历史出现"tool_calls 后无 tool 回复"，协议直接 400 且无法自愈。
    final_msg = db.strip_tool_calls(assistant_msg)
    if final_msg is not assistant_msg:
        events.ev_warning("最终轮模型仍请求调用工具，已剥离该调用以保证历史可重放",
                          code="orphan_tool_calls", silent=True)
        assistant_msg = final_msg
    new_history_messages.append(assistant_msg)
    _persist(session_id, ov_session_id, [assistant_msg])
    if await _maybe_auto_compress(
            messages, usage, session_id, ov_session_id, new_history_messages,
            state=hard_state, allow_remind=False) != "compressed":
        _maybe_context_hint(messages, usage, session_id, ov_session_id,
                            new_history_messages)

    return content, reasoning, total_usage, assistant_msg, all_tool_results, new_history_messages
