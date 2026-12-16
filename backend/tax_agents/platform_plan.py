from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from typing import Any


PLATFORM_PLAN_VERSION = "v3.70-platform-plan-1"

# 一条视频最多几镜。这是跨组件契约：渲染器、小黑分镜编排和媒体审计合同必须
# 共用同一个数字。2026-08-29 任务 783d745e 就是因为三处各写一份（24/9/12），
# 渲染跑满 8 分钟后才死在 `slide_sources 超过最大分镜数量`。
# 放在本模块是因为它没有任何项目内依赖，三方都能安全 import 而不成环。
MAX_SLIDE_COUNT = 24

from tax_agents.platform_registry import PLATFORM_PLAN_SPECS_WITH_LEGACY as _PLATFORM_SPECS

SUPPORTED_TARGET_PLATFORMS = frozenset(_PLATFORM_SPECS)


def build_platform_plan(target_platforms: Sequence[str]) -> dict[str, Any]:
    if isinstance(target_platforms, (str, bytes)):
        raise ValueError("target_platforms 必须是平台数组")

    platforms: dict[str, dict[str, Any]] = {}
    ordered: list[str] = []
    for value in target_platforms:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("target_platforms 包含无效平台")
        platform = value.strip()
        if platform not in _PLATFORM_SPECS:
            raise ValueError(f"不支持的目标平台：{platform}")
        if platform in platforms:
            raise ValueError("目标平台不得重复")
        ordered.append(platform)
        platforms[platform] = deepcopy(_PLATFORM_SPECS[platform])
        if platform == "douyin":
            platforms[platform]["append_video_tags"] = True
    if not ordered:
        raise ValueError("任务至少选择一个目标平台")
    return {
        "version": PLATFORM_PLAN_VERSION,
        "target_platforms": ordered,
        "platforms": platforms,
    }


def delivery_contract_from_plan(
    platform_plan: Mapping[str, Any],
) -> dict[str, tuple[str, ...]]:
    platforms = _ordered_plan_platforms(platform_plan)
    contract: dict[str, tuple[str, ...]] = {}
    for platform, raw_spec in platforms:
        if not isinstance(raw_spec, Mapping):
            raise ValueError(f"platform_plan.{platform} 必须是对象")
        raw_kinds = raw_spec.get("media_kinds")
        if isinstance(raw_kinds, (str, bytes)) or not isinstance(raw_kinds, list):
            raise ValueError(f"platform_plan.{platform}.media_kinds 必须是数组")
        kinds = tuple(str(kind).strip() for kind in raw_kinds)
        if any(kind not in {"cover", "video"} for kind in kinds):
            raise ValueError(f"platform_plan.{platform}.media_kinds 包含无效类型")
        contract[platform] = kinds
    return contract


def fill_platforms_from_plan(platform_plan: Mapping[str, Any]) -> list[str]:
    platforms = _ordered_plan_platforms(platform_plan)
    return [
        platform
        for platform, raw_spec in platforms
        if isinstance(raw_spec, Mapping)
        and raw_spec.get("fill_mode") == "automatic_draft"
    ]


def required_topic_slots_from_plan(platform_plan: Mapping[str, Any]) -> list[str]:
    platforms = _ordered_plan_platforms(platform_plan)
    slots: list[str] = []
    for platform, raw_spec in platforms:
        if not isinstance(raw_spec, Mapping):
            raise ValueError(f"platform_plan.{platform} 必须是对象")
        slot = raw_spec.get("topic_slot")
        if slot not in {"long_form", "micro_headline"}:
            raise ValueError(f"platform_plan.{platform}.topic_slot 无效")
        if slot not in slots:
            slots.append(slot)
    return slots


def fill_script_from_plan(platform_plan: Mapping[str, Any], platform: str) -> str | None:
    platforms = _plan_platforms(platform_plan)
    spec = platforms.get(platform)
    if not isinstance(spec, Mapping):
        raise ValueError(f"平台计划不包含：{platform}")
    value = spec.get("fill_script")
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"platform_plan.{platform}.fill_script 无效")
    return value.strip()


def _plan_platforms(platform_plan: Mapping[str, Any]) -> Mapping[str, Any]:
    if not isinstance(platform_plan, Mapping):
        raise ValueError("platform_plan 必须是对象")
    if platform_plan.get("version") != PLATFORM_PLAN_VERSION:
        raise ValueError("platform_plan 版本无效")
    platforms = platform_plan.get("platforms")
    if not isinstance(platforms, Mapping) or not platforms:
        raise ValueError("platform_plan.platforms 必须是非空对象")
    return platforms


def _ordered_plan_platforms(
    platform_plan: Mapping[str, Any],
) -> list[tuple[str, Any]]:
    platforms = _plan_platforms(platform_plan)
    target_platforms = platform_plan.get("target_platforms")
    if isinstance(target_platforms, (str, bytes)) or not isinstance(
        target_platforms, list
    ):
        raise ValueError("platform_plan.target_platforms 必须是数组")
    ordered = [
        platform.strip()
        for platform in target_platforms
        if isinstance(platform, str) and platform.strip()
    ]
    if len(ordered) != len(target_platforms) or len(ordered) != len(set(ordered)):
        raise ValueError("platform_plan.target_platforms 包含无效或重复平台")
    if set(ordered) != set(platforms):
        raise ValueError("platform_plan.target_platforms 与 platforms 不一致")
    return [(platform, platforms[platform]) for platform in ordered]


__all__ = [
    "MAX_SLIDE_COUNT",
    "PLATFORM_PLAN_VERSION",
    "SUPPORTED_TARGET_PLATFORMS",
    "build_platform_plan",
    "delivery_contract_from_plan",
    "fill_platforms_from_plan",
    "fill_script_from_plan",
    "required_topic_slots_from_plan",
]
