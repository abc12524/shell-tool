"""命令输出分流：判定哪些内容必须保真，据此选择裁剪模式（chain / auto）。

以输出内容特征为主：diff / JSON / 表格 / 权限列表 / 纯路径 / 源码 / 日志 / 配置
走 chain 保真（auto 会按类型重写并丢掉结论），其余交给 auto 争取压缩率。
"""
import json
import re

_FIDELITY_CLASSES = ("cmd", "diff", "json", "source", "table", "listing", "paths", "log", "config")

_FIDELITY_CMD_HINTS = (
    "diff", "git show", "git log -p", "jq", "json.tool",
    "psql", "mysql", "sqlite3", "docker inspect",
    "lscpu", "lsblk", "lspci", "lsusb", "systemctl cat", "systemctl show",
)

_RE_DIFF = re.compile(r"^(?:diff --git |@@ -\d+(?:,\d+)? \+\d+|--- \S[^\n]*\n\+\+\+ )", re.M)
_RE_JSON_KEY = re.compile(r'^\s*"[^"\n]{1,80}"\s*:', re.M)
_RE_CODE = re.compile(
    r"(?:^|\n)[ \t]*(?:def |class |async def |function |import |from \S+ import|#include"
    r"|public |private |protected |static |const |let |var |func |package |return"
    r"|if \(|for \(|while \(|switch \(|else \{|@@|</?\w+>|\};?\s*$)", re.M)
_RE_TABLE_RULE = re.compile(r"^[ \t]*[-+|:=][-+|:= \t]*$", re.M)
_RE_PERM = re.compile(r"^[-dlbcps][rwxsStT-]{9}[.+]?\s+\d", re.M)
_RE_ABS_PATH = re.compile(r"^(?:/|\\\\|[A-Za-z]:\\)\S*$", re.M)
_RE_LOG_TS = re.compile(
    r"^\s*(?:\d+[-:])?(?:\[?\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}|\d{2}:\d{2}:\d{2}|\w{3} \d{1,2} \d{2}:\d{2})",
    re.M)
_RE_CONF_KV = re.compile(r"^\s*[A-Za-z_][\w.-]{0,40}\s*[:=]", re.M)


def fidelity_class(command, output):
    """判定输出属于哪类保真内容，不命中返回空串。"""
    cmd = (command or "").lower()
    if any(hint in cmd for hint in _FIDELITY_CMD_HINTS):
        return "cmd"

    output = output or ""
    probe = output if len(output) <= 12288 else output[:12288] + "\n" + output[-2048:]
    if not probe.strip():
        return ""

    if _RE_DIFF.search(probe):
        return "diff"

    stripped = probe.lstrip()
    if stripped[:1] in ("{", "["):
        try:
            json.loads(output)
            return "json"
        except (ValueError, TypeError):
            if len(_RE_JSON_KEY.findall(probe)) >= 3:
                return "json"

    rule = _RE_TABLE_RULE.search(probe)
    if rule and ("|" in rule.group(0) or "+" in rule.group(0)) and "|" in probe:
        return "table"

    lines = [ln for ln in probe.splitlines() if ln.strip()]
    if lines:
        perm = len(_RE_PERM.findall(probe))
        if perm >= 3 or (perm >= 1 and lines[0].startswith("total ")):
            return "listing"

        paths = len(_RE_ABS_PATH.findall(probe))
        if len(lines) >= 8 and paths >= len(lines) * 0.8:
            return "paths"

        indented = sum(1 for ln in lines if ln[:1] in (" ", "\t"))
        if indented >= len(lines) * 0.45 and len(_RE_CODE.findall(probe)) >= 2:
            return "source"

        if len(_RE_LOG_TS.findall(probe)) >= 5:
            return "log"

        if len(_RE_CONF_KV.findall(probe)) >= max(5, len(lines) * 0.5):
            return "config"

    return ""


def route_mode(command, output, settings):
    """返回这次裁剪该用的 mode：白名单内容 chain，其余 auto。"""
    configured = settings.output_trim_mode
    route = getattr(settings, "output_trim_route", "") or ""
    if configured != "auto" or route != "chain_whitelist":
        return configured
    return "chain" if fidelity_class(command, output) in _FIDELITY_CLASSES else "auto"
