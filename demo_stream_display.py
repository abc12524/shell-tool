#!/usr/bin/env python3
"""终端显示流程演示：不联网、不调模型，直接喂假增量，看「原文 -> 渲染」的切换。

用法（在项目根目录执行，确保能找到 core 包）：
    python demo_stream_display.py

    # 关掉原文阶段，退回「边收边渲染」
    set DP_RAW_ECHO=0 && python demo_stream_display.py     (Windows cmd)
    $env:DP_RAW_ECHO=0; python demo_stream_display.py      (PowerShell)

    # 调整静默多久后渲染（秒）
    set DP_RAW_IDLE_SECONDS=0.2 && python demo_stream_display.py

注意：必须在真实终端里跑（不是重定向到文件），否则走的是 passthrough 分支。
"""

from __future__ import annotations

import os
import sys
import time

# 兼容两种跑法：
#   1) 放在项目根目录直接跑
#   2) 放在任意位置，用第一个参数指定项目根：python demo_stream_display.py D:\path\to\shell-tool
_root = sys.argv[1] if len(sys.argv) > 1 else os.getcwd()
sys.path.insert(0, _root)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    from core.console import LiveMarkdown, LiveReasoning, console  # noqa: E402
except ImportError:
    print("找不到 core 包。请在项目根目录执行，或传入项目路径：")
    print("    python demo_stream_display.py D:\\path\\to\\shell-tool")
    raise SystemExit(2)

ANSWER = """## 结论

先给出结论：**重复绘制的原因是重绘区域超出了屏幕高度**。

### 为什么会重复

1. `Live` 每帧渲染整个累积内容
2. 内容高于终端后，光标上移的行数超过可视区
3. 上半部分擦不掉，于是每帧再打一遍

```python
# 关键约束：重绘区域必须有界
budget = console.height - 2
assert budget > 0
```

| 策略 | 是否重复 | 流式期间能看到新内容 |
|---|---|---|
| visible | 是 | 能看到 |
| crop | 否 | 看不到 |

### 改法

- 原文阶段：纯文本即时跟打，不做解析
- 结算阶段：块完成后渲染一次，转成永久输出

收尾一句：重绘区域恒定小于屏幕，问题自然消失。
"""


def main() -> int:
    if not console.is_terminal:
        print("当前输出不是终端，演示会走 passthrough 分支（看不到 Live 效果）")
        print("请在 cmd / PowerShell / Windows Terminal 里直接运行本脚本。")
        return 1

    delay = float(os.environ.get("DEMO_DELAY", "0.03"))

    console.print("[dim]—— 思考过程（流式）——[/dim]")
    with LiveReasoning() as thinking:
        for piece in ("先看渲染层…", "定位到 Live 的溢出策略…", "确认重绘区域无界。"):
            for ch in piece:
                thinking.feed(ch)
                time.sleep(delay * 0.5)

    console.print()
    console.print("[dim]—— 正文（先原文、满足条件后渲染）——[/dim]")
    started = time.monotonic()
    with LiveMarkdown() as body:
        buf = ""
        for ch in ANSWER:
            buf += ch
            body.feed(ch)
            time.sleep(delay)
            # 每 3 秒插一次停顿，演示「静默触发渲染」
            if buf.endswith("### 改法"):
                time.sleep(1.0)
    console.print("[dim]耗时 %.1fs[/dim]" % (time.monotonic() - started))
    return 0


if __name__ == "__main__":
    sys.exit(main())
