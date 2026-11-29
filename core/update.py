#!/usr/bin/env python3
"""自更新：在项目根目录执行 git pull，把仓库更新到远端最新。

`ai -u / --update` 走这里，只做拉取（--ff-only），不改本地提交：
- 不是 git 仓库 / 没装 git / 本地有提交与远端分叉 → 只提示，不尝试合并
- 输出只给结论：分支与提交号、变了哪些文件、requirements.txt 变了要重装依赖
"""
from __future__ import annotations

import os
import shutil
import subprocess

from . import config
from .console import console, say
from rich.text import Text

TIMEOUT = 180
# 只列前若干个改动文件，避免一次更新刷满屏幕
MAX_FILES = 20


def _git(*args: str, check: bool = False) -> subprocess.CompletedProcess:
    """在项目根目录跑一条 git 命令（不弹凭据提示，避免卡住终端）。"""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    return subprocess.run(
        ["git", "-C", config.PROJECT_ROOT, *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env, timeout=TIMEOUT, check=check,
    )


def _out(proc: subprocess.CompletedProcess) -> str:
    return (proc.stdout or "").strip()


def _short_head() -> str:
    try:
        return _out(_git("rev-parse", "--short", "HEAD"))
    except (OSError, subprocess.SubprocessError):
        return ""


def _branch() -> str:
    try:
        return _out(_git("rev-parse", "--abbrev-ref", "HEAD")) or "HEAD"
    except (OSError, subprocess.SubprocessError):
        return "HEAD"


def run() -> int:
    """拉取仓库更新；返回进程退出码（0 成功/已最新，1 失败）。"""
    repo = config.PROJECT_ROOT

    if shutil.which("git") is None:
        say("未找到 git 命令，请先安装 Git 再执行 ai -u", "err")
        return 1
    if not os.path.exists(os.path.join(repo, ".git")):
        say(f"{repo} 不是 git 仓库，无法拉取更新", "err")
        say("若为手动拷贝安装，请重新 git clone 后运行 deploy.py", "hint")
        return 1

    branch = _branch()
    before = _short_head()

    try:
        proc = _git("pull", "--ff-only")
    except subprocess.TimeoutExpired:
        say(f"拉取超时（{TIMEOUT}s），请检查网络后重试", "err")
        return 1
    except (OSError, subprocess.SubprocessError) as e:
        say(f"git pull 执行失败：{e}", "err")
        return 1

    if proc.returncode != 0:
        detail = ((proc.stderr or "") + (proc.stdout or "")).strip()
        say(f"拉取失败：{detail.splitlines()[-1] if detail else '未知错误'}", "err")
        low = detail.lower()
        if "fast-forward" in low or "diverged" in low:
            say("本地分支与远端已分叉（有本地提交），本命令不做合并", "hint")
            say("可先 git status 查看，再手动 git pull --rebase 或 git reset 到远端", "hint")
        elif "authentication" in low or "permission denied" in low or "could not read" in low:
            say("拉取需要凭据：请先在本目录手动 git pull 完成一次认证", "hint")
        else:
            say("可到仓库目录手动执行 git pull 查看完整输出", "hint")
        return 1

    after = _short_head()
    if not after:
        say("拉取完成（无法读取提交号）", "ok")
        return 0

    if before == after:
        say(f"已是最新：{branch} @ {after}", "ok")
        return 0

    changed = []
    if before:
        diff = _git("diff", "--name-only", f"{before}..{after}")
        changed = [line for line in _out(diff).splitlines() if line.strip()]

    say(f"已更新：{branch} {before or '(空)'} → {after}", "ok")
    for name in changed[:MAX_FILES]:
        console.print(Text(f"    {name}", style="kv.val"))
    if len(changed) > MAX_FILES:
        say(f"另有 {len(changed) - MAX_FILES} 个文件未列出（共 {len(changed)} 个）", "info")
    if any(os.path.basename(f) == "requirements.txt" for f in changed):
        say("依赖清单有变更，建议重装：pip install -r requirements.txt", "warn")
    if any(os.path.basename(f) == "deploy.py" for f in changed):
        say("deploy.py 有变更，建议重跑 python deploy.py 刷新 ai 启动器", "warn")
    return 0


__all__ = ["run"]
