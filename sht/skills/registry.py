"""skill 注册表：扫描 skill 目录，按脚本头部标准结构自动注册。

布局：<skill_dir>/<名称>/skill.py（同目录可放配置与 `_` 开头的助手模块）。
头部规范：
    # skill: <名称>
    # description: <一句话说明>
    # status: enable | disable   （可选，默认 enable；disable 不向 LLM 披露）
    # usage:
    #   <用法 / 参数 / 示例，可多行>
脚本定义 run(arguments: dict) -> str，返回统一信封字符串。

与旧实现的差异：不再修改进程 sys.path，而是为每个注册表实例创建独立命名空间包
加载技能，支持多线程与同进程多配置；同时保留 `skill.<目录名>.*` 的兼容别名，
让文档中允许的绝对导入写法继续可用。settings 显式传入，导入期不读取环境变量。
"""
import hashlib
import importlib
import importlib.machinery
import importlib.util
import json
import os
import re
import sys
import threading
import types
import uuid

from ..tools import envelope as _envelope_module
from ..tools.envelope import ok, error

_CACHE_VERSION = 2
_COMPAT_LOCK = threading.Lock()


def _ensure_compat_aliases():
    """给既有技能脚本的导入习惯留兼容别名。

    真实技能库里的脚本写 `from core.tools.envelope import ok, error`（旧 shell-tool）
    或 `from _envelope import ok, error`（部署到技能目录时）。只有进程里确实没有
    `core.tools.envelope` 时才补这个别名；不覆盖宿主自有的 core 包（即使宿主有
    同名 `core` 包但没导出 envelope，也只在缺的路径上补别名）。
    """
    with _COMPAT_LOCK:
        if "_envelope" not in sys.modules:
            sys.modules["_envelope"] = _envelope_module
        if "core.tools.envelope" in sys.modules:
            return
        core = sys.modules.get("core")
        if core is not None:
            tools = sys.modules.get("core.tools") or getattr(core, "tools", None)
            if getattr(tools, "envelope", None) is not None:
                return
        else:
            try:
                spec = importlib.util.find_spec("core")
            except (ImportError, ValueError):
                spec = None
            if spec is not None:
                return
            core = types.ModuleType("core")
            core.__path__ = []
            sys.modules["core"] = core
        tools = sys.modules.get("core.tools")
        if tools is None:
            tools = types.ModuleType("core.tools")
            tools.__path__ = []
            sys.modules["core.tools"] = tools
            try:
                core.tools = tools
            except Exception:
                pass
        try:
            tools.envelope = _envelope_module
        except Exception:
            pass
        sys.modules["core.tools.envelope"] = _envelope_module

_SKILL_RE = re.compile(r"^#\s*skill\s*:\s*(\S+)\s*$", re.I)
_DESC_RE = re.compile(r"^#\s*description\s*:\s*(.*)$", re.I)
_STATUS_RE = re.compile(r"^#\s*status\s*:\s*(\S+)\s*$", re.I)
_USAGE_RE = re.compile(r"^#\s*usage\s*:\s*(.*)$", re.I)
_HASH_RE = re.compile(r"^#\s?")

_DISABLED_VALUES = {"disable", "disabled", "off", "false", "0"}


def is_enabled(meta):
    """meta.status 是否启用（缺省视为启用；disable/disabled/off/false/0 视为停用）。"""
    value = str((meta or {}).get("status") or "enable").strip().lower()
    return value not in _DISABLED_VALUES


# 旧名兼容（既有调用方与适配层）
_is_enabled = is_enabled


def _parse_skill_header(path):
    """静态解析脚本头部（不导入执行），返回 meta 或 None。"""
    name = None
    description = ""
    status = "enable"
    usage_lines = []
    in_usage = False
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return None
    for raw in lines[:300]:
        line = raw.strip()
        if not line:
            if name is not None and in_usage:
                usage_lines.append("")
            continue
        if not line.startswith("#"):
            break
        m = _SKILL_RE.match(line)
        if m:
            name = m.group(1)
            continue
        if name is None:
            continue
        m = _DESC_RE.match(line)
        if m and not in_usage:
            description = m.group(1).strip()
            continue
        m = _STATUS_RE.match(line)
        if m and not in_usage:
            status = m.group(1).strip().lower()
            continue
        m = _USAGE_RE.match(line)
        if m:
            in_usage = True
            rest = m.group(1).strip()
            if rest:
                usage_lines.append(rest)
            continue
        if in_usage:
            usage_lines.append(_HASH_RE.sub("", line))
    if not name:
        return None
    return {
        "name": name,
        "description": description,
        "status": status,
        "usage": "\n".join(usage_lines).strip(),
        "path": path,
    }


def _fingerprint(path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return {"mtime": st.st_mtime, "size": st.st_size}


def _meta_from_cache(entry_meta, path):
    if not entry_meta:
        return None
    return {
        "name": entry_meta.get("name"),
        "description": entry_meta.get("description", ""),
        "status": entry_meta.get("status", "enable"),
        "usage": entry_meta.get("usage", ""),
        "path": path,
    }


def _meta_to_cache(meta):
    if not meta:
        return None
    return {
        "name": meta["name"],
        "description": meta["description"],
        "status": meta.get("status", "enable"),
        "usage": meta["usage"],
    }


def _rewrite_status_header(text, value):
    """把脚本头部里的 `# status:` 改写为 value（无则插入一行）。"""
    lines = text.split("\n")
    end = 0
    while end < len(lines):
        stripped = lines[end].strip()
        if stripped and not stripped.startswith("#"):
            break
        end += 1
    status_re = re.compile(r"^#\s*status\s*:", re.I)
    insert_at = None
    for i in range(end):
        if status_re.match(lines[i].strip()):
            lines[i] = "# status: %s" % value
            return "\n".join(lines)
        if insert_at is None and _DESC_RE.match(lines[i].strip()):
            insert_at = i + 1
    if insert_at is None:
        for i in range(end):
            if _SKILL_RE.match(lines[i].strip()):
                insert_at = i + 1
                break
    if insert_at is None:
        insert_at = end
    lines.insert(insert_at, "# status: %s" % value)
    return "\n".join(lines)


class SkillRegistry:
    def __init__(self, settings):
        self.settings = settings
        self._lock = threading.RLock()
        self._ns = "_sht_skills_" + uuid.uuid4().hex[:10]
        self._registry = {}
        self._aliases = {}
        _ensure_compat_aliases()
        self.reload()

    # ---------- 路径与缓存 ----------

    @property
    def skill_dir(self):
        return self.settings.skill_dir

    @property
    def cache_path(self):
        return os.path.join(self.settings.data_dir, "skill_registry.json")

    def _load_cache(self):
        try:
            with open(self.cache_path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict) or data.get("version") != _CACHE_VERSION:
            return {}
        files = data.get("files")
        return files if isinstance(files, dict) else {}

    def _save_cache(self, files):
        try:
            os.makedirs(os.path.dirname(self.cache_path) or ".", exist_ok=True)
            tmp = self.cache_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"version": _CACHE_VERSION, "files": files}, f,
                          ensure_ascii=False, indent=2)
            os.replace(tmp, self.cache_path)
        except OSError:
            pass

    def _iter_entries(self):
        skill_dir = self.skill_dir
        if not os.path.isdir(skill_dir):
            return
        for fn in sorted(os.listdir(skill_dir)):
            if fn.startswith("_") or fn.startswith("."):
                continue
            full = os.path.join(skill_dir, fn)
            if not os.path.isdir(full):
                continue
            entry = os.path.join(full, "skill.py")
            if os.path.isfile(entry):
                yield fn + "/skill.py", entry

    def _scan(self):
        registry = {}
        cached = self._load_cache()
        files = {}
        changed = False
        for key, path in self._iter_entries():
            fp = _fingerprint(path)
            if fp is None:
                continue
            entry = cached.get(key)
            if entry and entry.get("mtime") == fp["mtime"] and entry.get("size") == fp["size"]:
                cached_meta = entry.get("meta")
                meta = _meta_from_cache(cached_meta, path)
                files[key] = {"mtime": fp["mtime"], "size": fp["size"], "meta": cached_meta}
            else:
                meta = _parse_skill_header(path)
                files[key] = {"mtime": fp["mtime"], "size": fp["size"],
                              "meta": _meta_to_cache(meta)}
                changed = True
            if meta:
                registry[meta["name"]] = meta
        if changed or files != cached:
            self._save_cache(files)
        return registry

    # ---------- 注册表生命周期 ----------

    def _purge_modules(self):
        for alias, module in list(self._aliases.items()):
            if sys.modules.get(alias) is module:
                del sys.modules[alias]
        self._aliases.clear()
        for name in [m for m in list(sys.modules)
                     if m == self._ns or m.startswith(self._ns + ".")]:
            del sys.modules[name]

    def reload(self):
        """重新扫描技能目录并原地刷新注册表；清掉本实例命名空间下的技能模块。"""
        with self._lock:
            self._purge_modules()
            scanned = self._scan()
            self._registry.clear()
            self._registry.update(scanned)
            return dict(self._registry)

    def get(self, name):
        return self._registry.get(name)

    @property
    def registry(self):
        """当前注册表映射的实时引用（兼容旧宿主全局 REGISTRY 视图 / 测试打桩）。

        约定只读；reload 会原地清空并回填同一映射，旧引用可继续跟随最新结果。
        需要稳定副本请用 metas()。
        """
        return self._registry

    def metas(self):
        """全部已注册技能 meta 的副本快照：name -> {name, description, status, usage, path}。"""
        return {name: dict(meta) for name, meta in self._registry.items()}

    @staticmethod
    def is_enabled(meta):
        """判定 meta 是否启用（公开接口，替代对模块私有 _is_enabled 的依赖）。"""
        return is_enabled(meta)

    def list_skills(self):
        return {name: meta["description"] for name, meta in self._registry.items()}

    def disclosed_skills(self):
        return {name: meta["description"] for name, meta in self._registry.items()
                if is_enabled(meta)}

    def skills_overview(self):
        return {name: (meta.get("status", "enable"), meta["description"])
                for name, meta in self._registry.items()}

    def get_usage(self, name):
        meta = self._registry.get(name)
        if not meta:
            return error("未知 skill '%s'，可用: %s" % (name, ", ".join(self._registry) or "(空)"),
                         code="unknown_skill")
        return ok({"skill": name, "description": meta["description"], "usage": meta["usage"]})

    def set_status(self, name, status):
        """改写脚本头部 `# status:`，成功返回 (True, message) 并热刷新注册表。"""
        value = (status or "").strip().lower()
        if value not in ("enable", "disable"):
            return False, "status 只能是 enable 或 disable（收到 '%s'）" % status
        meta = self._registry.get(name)
        if not meta:
            return False, "未知 skill '%s'，可用: %s" % (name, ", ".join(self._registry) or "(空)")
        path = meta["path"]
        try:
            with open(path, "rb") as f:
                raw = f.read()
        except OSError as e:
            return False, "读取失败 - %s" % e
        has_bom = raw.startswith(b"\xef\xbb\xbf")
        newline = "\r\n" if b"\r\n" in raw else ("\r" if b"\r" in raw else "\n")
        try:
            text = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
        except UnicodeDecodeError as e:
            return False, "读取失败（非 UTF-8）- %s" % e
        fixed = _rewrite_status_header(text, value)
        if newline != "\n":
            fixed = fixed.replace("\n", newline)
        try:
            with open(path, "wb") as f:
                f.write(fixed.encode("utf-8-sig" if has_bom else "utf-8"))
        except OSError as e:
            return False, "写入失败 - %s" % e
        self.reload()
        return True, "skill '%s' 的 status 已设为 %s" % (name, value)

    # ---------- 模块加载与执行 ----------

    def _module_part(self, name):
        part = re.sub(r"[^0-9A-Za-z_]", "_", name) or "skill"
        if part[0].isdigit():
            part = "s_" + part
        digest = hashlib.sha1(str(name).encode("utf-8")).hexdigest()[:8]
        return "%s_%s" % (part, digest)

    def _alias_skill_package(self, folder, pkg):
        """给 `from skill.<目录名>._helper import ...` 的旧写法保留兼容别名。"""
        if not folder:
            return
        if "skill" not in sys.modules:
            try:
                spec = importlib.util.find_spec("skill")
            except (ImportError, ValueError, ModuleNotFoundError):
                spec = None
            if spec is None:
                root_spec = importlib.machinery.ModuleSpec(
                    "skill", loader=None, is_package=True)
                root_spec.submodule_search_locations = [self.skill_dir]
                root = importlib.util.module_from_spec(root_spec)
                root.__path__ = [self.skill_dir]
                sys.modules["skill"] = root
        alias = "skill." + folder
        if sys.modules.get(alias) is not pkg:
            sys.modules[alias] = pkg
            self._aliases[alias] = pkg

    def _ensure_pkg(self):
        if self._ns in sys.modules:
            return sys.modules[self._ns]
        spec = importlib.machinery.ModuleSpec(self._ns, loader=None, is_package=True)
        spec.submodule_search_locations = [self.skill_dir]
        pkg = importlib.util.module_from_spec(spec)
        pkg.__path__ = [self.skill_dir]
        sys.modules[self._ns] = pkg
        return pkg

    def _ensure_skill_pkg(self, name, meta):
        """每个技能一个子包（__path__ 指向技能目录），使 `from ._helper import ...` 可用。"""
        self._ensure_pkg()
        folder_path = os.path.dirname(meta["path"])
        folder = os.path.basename(folder_path)
        pkg_name = self._ns + "." + self._module_part(folder or name)
        if pkg_name in sys.modules:
            pkg = sys.modules[pkg_name]
        else:
            spec = importlib.machinery.ModuleSpec(pkg_name, loader=None, is_package=True)
            spec.submodule_search_locations = [folder_path]
            pkg = importlib.util.module_from_spec(spec)
            pkg.__path__ = [folder_path]
            sys.modules[pkg_name] = pkg
        self._alias_skill_package(folder, pkg)
        return pkg_name

    def get_module(self, name):
        """按名称取已注册技能的模块对象，不执行 run、不套信封；失败返回 None。"""
        meta = self._registry.get(name)
        if not meta:
            return None
        with self._lock:
            pkg_name = self._ensure_skill_pkg(name, meta)
            mod_name = pkg_name + ".skill"
            mod = sys.modules.get(mod_name)
            if mod is not None:
                return mod
            try:
                spec = importlib.util.spec_from_file_location(mod_name, meta["path"])
                if spec is None or spec.loader is None:
                    return None
                module = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = module
                try:
                    spec.loader.exec_module(module)
                except Exception:
                    sys.modules.pop(mod_name, None)
                    raise
                return module
            except Exception:
                return None

    def load_run(self, name):
        """取指定技能的 run(arguments) 入口（可被子类/宿主覆写以替换加载方式）。"""
        meta = self._registry.get(name)
        module = self.get_module(name)
        if module is None:
            raise ImportError("skill 模块导入失败: %s" % (meta["path"] if meta else name))
        run = getattr(module, "run", None)
        if not callable(run):
            raise AttributeError("skill 脚本缺少 run(arguments) 函数: %s" % meta["path"])
        return run

    # 旧名兼容
    def _load_run(self, name):
        return self.load_run(name)

    def execute(self, name, arguments, ctx=None):
        """执行指定 skill，返回规范信封字符串。

        只给 settings.skill_ctx_skills 名单内的 skill 注入 `_ctx`（含 session_id）；
        其余技能拿到的参数与模型发来的完全一致。
        """
        meta = self._registry.get(name)
        if not meta:
            return error("未知 skill '%s'，可用: %s" % (name, ", ".join(self._registry) or "(空)"),
                         code="unknown_skill")
        args = dict(arguments or {})
        if ctx and "session_id" in ctx and name in self.settings.skill_ctx_skills:
            args["_ctx"] = {"session_id": ctx.get("session_id")}
        try:
            result = self.load_run(name)(args)
        except Exception as e:
            return error("skill %s 执行失败 - %s" % (name, e), code="internal")
        if isinstance(result, str):
            return result
        return ok(result)

    def _help(self):
        return (
            "skill 合集（由 skill/ 目录脚本自动注册）：\n"
            "  - 列出全部 skill：传 all=true\n"
            "  - 查看某个 skill 用法：传 skill='名称'（不传 arguments）\n"
            "  - 执行某个 skill：传 skill='名称' 并传 arguments={参数}\n"
            "已注册 skill：" + (", ".join(sorted(self.disclosed_skills())) or "(空)")
        )

    def skill_tool(self, all=False, skill="", arguments=None, ctx=None):
        """skill 合集入口：列出 / 查用法 / 执行。"""
        if all:
            skills = self.disclosed_skills()
            return ok({"count": len(skills), "skills": skills})
        if skill:
            if arguments is not None:
                return self.execute(skill, arguments, ctx)
            return self.get_usage(skill)
        return self._help()
