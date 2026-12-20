"""远程技能仓库（GitHub / Gitea）：查看 / 安装 / 更新 / 卸载 skill。

仓库结构：index.json（根索引）+ <skill>/skill.py 等文件。
安装优先走 Contents API 只下载目标子树，失败回退整仓 tarball；
版本记录写入 <skill_dir>/<name>/.hub.json（版本 / 来源 / 每个文件的 blob SHA）。
重装 / 更新保留本地 config.json 与 *.conf。settings 与 registry 均由构造参数注入。
"""
import hashlib
import io
import json
import os
import re
import shutil
import tarfile
from datetime import datetime, timezone

import requests

from ..tools.envelope import ok, error

DEFAULT_REPO = "abc12524/shell-skills"
DEFAULT_BRANCH = "main"
TIMEOUT = 30
META_FILE = ".hub.json"

_NAME_RE = re.compile(r"^[A-Za-z0-9_\-][A-Za-z0-9_.\-]*$")


def safe_name(name):
    """skill 名只允许单层目录名（禁止斜杠/.. 等路径逃逸）。"""
    return bool(_NAME_RE.match(name or "")) and name not in (".", "..")


def safe_relpath(rel):
    """校验技能包内相对路径：非绝对、无 .. 分量；不合法返回 None。"""
    raw = str(rel or "").replace("\\", "/")
    if not raw or raw.startswith("/") or "\x00" in raw:
        return None
    if len(raw) >= 2 and raw[0].isalpha() and raw[1] == ":":
        return None
    parts = []
    for part in raw.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            return None
        parts.append(part)
    if not parts:
        return None
    return "/".join(parts)


# 旧名兼容
_safe_name = safe_name
_safe_relpath = safe_relpath


def _blob_sha(data):
    h = hashlib.sha1()
    h.update(b"blob %d\0" % len(data))
    h.update(data)
    return h.hexdigest()


blob_sha = _blob_sha


def _is_local_conf(rel):
    base = os.path.basename(rel)
    return base == "config.json" or base.endswith(".conf")


class SkillHub:
    def __init__(self, settings, registry, session=None):
        self.settings = settings
        self.registry = registry
        self._session = session

    # ---------- 配置派生 ----------

    def _repo(self):
        return (self.settings.skill_hub_repo or DEFAULT_REPO).strip().strip("/") or DEFAULT_REPO

    def _branch(self):
        return (self.settings.skill_hub_branch or DEFAULT_BRANCH).strip() or DEFAULT_BRANCH

    def _base(self):
        return (self.settings.skill_hub_base or "").strip().rstrip("/")

    def _type(self):
        t = (self.settings.skill_hub_type or "").strip().lower()
        if t in ("github", "gitea"):
            return t
        return "gitea" if self._base() else "github"

    # 公开的仓库定位访问器（宿主拼展示/响应字段用，避免访问下划线方法）
    def base(self):
        return self._base()

    def repo(self):
        return self._repo()

    def branch(self):
        return self._branch()

    def repo_type(self):
        return self._type()

    def source_label(self):
        if self._type() == "gitea":
            return "%s/%s@%s (gitea)" % (self._base() or "https://gitea.com",
                                          self._repo(), self._branch())
        return "%s@%s (github)" % (self._repo(), self._branch())

    def _index_url(self):
        if self._type() == "gitea":
            return "%s/%s/raw/branch/%s/index.json" % (self._base(), self._repo(), self._branch())
        return "https://raw.githubusercontent.com/%s/%s/index.json" % (self._repo(), self._branch())

    def _tarball_url(self):
        if self._type() == "gitea":
            return "%s/%s/archive/%s.tar.gz" % (self._base(), self._repo(), self._branch())
        return "https://codeload.github.com/%s/tar.gz/refs/heads/%s" % (
            self._repo(), self._branch())

    def _get(self, url, **kwargs):
        if self._session is not None:
            return self._session.get(url, **kwargs)
        return requests.get(url, **kwargs)

    def _headers(self):
        token = self.settings.skill_hub_token or ""
        if self._type() == "gitea":
            headers = {"Accept": "application/json", "User-Agent": "shell-tool-skill-hub"}
            if token:
                headers["Authorization"] = "token %s" % token
            return headers
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "shell-tool-skill-hub"}
        if token:
            headers["Authorization"] = "Bearer %s" % token
        return headers

    @property
    def skill_dir(self):
        return self.settings.skill_dir

    # ---------- 远程索引 ----------

    def fetch_index(self):
        """拉取根索引，返回 skills 列表。失败抛 RuntimeError。"""
        try:
            resp = self._get(self._index_url(), timeout=TIMEOUT)
            resp.raise_for_status()
        except requests.RequestException as e:
            raise RuntimeError("拉取索引失败 - %s" % e)
        try:
            data = resp.json()
        except ValueError as e:
            raise RuntimeError("索引不是合法 JSON - %s" % e)
        skills = data.get("skills") if isinstance(data, dict) else None
        if not isinstance(skills, list):
            raise RuntimeError("索引缺少 skills 列表")
        return skills

    def _local_installed(self, name):
        if not safe_name(name):
            return False
        return os.path.isdir(os.path.join(self.skill_dir, name))

    def remote_skills(self):
        out = []
        for s in self.fetch_index():
            name = str(s.get("name") or "").strip()
            if not name:
                continue
            out.append({
                "name": name,
                "description": s.get("description", ""),
                "version": s.get("version", ""),
                "platform": s.get("platform", []),
                "requires": s.get("requires", []),
                "config": s.get("config", []),
                "installed": self._local_installed(name),
            })
        return out

    def search_skills(self, skills, keyword):
        kw = (keyword or "").strip().lower()
        if not kw:
            return list(skills)
        return [s for s in skills if str(s.get("name") or "").lower().startswith(kw)]

    def find_skill(self, index, name):
        """在远程 index 列表里按名称查找技能条目（找不到返回 None）。"""
        for s in index or []:
            if isinstance(s, dict) and str(s.get("name") or "").strip() == name:
                return s
        return None

    # 旧名兼容
    _find_skill = find_skill

    # ---------- 下载 ----------

    def _contents_api(self, path):
        if self._type() == "gitea":
            url = "%s/api/v1/repos/%s/contents/%s" % (self._base(), self._repo(), path)
        else:
            url = "https://api.github.com/repos/%s/contents/%s" % (self._repo(), path)
        resp = self._get(url, params={"ref": self._branch()}, headers=self._headers(),
                         timeout=TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, list):
            raise RuntimeError("'%s' 不是目录" % path)
        return data

    def _collect_via_api(self, path):
        files = []

        def walk(rel_dir):
            for e in self._contents_api("%s/%s" % (path, rel_dir) if rel_dir else path):
                if e.get("type") == "dir":
                    walk("%s/%s" % (rel_dir, e["name"]) if rel_dir else e["name"])
                elif e.get("type") == "file":
                    dl = e.get("download_url")
                    if not dl:
                        continue
                    r = self._get(dl, headers=self._headers(), timeout=TIMEOUT)
                    r.raise_for_status()
                    rel = "%s/%s" % (rel_dir, e["name"]) if rel_dir else e["name"]
                    files.append((rel, r.content))

        walk("")
        return files

    def _list_via_api(self, path):
        files = {}

        def walk(rel_dir):
            for e in self._contents_api("%s/%s" % (path, rel_dir) if rel_dir else path):
                if e.get("type") == "dir":
                    walk("%s/%s" % (rel_dir, e["name"]) if rel_dir else e["name"])
                elif e.get("type") == "file":
                    sha = str(e.get("sha") or "")
                    rel = "%s/%s" % (rel_dir, e["name"]) if rel_dir else e["name"]
                    if sha and not _is_local_conf(rel):
                        files[rel] = sha

        walk("")
        return files

    def _collect_via_tarball(self, path):
        try:
            resp = self._get(self._tarball_url(), timeout=TIMEOUT)
            resp.raise_for_status()
        except requests.RequestException as e:
            raise RuntimeError("下载技能包失败 - %s" % e)
        try:
            tar = tarfile.open(fileobj=io.BytesIO(resp.content), mode="r:gz")
        except tarfile.TarError as e:
            raise RuntimeError("技能包不是合法压缩包 - %s" % e)
        files = []
        try:
            members = tar.getmembers()
            if not members:
                raise RuntimeError("技能包为空")
            prefix = members[0].name.split("/", 1)[0] + "/" + path + "/"
            for m in members:
                if not m.isfile() or not m.name.startswith(prefix):
                    continue
                rel = m.name[len(prefix):]
                src = tar.extractfile(m)
                if src is None:
                    continue
                files.append((rel, src.read()))
        finally:
            tar.close()
        return files

    # ---------- 本地版本记录 ----------

    def meta_path(self, name):
        return os.path.join(self.skill_dir, name, META_FILE)

    def read_meta(self, name):
        try:
            with open(self.meta_path(name), encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _write_meta(self, dest_dir, name, entry, hashes):
        meta = {
            "name": name,
            "version": str(entry.get("version") or ""),
            "repo": self._repo(),
            "branch": self._branch(),
            "type": self._type(),
            "source": self.source_label(),
            "installed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "files": hashes,
        }
        path = os.path.join(dest_dir, META_FILE)
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        except OSError:
            try:
                os.remove(tmp)
            except OSError:
                pass

    def _local_changed(self, name, files):
        changed = []
        for rel, sha in files.items():
            rel = safe_relpath(str(rel))
            if not rel:
                changed.append(str(rel))
                continue
            full = os.path.join(self.skill_dir, name, *rel.split("/"))
            try:
                with open(full, "rb") as f:
                    data = f.read()
            except OSError:
                changed.append(rel)
                continue
            if _blob_sha(data) != sha:
                changed.append(rel)
        return changed

    # ---------- 安装 / 更新 / 卸载 ----------

    def collect_files(self, path, *, label=None):
        """下载 <path>/ 子树：Contents API 优先，失败回退整仓 tarball。

        返回 (files, source)，files 为 [(rel, bytes)]，source 为 "api" / "tarball"。
        供需要自定义落盘/缓存策略的宿主直接复用。
        """
        try:
            return self._collect_via_api(path), "api"
        except (requests.RequestException, RuntimeError) as e:
            try:
                return self._collect_via_tarball(path), "tarball"
            except RuntimeError as te:
                raise RuntimeError("下载技能 '%s' 失败（API: %s；tarball: %s）"
                                   % (label or path, e, te))

    def write_files(self, name, files, *, label=None):
        """把 [(rel, bytes)] 原子写入 <skill_dir>/<name>，返回落盘结果 dict。

        - 保留本地 config.json 与 *.conf（新文件集未覆盖时）；
        - 目标原不存在且有 config.example.json 时复制为 config.json；
        - 不写 .hub.json、不刷新注册表（由调用方决定版本记录与热刷新）。
        """
        if not safe_name(name):
            raise RuntimeError("非法 skill 名 '%s'" % name)
        dest_dir = os.path.join(self.skill_dir, name)
        tmp_dir = dest_dir + ".tmp"
        if os.path.exists(tmp_dir):
            shutil.rmtree(tmp_dir, ignore_errors=True)

        written, total = [], 0
        for rel, data in files or []:
            rel = safe_relpath(rel)
            if not rel:
                continue
            target = os.path.join(tmp_dir, *rel.split("/"))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "wb") as f:
                f.write(data)
            written.append(rel)
            total += len(data)

        if not written:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise RuntimeError("未找到 '%s/' 目录内容" % (label or name))

        preserved = {}
        if os.path.isdir(dest_dir):
            for base, _dirs, names in os.walk(dest_dir):
                for fn in names:
                    if fn == "config.json" or fn.endswith(".conf"):
                        full = os.path.join(base, fn)
                        rel = os.path.relpath(full, dest_dir).replace("\\", "/")
                        if rel not in written:
                            try:
                                with open(full, "rb") as f:
                                    preserved[rel] = f.read()
                            except OSError:
                                pass

        if os.path.exists(dest_dir):
            shutil.rmtree(dest_dir, ignore_errors=True)
        os.replace(tmp_dir, dest_dir)

        for rel, data in preserved.items():
            target = os.path.join(dest_dir, *rel.split("/"))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "wb") as f:
                f.write(data)

        config_created = False
        example = os.path.join(dest_dir, "config.example.json")
        real = os.path.join(dest_dir, "config.json")
        if os.path.isfile(example) and not os.path.isfile(real):
            shutil.copyfile(example, real)
            config_created = True

        return {
            "path": dest_dir,
            "files": written,
            "bytes": total,
            "config_created": config_created,
            "config_preserved": sorted(preserved),
        }

    def install(self, name, index=None):
        name = (name or "").strip()
        if not safe_name(name):
            raise RuntimeError("非法 skill 名 '%s'" % name)

        entry = self.find_skill(self.fetch_index() if index is None else index, name)
        if not entry:
            raise RuntimeError("远程仓库没有 skill '%s'" % name)

        path = safe_relpath(str(entry.get("path") or name))
        if not path:
            raise RuntimeError("skill '%s' 的 path 非法" % name)

        files, source = self.collect_files(path, label=name)
        hashes = {}
        for rel, data in files:
            rel = safe_relpath(rel)
            if rel and not _is_local_conf(rel):
                hashes[rel] = _blob_sha(data)

        written = self.write_files(name, files, label=path)
        self._write_meta(written["path"], name, entry, hashes)
        self.registry.reload()
        return {
            "name": name,
            "version": str(entry.get("version") or ""),
            "path": written["path"],
            "source": source,
            "files": written["files"],
            "bytes": written["bytes"],
            "config_created": written["config_created"],
            "config_preserved": written["config_preserved"],
            "requires": entry.get("requires", []),
        }

    def update(self, name, index=None):
        name = (name or "").strip()
        if not safe_name(name):
            raise RuntimeError("非法 skill 名 '%s'" % name)
        if not self._local_installed(name):
            raise RuntimeError("未安装 skill '%s'" % name)
        return self.install(name, index=index)

    def check_update(self, name, index=None):
        name = (name or "").strip()
        if not safe_name(name):
            raise RuntimeError("非法 skill 名 '%s'" % name)
        if not self._local_installed(name):
            raise RuntimeError("未安装 skill '%s'" % name)

        entry = self.find_skill(self.fetch_index() if index is None else index, name)
        if not entry:
            raise RuntimeError("远程仓库没有 skill '%s'" % name)

        meta = self.read_meta(name)
        local_files = meta.get("files") if isinstance((meta or {}).get("files"), dict) else {}
        plan = {
            "name": name,
            "needs_update": True,
            "reason": "",
            "remote_version": str(entry.get("version") or ""),
            "local_version": str((meta or {}).get("version") or ""),
            "local_modified": self._local_changed(name, local_files) if local_files else [],
        }

        if not meta:
            plan["reason"] = "无本地版本记录"
            return plan
        if meta.get("repo") != self._repo() or meta.get("branch") != self._branch():
            plan["reason"] = "来源仓库/分支已变更"
            return plan
        if plan["remote_version"] and plan["local_version"] \
                and plan["remote_version"] != plan["local_version"]:
            plan["reason"] = "版本 %s -> %s" % (plan["local_version"], plan["remote_version"])
            return plan
        if plan["local_modified"]:
            plan["reason"] = "本地有改动（%d 个文件），将覆盖" % len(plan["local_modified"])
            return plan

        path = safe_relpath(str(entry.get("path") or name))
        if not path:
            plan["reason"] = "远程 path 非法"
            return plan
        try:
            remote_files = self._list_via_api(path)
        except (requests.RequestException, RuntimeError) as e:
            plan["reason"] = "无法比对远程文件（%s）" % e
            return plan

        if remote_files and remote_files == local_files:
            plan["needs_update"] = False
            plan["reason"] = "已是最新（文件未变）"
            return plan

        changed = sum(1 for rel in set(remote_files) & set(local_files)
                      if remote_files[rel] != local_files[rel])
        added = len(set(remote_files) - set(local_files))
        removed = len(set(local_files) - set(remote_files))
        detail = []
        if changed:
            detail.append("修改 %d" % changed)
        if added:
            detail.append("新增 %d" % added)
        if removed:
            detail.append("删除 %d" % removed)
        plan["reason"] = "远程文件有变化" + ("（%s）" % "，".join(detail) if detail else "")
        return plan

    def remove(self, name):
        name = (name or "").strip()
        if not safe_name(name):
            raise RuntimeError("非法 skill 名 '%s'" % name)
        dest_dir = os.path.join(self.skill_dir, name)
        if not os.path.isdir(dest_dir):
            raise RuntimeError("未安装 skill '%s'" % name)
        shutil.rmtree(dest_dir)
        self.registry.reload()
        return {"name": name, "removed": True}

    def skill_hub(self, action="list", name=""):
        act = (action or "list").strip().lower()
        try:
            if act == "list":
                skills = self.remote_skills()
                return ok({"type": self._type(), "base": self._base(), "repo": self._repo(),
                           "branch": self._branch(), "count": len(skills), "skills": skills})
            if act == "install":
                if not name.strip():
                    return error("install 需要提供 name", code="missing_argument")
                return ok(self.install(name))
            if act == "remove":
                if not name.strip():
                    return error("remove 需要提供 name", code="missing_argument")
                return ok(self.remove(name))
            return error("未知 action '%s'（应为 list/install/remove）" % action,
                         code="unknown_action")
        except RuntimeError as e:
            return error(str(e), code="hub_failed")
