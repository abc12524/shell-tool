"""shell-tool 对 sht 内核的接线层：把 config 的进程级配置转换成 Settings 快照，
并集中持有 SkillRegistry / OutputTrimmer 单例，避免各工具模块各自缓存配置。"""
import os
import threading

from .. import config
from sht import Settings
from sht.skills import SkillRegistry
from sht.tools.output_trim import OutputTrimmer

_lock = threading.RLock()
_skills = None
_trimmer = None
_trimmer_key = None


def _hub_token(hub_type, hub_base):
    effective = hub_type if hub_type in ("github", "gitea") else (
        "gitea" if hub_base else "github")
    token = (getattr(config, "SKILL_HUB_TOKEN", "") or os.environ.get("SKILL_HUB_TOKEN", "") or "").strip()
    if not token:
        token = (os.environ.get("GITEA_TOKEN" if effective == "gitea" else "GITHUB_TOKEN", "") or "").strip()
    return token


def settings():
    """按当前 config 值构造一份 Settings 快照（config 运行时被 patch 也能反映）。"""
    hub_type = (getattr(config, "SKILL_HUB_TYPE", "") or "").strip().lower()
    hub_base = (getattr(config, "SKILL_HUB_BASE", "") or "").strip().rstrip("/")
    return Settings(
        data_dir=config.DATA_DIR,
        skill_dir=config.SKILL_DIR,
        skill_ctx_skills=config.SKILL_CTX_SKILLS,
        output_trim_enabled=bool(getattr(config, "OUTPUT_TRIM_ENABLED", True)),
        output_trim_skill=getattr(config, "OUTPUT_TRIM_SKILL", "rtk_web"),
        output_trim_mode=getattr(config, "OUTPUT_TRIM_MODE", "auto"),
        output_trim_route=getattr(config, "OUTPUT_TRIM_ROUTE", "chain_whitelist"),
        output_trim_format=getattr(config, "OUTPUT_TRIM_FORMAT", "term"),
        output_trim_timeout=getattr(config, "OUTPUT_TRIM_TIMEOUT", 10),
        output_trim_retry_seconds=getattr(config, "OUTPUT_TRIM_RETRY_SECONDS", 60),
        output_trim_max_chars=getattr(config, "OUTPUT_TRIM_MAX_CHARS", 6000),
        skill_hub_type=hub_type,
        skill_hub_base=hub_base,
        skill_hub_repo=getattr(config, "SKILL_HUB_REPO", "abc12524/shell-skills"),
        skill_hub_branch=getattr(config, "SKILL_HUB_BRANCH", "main"),
        skill_hub_token=_hub_token(hub_type, hub_base),
    )


def skills():
    """进程级技能注册表（对应旧模块全局 REGISTRY）。"""
    global _skills
    with _lock:
        if _skills is None:
            _skills = SkillRegistry(settings())
        return _skills


def _trim_key(cfg):
    return (cfg.output_trim_enabled, cfg.output_trim_skill, cfg.output_trim_mode,
            cfg.output_trim_route, cfg.output_trim_format, cfg.output_trim_timeout,
            cfg.output_trim_retry_seconds, cfg.output_trim_max_chars)


def trimmer():
    """按当前 config 提供 OutputTrimmer；配置变化时重建但保留熔断截止时间。"""
    global _trimmer, _trimmer_key
    cfg = settings()
    key = _trim_key(cfg)
    with _lock:
        if _trimmer is None or key != _trimmer_key:
            fresh = OutputTrimmer(cfg, skills())
            if _trimmer is not None:
                fresh._down_until = _trimmer._down_until
            _trimmer, _trimmer_key = fresh, key
        return _trimmer
