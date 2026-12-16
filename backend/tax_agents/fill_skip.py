from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tax_agents.platform_content_contract import platform_fill_payload_hash


def _exact_platform_scope(value: Any) -> tuple[str, ...] | None:
    """把平台范围转换为可严格比较的有序元组；畸形范围一律拒绝。"""
    if not isinstance(value, list) or not value:
        return None
    platforms: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or not item.strip():
            return None
        platform = item.strip()
        if platform in seen:
            return None
        seen.add(platform)
        platforms.append(platform)
    return tuple(platforms)


def is_current_human_publish_skip(
    *,
    task: Mapping[str, Any] | None,
    approved: Mapping[str, Any] | None,
    confirmation: Mapping[str, Any] | None,
) -> bool:
    """仅接受强绑定到当前批准包及当前完整平台范围的人工跳过凭证。"""
    if task is None or approved is None or confirmation is None:
        return False
    if approved.get("artifact_type") != "approved_delivery_package":
        return False
    if confirmation.get("artifact_type") != "human_publish_skip_confirmation":
        return False
    if confirmation.get("producer_agent") != "human":
        return False
    if confirmation.get("status") not in {"active", "published_locked"}:
        return False

    task_id = task.get("task_id")
    approved_id = approved.get("artifact_id")
    approved_hash = approved.get("content_hash")
    if not all(
        isinstance(value, str) and bool(value.strip())
        for value in (task_id, approved_id, approved_hash)
    ):
        return False
    if approved.get("task_id") != task_id or confirmation.get("task_id") != task_id:
        return False

    content = confirmation.get("content")
    parent_ids = confirmation.get("parent_ids")
    if not isinstance(content, Mapping) or not isinstance(parent_ids, list):
        return False
    if not all(
        isinstance(content.get(field), str) and bool(content[field].strip())
        for field in ("confirmed_by", "evidence")
    ):
        return False
    if content.get("skipped_stages") != ["safe_fill", "fill_verify"]:
        return False
    if content.get("approved_artifact_id") != approved_id:
        return False
    if content.get("approved_content_hash") != approved_hash:
        return False
    if approved_id not in parent_ids:
        return False

    task_scope = _exact_platform_scope(task.get("target_platforms"))
    confirmation_scope = _exact_platform_scope(content.get("target_platforms"))
    return task_scope is not None and confirmation_scope == task_scope


def current_platform_fill_skips(
    *,
    task: Mapping[str, Any] | None,
    approved: Mapping[str, Any] | None,
    confirmation: Mapping[str, Any] | None,
) -> dict[str, dict[str, str]]:
    """返回强绑定到当前批准包的逐平台人工跳过授权。

    该凭证只代表用户明确放弃本轮某个平台的草稿填充，不代表平台发生过
    外部写入，也不能作为填充或回读回执。任一绑定字段畸形时整份凭证失效。
    """
    state, skips = inspect_platform_fill_skip_confirmation(
        task=task,
        approved=approved,
        confirmation=confirmation,
    )
    return skips if state == "valid" else {}


def inspect_platform_fill_skip_confirmation(
    *,
    task: Mapping[str, Any] | None,
    approved: Mapping[str, Any] | None,
    confirmation: Mapping[str, Any] | None,
) -> tuple[str, dict[str, dict[str, str]]]:
    """区分不存在、旧版本、当前有效和当前畸形的逐平台跳过凭证。"""
    if confirmation is None:
        return "absent", {}
    if confirmation.get("artifact_type") != "platform_fill_skip_confirmation":
        return "absent", {}
    if task is None or approved is None:
        return "malformed", {}

    task_id = task.get("task_id")
    approved_id = approved.get("artifact_id")
    approved_hash = approved.get("content_hash")
    if not all(
        isinstance(value, str) and bool(value.strip())
        for value in (task_id, approved_id, approved_hash)
    ):
        return "malformed", {}
    if approved.get("task_id") != task_id or confirmation.get("task_id") != task_id:
        return "malformed", {}

    content = confirmation.get("content")
    if not isinstance(content, Mapping):
        return "malformed", {}
    bound_id = content.get("approved_artifact_id")
    bound_hash = content.get("approved_content_hash")
    parent_ids = confirmation.get("parent_ids")
    if (
        isinstance(bound_id, str)
        and bound_id.strip()
        and isinstance(bound_hash, str)
        and bound_hash.strip()
        and bound_id != approved_id
        and isinstance(parent_ids, list)
        and bound_id in parent_ids
    ):
        return "stale", {}
    if bound_id != approved_id or bound_hash != approved_hash:
        return "malformed", {}

    approved_content = approved.get("content")
    if not (
        approved.get("artifact_type") == "approved_delivery_package"
        and confirmation.get("producer_stage") == "safe_fill"
        and confirmation.get("producer_agent") == "human"
        and confirmation.get("status") in {"active", "published_locked"}
        and isinstance(parent_ids, list)
        and isinstance(approved_content, Mapping)
        and approved_id in parent_ids
    ):
        return "malformed", {}
    task_scope = _exact_platform_scope(task.get("target_platforms"))
    confirmation_scope = _exact_platform_scope(content.get("target_platforms"))
    if task_scope is None or confirmation_scope != task_scope:
        return "malformed", {}

    raw_skips = content.get("skips")
    if not isinstance(raw_skips, Mapping) or not raw_skips:
        return "malformed", {}
    skips: dict[str, dict[str, str]] = {}
    for platform, raw_entry in raw_skips.items():
        if not (
            isinstance(platform, str)
            and platform in task_scope
            and isinstance(raw_entry, Mapping)
            and raw_entry.get("platform") == platform
            and isinstance(raw_entry.get("reason"), str)
            and raw_entry["reason"].strip()
            and isinstance(raw_entry.get("confirmed_by"), str)
            and raw_entry["confirmed_by"].strip()
            and raw_entry.get("approved_artifact_id") == approved_id
            and raw_entry.get("approved_content_hash") == approved_hash
        ):
            return "malformed", {}
        try:
            expected_payload_hash = platform_fill_payload_hash(
                approved_content, platform
            )
        except (TypeError, ValueError):
            return "malformed", {}
        if raw_entry.get("platform_fill_payload_hash") != expected_payload_hash:
            return "malformed", {}
        skips[platform] = {
            "platform": platform,
            "reason": raw_entry["reason"].strip(),
            "confirmed_by": raw_entry["confirmed_by"].strip(),
            "approved_artifact_id": approved_id,
            "approved_content_hash": approved_hash,
            "platform_fill_payload_hash": expected_payload_hash,
        }
    return "valid", skips


__all__ = [
    "current_platform_fill_skips",
    "inspect_platform_fill_skip_confirmation",
    "is_current_human_publish_skip",
]
