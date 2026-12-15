#!/usr/bin/env python3
"""工作状态工具（静态 work_state）：todo 与可编辑摘要的统一入口。

工具层合并为一个静态 schema，数据与注入保持分离：
  - todo：线程内待办，存 todo_items，可增改（模型不硬删，用 cancelled / CLI·HTTP 删除）；
  - 摘要：线程级不可变版本，存 summary_versions，按版本乐观锁提交；
  - summary_edit 只生成新版本，不压缩上下文、不换会话。
"""
import re

from .envelope import ok, error
from .. import config
from .. import db
from .. import events

TODO_ACTIONS = ('todo_list', 'todo_add', 'todo_update')
SUMMARY_ACTIONS = ('summary_get', 'summary_edit')
ALL_ACTIONS = TODO_ACTIONS + SUMMARY_ACTIONS

_TAG_RE = re.compile(r'</?(?:todo|history|system-reminder)(?:\s[^>]*)?>', re.I)


def _escape_todo_text(text):
    """压成单行并转义标签字符，避免 todo 正文伪造/提前闭合注入块。"""
    s = str(text or '').replace('\r\n', ' ').replace('\r', ' ').replace('\n', ' ')
    s = ' '.join(s.split()) if '\n' in s else s
    # 保留普通空格，压平连续换行产生的多余空白
    if '\n' in str(text or '') or '\r' in str(text or ''):
        s = re.sub(r'\s+', ' ', str(text or '')).strip()
    s = s.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
    return s


def _clip_pending_text(text, limit):
    """单条待处理内容过长时明确截断（保留条目编号由调用方拼接）。"""
    if limit <= 0:
        return '', True
    if len(text) <= limit:
        return text, False
    marker = '…（已截断）'
    if limit <= len(marker) + 1:
        return text[:max(1, limit - 1)] + '…', True
    return text[:limit - len(marker)].rstrip() + marker, True


def build_todo_block_from_items(items, version, counts=None, max_items=None,
                                max_chars=None):
    """按注入预算渲染 <todo> 块；无 pending/in_progress 时返回 None。"""
    max_items = (config.TODO_INJECT_MAX_ITEMS if max_items is None else max_items)
    max_chars = (config.TODO_INJECT_MAX_CHARS if max_chars is None else max_chars)
    items = list(items or [])
    in_progress = [it for it in items if it.get('status') == 'in_progress']
    pending = [it for it in items if it.get('status') == 'pending']
    if not in_progress and not pending:
        return None

    if counts is None:
        counts = {}
        for it in items:
            st = it.get('status')
            counts[st] = counts.get(st, 0) + 1
    completed = int(counts.get('done', 0) or 0) + int(counts.get('cancelled', 0) or 0)

    header = '<todo version="%d">' % int(version or 0)
    closing = '</todo>'
    labels = db.TODO_STATUS_LABELS

    lines = []
    used = len(header) + len(closing) + 2
    # 1) 所有进行中项（不截断、不丢弃）
    for it in in_progress:
        text = _escape_todo_text(it.get('content'))
        line = '#%d [%s] %s' % (int(it.get('number', 0)), labels.get('in_progress', '进行中'), text)
        lines.append(line)
        used += len(line) + 1

    pending_lines = []
    pending_limit = max(0, int(max_items) - len(in_progress))
    shown_pending = 0
    for it in pending:
        if shown_pending >= pending_limit:
            break
        text = _escape_todo_text(it.get('content'))
        prefix = '#%d [%s] ' % (int(it.get('number', 0)), labels.get('pending', '待处理'))
        # 给尾部提示预留最少空间
        remaining = max_chars - used - 1
        if remaining <= len(prefix) + 4:
            break
        avail = remaining - len(prefix)
        clipped, truncated = _clip_pending_text(text, avail)
        line = prefix + clipped
        pending_lines.append(line)
        used += len(line) + 1
        shown_pending += 1
        if truncated:
            break

    unshown_pending = len(pending) - shown_pending
    hidden_total = completed + unshown_pending
    cancelled = int(counts.get('cancelled', 0) or 0)
    footer = ''
    if hidden_total > 0:
        done_word = '已完成/已取消' if cancelled else '已完成'
        if unshown_pending and completed:
            footer = ('（另有 %d 项未展示（含 %d 项%s）；'
                      '完整清单可用 work_state 查看）' % (unshown_pending, completed, done_word))
        elif unshown_pending:
            footer = '（另有 %d 项待处理未展示；完整清单可用 work_state 查看）' % unshown_pending
        else:
            footer = '（另有 %d 项%s；完整清单可用 work_state 查看）' % (completed, done_word)

    body_lines = lines + pending_lines
    # 预算兜底：尝试收紧尾部说明 / 丢弃靠后的待处理项；不动进行中项
    if footer and used + len(footer) > max_chars:
        short_footer = '（另有 %d 项未展示；可用 work_state 查看）' % hidden_total
        if used + len(short_footer) <= max_chars:
            footer = short_footer
        else:
            while pending_lines and used + len(footer) > max_chars:
                dropped = pending_lines.pop()
                used -= len(dropped) + 1
                shown_pending -= 1
                unshown_pending = len(pending) - shown_pending
                hidden_total = completed + unshown_pending
            if hidden_total > 0:
                footer = '（另有 %d 项未展示；可用 work_state 查看）' % hidden_total
            else:
                footer = ''
    body_lines = lines + pending_lines
    parts = [header] + body_lines
    if footer:
        parts.append(footer)
    parts.append(closing)
    return '\n'.join(parts)


def todo_block_for_thread(thread_id):
    """取当前 todo 注入块；返回 (block, version) 或 (None, version)。"""
    if not thread_id:
        return None, 0
    data = db.list_todo_items(thread_id)
    items = [it for it in data['items']
             if it.get('status') in ('pending', 'in_progress')]
    block = build_todo_block_from_items(
        data['items'], data['version'], counts=data['counts'])
    return block, int(data['version'])


def todo_block_for_session(session_id):
    if not session_id:
        return None, 0
    try:
        thread_id = db.get_thread_id_for_session(session_id, create=False)
        if not thread_id:
            return None, 0
        return todo_block_for_thread(thread_id)
    except Exception:
        return None, 0


def _changed_numbers(changes):
    nums = []
    for ch in changes or []:
        if isinstance(ch, dict) and ch.get('number') is not None:
            nums.append(int(ch['number']))
    return nums


def _parse_page_args(args):
    try:
        offset = int(args.get('offset') or 0)
    except (TypeError, ValueError):
        raise db.WorkStateError('offset 必须是整数', code='bad_request')
    if offset < 0:
        raise db.WorkStateError('offset 不能为负数', code='bad_request')
    raw = args.get('max_chars')
    if raw is None or raw == '':
        max_chars = int(getattr(config, 'SUMMARY_PAGE_CHARS', 4000) or 4000)
    else:
        try:
            max_chars = int(raw)
        except (TypeError, ValueError):
            raise db.WorkStateError('max_chars 必须是整数', code='bad_request')
    if max_chars <= 0:
        raise db.WorkStateError('max_chars 必须大于 0', code='bad_request')
    return offset, max_chars


def _do_todo_list(thread_id, args):
    data = db.list_todo_items(thread_id)
    return {
        'kind': 'todo',
        'thread_id': thread_id,
        'version': data['version'],
        'items': data['items'],
        'counts': data['counts'],
    }


def _do_todo_add(thread_id, args):
    items = args.get('items')
    if items is None and args.get('content') is not None:
        items = [{'content': args.get('content')}]
    if not isinstance(items, list) or not items:
        raise db.WorkStateError('todo_add 需要 items 数组（元素为 {content}）', code='bad_request')
    base = args.get('base_version')
    result = db.add_todo_items(thread_id, items, base_version=base)
    events.ev_todo_changed(thread_id, result['version'], result['counts'],
                           _changed_numbers(result.get('changes')))
    return result


def _do_todo_update(thread_id, args):
    updates = args.get('items')
    if updates is None and (args.get('id') is not None):
        u = {'id': args.get('id')}
        if 'content' in args and args.get('content') is not None:
            u['content'] = args.get('content')
        if 'status' in args and args.get('status') is not None:
            u['status'] = args.get('status')
        updates = [u]
    if not isinstance(updates, list) or not updates:
        raise db.WorkStateError(
            'todo_update 需要 items 数组（{id, content?, status?}）或 id', code='bad_request')
    base = args.get('base_version')
    result = db.update_todo_items(thread_id, updates, base_version=base,
                                  require_base=True)
    if result.get('changes'):
        events.ev_todo_changed(thread_id, result['version'], result['counts'],
                               _changed_numbers(result.get('changes')))
    return result


def _do_summary_get(thread_id, args):
    latest = db.get_current_summary(thread_id)
    latest_version = int(latest['version']) if latest else 0
    requested = args.get('version')
    if requested is None:
        requested = args.get('base_version')
    if requested is not None and str(requested) != '':
        try:
            version = int(requested)
        except (TypeError, ValueError):
            raise db.WorkStateError('version 必须是整数', code='bad_request')
    else:
        version = latest_version
    offset, max_chars = _parse_page_args(args)
    if version <= 0:
        return {
            'kind': 'summary', 'thread_id': thread_id, 'version': 0,
            'latest_version': latest_version, 'total_chars': 0,
            'offset': 0, 'content': '', 'next_offset': None,
            'source': '', 'created_at': None,
        }
    row = db.get_summary_version(thread_id, version)
    if row is None:
        raise db.WorkStateError(
            '摘要版本 v%d 不存在' % version, code='not_found',
            version=version, latest_version=latest_version)
    content = row.get('content') or ''
    page = content[offset:offset + max_chars]
    end = offset + len(page)
    next_offset = end if end < len(content) else None
    return {
        'kind': 'summary', 'thread_id': thread_id, 'version': version,
        'latest_version': latest_version, 'total_chars': len(content),
        'offset': offset, 'content': page, 'next_offset': next_offset,
        'source': row.get('source') or '', 'created_at': row.get('created_at'),
    }


def _do_summary_edit(thread_id, args, session_id):
    base = args.get('base_version')
    if base is None or str(base) == '':
        raise db.WorkStateError('summary_edit 需要 base_version（当前摘要版本）',
                                code='missing_base_version')
    try:
        base = int(base)
    except (TypeError, ValueError):
        raise db.WorkStateError('base_version 必须是整数', code='bad_request')
    current = db.get_current_summary(thread_id)
    current_version = int(current['version']) if current else 0
    if base != current_version:
        raise db.VersionConflict(current_version, base)
    old_content = (current.get('content') if current else '') or ''
    old_text = args.get('old_text')
    new_text = args.get('new_text')
    has_old = old_text is not None and str(old_text) != ''
    has_new = new_text is not None
    if not has_old and (not has_new or str(new_text) == ''):
        raise db.WorkStateError(
            'summary_edit 需要 old_text（局部替换）或 new_text（追加）',
            code='bad_request')
    if has_old:
        old_s = str(old_text)
        count = old_content.count(old_s)
        if count == 0:
            raise db.WorkStateError('old_text 在摘要中未找到', code='old_text_not_found')
        if count > 1:
            raise db.WorkStateError(
                'old_text 在摘要中匹配到 %d 处，不唯一；请提供更长的唯一片段' % count,
                code='old_text_not_unique', matches=count)
        pos = old_content.find(old_s)
        new_s = '' if new_text is None else str(new_text)
        new_content = old_content.replace(old_s, new_s, 1)
        changed_at = pos
    else:
        new_s = str(new_text)
        pos = len(old_content)
        if old_content.strip():
            sep = '' if old_content.endswith('\n') else '\n'
            new_content = old_content + sep + new_s
        else:
            new_content = new_s
        changed_at = pos

    saved = db.save_summary(
        thread_id, new_content, source=db.SOURCE_MODEL_EDIT,
        session_id=session_id, expected_version=base)
    events.ev_summary_changed(thread_id, saved['version'], saved['source'],
                              saved['length'])
    return {
        'kind': 'summary',
        'thread_id': thread_id,
        'version': saved['version'],
        'base_version': base,
        'source': saved['source'],
        'length': saved['length'],
        'chars': saved['length'],
        'changed_at': changed_at,
        'position': changed_at,
        'note': ('新摘要版本 v%d 已保存；当前会话固定的摘要未变，'
                 '新版本供后续会话或下一次压缩使用（本次未压缩上下文）。'
                 % saved['version']),
    }


def work_state(arguments, ctx=None):
    """work_state 工具入口：返回统一 ok/error 信封字符串。"""
    args = arguments if isinstance(arguments, dict) else {}
    action = str(args.get('action') or '').strip()
    if action not in ALL_ACTIONS:
        return error('未知 action：%s（可选 %s）' % (action, '/'.join(ALL_ACTIONS)),
                     code='bad_request')
    ctx = ctx or {}
    session_id = ctx.get('session_id')
    if not session_id:
        return error('无法确定当前会话，work_state 未执行', code='no_session')
    try:
        thread_id = db.get_thread_id_for_session(session_id)
        if action == 'todo_list':
            result = _do_todo_list(thread_id, args)
        elif action == 'todo_add':
            result = _do_todo_add(thread_id, args)
        elif action == 'todo_update':
            result = _do_todo_update(thread_id, args)
        elif action == 'summary_get':
            result = _do_summary_get(thread_id, args)
        elif action == 'summary_edit':
            result = _do_summary_edit(thread_id, args, session_id)
        else:
            return error('未知 action：%s' % action, code='bad_request')
        return ok(result)
    except db.VersionConflict as e:
        return error(e.message, code=e.code, current_version=e.current_version)
    except db.WorkStateError as e:
        return error(e.message, code=e.code, **e.extra)
    except Exception as e:
        return error('work_state 执行失败：%s' % e, code='internal')
