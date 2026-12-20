"""skill 注册表入口：实现迁入 sht.skills.registry，这里保留 shell-tool 的模块级 API。

旧代码通过模块级函数（而不是类实例）访问注册表；模块全局 REGISTRY 由 __getattr__
动态指向当前注册表快照，reload_registry() / set_status() 后自动可见。
"""
import os

from .. import config
from . import _runtime

SKILL_DIR = config.SKILL_DIR
SKILL_BASE = config.SKILL_BASE
CACHE_PATH = os.path.join(config.DATA_DIR, "skill_registry.json")


def _registry_view():
    """兼容旧 REGISTRY：补齐旧版 meta 里的 module 字段（按各自目录名推导）。"""
    out = {}
    for name, meta in _runtime.skills()._registry.items():
        item = dict(meta)
        folder = os.path.basename(os.path.dirname(meta.get("path", "")))
        item.setdefault("module", "skill.%s.skill" % folder)
        out[name] = item
    return out


def __getattr__(name):
    if name == "REGISTRY":
        return _registry_view()
    raise AttributeError("module %r has no attribute %r" % (__name__, name))


def reload_registry():
    return _runtime.skills().reload()


def list_skills():
    return _runtime.skills().list_skills()


def disclosed_skills():
    return _runtime.skills().disclosed_skills()


def skills_overview():
    return _runtime.skills().skills_overview()


def get_usage(name):
    return _runtime.skills().get_usage(name)


def set_status(name, status):
    good, msg = _runtime.skills().set_status(name, status)
    if good:
        value = (status or "").strip().lower()
        msg = ("skill '%s' 的 status 已设为 %s"
               "（新会话生效；当前会话可 skill(all=true) 查看实时列表）" % (name, value))
    return good, msg


def get_module(name):
    return _runtime.skills().get_module(name)


def execute(name, arguments, ctx=None):
    return _runtime.skills().execute(name, arguments, ctx)


def skill_tool(all: bool = False, skill: str = "", arguments: dict = None, ctx=None):
    return _runtime.skills().skill_tool(all=all, skill=skill, arguments=arguments, ctx=ctx)
