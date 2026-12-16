"""共享资料路径；导入本模块只解析配置，不创建或访问目录。

环境变量须在首次导入前注入进程。未设置时回落到本仓库 `data/` 与 `data/knowledge/`。
画像知识包走 profiles/<id>/。
"""

import os
import re
from pathlib import Path


_PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_ROOT = Path(os.environ.get("TAX_AGENTS_DATA_ROOT") or str(_PROJECT_ROOT / "data"))
KB_ROOT = Path(os.environ.get("TAX_AGENTS_KB_ROOT") or str(DATA_ROOT / "knowledge"))

DAILY_DIR = DATA_ROOT / "daily"
DOCS_DIR = DATA_ROOT / "profiles" / "general" / "03_wiki知识卡"
DB_DIR = DATA_ROOT / "profiles" / "general" / "chroma_db"
POLICY_CACHE_DIR = DATA_ROOT / "cache" / "policy-documents"

_PROFILE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def normalize_profile_id(profile_id: str | None) -> str:
    value = (profile_id or "general").strip() or "general"
    if _PROFILE_ID.fullmatch(value) is None:
        raise ValueError(f"非法 profile_id：{profile_id!r}")
    return value


def resolve_profiles_root() -> Path:
    override = os.environ.get("TAX_AGENTS_PROFILES_ROOT")
    if override:
        return Path(override)
    local = Path(__file__).resolve().parents[2] / "data" / "profiles"
    if local.exists():
        return local
    return DATA_ROOT / "profiles"


def resolve_profile_dir(profile_id: str | None = None) -> Path:
    return resolve_profiles_root() / normalize_profile_id(profile_id)


def resolve_docs_dir(profile_id: str | None = None) -> Path:
    return resolve_profile_dir(profile_id) / "03_wiki知识卡"


def resolve_rules_dir(profile_id: str | None = None) -> Path:
    return resolve_profile_dir(profile_id) / "02_rules规则层"


def resolve_chroma_dir(profile_id: str | None = None) -> Path:
    return resolve_profile_dir(profile_id) / "chroma_db"
