#!/usr/bin/env python3
"""skill → LLM 通知通道（inbox）

skill 跑在自己的进程/模块里，没有往上下文里说话的权限。它唯一能做的是留一份文件：

    <NOHUP_RUN_HOME>/inbox/<session>.jsonl     一行一个事件，追加写
    <NOHUP_RUN_HOME>/inbox/consumed/            取走后移到这儿，天然幂等

harness 在**轮次开始**和**工具边界**各取一次，包成 <background_task> 注入上下文，
然后把文件 move 走——取用即消费，不需要 ack 握手。

与 core/interject.py 的分工（别合并，两件事）：
  - interject：外面的人往「正在跑的轮次」里塞话。stdin 推、要回执、工具预算重置。
  - notify  ：进程内的 skill 向 harness 报告自己干完了。文件拉、无回执、不影响预算。
  相同点只有落点：都在整批 tool 结果落库之后插一条 INSERT_USER_ROLE。

事件行（最小集，只报终态；日志正文一律不给，要模型自己拉）：
    {"v":1,"id":"n20261210-093012-a1b2","name":"build","state":"finished",
     "exit_code":0,"elapsed":183.2,"log":"/root/.nohup_run/jobs/<id>/output.log"}
"""
import json
import os
import re
import time

# 跟随 nohup_run 的 NOHUP_RUN_HOME（skill 侧写的是同一个目录，两边必须一致）
HOME = os.environ.get("NOHUP_RUN_HOME") or os.path.join(os.path.expanduser("~"), ".nohup_run")
INBOX = os.path.join(HOME, "inbox")
CONSUMED = os.path.join(INBOX, "consumed")

MAX_EVENTS = 20          # 一次最多注入多少条，剩下的留给下一轮，避免刷屏
MAX_BYTES = 256 * 1024   # 单个 inbox 文件的读取上限，防跑飞

_TAG = "background_task"


def _path(session_id):
    """session → inbox 文件路径。session 为空时落 _default，CLI 场景共用一份。"""
    sid = str(session_id or "").strip() or "_default"
    sid = re.sub(r"[^0-9A-Za-z_.-]", "_", sid)[:100]
    return os.path.join(INBOX, sid + ".jsonl")


def _dur(seconds):
    """秒 → 人类可读（与 nohup_run 的 _dur 同款，避免两处格式不一致）。"""
    try:
        sec = max(0.0, float(seconds))
    except (TypeError, ValueError):
        return "?"
    if sec < 60:
        return "%.1fs" % sec
    minutes, s = divmod(int(round(sec)), 60)
    if minutes < 60:
        return "%dm%02ds" % (minutes, s)
    hours, m = divmod(minutes, 60)
    return "%dh%02dm" % (hours, m)


def _read_events(path):
    """读一个 inbox 文件，返回 (事件列表, 跳过的坏行数)。整块读，小文件场景足够。"""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            raw = f.read(min(size, MAX_BYTES))
    except OSError:
        return [], 0
    events, bad = [], 0
    for line in raw.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if isinstance(ev, dict) and ev.get("id"):
            events.append(ev)
        else:
            bad += 1
    return events, bad


def _format(events):
    """把事件列表拼成一条 <system-reminder>。只给摘要 + 日志路径，不给正文。"""
    multi = len(events) > 1
    head = "后台任务状态变化（%d 条）：" % len(events) if multi else "后台任务状态变化："
    lines = [head]
    for ev in events:
        bits = [str(ev.get("id"))]
        name = ev.get("name")
        if name:
            bits.append("「%s」" % name)
        bits.append(str(ev.get("state") or "?"))
        ec = ev.get("exit_code")
        if ec is not None:
            bits.append("exit=%s" % ec)
        if ev.get("elapsed") is not None:
            bits.append(_dur(ev["elapsed"]))
        if ev.get("timed_out"):
            bits.append("超时")
        err = ev.get("error")
        if err:
            bits.append(str(err).replace("\n", " ")[:160])
        lines.append("- " + " ".join(bits))
        # 技能可以在事件里带 message：渲染好的结果正文（默认是「状态+退出码+日志尾部」，
        # 也允许 LLM 在 run 时自己给模板）。有就直接用，没有才退回「给路径让模型自己拉」。
        msg = ev.get("message")
        if msg:
            for ln in str(msg).splitlines():
                lines.append("    " + ln if ln.strip() else "")
        elif ev.get("log"):
            lines.append("  log: %s" % ev["log"])
    lines.append(
        "需要日志全文就调 skill(nohup_run, {\"action\":\"log\",\"id\":\"<id>\"})；"
        "已经处理过的不必再查。"
    )
    body = "\n".join(lines)
    return "<system-reminder>\n<%s>\n%s\n</%s>\n</system-reminder>" % (_TAG, body, _TAG)


def _consume(path, taken, rest):
    """消费掉 taken 条，rest 条留在 inbox 等下一轮。

    - 全取走：整文件 move 到 consumed/（同一分区 → os.replace 原子，最省事）
    - 只取一部分：先把 taken 写成 consumed 副本，再把 rest 重写回原文件
      （不能整文件 move —— 那样剩下的几条也跟着丢了）
    宁可重复也不丢：重写失败时原文件不动，下轮会再取一遍同一批。
    """
    os.makedirs(CONSUMED, exist_ok=True)
    dest = os.path.join(CONSUMED, "%s.%d.%s" % (
        os.path.basename(path), os.getpid(), time.strftime("%Y%m%d-%H%M%S")))
    if not rest:
        if os.path.exists(dest):
            dest += ".%d" % int(time.time() * 1000 % 100000)
        try:
            os.replace(path, dest)
            return
        except OSError:
            pass
    try:
        if not os.path.exists(dest):
            with open(dest, "w", encoding="utf-8") as f:
                for ev in taken:
                    f.write(json.dumps(ev, ensure_ascii=False) + "\n")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            for ev in rest:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")
        os.replace(tmp, path)
    except OSError:
        pass


def take(session_id):
    """取出该会话待注入的后台事件，返回 <system-reminder> 字符串；没有则 None。

    幂等：取走即移出 inbox，同一批不会注入两次。
    """
    path = _path(session_id)
    if not os.path.exists(path):
        return None
    events, _ = _read_events(path)
    if not events:
        # 只有坏行：清掉，别每次轮次都重读一遍
        try:
            os.remove(path)
        except OSError:
            pass
        return None
    batch = events[:MAX_EVENTS]
    _consume(path, batch, events[MAX_EVENTS:])
    return _format(batch)


def pending(session_id):
    """还没消费的事件数（给 /notify/status 之类的外部查询用）。"""
    events, _ = _read_events(_path(session_id))
    return len(events)
