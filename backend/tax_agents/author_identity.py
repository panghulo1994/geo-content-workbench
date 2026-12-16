"""对外身份唯一数据源的读取入口。

支持 profile_id 驱动：
从 data/profiles/<id>/profile.json 读取品牌名、身份别名、各平台实际账号昵称、authority_domains、forbidden_claims 等。
无配置或文件缺失时 fail-open / 空集合，绝不硬编码 fallback 到操作者或单一 tax author_profile。
刻意只依赖标准库与轻量路径解析，避免阻断轻量环境。
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any
from tax_agents.data_paths import normalize_profile_id

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_PROFILES_ROOT = _PROJECT_ROOT / "data" / "profiles"

# 无配置时的中性兜底（空集合，不得 fallback 操作者或单一 tax author_profile）
FALLBACK_SELF_AUTHOR_HINTS: tuple[str, ...] = ()


def _resolve_profile_path(profile_id: str | None = None, path: Path | None = None) -> Path:
    if path is not None:
        return path
    pid = (profile_id or os.environ.get("TAX_AGENTS_PROFILE_ID") or "").strip()
    override = os.environ.get("TAX_AGENTS_PROFILES_ROOT")
    if override:
        root = Path(override)
    elif _PROFILES_ROOT.is_dir():
        root = _PROFILES_ROOT
    else:
        from tax_agents.data_paths import DATA_ROOT
        root = DATA_ROOT / "profiles"
    if pid:
        return root / normalize_profile_id(pid) / "profile.json"
    # 若既未指定 profile_id 也无默认，尝试环境变量指定的文件或默认 root
    return root / "profile.json"


AUTHOR_PROFILE_PATH = _resolve_profile_path()


def load_author_profile(
    profile_id: str | None = None,
    path: Path | None = None,
) -> dict[str, Any]:
    """读取对外身份档案；无配置、文件缺失或损坏时返回空 dict，绝不 fallback 到操作者。"""
    target = path or (_resolve_profile_path(profile_id=profile_id) if profile_id or os.environ.get("TAX_AGENTS_PROFILE_ID") or os.environ.get("TAX_AGENTS_PROFILES_ROOT") else AUTHOR_PROFILE_PATH)
    try:
        with target.open(encoding="utf-8") as handle:
            profile = json.load(handle)
    except FileNotFoundError:
        logger.debug("author_identity: profile 不存在 (%s)", target)
        return {}
    except Exception:
        logger.exception("author_identity: 读取 profile 失败 (%s)", target)
        return {}
    return profile if isinstance(profile, dict) else {}


AUTHOR_VOICE_PATH = (
    Path(__file__).resolve().parents[1] / "config" / "author_voice.json"
)


def load_author_voice(path: Path | None = None, *, profile_id: str | None = None) -> dict[str, Any]:
    """读取表达层（受众、口吻、人设话术）；缺失或损坏时返回空 dict。

    与 `load_author_profile` 刻意分开：身份层是合规硬门禁，表达层是可按客户替换的
    写法偏好。表达层缺失只会让模型少一份风格提示，不应连带丢失身份约束。
    """
    target = path or (_resolve_profile_path(profile_id=profile_id).with_name("author_voice.json") if profile_id else AUTHOR_VOICE_PATH)
    try:
        with target.open(encoding="utf-8") as handle:
            voice = json.load(handle)
    except FileNotFoundError:
        logger.debug("author_identity: author_voice 不存在 (%s)", target)
        return {}
    except Exception:
        logger.exception("author_identity: 读取 author_voice 失败 (%s)", target)
        return {}
    return voice if isinstance(voice, dict) else {}


def platform_account_nicknames(
    profile: dict[str, Any] | None = None,
    *,
    profile_id: str | None = None,
) -> dict[str, str]:
    """各平台实际账号昵称（platform -> 昵称）。与对外品牌名不一致的才需要登记。"""
    data = profile if profile is not None else load_author_profile(profile_id=profile_id)
    raw = data.get("platform_account_nicknames")
    if not isinstance(raw, dict):
        return {}
    return {
        str(platform): nickname.strip()
        for platform, nickname in raw.items()
        if isinstance(nickname, str) and nickname.strip()
    }


def self_author_hints(
    profile: dict[str, Any] | None = None,
    *,
    profile_id: str | None = None,
) -> tuple[str, ...]:
    """判定一条评论的作者是否是我们自己账号时使用的昵称集合。

    = 主品牌名 + 各平台实际账号昵称。
    无配置时返回空元组，绝不 fallback 到操作者。
    """
    data = profile if profile is not None else load_author_profile(profile_id=profile_id)

    candidates: list[str] = []
    b_name = data.get("brand_name")
    if isinstance(b_name, str) and b_name.strip():
        candidates.append(b_name.strip())
    candidates.extend(platform_account_nicknames(data).values())

    hints = tuple(dict.fromkeys(candidates))
    return hints or FALLBACK_SELF_AUTHOR_HINTS


def brand_name(
    profile: dict[str, Any] | None = None,
    *,
    profile_id: str | None = None,
) -> str:
    """对外品牌串。读不到时返回空串（中性/fail-open），绝不返回操作者。"""
    data = profile if profile is not None else load_author_profile(profile_id=profile_id)
    value = data.get("brand_name")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return ""


def topic_domain(
    profile: dict[str, Any] | None = None,
    *,
    profile_id: str | None = None,
) -> str:
    """主营/主题领域，如“企业服务”、“财税合规”等。"""
    data = profile if profile is not None else load_author_profile(profile_id=profile_id)
    value = data.get("topic_domain") or data.get("domain") or data.get("display_name")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return ""


def authority_domains(
    profile: dict[str, Any] | None = None,
    *,
    profile_id: str | None = None,
) -> list[str]:
    """官方/权威域名白名单，如 gov.cn。若无配置则返回空列表。"""
    data = profile if profile is not None else load_author_profile(profile_id=profile_id)
    domains = data.get("authority_domains")
    if isinstance(domains, list):
        return [str(d).strip().lower() for d in domains if isinstance(d, str) and d.strip()]
    return []


def forbidden_claims(
    profile: dict[str, Any] | None = None,
    *,
    profile_id: str | None = None,
) -> list[str]:
    """禁止做出的承诺/违规声称，若无配置则返回空列表。"""
    data = profile if profile is not None else load_author_profile(profile_id=profile_id)
    claims = data.get("forbidden_claims")
    if isinstance(claims, list):
        return [str(c).strip() for c in claims if isinstance(c, str) and c.strip()]
    return []


def is_self_author(
    author: Any,
    hints: tuple[str, ...] | None = None,
    *,
    profile: dict[str, Any] | None = None,
    profile_id: str | None = None,
) -> bool:
    """作者名是否命中自有账号昵称。"""
    value = str(author or "")
    if not value:
        return False
    active_hints = hints if hints is not None else self_author_hints(profile=profile, profile_id=profile_id)
    for hint in active_hints:
        if hint and hint in value:
            return True
    return False
