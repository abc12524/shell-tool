"""命令输出简化（trim）：实现迁入 sht.tools.output_trim，这里保留旧调用入口。

宿主拿到的仍是 (trimmed, stats) 或 None；技能未安装 / 抛异常 / 不更短时静默回退原文，
异常按 OUTPUT_TRIM_RETRY_SECONDS 熔断。
"""
from . import _runtime

MAX_BYTES = 9 * 1024 * 1024


def trim_text(text, command=''):
    """压缩一段命令输出；成功返回 (trimmed, stats)，跳过/失败返回 None。"""
    return _runtime.trimmer().trim_text(text, command)
