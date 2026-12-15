#!/usr/bin/env python3
"""上下文压缩 / 交接文档（原生工具 compress_context）。

压缩工具在一次事务里写不可变摘要版本（summary_versions）和待接走交接记录
（thread_handoffs）；下一次对话（无论用户有没有加 -n）接走交接，强制新开会话、
继承原线程并固定当时的摘要版本。todo 不写进摘要，仍由 todo_items 独立维护。
"""
import os
import threading

from .envelope import ok, error
from .. import db
from .. import events

# 兼容旧引用：单份摘要硬上限由 db.SUMMARY_MAX_CHARS 定义
MAX_HANDOFF_CHARS = db.SUMMARY_MAX_CHARS

# 最近保存的摘要正文（进程内小缓存）：供当前轮内立即重建上下文时兜底回读摘要。
_SAVED_LOCK = threading.Lock()
_SAVED_BY_UID = {}
_LAST_SAVED = None


def _remember_saved(uid, session_id, text):
    global _LAST_SAVED
    entry = {"uid": uid, "session_id": session_id or "", "text": text}
    with _SAVED_LOCK:
        _LAST_SAVED = entry
        if uid:
            _SAVED_BY_UID[uid] = entry
            while len(_SAVED_BY_UID) > 16:
                _SAVED_BY_UID.pop(next(iter(_SAVED_BY_UID)))


def get_last_saved_text(uid=None, session_id=None):
    """取最近保存的摘要正文（按 uid 优先，其次 session，再次最近一次）。"""
    with _SAVED_LOCK:
        entry = _SAVED_BY_UID.get(uid) if uid else None
        if entry is None and session_id:
            for candidate in reversed(list(_SAVED_BY_UID.values())):
                if candidate.get("session_id") == session_id:
                    entry = candidate
                    break
        if entry is None and (not uid and not session_id):
            entry = _LAST_SAVED
        return entry.get("text") if entry else None


def _resolve_path(path):
    """展开 ~ 与引号，转成绝对路径（相对路径按当前工作目录解析）。"""
    p = (path or '').strip().strip('"').strip("'")
    if not p:
        return ''
    return os.path.abspath(os.path.expanduser(p))


def _read_text(path):
    """读取文本文件：容忍编码差异，二进制/不可读文件由调用方转成错误信封。"""
    with open(path, 'r', encoding='utf-8', errors='replace') as f:
        return f.read()


def compress_context(content='', path='', session_id=None):
    """保存交接摘要：content（正文）与 path（本地文件）至少提供一个。

    - 写不可变摘要版本 + 待接走交接记录（同事务），不写 chat_messages；
    - 返回值明确 requested_compress=True 与摘要版本标识，供当前轮工具循环重建上下文；
    - 超硬上限时拒绝保存并说明原因，不静默截断。
    """
    text = (content or '').strip()
    file_text = ''
    if (path or '').strip():
        resolved = _resolve_path(path)
        if not os.path.isfile(resolved):
            return error("文件不存在或不是普通文件：%s" % resolved, code="not_found")
        try:
            file_text = _read_text(resolved).strip()
        except OSError as e:
            return error("读取文件失败：%s" % e, code="read_failed")
    if file_text:
        text = "%s\n\n%s" % (text, file_text) if text else file_text
    elif (path or '').strip() and not text:
        return error("文件内容为空，且未提供 content", code="empty")
    if not text:
        return error("content 与 path 至少提供一个（交接摘要正文或本地文件路径）", code="empty")
    limit = min(int(MAX_HANDOFF_CHARS or 0), int(db.SUMMARY_MAX_CHARS or 0))
    if limit > 0 and len(text) > limit:
        return error(
            "摘要超过单份上限 %d 字符（当前 %d），已拒绝保存；请精简内容"
            % (limit, len(text)),
            code="too_long", limit=limit, length=len(text))
    if not session_id:
        return error("无法确定当前会话，交接文档未保存", code="no_session")

    try:
        thread_id = db.get_thread_id_for_session(session_id)
        saved = db.save_summary_and_handoff(
            thread_id, text, source=db.SOURCE_MODEL_COMPRESS,
            session_id=session_id, reason='compress')
    except db.WorkStateError as e:
        return error(e.message, code=e.code, **e.extra)
    except (OSError, ValueError) as e:
        return error("保存交接文档失败：%s" % e, code="save_failed")
    summary = saved['summary']
    handoff = saved['handoff']
    _remember_saved(summary['uid'], session_id, text)
    events.ev_summary_changed(thread_id, summary['version'],
                              summary['source'], summary['length'])

    return ok({
        "saved": True,
        "uid": summary['uid'],
        "summary_uid": summary['uid'],
        "handoff_uid": handoff['uid'],
        "summary_version": summary['version'],
        "thread_id": thread_id,
        "requested_compress": True,
        "compress_requested": True,
        "compress": True,
        "session": session_id,
        "chars": summary['length'],
        "truncated": False,
        "source_file": os.path.basename(_resolve_path(path)) if file_text else "",
        "note": ("摘要新版本 v%d 已保存，已请求压缩当前上下文。下一轮对话"
                 "（无论是否加 -n）会自动开启新会话，并把 <history> 注入上下文，"
                 "按当前 todo 与摘要继续工作。" % summary['version']),
    })
