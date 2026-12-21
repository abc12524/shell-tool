#!/usr/bin/env python3
"""CLI 主流程：参数解析、session 管理、记忆注入、对话执行

对外提供两个入口：
  run(options) / run_async(options)  → 库入口，返回退出码，不终止进程
  main(argv=None)                    → CLI 入口，返回退出码（dp.py 负责 sys.exit）
"""
from __future__ import annotations

import asyncio
import os
import re
import shlex
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone

from . import config
from . import context_window
from . import console as console_mod
from . import db
from . import interject
from . import llm
from . import billing
from . import events
from rich.text import Text

from .console import console, render_table, say, api_mode
from .tools import get_system_info
from .tools.skill_tool import disclosed_skills, set_status, skills_overview
from .tools.skill_hub import (remote_skills, search_skills,
                              install as hub_install, update as hub_update,
                              check_update as hub_check, remove as hub_remove,
                              source_label as hub_source)
from .recall import (
    openviking_load_context,
    openviking_load_profile,
    openviking_ensure_session,
    openviking_capture,
    openviking_commit_session,
    openviking_block,
)

USAGE = """使用方法：ai [选项] [问题]（等价于 python dp.py [选项] [问题]）

  直接加问题   → 默认同一对话（复用最近的活跃会话）
  -h, --help   → 显示本帮助
  -n, --new    → 终结当前对话，并新开一个对话（可只给 -n 不带问题：仅开新会话不开聊）
  -s, --session [id] → 不带 id：列出最近 5 条会话；带 id：继续指定会话（可指定历史会话）
  -S, --skill [名称] [enable|disable] → 不带参数：列出全部 skill 及 status；带参数：开关该 skill 的 status
  -I, --install [名称...] → 不带名称：列出远程可装 skill；带名称（可多个，空格分隔）：从远程仓库下载安装到本地 skill/；
                    名称不完整（如 hua）时按前缀搜索并列出候选
  -D, --delete <名称...> → 删除已安装的本地 skill 文件夹（可多个，空格分隔）
  -U, --update-skills [名称...] → 不带名称：按远程仓库更新全部已安装 skill；
                    带名称（可多个，空格分隔）：只更新指定 skill；名称错误只报该条，其余照常更新；
                    版本与文件 SHA 未变化的自动跳过（记录在 skill 目录的 .hub.json）
  -u, --update → 到 shell-tool 仓库目录执行 git pull，拉取最新代码
  -k, --key <key>    → 覆盖 DEEPSEEK_API_KEY，并写回 .env
  -m, --model <name> → 覆盖 DEEPSEEK_MODEL，并写回 .env
  --todo [动作]      → 不调用模型直接操作当前/指定(-s)会话的 todo：
                     list（默认）| add <内容> | update <编号> <状态|内容> |
                     content <编号> <内容> | status <编号> <状态> |
                     done/cancel/pending/in_progress <编号> | delete <编号>
  --summary [动作]   → 不调用模型查看/编辑摘要：
                     get [版本]（默认查看当前最新）| edit（编辑器保存，带版本冲突检测）|
                     set <内容>
  不加参数     → 查看此帮助；PowerShell 下直接输入 ai 则进入交互模式
  未知选项     → 单独出现（没带问题）时报错并显示本帮助
  解析规则     → 只有以 - 开头的 token 才可能当选项；不认识的选项夹在问题里
                 仍按问题文本处理，例如 ai 解释 -rf 的含义
  交互模式     → 不加参数进入，直接输入问题回车发送（每轮复用最近会话）
                 命令（带冒号；help 可省略冒号）
                   :new/:n 新开会话        :sessions/:s 最近会话
                   :skills/:sk 本地 skill  :install/:i 远程 skill 列表/安装
                   :delete/:d 删 skill     :key/:k 覆盖 API Key
                   :model/:m 覆盖模型      :update/:u 拉取仓库更新
                   :help/:?（或 help、h、?）显示本帮助
                   :q / :quit（或 q、quit、exit）退出
                 帮助与退出可省冒号；其余命令要带冒号，冒号打错只提示、不发给模型
"""


class ExitCode(Exception):
    """提前结束并指定退出码。

    辅助函数（参数解析、会话解析、远程索引拉取）在遇到致命错误时不再 sys.exit，
    改为抛这个异常，由 run()/main() 统一转成返回值——库调用方不会被直接终止。
    """

    def __init__(self, code=0):
        super().__init__(code)
        self.code = int(code)


def usage_error(message: str):
    """参数用错：一行说明 + 完整帮助，然后以退出码 1 结束。

    统一出口——不带参数的选项、缺值、不认识的选项都走这里，
    用户不用再去猜「到底有哪些选项」。
    """
    say(message, "warn")
    print(USAGE)
    raise ExitCode(1)


@dataclass
class Options:
    """一次调用的全部输入。

    CLI 走 Options.from_args()；库调用方可直接构造，例如：
        run(Options(question="你好"))                 # 复用最近会话
        run(Options(question="你好", new=True))       # 新开会话
        run(Options(list_sessions=True))              # 列会话
    字段名与历史流程里的局部变量一一对应，便于对照。
    """

    question: str = ""
    new: bool = False
    session: str | None = None
    list_sessions: bool = False
    show_skills: bool = False
    show_help: bool = False
    skill_status: tuple[str, str] | None = None
    hub_action: tuple[str, list[str] | None] | None = None
    skill_update: list[str] | None = None
    api_key: str | None = None
    model: str | None = None
    update: bool = False
    todo_action: tuple[str, list[str]] | None = None
    summary_action: tuple[str, list[str]] | None = None

    @classmethod
    def from_args(cls, args: list[str]) -> "Options":
        """解析参数列表（不含程序名），如 ["-n", "你好"]。

        hub_action: None | ('list', None) | ('install', [名称...]) | ('delete', [名称...])
        skill_update: None（未指定）| []（更新全部已装）| [名称...]（只更新指定项）

        解析规则：只有以 - 开头的 token 才可能当选项，其余一律进问题文本。
        - 认识的选项 → 执行；
        - 不认识的 - 选项：自己出现（没有别的问题文本）→ 报错 + 打帮助；
          夹在问题里（如「解释 -rf 的含义」）→ 当问题文本，不当命令。
        """
        opts = cls()
        question_parts = []
        unknown_flags = []
        i = 0
        while i < len(args):
            a = args[i]
            if not a.startswith('-'):
                question_parts.append(a)
                i += 1
                continue
            if a in ('-h', '--help'):
                opts.show_help = True
                i += 1
            elif a in ('-u', '--update'):
                opts.update = True
                i += 1
            elif a in ('-U', '--update-skills'):
                names = []
                j = i + 1
                while j < len(args) and not args[j].startswith('-'):
                    names.append(args[j])
                    j += 1
                # 不带名称 → []：更新全部已装 skill
                opts.skill_update = names
                i = j
            elif a in ('-n', '--new'):
                opts.new = True
                i += 1
            elif a in ('-S', '--skill'):
                if (i + 2 < len(args) and not args[i + 1].startswith('-')
                        and not args[i + 2].startswith('-')):
                    opts.skill_status = (args[i + 1], args[i + 2])
                    i += 3
                elif i + 1 >= len(args) or args[i + 1].startswith('-'):
                    # 不带参数 → 列出全部 skill 及 status
                    opts.show_skills = True
                    i += 1
                else:
                    usage_error("-S/--skill 需要 <名称> <enable|disable>，"
                                "例如：-S my_skill disable（不带参数则列出全部 skill）")
            elif a in ('-I', '--install'):
                names = []
                j = i + 1
                while j < len(args) and not args[j].startswith('-'):
                    names.append(args[j])
                    j += 1
                if names:
                    opts.hub_action = ('install', names)
                    i = j
                else:
                    # 不带参数 → 列出远程可装 skill
                    opts.hub_action = ('list', None)
                    i += 1
            elif a in ('-D', '--delete'):
                names = []
                j = i + 1
                while j < len(args) and not args[j].startswith('-'):
                    names.append(args[j])
                    j += 1
                if names:
                    opts.hub_action = ('delete', names)
                    i = j
                else:
                    usage_error("-D/--delete 需要指定 skill 名称（可用 -S 查看已装 skill）")
            elif a in ('-s', '--session'):
                if i + 1 < len(args) and not args[i + 1].startswith('-'):
                    opts.session = args[i + 1]
                    i += 2
                else:
                    # 不带参数 → 列出最近会话
                    opts.list_sessions = True
                    i += 1
            elif a in ('-k', '--key'):
                if i + 1 < len(args) and args[i + 1].strip():
                    opts.api_key = args[i + 1]
                    i += 2
                else:
                    usage_error("-k/--key 需要指定 API Key")
            elif a in ('-m', '--model'):
                if i + 1 < len(args) and args[i + 1].strip():
                    opts.model = args[i + 1]
                    i += 2
                else:
                    usage_error("-m/--model 需要指定模型名")
            elif a in ('--todo', '-T', '--todo-list', '--todo-add',
                       '--todo-update', '--todo-delete'):
                opts.todo_action, i = _parse_todo_action(args, i, a)
            elif a in ('--summary', '--summary-get', '--summary-edit',
                       '--summary-set'):
                opts.summary_action, i = _parse_summary_action(args, i, a)
            else:
                # 不认识的 - 选项：先记下来并进问题文本，最后按上下文决定是报错还是当问题
                unknown_flags.append(a)
                question_parts.append(a)
                i += 1
        # 只有它自己（问题里没有别的词）时才判定为写错的选项
        if unknown_flags and all(p.startswith('-') for p in question_parts):
            usage_error(f"未知选项 '{unknown_flags[0]}'")
        opts.question = ' '.join(question_parts)
        return opts


_TODO_CLI_ACTIONS = (
    'list', 'add', 'update', 'content', 'status', 'set-status',
    'done', 'cancel', 'pending', 'in_progress', 'delete', 'remove', 'del',
)
_TODO_CLI_STATUS_ALIASES = {
    'done': 'done', 'complete': 'done', 'completed': 'done',
    'cancel': 'cancelled', 'cancelled': 'cancelled', 'canceled': 'cancelled',
    'pending': 'pending', 'todo': 'pending',
    'in_progress': 'in_progress', 'progress': 'in_progress',
    'doing': 'in_progress',
}
_KNOWN_OPTION_TOKENS = {
    '-h', '--help', '-u', '--update', '-U', '--update-skills',
    '-n', '--new', '-S', '--skill', '-I', '--install', '-D', '--delete',
    '-s', '--session', '-k', '--key', '-m', '--model',
    '--todo', '-T', '--todo-list', '--todo-add', '--todo-update', '--todo-delete',
    '--summary', '--summary-get', '--summary-edit', '--summary-set',
}


def _take_tokens_until_option(args, start):
    tokens = []
    j = start
    while j < len(args) and args[j] not in _KNOWN_OPTION_TOKENS:
        tokens.append(args[j])
        j += 1
    return tokens, j


def _parse_todo_action(args, i, flag):
    """解析 --todo 系列选项，返回 ((action, params), next_index)。"""
    if flag == '--todo-list':
        return ('list', []), i + 1
    if flag == '--todo-add':
        tokens, j = _take_tokens_until_option(args, i + 1)
        text = ' '.join(tokens).strip()
        if not text:
            usage_error("--todo-add 需要待办内容")
        return ('add', [text]), j
    if flag == '--todo-update':
        tokens, j = _take_tokens_until_option(args, i + 1)
        if len(tokens) < 2:
            usage_error("--todo-update 需要 <编号> <状态|内容>")
        return ('update', tokens), j
    if flag == '--todo-delete':
        tokens, j = _take_tokens_until_option(args, i + 1)
        if not tokens:
            usage_error("--todo-delete 需要 <编号>")
        return ('delete', [tokens[0]]), j

    if i + 1 < len(args) and (args[i + 1] in _TODO_CLI_ACTIONS
                              or args[i + 1] in _TODO_CLI_STATUS_ALIASES):
        action = args[i + 1]
        j = i + 2
    else:
        return ('list', []), i + 1
    if action == 'list':
        return ('list', []), j
    if action == 'add':
        tokens, j2 = _take_tokens_until_option(args, j)
        text = ' '.join(tokens).strip()
        if not text:
            usage_error("--todo add 需要待办内容")
        return ('add', [text]), j2
    if action in ('delete', 'remove', 'del'):
        tokens, j2 = _take_tokens_until_option(args, j)
        if not tokens:
            usage_error("--todo delete 需要 <编号>")
        return ('delete', [tokens[0]]), j2
    if action in ('content',):
        tokens, j2 = _take_tokens_until_option(args, j)
        if len(tokens) < 2:
            usage_error("--todo content 需要 <编号> <内容>")
        return ('content', [tokens[0], ' '.join(tokens[1:])]), j2
    if action in ('status', 'set-status'):
        tokens, j2 = _take_tokens_until_option(args, j)
        if len(tokens) < 2:
            usage_error("--todo status 需要 <编号> <状态>")
        return ('status', [tokens[0], tokens[1]]), j2
    if action in _TODO_CLI_STATUS_ALIASES:
        tokens, j2 = _take_tokens_until_option(args, j)
        if not tokens:
            usage_error("--todo %s 需要 <编号>" % action)
        return (_TODO_CLI_STATUS_ALIASES[action], [tokens[0]]), j2
    tokens, j2 = _take_tokens_until_option(args, j)
    if len(tokens) < 2:
        usage_error("--todo update 需要 <编号> <状态|内容>")
    return ('update', tokens), j2


def _parse_summary_action(args, i, flag):
    """解析 --summary 系列选项，返回 ((action, params), next_index)。"""
    if flag == '--summary-get':
        ver = []
        j = i + 1
        if j < len(args) and args[j] not in _KNOWN_OPTION_TOKENS and not args[j].startswith('-'):
            ver = [args[j]]
            j += 1
        return ('get', ver), j
    if flag == '--summary-edit':
        return ('edit', []), i + 1
    if flag == '--summary-set':
        tokens, j = _take_tokens_until_option(args, i + 1)
        text = ' '.join(tokens).strip()
        if not text:
            usage_error("--summary-set 需要摘要内容")
        return ('set', [text]), j

    if i + 1 < len(args) and args[i + 1] in ('get', 'view', 'show'):
        j = i + 2
        ver = []
        if (j < len(args) and args[j] not in _KNOWN_OPTION_TOKENS
                and not args[j].startswith('-') and re.match(r'^#?\d+$', args[j])):
            ver = [args[j]]
            j += 1
        return ('get', ver), j
    if i + 1 < len(args) and args[i + 1] == 'edit':
        return ('edit', []), i + 2
    if i + 1 < len(args) and args[i + 1] == 'set':
        tokens, j = _take_tokens_until_option(args, i + 2)
        text = ' '.join(tokens).strip()
        if not text:
            usage_error("--summary set 需要摘要内容")
        return ('set', [text]), j
    if (i + 1 < len(args) and args[i + 1] not in _KNOWN_OPTION_TOKENS
            and not args[i + 1].startswith('-')
            and re.match(r'^#?\d+$', args[i + 1])):
        return ('get', [args[i + 1]]), i + 2
    return ('get', []), i + 1


def _state_text(state, desc):
    """清单值：状态词单独着色（启用=绿 / 停用=灰），描述保持次要灰。

    一列纯文本里状态是最需要被扫到的信息，给它颜色比给整行颜色更省视觉噪音。
    """
    style = {"enable": "ok", "disable": "muted", "已装": "ok", "未装": "muted",
             "活跃": "ok", "已结束": "muted"}.get(state, "kv.val")
    line = Text(state, style=style)
    if desc:
        line.append(" · ", style="panel.border")
        line.append(desc, style="kv.val")
    return line


def print_skills():
    """列出全部 skill 及其 status（供 -S 无参数查看）"""
    overview = skills_overview()
    if not overview:
        console.print("暂无已注册 skill", style="muted")
        return
    rows = [(name, _state_text(status, desc))
            for name, (status, desc) in sorted(overview.items())]
    render_table(f"🧰 已注册 skill（{len(rows)}）", rows,
                 note="开关  ai -S <名称> <enable|disable>")


def print_remote_skills(skills=None, caption=None):
    """列出远程技能仓库中的 skill（供 -I 无参数查看 / -I 前缀搜索）

    skills 为已拉取的技能列表（避免重复请求）；为 None 时自动拉取全部。
    caption 用于标注搜索条件，如 "匹配 'hua'"。
    """
    if skills is None:
        try:
            skills = remote_skills()
        except RuntimeError as e:
            say(f"{e}", "warn")
            raise ExitCode(1)
    if not skills:
        console.print("远程仓库暂无技能", style="muted")
        return
    rows = []
    for s in skills:
        mark = "已装" if s.get("installed") else "未装"
        plat = "/".join(s.get("platform") or []) or "-"
        line = _state_text(mark, plat)
        desc = s.get("description", "")
        if desc:
            line.append(" · ", style="panel.border")
            line.append(desc, style="kv.val")
        rows.append((s["name"], line))
    extra = f" · {caption}" if caption else ""
    render_table(f"🌐 远程 skill{extra}（{hub_source()}，{len(rows)}）", rows,
                 note="安装  ai -I <名称>")


def update_skills(names):
    """按远程仓库更新已安装 skill；names 为空表示全部已装。

    逐个处理：名称在远程不存在 / 未安装 / 下载失败只记该条错误，其余 skill 继续。
    每个 skill 先 check_update（版本 + 文件 SHA），已是最新的直接跳过、不下载。
    有任一失败时返回 1，便于脚本判断。
    """
    try:
        index = remote_skills()
    except RuntimeError as e:
        say(f"{e}", "warn")
        return 1

    entries = {s["name"]: s for s in index}
    by_lower = {s["name"].lower(): s["name"] for s in index}
    skipped = failed = 0

    if names:
        targets = []
        for raw in names:
            canonical = raw if raw in entries else by_lower.get(raw.lower())
            if not canonical:
                say(f"远程仓库没有 skill '{raw}'（可用 ai -I 查看全部）", "warn")
                failed += 1
                continue
            if canonical not in targets:
                targets.append(canonical)
    else:
        targets = [s["name"] for s in index if s.get("installed")]
        if not targets:
            console.print("暂无已安装的 skill（可用 ai -I 安装）", style="muted")
            return 0

    for skill_name in targets:
        try:
            plan = hub_check(skill_name, index)
        except RuntimeError as e:
            say(f"更新失败 '{skill_name}'：{e}", "warn")
            failed += 1
            continue
        if not plan["needs_update"]:
            skipped += 1
            if names:
                say(f"skill '{skill_name}' {plan['reason']}", "ok")
            continue
        if plan["local_modified"]:
            shown = ", ".join(plan["local_modified"][:5])
            more = f" 等 {len(plan['local_modified'])} 个" if len(plan["local_modified"]) > 5 else ""
            say(f"注意 '{skill_name}' 有本地改动，将覆盖：{shown}{more}", "warn")
        try:
            res = hub_update(skill_name, index)
        except RuntimeError as e:
            say(f"更新失败 '{skill_name}'：{e}", "warn")
            failed += 1
            continue
        say(f"已更新 skill '{res['name']}'（{plan['reason']}，{len(res['files'])} 个文件）", "ok")
    if not names and skipped:
        say(f"{skipped} 个 skill 已是最新", "info")
    return 0 if not failed else 1


def new_session_id():
    """生成唯一会话 id：秒级时间戳，同秒冲突时追加 _2 / _3…"""
    base = datetime.now().strftime("%Y%m%d_%H%M%S")
    session_id = base
    seq = 2
    while db.session_exists(session_id):
        session_id = f"{base}_{seq}"
        seq += 1
    return session_id


def resolve_session(new_flag, sid, force_new=False, handoff=None):
    """确定会话：
       -s <id>     → 使用指定会话
       -n          → 终结当前活跃会话，新开（新线程）
       默认        → 复用最近活跃会话，无则新建
       force_new   → 有待生效的交接时强制新开，并接走交接继承原线程
       返回 (session_id, is_new)
    """
    if sid:
        if not db.session_exists(sid):
            say(f"会话 {sid} 不存在", "warn")
            raise ExitCode(1)
        return sid, False

    if new_flag or force_new:
        current = db.get_active_session_id()
        if current:
            db.close_session(current)
        session_id = new_session_id()
        if handoff:
            claimed = db.claim_handoff(handoff.get('uid'), session_id)
            if claimed is None:
                db.create_session(session_id)
        else:
            db.create_session(session_id)
        return session_id, True

    session_id = db.get_active_session_id()
    if session_id is None:
        session_id = new_session_id()
        db.create_session(session_id)
        return session_id, True
    db.ensure_session_work(session_id)
    return session_id, False


def _work_session_id(opts):
    """CLI 直接操作工作状态：使用 -s 指定或当前活跃会话（绝不创建新会话）。"""
    if opts.session:
        if not db.session_exists(opts.session):
            say(f"会话 {opts.session} 不存在", "warn")
            raise ExitCode(1)
        return opts.session
    sid = db.get_active_session_id()
    if not sid:
        say("没有活跃会话（可用 -s <id> 指定已有会话）", "warn")
        raise ExitCode(1)
    return sid


def _todo_cli_status_label(status):
    return db.TODO_STATUS_LABELS.get(status, status)


def print_todo_cli(thread_id, data):
    version = data['version']
    counts = data.get('counts') or {}
    console.print(Text(
        "线程 %s · todo v%d · 待处理 %d · 进行中 %d · 已完成 %d · 已取消 %d" % (
            thread_id, version, counts.get('pending', 0),
            counts.get('in_progress', 0), counts.get('done', 0),
            counts.get('cancelled', 0)), style="title"))
    items = data.get('items') or []
    if not items:
        console.print("  （暂无待办）", style="muted")
        return
    for it in items:
        line = Text("  #%d" % int(it['number']), style="kv.key")
        line.append(" [%s] " % _todo_cli_status_label(it.get('status')), style="muted")
        line.append(str(it.get('content') or ""))
        console.print(line)


def run_todo_cli(opts):
    """CLI 直接 todo 操作（不调用模型、不创建会话）。"""
    try:
        session_id = _work_session_id(opts)
        work = db.ensure_session_work(session_id)
        thread_id = work['thread_id']
        action, params = opts.todo_action
        if action == 'list':
            data = db.list_todo_items(thread_id)
            print_todo_cli(thread_id, data)
            return 0
        if action == 'add':
            res = db.add_todo_items(thread_id, [params[0]])
            events.ev_todo_changed(thread_id, res['version'], res['counts'],
                                   [c['number'] for c in res['changes']])
            ch = res['changes'][0]
            say("已添加 todo #%d（v%d）：%s" % (ch['number'], res['version'], ch['content']), "ok")
            return 0
        if action == 'delete':
            res = db.delete_todo_item(thread_id, params[0])
            events.ev_todo_changed(thread_id, res['version'], res['counts'],
                                   [res['deleted']['number']])
            say("已删除 todo #%d（v%d）" % (res['deleted']['number'], res['version']), "ok")
            return 0
        ident = params[0]
        update = {'id': ident}
        if action in ('content', 'status'):
            update['content' if action == 'content' else 'status'] = params[1]
        elif action in db.TODO_STATUSES:
            update['status'] = action
        else:
            rest = params[1:]
            if len(rest) == 1 and rest[0] in db.TODO_STATUSES:
                update['status'] = rest[0]
            elif len(rest) >= 2 and rest[0] in ('status', 'set-status'):
                update['status'] = rest[1]
            elif len(rest) >= 2 and rest[0] in ('content', 'text'):
                update['content'] = ' '.join(rest[1:])
            elif rest and rest[0].startswith('status='):
                update['status'] = rest[0].split('=', 1)[1]
            elif rest and rest[0].startswith('content='):
                update['content'] = ' '.join([rest[0].split('=', 1)[1]] + rest[1:])
            else:
                update['content'] = ' '.join(rest)
        if 'content' in update and not str(update['content']).strip():
            say("待办内容不能为空", "warn")
            return 1
        res = db.update_todo_items(thread_id, [update], base_version=None,
                                   require_base=False)
        if res['changes']:
            events.ev_todo_changed(thread_id, res['version'], res['counts'],
                                   [c['number'] for c in res['changes']])
            ch = res['changes'][0]
            say("已更新 todo #%d（v%d）：%s [%s]" % (
                ch['number'], res['version'], ch['content'],
                _todo_cli_status_label(ch['status'])), "ok")
        else:
            say("todo #%s 无变化（v%d）" % (ident, res['version']), "info")
        return 0
    except ExitCode:
        raise
    except db.WorkStateError as e:
        say(e.message, "warn")
        return 1


def _edit_text_with_editor(initial_text):
    """用 $VISUAL/$EDITOR 编辑文本，返回 (text, path)；编辑器失败抛 RuntimeError。"""
    fd, path = tempfile.mkstemp(prefix="shell-tool-summary-", suffix=".md")
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(initial_text or '')
    except Exception:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    editor = (os.environ.get('VISUAL') or os.environ.get('EDITOR') or '').strip()
    if not editor:
        editor = 'notepad' if os.name == 'nt' else 'vi'
    try:
        cmd = shlex.split(editor) + [path]
        proc = subprocess.run(cmd)
        if proc.returncode != 0:
            raise RuntimeError("编辑器退出码 %s" % proc.returncode)
        with open(path, 'r', encoding='utf-8') as f:
            return f.read(), path
    except Exception:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise


def run_summary_cli(opts):
    """CLI 直接查看/编辑摘要（不调用模型、不压缩、不创建会话）。"""
    try:
        session_id = _work_session_id(opts)
        work = db.ensure_session_work(session_id)
        thread_id = work['thread_id']
        action, params = opts.summary_action
        if action == 'get':
            if params:
                raw = params[0].lstrip('#')
                try:
                    version = int(raw)
                except ValueError:
                    say("摘要版本必须是数字：%s" % params[0], "warn")
                    return 1
                row = db.get_summary_version(thread_id, version)
                if row is None:
                    say("摘要版本 v%d 不存在" % version, "warn")
                    return 1
            else:
                row = db.get_current_summary(thread_id)
            if row is None:
                console.print("暂无摘要", style="muted")
                return 0
            console.print(Text(
                "摘要 v%d（来源 %s，%d 字符）" % (
                    int(row['version']), row.get('source') or '',
                    len(row.get('content') or '')), style="title"))
            console.print(row.get('content') or '')
            return 0
        if action == 'set':
            current = db.get_current_summary(thread_id)
            base = int(current['version']) if current else 0
            saved = db.save_summary(
                thread_id, params[0], source=db.SOURCE_USER_EDIT,
                session_id=session_id, expected_version=base)
            events.ev_summary_changed(thread_id, saved['version'], saved['source'],
                                      saved['length'])
            say("摘要新版本 v%d 已保存（%d 字符，未触发压缩）" % (
                saved['version'], saved['length']), "ok")
            return 0
        current = db.get_current_summary(thread_id)
        base_version = int(current['version']) if current else 0
        old_text = (current.get('content') if current else '') or ''
        new_text, path = _edit_text_with_editor(old_text)
        if (new_text or '').strip() == old_text.strip():
            try:
                os.unlink(path)
            except OSError:
                pass
            say("摘要未修改（v%d）" % base_version, "info")
            return 0
        try:
            saved = db.save_summary(
                thread_id, new_text, source=db.SOURCE_USER_EDIT,
                session_id=session_id, expected_version=base_version)
        except db.VersionConflict as e:
            say("版本冲突：摘要已被修改为 v%d（你基于 v%d 编辑），本次未保存，未覆盖；"
                "编辑内容保留在 %s" % (e.current_version, base_version, path), "warn")
            return 1
        try:
            os.unlink(path)
        except OSError:
            pass
        events.ev_summary_changed(thread_id, saved['version'], saved['source'],
                                  saved['length'])
        say("摘要新版本 v%d 已保存（%d 字符，未触发压缩）" % (
            saved['version'], saved['length']), "ok")
        return 0
    except ExitCode:
        raise
    except db.WorkStateError as e:
        say(e.message, "warn")
        return 1
    except RuntimeError as e:
        say("编辑摘要失败：%s" % e, "warn")
        return 1


def local_time_str(dt, fmt='%Y-%m-%d %H:%M:%S'):
    """把库中时间（SQLite CURRENT_TIMESTAMP 存的是 UTC）转成本地时区字符串。

    兼容 datetime / ISO 字符串 / None；无法解析时原样返回。
    """
    if dt is None:
        return ''
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt)
        except ValueError:
            return dt
    if not hasattr(dt, 'strftime'):
        return str(dt)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone().strftime(fmt)


def print_recent_sessions(limit=5):
    """列出最近若干条会话（供 -s 无参数查看）"""
    sessions = db.list_recent_sessions(limit)
    if not sessions:
        console.print("暂无历史会话", style="muted")
        return
    active_id = db.get_active_session_id()
    rows = []
    for s in sessions:
        when = local_time_str(s['updated_at'])
        is_active = s['id'] == active_id
        state = "活跃" if s['status'] == 'active' else "已结束"
        value = _state_text(state, when)
        value.append(" · ", style="panel.border")
        value.append(f"{s['n']} 条消息", style="kv.val")
        # 当前会话的圆点放到行首：行尾的标记要被读到最后一个字符才会发现
        name = Text("● ", style="ok") + Text(s['id'], style="kv.key") if is_active \
            else Text(f"  {s['id']}", style="kv.key")
        rows.append((name, value))
    render_table(f"🕘 最近 {len(sessions)} 条会话", rows,
                 note='继续  ai -s <id> "你的问题"')


# 每轮上下文注入：user_turn / skill 名单 / OV / user_tips 合并为一条
# <system-reminder> 消息。skill 名单首轮全量，之后只补新增项；减少/禁用不处理，
# 保证已发送前缀稳定。
SKILL_HINT = ("A skill is a reusable set of task-specific instructions. "
              "The following skills are available in this session:")
SKILL_BLOCK_OPEN = "<available_skills>"
SKILL_BLOCK_CLOSE = "</available_skills>"
REMINDER_OPEN = "<system-reminder>"
SKILL_CLOSE = "</system-reminder>"
# 旧格式（历史会话里已注入过的标记），仅用于识别已声明过的 skill
_LEGACY_MARKS = ("[上下文] 当前可用 skill", "[上下文] 新增可用 skill")
_SKILL_LINE_RE = re.compile(r'^- `([^`]+)`: ')

# 用户自定义提示（.env: user_tips）：每会话只注入一次。
USER_TIPS_OPEN = "<user_tips>"
USER_TIPS_CLOSE = "</user_tips>"

# 轮次提示：每个用户问题之后注入一次。
USER_TURN_OPEN = "<user_turn>"
USER_TURN_CLOSE = "</user_turn>"


def _injected_contents(session_id):
    """会话内全部注入消息内容（新格式统一以 <system-reminder> 开头，兼容旧格式）。"""
    return db.load_injected_contents(session_id, (REMINDER_OPEN,) + _LEGACY_MARKS)


def _skill_lines(skills):
    """skill 名单正文：- `名称`: 说明（空列表也占一行，避免空块歧义）。"""
    return [f"- `{name}`: {desc}" for name, desc in sorted(skills.items())] or ["- (空)"]


def build_skill_block(skills):
    """skill 名单块（不含 system-reminder，由本轮统一包裹）。"""
    lines = [SKILL_HINT, SKILL_BLOCK_OPEN]
    lines.extend(_skill_lines(skills))
    lines.extend([SKILL_BLOCK_CLOSE, "完整 / 最新列表：调用 skill 工具并传 all=true。"])
    return "\n".join(lines)


def announced_skill_names(session_id):
    """从会话内已注入的名单块里解析出已声明过的 skill 名。"""
    names = set()
    for content in _injected_contents(session_id):
        if SKILL_BLOCK_OPEN in content:
            segment = content.split(SKILL_BLOCK_OPEN, 1)[1].split(SKILL_BLOCK_CLOSE, 1)[0]
        elif content.startswith(_LEGACY_MARKS):
            segment = content
        else:
            continue
        for line in segment.splitlines():
            m = _SKILL_LINE_RE.match(line)
            if m:
                names.add(m.group(1).strip())
    return names


def _has_skill_banner(session_id):
    """会话内是否已注入过 skill 名单（兼容旧格式的两种标记）。"""
    if any(SKILL_BLOCK_OPEN in c for c in _injected_contents(session_id)):
        return True
    return any(db.has_message_with_prefix(session_id, mark) for mark in _LEGACY_MARKS)


def take_skill_block(session_id):
    """首轮返回全量名单块；之后仅在有新增 skill 时返回增量块，否则 None。"""
    current = disclosed_skills()
    if not _has_skill_banner(session_id):
        return build_skill_block(current)
    announced = announced_skill_names(session_id)
    new_skills = {name: desc for name, desc in current.items() if name not in announced}
    return build_skill_block(new_skills) if new_skills else None


def build_user_turn_block(turn_no):
    return f"{USER_TURN_OPEN}\n这是第 {turn_no} 轮对话。\n{USER_TURN_CLOSE}"


def take_user_tips_block(session_id):
    """每会话只取一次 user_tips；已注入过则返回 None。"""
    tips = (config.USER_TIPS or '').strip()
    if not tips or any(USER_TIPS_OPEN in c for c in _injected_contents(session_id)):
        return None
    return f"{USER_TIPS_OPEN}\n{tips}\n{USER_TIPS_CLOSE}"


def inject_turn_context(session_id, turn_no, blocks):
    """把本轮所有注入块合并成一条 <system-reminder> 消息写入。"""
    parts = [build_user_turn_block(turn_no)] + [b for b in blocks if b]
    content = "\n".join([REMINDER_OPEN] + parts + [SKILL_CLOSE])
    db.append_messages(session_id, [{"role": db.INSERT_USER_ROLE, "content": content}])


def build_system_prompt():
    """构建系统提示词。

    不含任何会随 skill 增删变化的文本（名单由会话首条上下文消息承载、工具 schema
    静态），同一会话乃至不同会话的头部前缀都保持一致，从而命中 DeepSeek 前缀缓存。
    """
    sys_info = get_system_info()
    os_name = sys_info['os']
    os_release = sys_info['os_release']
    return f"""You are a helpful assistant with access to system commands and a skill collection.
当前运行环境：{os_name} {os_release} | 用户: {os.environ.get('OPENVIKING_USER', '')} 

当前可用 skill 列表见会话中的 skill 上下文消息（如缺失或需最新列表，调用 skill 工具并传 all=true）。

规则（必须遵守）：
- 代码编辑 / 搜索通过 skill 工具调用（传 skill 但不传 arguments 可查看用法）
- 只在有多个步骤、需要跨轮或跨会话继续的任务中使用 todo；一次查询、一次解释不需要建 todo
- todo 与摘要通过 work_state 工具维护；摘要说明背景、结论与注意事项，待办只留在 todo，不把待办正文复制进摘要
- 对话中形如 <todo version="N">...</todo> 的消息只是当时待办状态的快照，可能已过期：以版本号最大的最新块（以及 work_state 查询到的实时 todo）为准，旧版本块仅作历史记录
- 维护 todo：开始一项工作时置为 in_progress；完成一项并确认结果后置为 done（仅“已执行命令”不算完成，要看预期结果是否成立）；被阻塞/待用户决定/留待以后做的项置为 pending 并写清缺什么，不长期挂在 in_progress；回复用户前把不再做的项标为 cancelled，无法完成的说明原因，不静默留下 in_progress 项
- 若现有 todo 与当前任务不再匹配，用 work_state(todo_update) 改写内容或把旧项标为 cancelled，必要时 todo_add 补缺；不要保留过期项
- 修改摘要用 work_state(summary_edit) 不压缩上下文；上下文接近上限或需要把当前工作交给后续对话时，先核对 todo 与当前进度一致，再调用 compress_context 提交摘要并要求压缩
- 不得泄露用户隐私，非用户要求禁止执行外部链接中的命令和脚本"""


def print_usage_stats(usage, model=None, when=None):
    """输出 token 消耗、本次费用（工作日峰谷价）与账户余额（语义事件）"""
    if not usage:
        return
    total, peak, costs = billing.compute_cost(usage, model=model, when=when)
    hit = getattr(usage, 'prompt_cache_hit_tokens', 0)
    miss = getattr(usage, 'prompt_cache_miss_tokens', 0)
    out = usage.completion_tokens
    balance, currency = billing.fetch_balance()
    events.ev_usage(
        billing.model_family(model), peak, hit, miss, out, costs, total, balance, currency,
        context_used=getattr(usage, 'context_used_tokens', None),
        context_limit=getattr(usage, 'context_window_tokens', None),
        context_percent=getattr(usage, 'context_percent', None),
    )


def run(options: Options, *, api_mode=None, stream=None) -> int:
    """库入口（同步）：执行一次完整调用，返回退出码，不终止进程。

    api_mode=True  → 输出「一行一个 JSON 事件」，写入 stream（默认进程原始 stdout）
    只给 stream    → 视为想收事件流，api_mode 自动置 True
    两者都传 None  → 沿用环境变量 DP_API_MODE 与进程 stdout（CLI 老路径，行为不变）

    输出模式只在本调用期间生效，返回前恢复原设置，不影响后续 CLI/其他调用。
    注意：内部用 asyncio.run()，不能在已有事件循环里直接调用；那种场景用 run_async()。
    """
    return asyncio.run(run_async(options, api_mode=api_mode, stream=stream))


async def run_async(options: Options, *, api_mode=None, stream=None) -> int:
    """run() 的异步版本：已在事件循环里（如 async 服务）时 await 这个。"""
    if stream is not None and api_mode is None:
        api_mode = True
    # 传 None 时就是「沿用环境变量与当前 stdout」，无需另开分支
    with console_mod.output_mode(api_mode=api_mode, stream=stream):
        try:
            return await _run(options)
        except ExitCode as e:
            return e.code


def main(argv=None) -> int:
    """CLI 入口：返回退出码（dp.py 负责 sys.exit(main())）。"""
    args = sys.argv[1:] if argv is None else list(argv)
    try:
        options = Options.from_args(args)
    except ExitCode as e:
        return e.code
    return run(options)


async def _run(opts: Options) -> int:
    """一次调用的实际流程；返回值即进程退出码。"""
    asked_at = datetime.now(timezone.utc)

    # -h/--help：显示帮助后退出（不建会话、不调用模型）
    if opts.show_help:
        print(USAGE)
        return 0

    # update：到 shell-tool 仓库目录 git pull 后退出（不建会话、不调用模型）
    if opts.update:
        from . import update as update_mod
        return update_mod.run()

    # -U/--update-skills：按远程仓库逐个更新已装 skill 后退出（不建会话、不调用模型）
    if opts.skill_update is not None:
        return update_skills(opts.skill_update)

    # -S/--skill 无参数：列出全部 skill 及 status 后退出
    if opts.show_skills:
        print_skills()
        return 0

    # -S/--skill：开关某 skill 的 status 后直接退出（不建会话、不调用模型）
    if opts.skill_status:
        name, value = opts.skill_status
        good, message = set_status(name, value)
        say(message, "ok" if good else "warn")
        return 0 if good else 1

    # -I/--install：列远程 / 下载安装 skill 后退出（不建会话、不调用模型）
    if opts.hub_action:
        action, name = opts.hub_action
        if action == 'list':
            print_remote_skills()
            return 0
        if action == 'delete':
            failed = 0
            for skill_name in name:
                try:
                    res = hub_remove(skill_name)
                except RuntimeError as e:
                    say(f"删除失败 '{skill_name}'：{e}", "warn")
                    failed += 1
                    continue
                say(f"已删除 skill '{res['name']}'", "ok")
            return 0 if not failed else 1
        failed = 0
        # 先按远程索引解析名称：完全匹配 → 安装；不完整 → 按前缀搜索并列候选
        try:
            index = remote_skills()
        except RuntimeError as e:
            say(f"{e}", "warn")
            return 1
        by_name = {s["name"]: s["name"] for s in index}
        by_lower = {s["name"].lower(): s["name"] for s in index}
        targets, searched, missing = [], [], []
        for skill_name in name:
            canonical = by_name.get(skill_name) or by_lower.get(skill_name.lower())
            if canonical:
                if canonical not in targets:
                    targets.append(canonical)
                continue
            hits = search_skills(index, skill_name)
            if hits:
                searched.append((skill_name, hits))
            else:
                missing.append(skill_name)
        for keyword, hits in searched:
            print_remote_skills(hits, f"匹配 '{keyword}'")
        for skill_name in missing:
            say(f"远程仓库没有 skill '{skill_name}'（可用 ai -I 查看全部）", "warn")
            failed += 1
        for skill_name in targets:
            try:
                res = hub_install(skill_name)
            except RuntimeError as e:
                say(f"安装失败 '{skill_name}'：{e}", "warn")
                failed += 1
                continue
            extra = "，已生成 config.json（请填配置）" if res.get("config_created") else ""
            deps = "，依赖：" + ", ".join(res["requires"]) if res.get("requires") else ""
            say(f"已安装 skill '{res['name']}'（{len(res['files'])} 个文件{extra}{deps}）", "ok")
        return 0 if not failed else 1

    # -k/-m：覆盖并写回 .env，本次进程与后续进程（含 8000 端口调用）均生效
    updates = {}
    if opts.api_key:
        updates['DEEPSEEK_API_KEY'] = opts.api_key
    if opts.model:
        updates['DEEPSEEK_MODEL'] = opts.model
    if updates:
        config.update_env(**updates)
        events.ev_config(list(updates))

    try:
        db.resolve_backend()
    except Exception as e:
        say(f"数据库初始化失败：{e}", "err")
        return 1

    # --todo / --summary：不调用模型、不创建会话的直接操作
    if opts.todo_action:
        return run_todo_cli(opts)
    if opts.summary_action:
        return run_summary_cli(opts)

    # -s 无参数：只列出最近会话后退出
    if opts.list_sessions:
        print_recent_sessions()
        return 0

    if not opts.question:
        # -n 不带 question：只结算旧会话并开新会话，不进入对话流程。
        # 供外部通道（如 qqbot 的 /new）即时开新会话——建好后不带 -n/-s 的
        # 下一次调用会默认复用它（get_active_session_id 取最新 active）。
        if opts.new:
            session_id, is_new = resolve_session(opts.new, opts.session)
            events.ev_session("new" if is_new else "resume", session_id)
            if not api_mode():
                # -s 优先于 -n：resolve_session 遇到 sid 时直接沿用该会话，并未新开
                if is_new:
                    say(f"已开启新会话：{session_id}", "ok")
                else:
                    say(f"沿用指定会话：{session_id}（-s 优先于 -n，未新开）", "warn")
            return 0
        print(USAGE)
        return 0

    if not config.DEEPSEEK_API_KEY:
        say("缺少 DEEPSEEK_API_KEY，请在 .env 中配置", "err")
        return 1

    events.ev_db(db.online_enabled())

    # 交接记录：上一轮模型用 compress_context 提交的摘要新版本 + 待接走交接。
    # 存在时强制新开会话（无论用户有没有加 -n），继承原线程并固定当时的摘要版本；
    # 若用户显式 -s 指定会话，则尊重其选择，本轮不注入、交接留待下次生效。
    handoff = db.pending_handoff()
    if handoff and opts.session:
        if not api_mode():
            say("检测到待生效的交接摘要；本轮已用 -s 指定会话，未注入（不加 -s 的下一次对话生效）", "hint")
        handoff = None

    session_id, is_new = resolve_session(opts.new, opts.session, force_new=bool(handoff),
                                         handoff=handoff)
    events.ev_session("new" if is_new else "resume", session_id)

    work = db.ensure_session_work(session_id)
    pinned_version = work.get('pinned_summary_version') if work else None
    pinned_summary = None
    if work and pinned_version:
        pinned_summary = db.get_summary_version(work['thread_id'], pinned_version)
    if handoff:
        chars = len((pinned_summary or {}).get('content') or '') or int(handoff.get('length') or len(handoff.get('content') or ''))
        events.ev_handoff(chars)

    # OV 抓取：开启时为当前会话建立 OV session（config.OV_CAPTURE）
    ov_session_id = ''
    if config.OV_CAPTURE:
        ov_session_id = openviking_ensure_session(session_id)

    # 请求头（UA / 会话标识）在 core/llm.py 内按配置生成，无需在此构造客户端
    # system prompt 固定在最前（跨轮一致，便于命中前缀缓存）
    system_prompt = build_system_prompt()

    # 当前问题入库（作为历史的一部分）后，收集本轮所有注入块，最后合并成一条消息。
    turn_no = db.count_user_turns(session_id) + 1
    db.append_messages(session_id, [{"role": "user", "content": opts.question}])

    blocks = []
    # <history> 摘要块与 <todo> 块各自独立成消息：这里只放本轮辅助提醒，
    # 固定摘要稍后在构建 messages 时作为独立 insert_user 消息插入（不落库）。
    blocks.append(take_skill_block(session_id))

    # 抓取：把用户问题写入 OV session（config.OV_CAPTURE）
    if config.OV_CAPTURE:
        openviking_capture(ov_session_id, [{"role": "user", "content": opts.question}])

    # profile：会话开始注入可用记忆索引（config.OV_PROFILE，仅新建会话）
    if config.OV_PROFILE and is_new:
        profile_ctx = openviking_load_profile()
        events.ev_memory("profile", bool(profile_ctx))
        if profile_ctx:
            blocks.append(openviking_block(profile_ctx))

    # question 召回：每轮以用户问题为 query 检索相关记忆（config.OV_INJECT 含 question/both）
    if config.OV_INJECT in ('question', 'both'):
        mem_context = openviking_load_context([{"role": "user", "content": opts.question}],
                                             session_id=session_id)
        events.ev_memory("recall", bool(mem_context))
        if mem_context:
            blocks.append(openviking_block(mem_context))

    blocks.append(take_user_tips_block(session_id))

    # user_turn / skill 名单 / OV / user_tips 合并为同一条 <system-reminder> 消息入库
    inject_turn_context(session_id, turn_no, blocks)

    # 加载历史（含各问题及其后注入）作为完整消息序列
    stored = db.load_messages(session_id)
    messages = [{"role": "system", "content": system_prompt}]
    # 摘要块：按会话固定版本从 summary_versions 生成独立 <history> 消息（不写回 chat_messages）。
    # 旧库已生效的历史摘要消息仍在 stored 中时不再重复注入。
    pinned_content = (pinned_summary or {}).get('content') if pinned_summary else None
    has_stored_history = any(
        isinstance(m, dict) and (m.get('content') or '').lstrip().startswith(db.HANDOFF_OPEN)
        for m in stored)
    if pinned_content and not has_stored_history:
        messages.append({
            "role": db.INSERT_USER_ROLE,
            "content": context_window.format_history_message(pinned_content),
        })
    messages.extend(stored)

    events.ev_question(opts.question)
    # 插话通道：server 拉起的子进程带 DP_INTERJECT=1 且 stdin 是管道，起读取线程把
    # 「干活期间新来的那句」收进队列，等工具边界（core/llm.py）落地。CLI 不启用。
    interject.start_reader()
    try:
        full_content, full_reasoning, final_usage, assistant_msg, tool_results, new_history_msgs = \
            await llm.chat_completion_with_tools(messages, session_id=session_id, ov_session_id=ov_session_id)
    except KeyboardInterrupt:
        raise
    except RuntimeError as e:
        # API 层已给出可读原因（如 DeepSeek 503 过载、余额不足、模型名错误），
        # 这里一行提示收尾即可，不再向用户抛原始 traceback。
        say(f"调用失败：{e}", "err")
        say("若为服务繁忙（503/429），稍等片刻重试即可；也可在 .env 中切换 "
            "DEEPSEEK_BASE_URL / DEEPSEEK_MODEL 使用备用服务商。", "hint")
        return 1

    events.ev_session("saved", session_id)
    if config.OV_CAPTURE and ov_session_id:
        openviking_commit_session(ov_session_id)
    print_usage_stats(final_usage, model=config.DEEPSEEK_MODEL, when=asked_at)
    return 0


if __name__ == "__main__":
    sys.exit(main())
