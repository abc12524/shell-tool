#!/usr/bin/env python3
"""skill_hub：从远程技能仓库（GitHub / Gitea）查看 / 下载 / 卸载 skill。

远程仓库结构（默认 abc12524/shell-skills@main，可用 SKILL_HUB_REPO / SKILL_HUB_BRANCH 覆盖）：
    index.json                    根索引：{"platforms":[...],"skills":[{name,description,platform,path,entry,requires,config}]}
    <skill>/skill.py              入口脚本（头部含 # skill: <name>）
    <skill>/config.example.json   配置模板（缺失则装后手动创建 config.json）

仓库类型由 SKILL_HUB_TYPE（github / gitea）指定；留空时若配置了 SKILL_HUB_BASE
（例如 http://192.168.30.181:3000）则按 gitea 处理，否则按 github。

安装：优先用仓库 Contents API 只下载 `<path>/` 子树的文件（独立下载）；
API 失败（如限流）时回退整仓 tarball 解压同一子树；
已有本地 config.json / *.conf 会在重装时保留，其余情况复制 config.example.json 为待填 config；随后热刷新注册表。

更新：update() 仅对已安装的 skill 重走安装流程，用远程最新内容覆盖本地代码，同样保留本地配置。
check_update() 不下载内容，只按本地 .hub.json 记录的版本与文件 blob SHA 判断是否需要更新。

本地版本记录：每次 install/update 在技能目录写 .hub.json（name/version/repo/branch/来源/
安装时间/文件 SHA），它随技能目录增删，不污染注册表缓存；注册器忽略以 . 开头的文件。

安全：下载即等价于信任该仓库的代码（会在本进程内 import 执行）。仅从可信来源安装。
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

from .envelope import ok, error
from .skill_tool import SKILL_DIR, reload_registry
from .. import config

DEFAULT_REPO = "abc12524/shell-skills"
DEFAULT_BRANCH = "main"
TIMEOUT = 30
META_FILE = ".hub.json"

_NAME_RE = re.compile(r"^[A-Za-z0-9_\-][A-Za-z0-9_.\-]*$")


def _safe_name(name):
    """skill 名必须是 skill/ 下的单层目录名。

    只靠字符集不够：`.` 和 `..` 也能通过正则，而 os.path.join(SKILL_DIR, '..')
    指向上层目录——删除时会连带删掉整个技能库甚至项目根，所以必须显式排除。
    """
    return bool(_NAME_RE.match(name)) and name not in (".", "..")


def _repo():
    return (getattr(config, "SKILL_HUB_REPO", "") or DEFAULT_REPO).strip().strip("/") or DEFAULT_REPO


def _branch():
    return (getattr(config, "SKILL_HUB_BRANCH", "") or DEFAULT_BRANCH).strip() or DEFAULT_BRANCH


def _base():
    return (getattr(config, "SKILL_HUB_BASE", "") or "").strip().rstrip("/")


def _type():
    """仓库类型：显式配置优先，其次按是否配置 Gitea 基址推断。"""
    t = (getattr(config, "SKILL_HUB_TYPE", "") or "").strip().lower()
    if t in ("github", "gitea"):
        return t
    return "gitea" if _base() else "github"


def source_label():
    """仓库来源展示文案，如 'http://host/hollow/shell-skills@main (gitea)'。"""
    if _type() == "gitea":
        return f"{_base() or 'https://gitea.com'}/{_repo()}@{_branch()} (gitea)"
    return f"{_repo()}@{_branch()} (github)"


def _index_url():
    if _type() == "gitea":
        return f"{_base()}/{_repo()}/raw/branch/{_branch()}/index.json"
    return f"https://raw.githubusercontent.com/{_repo()}/{_branch()}/index.json"


def _tarball_url():
    if _type() == "gitea":
        return f"{_base()}/{_repo()}/archive/{_branch()}.tar.gz"
    return f"https://codeload.github.com/{_repo()}/tar.gz/refs/heads/{_branch()}"


def fetch_index():
    """拉取根索引，返回 skills 列表（每项 dict）。失败抛 RuntimeError。"""
    try:
        resp = requests.get(_index_url(), timeout=TIMEOUT)
        resp.raise_for_status()
    except requests.RequestException as e:
        raise RuntimeError(f"拉取索引失败 - {e}")
    try:
        data = resp.json()
    except ValueError as e:
        raise RuntimeError(f"索引不是合法 JSON - {e}")
    skills = data.get("skills") if isinstance(data, dict) else None
    if not isinstance(skills, list):
        raise RuntimeError("索引缺少 skills 列表")
    return skills


def _local_installed(name):
    """本地是否已安装（skill/ 下的同名文件夹）。"""
    return os.path.isdir(os.path.join(SKILL_DIR, name))


def remote_skills():
    """远程技能列表，每项补充 installed 标记。"""
    out = []
    for s in fetch_index():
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
            "installed": _local_installed(name),
        })
    return out


def search_skills(skills, keyword):
    """按名称前缀筛选远程技能（不区分大小写），供 -I 输入不完整名称时列候选。"""
    kw = (keyword or "").strip().lower()
    if not kw:
        return list(skills)
    return [s for s in skills if str(s.get("name") or "").lower().startswith(kw)]


def _safe_relpath(rel):
    """校验相对路径安全：非绝对、无 .. 分量。"""
    rel = rel.replace("\\", "/").strip("/")
    if not rel or rel.startswith("/") or ".." in rel.split("/"):
        return None
    return rel


def _find_skill(index, name):
    for s in index:
        if str(s.get("name") or "").strip() == name:
            return s
    return None


def _headers():
    token = getattr(config, "SKILL_HUB_TOKEN", "") or os.environ.get("SKILL_HUB_TOKEN", "")
    if _type() == "gitea":
        headers = {"Accept": "application/json", "User-Agent": "shell-tool-skill-hub"}
        token = token or os.environ.get("GITEA_TOKEN", "")
        if token:
            headers["Authorization"] = f"token {token}"
        return headers
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "shell-tool-skill-hub"}
    token = token or os.environ.get("GITHUB_TOKEN", "")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _contents_api(path):
    """调用仓库 Contents API，返回某目录的条目列表（文件+子目录）。"""
    if _type() == "gitea":
        url = f"{_base()}/api/v1/repos/{_repo()}/contents/{path}"
    else:
        url = f"https://api.github.com/repos/{_repo()}/contents/{path}"
    resp = requests.get(url, params={"ref": _branch()}, headers=_headers(), timeout=TIMEOUT)
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, list):
        raise RuntimeError(f"'{path}' 不是目录")
    return data


def _blob_sha(data):
    """git blob 的 SHA-1（与 Contents API 返回的文件 sha 同口径）。"""
    h = hashlib.sha1()
    h.update(b"blob %d\0" % len(data))
    h.update(data)
    return h.hexdigest()


def _is_local_conf(rel):
    """本地配置（config.json / *.conf）由用户维护，不计入版本比对。"""
    base = os.path.basename(rel)
    return base == "config.json" or base.endswith(".conf")


def _collect_via_api(path):
    """仅下载 <path>/ 子树：逐目录列举 + 逐文件下载。返回 [(rel, bytes)]。"""
    files = []

    def walk(rel_dir):
        for e in _contents_api(f"{path}/{rel_dir}" if rel_dir else path):
            if e.get("type") == "dir":
                walk(f"{rel_dir}/{e['name']}" if rel_dir else e["name"])
            elif e.get("type") == "file":
                dl = e.get("download_url")
                if not dl:
                    continue
                r = requests.get(dl, headers=_headers(), timeout=TIMEOUT)
                r.raise_for_status()
                rel = f"{rel_dir}/{e['name']}" if rel_dir else e["name"]
                files.append((rel, r.content))

    walk("")
    return files


def _list_via_api(path):
    """只列举 <path>/ 子树的文件 sha（不下载内容），用于更新前比对。"""
    files = {}

    def walk(rel_dir):
        for e in _contents_api(f"{path}/{rel_dir}" if rel_dir else path):
            if e.get("type") == "dir":
                walk(f"{rel_dir}/{e['name']}" if rel_dir else e["name"])
            elif e.get("type") == "file":
                sha = str(e.get("sha") or "")
                rel = f"{rel_dir}/{e['name']}" if rel_dir else e["name"]
                if sha and not _is_local_conf(rel):
                    files[rel] = sha

    walk("")
    return files


def _collect_via_tarball(path):
    """回退方案：下载整仓 tarball 后只取 <path>/ 子树。返回 [(rel, bytes)]。"""
    try:
        resp = requests.get(_tarball_url(), timeout=TIMEOUT)
        resp.raise_for_status()
    except requests.RequestException as e:
        raise RuntimeError(f"下载技能包失败 - {e}")
    try:
        tar = tarfile.open(fileobj=io.BytesIO(resp.content), mode="r:gz")
    except tarfile.TarError as e:
        raise RuntimeError(f"技能包不是合法压缩包 - {e}")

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


def meta_path(name):
    """本地版本记录文件路径：skill/<名称>/.hub.json。"""
    return os.path.join(SKILL_DIR, name, META_FILE)


def read_meta(name):
    """读取本地版本记录；缺失或损坏返回 None。"""
    try:
        with open(meta_path(name), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_meta(dest_dir, name, entry, hashes):
    """写入 .hub.json：版本、来源与每个远程文件的 blob SHA（失败不影响安装结果）。"""
    meta = {
        "name": name,
        "version": str(entry.get("version") or ""),
        "repo": _repo(),
        "branch": _branch(),
        "type": _type(),
        "source": source_label(),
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


def _local_changed(name, files):
    """本地文件与安装记录的 SHA 比对，返回被改动 / 丢失的相对路径。"""
    changed = []
    for rel, sha in files.items():
        rel = _safe_relpath(str(rel))
        if not rel:
            changed.append(str(rel))
            continue
        full = os.path.join(SKILL_DIR, name, *rel.split("/"))
        try:
            with open(full, "rb") as f:
                data = f.read()
        except OSError:
            changed.append(rel)
            continue
        if _blob_sha(data) != sha:
            changed.append(rel)
    return changed


def install(name, index=None):
    """下载并安装指定 skill，返回结果 dict；失败抛 RuntimeError。

    index 可传入已拉取的远程索引（批量安装 / 更新时复用，避免每个 skill 重复请求）。
    """
    name = (name or "").strip()
    if not _safe_name(name):
        raise RuntimeError(f"非法 skill 名 '{name}'")

    entry = _find_skill(fetch_index() if index is None else index, name)
    if not entry:
        raise RuntimeError(f"远程仓库没有 skill '{name}'")

    path = _safe_relpath(str(entry.get("path") or name))
    if not path:
        raise RuntimeError(f"skill '{name}' 的 path 非法")

    dest_dir = os.path.join(SKILL_DIR, name)
    tmp_dir = dest_dir + ".tmp"
    if os.path.exists(tmp_dir):
        shutil.rmtree(tmp_dir, ignore_errors=True)

    # 优先独立下载（仅目标技能的文件）；失败回退整仓 tarball
    source = "api"
    try:
        files = _collect_via_api(path)
    except (requests.RequestException, RuntimeError) as e:
        source = "tarball"
        try:
            files = _collect_via_tarball(path)
        except RuntimeError as te:
            # 两条路都失败时把各自的原因都留下，否则只看到 API 那次的错误
            raise RuntimeError(f"下载技能 '{name}' 失败（API: {e}；tarball: {te}）")

    written, total, hashes = [], 0, {}
    for rel, data in files:
        rel = _safe_relpath(rel)
        if not rel:
            continue
        target = os.path.join(tmp_dir, *rel.split("/"))
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as f:
            f.write(data)
        written.append(rel)
        total += len(data)
        if not _is_local_conf(rel):
            hashes[rel] = _blob_sha(data)

    if not written:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise RuntimeError(f"未找到 '{path}/' 目录内容")

    # 保留本地配置文件（config.json / *.conf），重装不丢配置
    preserved = {}
    if os.path.isdir(dest_dir):
        for base, _dirs, files in os.walk(dest_dir):
            for fn in files:
                if fn == "config.json" or fn.endswith(".conf"):
                    full = os.path.join(base, fn)
                    rel = os.path.relpath(full, dest_dir).replace("\\", "/")
                    if rel not in written:
                        try:
                            with open(full, "rb") as f:
                                preserved[rel] = f.read()
                        except OSError:
                            pass

    # 原子替换目标目录
    if os.path.exists(dest_dir):
        shutil.rmtree(dest_dir, ignore_errors=True)
    os.replace(tmp_dir, dest_dir)

    # 还原保留的本地配置，否则用配置模板生成待填的 config.json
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

    _write_meta(dest_dir, name, entry, hashes)

    reload_registry()
    return {
        "name": name,
        "version": str(entry.get("version") or ""),
        "path": dest_dir,
        "source": source,
        "files": written,
        "bytes": total,
        "config_created": config_created,
        "config_preserved": sorted(preserved),
        "requires": entry.get("requires", []),
    }


def update(name, index=None):
    """用远程最新内容覆盖已安装的 skill，返回结果 dict；未安装或下载失败抛 RuntimeError。

    语义与 install 的区别只有一条：不安装新技能，只更新本地已有的，
    避免误把「更新」用成「安装」。本地 config.json / *.conf 仍会被保留。
    """
    name = (name or "").strip()
    if not _safe_name(name):
        raise RuntimeError(f"非法 skill 名 '{name}'")
    if not _local_installed(name):
        raise RuntimeError(f"未安装 skill '{name}'（可用 ai -I {name} 安装）")
    return install(name, index=index)


def check_update(name, index=None):
    """判断已安装的 skill 是否需要更新（只列目录，不下载内容）。

    返回 dict：needs_update / reason / remote_version / local_version / local_modified。

    判定顺序：无本地记录 → 更新；来源仓库或分支变化 → 更新；版本不同 → 更新；
    本地文件与安装记录不一致 → 更新（提示将覆盖）；版本相同则按 Contents API
    返回的文件 blob SHA 精确比对，内容一致才跳过。
    """
    name = (name or "").strip()
    if not _safe_name(name):
        raise RuntimeError(f"非法 skill 名 '{name}'")
    if not _local_installed(name):
        raise RuntimeError(f"未安装 skill '{name}'（可用 ai -I {name} 安装）")

    entry = _find_skill(fetch_index() if index is None else index, name)
    if not entry:
        raise RuntimeError(f"远程仓库没有 skill '{name}'")

    meta = read_meta(name)
    local_files = meta.get("files") if isinstance((meta or {}).get("files"), dict) else {}
    plan = {
        "name": name,
        "needs_update": True,
        "reason": "",
        "remote_version": str(entry.get("version") or ""),
        "local_version": str((meta or {}).get("version") or ""),
        "local_modified": _local_changed(name, local_files) if local_files else [],
    }

    if not meta:
        plan["reason"] = "无本地版本记录"
        return plan
    if meta.get("repo") != _repo() or meta.get("branch") != _branch():
        plan["reason"] = "来源仓库/分支已变更"
        return plan
    if plan["remote_version"] and plan["local_version"] \
            and plan["remote_version"] != plan["local_version"]:
        plan["reason"] = f"版本 {plan['local_version']} → {plan['remote_version']}"
        return plan
    if plan["local_modified"]:
        plan["reason"] = f"本地有改动（{len(plan['local_modified'])} 个文件），将覆盖"
        return plan

    path = _safe_relpath(str(entry.get("path") or name))
    if not path:
        plan["reason"] = "远程 path 非法"
        return plan
    try:
        remote_files = _list_via_api(path)
    except (requests.RequestException, RuntimeError) as e:
        plan["reason"] = f"无法比对远程文件（{e}）"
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
        detail.append(f"修改 {changed}")
    if added:
        detail.append(f"新增 {added}")
    if removed:
        detail.append(f"删除 {removed}")
    plan["reason"] = "远程文件有变化" + (f"（{'，'.join(detail)}）" if detail else "")
    return plan


def remove(name):
    """卸载已安装的 skill（删除 skill/ 下的同名文件夹），返回结果 dict。"""
    name = (name or "").strip()
    if not _safe_name(name):
        raise RuntimeError(f"非法 skill 名 '{name}'")
    dest_dir = os.path.join(SKILL_DIR, name)
    if not os.path.isdir(dest_dir):
        raise RuntimeError(f"未安装 skill '{name}'")
    shutil.rmtree(dest_dir)
    reload_registry()
    return {"name": name, "removed": True}


def skill_hub(action: str = "list", name: str = ""):
    """skill_hub 入口：查看远程技能 / 安装 / 卸载，返回规范信封字符串。

    - action="list"           → 列出远程仓库全部技能（标注是否已安装）
    - action="install", name  → 下载并安装指定技能到本地 skill/
    - action="remove",  name  → 卸载本地技能（删除 skill/ 下同名文件夹）
    """
    act = (action or "list").strip().lower()
    try:
        if act == "list":
            skills = remote_skills()
            return ok({"type": _type(), "base": _base(), "repo": _repo(), "branch": _branch(),
                       "count": len(skills), "skills": skills})
        if act == "install":
            if not name.strip():
                return error("install 需要提供 name", code="missing_argument")
            return ok(install(name))
        if act == "remove":
            if not name.strip():
                return error("remove 需要提供 name", code="missing_argument")
            return ok(remove(name))
        return error(f"未知 action '{action}'（应为 list/install/remove）", code="unknown_action")
    except RuntimeError as e:
        return error(str(e), code="hub_failed")
