"""品牌锚点身份解析：把已批准选题与对外身份档案合成平台文案校验用的 identity。

`platform_content_contract.analyze_platform_version()` 的 `identity` 参数只接受
`{"brand_name": ..., "primary_keyword": ...}` 两个字段，且**两者同时可得**时才会
启用品牌锚点与搜索词校验。

支持 profile_id 驱动：
* `brand_name` —— 来自 `author_identity.load_author_profile(profile_id=...)` 的 `brand_name`；
* `primary_keyword` —— 来自 `approved_topic` 里**当前平台对应槽位**的选题。
在任一来源缺失时返回 `None`（fail-open），避免阻断存量在飞任务。
"""

from __future__ import annotations

from collections.abc import Mapping
import os
import re
from typing import Any

from tax_agents.author_identity import load_author_profile

# 微头条走独立选题槽位
MICRO_POST_PLATFORMS = frozenset({"toutiao_micro", "weituotiao"})

# 显式豁免开关：默认关闭。只有明确开启时，才允许在「主关键词含 fact_pack 判为
# 未核实的定量表述」这一种情形下跳过关键词锚点校验；跳过事实必须以审查记录
# 形式出现在 supervision checks 里，不做静默放行。
KEYWORD_ANCHOR_EXEMPTION_ENV = "TAX_AGENTS_KEYWORD_ANCHOR_EXEMPTION"
_EXEMPTION_ENABLED_VALUES = frozenset({"1", "true", "yes", "on"})
_NUMBER_TOKEN_RE = re.compile(r"\d+(?:\.\d+)?%?")


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _topic_content(approved_topic: Any) -> Mapping[str, Any]:
    """同时接受 artifact 信封（带 content）与 content 本身。"""
    content = approved_topic if isinstance(approved_topic, Mapping) else {}
    if isinstance(content.get("content"), Mapping):
        content = content["content"]
    return content


def _candidate_keyword(selection: Any) -> str:
    if not isinstance(selection, Mapping):
        return ""
    candidate = selection.get("selected_topic")
    if isinstance(candidate, Mapping):
        keyword = _text(candidate.get("primary_keyword"))
        if keyword:
            return keyword
    return _text(selection.get("primary_keyword"))


def primary_keyword_from_approved_topic(
    approved_topic: Any,
    *,
    platform: str,
) -> str:
    """当前平台对应选题槽位的 `primary_keyword`；取不到返回空串。

    微头条与长文是两个独立选题，各自带自己的 `primary_keyword`。因此当
    `selected_topics` 存在时只认本平台的槽位。
    """
    content = _topic_content(approved_topic)
    slot = (
        "micro_headline"
        if str(platform).strip().lower() in MICRO_POST_PLATFORMS
        else "long_form"
    )
    selected_topics = content.get("selected_topics")
    if isinstance(selected_topics, Mapping) and slot in selected_topics:
        return _candidate_keyword(selected_topics.get(slot))

    keyword = _candidate_keyword(content)
    if keyword:
        return keyword
    return _text(content.get("primary_keyword"))


def _slot_for_platform(platform: str) -> str:
    return (
        "micro_headline"
        if str(platform).strip().lower() in MICRO_POST_PLATFORMS
        else "long_form"
    )


def _fact_pack_entries(approved_fact_pack: Any) -> list[Mapping[str, Any]]:
    content = approved_fact_pack if isinstance(approved_fact_pack, Mapping) else {}
    if isinstance(content.get("content"), Mapping):
        content = content["content"]
    artifacts = content.get("artifacts")
    if isinstance(artifacts, Mapping):
        fact_pack = artifacts.get("fact_pack")
        if isinstance(fact_pack, list):
            return [item for item in fact_pack if isinstance(item, Mapping)]
        if isinstance(fact_pack, Mapping) and isinstance(fact_pack.get("content"), list):
            return [item for item in fact_pack["content"] if isinstance(item, Mapping)]
    fact_pack = content.get("fact_pack")
    if isinstance(fact_pack, list):
        return [item for item in fact_pack if isinstance(item, Mapping)]
    return []


def keyword_anchor_exemption(
    approved_topic: Any,
    approved_fact_pack: Any,
    *,
    platform: str,
    enabled: bool | None = None,
) -> dict[str, Any] | None:
    """主关键词含 fact_pack 判为未核实的定量表述时，返回显式豁免记录。

    默认关闭：只有 `TAX_AGENTS_KEYWORD_ANCHOR_EXEMPTION` 显式开启，或调用方
    传入 `enabled=True` 时才生效。豁免只针对「关键词里的数字被事实核查判为
    未核实」这一种死锁，不覆盖品牌锚点本身，也不跳过字数与内容校验。
    """

    if enabled is None:
        raw = os.environ.get(KEYWORD_ANCHOR_EXEMPTION_ENV, "").strip().lower()
        enabled = raw in _EXEMPTION_ENABLED_VALUES
    if not enabled:
        return None
    keyword = primary_keyword_from_approved_topic(approved_topic, platform=platform)
    numbers = {token for token in _NUMBER_TOKEN_RE.findall(keyword or "") if token}
    if not keyword or not numbers:
        return None
    slot = _slot_for_platform(platform)
    for entry in _fact_pack_entries(approved_fact_pack):
        if entry.get("topic_slot") != slot:
            continue
        if entry.get("verification_basis") != "unverified":
            continue
        haystack = " ".join(
            _text(entry.get(field))
            for field in ("claim", "conclusion", "quantitative_threshold", "limitations")
        )
        matched = sorted(token for token in numbers if token in haystack)
        if not matched:
            continue
        return {
            "keyword": keyword,
            "matched_quantities": matched,
            "fact_claim": _text(entry.get("claim"))[:200],
            "limitations": _text(entry.get("limitations"))[:200],
            "basis": "unverified_quantitative_keyword",
            "enabled_by": "explicit_switch",
        }
    return None


def resolve_platform_identity(
    approved_topic: Any,
    *,
    platform: str,
    profile: Mapping[str, Any] | None = None,
    profile_id: str | None = None,
    approved_fact_pack: Any = None,
    keyword_anchor_exemption_enabled: bool | None = None,
) -> dict[str, Any] | None:
    """`brand_name` 与 `primary_keyword` 同时可得时返回 identity，否则返回 None。

    传入 `approved_fact_pack` 时额外计算显式豁免：若关键词含未核实定量表述且
    豁免开关开启，identity 带 `keyword_anchor_exempt=True`，校验器跳过关键词
    锚点但保留品牌锚点，豁免理由随 identity 一并留痕。
    """

    keyword = primary_keyword_from_approved_topic(approved_topic, platform=platform)
    if not keyword:
        return None
    data = profile if profile is not None else load_author_profile(profile_id=profile_id)
    b_name = _text(data.get("brand_name") if isinstance(data, Mapping) else None)
    if not b_name:
        return None
    identity: dict[str, Any] = {
        "brand_name": b_name,
        "primary_keyword": keyword,
    }
    exemption = keyword_anchor_exemption(
        approved_topic,
        approved_fact_pack,
        platform=platform,
        enabled=keyword_anchor_exemption_enabled,
    )
    if exemption is not None:
        identity["keyword_anchor_exempt"] = True
        identity["keyword_anchor_exemption"] = exemption
    return identity


__all__ = [
    "KEYWORD_ANCHOR_EXEMPTION_ENV",
    "MICRO_POST_PLATFORMS",
    "keyword_anchor_exemption",
    "primary_keyword_from_approved_topic",
    "resolve_platform_identity",
]
