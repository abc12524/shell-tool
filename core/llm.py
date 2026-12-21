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

import requests  # noqa: F401  (保留模块属性：测试通过 llm.requests.post 拦截真实请求)

from sht.protocols import convert as _proto_convert
from sht.protocols import get_adapter
from sht.protocols import http as _proto_http
from sht.protocols import usage as _proto_usage
from sht.protocols.chat import delta_reasoning as _delta_reasoning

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
    """复制 output_items，并把 function_call 的 arguments 兜底成合法 JSON（实现在 sht）。"""
    return _proto_convert.sanitize_output_items(output_items)


def to_responses_input(messages):
    """聊天格式消息 → Responses API input items（实现在 sht.protocols.convert）。"""
    return _proto_convert.to_responses_input(messages)


def to_responses_tools(tools):
    """聊天格式工具 schema → Responses API 工具（实现在 sht.protocols.convert）。"""
    return _proto_convert.to_responses_tools(tools)


def to_chat_messages(messages):
    """聊天格式消息 → Chat Completions 请求消息（实现在 sht.protocols.convert）。"""
    return _proto_convert.to_chat_messages(messages)


def to_chat_tools(tools):
    """聊天格式工具 schema → Chat Completions 工具（实现在 sht.protocols.convert）。"""
    return _proto_convert.to_chat_tools(tools)


def _get_api_url(path):
    """按 base_url 拼接端点路径（实现在 sht.protocols.http）。"""
    return _proto_http.build_url(config.DEEPSEEK_BASE_URL, path)


def _session_token(session_id):
    """会话 id 的对外令牌：sha256 前 32 位十六进制，不暴露日期时间（实现在 sht）。"""
    return _proto_http.session_token(session_id)


def _get_headers(session_id=None):
    """构造请求头：鉴权 + UA + 会话令牌头 + 自定义头（实现在 sht.protocols.http）。

    每次调用实时读取 config：运行期改配置 / 测试 patch config 立即生效。
    """
    return _proto_http.build_bearer_headers(
        config.DEEPSEEK_API_KEY, session_id=session_id, namespace="shell-tool",
        session_header=config.LLM_SESSION_HEADER, user_agent=config.LLM_USER_AGENT,
        extra_headers=config.LLM_EXTRA_HEADERS)


# 瞬时错误状态码（限流 / 服务过载 / 网关抖动）：自动重试
_TRANSIENT_STATUS = (429, 500, 502, 503, 504)
# 瞬时错误最大尝试次数（含首次；默认 4 次，退避 2s/4s/8s）。0/1 = 不重试。
MAX_API_ATTEMPTS = max(1, int(os.environ.get('MAX_API_ATTEMPTS', '4')))


def _extract_api_message(body, fallback):
    """从错误响应体提取可读信息（实现在 sht.protocols.http）。"""
    return _proto_http.extract_api_message(body, fallback)


def _post_stream(path, headers, payload):
    """发起流式 POST；重试退避 / stream_options 降级在 sht.protocols.http。

    保留旧函数名与签名：端点按 config.DEEPSEEK_BASE_URL 拼接，重试告警发射到事件层。
    """
    def _notify(message, code):
        events.ev_warning(message, code=code)

    return _proto_http.post_stream(
        _get_api_url(path), headers, payload,
        max_attempts=MAX_API_ATTEMPTS, notify=_notify)


def _iter_sse(resp):
    """逐条解析 SSE 的 data: 行（实现在 sht.protocols.http）。"""
    return _proto_http.iter_sse_data(resp)


def _normalize_usage(usage):
    """Responses API usage → 通用属性对象（实现在 sht.protocols.usage）。"""
    return _proto_usage.normalize_responses_usage(usage)


def _normalize_chat_usage(usage):
    """Chat Completions usage → 通用属性对象（实现在 sht.protocols.usage）。"""
    return _proto_usage.normalize_chat_usage(usage)


_USAGE_FIELDS = _proto_usage.USAGE_FIELDS


def _add_usage(total, usage):
    """把单次请求的 usage 逐项累加到总计（实现在 sht.protocols.usage）。"""
    return _proto_usage.add_usage(total, usage)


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
    before_tokens = context_window.estimate_messages_tokens(messages)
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
    after_tokens = context_window.estimate_messages_tokens(messages)
    if after_tokens >= before_tokens:
        events.ev_warning(
            "压缩后上下文未变小（估算 %d → %d tokens），仍按当前摘要生效"
            % (before_tokens, after_tokens),
            code="context_compress_not_smaller", silent=True)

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
    """硬水位检查点处理，返回 "compressed" / "reminded" / "pruned" / None。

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
    if getattr(config, "CONTEXT_PRUNE_TOOL_ON_HARD", True):
        changed = context_window.prune_tool_results(messages)
        if changed > 0:
            events.ev_warning(
                "硬水位先裁剪了 %d 条超长工具结果" % changed,
                code="context_pruned", silent=True)
            snap_est = context_window.snapshot_for_context(messages, usage=None)
            if not context_window.hard_due(snap_est):
                return "pruned"
    if not state.get("reminded") and allow_remind:
        _inject_hard_reminder(messages, snap, session_id, ov_session_id,
                              new_history_messages)
        state["reminded"] = True
        return "reminded"
    local_limit = int(getattr(config, "CONTEXT_LOCAL_COMPRESS_MAX_RETRIES", 1))
    count = state.setdefault("local_compress_count", 0)
    if local_limit > 0 and count >= local_limit:
        events.ev_warning(
            "本地兜底压缩已达上限（%d 次），跳过" % local_limit,
            code="context_auto_compress_capped", silent=True)
        return None
    summary = context_window.build_local_summary(messages, snap=snap)
    if not summary.strip():
        return None
    _compress_messages_in_place(
        messages, summary, reason="auto", snap=snap,
        session_id=session_id, ov_session_id=ov_session_id,
        new_history_messages=new_history_messages, mode="local", persist=True)
    state["reminded"] = False
    state["local_compress_count"] = count + 1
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

    协议细节（payload 组装、SSE 解析、事件累加）在 sht.protocols.responses；
    这里只保留终端渲染与搜索事件映射。
    """
    adapter = get_adapter('responses')
    payload = adapter.build_payload(messages, TOOLS, model=config.DEEPSEEK_MODEL)

    if config.DEBUG_SEND_SEQ:
        _dbg = []
        for _m in payload["input"]:
            _role = _m.get('role', _m.get('type', '?'))
            _blob = json.dumps(_m, ensure_ascii=False, sort_keys=True)
            _dbg.append(f"{_role}:{hashlib.md5(_blob.encode()).hexdigest()[:6]}")
        print("DBGSEQ> " + " | ".join(_dbg))

    resp = _post_stream('responses', _get_headers(session_id), payload)
    acc = adapter.new_accumulator()

    search_header_shown = False
    reasoning_seen = False
    live_reasoning = LiveReasoning().start()
    live_md = None  # 思考结束后再启动

    for ev in adapter.iter_events(resp):
        for delta in acc.feed(ev):
            dtype = delta.get('type')
            if dtype == 'web_search':
                status = delta.get('status')
                if status == 'call':
                    events.ev_search("call", delta.get('id', ''),
                                     first=not search_header_shown)
                    search_header_shown = True
                else:
                    events.ev_search(status)
            elif dtype == 'reasoning_delta':
                text = delta.get('text', '')
                if text:
                    reasoning_seen = True
                    live_reasoning.feed(text)
            elif dtype == 'text_delta':
                text = delta.get('text', '')
                if text:
                    if live_md is None:
                        # 思考结束，切换到 Markdown 渲染
                        live_reasoning.finish()
                        if reasoning_seen:
                            events.ev_reasoning_header()
                        live_md = LiveMarkdown().start()
                    live_md.feed(text)

    # 流式结束，关闭 Live 渲染
    if live_md is not None:
        live_md.finish()
    else:
        live_reasoning.finish()

    return acc.result().as_tuple()


async def stream_chat_completions(messages, session_id=None):
    """调用 OpenAI 兼容 Chat Completions 流式接口（OpenCode Zen / OpenCode Go 等）。

    返回签名与 stream_responses_api 完全一致，便于上层工具循环无差别复用：
    - tool_calls 为聊天格式 dict 列表（跨 delta 按 index 聚合）
    - output_items 恒为空列表（Chat Completions 无服务端 output items 概念）
    - usage 已归一化为聊天格式属性对象
    会话标识通过请求头携带（config.LLM_SESSION_HEADER，如 x-opencode-session）。
    协议细节（payload 组装、SSE 解析、事件累加）在 sht.protocols.chat。
    """
    adapter = get_adapter('chat')
    payload = adapter.build_payload(messages, TOOLS, model=config.DEEPSEEK_MODEL)

    if config.DEBUG_SEND_SEQ:
        _dbg = []
        for _m in payload["messages"]:
            _blob = json.dumps(_m, ensure_ascii=False, sort_keys=True)
            _dbg.append(f"{_m.get('role', '?')}:{hashlib.md5(_blob.encode()).hexdigest()[:6]}")
        print("DBGSEQ> " + " | ".join(_dbg))

    resp = _post_stream('chat/completions', _get_headers(session_id), payload)
    acc = adapter.new_accumulator()

    reasoning_seen = False
    live_reasoning = LiveReasoning().start()
    live_md = None  # 思考结束后再启动

    for chunk in adapter.iter_events(resp):
        for delta in acc.feed(chunk):
            dtype = delta.get('type')
            if dtype == 'reasoning_delta':
                text = delta.get('text', '')
                if text:
                    reasoning_seen = True
                    live_reasoning.feed(text)
            elif dtype == 'text_delta':
                text = delta.get('text', '')
                if text:
                    if live_md is None:
                        # 思考结束，切换到 Markdown 渲染
                        live_reasoning.finish()
                        if reasoning_seen:
                            events.ev_reasoning_header()
                        live_md = LiveMarkdown().start()
                    live_md.feed(text)

    # 流式结束，关闭 Live 渲染
    if live_md is not None:
        live_md.finish()
    else:
        live_reasoning.finish()

    return acc.result().as_tuple()


async def stream_llm(messages, session_id=None):
    """按 config.DEEPSEEK_API_TYPE 分发到对应协议的流式实现：

    responses = DeepSeek 官方 Responses API；chat = OpenAI 兼容 Chat Completions。
    两者返回签名一致，上层工具调用循环无需感知协议差异。
    """
    if config.DEEPSEEK_API_TYPE == 'chat':
        return await stream_chat_completions(messages, session_id=session_id)
    return await stream_responses_api(messages, session_id=session_id)


def _extract_output_items(output):
    """从最终 response.output 提取可回传 items（实现在 sht.protocols.convert）。"""
    return _proto_convert.extract_output_items(output)


def _split_instructions(messages):
    """把第一条 system 消息提取为 instructions 参数（实现在 sht.protocols.convert）。"""
    return _proto_convert.split_instructions(messages)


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
        elif compressed != "pruned":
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
            hard_state["local_compress_count"] = 0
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
        elif hard_action not in ("reminded", "pruned"):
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
    final_action = await _maybe_auto_compress(
        messages, usage, session_id, ov_session_id, new_history_messages,
        state=hard_state, allow_remind=False)
    if final_action != "compressed" and final_action != "pruned":
        _maybe_context_hint(messages, usage, session_id, ov_session_id,
                            new_history_messages)

    return content, reasoning, total_usage, assistant_msg, all_tool_results, new_history_messages
