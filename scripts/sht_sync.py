#!/usr/bin/env python3
"""sht 共享内核同步与校验。

`shell-tool/sht` 是唯一源，宿主仓库整包拷入、只读不改：
  - xiaofy:    <repo>/sht              → lock 文件 <repo>/sht.lock
  - chat-demo: <repo>/backend/sht      → lock 文件 <repo>/backend/sht.lock

lock 记录 version / tag / commit / 文件树哈希，`check` 校验目标文件逐字节一致且
lock 与源匹配；`sync` 覆盖目标目录并重写 lock。默认目标按本仓库（shell-tool）的
上一级目录相对定位，也可显式传目标目录。

用法:
  python scripts/sht_sync.py check [target_dir ...]
  python scripts/sht_sync.py sync  [target_dir ...]
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "sht")
DEFAULT_TARGETS = [
    os.path.join(ROOT, "..", "xiaofy", "sht"),
    os.path.join(ROOT, "..", "chat-demo", "backend", "sht"),
]
_IGNORE_DIRS = {"__pycache__"}
_IGNORE_SUFFIXES = (".pyc", ".pyo")
_VERSION_RE = re.compile(r'__version__\s*=\s*["\']([^"\']+)["\']')


def _iter_rel_files(root):
    """返回 root 下参与同步的相对路径（posix 风格，跳过 __pycache__ / .pyc）。"""
    out = []
    for base, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in _IGNORE_DIRS)
        for fn in sorted(names):
            if fn.endswith(_IGNORE_SUFFIXES):
                continue
            full = os.path.join(base, fn)
            rel = os.path.relpath(full, root).replace("\\", "/")
            out.append(rel)
    return sorted(out)


def tree_manifest(root):
    """相对路径 -> 字节 sha256 的映射。"""
    manifest = {}
    for rel in _iter_rel_files(root):
        with open(os.path.join(root, *rel.split("/")), "rb") as f:
            manifest[rel] = hashlib.sha256(f.read()).hexdigest()
    return manifest


def tree_digest(manifest):
    """对整个文件树的确定性摘要（路径 + 单文件哈希）。"""
    h = hashlib.sha256()
    for rel in sorted(manifest):
        h.update(("%s\0%s\n" % (rel, manifest[rel])).encode("utf-8"))
    return h.hexdigest()


def read_version(src=SRC):
    try:
        with open(os.path.join(src, "__init__.py"), encoding="utf-8") as f:
            m = _VERSION_RE.search(f.read())
    except OSError:
        return ""
    return m.group(1) if m else ""


def git_info(root):
    """读取源的 tag / commit / dirty 状态；非 git 仓库或无 git 时返回空字段。"""
    info = {"tag": "", "commit": "", "dirty": False}
    try:
        out = subprocess.run(
            ["git", "-C", root, "describe", "--tags", "--always", "--dirty"],
            capture_output=True, text=True, timeout=10)
        if out.returncode == 0:
            desc = out.stdout.strip()
            info["dirty"] = desc.endswith("-dirty")
            info["tag"] = desc[:-6] if info["dirty"] else desc
        out = subprocess.run(
            ["git", "-C", root, "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=10)
        if out.returncode == 0:
            info["commit"] = out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return info


def lock_path_for(target):
    return os.path.abspath(target).rstrip("/\\") + ".lock"


def build_lock(src=SRC, root=None):
    """按源目录与 git 状态生成 lock 内容。"""
    manifest = tree_manifest(src)
    info = git_info(root or os.path.dirname(os.path.abspath(src)))
    return {
        "module": "sht",
        "version": read_version(src),
        "tag": info["tag"],
        "commit": info["commit"],
        "dirty": info["dirty"],
        "files": len(manifest),
        "tree_sha256": tree_digest(manifest),
    }


def diff_tree(src, target):
    """列出目标相对源的差异描述；空列表表示逐文件一致。"""
    if not os.path.isdir(target):
        return ["目标目录不存在: %s" % target]
    expected = tree_manifest(src)
    actual = tree_manifest(target)
    diffs = []
    for rel in sorted(set(expected) - set(actual)):
        diffs.append("缺失: %s" % rel)
    for rel in sorted(set(actual) - set(expected)):
        diffs.append("多余: %s" % rel)
    for rel in sorted(set(expected) & set(actual)):
        if expected[rel] != actual[rel]:
            diffs.append("内容不同: %s" % rel)
    return diffs


def check_target(src, target):
    """返回 (ok, 消息列表, lock 内容或 None)。"""
    target = os.path.abspath(target)
    expected_lock = build_lock(src)
    diffs = diff_tree(src, target)
    messages = list(diffs)
    lock_file = lock_path_for(target)
    actual_lock = None
    try:
        with open(lock_file, encoding="utf-8") as f:
            actual_lock = json.load(f)
    except (OSError, ValueError):
        messages.append("缺少或无法解析 lock: %s" % lock_file)
    if actual_lock is not None:
        for key in ("version", "tag", "commit", "dirty", "files", "tree_sha256"):
            if actual_lock.get(key) != expected_lock.get(key):
                messages.append("lock.%s 不匹配（目标 %r ≠ 源 %r）"
                                % (key, actual_lock.get(key), expected_lock.get(key)))
    return (not messages), messages, actual_lock


def _assert_target_safe(target):
    path = os.path.abspath(target)
    if os.path.basename(os.path.normpath(path)) != "sht":
        raise ValueError("目标目录名必须是 sht（收到 %s）" % path)
    parent = os.path.dirname(path)
    if not os.path.isdir(parent):
        raise ValueError("目标父目录不存在: %s" % parent)
    return path


def sync_target(src, target, lock=None, root=None):
    """把 src 整树同步到 target（删除目标中多余文件）并写 lock。"""
    target = _assert_target_safe(target)
    manifest = tree_manifest(src)
    os.makedirs(target, exist_ok=True)

    # 删除目标里不在源清单中的文件（含旧版本残留）
    for rel in _iter_rel_files(target):
        if rel not in manifest:
            os.remove(os.path.join(target, *rel.split("/")))
    # 清理空目录（不删 target 本身）
    for base, dirs, names in os.walk(target, topdown=False):
        if base == target:
            continue
        if not os.listdir(base):
            os.rmdir(base)

    for rel in sorted(manifest):
        dst = os.path.join(target, *rel.split("/"))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copyfile(os.path.join(src, *rel.split("/")), dst)

    info = dict(lock) if lock is not None else build_lock(src, root=root)
    lock_file = lock_path_for(target)
    tmp = lock_file + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(info, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, lock_file)
    return info


def _resolve_targets(raw_targets, create_ok=False):
    if raw_targets:
        return [os.path.abspath(t) for t in raw_targets]
    out = []
    for t in DEFAULT_TARGETS:
        parent = os.path.dirname(os.path.normpath(t))
        if os.path.isdir(parent) and (create_ok or os.path.isdir(t)):
            out.append(os.path.abspath(t))
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description="sht 共享内核同步与校验")
    parser.add_argument("action", choices=["check", "sync"], help="check 校验 / sync 覆盖同步")
    parser.add_argument("targets", nargs="*", help="目标 sht 目录（默认自动探测 xiaofy / chat-demo）")
    parser.add_argument("--src", default=SRC, help="源 sht 目录（默认本仓库 sht/）")
    args = parser.parse_args(argv)

    src = os.path.abspath(args.src)
    if not os.path.isdir(src):
        print("源目录不存在: %s" % src)
        return 1

    if args.action == "check":
        targets = _resolve_targets(args.targets, create_ok=False)
        if not targets:
            print("未找到目标仓库（可用位置: %s）" % ", ".join(DEFAULT_TARGETS))
            return 1
        all_ok = True
        for target in targets:
            ok, messages, lock = check_target(src, target)
            if ok:
                print("[OK] %s  %s" % (target, json.dumps(
                    {"version": lock.get("version"), "tag": lock.get("tag"),
                     "commit": lock.get("commit")}, ensure_ascii=False)))
            else:
                all_ok = False
                print("[DIFF] %s" % target)
                for msg in messages:
                    print("  - %s" % msg)
        return 0 if all_ok else 1

    targets = _resolve_targets(args.targets, create_ok=True)
    if not targets:
        print("未找到目标仓库（可用位置: %s）" % ", ".join(DEFAULT_TARGETS))
        return 1
    lock = build_lock(src)
    for target in targets:
        try:
            info = sync_target(src, target, lock=lock)
        except (OSError, ValueError) as e:
            print("[FAIL] %s: %s" % (target, e))
            return 1
        print("[SYNC] %s  %s" % (target, json.dumps(
            {"version": info["version"], "tag": info["tag"],
             "commit": info["commit"], "files": info["files"]}, ensure_ascii=False)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
