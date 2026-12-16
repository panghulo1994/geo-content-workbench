from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any

from tax_agents.media_assets import build_delivery_contract, validate_media_assets
from tax_agents.platform_plan import (
    delivery_contract_from_plan,
    fill_platforms_from_plan,
)
from tax_agents.platform_content_contract import (
    PLATFORM_CONTENT_POLICY_DIGEST,
    PLATFORM_CONTENT_POLICY_VERSION,
    analyze_platform_version,
    blocking_violations,
    build_delivery_platform_version,
)
from tax_agents.brand_anchor import resolve_platform_identity
from tax_agents.supervision import StageSupervisor


_AUTO_APPROVAL_OUTPUTS = {
    "topic_gate": "approved_topic",
    "fact_gate": "approved_fact_pack",
    "outline_gate": "approved_outline",
    "draft_gate": "approved_draft",
    "prefill_gate": "approved_delivery_package",
}


class AutoApprovalError(ValueError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "AUTO_APPROVAL_INVALID",
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.idempotent = True


class AutoApprovalExecutor:
    def __init__(self, asset_root: Path) -> None:
        self._asset_root = Path(asset_root).resolve()

    def __call__(self, context: dict[str, Any]) -> dict[str, Any]:
        stage = context.get("stage")
        stage_id = getattr(stage, "id", None)
        output = _AUTO_APPROVAL_OUTPUTS.get(stage_id)
        if output is None:
            raise AutoApprovalError(f"不支持的自动确认阶段：{stage_id}")
        if tuple(getattr(stage, "produces", ())) != (output,):
            raise ValueError(f"自动确认阶段 {stage_id} 输出契约无效")
        try:
            if stage_id == "topic_gate":
                return self._approve_topic(stage, context)
            if stage_id == "fact_gate":
                return self._approve_facts(stage, context)
            if stage_id == "outline_gate":
                return self._approve_outline(stage, context)
            if stage_id == "draft_gate":
                return self._approve_draft(stage, context)
            return self._approve_prefill(stage, context)
        except AutoApprovalError as exc:
            return self._blocked_result(stage_id, output, exc)

    @staticmethod
    def _blocked_result(
        stage_id: str,
        output: str,
        error: AutoApprovalError,
    ) -> dict[str, Any]:
        auto_approval = {
            "stage_id": stage_id,
            "code": error.code,
            "status": "blocked",
        }
        return {
            "artifacts": {
                output: {
                    "status": "blocked",
                    "reason": str(error),
                    "auto_approval": auto_approval,
                }
            },
            "evidence": ({"auto_approval": auto_approval},),
        }

    def _approve_topic(self, stage: Any, context: Mapping[str, Any]) -> dict[str, Any]:
        produces = getattr(stage, "produces", ())
        if tuple(produces) != ("approved_topic",):
            raise AutoApprovalError("选题自动确认输出契约无效")
        inputs = context.get("inputs")
        if not isinstance(inputs, Mapping):
            raise AutoApprovalError("选题自动确认输入无效")
        topic_brief = inputs.get("topic_brief")
        if not isinstance(topic_brief, Mapping):
            raise AutoApprovalError("缺少 topic_brief")
        content = topic_brief.get("content")
        if not isinstance(content, Mapping):
            raise AutoApprovalError("topic_brief 内容无效")
        candidate, group = self._first_long_form_candidate(content)
        artifact_id = topic_brief.get("artifact_id")
        if not isinstance(artifact_id, str) or not artifact_id.strip():
            raise AutoApprovalError("topic_brief 缺少 artifact_id")
        result = {
            "selected_topic_id": candidate["id"],
            "selected_topic": deepcopy(candidate),
            "candidate_group": group,
            "source_topic_brief_artifact_id": artifact_id,
            "auto_approval": {
                "stage_id": "topic_gate",
                "selection_strategy": "first_candidate",
            },
        }
        return {
            "artifacts": {"approved_topic": result},
            "evidence": ({"auto_approval": result["auto_approval"]},),
        }

    @staticmethod
    def _approve_facts(stage: Any, context: Mapping[str, Any]) -> dict[str, Any]:
        produces = getattr(stage, "produces", ())
        if tuple(produces) != ("approved_fact_pack",):
            raise AutoApprovalError("事实自动确认输出契约无效")
        inputs = context.get("inputs")
        if not isinstance(inputs, Mapping):
            raise AutoApprovalError("事实自动确认输入无效")
        fact_pack = inputs.get("fact_pack")
        flags = inputs.get("high_risk_flags")
        if not isinstance(fact_pack, Mapping) or not isinstance(flags, Mapping):
            raise AutoApprovalError("缺少事实核查产物")
        fact_content = fact_pack.get("content")
        if fact_content is None:
            raise AutoApprovalError("缺少事实核查产物内容")
        if not isinstance(fact_content, (Mapping, list, tuple)):
            raise AutoApprovalError("事实核查产物内容类型无效")
        if not fact_content:
            raise AutoApprovalError("事实核查产物内容为空")
        if isinstance(fact_content, Mapping):
            if AutoApprovalExecutor._content_is_blocked(fact_content):
                raise AutoApprovalError("事实核查产物处于阻断状态", retryable=True)
        elif isinstance(fact_content, (list, tuple)):
            for item in fact_content:
                if isinstance(item, Mapping) and AutoApprovalExecutor._content_is_blocked(item):
                    raise AutoApprovalError("事实核查产物包含阻断项", retryable=True)

        flags_content = flags.get("content")
        if flags_content is not None:
            if not isinstance(flags_content, (Mapping, list, tuple)):
                raise AutoApprovalError("高风险标记内容类型无效")
            if isinstance(flags_content, Mapping):
                if AutoApprovalExecutor._content_is_blocked(flags_content):
                    raise AutoApprovalError("高风险标记处于阻断状态", retryable=True)
            elif isinstance(flags_content, (list, tuple)):
                for item in flags_content:
                    if isinstance(item, Mapping) and AutoApprovalExecutor._content_is_blocked(item):
                        raise AutoApprovalError("高风险标记包含阻断项", retryable=True)

        approved = {
            "status": "auto_approved",
            "artifacts": {
                "fact_pack": deepcopy(fact_content),
                "high_risk_flags": deepcopy(flags_content if flags_content is not None else {}),
            },
            "auto_approval": {
                "stage_id": "fact_gate",
                "review_at": "manual_publish_gate",
            },
        }
        return {
            "artifacts": {"approved_fact_pack": approved},
            "evidence": ({"auto_approval": approved["auto_approval"]},),
        }

    @staticmethod
    def _approve_outline(stage: Any, context: Mapping[str, Any]) -> dict[str, Any]:
        produces = getattr(stage, "produces", ())
        if tuple(produces) != ("approved_outline",):
            raise AutoApprovalError("大纲自动确认输出契约无效")
        inputs = context.get("inputs")
        if not isinstance(inputs, Mapping):
            raise AutoApprovalError("大纲自动确认输入无效")
        outline = inputs.get("outline")
        if not isinstance(outline, Mapping) or not isinstance(
            outline.get("content"), Mapping
        ):
            raise AutoApprovalError("缺少可自动确认的大纲")
        if not outline["content"] or AutoApprovalExecutor._content_is_blocked(outline["content"]):
            raise AutoApprovalError("大纲仍处于阻断状态或为空", retryable=True)
        approved = deepcopy(dict(outline["content"]))
        approved["status"] = "auto_approved"
        approved["auto_approval"] = {"stage_id": "outline_gate"}
        return {
            "artifacts": {"approved_outline": approved},
            "evidence": ({"auto_approval": approved["auto_approval"]},),
        }

    @staticmethod
    def _approve_draft(stage: Any, context: Mapping[str, Any]) -> dict[str, Any]:
        produces = getattr(stage, "produces", ())
        if tuple(produces) != ("approved_draft",):
            raise AutoApprovalError("初稿自动确认输出契约无效")
        inputs = context.get("inputs")
        if not isinstance(inputs, Mapping):
            raise AutoApprovalError("初稿自动确认输入无效")
        draft_copy = inputs.get("draft_copy")
        if not isinstance(draft_copy, Mapping) or not isinstance(
            draft_copy.get("content"), Mapping
        ):
            raise AutoApprovalError("缺少可自动确认的初稿")
        if not draft_copy["content"] or AutoApprovalExecutor._content_is_blocked(draft_copy["content"]):
            raise AutoApprovalError("初稿仍处于阻断状态或为空", retryable=True)
        approved = deepcopy(dict(draft_copy["content"]))
        approved["status"] = "approved"
        approved["auto_approval"] = {"stage_id": "draft_gate"}
        return {
            "artifacts": {"approved_draft": approved},
            "evidence": ({"auto_approval": approved["auto_approval"]},),
        }

    def _approve_prefill(
        self, stage: Any, context: Mapping[str, Any]
    ) -> dict[str, Any]:
        produces = getattr(stage, "produces", ())
        if tuple(produces) != ("approved_delivery_package",):
            raise AutoApprovalError("填充前自动检查输出契约无效")
        task = context.get("task")
        inputs = context.get("inputs")
        if not isinstance(task, Mapping) or not isinstance(inputs, Mapping):
            raise AutoApprovalError("填充前自动检查输入无效")
        required = {
            name: inputs.get(name)
            for name in (
                "reviewed_copy",
                "reviewed_media_package",
                "platform_copy",
                "media_package",
            )
        }
        missing = [name for name, artifact in required.items() if not isinstance(artifact, Mapping)]
        if missing:
            raise AutoApprovalError(
                f"填充前缺少产物：{', '.join(missing)}",
                code="PREFILL_NOT_READY",
                retryable=True,
            )
        coverage_inputs = dict(inputs)
        # A persisted review's scope comes from its own provenance, not the
        # currently active repair feedback (which may describe media work).
        coverage_inputs["_enrichment_review_scope"] = inputs.get("_enrichment_review_scope")
        contents = {name: artifact.get("content") for name, artifact in required.items()}
        blocked = [
            name
            for name, content in contents.items()
            if self._content_is_blocked(content)
            or (
                name == "reviewed_copy"
                and isinstance(content, Mapping)
                and (
                    StageSupervisor.quality_review_requires_rework("copy_review", content)
                    or StageSupervisor.copy_review_coverage_missing(coverage_inputs, content)
                )
            )
        ]
        if blocked:
            raise AutoApprovalError(
                f"以下产物仍处于阻断状态：{', '.join(blocked)}",
                code="PREFILL_NOT_READY",
                retryable=True,
            )
        platform_copy = contents["platform_copy"]
        media_package = contents["media_package"]
        reviewed_media = contents["reviewed_media_package"]
        if not isinstance(platform_copy, Mapping):
            raise AutoApprovalError("平台文案产物不可用", code="PREFILL_NOT_READY")
        if not isinstance(media_package, Mapping):
            raise AutoApprovalError("媒体素材产物不可用", code="PREFILL_NOT_READY")
        if not isinstance(reviewed_media, Mapping):
            raise AutoApprovalError("媒体技术复核产物不可用", code="PREFILL_NOT_READY")
        platform_versions = platform_copy.get("platform_versions")
        if not isinstance(platform_versions, Mapping):
            raise AutoApprovalError("平台文案缺少逐平台版本", code="PREFILL_NOT_READY")
        target_platforms = task.get("target_platforms")
        if isinstance(target_platforms, (str, bytes)) or not isinstance(target_platforms, list):
            raise AutoApprovalError("任务平台范围无效", code="PREFILL_NOT_READY")
        platform_plan_artifact = inputs.get("platform_plan")
        platform_plan = (
            platform_plan_artifact.get("content")
            if isinstance(platform_plan_artifact, Mapping)
            and isinstance(platform_plan_artifact.get("content"), Mapping)
            else None
        )
        fill_platforms = (
            fill_platforms_from_plan(platform_plan)
            if isinstance(platform_plan, Mapping)
            else [
                platform for platform in target_platforms if platform != "xiaohongshu"
            ]
        )
        missing_platforms = [
            platform for platform in fill_platforms if platform not in platform_versions
        ]
        if missing_platforms:
            raise AutoApprovalError(
                f"缺少平台文案：{', '.join(missing_platforms)}",
                code="PREFILL_NOT_READY",
                retryable=True,
            )
        # 自动批准与人工批准共用同一发布内容合同；先补齐首评，再做长度门禁。
        from tax_agents.orchestrator import Orchestrator, ScopedReworkError

        rework_feedback = context.get("rework_feedback")
        scoped_repair_platforms = (
            {
                platform
                for platform in rework_feedback.get("repair_platforms", [])
                if isinstance(platform, str)
            }
            if isinstance(rework_feedback, Mapping)
            and rework_feedback.get("scope") == "platform_copy_repair"
            and rework_feedback.get("source") == "scoped_platform_repair"
            else set()
        )
        # 媒体返修只换目标平台媒体，任何平台文案都不得被补齐动作改写；
        # 首评兜底同样属于文案变更，必须整体停用。
        frozen_platform_copy = (
            isinstance(rework_feedback, Mapping)
            and rework_feedback.get("scope") == "media_repair"
            and rework_feedback.get("source") == "scoped_media_repair"
        )
        platform_versions = {
            platform: (
                Orchestrator._ensure_first_comment(platform, version)
                if not frozen_platform_copy
                and (
                    not scoped_repair_platforms
                    or platform in scoped_repair_platforms
                )
                else deepcopy(version)
            )
            for platform, version in platform_versions.items()
        }
        try:
            grandfather_audit = Orchestrator.validated_grandfather_audit(
                task,
                platform_versions,
                platform_plan,
                rework_feedback if isinstance(rework_feedback, Mapping) else None,
                inputs.get("scoped_filled_draft")
                if isinstance(inputs.get("scoped_filled_draft"), Mapping)
                else None,
            )
        except ScopedReworkError as exc:
            raise AutoApprovalError(str(exc), code=exc.code) from exc
        readback_only_platforms = {
            platform
            for platform in (
                grandfather_audit.get("preserve_platforms", [])
                if isinstance(grandfather_audit, Mapping)
                else []
            )
            if isinstance(platform, str)
        }
        approved_topic = inputs.get("approved_topic")
        if approved_topic is None and isinstance(context, Mapping):
            store = context.get("store")
            task_id = task.get("task_id")
            if store is not None and hasattr(store, "get_active_artifact") and isinstance(task_id, str):
                try:
                    approved_topic = store.get_active_artifact(task_id, "approved_topic")
                except Exception:
                    approved_topic = None
        approved_fact_pack = inputs.get("approved_fact_pack")
        if approved_fact_pack is None and isinstance(context, Mapping):
            store = context.get("store")
            task_id = task.get("task_id")
            if store is not None and hasattr(store, "get_active_artifact") and isinstance(task_id, str):
                try:
                    approved_fact_pack = store.get_active_artifact(task_id, "approved_fact_pack")
                except Exception:
                    approved_fact_pack = None
        platform_reports: list[dict[str, Any]] = []
        delivery_platform_versions: dict[str, dict[str, Any]] = {}
        try:
            for platform in fill_platforms:
                version = platform_versions.get(platform)
                if not isinstance(version, Mapping):
                    raise ValueError(f"{platform} 平台版本必须是对象")
                identity = resolve_platform_identity(
                    approved_topic,
                    platform=platform,
                    profile_id=task.get("profile_id", "general"),
                    approved_fact_pack=approved_fact_pack,
                )
                report = analyze_platform_version(
                    platform,
                    version,
                    platform_plan,
                    identity=identity,
                 profile_id=task.get("profile_id", "general"))
                platform_reports.append(report)
                delivery_platform_versions[platform] = deepcopy(
                    build_delivery_platform_version(version, report)
                )
        except (TypeError, ValueError) as exc:
            raise AutoApprovalError(
                f"平台内容合同无法分析：{exc}",
                code="PLATFORM_CONTENT_CONTRACT_INVALID",
            ) from exc
        # 口播预算等新阈值只约束本轮参与填充/返修的平台；preserve 平台走
        # readback-only，不因新阈值回溯退审（2026-10-21 f09f237e：90 秒目标
        # 只约束新产出，存量已渲染视频不重新卡门）。
        violations = [
            violation
            for report in platform_reports
            if report["platform"] not in readback_only_platforms
            for violation in blocking_violations(report["violations"])
        ]
        if violations:
            violation = violations[0]
            limit_part = f", limit={violation['limit']}" if "limit" in violation else ""
            raise AutoApprovalError(
                "平台内容合同未通过："
                f"platform={violation['platform']}, "
                f"field={violation['field']}, "
                f"actual={violation['actual']}"
                f"{limit_part}；"
                f"code={violation['code']}；共{len(violations)}项",
                code="PLATFORM_CONTENT_CONTRACT_INVALID",
            )
        media_assets = media_package.get("assets", [])
        delivery_contract = media_package.get("delivery_contract")
        if not isinstance(media_assets, list) or not isinstance(delivery_contract, Mapping):
            raise AutoApprovalError("媒体交付清单不可用", code="PREFILL_NOT_READY")
        if isinstance(platform_plan, Mapping):
            expected_contract = delivery_contract_from_plan(platform_plan)
        else:
            content_type = task.get("content_type")
            if not isinstance(content_type, str) or not content_type.strip():
                raise AutoApprovalError("任务内容类型无效", code="PREFILL_NOT_READY")
            expected_contract = build_delivery_contract(
                content_type=content_type,
                target_platforms=target_platforms,
            )
        normalized_contract = {
            str(platform): tuple(kinds)
            for platform, kinds in delivery_contract.items()
            if isinstance(platform, str)
            and isinstance(kinds, Sequence)
            and not isinstance(kinds, (str, bytes))
        }
        if normalized_contract != expected_contract:
            raise AutoApprovalError(
                "媒体交付契约与任务平台不一致", code="PREFILL_NOT_READY"
            )
        technical_checks = reviewed_media.get("technical_checks")
        if not isinstance(technical_checks, Mapping) or technical_checks.get("passed") is not True:
            raise AutoApprovalError("媒体技术复核未通过", code="PREFILL_NOT_READY")
        asset_checks = validate_media_assets(
            expected_contract,
            [asset for asset in media_assets if isinstance(asset, Mapping)],
            asset_root=self._asset_root,
        )
        if not asset_checks["passed"]:
            details = "；".join(
                f"{item['platform']} {item['kind']} {item['code']}"
                for item in asset_checks["failures"]
            )
            raise AutoApprovalError(
                f"媒体素材未满足交付要求：{details}",
                code="PREFILL_NOT_READY",
                retryable=True,
            )
        reviewed_copy = required["reviewed_copy"]
        reviewed_media_artifact = required["reviewed_media_package"]
        package = {
            "status": "approved",
            "target_platforms": fill_platforms,
            "platform_versions": delivery_platform_versions,
            "policy_version": PLATFORM_CONTENT_POLICY_VERSION,
            "policy_digest": PLATFORM_CONTENT_POLICY_DIGEST,
            "media_assets": deepcopy(media_assets),
            **(
                {"platform_plan": deepcopy(dict(platform_plan))}
                if isinstance(platform_plan, Mapping)
                else {}
            ),
            "reviews": {
                "copy_artifact_id": reviewed_copy["artifact_id"],
                "media_artifact_id": reviewed_media_artifact["artifact_id"],
            },
            "auto_approval": {"stage_id": "prefill_gate"},
            **(
                {"grandfather_audit": deepcopy(dict(grandfather_audit))}
                if isinstance(grandfather_audit, Mapping)
                else {}
            ),
        }
        return {
            "artifacts": {"approved_delivery_package": package},
            "evidence": ({"auto_approval": package["auto_approval"]},),
        }

    @staticmethod
    def _content_is_blocked(content: Any) -> bool:
        if not isinstance(content, Mapping):
            return False
        if not content:
            return True
        status = content.get("status")
        # 前缀匹配，拦截如 blocked_pending_required_inputs, needs_input, waiting_input 等
        if isinstance(status, str) and status.strip().casefold().startswith(
            ("blocked", "failed", "needs_revision", "needs_input", "waiting_input")
        ):
            return True
        return False

    @staticmethod
    def _candidate_id(candidate: dict[str, Any]) -> str | None:
        """兼容模型输出 'id' 或 'candidate_id' 两种字段名。"""
        for key in ("id", "candidate_id"):
            val = candidate.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        return None

    @staticmethod
    def _first_long_form_candidate(
        topic_brief: Mapping[str, Any],
    ) -> tuple[dict[str, Any], str]:
        # 顶层 key 查找
        for group, keys in (
            (
                "long_form_candidates",
                (
                    "long_form_candidates",
                    "long_form_topic_candidates",
                    "longform_topic_candidates",
                    "longform_candidates",
                    "long_article_candidates",
                ),
            ),
            ("topic_candidates", ("topic_candidates",)),
        ):
            for key in keys:
                candidates = topic_brief.get(key)
                if not isinstance(candidates, list):
                    continue
                for candidate in candidates:
                    cid = AutoApprovalExecutor._candidate_id(candidate) if isinstance(candidate, dict) else None
                    if cid is not None:
                        picked = deepcopy(candidate)
                        picked.setdefault("id", cid)
                        return picked, group
        # 兼容嵌套结构：candidates.long_form / candidates.long_form_candidates
        nested = topic_brief.get("candidates")
        if isinstance(nested, Mapping):
            for group, keys in (
                (
                    "long_form_candidates",
                    (
                        "long_form",
                        "long_form_candidates",
                        "longform",
                        "longform_candidates",
                        "long_article",
                    ),
                ),
                ("topic_candidates", ("topic_candidates",)),
            ):
                for key in keys:
                    candidates = nested.get(key)
                    if not isinstance(candidates, list):
                        continue
                    for candidate in candidates:
                        cid = AutoApprovalExecutor._candidate_id(candidate) if isinstance(candidate, dict) else None
                        if cid is not None:
                            picked = deepcopy(candidate)
                            picked.setdefault("id", cid)
                            return picked, group
        raise AutoApprovalError("未找到可自动选择的长文选题")


def build_auto_approval_executors(asset_root: Path) -> dict[str, Any]:
    executor = AutoApprovalExecutor(asset_root)
    return {
        "topic_gate": executor,
        "fact_gate": executor,
        "outline_gate": executor,
        "draft_gate": executor,
        "prefill_gate": executor,
    }


__all__ = [
    "AutoApprovalError",
    "AutoApprovalExecutor",
    "build_auto_approval_executors",
]
