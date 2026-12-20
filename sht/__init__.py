"""sht — shell-tool 系内核的独立包。

包含与宿主无关的纯逻辑：
- Settings：显式注入的不可变配置（不在 import 时读环境变量）
- tools.envelope：统一工具结果信封
- skills：skill 注册/执行 + 远程技能仓库（GitHub / Gitea）
- tools：中性工具定义、注册表、并发分发、输出修剪与分流
- tools.system_tools：系统信息与跨平台命令执行
- protocols：Responses / Chat Completions / Anthropic Messages 协议适配
  （请求体与头构造、SSE 解析、重试退避、usage 归一化、原生事件直通 + 累加）

宿主负责：环境变量 / .env 读取、会话存储、回合引擎与钩子、提示词拼装、事件渲染。
"""
from .settings import Settings
from .tools import ToolRegistry, ToolSpec
from .skills.registry import SkillRegistry
from .skills.hub import SkillHub
from .protocols import ProtocolError, StreamResult, get_adapter

__all__ = ["Settings", "ToolRegistry", "ToolSpec", "SkillRegistry", "SkillHub",
           "ProtocolError", "StreamResult", "get_adapter"]
__version__ = "0.3.0"
