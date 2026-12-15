#!/usr/bin/env python3
"""全局 Rich Console 实例，供各模块统一使用"""
from __future__ import annotations

import contextvars
import json
import os
import re
import sys
import threading
import time
import unicodedata
from contextlib import contextmanager

from rich.console import Console
from rich.live import Live
from rich.markdown import Markdown
from rich.padding import Padding
from rich.table import Table
from rich.text import Text
from rich.theme import Theme

# API 模式：stdout 不再直接输出终端文本，而是输出「一行一个 JSON 事件」的结构化流：
#   {"t":"content",  "content":"..."}  模型正文增量
#   {"t":"reasoning","content":"..."}  思考过程增量
#   {"t":"log",      "text":"..."}     诊断信息（状态行/工具调用/token 统计等）
#   {"t":"session"|"question"|"tool_call"|..., ...}  语义事件，见 core/events.py
# server/api.py 把每种事件映射成对应 SSE 事件，客户端按类型分别渲染，
# 从而既有干净的 Markdown 正文，又保留工具调用、用量、思考过程等信息。
#
# 模式来源有两处，按优先级：
#   1. 显式配置：进程内调用 core.main.run(..., api_mode=True, stream=buf)
#   2. 环境变量 DP_API_MODE=1：server/api.py spawn 子进程时注入（旧行为）
# 二者都在「调用时」求值，不再在 import 时固化成常量——同一进程里可切换模式，
# 也让 core.main 能被当作库调用（长驻进程不必靠新开进程换模式）。
_API_MODE_ENV = "DP_API_MODE"

# 显式配置放在 contextvar 里，而不是模块全局变量：
# 同一进程内若有两个调用重叠（服务里两个标签页、脚本并发、将来 api.py 改进程内），
# 各自持有自己的模式与目标流，不会把 A 的正文写进 B 的响应。默认 (None, None)
# = 未配置，回落环境变量与当前 stdout。
# 注意：run_in_executor 起的线程不继承 context；当前 events 的工具事件都在协程里发，
# 不受影响；若将来在工具线程里发事件，需用 contextvars.copy_context().run(...)。
_OVERRIDE: contextvars.ContextVar = contextvars.ContextVar(
    "shell_tool_output_override", default=(None, None))

# 进程真正的 stdout：在可能的 API 模式 stdout 替换之前捕获
_ORIGINAL_STDOUT = sys.stdout

# 工具在子线程执行时也可能打印，需保证一行事件原子写入，避免 JSON 被截断
_EMIT_LOCK = threading.Lock()


def _resolve():
    """一次读出（是否 API 模式, 事件目标流）——两者同源，不会取到撕裂组合。"""
    mode, stream = _OVERRIDE.get()
    if mode is None:
        mode = os.environ.get(_API_MODE_ENV) == "1"
    if stream is not None:
        return mode, stream
    # spawn 子进程时 sys.stdout 已被换成 _DiagStream；事件必须写回真正的 stdout，
    # 否则 emit → _DiagStream.write → emit 无限递归。
    # 其余情况（终端、redirect_stdout、pytest capsys）跟随当前 sys.stdout，
    # 让重定向/捕获能收到事件。
    if isinstance(sys.stdout, _DiagStream):
        return mode, _ORIGINAL_STDOUT
    return mode, sys.stdout


def api_mode() -> bool:
    """当前是否 API 模式（显式配置优先，否则读环境变量）"""
    return _resolve()[0]


def content_stream():
    """结构化事件的写入目标（仅 API 模式下被 emit 使用）"""
    return _resolve()[1]


@contextmanager
def output_mode(*, api_mode=None, stream=None):
    """临时切换输出模式，退出时恢复调用前的设置（供单次库调用用，嵌套安全）。

    作用域只覆盖当前线程 / 当前 asyncio 上下文，不影响其他并发调用。
    """
    token = _OVERRIDE.set((None if api_mode is None else bool(api_mode), stream))
    try:
        yield
    finally:
        _OVERRIDE.reset(token)


def _force_utf8(stream):
    """强制标准流使用 UTF-8。

    Windows 下当 stdout/stderr 被重定向到管道时，Python 默认用 locale 编码
    （中文系统为 cp936/GBK），Rich 会据此输出 GBK 字节并退化为 ASCII 边框；
    而 Server API 按 UTF-8 读取该管道，导致中文/边框部分乱码（格式化部分失效）。
    统一改回 UTF-8，保证重定向与终端下渲染一致。

    管道下同时关闭 \\n -> \\r\\n 翻译：CR 不是行分隔符，下游按 Markdown
    渲染时会被当普通字符吞掉，造成多行内容挤在一行、格式错乱。
    """
    try:
        if stream.isatty():
            stream.reconfigure(encoding="utf-8")
        else:
            stream.reconfigure(encoding="utf-8", newline="\n")
    except (AttributeError, ValueError, OSError):
        pass


# 工具在子线程执行时也可能打印，需保证一行事件原子写入，避免 JSON 被截断
# （_EMIT_LOCK 定义在文件前部：emit() / _output() 共用同一把锁）


def emit(kind: str, **fields):
    """API 模式：把一条结构化事件写成一行 JSON；终端/非 API 模式：不输出。

    事件只携带“变化的数据”，展示格式（emoji/颜色/表格）由客户端自行构建。
    """
    mode, stream = _resolve()
    if not mode:
        return
    payload = {"t": kind}
    payload.update(fields)
    try:
        line = json.dumps(payload, ensure_ascii=False)
        with _EMIT_LOCK:
            stream.write(line + "\n")
            stream.flush()
    except Exception:
        pass


def _output(kind: str, text: str):
    """正文/思考增量：API 模式发事件，否则原样写文本（重定向场景）"""
    mode, stream = _resolve()
    if mode:
        emit(kind, content=text)
    elif text:
        with _EMIT_LOCK:
            stream.write(text)
            stream.flush()


class _DiagStream:
    """API 模式下的兜底诊断通道。

    任何未被显式结构化的 print()/rich 输出都会经此转成 log 事件，
    保证既不会混进正文，也不会丢失。
    """

    encoding = "utf-8"
    errors = "replace"

    def write(self, text):
        if text:
            emit("log", text=text)
        return len(text) if text else 0

    def flush(self):
        pass

    def isatty(self):
        return False


_force_utf8(_ORIGINAL_STDOUT)
_force_utf8(sys.stderr)

# 环境变量已开启 API 模式时（spawn 子进程的老路径），把 sys.stdout 换成兜底诊断通道：
# 未结构化输出 -> log 事件；正文与事件走 _ORIGINAL_STDOUT。
# 进程内的 output_mode(api_mode=True) 不替换 sys.stdout——那是服务的控制台，
# 不该被接管；诊断输出留在服务日志里反而是对的。
if api_mode():
    sys.stdout = _DiagStream()


def __getattr__(name):
    """兼容旧的外部引用（仓库内已无调用）：取到的是实时值，不是 import 快照。"""
    if name == "_API_MODE":
        return api_mode()
    if name == "_CONTENT_STREAM":
        return content_stream()
    raise AttributeError(name)

# ── 终端视觉令牌 ────────────────────────────────────────────────────────────
# 统一在这里定义语义色与组件样式，events.py / main.py 只引用样式名而不写死颜色，
# 保证工具框、统计表、提示语共用同一套视觉语言（改一处即全局生效）。
# 颜色一律用固定灰阶（greyN）而非 "dim"：dim 是降亮度（SGR 2），在浅色终端
# 里会把中灰压到接近白色而不可见；greyN 是固定索引色，浅底/深底都可读。
THEME = Theme({
    # 灰阶取中间段（grey54~grey62）：更亮的灰在白底浅色终端里会消失，更暗的在深底看不见
    "accent":       "bold cyan",     # 主强调：标题、提示符
    "title":        "bold",          # 区块标题
    "muted":        "grey58",        # 次要文字（分隔符、状态副词）
    "hint":         "grey54",        # 操作提示（怎么用）
    "ok":           "green",
    "warn":         "yellow",
    "err":          "bold red",
    "kv.key":       "grey62",        # 清单左列（键/标识）
    "kv.val":       "default",       # 清单右列（跟随终端前景色）
    "kv.num":       "bold",          # 数字列（靠右对齐 + 加粗，不靠颜色区分）
    "panel.border": "grey54",        # 工具框描边
    "panel.title":  "bold cyan",     # 工具框标题
    "section.label": "grey58",       # 框内分区标题
    "tbl.head":     "grey54",        # 表头
    # 行内代码：rich 默认「bold cyan on black」，浅色终端里那块黑底很扎眼，去掉底色
    "markdown.code": "cyan",
})

# 思考过程的终端样式（淡色斜体，和正文区分）
_THINK_STYLE = "grey58 italic"

console = Console(highlight=False, theme=THEME)


# 终端下 Live 每秒最多重绘次数。cmd/conhost 对「上移光标 + 清行 + 重画」较慢，
# 逐 token 重绘（可达数十次/秒）会明显闪烁；限制到 ~6 次/秒并只重绘变化内容即可。
_LIVE_FPS = 6

# Live 区域的溢出策略。
#   "visible"  → 渲染全部内容，靠终端自然滚屏
#   "crop" / "ellipsis" → 裁剪到屏幕高（画面冻结在开头，流式期间看不到新内容）
# 说明：单靠 "visible" 在内容高于屏幕时会重复刷屏——Live 每帧重绘整个累积内容，
# 而光标上移的行数不能超过屏幕可视区，超出部分擦不掉，于是每帧把上半段再打一遍。
# 真正的约束是「重绘区域必须有界」：本模块让 Live 只持有当前未结算的块，
# 块一完成就转成永久输出（见 _LiveStream._settle）。
_LIVE_OVERFLOW = "visible"

# Live 区域最多占几行：终端高度减去预留（末行常被下一轮提示占用，且留一行余量）
_LIVE_RESERVE = 2

# 先原文、后渲染：一个块开始输出时先按纯文本即时跟打（不做 Markdown 解析，
# 便宜、也不会因为重新折行而左右跳动）；满足下面任一条件就把这块「结算」：
#   1) 块结束（出现空行，且不在代码围栏内）—— 正常情况，一段写完就渲染
#   2) 静默超过 _RAW_IDLE_SECONDS 且块已结束 —— 模型停顿时及时定格，不必等下一个 token
#      （块未结束不结算：半截表格/列表被切开后，后半没有表头会退化成原文段落）
#   3) 块高于 Live 预算 —— 兜底，防止重绘区域超出屏幕（超屏就会重复刷屏）
# 关掉原文阶段（DP_RAW_ECHO=0）就退回「边收边渲染」的旧行为。
_RAW_ECHO = os.environ.get("DP_RAW_ECHO", "1") != "0"
_RAW_IDLE_SECONDS = float(os.environ.get("DP_RAW_IDLE_SECONDS", "0.45"))


def _vis_width(text: str) -> int:
    """终端显示宽度：CJK / 全角字符按 2 列计，组合符按 0 列。"""
    width = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def _est_lines(text: str, width: int) -> int:
    """粗估渲染行数：按显示宽度折行，空行计 1 行。

    只用于判断「尾部是否还装得下」，允许有偏差；真正渲染仍交给 Rich。
    """
    if not text:
        return 0
    width = max(1, width)
    total = 0
    for line in text.split("\n"):
        total += max(1, -(-_vis_width(line) // width))
    return total


# 段落边界：一个空行（允许行内只有空白）
_PARA_BREAK = re.compile(r"\n[ \t]*\n")

# 块结束标志：文本以空行收尾（说明模型写完了一段）
_TRAILING_BLANK = re.compile(r"\n[ \t]*\n[ \t]*$")


def _fence_state(text: str, in_fence: bool = False, lang: str = ""):
    """扫描代码围栏，返回 (是否仍处于未闭合围栏内, 围栏语言)。

    in_fence / lang 为扫描前的初始状态：结算点可能落在代码块内部，此时
    text 的第一条 ``` 是「闭合」而不是「开启」，必须带着初始状态判断。
    """
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("```"):
            if in_fence:
                in_fence, lang = False, ""
            else:
                in_fence, lang = True, stripped[3:].strip()
    return in_fence, lang


def _hard_cut(tail: str, width: int, budget: int) -> int:
    """没有安全段边界（超长代码块 / 单段长文）时，从尾部往前回退按行切。"""
    lines = tail.split("\n")
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line) + 1)
    acc = 0
    for i in range(len(lines) - 1, -1, -1):
        acc += max(1, -(-_vis_width(lines[i]) // max(1, width)))
        if acc > budget:
            return offsets[i + 1] if i + 1 < len(offsets) else len(tail)
    return 0


def _safe_commit_end(tail: str, width: int, budget: int, in_fence: bool = False) -> int:
    """在 tail 中找出可安全提交（永久输出）的字符位置，0 表示不需要提交。

    优先在「空行 + 不在代码块内」处切分：Markdown 按块渲染，段边界切分后
    前后两段各自渲染的结果与整体渲染一致，不会破坏表格/列表结构。
    找不到安全点时退回按行硬切；硬切若落在代码块内部，由 _settle 补围栏闭合、
    由 _render 补围栏开启，保证代码逐行呈现而不是并成一段。
    """
    if budget <= 0 or _est_lines(tail, width) <= budget:
        return 0
    state = in_fence
    pos = 0
    for match in _PARA_BREAK.finditer(tail):
        state, _ = _fence_state(tail[pos:match.start()], state)
        pos = match.end()
        if state:
            continue
        rest = tail[pos:]
        if rest.strip() and _est_lines(rest, width) <= budget:
            return pos
    return _hard_cut(tail, width, budget)


_TABLE_DELIM = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)+\|?\s*$")


def _is_table_row(line: str) -> bool:
    return line.strip().startswith("|")


def _table_continuation(head: str, tail: str):
    """硬切落在表格内部时，返回 (表头行, 分隔行) 供后半补回表头；否则 None。

    没有表头+分隔行的表格行只是普通段落文字，后半会按原文把竖线全露出来。
    """
    head_lines = head.rstrip("\n").split("\n")
    tail_first = next((ln for ln in tail.split("\n") if ln.strip()), "")
    if not head_lines or not _is_table_row(head_lines[-1]) or not _is_table_row(tail_first):
        return None
    start = len(head_lines) - 1
    while start > 0 and _is_table_row(head_lines[start - 1]):
        start -= 1
    table = head_lines[start:]
    if len(table) >= 2 and _TABLE_DELIM.match(table[1]):
        return table[0], table[1]
    return None


class _LiveStream:
    """流式渲染基类：先原文跟打，块完成后渲染成 Markdown。

    终端路径分两个阶段，节奏不变（增量一到就跟打，不攒批）：
      原文阶段：增量以纯文本塞进 Live，即时可见；不做 Markdown 解析，所以不会
                因为表格列宽/折行反复重算而左右跳动，CPU 开销也最低。
      渲染阶段：块「结算」时先擦掉该块的原文，再用 Markdown 打印一次；结算后的
                内容变成永久输出，不再参与重绘。

    这样重绘区域始终只有当前这一个块，高度必然小于屏幕，从根本上避免「光标上移
    超出可视区、上半段被反复打印」的刷屏；整个累积内容逐帧重绘的 O(n²) 也没有了。

    非终端路径（被 Server API 捕获为管道时）：把增量原样交给下游渲染，
    避免服务端先渲染一遍、客户端再渲染一遍导致的格式错乱。
    """

    _kind = "content"   # 子类覆盖：passthrough 时的事件类型
    _fps = _LIVE_FPS    # 每秒最多重绘次数
    _raw_echo = _RAW_ECHO   # 是否启用「先原文、后渲染」

    def __init__(self):
        self._buf = []
        self._done = 0          # 已结算（渲染并永久输出）的字符数
        self._live = None
        self._last = 0.0        # 上次重绘时间（节流）
        self._last_token = 0.0  # 上次收到增量的时间（静默判定）
        self._dirty = False
        self._raw_shown = False # 当前块是否已按原文打出（静默时需要结算）
        self._budget = 0        # Live 区域允许的行数
        self._open_fence = None # 结算点是否落在代码块内（None=不在，否则为语言标记）
        self._open_table = None # 结算点落在表格内时记住 (表头行, 分隔行)，给后半续上表头
        self._active = False
        self._lock = threading.RLock()
        self._timer = None
        self._passthrough = not console.is_terminal

    def _render(self, text):
        """子类覆盖：把文本渲染成最终形态（Markdown / 带样式的 Text）"""
        raise NotImplementedError

    def _raw_render(self, text):
        """子类覆盖：原文阶段的呈现（默认与最终形态相同）"""
        return self._render(text)

    def start(self):
        self._buf.clear()
        self._done = 0
        self._last = 0.0
        self._last_token = time.monotonic()
        self._dirty = False
        self._raw_shown = False
        self._open_fence = None
        self._open_table = None
        self._active = True
        if self._passthrough:
            self._live = None
            return self
        # 终端高度取不到（离屏/重定向）时按 24 行估，避免预算为 0 时永不结算
        self._budget = max(3, (console.height or 24) - _LIVE_RESERVE)
        self._live = Live(
            console=console,
            refresh_per_second=self._fps,
            auto_refresh=False,   # 关闭定时重绘，改为 feed 节流触发
            transient=False,
            vertical_overflow=_LIVE_OVERFLOW,
        )
        self._live.start(refresh=True)
        self._timer = threading.Thread(
            target=self._idle_loop, name="stream-idle", daemon=True)
        self._timer.start()
        return self

    def feed(self, delta: str):
        if not delta:
            return
        with self._lock:
            self._buf.append(delta)
            self._last_token = time.monotonic()
            self._dirty = True
            if self._passthrough:
                _output(self._kind, delta)
                return
            # 节流：距上次重绘不足一个刷新周期则先攒着，下个 token 再决定
            if time.monotonic() - self._last >= 1.0 / self._fps:
                self._flush_locked()

    def _idle_loop(self):
        """静默看门狗：模型停顿时把已结束的块及时结算，不必等下一个 token。

        只结算「块已结束」（结尾空行、不在围栏内）的块；仍有半截内容时不切断。
        否则切点会落在表格/列表中间：前半给出完整表格，后半没了表头+分隔行，
        Markdown 只能当普通段落按原文输出（竖线原样外露）。
        """
        while self._active:
            time.sleep(0.1)
            if not self._active:
                return
            with self._lock:
                if self._live is None or not self._raw_shown:
                    continue
                if time.monotonic() - self._last_token >= _RAW_IDLE_SECONDS:
                    block = "".join(self._buf)[self._done:]
                    if not block or not self._block_done(block):
                        continue
                    try:
                        self._flush_locked(force=True)
                    except Exception:
                        return   # Live 已关闭等异常，交给主流程收尾

    def _block_done(self, block: str) -> bool:
        """块是否结束：结尾是空行，且没停在代码围栏内。"""
        if not block.strip():
            return False
        in_fence, _ = _fence_state(
            block, self._open_fence is not None, self._open_fence or "")
        if in_fence:
            return False
        return bool(_TRAILING_BLANK.search(block))

    def _settle(self, part: str, next_table=None):
        """把一段已完成的文本渲染成永久输出（先擦掉原文，避免叠加）。

        若切点落在代码块内部，这一半补「闭合围栏」、下一半由 _render 补「开启围栏」，
        否则 Markdown 会把半截代码当普通段落，换行被吞成空格。
        若切点落在表格内部，next_table=(表头, 分隔行) 由 _render 给下一半续上，
        否则后半的表格行没有表头，只会按普通段落原样输出。
        """
        self._live.update(Text(""))
        self._live.refresh()
        in_fence, lang = _fence_state(
            part, self._open_fence is not None, self._open_fence or "")
        body = part.rstrip("\n")
        if in_fence:
            body += "\n```"
        if body.strip():
            console.print(self._render(body))
            # 块末尾的空行被 rstrip 掉了，补一记换行，保持段间距与整篇渲染一致
            if not in_fence and _TRAILING_BLANK.search(part):
                console.print()
        self._open_fence = lang if in_fence else None
        self._open_table = next_table
        self._done += len(part)
        self._raw_shown = False

    def _flush_locked(self, force: bool = False):
        """重绘一次：未完成的块继续以原文跟打，完成的块结算成渲染结果。"""
        if self._live is None:
            return
        text = "".join(self._buf)
        block = text[self._done:]

        if not block:
            if self._dirty:
                self._live.refresh()
                self._last = time.monotonic()
                self._dirty = False
            return

        width = console.width
        overflow = _est_lines(block, width) > self._budget
        done = force or self._block_done(block)
        if done or overflow:
            cut = len(block)
            next_table = None
            if overflow and not done:
                # 单块本身高于屏幕：退到安全切点，保证重绘区域不超屏
                safe = _safe_commit_end(
                    block, width, self._budget, self._open_fence is not None)
                if safe > 0:
                    cut = safe
                    rest_block = block[cut:]
                    tail_first = next(
                        (ln for ln in rest_block.split("\n") if ln.strip()), "")
                    if self._open_table and _is_table_row(tail_first):
                        next_table = self._open_table   # 同一张表继续被切，沿用表头
                    else:
                        next_table = _table_continuation(block[:cut], rest_block)
            self._settle(block[:cut], next_table)
            rest = text[self._done:]
            if rest:
                self._live.update(self._raw_render(rest))
                self._live.refresh()
                self._raw_shown = True
        else:
            self._live.update(
                self._raw_render(block) if self._raw_echo else self._render(block))
            self._live.refresh()
            self._raw_shown = True

        self._last = time.monotonic()
        self._dirty = False

    def _flush(self):
        """重绘一次（加锁入口，供外部/测试直接驱动）。"""
        with self._lock:
            self._flush_locked()

    def finish(self):
        self._active = False
        if self._timer is not None:
            self._timer.join(timeout=1.0)   # 先停看门狗，避免收尾时并发重绘
            self._timer = None
        with self._lock:
            if self._live is not None:
                self._flush_locked(force=True)   # 剩余未结算的块一次性渲染
                # 此时 Live 区域已清空（原文已被渲染结果取代），stop 不会再打印一次
                self._live.stop()
                self._live = None
            return "".join(self._buf)

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.finish()


class LiveMarkdown(_LiveStream):
    """流式 Markdown 渲染器：原文即时跟打，块完成后渲染成 Markdown"""

    _kind = "content"

    def _raw_render(self, text):
        # 原文阶段不解析 Markdown：保持输入原样，半截表格/列表不会反复重排列宽
        return Text(text)

    def _render(self, text):
        if self._open_fence is not None:
            # 本段起点在代码块内部（上一段被硬切），补上开启围栏再渲染
            text = "```" + self._open_fence + "\n" + text
        if self._open_table:
            # 本段起点在表格内部（上一段被硬切），补回表头+分隔行，否则只是普通段落
            header, delim = self._open_table
            text = header + "\n" + delim + "\n" + text
        return Markdown(flatten_headings(text), justify="left")


class LiveReasoning(_LiveStream):
    """流式思考过程渲染器（非终端下同样原样转发，交客户端渲染）"""

    _kind = "reasoning"

    def _render(self, text):
        return Text(text, style=_THINK_STYLE)


_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")


def flatten_headings(text: str) -> str:
    """把 Markdown 标题降级成「加粗独立行」。

    rich 的标题是居中大字（h1/h2 还带下划线），在连续的会话输出里像一条装饰横幅；
    左对齐加粗更接近正文重点，也不额外占空行。代码块里的 # 注释保持原样。
    """
    if "#" not in text:
        return text
    lines, in_code = [], False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_code = not in_code
            lines.append(line)
            continue
        match = None if in_code else _HEADING.match(line)
        lines.append(f"**{match.group(2)}**" if match else line)
    return "\n".join(lines)


def render_markdown(text: str):
    """一次性渲染 Markdown

    justify="left"：rich 默认两端对齐，中文段落会被硬撑出大段空隙；
    终端里左对齐更好读，避免长句被拉成「稀疏的一行」。
    """
    console.print(Markdown(flatten_headings(text), justify="left"))


def _block(title, body, note=None):
    """统一的区块排版：空行 + 标题 + 内容 +（可选）操作提示。

    所有清单类输出共用这一个外壳，保证标题、缩进、与后续提示的间距一致。
    note 可含多行，每行都按同一缩进对齐（提示语能按「键 + 说明」竖排）。
    内容整体左缩进 2 格：与标题对齐，同时让表格右端不带多余空白（pad_edge=False）。
    title 允许传 Text：需要在标题里局部着色（如把「高峰时段」标成黄色）时用。
    """
    console.print()
    if isinstance(title, Text):
        console.print(Text("  ") + title)
    else:
        console.print(Text(f"  {title}", style="title"))
    console.print(Padding(body, (0, 0, 0, 2), expand=False))
    if note:
        for line in note.splitlines():
            console.print(Text(f"  {line}", style="hint"))


def render_table(title: str, rows: list[tuple[str, str]], style: str = "kv.key",
                 note: str | None = None):
    """两列清单：左列（标识/名称，可强调）左对齐，右列（描述）自动换行。

    无边框、无竖线——终端里表格线会和中文字符争宽度，反而显脏；
    用缩进 + 列对齐 + 灰阶层次来分区，浅色/深色终端都干净。
    """
    table = Table(
        box=None, show_header=False, show_edge=False,
        padding=(0, 2), pad_edge=False, expand=False,
    )
    table.add_column(justify="left", no_wrap=True)
    table.add_column(justify="left", overflow="fold", style="kv.val")
    for k, v in rows:
        # 键/值都允许传 Text（需要局部着色，如 enable/disable、当前项标记），其余按字符串处理
        table.add_row(k if isinstance(k, Text) else Text(str(k), style=style),
                      v if isinstance(v, Text) else str(v))
    _block(title, table, note)


def render_grid(title: str, header: list[str], rows: list[tuple], aligns: list[str] | None = None,
                note: str | None = None, foot: int = 0):
    """多列数字清单（统计/报表用）：表头灰阶小字，数字列右对齐便于纵向比对。

    foot=n：最后 n 行按「合计行」加粗（与明细拉开层次，不需要再画分隔线）。
    """
    aligns = aligns or ["left"] * len(header)
    table = Table(box=None, show_header=True, show_edge=False,
                  padding=(0, 2), pad_edge=False, expand=False, header_style="tbl.head")
    for name, align in zip(header, aligns):
        table.add_column(name, justify=align, no_wrap=True,
                         style="kv.num" if align == "right" else "kv.val")
    for i, row in enumerate(rows):
        bold = foot and i >= len(rows) - foot
        table.add_row(*[Text(str(c), style="title") if bold else str(c) for c in row])
    _block(title, table, note)


def _money(symbol: str, value: float) -> str:
    """金额：符号 + 4 位小数（单次开销普遍在 0.001 量级，2 位会全变成 0.00）"""
    return f"{symbol or ''}{value or 0:.4f}"


def _compact_int(value: int) -> str:
    """紧凑计数（1.0M / 2.3K）：只给元信息行用，明细列仍保留精确 token 数。"""
    value = int(value or 0)
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if value >= 1000:
        v = value / 1000
        return f"{v:.0f}K" if v >= 10 else f"{v:.1f}K"
    return f"{value}"


def _usage_title(evt):
    """标题：用量 + 模型 + 峰谷 + 缓存命中率。

    时段直接着色：高峰黄（贵）、空闲绿（便宜），比在括号里写一整行规则说明好读；
    命中率是省钱的关键指标（命中价约为未命中的 1/50），放在标题比藏在明细里有用。
    """
    period = (evt.get("period") or "").split("（")[0] or ("高峰时段" if evt.get("peak") else "空闲时段")
    title = Text("用量", style="title")
    model = evt.get("model") or ""
    if model:
        title.append("  " + str(model), style="kv.key")
    title.append(" · ", style="muted")
    title.append(period, style="warn" if evt.get("peak") else "ok")
    hit, miss = int(evt.get("hit") or 0), int(evt.get("miss") or 0)
    if hit + miss:
        title.append(" · 命中 ", style="muted")
        title.append(f"{hit / (hit + miss) * 100:.0f}%", style="kv.val")
    return title


def _usage_rows(evt):
    """明细行：标签 / tokens / 费用。零 token 的行费用写「—」，避免一排 ¥0.0000。"""
    symbol = evt.get("symbol")
    hit, miss, out = int(evt.get("hit") or 0), int(evt.get("miss") or 0), int(evt.get("out") or 0)
    return [
        ("输入 · 命中", f"{hit:,}", _money(symbol, evt.get("cost_hit", 0)) if hit else "—"),
        ("输入 · 未命中", f"{miss:,}", _money(symbol, evt.get("cost_miss", 0))),
        ("输出", f"{out:,}", _money(symbol, evt.get("cost_out", 0))),
        ("合计", f"{hit + miss + out:,}", _money(symbol, evt.get("total", 0))),
    ]


def _usage_meta(evt):
    """元信息：服务商 · 余额（一行），上下文占用另起一行。

    只用「·」分隔、不用 emoji：emoji 在 cmd/Windows Terminal 里宽度不一致，
    一行的对齐会歪；容量用 1.0M 这类紧凑写法，免得挤到折行。
    分段拼装：某段缺失时连分隔符一起省掉，不留悬空的「·」。
    上下文单独一行：数字最长，和余额挤一行时尾部容易被终端折行或截断；
    没有余额段（OpenCode Go）时它仍留在首行，不为一行放一句话就多占两行。
    """
    head = []
    provider = evt.get("provider")
    if provider:
        head.append([(str(provider), "kv.key")])
    # OpenCode Go 没有余额概念，整段省掉；失败时才写「查询失败」，别用「—」含糊过去
    has_balance = False
    if provider != "opencode-go":
        balance = evt.get("balance")
        symbol = "$" if (evt.get("currency") or "").upper() == "USD" else "¥"
        seg = [("余额 ", "muted")]
        seg.append((f"{symbol}{balance}", "ok") if balance is not None else ("查询失败", "hint"))
        head.append(seg)
        has_balance = True
    ctx = None
    used, limit = evt.get("context_used"), evt.get("context_limit")
    if used is not None and limit:
        ctx = [("上下文 ", "muted"), (f"{int(used):,} / {_compact_int(limit)}", "kv.val")]
        pct = evt.get("context_percent")
        if pct is not None:
            # 越接近上限越可能被截断：>90% 红、>70% 黄，其余保持强调色
            ctx.append((f" ({pct * 100:.1f}%)",
                        "err" if pct >= 0.9 else ("warn" if pct >= 0.7 else "accent")))
    if not head and not ctx:
        return None

    tail = Text("  ")
    for i, seg in enumerate(head):
        if i:
            tail.append(" · ", style="panel.border")
        for text, style in seg:
            tail.append(text, style=style)
    if ctx:
        if head and has_balance:
            tail.append("\n  ")            # 另起一行，缩进与首行一致
        elif head:
            tail.append(" · ", style="panel.border")
        for text, style in ctx:
            tail.append(text, style=style)
    return tail


def render_usage(evt):
    """一次调用的用量块：标题 + 三列明细 + 一行元信息。

    列间距压到 1 格（默认 2 格时标签和数字之间空一大片，眼睛要来回跳）；
    合计行补上 token 总数，让「合计」这一行在数字列上也成立。
    """
    table = Table(box=None, show_header=True, show_edge=False, padding=(0, 1),
                  pad_edge=False, expand=False, header_style="tbl.head")
    for name, align in (("项目", "left"), ("tokens", "right"), ("费用", "right")):
        table.add_column(name, justify=align, no_wrap=True,
                         style="kv.num" if align == "right" else "kv.val")
    rows = _usage_rows(evt)
    for i, row in enumerate(rows):
        bold = i == len(rows) - 1
        table.add_row(*[Text(str(c), style="title") if bold else str(c) for c in row])
    _block(_usage_title(evt), table)
    meta = _usage_meta(evt)
    if meta is not None:
        console.print(meta)


def say(message: str, level: str = "info"):
    """单行提示：统一缩进、图标与配色（ok / warn / err / info）。

    原文案里「⚠️ 两个空格」和「✅ 一个空格」混用，一列提示排下来就是错位的；
    统一成「图标 + 一个空格」，并交给主题着色，成功/警告/失败一眼可辨。

    API 模式下发成 log 事件而不是打印：spawn 子进程时这些文本会被 _DiagStream
    兜底成 log 事件，进程内调用若直接 print 就会落到服务控制台、客户端反而收不到。
    """
    icon, style = {
        "ok": ("✅", "ok"),
        "warn": ("⚠", "warn"),
        "err": ("❌", "err"),
        "info": ("·", "muted"),
    }.get(level, ("·", "muted"))
    if api_mode():
        emit("log", text=f"  {icon} {message}")
        return
    console.print(Text(f"  {icon} {message}", style=style))


def render_reasoning(text: str):
    """一次性渲染思考过程"""
    console.print(Text(text, style=_THINK_STYLE))
