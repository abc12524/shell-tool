"""工具包：内核（schema / 注册 / 参数容错 / 并发分发）由 sht 提供。

shell-tool 专属工具（ask_user / compress_context / work_state）在宿主侧通过
ToolRegistry.register 注入；TOOLS 保持原有顺序与静态 schema（含 web_search 追加）。
"""
import asyncio  # noqa: F401  (保留旧模块导出，兼容外部引用 asyncio 的脚本)

from sht.tools import BUILTIN_SPECS, ToolRegistry
from sht.tools import parse_tool_arguments as _parse_tool_arguments
from .. import config, events
from . import _runtime
from .ask_user import ask_user
from .envelope import ok
from .handoff import compress_context
from .skill_tool import skill_tool
from .skill_hub import skill_hub
from .system_tools import get_system_info, execute_system_command
from .work_state import work_state
from .host_specs import HOST_TOOL_SPECS

__all__ = [
    "TOOLS",
    "process_tool_calls",
    "get_system_info",
    "execute_system_command",
    "ask_user",
    "skill_tool",
    "skill_hub",
    "compress_context",
    "work_state",
]

_registry = ToolRegistry(_runtime.settings(), skills=_runtime.skills(),
                         trimmer=_runtime.trimmer())


def _builtin_handler(name):
    """内置工具经宿主适配层转发，每次调用实时读取 config/trimmer 快照。"""
    if name == "get_system_info":
        return lambda args, ctx: ok(get_system_info())
    if name == "execute_system_command":
        return lambda args, ctx: execute_system_command(args.get("command", ""))
    if name == "skill":
        return lambda args, ctx: skill_tool(
            all=args.get("all", False), skill=args.get("skill", ""),
            arguments=args.get("arguments"), ctx=ctx)
    if name == "skill_hub":
        return lambda args, ctx: skill_hub(
            args.get("action", "list"), args.get("name", ""))
    raise KeyError(name)


for _builtin in BUILTIN_SPECS:
    _registry.register(_builtin["name"], _builtin["description"],
                       _builtin["parameters"], _builtin_handler(_builtin["name"]))


def _host_handler(name):
    if name == "ask_user":
        return lambda args, ctx: ask_user(args)
    if name == "compress_context":
        return lambda args, ctx: compress_context(
            args.get('content', ''), args.get('path', ''), (ctx or {}).get('session_id'))
    if name == "work_state":
        return lambda args, ctx: work_state(args, ctx)
    raise KeyError(name)


for _host_spec in HOST_TOOL_SPECS:
    _registry.register(_host_spec["name"], _host_spec["description"],
                       _host_spec["parameters"], _host_handler(_host_spec["name"]))

# TOOLS 顺序保持与拆分前完全一致（前缀缓存对 tools 段字节敏感）
_TOOL_ORDER = (
    "get_system_info", "ask_user", "execute_system_command", "skill", "skill_hub",
    "compress_context", "work_state",
)
TOOLS = [{"type": "function", "function": _registry.spec(_name)}
         for _name in _TOOL_ORDER if _registry.spec(_name) is not None]
if config.LLM_WEB_SEARCH:
    TOOLS.append({"type": "web_search"})


def _observe(ev):
    kind = ev.get("type")
    if kind == "tool_call":
        events.ev_tool_call(ev.get("name"), arguments=ev.get("arguments"),
                            raw=ev.get("raw"), call_id=ev.get("call_id"),
                            parse_error=ev.get("parse_error"))
    elif kind == "tool_result":
        events.ev_tool_result(ev.get("name"), ev.get("call_id"), ev.get("content"))


async def _execute_single_tool(tool_call, ctx=None):
    """异步执行单个工具调用，返回 tool 结果消息（保留旧函数名兼容调用方）。"""
    return await _registry.execute(tool_call, ctx, observer=_observe)


async def process_tool_calls(tool_calls, session_id=None):
    """异步并发执行工具调用，返回按输入顺序排列的 tool 消息列表。"""
    return await _registry.process_tool_calls(tool_calls, {"session_id": session_id},
                                              observer=_observe)
