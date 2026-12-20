"""显式配置对象：不可变、按回合快照，不在 import 时读取任何环境变量。

宿主自己负责 .env / 服务器设置表的解析，构造 Settings 后传入内核。
from_env() 只是一个便利构造器，只在被显式调用时读取传入的 mapping。
"""
from dataclasses import dataclass, replace
import os
from typing import Mapping, Optional, Tuple


def _flag(value, default=False):
    if value is None:
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _float(value, default, minimum=None):
    try:
        out = float(str(value).strip() or default)
    except (TypeError, ValueError):
        out = float(default)
    if minimum is not None and out < minimum:
        out = float(minimum)
    return out


def _int(value, default, minimum=None):
    try:
        out = int(str(value).strip() or default)
    except (TypeError, ValueError):
        out = int(default)
    if minimum is not None and out < minimum:
        out = int(minimum)
    return out


@dataclass(frozen=True)
class Settings:
    data_dir: str
    skill_dir: str
    skill_ctx_skills: Tuple[str, ...] = ("nohup_run",)

    # 命令输出修剪：技能模块导出 trim(text, **options)，未安装/异常时静默回退原文
    output_trim_enabled: bool = True
    output_trim_skill: str = "rtk_web"
    output_trim_mode: str = "auto"
    output_trim_route: str = "chain_whitelist"
    output_trim_format: str = "term"
    output_trim_timeout: float = 10.0
    output_trim_retry_seconds: float = 60.0
    output_trim_max_chars: int = 6000

    # 远程技能仓库（skill_hub）
    skill_hub_type: str = ""
    skill_hub_base: str = ""
    skill_hub_repo: str = "abc12524/shell-skills"
    skill_hub_branch: str = "main"
    skill_hub_token: str = ""

    def __post_init__(self):
        # 规范化并兜底非法取值；frozen dataclass 用 object.__setattr__
        def put(name, value):
            object.__setattr__(self, name, value)

        put("data_dir", os.path.abspath(os.path.expanduser(str(self.data_dir))))
        put("skill_dir", os.path.abspath(os.path.expanduser(str(self.skill_dir))))

        ctx = self.skill_ctx_skills
        if isinstance(ctx, str):
            ctx = ctx.split(",")
        put("skill_ctx_skills", tuple(s.strip() for s in (ctx or ()) if str(s).strip()))

        mode = (self.output_trim_mode or "auto").strip().lower()
        if mode not in ("auto", "chain"):
            mode = "auto"
        put("output_trim_mode", mode)

        route = (self.output_trim_route or "chain_whitelist").strip().lower()
        if route not in ("chain_whitelist", "off"):
            route = "chain_whitelist"
        put("output_trim_route", route)

        fmt = (self.output_trim_format or "term").strip().lower()
        if fmt not in ("term", "json", "web", "matches", "lockfile", "auto"):
            fmt = "term"
        put("output_trim_format", fmt)

        put("output_trim_timeout", max(0.5, _float(self.output_trim_timeout, 10.0)))
        put("output_trim_retry_seconds",
            max(0.0, _float(self.output_trim_retry_seconds, 60.0)))
        max_chars = _int(self.output_trim_max_chars, 6000, 200)
        put("output_trim_max_chars", max_chars)

        put("output_trim_skill", (self.output_trim_skill or "rtk_web").strip() or "rtk_web")
        put("skill_hub_type", (self.skill_hub_type or "").strip().lower())
        put("skill_hub_base", (self.skill_hub_base or "").strip().rstrip("/"))
        put("skill_hub_repo",
            (self.skill_hub_repo or "abc12524/shell-skills").strip().strip("/")
            or "abc12524/shell-skills")
        put("skill_hub_branch", (self.skill_hub_branch or "main").strip() or "main")
        put("skill_hub_token", (self.skill_hub_token or "").strip())

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None,
                 data_dir: Optional[str] = None, skill_dir: Optional[str] = None,
                 **overrides) -> "Settings":
        """从环境映射构造配置。

        只读取与内核相关的键；LLM / 数据库 / 会话策略等宿主配置不归这里管。
        data_dir / skill_dir 优先显式参数，其次 SHT_DATA_DIR / SHT_SKILL_DIR，
        最后回落到进程当前目录下的 data / skill（仅供本地试验）。
        """
        src = os.environ if env is None else env
        base_data = data_dir or src.get("SHT_DATA_DIR") or os.path.join(os.getcwd(), "data")
        base_skill = skill_dir or src.get("SHT_SKILL_DIR") or os.path.join(os.getcwd(), "skill")
        hub_type = (src.get("SKILL_HUB_TYPE") or "").strip().lower()
        hub_base = (src.get("SKILL_HUB_BASE") or "").strip()
        # 与 SkillHub 的类型推断保持一致：显式 github/gitea 优先，否则配了 base 就是
        # gitea，没配 base 就是 github。
        effective_type = hub_type if hub_type in ("github", "gitea") else (
            "gitea" if hub_base else "github")
        token = (src.get("SKILL_HUB_TOKEN") or "").strip()
        if not token:
            token = (src.get("GITEA_TOKEN" if effective_type == "gitea"
                             else "GITHUB_TOKEN") or "").strip()

        kwargs = dict(
            data_dir=base_data,
            skill_dir=base_skill,
            skill_ctx_skills=src.get("SKILL_CTX_SKILLS") or "nohup_run",
            output_trim_enabled=_flag(src.get("OUTPUT_TRIM_ENABLED"), True),
            output_trim_skill=src.get("OUTPUT_TRIM_SKILL") or "rtk_web",
            output_trim_mode=src.get("OUTPUT_TRIM_MODE") or "auto",
            output_trim_route=src.get("OUTPUT_TRIM_ROUTE") or "chain_whitelist",
            output_trim_format=src.get("OUTPUT_TRIM_FORMAT") or "term",
            output_trim_timeout=src.get("OUTPUT_TRIM_TIMEOUT") or "10",
            output_trim_retry_seconds=src.get("OUTPUT_TRIM_RETRY_SECONDS") or "60",
            output_trim_max_chars=src.get("OUTPUT_TRIM_MAX_CHARS") or "6000",
            skill_hub_type=hub_type,
            skill_hub_base=src.get("SKILL_HUB_BASE") or "",
            skill_hub_repo=src.get("SKILL_HUB_REPO") or "abc12524/shell-skills",
            skill_hub_branch=src.get("SKILL_HUB_BRANCH") or "main",
            skill_hub_token=token,
        )
        kwargs.update(overrides)
        return cls(**kwargs)

    def evolve(self, **changes) -> "Settings":
        """返回应用了变更的新快照（原对象不变）。"""
        return replace(self, **changes)
