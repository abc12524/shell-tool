"""工具内核：中性工具定义（JSON Schema）、注册表、参数容错与异步并发分发。

协议层（OpenAI function / Anthropic input_schema）由宿主的适配层从 ToolSpec 转换。
工具 schema 必须静态：不得包含 skill 名单等运行时变化内容，避免击穿前缀缓存。
"""
import asyncio
import json
import re

from .envelope import ok
from .system_tools import execute_system_command, get_system_info
from .output_trim import OutputTrimmer
from ..skills.registry import SkillRegistry
from ..skills.hub import SkillHub


def _schema(name, description, properties=None, required=None):
    return {
        "name": name,
        "description": description,
        "parameters": {
            "type": "object",
            "properties": properties or {},
            "required": required or [],
        },
    }


BUILTIN_SPECS = [
    _schema(
        "get_system_info",
        "获取当前操作系统的详细信息，包括系统类型、版本、架构等。适用于了解运行环境。",
    ),
    _schema(
        "execute_system_command",
        "执行系统命令（Linux/macOS bash 或 Windows PowerShell/CMD，按当前系统语法）。",
        {"command": {"type": "string", "description": "要执行的命令，如 'ls -la' / 'dir'"}},
        ["command"],
    ),
    _schema(
        "skill",
        "技能入口（skill/ 目录自动注册）：all=true 列出全部；"
        "仅传 skill 查看用法；skill+arguments 执行。",
        {
            "all": {"type": "boolean", "description": "true 时列出全部 skill"},
            "skill": {"type": "string",
                      "description": "skill 名称（列表见会话上下文或 all=true）"},
            "arguments": {"type": "object", "description": "执行参数对象；不传则返回用法"},
        },
    ),
    _schema(
        "skill_hub",
        "远程技能仓库（GitHub/Gitea）：list 列出可装技能；"
        "install/remove 按 name 安装/卸载。安装即信任并在进程内执行其代码。",
        {
            "action": {"type": "string", "description": "操作，默认 list"},
            "name": {"type": "string", "description": "技能名（install/remove 必填）"},
        },
    ),
]


class ToolSpec:
    """一个可注册的工具：公开 schema 与处理器（处理器不进 schema 输出）。"""

    __slots__ = ("name", "description", "parameters", "handler", "enabled")

    def __init__(self, name, description, parameters, handler, enabled=None):
        self.name = name
        self.description = description
        self.parameters = parameters
        self.handler = handler
        self.enabled = enabled

    def public(self):
        return {"name": self.name, "description": self.description,
                "parameters": self.parameters}

    def is_enabled(self):
        return True if self.enabled is None else bool(self.enabled())


def _closing_brackets(text):
    stack = []
    in_string = False
    escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            stack.append(ch)
        elif ch in "}]":
            if stack and ((ch == "}" and stack[-1] == "{")
                          or (ch == "]" and stack[-1] == "[")):
                stack.pop()
    if in_string:
        return None
    return "".join("}" if c == "{" else "]" for c in reversed(stack))


def parse_tool_arguments(raw):
    """解析工具调用参数 JSON，对尾随逗号 / 截断括号做容错。

    返回 (dict, None) 或 (None, error_msg)；合法 JSON 但不是对象（数组/标量）
    也按参数错误处理，避免后续 handler 收到非 dict。
    """
    if isinstance(raw, dict):
        return raw, None
    if not isinstance(raw, str):
        raw = raw or "{}"
    text = raw.strip()
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    else:
        if isinstance(parsed, dict):
            return parsed, None
        return None, "参数不是合法 JSON 对象（收到 %s）: %s" % (
            type(parsed).__name__, raw[:200])

    cleaned = re.sub(r",(\s*[}\]])", r"\1", text)
    try:
        parsed = json.loads(cleaned)
    except ValueError:
        pass
    else:
        if isinstance(parsed, dict):
            return parsed, None
        return None, "参数不是合法 JSON 对象（收到 %s）: %s" % (
            type(parsed).__name__, raw[:200])

    closing = _closing_brackets(cleaned)
    if closing:
        try:
            parsed = json.loads(cleaned + closing)
        except ValueError:
            pass
        else:
            if isinstance(parsed, dict):
                return parsed, None
    return None, "参数不是合法 JSON（已尝试容错修复仍失败）: %s" % raw[:200]


def _call_info(tool_call):
    if hasattr(tool_call, "function"):
        return (tool_call.function.name, tool_call.function.arguments, tool_call.id)
    fn = tool_call.get("function", {})
    return fn.get("name"), fn.get("arguments"), tool_call.get("id")


class ToolRegistry:
    """工具注册 + 分发。默认注册内置四件套；宿主用 register() 追加自己的工具。"""

    def __init__(self, settings, skills=None, trimmer=None):
        self.settings = settings
        self.skills = skills if skills is not None else SkillRegistry(settings)
        self.trimmer = trimmer if trimmer is not None else OutputTrimmer(settings, self.skills)
        self.hub = SkillHub(settings, self.skills)
        self._specs = {}

        for spec in BUILTIN_SPECS:
            self.register(spec["name"], spec["description"], spec["parameters"],
                          self._builtin_handler(spec["name"]))

    def _builtin_handler(self, name):
        if name == "get_system_info":
            return lambda args, ctx: ok(get_system_info())
        if name == "execute_system_command":
            return lambda args, ctx: execute_system_command(
                args.get("command", ""), self.settings, self.trimmer)
        if name == "skill":
            return lambda args, ctx: self.skills.skill_tool(
                all=args.get("all", False), skill=args.get("skill", ""),
                arguments=args.get("arguments"), ctx=ctx)
        if name == "skill_hub":
            return lambda args, ctx: self.hub.skill_hub(
                args.get("action", "list"), args.get("name", ""))
        raise KeyError(name)

    def register(self, name, description, parameters, handler, enabled=None):
        """注册（或覆盖）一个工具。handler(arguments: dict, ctx: dict) -> str。"""
        if not name or not callable(handler):
            raise ValueError("register 需要工具名与可调用的 handler")
        self._specs[name] = ToolSpec(name, description, parameters or {
            "type": "object", "properties": {}, "required": []}, handler, enabled)

    def has(self, name):
        return name in self._specs

    def spec(self, name):
        sp = self._specs.get(name)
        return sp.public() if sp and sp.is_enabled() else None

    def specs(self):
        """当前启用工具的公开 schema 列表（顺序稳定：内置在前，扩展按注册顺序）。"""
        return [sp.public() for sp in self._specs.values() if sp.is_enabled()]

    def names(self):
        return [name for name, sp in self._specs.items() if sp.is_enabled()]

    async def execute(self, tool_call, ctx=None, observer=None):
        """执行单个工具调用，返回 tool 消息 dict；任何异常都转为可回传模型的错误文本。"""
        function_name, raw_args, call_id = _call_info(tool_call)
        arguments, err = parse_tool_arguments(raw_args)
        if err:
            self._emit(observer, {"type": "tool_call", "name": function_name,
                                  "call_id": call_id, "raw": raw_args, "parse_error": err})
            return {
                "role": "tool",
                "tool_call_id": call_id,
                "content": "Error: 工具 %s 参数不是合法 JSON，无法执行 - %s" % (
                    function_name, err),
            }

        self._emit(observer, {"type": "tool_call", "name": function_name,
                              "call_id": call_id, "arguments": arguments})
        spec = self._specs.get(function_name)
        context = dict(ctx or {})
        if spec is None or not spec.is_enabled():
            result_str = "Error: 未知工具 %s" % function_name
        else:
            try:
                loop = asyncio.get_running_loop()
                result = await loop.run_in_executor(None, spec.handler, arguments, context)
                result_str = result if isinstance(result, str) else str(result)
            except Exception as e:
                result_str = "Error: 工具 %s 执行失败 - %s" % (function_name, e)

        self._emit(observer, {"type": "tool_result", "name": function_name,
                              "call_id": call_id, "content": result_str})
        return {"role": "tool", "tool_call_id": call_id, "content": result_str}

    @staticmethod
    def _emit(observer, event):
        if observer is None:
            return
        try:
            observer(event)
        except Exception:
            pass

    async def process_tool_calls(self, tool_calls, ctx=None, observer=None):
        """并发执行一批工具调用；无同步屏障，结果按输入顺序返回。"""
        if not tool_calls:
            return []
        tasks = [asyncio.ensure_future(self.execute(tc, ctx, observer)) for tc in tool_calls]
        idx_map = {id(t): i for i, t in enumerate(tasks)}
        results = [None] * len(tool_calls)
        pending = set(tasks)
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                results[idx_map[id(t)]] = t.result()
        return results
