"""命令输出简化（trim）：实现放在技能包里，内核只做调用与降级。

直接取已安装技能模块导出的 trim(text, **options) -> str（纯文本进、纯文本出），
不经过 skill 工具的信封/参数校验。技能未安装、未导出、抛异常或压缩后不更短时
静默回退原文；抛异常按 output_trim_retry_seconds 熔断，避免服务挂了每条命令都等超时。
"""
import re
import threading
import time

from .output_route import route_mode

MAX_BYTES = 9 * 1024 * 1024

_LOSS_HINT = re.compile(
    r"lines elided|\[\+\d+ chars\]|\d+ chars truncated|^\s*\.\.\. \(\d+ (?:more|filtered)",
    re.MULTILINE,
)


class OutputTrimmer:
    """持有单次实例的熔断状态；settings 与 skill 注册表都由构造参数注入。"""

    def __init__(self, settings, registry):
        self.settings = settings
        self.registry = registry
        self._down_until = 0.0
        self._lock = threading.Lock()

    def _impl(self):
        module = self.registry.get_module(self.settings.output_trim_skill)
        fn = getattr(module, "trim", None) if module is not None else None
        return fn if callable(fn) else None

    def trim_text(self, text, command=""):
        """压缩一段命令输出；成功返回 (trimmed, stats)，跳过/失败返回 None。"""
        cfg = self.settings
        if not cfg.output_trim_enabled or not text:
            return None
        with self._lock:
            if time.monotonic() < self._down_until:
                return None
        if len(text.encode("utf-8")) > MAX_BYTES:
            return None

        impl = self._impl()
        if impl is None:
            return None

        mode = route_mode(command, text, cfg)
        options = {
            "format": cfg.output_trim_format,
            "mode": mode,
            "timeout": cfg.output_trim_timeout,
            "max_chars": cfg.output_trim_max_chars,
        }
        try:
            trimmed = impl(text, **options)
        except Exception:
            if cfg.output_trim_retry_seconds > 0:
                with self._lock:
                    self._down_until = time.monotonic() + cfg.output_trim_retry_seconds
            return None

        with self._lock:
            self._down_until = 0.0
        if not isinstance(trimmed, str) or not trimmed or len(trimmed) >= len(text):
            return None
        before = len(text.encode("utf-8"))
        after = len(trimmed.encode("utf-8"))
        return trimmed, {
            "saved_percent": round((before - after) / before * 100, 1),
            "bytes_before": before,
            "bytes_after": after,
            "mode": mode,
            "lossy": bool(_LOSS_HINT.search(trimmed)),
            "via": "skill:" + cfg.output_trim_skill,
        }
