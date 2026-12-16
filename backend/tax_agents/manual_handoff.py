from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any


class ManualHandoffExecutor:
    """Prepare a copy-ready handoff without opening or writing to a platform."""

    def __call__(self, context: dict[str, Any]) -> dict[str, Any]:
        stage = context.get("stage")
        if getattr(stage, "id", None) != "manual_handoff":
            raise ValueError("执行上下文 stage 必须是 manual_handoff")
        outputs = tuple(getattr(stage, "produces", ()))
        if outputs != ("manual_handoff_package",):
            raise ValueError("manual_handoff 输出契约无效")

        inputs = context.get("inputs")
        if not isinstance(inputs, Mapping):
            raise ValueError("manual_handoff inputs 必须是对象")
        approved_artifact = inputs.get("approved_delivery_package")
        if not isinstance(approved_artifact, Mapping):
            raise ValueError("缺少 approved_delivery_package")
        approved_content = approved_artifact.get("content")
        if not isinstance(approved_content, Mapping):
            raise ValueError("approved_delivery_package.content 必须是对象")
        artifact_id = approved_artifact.get("artifact_id")
        content_hash = approved_artifact.get("content_hash")
        target_platforms = approved_content.get("target_platforms")
        platform_versions = approved_content.get("platform_versions")
        if (
            not isinstance(artifact_id, str)
            or not artifact_id.strip()
            or not isinstance(content_hash, str)
            or len(content_hash) != 64
            or not isinstance(target_platforms, list)
            or not target_platforms
            or not isinstance(platform_versions, Mapping)
        ):
            raise ValueError("approved_delivery_package 缺少发布交接必需字段")
        if any(
            not isinstance(platform, str)
            or not platform.strip()
            or platform not in platform_versions
            for platform in target_platforms
        ):
            raise ValueError("approved_delivery_package 平台版本不完整")

        package = {
            "status": "ready_for_manual_publication",
            "approved_artifact_id": artifact_id,
            "approved_content_hash": content_hash,
            "target_platforms": list(target_platforms),
            "platform_versions": {
                platform: platform_versions[platform] for platform in target_platforms
            },
            "prepared_at": datetime.now(timezone.utc).isoformat(),
            "operator_action_required": True,
            "platform_login_performed": False,
            "editor_write_performed": False,
            "publication_performed": False,
        }
        return {
            "artifacts": {"manual_handoff_package": package},
            "evidence": [
                {
                    "source_artifact_id": artifact_id,
                    "source_content_hash": content_hash,
                    "target_platforms": list(target_platforms),
                    "source": "manual_handoff_executor",
                }
            ],
        }
