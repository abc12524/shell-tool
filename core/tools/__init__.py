#!/usr/bin/env python3
"""工具包：原生 function 工具（系统信息 / 命令执行 / skill 合集）+ 工具调用分发器

tool 层只保留与运行环境强相关的少量原生工具；其他能力一律下沉为 skill/ 目录下的脚本，
由 skill_tool 扫描脚本头部自动注册并在进程内执行。
"""
import asyncio
import json
import re

from .envelope import ok
from .system_tools import get_system_info, execute_system_command
from .ask_user import ask_user
from .skill_tool import skill_tool
from .skill_hub import skill_hub
from .handoff import compress_context
from .work_state import work_state
from .. import config
from .. import events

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


# 工具定义列表（符合 OpenAI/DeepSeek 的 tool 格式）
# 原生 tool：系统信息 / 命令执行 / skill 统一入口。
# schema 保持完全静态：skill 名称与说明属于会变化的内容，放在会话首条上下文消息里，
# 避免安装 / 卸载 / 改名导致 tools 段变化、击穿前缀缓存。运行时列表一律走 skill(all=true)。
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_system_info",
            "description": "获取当前操作系统的详细信息，包括系统类型、版本、架构等。适用于了解运行环境。",
            "parameters": {
                "type": "object",
                "properties": {},
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "ask_user",
            "description": (
                "需要用户决定或补充信息时调用，返回用户的选择。"
                "单问题用 question+options，多问题用 questions 数组；选项的 next 可挂分支追问。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "questions": {
                        "type": "array",
                        "description": (
                            "问题数组（1~12 项，按顺序提问），与 question/options 二选一"
                        ),
                        "items": {
                            "type": "object",
                            "properties": {
                                "question": {
                                    "type": "string",
                                    "description": "问题文本"
                                },
                                "header": {
                                    "type": "string",
                                    "description": "可选短标签"
                                },
                                "options": {
                                    "type": "array",
                                    "description": "选项数组（1~20 项）；元素为字符串或 {label, value?, description?, next?}",
                                    "items": {
                                        "anyOf": [
                                            {"type": "string"},
                                            {
                                                "type": "object",
                                                "properties": {
                                                    "label": {"type": "string", "description": "显示文本"},
                                                    "value": {"type": "string", "description": "返回值（与 label 不同时）"},
                                                    "description": {"type": "string", "description": "补充说明"},
                                                    "next": {
                                                        "type": "array",
                                                        "description": "选中后追问的问题数组（同 questions 元素，最多 4 层）",
                                                        "items": {"type": "object"}
                                                    }
                                                },
                                                "required": ["label"]
                                            }
                                        ]
                                    }
                                },
                                "default": {
                                    "type": "integer",
                                    "description": "默认项序号"
                                }
                            },
                            "required": ["options"]
                        }
                    },
                    "question": {
                        "type": "string",
                        "description": "单个问题的问题文本（与 options 搭配使用）"
                    },
                    "options": {
                        "type": "array",
                        "description": "选项数组（1~20 项）；元素为字符串或 {label, value?, description?, next?}",
                        "items": {
                            "anyOf": [
                                {"type": "string"},
                                {
                                    "type": "object",
                                    "properties": {
                                        "label": {"type": "string", "description": "显示文本"},
                                        "value": {"type": "string", "description": "返回值（与 label 不同时）"},
                                        "description": {"type": "string", "description": "补充说明"},
                                        "next": {
                                            "type": "array",
                                            "description": "选中后追问的问题数组（同 questions 元素，最多 4 层）",
                                            "items": {"type": "object"}
                                        }
                                    },
                                    "required": ["label"]
                                }
                            ]
                        }
                    },
                    "default": {
                        "type": "integer",
                        "description": "单问题默认项序号"
                    },
                    "answers": {
                        "type": "array",
                        "description": (
                            "直接答案数组（按提问顺序填序号/选项原文/自定义文本；分支未触发则跳过）"
                        ),
                        "items": {"type": "string"}
                    },
                    "answer": {
                        "type": "string",
                        "description": "单问题直接答案（序号/选项原文/自定义文本）"
                    }
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "execute_system_command",
            "description": "执行系统命令（Linux/macOS bash 或 Windows PowerShell/CMD，按当前系统语法）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "要执行的命令，如 'ls -la' / 'dir'"
                    }
                },
                "required": ["command"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "skill",
            "description": (
                "技能入口（skill/ 目录自动注册）：all=true 列出全部；"
                "仅传 skill 查看用法；skill+arguments 执行。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "all": {
                        "type": "boolean",
                        "description": "true 时列出全部 skill"
                    },
                    "skill": {
                        "type": "string",
                        "description": "skill 名称（列表见会话上下文或 all=true）"
                    },
                    "arguments": {
                        "type": "object",
                        "description": "执行参数对象；不传则返回用法"
                    }
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "skill_hub",
            "description": (
                "远程技能仓库（GitHub/Gitea）：list 列出可装技能；"
                "install/remove 按 name 安装/卸载。安装即信任并在进程内执行其代码。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "操作，默认 list"
                    },
                    "name": {
                        "type": "string",
                        "description": "技能名（install/remove 必填）"
                    }
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "compress_context",
            "description": (
                "上下文压缩（交接文档）：上下文过长或把工作交给后续时调用。"
                "提交背景、结论、文件路径与注意事项，保存摘要新版本并请求压缩当前上下文；"
                "下一轮（无论是否 -n）自动新开会话并注入 <history>。"
                "待办留在 todo，不要复制进摘要；content 与 path 至少提供一个。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {
                        "type": "string",
                        "description": "摘要正文（Markdown）：背景、已完成工作、关键结论/路径、注意事项"
                    },
                    "path": {
                        "type": "string",
                        "description": "可选：本地文本文件，内容一并写入摘要"
                    }
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "work_state",
            "description": (
                "工作状态：todo 是线程待办（未完成项跨会话继承），摘要记录已完成工作与背景。"
                "action：todo_list 查看；todo_add 增待办；todo_update 改内容/状态（需 base_version）；"
                "summary_get 查看摘要/版本（可分页）；summary_edit 局部替换或追加生成新版本"
                "（需 base_version；不传 old_text 则追加 new_text）。"
                "改摘要不压缩上下文，需要交接压缩用 compress_context。"
                "<todo version=N> 是当时快照，以版本号最大的最新块为准。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["todo_list", "todo_add", "todo_update",
                                 "summary_get", "summary_edit"],
                        "description": "要执行的动作"
                    },
                    "base_version": {
                        "type": "integer",
                        "description": "期望版本（修改时必填）；summary_get 时为要查看的版本"
                    },
                    "items": {
                        "type": "array",
                        "description": "todo_add: [{content}]；todo_update: [{id, content?, status?}]",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string", "description": "短编号（如 3/#3）"},
                                "content": {"type": "string", "description": "待办内容"},
                                "status": {
                                    "type": "string",
                                    "enum": ["pending", "in_progress", "done", "cancelled"],
                                    "description": "待办状态"
                                }
                            }
                        }
                    },
                    "id": {
                        "type": "string",
                        "description": "单个 todo 短编号（如 3/#3）"
                    },
                    "status": {
                        "type": "string",
                        "enum": ["pending", "in_progress", "done", "cancelled"],
                        "description": "todo 状态"
                    },
                    "old_text": {
                        "type": "string",
                        "description": "summary_edit 要替换的旧片段（须唯一匹配）"
                    },
                    "new_text": {
                        "type": "string",
                        "description": "替换后的文本；无 old_text 时追加到末尾"
                    },
                    "offset": {
                        "type": "integer",
                        "description": "summary_get 起始偏移（字符）"
                    },
                    "max_chars": {
                        "type": "integer",
                        "description": "单页最大字符数"
                    }
                },
                "required": ["action"]
            }
        }
    },
]


# DeepSeek Responses API 内置 web 搜索工具（服务端自动执行）。
# 由 .env 的 LLM_WEB_SEARCH 控制开关；关闭后模型不再被提供该能力。
if config.LLM_WEB_SEARCH:
    TOOLS.append({"type": "web_search"})


# 工具名 → 执行函数 映射
TOOL_FUNCTIONS = {
    "get_system_info": lambda args: ok(get_system_info()),
    "ask_user": lambda args: ask_user(args),
    "execute_system_command": lambda args: execute_system_command(args.get('command', '')),
    "skill_hub": lambda args: skill_hub(args.get('action', 'list'), args.get('name', '')),
}

# 需要会话上下文的工具：handler(arguments, ctx)，ctx = {"session_id": ...}
# 与 TOOL_FUNCTIONS 分开，避免所有处理器都被迫接受未使用的 ctx 参数。
TOOL_FUNCTIONS_CTX = {
    "compress_context": lambda args, ctx: compress_context(
        args.get('content', ''), args.get('path', ''), ctx.get('session_id')),
    # skill 需要 session：后台任务（nohup_run）完成事件按会话归属，才能在下一轮被
    # 注入回上下文。见 core/notify.py 与 core/tools/skill_tool.py::execute
    "skill": lambda args, ctx: skill_tool(
        args.get('all', False), args.get('skill', ''), args.get('arguments'), ctx),
    "work_state": lambda args, ctx: work_state(args, ctx),
}


def _parse_tool_arguments(raw):
    """解析工具调用参数 JSON，对 LLM 常见输出瑕疵做容错。

    返回 (dict, None) 或 (None, error_msg)。解析失败时不再向上抛异常，
    交由调用方以 tool 错误信息回传给模型自纠。
    """
    if isinstance(raw, dict):
        return raw, None
    if not isinstance(raw, str):
        raw = raw or "{}"
    text = raw.strip()
    # 1) 直接解析
    try:
        return json.loads(text), None
    except json.JSONDecodeError:
        pass
    # 2) 去除尾随逗号 / 多余逗号
    cleaned = re.sub(r",(\s*[}\]])", r"\1", text)
    try:
        return json.loads(cleaned), None
    except json.JSONDecodeError:
        pass
    # 3) 截断场景：补全未闭合的 { [ 括号
    opens = sum(1 for c in cleaned if c in "{[")
    closes = sum(1 for c in cleaned if c in "}]")
    if opens > closes:
        try:
            return json.loads(cleaned + "}" * (opens - closes)), None
        except json.JSONDecodeError:
            pass
    return None, f"参数不是合法 JSON（已尝试容错修复仍失败）: {raw[:200]}"


async def _execute_single_tool(tool_call, ctx=None):
    """异步执行单个工具调用，返回 tool 结果消息（供并发执行）。

    参数 JSON 解析失败不再中断整轮执行，而是以 tool 错误信息回传模型自纠。
    ctx 为会话上下文（如 {"session_id": ...}），只有 TOOL_FUNCTIONS_CTX 里的工具会用到。
    """
    # 先取工具名与调用 id（不依赖参数解析，确保总能产出关联结果）
    if hasattr(tool_call, 'function'):
        function_name = tool_call.function.name
        raw_args = tool_call.function.arguments
        call_id = tool_call.id
    else:
        function_name = tool_call['function']['name']
        raw_args = tool_call['function']['arguments']
        call_id = tool_call['id']

    arguments, err = _parse_tool_arguments(raw_args)
    if err:
        events.ev_tool_call(function_name, raw=raw_args, call_id=call_id, parse_error=err)
        return {
            "role": "tool",
            "tool_call_id": call_id,
            "content": f"Error: 工具 {function_name} 参数不是合法 JSON，无法执行 - {err}",
        }

    events.ev_tool_call(function_name, arguments=arguments, call_id=call_id)

    # 执行对应函数（同步阻塞函数放到线程池，不阻塞事件循环）
    # 用 run_in_executor 而非 asyncio.to_thread（后者 3.9+），保证 Python 3.8 可用
    ctx_tool = TOOL_FUNCTIONS_CTX.get(function_name)
    handler = TOOL_FUNCTIONS.get(function_name)
    if ctx_tool:
        try:
            loop = asyncio.get_running_loop()
            result_str = await loop.run_in_executor(None, ctx_tool, arguments, ctx or {})
        except Exception as e:
            result_str = f"Error: 工具 {function_name} 执行失败 - {str(e)}"
    elif handler:
        try:
            loop = asyncio.get_running_loop()
            result_str = await loop.run_in_executor(None, handler, arguments)
        except Exception as e:
            result_str = f"Error: 工具 {function_name} 执行失败 - {str(e)}"
    else:
        result_str = f"Error: 未知工具 {function_name}"

    events.ev_tool_result(function_name, call_id, result_str)

    return {
        "role": "tool",
        "tool_call_id": call_id,
        "content": result_str
    }


async def process_tool_calls(tool_calls, session_id=None):
    """异步并发执行工具调用，返回 tool 结果消息列表（role=tool）

    无同步屏障：任务全部并发发起，谁先完成谁先返回（as_completed 逐个交付），
    不等待最慢者；返回列表按输入顺序排列（各结果自带 tool_call_id 关联），
    但执行/交付过程是流式的——快任务完成即输出，慢任务稍后跟上。
    session_id 透传给需要会话上下文的工具（如 compress_context 把交接文档记到当前会话）。
    """
    if not tool_calls:
        return []

    # 并发创建全部任务，无屏障逐个收集完成结果（FIRST_COMPLETED 循环）
    ctx = {"session_id": session_id}
    tasks = [asyncio.create_task(_execute_single_tool(tc, ctx)) for tc in tool_calls]
    idx_map = {id(t): i for i, t in enumerate(tasks)}
    results = [None] * len(tool_calls)
    done_count = 0
    pending = set(tasks)
    while pending:
        done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
        for t in done:
            idx = idx_map[id(t)]
            results[idx] = t.result()
            done_count += 1
            # print(f"⚡ 工具完成 ({done_count}/{len(tool_calls)}): {results[idx]['tool_call_id']}")

    return results
