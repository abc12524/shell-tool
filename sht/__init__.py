"""sht — shell-tool 系内核的独立包。

本切片只包含与宿主无关的纯逻辑：
- Settings：显式注入的不可变配置（不在 import 时读环境变量）
- tools.envelope：统一工具结果信封
- skills：skill 注册/执行 + 远程技能仓库（GitHub / Gitea）
- tools：中性工具定义、注册表、并发分发、输出修剪与分流
- tools.system_tools：系统信息与跨平台命令执行

宿主负责：环境变量 / .env 读取、会话存储、协议适配、提示词拼装、事件渲染。
"""
from .settings import Settings
from .tools import ToolRegistry, ToolSpec
from .skills.registry import SkillRegistry
from .skills.hub import SkillHub

__all__ = ["Settings", "ToolRegistry", "ToolSpec", "SkillRegistry", "SkillHub"]
__version__ = "0.1.0"
