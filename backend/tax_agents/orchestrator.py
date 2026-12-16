from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from hashlib import sha256
import json
import logging
import os
import re
from threading import Event, Thread
from typing import Any

from tax_agents.model_gateway import ModelGatewayError
from tax_agents.dialogue_contract import DIALOGUE_VERSION
from tax_agents.fill_skip import (
    current_platform_fill_skips,
    is_current_human_publish_skip,
)
from tax_agents.brand_anchor import resolve_platform_identity
from tax_agents.author_identity import load_author_profile
from tax_agents.platform_content_contract import (
    ANCHOR_VIOLATION_CODES,
    LENGTH_VIOLATION_CODES,
    OBSERVATION_ONLY_CODES,
    analyze_platform_version,
    enforce_platform_length,
    normalize_platform_version_tags,
    platform_content_hash,
    platform_fill_payload_hash,
)
from tax_agents.state_store import StateStore
from tax_agents.publication_history import annotate_topic_brief
from tax_agents.supervision import (
    StageSupervisor,
    _VISIBLE_POLICY_FIELDS,
    _draft_has_body,
    draft_review_slots,
    normalize_draft_content,
    reviewed_copy_scope,
)
from tax_agents.topic_fallback import (
    ensure_document_topic_outputs,
    has_reference_document,
    has_topic_candidates,
)
from tax_agents.workflow_runtime import StageRuntime, WorkflowRuntime, load_workflow_runtime
from tax_agents.profile_copy import load_profile



Executor = Callable[[dict[str, Any]], dict[str, Any]]
logger = logging.getLogger(__name__)

# 单个平台在检查点内允许的定向补写次数。
# 目的：篇幅违规在本平台当场修掉，不要等五个平台全跑完再被 supervisor 整段判废。
MAX_PLATFORM_INLINE_LENGTH_REPAIRS = 1

# 平台适配的模型调用并发度。逐平台之间没有真实依赖，串行只是历史实现，
# 五个平台串起来要两分钟。这里只并发「调模型」这一步，
# 检查点落盘、事件写入、篇幅收口仍然按目标平台顺序串行执行，语义与幂等不变。
DEFAULT_PLATFORM_ADAPTATION_CONCURRENCY = 5
MAX_PLATFORM_ADAPTATION_CONCURRENCY = 8

# grounding 类检查里带 platform 字段、可直接定位到平台适配返工的 code。
# COPY_FIRST_COMMENT_QUALIFIER_MISSING 是确定性检查：它一次点出全部同类平台，
# 所以这些 code 的平台集合就是「本轮必须重写的平台」，不再逐轮只修一个。
_GROUNDING_PLATFORM_SCOPED_CODES = frozenset(
    {
        "COPY_GROUNDING_UNSUPPORTED",
        "COPY_FIRST_COMMENT_QUALIFIER_MISSING",
    }
)


def platform_adaptation_concurrency() -> int:
    """读取平台适配并发度；设为 1 即回到完全串行。"""

    raw = os.environ.get("TAX_AGENTS_PLATFORM_ADAPTATION_CONCURRENCY")
    if raw is None or not str(raw).strip():
        return DEFAULT_PLATFORM_ADAPTATION_CONCURRENCY
    try:
        value = int(str(raw).strip())
    except ValueError:
        logger.warning(
            "TAX_AGENTS_PLATFORM_ADAPTATION_CONCURRENCY=%r 不是整数，回退默认值", raw
        )
        return DEFAULT_PLATFORM_ADAPTATION_CONCURRENCY
    if value < 1:
        return 1
    return min(value, MAX_PLATFORM_ADAPTATION_CONCURRENCY)


class TopicCandidatesUnavailable(ValueError):
    """阻止没有可选题的 topic_research 误开人工门禁。"""

    code = "TOPIC_CANDIDATES_UNAVAILABLE"
    retryable = True
    idempotent = True


class ScopedReworkError(ValueError):
    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code



class WorkflowConfigurationError(ValueError):
    """非标准工作流快照缺少必须的门禁或阶段，无法安全调度。"""

    def __init__(self, message: str, *, code: str = "WORKFLOW_PREFILL_GATE_MISSING") -> None:
        super().__init__(message)
        self.code = code

# (scope, source) 组合即可批准包携带 grandfather 审计的定向返修种类。
# platform_copy_repair 只冻结保留平台文案；media_repair 冻结全部平台文案，
# 只允许目标平台的媒体变化。
_SCOPED_GRANDFATHER_SCOPES = frozenset(
    {
        ("platform_copy_repair", "scoped_platform_repair"),
        ("media_repair", "scoped_media_repair"),
    }
)


class Orchestrator:
    def __init__(
        self,
        state_store: StateStore,
        executors: dict[str, Executor],
        *,
        lease_owner: str = "orchestrator",
        publication_history_provider: Callable[[], dict[str, Any]] | None = None,
        data_review_enricher: Callable[[dict, dict], dict] | None = None,
        recent_growth_provider: Callable[..., list[dict]] | None = None,
        stage_execution_epochs: Mapping[str, int] | None = None,
        supervisor: StageSupervisor | None = None,
        stage_lease_seconds: int = 60,
        stage_lease_heartbeat_seconds: float = 15.0,
    ) -> None:
        if not isinstance(state_store, StateStore):
            raise ValueError("state_store 必须是 StateStore")
        if not isinstance(executors, dict):
            raise ValueError("executors 必须是对象")
        if publication_history_provider is not None and not callable(
            publication_history_provider
        ):
            raise ValueError("publication_history_provider 必须可调用")
        if stage_execution_epochs is not None and not isinstance(
            stage_execution_epochs, Mapping
        ):
            raise ValueError("stage_execution_epochs 必须是对象")
        if data_review_enricher is not None and not callable(data_review_enricher):
            raise ValueError("data_review_enricher 必须可调用")
        if recent_growth_provider is not None and not callable(recent_growth_provider):
            raise ValueError("recent_growth_provider 必须可调用")
        if supervisor is not None and not isinstance(supervisor, StageSupervisor):
            raise ValueError("supervisor 必须是 StageSupervisor")
        if isinstance(stage_lease_seconds, bool) or stage_lease_seconds < 1:
            raise ValueError("stage_lease_seconds 必须是正整数")
        if (
            isinstance(stage_lease_heartbeat_seconds, bool)
            or stage_lease_heartbeat_seconds <= 0
            or stage_lease_heartbeat_seconds >= stage_lease_seconds
        ):
            raise ValueError("阶段租约续期必须小于租约时长")
        normalized_epochs: dict[str, int] = {}
        for stage_id, epoch in (stage_execution_epochs or {}).items():
            if not isinstance(stage_id, str) or not stage_id.strip():
                raise ValueError("stage_execution_epochs 的阶段必须是非空字符串")
            if isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 1:
                raise ValueError("stage_execution_epochs 的轮次必须是正整数")
            normalized_epochs[stage_id.strip()] = epoch
        self._store = state_store
        self._executors = dict(executors)
        self._lease_owner = lease_owner
        self._publication_history_provider = publication_history_provider
        self._data_review_enricher = data_review_enricher
        self._recent_growth_provider = recent_growth_provider
        self._stage_execution_epochs = normalized_epochs
        self._supervisor = supervisor or StageSupervisor()
        self._stage_lease_seconds = stage_lease_seconds
        self._stage_lease_heartbeat_seconds = stage_lease_heartbeat_seconds

    def step(self, task_id: str) -> dict[str, Any]:
        task = self._store.get_task(task_id)
        runtime = load_workflow_runtime(task["workflow_snapshot"])
        stage = runtime.stages_by_id[task["current_stage"]]
        try:
            self._restore_grounding_rework_plan(task, runtime)
        except WorkflowConfigurationError as exc:
            self._store.record_error(
                task_id,
                category="workflow_configuration",
                code=exc.code,
                severity="high",
                stage_id=stage.id,
                agent_id="orchestrator",
                message=str(exc),
                retryable=False,
                idempotent=True,
            )
            updated_task = self._store.update_task(
                task["task_id"],
                expected_revision=task["revision"],
                status="blocked",
                current_stage=stage.id,
            )
            return {
                "status": "blocked",
                "task_id": task_id,
                "stage_id": stage.id,
                "reason_code": exc.code,
                "message": str(exc),
                "task": updated_task,
            }
        logger.debug(
            "[ORCH.step] task=%s status=%s stage=%s kind=%s epochs=%s",
            task_id[:8],
            task["status"],
            stage.id,
            stage.kind,
            self._stage_execution_epochs,
        )
        inputs, missing = self._collect_inputs(task, stage)
        if missing:
            logger.debug("[ORCH.step] MISSING inputs: %s", missing)
            return self._pause_for_missing_input(task, stage, missing)
        if stage.kind == "gate":
            return self._open_gate(task, stage, inputs)
        if stage.kind == "terminal":
            return self._complete_terminal(task, stage)
        if not stage.calls_executor:
            raise ValueError(f"阶段 {stage.id} 不支持执行器调度")
        logger.debug("[ORCH.step] -> _execute_stage for %s", stage.id)
        return self._execute_stage(task, runtime, stage, inputs)

    def _restore_grounding_rework_plan(self, task, runtime):
        """Persist downstream epochs without resetting the reviewer's retry budget."""
        task_id = task["task_id"]
        artifact = self._store.get_active_artifact(task_id, "grounding_rework_execution_plan")
        plan = artifact.get("content") if isinstance(artifact, Mapping) else None
        if not isinstance(plan, Mapping) or plan.get("task_execution_epoch") != task.get("execution_epoch"):
            plan = None
        source = self._store.get_active_artifact(task_id, "supervision_report")
        report = source.get("content") if isinstance(source, Mapping) else None
        rework_stage = report.get("rework_stage") if isinstance(report, Mapping) else None
        pending = (task.get("status") == "ready" and rework_stage in {"draft", "platform_adaptation"}
                   and task.get("current_stage") == rework_stage
                   and isinstance(report, Mapping) and report.get("stage_id") == "copy_review"
                   and report.get("task_execution_epoch") == task.get("execution_epoch")
                   and report.get("outcome") == "auto_rework"
                   and report.get("reason_code") == "COPY_GROUNDING_REVIEW_FAILED")
        if pending and (plan is None or plan.get("source_report_id") != source["artifact_id"]):
            order = list(runtime.stage_order)
            if "prefill_gate" not in order or rework_stage not in order:
                raise WorkflowConfigurationError(
                    f"工作流快照缺少必要阶段（rework_stage={rework_stage!r}, prefill_gate in order={'prefill_gate' in order}），无法安全构建 grounding 返工计划",
                    code="WORKFLOW_PREFILL_GATE_MISSING",
                )
            rework_idx = order.index(rework_stage)
            gate_idx = order.index("prefill_gate")
            if rework_idx > gate_idx:
                raise WorkflowConfigurationError(
                    f"工作流阶段顺序异常：rework_stage={rework_stage!r} 位于 prefill_gate 之后",
                    code="WORKFLOW_PREFILL_GATE_MISSING",
                )
            affected = order[rework_idx:gate_idx + 1]
            old_draft = self._store.get_active_artifact(task_id, "approved_draft")
            old_platform_copy = self._store.get_active_artifact(task_id, "platform_copy")
            constraints = (old_draft.get("content", {}).get("_draft_rework_constraints", {})
                           if isinstance(old_draft, Mapping) else {})
            plan = {
                "task_execution_epoch": task.get("execution_epoch"),
                "source_report_id": source["artifact_id"], "phase": "pending",
                "affected_stages": affected,
                "stage_execution_epochs": {
                    name: report["execution_epoch"] if name == "copy_review"
                    else self._store.next_stage_execution_epoch(task_id, name)
                    for name in affected
                },
                "draft_constraints": deepcopy(constraints),
                "rework_stage": rework_stage,
                "previous_approved_draft_artifact_id": old_draft["artifact_id"] if isinstance(old_draft, Mapping) else None,
                "previous_platform_copy_artifact_id": old_platform_copy["artifact_id"] if isinstance(old_platform_copy, Mapping) else None,
            }
            self._store.save_artifact(task_id, "grounding_rework_execution_plan", content=plan,
                producer_stage="copy_review", producer_agent="supervisor", parent_ids=[source["artifact_id"]])
        if plan is None:
            return
        if plan.get("phase") == "pending":
            for name in plan["affected_stages"]:
                if name == "copy_review":
                    continue  # Keep the failed review available as repair evidence.
                for output in runtime.stages_by_id[name].produces:
                    old = self._store.get_active_artifact(task_id, output)
                    if old is not None:
                        self._store.set_artifact_status(old["artifact_id"], "stale")
            for gate in self._store.list_gate_instances(task_id, "open"):
                if gate["stage_id"] in plan["affected_stages"]:
                    self._store.cancel_gate_instance(gate["gate_instance_id"])
            plan = dict(plan, phase="ready")
            self._store.save_artifact(task_id, "grounding_rework_execution_plan", content=plan,
                producer_stage="copy_review", producer_agent="supervisor", parent_ids=[plan["source_report_id"]])
        for name, epoch in plan["stage_execution_epochs"].items():
            self._stage_execution_epochs[name] = max(epoch, self._stage_execution_epochs.get(name, epoch))

    def run_until_pause(self, task_id: str, *, max_steps: int = 100) -> dict[str, Any]:
        if isinstance(max_steps, bool) or not isinstance(max_steps, int) or max_steps < 1:
            raise ValueError("max_steps 必须是正整数")
        result: dict[str, Any] | None = None
        for _ in range(max_steps):
            result = self.step(task_id)
            if result["status"] != "advanced":
                return result
        if result is None:  # pragma: no cover - max_steps 已在入口校验为正整数
            raise RuntimeError("总控未执行任何阶段")
        # A terminal stage only settles task state; it must not need another
        # client request when the last budgeted executor advanced into it.
        # Use step() so terminal input requirements and topic selection semantics
        # remain identical to an ordinary terminal invocation.
        task = self._store.get_task(task_id)
        runtime = load_workflow_runtime(task["workflow_snapshot"])
        if runtime.stages_by_id[task["current_stage"]].kind == "terminal":
            return self.step(task_id)
        return result

    def _collect_inputs(
        self, task: dict[str, Any], stage: StageRuntime
    ) -> tuple[dict[str, dict[str, Any]], list[str]]:
        # 选题任务只产出候选清单，不进入发布后的数据复盘。
        if (
            task.get("content_type") == "topic_analysis"
            and stage.id == "complete"
            and stage.kind == "terminal"
        ):
            return {}, []

        task_id = task["task_id"]
        inputs: dict[str, dict[str, Any]] = {}
        missing: list[str] = []
        allow_published_locked = stage.id in {
            "first_comment_gate",
            "first_comment_fill",
            "first_comment_publish_gate",
            "self_review_gate",
            "data_review",
        }
        # 用户确认已手动发布并跳过填充时，fill_verification / filled_draft
        # 不会被产出；在 manual_publish_gate 和后续阶段不应视为缺失。
        _fill_skip_exempt = frozenset(("filled_draft", "fill_verification"))
        _fill_skip_stages = frozenset((
            "manual_publish_gate",
            "first_comment_gate",
            "first_comment_fill",
            "first_comment_publish_gate",
            "data_review",
        ))
        approved_for_skip = self._store.get_active_artifact(
            task_id, "approved_delivery_package"
        )
        if approved_for_skip is None and allow_published_locked:
            approved_for_skip = self._latest_usable_artifact(
                task_id, "approved_delivery_package"
            )
        skip_confirmation = (
            self._store.get_active_artifact(
                task_id, "human_publish_skip_confirmation"
            )
            or self._latest_usable_artifact(
                task_id, "human_publish_skip_confirmation"
            )
        )
        skipped_fill = (
            stage.id in _fill_skip_stages
            and is_current_human_publish_skip(
                task=task,
                approved=approved_for_skip,
                confirmation=skip_confirmation,
            )
        )
        for artifact_type in stage.requires:
            artifact = self._store.get_active_artifact(task_id, artifact_type)
            if artifact is None and allow_published_locked:
                artifact = self._latest_usable_artifact(task_id, artifact_type)
            if artifact is None:
                if skipped_fill and artifact_type in _fill_skip_exempt:
                    continue
                missing.append(artifact_type)
            else:
                inputs[artifact_type] = artifact
        if stage.id in {"draft", "platform_adaptation", "copy_review"}:
            narrative_evidence = {"user_request": task.get("user_request", "")}
            reference = self._store.get_active_artifact(task_id, "reference_document")
            if isinstance(reference, dict):
                narrative_evidence["reference_document"] = deepcopy(reference.get("content"))
                narrative_evidence["reference_document_artifact_id"] = reference["artifact_id"]
            inputs["_enrichment_narrative_evidence"] = narrative_evidence
        if stage.id == "fact_check":
            for artifact_type in ("task_brief", "topic_brief", "reference_document"):
                artifact = self._store.get_active_artifact(task_id, artifact_type)
                if artifact is not None:
                    inputs[artifact_type] = artifact
        if stage.id == "draft":
            plan_artifact = self._store.get_active_artifact(task_id, "grounding_rework_execution_plan")
            plan = plan_artifact.get("content") if isinstance(plan_artifact, Mapping) else None
            if isinstance(plan, Mapping) and plan.get("task_execution_epoch") == task.get("execution_epoch"):
                inputs["_enrichment_draft_rework_constraints"] = deepcopy(plan.get("draft_constraints", {}))
        if stage.id == "copy_review":
            approved_draft = self._store.get_active_artifact(task_id, "approved_draft")
            if approved_draft is not None:
                inputs["approved_draft"] = approved_draft
        if stage.id == "prefill_gate":
            # Coverage is checked against the same upstream artifacts used by copy review.
            # These are optional enrichments, not new workflow prerequisites.
            for artifact_type in ("approved_draft", "approved_topic", "platform_plan"):
                artifact = self._store.get_active_artifact(task_id, artifact_type)
                if artifact is not None:
                    inputs["_enrichment_" + artifact_type] = artifact
            inputs["_enrichment_review_scope"] = reviewed_copy_scope(
                self._store, inputs.get("reviewed_copy"), inputs.get("platform_copy")
                or self._store.get_active_artifact(task_id, "platform_copy")
            )
        if stage.id == "media_production":
            recovery_plan = self._store.get_active_artifact(
                task_id, "media_recovery_plan"
            )
            if recovery_plan is not None:
                # A normal persisted input also binds the existing retry scope;
                # its executor validates task/epoch/source artifacts before use.
                inputs["media_recovery_plan"] = recovery_plan
                for artifact_type in (
                    "human_rework_feedback", "delivery_rework_feedback",
                    "rework_rule_snapshot", "supervision_report",
                ):
                    context_artifact = self._store.get_active_artifact(task_id, artifact_type)
                    if context_artifact is not None:
                        inputs["_media_recovery_context_" + artifact_type] = context_artifact
                # Recovery evidence is loaded anew from the store, not from the
                # authorization payload, before the executor validates it.
                from tax_agents.media_recovery_control import collect_review_context
                inputs["_enrichment_media_review_context"] = collect_review_context(self._store, task, inputs)
            approved_topic = self._store.get_active_artifact(task_id, "approved_topic")
            if approved_topic is not None:
                inputs["approved_topic"] = approved_topic
            # 已填平台的受控媒体返修：执行器只重做目标平台，其余资产从上一版
            # 媒体包原样合并（不重放填充、不改平台文案）。
            feedback_artifact = self._store.get_active_artifact(
                task_id, "human_rework_feedback"
            )
            feedback_content = (
                feedback_artifact.get("content")
                if isinstance(feedback_artifact, Mapping)
                else None
            )
            if (
                isinstance(feedback_content, Mapping)
                and feedback_content.get("scope") == "media_repair"
            ):
                previous_id = feedback_content.get(
                    "previous_media_package_artifact_id"
                )
                if isinstance(previous_id, str):
                    previous_package = self._store.get_artifact(previous_id)
                    if previous_package is not None:
                        inputs["previous_media_package"] = previous_package
        if stage.id == "platform_adaptation":
            approved_fact_pack = self._store.get_active_artifact(
                task_id, "approved_fact_pack"
            )
            if approved_fact_pack is not None:
                inputs["approved_fact_pack_context"] = approved_fact_pack
            approved_topic = self._store.get_active_artifact(task_id, "approved_topic")
            if approved_topic is not None:
                inputs["approved_topic"] = approved_topic
            previous_platform_copy = self._store.get_active_artifact(
                task_id, "platform_copy"
            )
            if previous_platform_copy is not None:
                inputs["previous_platform_copy"] = previous_platform_copy
            else:
                plan_artifact = self._store.get_active_artifact(task_id, "grounding_rework_execution_plan")
                plan = plan_artifact.get("content") if isinstance(plan_artifact, Mapping) else None
                if (isinstance(plan, Mapping) and plan.get("task_execution_epoch") == task.get("execution_epoch")
                    and plan.get("rework_stage") in {"draft", "platform_adaptation"}
                    and isinstance(plan.get("previous_platform_copy_artifact_id"), str)):
                    inputs["previous_platform_copy"] = self._store.get_artifact(plan["previous_platform_copy_artifact_id"])
        if stage.id == "topic_research":
            geo_feedback = self._store.get_active_artifact(task_id, "geo_feedback")
            if geo_feedback is not None:
                inputs["geo_feedback"] = geo_feedback
        if stage.id == "draft":
            for artifact_type in ("approved_topic", "platform_plan"):
                artifact = self._store.get_active_artifact(task_id, artifact_type)
                if artifact is not None:
                    inputs[artifact_type] = artifact
            # 初稿要写实体锚点（品牌串与 primary_keyword 同自然段），而 draft 的
            # requires 只有大纲与事实包 ⇒ 主关键词必须作为可选输入补进来，否则
            # draft.json 那两条锚点条文引用的是模型看不见的字段。
            approved_topic = self._store.get_active_artifact(task_id, "approved_topic")
            if approved_topic is not None:
                inputs["approved_topic"] = approved_topic

        # ── 上下文增强：为关键阶段注入知识库和数据系统参考资料 ──
        if stage.id in {
            "topic_research", "fact_check", "draft", "platform_adaptation", "data_review",
        } and not missing:
            try:
                from tax_agents.context_enrichment import enrich_for_stage
                if stage.id == "data_review" and self._data_review_enricher is not None:
                    extra = self._data_review_enricher(inputs, task)
                else:
                    if stage.id == "topic_research" and self._recent_growth_provider is not None:
                        extra = enrich_for_stage(stage.id, inputs, task,
                                                 recent_growth_provider=self._recent_growth_provider)
                    else:
                        enrichment_inputs = inputs
                        if stage.id == "fact_check":
                            artifact = self._store.get_active_artifact(task_id, "human_rework_feedback")
                            feedback = artifact.get("content") if isinstance(artifact, Mapping) else None
                            if (isinstance(feedback, Mapping) and feedback.get("source") == "human_rework"
                                    and feedback.get("target_stage") == stage.id
                                    and feedback.get("execution_epoch") == task.get("execution_epoch", 1)
                                    and isinstance(feedback.get("instruction"), str)):
                                enrichment_inputs = {**inputs, "_fact_rework_instruction": feedback["instruction"]}
                        extra = enrich_for_stage(stage.id, enrichment_inputs, task)
                if extra:
                    inputs.update(extra)
            except Exception:
                pass  # 增强失败不阻断创作流程

        return inputs, missing

    def _latest_usable_artifact(
        self, task_id: str, artifact_type: str
    ) -> dict[str, Any] | None:
        """发布确认后部分产物会进入 published_locked，后续首评/复盘仍需读取。"""
        candidates = [
            artifact
            for artifact in self._store.list_artifacts(task_id)
            if artifact.get("artifact_type") == artifact_type
            and artifact.get("status") in {"active", "published_locked"}
        ]
        if not candidates:
            return None
        return max(
            candidates,
            key=lambda item: (
                str(item.get("created_at") or ""),
                int(item.get("version") or 0),
            ),
        )

    @staticmethod
    def _scoped_rework_feedback(
        task: Mapping[str, Any],
        stage_id: str,
        artifact: Any,
    ) -> dict[str, Any] | None:
        content = (
            artifact.get("content")
            if isinstance(artifact, Mapping)
            and isinstance(artifact.get("content"), Mapping)
            else None
        )
        if not isinstance(content, Mapping):
            return None
        if (content.get("scope"), content.get("source")) == (
            "media_repair",
            "scoped_media_repair",
        ):
            permitted_stages = {"media_production", "media_review", "prefill_gate"}
        elif (content.get("scope"), content.get("source")) == (
            "platform_copy_repair",
            "scoped_platform_repair",
        ):
            permitted_stages = {"platform_adaptation", "copy_review", "prefill_gate"}
        else:
            return None
        if (
            content.get("execution_epoch") != task.get("execution_epoch")
            or stage_id not in permitted_stages
        ):
            return None
        repair_platforms = content.get("repair_platforms")
        preserve_platforms = content.get("preserve_platforms")
        if not isinstance(repair_platforms, list) or not repair_platforms:
            return None
        if not isinstance(preserve_platforms, list):
            return None
        return deepcopy(dict(content))

    @staticmethod
    def _supervision_rework_feedback(
        task: Mapping[str, Any],
        stage_id: str,
        execution_epoch: int,
        artifact: Any,
    ) -> dict[str, Any] | None:
        content = (
            artifact.get("content")
            if isinstance(artifact, Mapping)
            and isinstance(artifact.get("content"), Mapping)
            else None
        )
        if not isinstance(content, Mapping) or content.get("outcome") != "auto_rework":
            return None

        report_stage = content.get("stage_id")
        rework_stage = content.get("rework_stage")
        reason_code = content.get("reason_code")
        report_epoch = content.get("execution_epoch")
        task_epoch = task.get("execution_epoch")
        report_task_epoch = content.get("task_execution_epoch")

        is_same_stage = (
            report_stage == stage_id
            and report_epoch == execution_epoch
            and reason_code in {
                "PLATFORM_COPY_LENGTH_INVALID",
                "PLATFORM_DIALOGUE_INVALID",
                "PLATFORM_COPY_CONTENT_INVALID",
            }
        )
        is_copy_review_return = (
            report_stage == "copy_review"
            and stage_id == "platform_adaptation"
            and rework_stage == "platform_adaptation"
            and reason_code == "PLATFORM_COPY_CONTENT_INVALID"
            and (
                report_task_epoch is None
                or task_epoch is None
                or report_task_epoch == task_epoch
            )
        )
        if not (is_same_stage or is_copy_review_return):
            return None

        target_platforms = {
            platform
            for platform in task.get("target_platforms", [])
            if isinstance(platform, str)
        }
        allowed_codes = {
            "PUBLISH_TEXT_CANONICAL_MISMATCH",
            "PUBLISH_TEXT_TOO_SHORT",
            "PUBLISH_TEXT_TOO_LONG",
            "TITLE_TOO_LONG",
            "FIRST_COMMENT_MISSING",
            "FIRST_COMMENT_TOO_SHORT",
            "FIRST_COMMENT_TOO_LONG",
            "FIRST_COMMENT_SOLICITATION",
            "SOURCE_REFERENCE_TAIL_NOT_CLEANED",
            "SCOPED_REWORK_PRESERVED_CONTENT_CHANGED",
            "PUBLISH_TAGS_NOT_CANONICAL",
            "PUBLISH_TAGS_TOO_MANY",
            "DIALOGUE_MISSING",
            "DIALOGUE_INVALID",
            "DIALOGUE_DURATION_TARGET_MISSED",
            # 锚点/标题关键词：2026-10-21 eeb22ce7 的返修反馈把这两类静默删空，
            # 模型只收到字数超限，连续两轮改不动标题与品牌同段（PF-0445）。
            "BRAND_ANCHOR_MISSING",
            "BRAND_KEYWORD_NOT_COLOCATED",
            "SEARCH_KEYWORD_MISSING_IN_TITLE",
            # 确定性内容质检码也要让模型看见，否则 content 类返修只能靠猜。
            "ARITHMETIC_MISMATCH",
            "NUMERIC_VALUE_MISMATCH",
            "NUMERIC_UNIT_MISMATCH",
            "UNSOURCED_NUMBER",
            "EXCESSIVE_DISCLAIMER_SPAM",
            "STRUCTURAL_MARKER_LEAKED",
            "INTERNAL_JARGON_LEAKED",
            "BANNED_WORD",
            # 对外身份与联系方式合规红线：
            "AUTHOR_IDENTITY_VIOLATION",
            "UNAUTHORIZED_CONTACT_CLAIM",
        }
        # 这些码的 actual 是系统从 approved_topic / author_profile 推出的确定性
        # 关键词或品牌串，不是模型自由文本，可以原样回给模型当修复目标。
        anchor_actual_fields = {
            "SEARCH_KEYWORD_MISSING_IN_TITLE": "keyword",
            "BRAND_KEYWORD_NOT_COLOCATED": "keyword",
            "BRAND_ANCHOR_MISSING": "brand_name",
        }
        message_safe_codes = {
            "DIALOGUE_INVALID",
            "DIALOGUE_DURATION_TARGET_MISSED",
            "BRAND_ANCHOR_MISSING",
            "BRAND_KEYWORD_NOT_COLOCATED",
            "SEARCH_KEYWORD_MISSING_IN_TITLE",
        }
        # 内容码的 actual 可能带模型原文片段；只放行短标量，长度设上限。
        scalar_actual_codes = {
            "ARITHMETIC_MISMATCH",
            "NUMERIC_VALUE_MISMATCH",
            "NUMERIC_UNIT_MISMATCH",
            "UNSOURCED_NUMBER",
            "EXCESSIVE_DISCLAIMER_SPAM",
            "STRUCTURAL_MARKER_LEAKED",
            "INTERNAL_JARGON_LEAKED",
            "BANNED_WORD",
        }
        allowed_copy_kinds = {
            "long_article",
            "micro_post",
            "graphic_post",
            "video_description",
            "unknown",
            "dialogue_video",
        }
        # 对外身份合规红线：安全联系方式分类与对外档案禁止自称词
        safe_contact_categories = frozenset({"url", "email", "phone", "wechat"})
        profile = load_author_profile(profile_id=task.get("profile_id", "general"))
        forbidden_claims: set[str] = set()
        if isinstance(profile, Mapping):
            raw_claims = profile.get("forbidden_self_claims")
            if isinstance(raw_claims, Sequence):
                forbidden_claims = {
                    str(c).strip()
                    for c in raw_claims
                    if isinstance(c, str) and str(c).strip()
                }

        allowed_fields = {
            "body",
            "content",
            "copy",
            "script",
            "description",
            "publish_text",
            "title",
            "short_title",
            "headline",
            "first_comment",
            "hook",
            "opening_hook",
            "cover_headline",
            "tags",
            "platform_content_hash",
            "dialogue",
            "dialogue.version",
        }
        allowed_field_pattern = re.compile(
            r"^(?:(?:cover_headline|tags)\[\d+\]|dialogue\.turns\[\d+\]\.(?:spoken_text|card_title|card_body))$"
        )

        def safe_diagnostics(value: Any) -> list[dict[str, Any]]:
            if not isinstance(value, list):
                return []
            sanitized: list[dict[str, Any]] = []
            for item in value:
                if not isinstance(item, Mapping):
                    continue
                code = item.get("code")
                if code not in allowed_codes:
                    continue
                entry: dict[str, Any] = {"code": code}
                copy_kind = item.get("copy_kind")
                if copy_kind in allowed_copy_kinds:
                    entry["copy_kind"] = copy_kind
                field_name = item.get("field")
                if isinstance(field_name, str) and (
                    field_name in allowed_fields
                    or bool(allowed_field_pattern.match(field_name))
                ):
                    entry["field"] = field_name
                platform = item.get("platform")
                if isinstance(platform, str) and platform in target_platforms:
                    entry["platform"] = platform
                for field in ("actual", "limit", "minimum", "maximum"):
                    scalar = item.get(field)
                    if type(scalar) in {bool, int, float} and code not in {
                        "AUTHOR_IDENTITY_VIOLATION", "UNAUTHORIZED_CONTACT_CLAIM"
                    }:
                        entry[field] = scalar
                refusal = item.get("shrink_refusal_reason")
                if refusal in {
                    "超出安全收口带宽，必须重写",
                    "截断后正文低于最小长度，必须重写",
                    "截断会删除品牌与关键词同段锚点，必须重写",
                    "超出首评安全收口带宽，必须重写",
                    "无损空白收口不足，保留完整原文并重写",
                }:
                    entry["shrink_refusal_reason"] = refusal
                # 只有这些码的 message 完全由本系统生成、不含模型自由文本：
                # DIALOGUE_INVALID 的原因来自 normalize_dialogue 的固定文案（如
                # dialogue.turns[4].card_body 不能为空），不透传模型只能盲改；
                # 锚点/标题三条只嵌入 approved_topic 与 author_profile 的确定性文本。
                # 其余码继续丢弃 message，避免把模型正文片段回灌。
                if code == "DIALOGUE_INVALID" and field_name == "dialogue.version":
                    entry["message"] = f"dialogue.version 必须为 {DIALOGUE_VERSION}"
                elif code in message_safe_codes:
                    message = item.get("message")
                    if isinstance(message, str) and message.strip():
                        # 模板里会用 repr 回显模型的非法值（如 speaker 实际为 '...'），
                        # 只保留固定前缀，剥掉引号内自由文本再截断。
                        cleaned = " ".join(message.split())
                        cleaned = re.sub(r"实际为.*$", "实际为（已省略）", cleaned)
                        cleaned = re.sub(r"'[^']*'|\"[^\"]*\"", "（已省略）", cleaned)
                        entry["message"] = cleaned[:200]
                elif code == "UNAUTHORIZED_CONTACT_CLAIM":
                    contact_val = item.get("actual")
                    safe_cat = (
                        contact_val
                        if isinstance(contact_val, str)
                        and contact_val in safe_contact_categories
                        else None
                    )
                    if safe_cat:
                        entry["message"] = (
                            f"平台公开文案包含未授权的联系方式（类别：{safe_cat}），"
                            "正文、首评、封面与视频文字等公开展示字段严禁外链或联系方式导流。"
                        )
                    else:
                        entry["message"] = (
                            "平台公开文案包含未授权的联系方式，"
                            "正文、首评、封面与视频文字等公开展示字段严禁外链或联系方式导流。"
                        )
                elif code == "AUTHOR_IDENTITY_VIOLATION":
                    claim_val = item.get("actual")
                    safe_claim = (
                        claim_val.strip()
                        if isinstance(claim_val, str)
                        and claim_val.strip() in forbidden_claims
                        else None
                    )
                    if safe_claim:
                        entry["message"] = (
                            f"平台公开文案出现禁止自称的资质或机构化表述（命中「{safe_claim}」）："
                            "对外身份表述必须严格遵循 author_profile.json，禁止夸大资质或虚构机构化身份。"
                        )
                    else:
                        entry["message"] = (
                            "平台公开文案出现禁止自称的资质或机构化表述："
                            "对外身份表述必须严格遵循 author_profile.json，禁止夸大资质或虚构机构化身份。"
                        )
                anchor_field = anchor_actual_fields.get(code)
                if anchor_field:
                    anchor_value = item.get("actual")
                    if isinstance(anchor_value, str) and anchor_value.strip():
                        entry[anchor_field] = anchor_value.strip()[:64]
                elif code in scalar_actual_codes:
                    scalar_text = item.get("actual")
                    if isinstance(scalar_text, str) and scalar_text.strip():
                        entry["actual"] = scalar_text.strip()[:120]
                elif code == "UNAUTHORIZED_CONTACT_CLAIM":
                    contact_val = item.get("actual")
                    if isinstance(contact_val, str) and contact_val in safe_contact_categories:
                        entry["actual"] = contact_val
                elif code == "AUTHOR_IDENTITY_VIOLATION":
                    claim_val = item.get("actual")
                    if (
                        isinstance(claim_val, str)
                        and claim_val.strip() in forbidden_claims
                    ):
                        entry["actual"] = claim_val.strip()
                # Only the fixed schema-version diagnostic can expose expected;
                # never forward arbitrary model text through this feedback field.
                if (
                    code == "DIALOGUE_INVALID"
                    and field_name == "dialogue.version"
                    and type(item.get("expected")) is int
                    and item["expected"] == DIALOGUE_VERSION
                ):
                    entry["expected"] = DIALOGUE_VERSION
                sanitized.append(entry)
            return sanitized

        invalid_platforms = [
            platform
            for platform in content.get("invalid_platforms", [])
            if isinstance(platform, str) and platform in target_platforms
        ]
        return {
            "artifact_id": artifact.get("artifact_id"),
            "stage_id": stage_id,
            "execution_epoch": execution_epoch,
            "reason_code": content.get("reason_code"),
            "invalid_platforms": list(dict.fromkeys(invalid_platforms)),
            "checks": safe_diagnostics(content.get("checks")),
            "violations": safe_diagnostics(content.get("violations")),
        }

    def _copy_review_rework_feedback(
        self,
        task: Mapping[str, Any],
        stage_id: str,
        supervision_artifact: Any,
        scoped_feedback: Mapping[str, Any] | None,
    ) -> dict[str, Any] | None:
        if stage_id != "platform_adaptation":
            return None
        report = (
            supervision_artifact.get("content")
            if isinstance(supervision_artifact, Mapping)
            and isinstance(supervision_artifact.get("content"), Mapping)
            else None
        )
        if (
            not isinstance(report, Mapping)
            or report.get("outcome") != "auto_rework"
            or report.get("stage_id") != "copy_review"
            or report.get("reason_code") != "QUALITY_REVIEW_FAILED"
            or report.get("rework_stage") != "platform_adaptation"
        ):
            return None
        evaluated_ids = report.get("evaluated_artifact_ids")
        if not isinstance(evaluated_ids, list):
            return None
        task_id = task.get("task_id")
        if not isinstance(task_id, str) or not task_id.strip():
            return None
        reviewed_copy = self._store.get_active_artifact(task_id, "reviewed_copy")
        if (
            not isinstance(reviewed_copy, Mapping)
            or reviewed_copy.get("producer_stage") != "copy_review"
            or reviewed_copy.get("artifact_id") not in evaluated_ids
        ):
            return None
        reviewed_content = reviewed_copy.get("content")
        coverage_inputs = {
            name: self._store.get_active_artifact(task_id, name)
            for name in ("approved_draft", "approved_topic", "platform_plan", "platform_copy")
        }
        coverage_inputs["_enrichment_review_scope"] = reviewed_copy_scope(
            self._store, reviewed_copy, coverage_inputs["platform_copy"]
        )
        if not isinstance(reviewed_content, Mapping) or not (
            StageSupervisor.quality_review_requires_rework("copy_review", reviewed_content)
            or StageSupervisor.copy_review_coverage_missing(coverage_inputs, reviewed_content)
        ):
            return None

        allowed_platforms = {
            platform
            for platform in task.get("target_platforms", [])
            if isinstance(platform, str)
        }
        if (
            isinstance(scoped_feedback, Mapping)
            and scoped_feedback.get("scope") == "platform_copy_repair"
            and scoped_feedback.get("source") == "scoped_platform_repair"
        ):
            allowed_platforms &= {
                platform
                for platform in scoped_feedback.get("repair_platforms", [])
                if isinstance(platform, str)
            }

        field_limits = {"location": 200, "issue": 1_000, "suggestion": 1_000}
        blocking_issues: list[dict[str, str]] = []
        raw_issues = reviewed_content.get("blocked_issues")
        if not isinstance(raw_issues, list):
            return None
        for raw_issue in raw_issues:
            if not isinstance(raw_issue, Mapping):
                continue
            severity = raw_issue.get("severity")
            if (
                not isinstance(severity, str)
                or severity.strip().casefold() != "blocking"
            ):
                continue
            platform = raw_issue.get("platform")
            if not isinstance(platform, str) or platform not in allowed_platforms:
                continue
            issue: dict[str, str] = {
                "platform": platform,
                "severity": "blocking",
            }
            valid = True
            for field, limit in field_limits.items():
                value = raw_issue.get(field)
                if not isinstance(value, str) or not value.strip():
                    valid = False
                    break
                issue[field] = value.strip()[:limit]
            if valid:
                blocking_issues.append(issue)
        if not blocking_issues:
            return None
        return {
            "supervision_report_artifact_id": supervision_artifact.get("artifact_id"),
            "reviewed_copy_artifact_id": reviewed_copy.get("artifact_id"),
            "stage_id": "copy_review",
            "execution_epoch": report.get("execution_epoch"),
            "reason_code": "QUALITY_REVIEW_FAILED",
            "blocking_issues": blocking_issues,
        }

    def _grounding_rework_feedback(self, task, stage_id, artifact):
        report = artifact.get("content") if isinstance(artifact, Mapping) else None
        if (
            stage_id == "platform_adaptation"
            and (
                not isinstance(report, Mapping)
                or report.get("stage_id") != "copy_review"
                or report.get("outcome") != "auto_rework"
                or report.get("reason_code") != "COPY_GROUNDING_REVIEW_FAILED"
            )
            and self._store.get_active_artifact(task["task_id"], "platform_copy") is None
        ):
            plan_artifact = self._store.get_active_artifact(task["task_id"], "grounding_rework_execution_plan")
            plan = plan_artifact.get("content") if isinstance(plan_artifact, Mapping) else None
            if (
                isinstance(plan, Mapping)
                and plan.get("task_execution_epoch") == task.get("execution_epoch")
                and plan.get("rework_stage") == "draft"
                and isinstance(plan.get("source_report_id"), str)
            ):
                artifact = self._store.get_artifact(plan["source_report_id"])
                report = artifact.get("content") if isinstance(artifact, Mapping) else None
        allowed_rework_stages = (
            {"platform_adaptation", "draft"}
            if stage_id == "platform_adaptation"
            else {stage_id}
        )
        if (not isinstance(report, Mapping)
            or report.get("task_execution_epoch") != task.get("execution_epoch")
            or report.get("outcome") != "auto_rework"
            or report.get("stage_id") != "copy_review"
            or report.get("reason_code") != "COPY_GROUNDING_REVIEW_FAILED"
            or report.get("rework_stage") not in allowed_rework_stages):
            return None
        reviewed = self._store.get_active_artifact(task["task_id"], "reviewed_copy")
        evaluated_ids = report.get("evaluated_artifact_ids", [])
        if (
            (not isinstance(reviewed, Mapping) or reviewed.get("artifact_id") not in evaluated_ids)
            and isinstance(evaluated_ids, list)
            and evaluated_ids
            and isinstance(evaluated_ids[0], str)
        ):
            reviewed = self._store.get_artifact(evaluated_ids[0])
        if (not isinstance(reviewed, Mapping)
            or reviewed.get("artifact_id") not in evaluated_ids):
            return None
        return {
            "supervision_report_artifact_id": artifact.get("artifact_id"),
            "reviewed_copy_artifact_id": reviewed["artifact_id"],
            "checks": deepcopy(report.get("checks", [])),
            "blocking_issues": deepcopy(reviewed.get("content", {}).get("blocked_issues", [])),
        }

    @staticmethod
    def validated_grandfather_audit(
        task: Mapping[str, Any],
        platform_versions: Mapping[str, Any],
        platform_plan: Mapping[str, Any] | None,
        feedback: Mapping[str, Any] | None,
        filled_draft: Mapping[str, Any] | None,
    ) -> dict[str, Any] | None:
        if not isinstance(feedback, Mapping):
            return None
        scope = feedback.get("scope")
        source = feedback.get("source")
        if (
            (scope, source) not in _SCOPED_GRANDFATHER_SCOPES
            or feedback.get("execution_epoch") != task.get("execution_epoch")
        ):
            return None
        media_repair = (scope, source) == ("media_repair", "scoped_media_repair")
        target_platforms = task.get("target_platforms")
        repair_platforms = feedback.get("repair_platforms")
        preserve_platforms = feedback.get("preserve_platforms")
        grandfathered = feedback.get("grandfathered_filled_platforms")
        original_hashes = feedback.get("original_platform_content_hashes")
        if (
            not isinstance(target_platforms, list)
            or not isinstance(repair_platforms, list)
            or not repair_platforms
            or not isinstance(preserve_platforms, list)
            or not isinstance(grandfathered, list)
            or not isinstance(original_hashes, Mapping)
            or set(repair_platforms) & set(preserve_platforms)
            or set(repair_platforms) | set(preserve_platforms)
            != set(target_platforms)
        ):
            raise ScopedReworkError(
                "局部返工范围快照无效",
                code="SCOPED_REWORK_SCOPE_INVALID",
            )

        # 文案返修只承诺保留平台文案不变；媒体返修连目标平台文案也不得变化，
        # 否则「只换目标平台媒体」的前提不成立，必须整体拒绝。
        verify_platforms = (
            list(target_platforms) if media_repair else list(preserve_platforms)
        )
        verified_hashes: dict[str, str] = {}
        for platform in verify_platforms:
            version = platform_versions.get(platform)
            expected_hash = original_hashes.get(platform)
            if not isinstance(version, Mapping) or not isinstance(expected_hash, str):
                raise ScopedReworkError(
                    f"{platform} 平台缺少原始内容摘要",
                    code="SCOPED_REWORK_SCOPE_INVALID",
                )
            try:
                report = analyze_platform_version(platform, version, platform_plan, profile_id=task.get("profile_id", "general"))
                actual_hash = platform_content_hash(report)
            except (TypeError, ValueError) as exc:
                raise ScopedReworkError(
                    f"{platform} 平台无法核验内容摘要：{exc}",
                    code="SCOPED_REWORK_SCOPE_INVALID",
                ) from exc
            if actual_hash != expected_hash:
                raise ScopedReworkError(
                    (
                        f"{platform} 媒体返修不得改动平台文案"
                        if media_repair
                        else f"{platform} 被保留平台内容已变化，禁止沿用既有填充"
                    ),
                    code="SCOPED_REWORK_PRESERVED_CONTENT_CHANGED",
                )
            verified_hashes[platform] = actual_hash

        filled_artifact_id = feedback.get("filled_draft_artifact_id")
        filled_content = (
            filled_draft.get("content")
            if isinstance(filled_draft, Mapping)
            and isinstance(filled_draft.get("content"), Mapping)
            and filled_draft.get("artifact_id") == filled_artifact_id
            else None
        )
        results = (
            filled_content.get("platform_results")
            if isinstance(filled_content, Mapping)
            else None
        )
        actual_grandfathered: list[str] = []
        revalidate_preserved: list[str] = []
        for platform in preserve_platforms:
            if platform not in grandfathered:
                revalidate_preserved.append(platform)
                continue
            result = results.get(platform) if isinstance(results, Mapping) else None
            statuses = (
                (result.get("status"), result.get("verification_status"))
                if isinstance(result, Mapping)
                else ()
            )
            if any(
                isinstance(status, str)
                and status.strip().casefold() in {"filled", "verified", "matches"}
                for status in statuses
            ):
                actual_grandfathered.append(platform)
            else:
                revalidate_preserved.append(platform)

        return {
            "scope": scope,
            "source": source,
            "execution_epoch": task.get("execution_epoch"),
            "repair_platforms": list(repair_platforms),
            "preserve_platforms": list(preserve_platforms),
            "grandfathered_filled_platforms": actual_grandfathered,
            # 媒体返修的保留平台是硬只读边界：不做现场回读，收不到可信回执时
            # 由 safe_fill 直接按失败上报，而不是偷偷 probe 一遍。
            "revalidate_preserved_platforms": (
                [] if media_repair else revalidate_preserved
            ),
            "previous_platform_copy_artifact_id": feedback.get(
                "previous_platform_copy_artifact_id"
            ),
            "filled_draft_artifact_id": filled_artifact_id,
            "original_platform_content_hashes": {
                platform: original_hashes[platform]
                for platform in target_platforms
                if isinstance(original_hashes.get(platform), str)
            },
            "verified_preserved_platform_content_hashes": {
                platform: verified_hashes[platform]
                for platform in preserve_platforms
                if platform in verified_hashes
            },
            **(
                {"previous_media_package_artifact_id": feedback.get(
                    "previous_media_package_artifact_id"
                )}
                if media_repair
                else {}
            ),
        }

    def _next_stage(self, task: Mapping[str, Any], stage: StageRuntime) -> str | None:
        if task.get("content_type") == "topic_analysis" and stage.id in {
            "topic_research",
            "topic_gate",
        }:
            return "complete"
        if stage.id == "copy_review":
            feedback_artifact = self._store.get_active_artifact(
                str(task["task_id"]), "human_rework_feedback"
            )
            scoped_feedback = self._scoped_rework_feedback(
                task, stage.id, feedback_artifact
            )
            if scoped_feedback is not None and all(
                self._store.get_active_artifact(str(task["task_id"]), artifact_type)
                is not None
                for artifact_type in ("media_package", "reviewed_media_package")
            ):
                return "prefill_gate"
        return stage.on_success

    def _pause_for_missing_input(
        self, task: dict[str, Any], stage: StageRuntime, missing: list[str]
    ) -> dict[str, Any]:
        updated = self._store.update_task(
            task["task_id"],
            expected_revision=task["revision"],
            status="waiting_input",
            current_stage=stage.id,
        )
        return {
            "status": "waiting_input",
            "stage_id": stage.id,
            "missing_artifacts": missing,
            "task": updated,
        }

    def _open_gate(
        self,
        task: dict[str, Any],
        stage: StageRuntime,
        inputs: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        gate_id = load_workflow_runtime(task["workflow_snapshot"]).gates_by_stage[
            stage.id
        ].id
        gate_artifacts = [
            artifact for key, artifact in inputs.items()
            if stage.id != "prefill_gate" or not key.startswith("_enrichment_")
        ]
        if stage.id == "manual_publish_gate":
            gate_artifacts, missing = self._manual_publish_gate_artifacts(
                task["task_id"], stage
            )
            if missing:
                return self._pause_for_missing_input(task, stage, missing)
        elif stage.id == "first_comment_gate":
            gate_artifacts, missing = self._first_comment_gate_artifacts(
                task["task_id"]
            )
            if missing:
                return self._pause_for_missing_input(task, stage, missing)
        elif stage.id == "first_comment_publish_gate":
            gate_artifacts, missing = self._first_comment_publish_gate_artifacts(
                task["task_id"]
            )
            if missing:
                return self._pause_for_missing_input(task, stage, missing)
        gate_instance = self._store.open_gate_instance(
            task["task_id"],
            gate_id=gate_id,
            stage_id=stage.id,
            execution_epoch=self._stage_execution_epochs.get(
                stage.id, task.get("execution_epoch", 1)
            ),
            required_artifact_ids=[
                artifact["artifact_id"] for artifact in gate_artifacts
            ],
        )
        return {
            "status": "waiting_human",
            "stage_id": stage.id,
            "gate_instance": gate_instance,
        }

    def _manual_publish_gate_artifacts(
        self, task_id: str, stage: StageRuntime | None = None
    ) -> tuple[list[dict[str, Any]], list[str]]:
        artifacts: list[dict[str, Any]] = []
        missing: list[str] = []
        if stage is not None and "fill_verification" not in stage.requires:
            for artifact_type in stage.requires:
                artifact = self._store.get_active_artifact(task_id, artifact_type)
                if artifact is None:
                    artifact = self._latest_usable_artifact(task_id, artifact_type)
                if artifact is None:
                    missing.append(artifact_type)
                else:
                    artifacts.append(artifact)
            return artifacts, missing

        task = self._store.get_task(task_id)
        approved = self._store.get_active_artifact(
            task_id, "approved_delivery_package"
        )
        # When the user confirmed manual publish and skipped fill, the
        # human_publish_skip_confirmation artifact replaces filled_draft
        # and fill_verification as proof that human took responsibility.
        skip_confirmation = (
            self._store.get_active_artifact(task_id, "human_publish_skip_confirmation")
            or self._latest_usable_artifact(task_id, "human_publish_skip_confirmation")
        )
        skipped_fill = is_current_human_publish_skip(
            task=task,
            approved=approved,
            confirmation=skip_confirmation,
        )
        filled = self._store.get_active_artifact(task_id, "filled_draft")
        verification = self._store.get_active_artifact(
            task_id, "fill_verification"
        )
        if approved is None:
            missing.append("approved_delivery_package")
        else:
            artifacts.append(approved)
        if skipped_fill:
            filled = None
            verification = None
        elif filled is None:
            missing.append("filled_draft")
        else:
            artifacts.append(filled)
        if not skipped_fill:
            if verification is None or not self._fill_verification_is_current(
                approved=approved,
                filled=filled,
                verification=verification,
            ):
                missing.append("fill_verification")
            else:
                artifacts.append(verification)
        if skipped_fill:
            artifacts.append(skip_confirmation)
        return artifacts, missing

    @staticmethod
    def _fill_verification_is_current(
        *,
        approved: Mapping[str, Any] | None,
        filled: Mapping[str, Any] | None,
        verification: Mapping[str, Any],
    ) -> bool:
        if approved is None or filled is None:
            return False
        approved_content = approved.get("content")
        filled_content = filled.get("content")
        verification_content = verification.get("content")
        verification_parents = verification.get("parent_ids")
        return bool(
            isinstance(approved_content, Mapping)
            and isinstance(filled_content, Mapping)
            and isinstance(verification_content, Mapping)
            and verification_content.get("status") == "verified"
            and verification_content.get("verified") is True
            and verification_content.get("approved_artifact_id")
            == approved.get("artifact_id")
            and verification_content.get("approved_content_hash")
            == approved.get("content_hash")
            and verification_content.get("actual_content_hash")
            == approved.get("content_hash")
            and verification_content.get("filled_artifact_id")
            == filled.get("artifact_id")
            and filled_content.get("approved_artifact_id")
            == approved.get("artifact_id")
            and filled_content.get("approved_content_hash")
            == approved.get("content_hash")
            and isinstance(verification_parents, list)
            and approved.get("artifact_id") in verification_parents
            and filled.get("artifact_id") in verification_parents
        )

    def _first_comment_gate_artifacts(
        self, task_id: str
    ) -> tuple[list[dict[str, Any]], list[str]]:
        artifacts: list[dict[str, Any]] = []
        missing: list[str] = []
        task = self._store.get_task(task_id)
        approved = self._store.get_active_artifact(
            task_id, "approved_delivery_package"
        ) or self._latest_usable_artifact(task_id, "approved_delivery_package")
        skip_confirmation = (
            self._store.get_active_artifact(task_id, "human_publish_skip_confirmation")
            or self._latest_usable_artifact(task_id, "human_publish_skip_confirmation")
        )
        skipped_fill = is_current_human_publish_skip(
            task=task,
            approved=approved,
            confirmation=skip_confirmation,
        )
        for artifact_type in (
            "manual_publish_confirmation",
            "approved_delivery_package",
            "fill_verification",
        ):
            artifact = self._store.get_active_artifact(task_id, artifact_type)
            if artifact is None:
                artifact = self._latest_usable_artifact(task_id, artifact_type)
            if artifact is None:
                if skipped_fill and artifact_type == "fill_verification":
                    continue
                missing.append(artifact_type)
            else:
                artifacts.append(artifact)
        if skipped_fill and skip_confirmation not in artifacts:
            artifacts.append(skip_confirmation)
        harvest_art = self._store.get_active_artifact(task_id, "url_harvest_result")
        if harvest_art is not None and harvest_art not in artifacts:
            artifacts.append(harvest_art)
        return artifacts, missing

    def _first_comment_publish_gate_artifacts(
        self, task_id: str
    ) -> tuple[list[dict[str, Any]], list[str]]:
        artifacts: list[dict[str, Any]] = []
        missing: list[str] = []
        receipt = self._store.get_active_artifact(task_id, "first_comment_receipt")
        if receipt is None:
            receipt = self._latest_usable_artifact(task_id, "first_comment_receipt")
        if receipt is None:
            missing.append("first_comment_receipt")
        else:
            artifacts.append(receipt)
        return artifacts, missing

    @staticmethod
    def _local_import_t0_data_review(
        task: Mapping[str, Any],
        stage: StageRuntime,
        inputs: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        if stage.id != "data_review" or task.get("content_type") != "local_import":
            return None
        metrics = inputs.get("platform_metrics")
        content = metrics.get("content") if isinstance(metrics, Mapping) else None
        if not isinstance(content, Mapping) or content.get("metrics_type") != "t0_initial_baseline":
            return None
        from tax_agents.local_import import build_local_import_t0_performance_review

        return {
            "artifacts": {
                "performance_review": build_local_import_t0_performance_review(
                    task=task,
                    inputs=inputs,
                )
            },
            "evidence": ({"source": "local_import_t0_fast_complete"},),
        }

    def _complete_terminal(
        self, task: dict[str, Any], stage: StageRuntime
    ) -> dict[str, Any]:
        # 选题分析在候选生成后必须停下来等用户选择，不能伪装成完整创作已完成。
        task_status = (
            "waiting_human"
            if task.get("content_type") == "topic_analysis"
            else "completed"
        )
        updated = self._store.update_task(
            task["task_id"],
            expected_revision=task["revision"],
            status=task_status,
            current_stage=stage.id,
        )
        return {"status": task_status, "stage_id": stage.id, "task": updated}

    def _execute_stage(
        self,
        task: dict[str, Any],
        runtime: WorkflowRuntime,
        stage: StageRuntime,
        inputs: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        executor = self._executors.get(stage.id)
        if executor is None:
            raise ValueError(f"缺少阶段执行器：{stage.id}")
        execution_epoch = self._stage_execution_epochs.get(
            stage.id, task.get("execution_epoch", 1)
        )
        logger.debug(
            "[ORCH._execute_stage] stage=%s epoch=%s rev=%s",
            stage.id,
            execution_epoch,
            task.get("revision"),
        )
        reconciled = self._store.reconcile_succeeded_stage_run(
            task["task_id"],
            stage_id=stage.id,
            execution_epoch=execution_epoch,
            next_stage=self._next_stage(task, stage),
        )
        if reconciled is not None:
            logger.debug("[ORCH._execute_stage] RECONCILED -> advanced")
            return {
                "status": "advanced",
                "stage_id": stage.id,
                "next_stage": reconciled["current_stage"],
                "recovery": "succeeded_stage_reconciled",
            }
        if self._store.has_live_stage_run(
            task["task_id"], stage_id=stage.id, execution_epoch=execution_epoch
        ):
            logger.debug("[ORCH._execute_stage] HAS_LIVE -> leased")
            return {"status": "leased", "stage_id": stage.id}
        run = self._store.claim_stage_run(
            task["task_id"],
            stage.id,
            lease_owner=self._lease_owner,
            idempotency_key=f"{task['task_id']}:{stage.id}:{task['revision']}",
            execution_epoch=execution_epoch,
            lease_seconds=self._stage_lease_seconds,
        )
        if run is None:
            logger.debug(
                "[ORCH._execute_stage] CLAIM_FAILED -> leased "
                "(idem_key=%s:%s:%s)",
                task["task_id"][:8],
                stage.id,
                task.get("revision"),
            )
            return {"status": "leased", "stage_id": stage.id}
        if run["status"] != "running":
            return {"status": "leased", "stage_id": stage.id}
        logger.debug(
            "[ORCH._execute_stage] CLAIMED run_id=%s, calling executor...",
            run.get("stage_run_id", "?")[:8],
        )

        stop_heartbeat = Event()

        def renew_lease() -> None:
            while not stop_heartbeat.wait(self._stage_lease_heartbeat_seconds):
                if not self._store.renew_stage_run_lease(
                    run["stage_run_id"],
                    lease_owner=self._lease_owner,
                    lease_seconds=self._stage_lease_seconds,
                ):
                    return

        heartbeat = Thread(
            target=renew_lease,
            name=f"stage-lease-{stage.id}",
            daemon=True,
        )
        heartbeat.start()

        try:
            execution_rules_artifact = self._store.get_active_artifact(
                task["task_id"], "rework_rule_snapshot"
            )
            execution_rules = (
                execution_rules_artifact.get("content")
                if isinstance(execution_rules_artifact, dict)
                and isinstance(execution_rules_artifact.get("content"), dict)
                and execution_rules_artifact["content"].get("execution_epoch")
                == task.get("execution_epoch", 1)
                else None
            )
            human_rework_feedback_artifact = self._store.get_active_artifact(
                task["task_id"], "human_rework_feedback"
            )
            scoped_rework_feedback = self._scoped_rework_feedback(
                task, stage.id, human_rework_feedback_artifact
            )
            human_rework_feedback = scoped_rework_feedback or (
                human_rework_feedback_artifact.get("content")
                if isinstance(human_rework_feedback_artifact, dict)
                and isinstance(human_rework_feedback_artifact.get("content"), dict)
                and human_rework_feedback_artifact["content"].get("target_stage")
                == stage.id
                else None
            )
            delivery_rework_feedback_artifact = self._store.get_active_artifact(
                task["task_id"], "delivery_rework_feedback"
            )
            delivery_rework_feedback = (
                delivery_rework_feedback_artifact.get("content")
                if isinstance(delivery_rework_feedback_artifact, dict)
                and isinstance(delivery_rework_feedback_artifact.get("content"), dict)
                and delivery_rework_feedback_artifact["content"].get("target_stage")
                == stage.id
                else None
            )
            rework_feedback = human_rework_feedback or delivery_rework_feedback
            rework_feedback_artifact = (
                human_rework_feedback_artifact
                if human_rework_feedback is not None
                else delivery_rework_feedback_artifact
                if delivery_rework_feedback is not None
                else None
            )
            if (
                scoped_rework_feedback is not None
                and human_rework_feedback_artifact is not None
            ):
                inputs["scoped_rework_feedback"] = human_rework_feedback_artifact
                if stage.id == "prefill_gate":
                    scoped_filled_draft = self._store.get_active_artifact(
                        task["task_id"], "filled_draft"
                    )
                    if scoped_filled_draft is not None:
                        inputs["scoped_filled_draft"] = scoped_filled_draft
            if rework_feedback is None:
                rework_feedback = self._missing_platform_rework_feedback(
                    task, stage, inputs
                )
            previous_supervision_report = self._store.get_active_artifact(
                task["task_id"], "supervision_report"
            )
            grounding_feedback = self._grounding_rework_feedback(task, stage.id, previous_supervision_report)
            if grounding_feedback is not None:
                rework_feedback = deepcopy(dict(rework_feedback or {}))
                rework_feedback["grounding_review_feedback"] = grounding_feedback
            copy_review_feedback = self._copy_review_rework_feedback(
                task,
                stage.id,
                previous_supervision_report,
                scoped_rework_feedback,
            )
            if copy_review_feedback is not None:
                merged_feedback = (
                    deepcopy(dict(rework_feedback))
                    if isinstance(rework_feedback, Mapping)
                    else {}
                )
                merged_feedback["copy_review_feedback"] = copy_review_feedback
                rework_feedback = merged_feedback
            supervision_feedback = self._supervision_rework_feedback(
                task,
                stage.id,
                run["execution_epoch"],
                previous_supervision_report,
            )
            if supervision_feedback is not None:
                merged_feedback = (
                    deepcopy(dict(rework_feedback))
                    if isinstance(rework_feedback, Mapping)
                    else {}
                )
                merged_feedback["supervision_report"] = supervision_feedback
                rework_feedback = merged_feedback
            result = self._local_import_t0_data_review(task, stage, inputs)
            if result is None:
                result = self._topic_fallback_for_previous_model_timeout(
                    task, stage, inputs
                )
            if result is None:
                result = self._platform_copy_fallback_for_missing_micro(
                    task, stage, inputs
                )
            if result is None:
                try:
                    if stage.id == "platform_adaptation":
                        result = self._execute_platform_adaptation_checkpointed(
                            task=task,
                            runtime=runtime,
                            stage=stage,
                            inputs=inputs,
                            executor=executor,
                            execution_epoch=execution_epoch,
                            execution_rules=execution_rules,
                            rework_feedback=rework_feedback,
                            stage_run=run,
                        )
                    else:
                        result = executor(
                            {
                                "task": task,
                                "runtime": runtime,
                                "stage": stage,
                                "inputs": inputs,
                                "stage_execution_epoch": execution_epoch,
                                "execution_rules": execution_rules,
                                "rework_feedback": rework_feedback,
                            }
                        )
                except ModelGatewayError as exc:
                    result = self._topic_fallback_for_model_error(
                        stage, inputs, exc.code
                    )
                    if result is None:
                        raise
            if stage.id == "topic_research":
                task_brief = inputs.get("task_brief", {}).get("content")
                result = ensure_document_topic_outputs(result, task_brief)
                topic_brief = (
                    result.get("artifacts", {}).get("topic_brief")
                    if isinstance(result, dict)
                    else None
                )
                topic_brief_blocked = isinstance(topic_brief, dict) and (
                    topic_brief.get("status")
                    in {"blocked", "needs_input", "waiting_input"}
                    or bool(topic_brief.get("missing_information"))
                    or bool(topic_brief.get("request_interpretation"))
                )
                if not has_topic_candidates(topic_brief) and topic_brief_blocked:
                    if has_reference_document(task_brief):
                        message = (
                            "上传文档未提取出可用的选题候选，"
                            "请检查文档内容后重新运行选题研究。"
                        )
                    else:
                        message = (
                            "当前没有可确认的选题建议；请补充具体主题或上传 MD 文档，"
                            "再重新运行选题研究。"
                        )
                    raise TopicCandidatesUnavailable(message)
            result = self._normalize_platform_copy_output(
                task,
                stage,
                inputs,
                result,
                rework_feedback=rework_feedback,
            )
            result = self._enrich_publication_history(
                stage, result, include_performance=task.get("workflow_mode") != "community"
            )
            artifacts = result.get("artifacts")
            if not isinstance(artifacts, dict) or set(artifacts) != set(stage.produces):
                raise ValueError("执行器输出 artifact 与阶段契约不一致")
            outputs = {kind: {"artifact_id": f"pending:{run['stage_run_id']}:{kind}",
                "artifact_type": kind, "content": content} for kind, content in artifacts.items()}
            supervision = self._supervisor.evaluate(task, stage, inputs, outputs)
            with self._store.transaction():
                self._store.require_stage_run_current(run["stage_run_id"], lease_owner=self._lease_owner)
                output_ids = self._save_stage_outputs(task, stage, inputs, result)
                return self._commit_supervised_stage(
                    task=task, runtime=runtime, stage=stage, run=run, output_ids=output_ids,
                    supervision=supervision, scoped_rework_feedback=scoped_rework_feedback,
                    rework_feedback_artifact=rework_feedback_artifact, rework_feedback=rework_feedback,
                )
        except Exception as exc:
            retryable = getattr(exc, "retryable", True)
            if type(retryable) is not bool:
                retryable = True
            original_retryable = retryable
            recovery_plan = (
                inputs.get("media_recovery_plan") if stage.id == "media_production" else None
            )
            single_media_recovery = isinstance(recovery_plan, Mapping)
            if single_media_recovery:
                # One explicit media recovery admits one execution only. Keep
                # the original exception/code/fingerprint as the root cause.
                retryable = False
            idempotent = getattr(exc, "idempotent", stage.kind == "agent")
            if type(idempotent) is not bool:
                idempotent = stage.kind == "agent"
            error_code = getattr(exc, "code", type(exc).__name__)
            if not isinstance(error_code, str) or not error_code.strip():
                error_code = type(exc).__name__
            error_message = str(exc).strip() or type(exc).__name__
            error_fingerprint = self._error_fingerprint(stage.id, exc)
            retry_scope = self._stage_retry_scope(task, stage, inputs)
            failed = self._store.commit_stage_failure(
                run["stage_run_id"],
                lease_owner=self._lease_owner,
                error_fingerprint=error_fingerprint,
                retry_scope=retry_scope,
                retryable=retryable,
                max_attempts=1 if single_media_recovery else stage.max_attempts,
                error_payload={
                    "code": error_code,
                    "type": type(exc).__name__,
                    "message": error_message,
                },
            )
            error_evidence: dict[str, Any] = {"error_fingerprint": error_fingerprint}
            if single_media_recovery:
                error_evidence.update({
                    "media_recovery_plan_artifact_id": recovery_plan.get("artifact_id"),
                    "media_recovery_single_attempt": True,
                    "original_retryable": original_retryable,
                })
            diagnostics = getattr(exc, "diagnostics", None)
            if isinstance(diagnostics, Mapping) and diagnostics:
                # 模型降级链等带诊断的异常：把逐候选失败/尝试链落到错误证据，
                # 便于事后看出是哪些档位失败、各花多久，而不只见最后一个错误码。
                error_evidence["diagnostics"] = dict(diagnostics)
            self._store.record_error(
                task["task_id"],
                category="stage_execution",
                code=error_code,
                severity="high" if failed["status"] == "blocked" else "medium",
                stage_id=stage.id,
                agent_id=stage.owner,
                message=error_message,
                retryable=retryable,
                idempotent=idempotent,
                evidence=(error_evidence,),
            )
            return {
                "status": failed["status"],
                "stage_id": stage.id,
                "stage_run": failed,
            }
        finally:
            stop_heartbeat.set()
            heartbeat.join(timeout=self._stage_lease_heartbeat_seconds)

    def _commit_supervised_stage(
        self, *, task: dict[str, Any], runtime: WorkflowRuntime, stage: StageRuntime,
        run: dict[str, Any], output_ids: list[str], supervision: dict[str, Any],
        scoped_rework_feedback: Any, rework_feedback_artifact: Any, rework_feedback: Any,
    ) -> dict[str, Any]:
        supervision_report = self._store.save_artifact(
            task["task_id"],
            "supervision_report",
            content={
                **deepcopy(supervision),
                "status": supervision["outcome"],
                "execution_epoch": run["execution_epoch"],
                "task_execution_epoch": task.get("execution_epoch", 1),
                "evaluated_artifact_ids": output_ids,
            },
            producer_stage=stage.id,
            producer_agent="supervisor",
            parent_ids=output_ids,
        )
        self._store.append_event(
            task["task_id"],
            "supervision.stage_evaluated",
            {
                "stage_id": stage.id,
                "execution_epoch": run["execution_epoch"],
                "outcome": supervision["outcome"],
                "reason_code": supervision["reason_code"],
                "report_artifact_id": supervision_report["artifact_id"],
            },
            actor="supervisor",
        )

        if supervision["outcome"] == "auto_rework":
            return self._schedule_supervision_rework(
                task=task,
                stage=stage,
                run=run,
                output_ids=output_ids,
                supervision=supervision,
                report_artifact_id=supervision_report["artifact_id"],
            )
        if supervision["outcome"] == "blocked":
            return self._block_for_supervision(
                task=task,
                stage=stage,
                run=run,
                output_ids=output_ids,
                supervision=supervision,
                report_artifact_id=supervision_report["artifact_id"],
            )
        if supervision["outcome"] == "needs_human":
            next_stage_id = self._next_stage(task, stage)
            next_stage = (
                runtime.stages_by_id.get(next_stage_id)
                if next_stage_id is not None
                else None
            )
            if next_stage is not None and next_stage.kind == "gate":
                pass
            elif stage.on_failure is not None:
                rework_supervision = deepcopy(supervision)
                rework_supervision["rework_stage"] = stage.on_failure
                rework_supervision["message"] = (
                    "阶段产物需要补充信息，系统将回到对应生成阶段自动重做。"
                )
                return self._schedule_supervision_rework(
                    task=task,
                    stage=stage,
                    run=run,
                    output_ids=output_ids,
                    supervision=rework_supervision,
                    report_artifact_id=supervision_report["artifact_id"],
                )
            else:
                return self._block_for_supervision(
                    task=task,
                    stage=stage,
                    run=run,
                    output_ids=output_ids,
                    supervision=supervision,
                    report_artifact_id=supervision_report["artifact_id"],
                    code="SUPERVISION_HUMAN_INPUT_REQUIRED",
                )

        next_stage_id = self._next_stage(task, stage)
        committed = self._store.commit_stage_success(
            run["stage_run_id"],
            lease_owner=self._lease_owner,
            output_artifact_ids=output_ids,
            next_stage=next_stage_id,
        )
        close_rework_feedback = (
            scoped_rework_feedback is None or stage.id == "prefill_gate"
        )
        if (
            rework_feedback_artifact is not None
            and rework_feedback is not None
            and close_rework_feedback
        ):
            self._store.set_artifact_status(
                rework_feedback_artifact["artifact_id"], "stale"
            )
        return {
            "status": "advanced",
            "stage_id": stage.id,
            "next_stage": next_stage_id,
            "stage_run": committed,
        }

    def _execute_platform_adaptation_checkpointed(
        self,
        *,
        task: dict[str, Any],
        runtime: WorkflowRuntime,
        stage: StageRuntime,
        inputs: dict[str, dict[str, Any]],
        executor: Executor,
        execution_epoch: int,
        execution_rules: dict[str, Any] | None,
        rework_feedback: Mapping[str, Any] | None,
        stage_run: Mapping[str, Any],
    ) -> dict[str, Any]:
        target_platforms = [
            platform
            for platform in task.get("target_platforms", [])
            if isinstance(platform, str) and platform.strip()
        ]
        if not target_platforms or len(target_platforms) != len(
            task.get("target_platforms", [])
        ):
            raise ValueError("platform_adaptation 缺少有效目标平台")

        previous_artifact = inputs.get("previous_platform_copy")
        previous_content = (
            previous_artifact.get("content")
            if isinstance(previous_artifact, Mapping)
            and isinstance(previous_artifact.get("content"), Mapping)
            else {}
        )
        accumulated_versions = deepcopy(
            self._platform_versions(previous_content, target_platforms)
        )
        expected_platform_keys = {
            platform: self._platform_checkpoint_key(
                task=task,
                runtime=runtime,
                stage=stage,
                inputs=inputs,
                execution_rules=execution_rules,
                platform=platform,
            )
            for platform in target_platforms
        }
        previous_checkpoint = previous_content.get("checkpoint")
        previous_platform_keys = (
            previous_checkpoint.get("platform_keys")
            if isinstance(previous_checkpoint, Mapping)
            and isinstance(previous_checkpoint.get("platform_keys"), Mapping)
            else {}
        )
        previous_failed = (
            previous_checkpoint.get("failed_platforms", [])
            if isinstance(previous_checkpoint, Mapping)
            else []
        )
        explicit_preserves = self._platform_checkpoint_explicit_preserves(
            rework_feedback,
            target_platforms,
        )
        if not previous_platform_keys and isinstance(rework_feedback, Mapping):
            legacy_preserves = rework_feedback.get("preserve_platforms")
            if isinstance(legacy_preserves, list) and isinstance(
                rework_feedback.get("missing_platforms"), list
            ):
                explicit_preserves.update(
                    platform
                    for platform in legacy_preserves
                    if isinstance(platform, str) and platform in target_platforms
                )
        requested_repairs = self._platform_checkpoint_repair_targets(
            rework_feedback,
            target_platforms,
        )
        plan_artifact = inputs.get("platform_plan")
        platform_plan_early = (
            plan_artifact.get("content")
            if isinstance(plan_artifact, Mapping)
            and isinstance(plan_artifact.get("content"), Mapping)
            else None
        )
        unfailed_draft_slots = self._grounding_unfailed_draft_slots(
            inputs,
            rework_feedback,
        )
        reusable_platforms = {
            platform
            for platform in target_platforms
            if self._platform_version_has_body(accumulated_versions.get(platform))
            and platform not in previous_failed
            and (
                previous_platform_keys.get(platform)
                == expected_platform_keys[platform]
                or platform in explicit_preserves
                or (
                    self._platform_topic_slot(platform, platform_plan_early)
                    in unfailed_draft_slots
                    and platform not in requested_repairs
                )
            )
        }
        if requested_repairs:
            work_platforms = [
                platform
                for platform in target_platforms
                if platform in requested_repairs
                or (
                    platform not in reusable_platforms
                    and (platform not in explicit_preserves or platform in previous_failed)
                )
            ]
        else:
            work_platforms = [
                platform
                for platform in target_platforms
                if platform not in reusable_platforms
            ]
        completed_platforms = [
            platform
            for platform in target_platforms
            if platform not in work_platforms
            and platform in reusable_platforms
        ]
        platform_keys = {
            platform: str(expected_platform_keys[platform])
            for platform in completed_platforms
            if previous_platform_keys.get(platform) == expected_platform_keys[platform]
            or self._platform_topic_slot(platform, platform_plan_early) in unfailed_draft_slots
        }
        collected_evidence: list[Any] = []
        failed_violations = deepcopy(
            previous_checkpoint.get("failed_violations", {})
            if isinstance(previous_checkpoint, Mapping)
            and isinstance(previous_checkpoint.get("failed_violations"), Mapping)
            else {}
        )
        observations = deepcopy(
            previous_checkpoint.get("observations", {})
            if isinstance(previous_checkpoint, Mapping)
            and isinstance(previous_checkpoint.get("observations"), Mapping)
            else {}
        )
        plan_artifact = inputs.get("platform_plan")
        platform_plan = (
            plan_artifact.get("content")
            if isinstance(plan_artifact, Mapping)
            and isinstance(plan_artifact.get("content"), Mapping)
            else None
        )
        approved_topic_content = (
            inputs.get("approved_topic", {}).get("content")
            if isinstance(inputs.get("approved_topic"), Mapping)
            else None
        )
        identities = {
            platform: resolve_platform_identity(
                approved_topic_content,
                platform=platform,
                approved_fact_pack=inputs.get("approved_fact_pack") or inputs.get("approved_fact_pack_context"),
             profile_id=task.get("profile_id", "general"))
            for platform in work_platforms
        }

        # 先把首轮五个平台的模型调用并发打出去；失败的平台不缓存，
        # 由下面的串行循环原样重跑一次，错误路径与串行实现完全一致。
        prefetched = self._prefetch_platform_results(
            work_platforms,
            executor=executor,
            task=task,
            runtime=runtime,
            stage=stage,
            inputs=inputs,
            execution_epoch=execution_epoch,
            execution_rules=execution_rules,
            rework_feedback=rework_feedback,
        )

        for platform in work_platforms:
            length_violations: list[dict[str, Any]] = []
            version: Any = None
            call_inputs = inputs
            for attempt in range(1 + MAX_PLATFORM_INLINE_LENGTH_REPAIRS):
                scoped_feedback = self._scope_platform_rework_feedback(
                    rework_feedback,
                    platform,
                )
                if length_violations:
                    scoped_feedback = dict(scoped_feedback or {})
                    scoped_feedback.update(
                        {
                            "repair_platforms": [platform],
                            "missing_platforms": [platform],
                            "reason_code": (
                                "PLATFORM_COPY_LENGTH_INVALID"
                                if all(
                                    item.get("code") in LENGTH_VIOLATION_CODES
                                    for item in length_violations
                                )
                                else "PLATFORM_COPY_CONTENT_INVALID"
                            ),
                            "length_violations": deepcopy(length_violations),
                        }
                    )
                if attempt == 0 and platform in prefetched:
                    result = prefetched.pop(platform)
                else:
                    call_inputs = inputs
                    if length_violations:
                        # 诊断针对本次首稿；不能让模型拿旧检查点当待修稿。
                        # 仅在内联重写调用中覆盖，避免污染首轮和其他平台。
                        call_inputs = {
                            **inputs,
                            "previous_platform_copy": {
                                "content": {
                                    "status": "partial",
                                    "platform_versions": {platform: deepcopy(version)},
                                }
                            },
                        }
                    result = executor(
                        {
                            "task": task,
                            "runtime": runtime,
                            "stage": stage,
                            "inputs": call_inputs,
                            "platform_scope": platform,
                            "stage_execution_epoch": execution_epoch,
                            "platform_attempt": attempt + 1,
                            "execution_rules": execution_rules,
                            "rework_feedback": scoped_feedback,
                        }
                    )
                scoped_task = deepcopy(task)
                scoped_task["target_platforms"] = [platform]
                normalized = self._normalize_platform_copy_output(
                    scoped_task,
                    stage,
                    call_inputs,
                    result,
                    rework_feedback={"repair_platforms": [platform]},
                    apply_fallbacks=False,
                )
                artifacts = normalized.get("artifacts")
                platform_copy = (
                    artifacts.get("platform_copy")
                    if isinstance(artifacts, Mapping)
                    else None
                )
                generated = (
                    self._platform_versions(platform_copy, [platform])
                    if isinstance(platform_copy, Mapping)
                    else {}
                )
                version = generated.get(platform)
                if not self._platform_version_has_body(version):
                    raise ValueError(f"{platform} 平台检查点缺少非空正文")
                tag_observations = [
                    item
                    for item in analyze_platform_version(
                        platform, version, platform_plan, identity=identities.get(platform)
                    , profile_id=task.get("profile_id", "general"))["violations"]
                    if item.get("code") == "TAGS_MISSING"
                ]

                version = self._ensure_platform_tags(platform, version, platform_plan, profile_id=task.get("profile_id", "general"))

                # 先对最终发布文本收口，无法无损收口的超限再定向重写。
                version, length_fix = enforce_platform_length(
                    platform,
                    version,
                    platform_plan,
                    identity=identities.get(platform),
                 profile_id=task.get("profile_id", "general"))
                if length_fix.get("applied"):
                    self._store.append_event(
                        task["task_id"],
                        "platform_adaptation.length_normalized",
                        {
                            "stage_run_id": stage_run.get("stage_run_id"),
                            "execution_epoch": execution_epoch,
                            "platform": platform,
                            "attempt": attempt + 1,
                            "actions": deepcopy(length_fix.get("actions", [])),
                        },
                        actor=stage.owner,
                    )
                observations[platform] = [
                    {**item, "severity": "warning"}
                    for item in length_fix.get("remaining_violations", [])
                    if isinstance(item, Mapping)
                    and (item.get("code") in OBSERVATION_ONLY_CODES
                         or (item.get("code") == "FIRST_COMMENT_MISSING"
                             and platform not in self._FIRST_COMMENT_STRICT_REQUIRED))
                ]
                observations[platform].extend(
                    {**item, "severity": "warning"} for item in tag_observations
                )
                length_violations = [
                    item
                    for item in length_fix.get("remaining_violations", [])
                    if isinstance(item, Mapping)
                    and item.get("code")
                    in (*LENGTH_VIOLATION_CODES, *ANCHOR_VIOLATION_CODES)
                ]
                length_violations.extend(
                    StageSupervisor._check_dialogue_spoken_budget(
                        {platform: version}, [platform], platform_plan
                    )
                )
                if not length_violations:
                    break
                if attempt < MAX_PLATFORM_INLINE_LENGTH_REPAIRS:
                    self._store.append_event(
                        task["task_id"],
                        "platform_adaptation.length_repair_scheduled",
                        {
                            "stage_run_id": stage_run.get("stage_run_id"),
                            "execution_epoch": execution_epoch,
                            "platform": platform,
                            "attempt": attempt + 1,
                            "violations": deepcopy(length_violations),
                        },
                        actor=stage.owner,
                    )
            if not self._platform_version_has_body(version):
                raise ValueError(f"{platform} 平台检查点缺少非空正文")
            version = self._ensure_first_comment(platform, version)
            accumulated_versions[platform] = deepcopy(version)
            if length_violations:
                failed_violations[platform] = deepcopy(length_violations)
                platform_keys.pop(platform, None)
                if platform in completed_platforms:
                    completed_platforms.remove(platform)
            else:
                failed_violations.pop(platform, None)
                platform_keys[platform] = expected_platform_keys[platform]
                if platform not in completed_platforms:
                    completed_platforms.append(platform)
            completed_platforms = [
                value for value in target_platforms if value in completed_platforms
            ]
            pending_platforms = [
                value for value in target_platforms if value not in completed_platforms
            ]
            result_evidence = result.get("evidence") if isinstance(result, Mapping) else None
            if isinstance(result_evidence, list):
                collected_evidence.extend(deepcopy(result_evidence))
            checkpoint_content = {
                "status": "partial",
                "platform_versions": deepcopy(accumulated_versions),
                "generated_platforms": list(completed_platforms),
                "checkpoint": {
                    "stage_id": stage.id,
                    "execution_epoch": execution_epoch,
                    "stage_run_id": stage_run.get("stage_run_id"),
                    "completed_platforms": list(completed_platforms),
                    "pending_platforms": pending_platforms,
                    "failed_platforms": list(failed_violations),
                    "failed_violations": deepcopy(failed_violations),
                    "observations": deepcopy(observations),
                    "platform_keys": {
                        value: platform_keys[value]
                        for value in completed_platforms
                        if value in platform_keys
                    },
                },
            }
            checkpoint = self._save_platform_checkpoint(
                task,
                stage,
                inputs,
                checkpoint_content,
                evidence=collected_evidence,
            )
            inputs["previous_platform_copy"] = checkpoint
            self._store.append_event(
                task["task_id"],
                "platform_adaptation.checkpoint_saved",
                {
                    "stage_run_id": stage_run.get("stage_run_id"),
                    "execution_epoch": execution_epoch,
                    "platform": platform,
                    "completed_platforms": list(completed_platforms),
                    "pending_platforms": pending_platforms,
                    "artifact_id": checkpoint["artifact_id"],
                },
                actor=stage.owner,
            )

        missing = [
            platform
            for platform in target_platforms
            if not self._platform_version_has_body(accumulated_versions.get(platform))
        ]
        if missing:
            raise ValueError(f"平台检查点仍缺少正文：{', '.join(missing)}")
        return {
            "artifacts": {
                "platform_copy": {
                    "status": "ready",
                    "platform_versions": {
                        platform: deepcopy(accumulated_versions[platform])
                        for platform in target_platforms
                    },
                    "generated_platforms": list(target_platforms),
                    "checkpoint": {
                        "stage_id": stage.id,
                        "execution_epoch": execution_epoch,
                        "stage_run_id": stage_run.get("stage_run_id"),
                        "completed_platforms": list(completed_platforms),
                        "pending_platforms": [
                            platform for platform in target_platforms
                            if platform not in completed_platforms
                        ],
                        "failed_platforms": list(failed_violations),
                        "failed_violations": deepcopy(failed_violations),
                        "observations": deepcopy(observations),
                        "platform_keys": {
                            platform: platform_keys[platform]
                            for platform in target_platforms
                            if platform in platform_keys
                        },
                    },
                }
            },
            "evidence": collected_evidence,
        }

    def _prefetch_platform_results(
        self,
        work_platforms: list[str],
        *,
        executor: Executor,
        task: dict[str, Any],
        runtime: WorkflowRuntime,
        stage: StageRuntime,
        inputs: dict[str, dict[str, Any]],
        execution_epoch: int,
        execution_rules: dict[str, Any] | None,
        rework_feedback: Mapping[str, Any] | None,
    ) -> dict[str, dict[str, Any]]:
        """并发跑首轮逐平台模型调用，只返回成功的结果。

        只有网络/模型这一步并发，落盘与状态推进仍在调用线程串行完成。
        任何一个平台抛错都不在这里处理：不缓存即可，串行循环会原样重跑并抛出。
        """

        concurrency = min(platform_adaptation_concurrency(), len(work_platforms))
        if concurrency <= 1 or len(work_platforms) <= 1:
            return {}

        def _one(platform: str) -> tuple[str, dict[str, Any] | None]:
            try:
                return platform, executor(
                    {
                        "task": task,
                        "runtime": runtime,
                        "stage": stage,
                        "inputs": inputs,
                        "platform_scope": platform,
                        "stage_execution_epoch": execution_epoch,
                        "platform_attempt": 1,
                        "execution_rules": execution_rules,
                        "rework_feedback": self._scope_platform_rework_feedback(
                            rework_feedback,
                            platform,
                        ),
                    }
                )
            except Exception:  # noqa: BLE001 - 交回串行路径重跑并抛出原始错误
                logger.warning(
                    "[ORCH.platform_adaptation] 并发预取失败，回退串行重跑：platform=%s",
                    platform,
                    exc_info=True,
                )
                return platform, None

        results: dict[str, dict[str, Any]] = {}
        with ThreadPoolExecutor(
            max_workers=concurrency,
            thread_name_prefix="platform-adapt",
        ) as pool:
            for platform, result in pool.map(_one, work_platforms):
                if isinstance(result, dict):
                    results[platform] = result
        logger.info(
            "[ORCH.platform_adaptation] 并发预取完成：并发=%d 命中=%d/%d",
            concurrency,
            len(results),
            len(work_platforms),
        )
        return results

    @staticmethod
    def _grounding_pending_repair_platforms(
        supervision: Mapping[str, Any] | None,
        target_platforms: Sequence[str] | None,
    ) -> set[str]:
        """本轮确定性检查点名的真实平台。

        checks 里 platform 字段同时承载平台与 surface（COPY_GROUNDING_UNSUPPORTED 会把
        `draft` 写进 platform），留痕清单必须与本任务的真实平台求交，否则会出现
        `pending_repair_platforms: ["draft"]` 这类污染，误导「这轮要修哪几个平台」。
        """

        if not isinstance(supervision, Mapping):
            return set()
        allowed = {
            platform
            for platform in (target_platforms or [])
            if isinstance(platform, str) and platform.strip()
        }
        return {
            check["platform"]
            for check in supervision.get("checks", [])
            if isinstance(check, Mapping)
            and check.get("code") in _GROUNDING_PLATFORM_SCOPED_CODES
            and isinstance(check.get("platform"), str)
            and check["platform"].strip()
            and check["platform"] in allowed
        }

    @staticmethod
    def _platform_checkpoint_repair_targets(
        feedback: Mapping[str, Any] | None,
        target_platforms: list[str],
    ) -> set[str]:
        if not isinstance(feedback, Mapping):
            return set()
        candidates: list[Any] = []
        for key in ("repair_platforms", "missing_platforms", "invalid_platforms"):
            value = feedback.get(key)
            if isinstance(value, list):
                candidates.extend(value)
        supervision = feedback.get("supervision_report")
        if isinstance(supervision, Mapping):
            value = supervision.get("invalid_platforms")
            if isinstance(value, list):
                candidates.extend(value)
        copy_review = feedback.get("copy_review_feedback")
        if isinstance(copy_review, Mapping):
            issues = copy_review.get("blocking_issues")
            if isinstance(issues, list):
                candidates.extend(
                    issue.get("platform")
                    for issue in issues
                    if isinstance(issue, Mapping)
                )
        grounding_review = feedback.get("grounding_review_feedback")
        if isinstance(grounding_review, Mapping):
            checks = grounding_review.get("checks")
            if isinstance(checks, list):
                candidates.extend(
                    check.get("platform") for check in checks
                    if isinstance(check, Mapping)
                    and check.get("code") in _GROUNDING_PLATFORM_SCOPED_CODES
                )
        allowed = set(target_platforms)
        return {
            platform
            for platform in candidates
            if isinstance(platform, str) and platform in allowed
        }

    @staticmethod
    def _platform_topic_slot(
        platform: str,
        platform_plan: Mapping[str, Any] | None,
    ) -> str:
        plans = (
            platform_plan.get("platforms")
            if isinstance(platform_plan, Mapping)
            and isinstance(platform_plan.get("platforms"), Mapping)
            else None
        )
        spec = plans.get(platform) if isinstance(plans, Mapping) else None
        slot = spec.get("topic_slot") if isinstance(spec, Mapping) else None
        if isinstance(slot, str) and slot.strip():
            return slot.strip()
        return "micro_headline" if platform == "toutiao_micro" else "long_form"

    @staticmethod
    def _grounding_unfailed_draft_slots(
        inputs: Mapping[str, Any],
        feedback: Mapping[str, Any] | None,
    ) -> set[str]:
        all_slots = set(draft_review_slots(inputs))
        if len(all_slots) <= 1 or not isinstance(feedback, Mapping):
            return set()
        grounding_review = feedback.get("grounding_review_feedback")
        if not isinstance(grounding_review, Mapping):
            return set()
        checks = grounding_review.get("checks")
        if not isinstance(checks, list):
            return set()
        draft_checks = [
            check
            for check in checks
            if isinstance(check, Mapping)
            and check.get("surface") == "draft"
            and check.get("code")
            in {"COPY_GROUNDING_UNSUPPORTED", "COPY_GROUNDING_COVERAGE_MISSING"}
        ]
        if not draft_checks:
            return set()
        failed_slots: set[str] = set()
        for check in draft_checks:
            slot = check.get("topic_slot")
            if isinstance(slot, str) and slot in all_slots:
                failed_slots.add(slot)
            else:
                return set()
        blocking_issues = grounding_review.get("blocking_issues")
        if isinstance(blocking_issues, list):
            for issue in blocking_issues:
                if (
                    isinstance(issue, Mapping)
                    and issue.get("platform") == "draft"
                    and issue.get("severity") == "blocking"
                ):
                    loc = str(issue.get("location") or "")
                    matched = {slot for slot in all_slots if slot in loc}
                    failed_slots.update(matched)
        return all_slots - failed_slots

    @staticmethod
    def _restore_unfailed_draft_slots(
        content: dict[str, Any],
        old_content: Mapping[str, Any],
        unfailed_slots: set[str],
    ) -> dict[str, Any]:
        if not unfailed_slots:
            return content
        restored = deepcopy(content)
        old_norm = normalize_draft_content(old_content)
        if not isinstance(old_norm, Mapping):
            old_norm = old_content
        old_wrapped = (
            old_content.get("draft_copy")
            if isinstance(old_content.get("draft_copy"), Mapping)
            else None
        )
        new_wrapped = (
            restored.get("draft_copy")
            if isinstance(restored.get("draft_copy"), dict)
            else None
        )
        long_form_top_fields = (
            *_VISIBLE_POLICY_FIELDS,
            "dialogue",
            "working_title",
            "summary",
            "word_count_note",
        )
        for slot in unfailed_slots:
            if slot == "long_form":
                if "long_form" in old_content and _draft_has_body(old_content.get("long_form")):
                    restored["long_form"] = deepcopy(old_content["long_form"])
                elif _draft_has_body(old_norm.get("long_form")):
                    restored["long_form"] = deepcopy(old_norm["long_form"])
                else:
                    restored.pop("long_form", None)
                for field in long_form_top_fields:
                    if field in old_content:
                        restored[field] = deepcopy(old_content[field])
                    else:
                        restored.pop(field, None)
                if new_wrapped is not None:
                    for field in ("long_form", *long_form_top_fields):
                        if old_wrapped is not None and field in old_wrapped:
                            new_wrapped[field] = deepcopy(old_wrapped[field])
                        else:
                            new_wrapped.pop(field, None)
            elif slot == "micro_headline":
                if "micro_headline" in old_content and _draft_has_body(old_content.get("micro_headline")):
                    restored["micro_headline"] = deepcopy(old_content["micro_headline"])
                elif _draft_has_body(old_norm.get("micro_headline")):
                    restored["micro_headline"] = deepcopy(old_norm["micro_headline"])
                else:
                    restored.pop("micro_headline", None)
                for field in ("micro_headline_markdown",):
                    if field in old_content:
                        restored[field] = deepcopy(old_content[field])
                    else:
                        restored.pop(field, None)
                if new_wrapped is not None:
                    for field in ("micro_headline", "micro_headline_markdown"):
                        if old_wrapped is not None and field in old_wrapped:
                            new_wrapped[field] = deepcopy(old_wrapped[field])
                        else:
                            new_wrapped.pop(field, None)
        return restored

    @staticmethod
    def _platform_checkpoint_explicit_preserves(
        feedback: Mapping[str, Any] | None,
        target_platforms: list[str],
    ) -> set[str]:
        if not isinstance(feedback, Mapping) or (
            feedback.get("scope") != "platform_copy_repair"
            or feedback.get("source") != "scoped_platform_repair"
        ):
            return set()
        raw = feedback.get("preserve_platforms")
        if not isinstance(raw, list):
            return set()
        allowed = set(target_platforms)
        return {
            platform
            for platform in raw
            if isinstance(platform, str) and platform in allowed
        }

    @staticmethod
    def _platform_checkpoint_key(
        *,
        task: Mapping[str, Any],
        runtime: WorkflowRuntime,
        stage: StageRuntime,
        inputs: Mapping[str, dict[str, Any]],
        execution_rules: Mapping[str, Any] | None,
        platform: str,
    ) -> str:
        input_hashes: dict[str, str | None] = {}
        for name in (
            "approved_draft",
            "approved_topic",
            "approved_fact_pack_context",
            "target_platform",
            "platform_plan",
        ):
            artifact = inputs.get(name)
            if not isinstance(artifact, Mapping):
                input_hashes[name] = None
                continue
            content_hash = artifact.get("content_hash")
            if isinstance(content_hash, str) and content_hash.strip():
                input_hashes[name] = content_hash.strip()
                continue
            encoded_content = json.dumps(
                artifact.get("content"),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
            input_hashes[name] = sha256(encoded_content.encode("utf-8")).hexdigest()
        rules_hash = None
        if isinstance(execution_rules, Mapping):
            stable_execution_rules = deepcopy(dict(execution_rules))
            stable_execution_rules.pop("execution_epoch", None)
            encoded_rules = json.dumps(
                stable_execution_rules,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
            rules_hash = sha256(encoded_rules.encode("utf-8")).hexdigest()
        payload = {
            "schema_version": 1,
            "task_id": task.get("task_id"),
            "stage_id": stage.id,
            "platform": platform,
            "target_platforms": list(task.get("target_platforms", [])),
            "runtime_digest": runtime.runtime_digest,
            "execution_rules_hash": rules_hash,
            "input_hashes": input_hashes,
        }
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        return sha256(encoded.encode("utf-8")).hexdigest()

    @staticmethod
    def _scope_platform_rework_feedback(
        feedback: Mapping[str, Any] | None,
        platform: str,
    ) -> dict[str, Any] | None:
        if not isinstance(feedback, Mapping):
            return None
        scoped = deepcopy(dict(feedback))
        scoped["repair_platforms"] = [platform]
        scoped["missing_platforms"] = [platform]
        # 每个平台的子调用只看本平台的违规，否则 Agent 会把别平台的字数/锚点
        # 问题也当成自己的修复目标（eeb22ce7 的微头条与头条互相污染）。
        for container in (scoped, scoped.get("supervision_report")):
            if not isinstance(container, Mapping):
                continue
            for key in ("checks", "violations"):
                items = container.get(key)
                if not isinstance(items, list):
                    continue
                filtered_items = [
                    item
                    for item in items
                    if not isinstance(item, Mapping)
                    or item.get("platform") in (None, platform)
                ]
                if container is scoped:
                    scoped[key] = filtered_items
                else:
                    container[key] = filtered_items
        return scoped

    def _save_platform_checkpoint(
        self,
        task: Mapping[str, Any],
        stage: StageRuntime,
        inputs: Mapping[str, dict[str, Any]],
        content: dict[str, Any],
        *,
        evidence: list[Any],
    ) -> dict[str, Any]:
        parent_ids = list(
            dict.fromkeys(
                artifact["artifact_id"]
                for key, artifact in inputs.items()
                if isinstance(artifact, Mapping)
                and isinstance(artifact.get("artifact_id"), str)
                and not key.startswith("_enrichment_")
            )
        )
        return self._store.save_artifact(
            str(task["task_id"]),
            "platform_copy",
            content=content,
            producer_stage=stage.id,
            producer_agent=stage.owner,
            parent_ids=parent_ids,
            evidence=evidence,
        )

    @staticmethod
    def _normalize_platform_copy_output(
        task: Mapping[str, Any],
        stage: StageRuntime,
        inputs: Mapping[str, dict[str, Any]],
        result: dict[str, Any],
        *,
        rework_feedback: Mapping[str, Any] | None = None,
        apply_fallbacks: bool = True,
    ) -> dict[str, Any]:
        if stage.id != "platform_adaptation" or not isinstance(result, dict):
            return result
        artifacts = result.get("artifacts")
        if not isinstance(artifacts, dict):
            return result
        platform_copy = artifacts.get("platform_copy")
        if not isinstance(platform_copy, dict):
            return result
        target_platforms = task.get("target_platforms")
        if not isinstance(target_platforms, list):
            return result
        plan_artifact = inputs.get("platform_plan")
        platform_plan = (
            plan_artifact.get("content")
            if isinstance(plan_artifact, Mapping)
            and isinstance(plan_artifact.get("content"), Mapping)
            else None
        )
        generated_versions = Orchestrator._platform_versions(platform_copy, target_platforms)
        previous_artifact = inputs.get("previous_platform_copy")
        previous_content = (
            previous_artifact.get("content")
            if isinstance(previous_artifact, Mapping)
            and isinstance(previous_artifact.get("content"), Mapping)
            else {}
        )
        previous_versions = Orchestrator._platform_versions(
            previous_content, target_platforms
        )
        repair_platforms = {
            value
            for value in (
                rework_feedback.get("repair_platforms", [])
                if isinstance(rework_feedback, Mapping)
                else []
            )
            if isinstance(value, str) and value in target_platforms
        }
        preserve_platforms = {
            value
            for value in (
                rework_feedback.get("preserve_platforms", [])
                if isinstance(rework_feedback, Mapping)
                else []
            )
            if isinstance(value, str) and value in target_platforms
        }
        scoped_repair = bool(repair_platforms)
        platform_versions: dict[str, Any] = {}
        unchanged_platforms: set[str] = set()
        for platform in target_platforms:
            if not isinstance(platform, str):
                continue
            generated = generated_versions.get(platform)
            previous = previous_versions.get(platform)
            if platform in preserve_platforms:
                if Orchestrator._platform_version_has_body(previous):
                    platform_versions[platform] = deepcopy(previous)
                    unchanged_platforms.add(platform)
                continue
            if scoped_repair and platform not in repair_platforms:
                if Orchestrator._platform_version_has_body(previous):
                    platform_versions[platform] = deepcopy(previous)
                    unchanged_platforms.add(platform)
                continue
            if Orchestrator._platform_version_has_body(generated):
                platform_versions[platform] = deepcopy(generated)
            elif Orchestrator._platform_version_has_body(previous):
                platform_versions[platform] = deepcopy(previous)
        if (
            "toutiao_micro" in target_platforms
            and not Orchestrator._platform_version_has_body(
                platform_versions.get("toutiao_micro")
            )
        ):
            fallback_micro = Orchestrator._micro_headline_fallback(inputs, profile_id=task.get("profile_id", "general"))
            if fallback_micro is not None:
                platform_versions["toutiao_micro"] = fallback_micro
        if not platform_versions:
            return result
        if apply_fallbacks:
            platform_versions = {
                platform: (
                    deepcopy(version)
                    if platform in unchanged_platforms
                    else Orchestrator._ensure_platform_tags(platform, version, platform_plan, profile_id=task.get("profile_id", "general"))
                )
                for platform, version in platform_versions.items()
            }
            platform_versions = {
                platform: (
                    deepcopy(version)
                    if platform in unchanged_platforms
                    else Orchestrator._ensure_first_comment(platform, version)
                )
                for platform, version in platform_versions.items()
            }
        normalized = deepcopy(result)
        normalized_copy = normalized["artifacts"]["platform_copy"]
        normalized_copy["platform_versions"] = platform_versions
        if scoped_repair:
            normalized_copy["generated_platforms"] = [
                platform
                for platform in target_platforms
                if platform in repair_platforms and platform in platform_versions
            ]
        else:
            normalized_copy.setdefault("generated_platforms", list(platform_versions))
        normalized_copy.setdefault("status", "ready")
        return normalized

    @staticmethod
    def _platform_versions(
        content: Mapping[str, Any], target_platforms: list[Any]
    ) -> dict[str, Mapping[str, Any]]:
        versions = content.get("platform_versions")
        source = versions if isinstance(versions, Mapping) else content
        return {
            platform: source[platform]
            for platform in target_platforms
            if isinstance(platform, str) and isinstance(source.get(platform), Mapping)
        }

    @staticmethod
    def _platform_version_has_body(version: Any) -> bool:
        return isinstance(version, Mapping) and any(
            isinstance(version.get(field), str) and version[field].strip()
            for field in ("body", "content", "copy", "script")
        )

    @staticmethod
    def _ensure_platform_tags(
        platform: str, version: Any, platform_plan: Mapping[str, Any] | None = None, *, profile_id: str = "general"
    ) -> Any:
        if not isinstance(version, Mapping):
            return version
        normalized = normalize_platform_version_tags(platform, version, platform_plan)
        existing = normalized.get("tags")
        if isinstance(existing, list) and any(
            isinstance(tag, str) and tag.strip() for tag in existing
        ):
            return normalized
        if isinstance(existing, str) and existing.strip():
            return normalized
        title = next(
            (
                value.strip()
                for field in ("title", "headline", "short_title")
                if isinstance((value := normalized.get(field)), str) and value.strip()
            ),
            "",
        )
        body = next(
            (
                value.strip()
                for field in ("body", "content", "copy", "script", "description")
                if isinstance((value := normalized.get(field)), str) and value.strip()
            ),
            "",
        )
        source = f"{title} {body}"
        profile = load_profile(profile_id)
        tags: list[str] = [str(t) for t in (profile.get("default_tags") or []) if t][:1] or ["专业科普"]
        keyword_tags = tuple(
            (str(pair[0]), str(pair[1]))
            for pair in (profile.get("keyword_tags") or [])
            if isinstance(pair, (list, tuple)) and len(pair) == 2
        )
        for keyword, tag in keyword_tags:
            if keyword in source and tag not in tags:
                tags.append(tag)
            if len(tags) >= 4:
                break
        platform_defaults = dict(profile.get("platform_tags") or {})
        default_tag = platform_defaults.get(platform)
        if default_tag and default_tag not in tags and len(tags) < 4:
            tags.append(str(default_tag))
        enriched = dict(normalized)
        enriched["tags"] = tags[:4]
        enriched = normalize_platform_version_tags(platform, enriched, platform_plan)
        provided = normalized.get("publish_text")
        if isinstance(provided, str) and provided.strip():
            before = analyze_platform_version(platform, normalized, platform_plan, profile_id=profile_id)
            if provided.strip() == before["publish_text"]:
                enriched["publish_text"] = analyze_platform_version(
                    platform, enriched, platform_plan
                , profile_id=profile_id)["publish_text"]
        return enriched

    # 只有以下平台需要首评，其余平台默认跳过。
    _FIRST_COMMENT_REQUIRED = frozenset({
        "toutiao_long", "toutiao_micro", "douyin", "kuaishou", "bilibili",
        "baijiahao", "zhihu",
    })
    # 百家号/知乎从 v1.3 起属于严格合同：模型必须生成，缺失时交质检
    # 返工，不在编排层临时编造。旧批准包的兼容由首评组包明示跳过。
    _FIRST_COMMENT_STRICT_REQUIRED = frozenset({"baijiahao", "zhihu"})

    @staticmethod
    def _ensure_first_comment(platform: str, version: Any) -> Any:
        """Guarantee a first_comment field for platforms that require it.

        既有五个平台保留历史兜底；百家号/知乎不允许静默编造，
        缺失由平台内容合同显式拦截。
        """
        if not isinstance(version, Mapping):
            return version
        if platform not in Orchestrator._FIRST_COMMENT_REQUIRED:
            return version if isinstance(version, dict) else dict(version)
        existing = version.get("first_comment")
        if isinstance(existing, str) and existing.strip():
            return version if isinstance(version, dict) else dict(version)
        if platform in Orchestrator._FIRST_COMMENT_STRICT_REQUIRED:
            return version if isinstance(version, dict) else dict(version)
        # Build a fallback from title / body
        title = next(
            (
                value.strip()
                for field in ("title", "headline", "short_title")
                if isinstance((value := version.get(field)), str) and value.strip()
            ),
            "",
        )
        body = next(
            (
                value.strip()
                for field in ("body", "content", "copy", "script")
                if isinstance((value := version.get(field)), str) and value.strip()
            ),
            "",
        )
        if title:
            fallback = f"你身边有遇到过{title[:15]}的情况吗？评论区聊聊"
        elif body:
            fallback = "你在实际操作中遇到过类似问题吗？欢迎评论区交流"
        else:
            fallback = "你怎么看这个问题？欢迎留言讨论"
        enriched = dict(version)
        enriched["first_comment"] = fallback
        return enriched

    @staticmethod
    def _micro_headline_fallback(
        inputs: Mapping[str, dict[str, Any]],
        *, profile_id: str = "general",
    ) -> dict[str, Any] | None:
        """Keep a missing micro headline from blocking all completed platform copies."""
        approved_topic = inputs.get("approved_topic")
        approved_topic_content = (
            approved_topic.get("content")
            if isinstance(approved_topic, Mapping)
            and isinstance(approved_topic.get("content"), Mapping)
            else None
        )
        selected_topics = (
            approved_topic_content.get("selected_topics")
            if isinstance(approved_topic_content, Mapping)
            else None
        )
        micro_selection = (
            selected_topics.get("micro_headline")
            if isinstance(selected_topics, Mapping)
            else None
        )
        micro_topic = (
            micro_selection.get("selected_topic")
            if isinstance(micro_selection, Mapping)
            else None
        )
        if not isinstance(micro_topic, Mapping):
            micro_topic = (
                approved_topic_content.get("micro_headline_topic")
                if isinstance(approved_topic_content, Mapping)
                else None
            )
        if isinstance(micro_topic, Mapping):
            title = next(
                (
                    value.strip()
                    for field in ("title", "topic", "research_direction")
                    if isinstance((value := micro_topic.get(field)), str)
                    and value.strip()
                ),
                "",
            )
            angle = next(
                (
                    value.strip()
                    for field in ("angle", "entry_angle", "reader_value")
                    if isinstance((value := micro_topic.get(field)), str)
                    and value.strip()
                ),
                "",
            )
            if title:
                risk = str(micro_topic.get("risk_boundary") or "").strip()
                audience = str(micro_topic.get("target_audience") or "").strip()
                mf = load_profile(profile_id).get("micro_fallback") or {}
                body_parts = [
                    title,
                    f"【风险提醒】{angle}" if angle else str(mf.get("risk_line") or ""),
                    f"重点提醒人群：{audience}" if audience else str(mf.get("audience_line") or ""),
                    str(mf.get("guide_line") or ""),
                ]
                if risk:
                    body_parts.append(f"风险底线提示：{risk}")
                return Orchestrator._ensure_platform_tags(
                    "toutiao_micro",
                    {
                        "title": title[:40].rstrip("，。；：！？"),
                        "body": "\n\n".join(body_parts),
                        "first_comment": f"针对【{title[:20]}】，大家在实际操作中踩过什么坑？欢迎评论区交流讨论！",
                        "copy_kind": "micro_post",
                        "status": "ready",
                        "generation_notice": (
                            "微头条已按已确认的独立微头条选题补齐，未从长文直接压缩。"
                        ),
                    },
                 profile_id=profile_id)

        approved_draft = inputs.get("approved_draft")
        content = (
            approved_draft.get("content")
            if isinstance(approved_draft, Mapping)
            and isinstance(approved_draft.get("content"), Mapping)
            else None
        )
        if not isinstance(content, Mapping):
            return None
        title = next(
            (
                value.strip()
                for field in ("title", "working_title", "headline")
                if isinstance((value := content.get(field)), str) and value.strip()
            ),
            str((load_profile(profile_id).get("micro_fallback") or {}).get("missing_title") or "本期事项，先核对再行动"),
        )
        raw_body = next(
            (
                value.strip()
                for field in ("body", "content", "copy", "draft")
                if isinstance((value := content.get(field)), str) and value.strip()
            ),
            "",
        )
        compact_body = " ".join(raw_body.split())
        if not compact_body:
            return None
        excerpt = compact_body[:360]
        last_sentence = max(excerpt.rfind(mark) for mark in "。！？；")
        if last_sentence >= 100:
            excerpt = excerpt[: last_sentence + 1]
        micro_title = title[:30].rstrip("，。；：！？")
        return Orchestrator._ensure_platform_tags(
            "toutiao_micro",
            {
                "title": micro_title,
                "body": (
                    f"{micro_title}\n\n{excerpt}\n\n"
                    + str((load_profile(profile_id).get("micro_fallback") or {}).get("authority_line") or "")
                ),
                "first_comment": str((load_profile(profile_id).get("micro_fallback") or {}).get("comment_prompt") or "欢迎留言讨论"),
                "copy_kind": "micro_post",
                "status": "ready",
                "generation_notice": "微头条由已通过初稿提炼生成，未新增未经核验的事实。",
            },
         profile_id=profile_id)

    @classmethod
    def _platform_copy_fallback_for_missing_micro(
        cls,
        task: Mapping[str, Any],
        stage: StageRuntime,
        inputs: Mapping[str, dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Resume six completed copies locally when only a micro headline is missing."""
        if stage.id != "platform_adaptation":
            return None
        target_platforms = task.get("target_platforms")
        previous_artifact = inputs.get("previous_platform_copy")
        previous_content = (
            previous_artifact.get("content")
            if isinstance(previous_artifact, Mapping)
            and isinstance(previous_artifact.get("content"), Mapping)
            else None
        )
        if not isinstance(target_platforms, list) or not isinstance(
            previous_content, Mapping
        ):
            return None
        versions = cls._platform_versions(previous_content, target_platforms)
        missing = [
            platform
            for platform in target_platforms
            if isinstance(platform, str)
            and not cls._platform_version_has_body(versions.get(platform))
        ]
        if missing != ["toutiao_micro"]:
            return None
        micro = cls._micro_headline_fallback(inputs, profile_id=task.get("profile_id", "general"))
        if micro is None:
            return None
        recovered_versions = deepcopy(versions)
        recovered_versions["toutiao_micro"] = micro
        return {
            "artifacts": {
                "platform_copy": {
                    "status": "ready",
                    "platform_versions": recovered_versions,
                    "generated_platforms": list(recovered_versions),
                    "generation_notice": (
                        "微头条缺失时已由通过的初稿本地提炼补齐；"
                        "其他平台版本保持原样。"
                    ),
                }
            },
            "evidence": [
                {
                    "fallback": "micro_headline_from_approved_draft",
                    "preserved_platforms": [
                        platform
                        for platform in target_platforms
                        if platform != "toutiao_micro"
                    ],
                }
            ],
        }

    @classmethod
    def _missing_platform_rework_feedback(
        cls,
        task: Mapping[str, Any],
        stage: StageRuntime,
        inputs: Mapping[str, dict[str, Any]],
    ) -> dict[str, Any] | None:
        if stage.id != "platform_adaptation":
            return None
        previous_artifact = inputs.get("previous_platform_copy")
        previous_content = (
            previous_artifact.get("content")
            if isinstance(previous_artifact, Mapping)
            and isinstance(previous_artifact.get("content"), Mapping)
            else None
        )
        target_platforms = task.get("target_platforms")
        if not isinstance(previous_content, Mapping) or not isinstance(
            target_platforms, list
        ):
            return None
        versions = cls._platform_versions(previous_content, target_platforms)
        missing = [
            platform
            for platform in target_platforms
            if isinstance(platform, str)
            and not cls._platform_version_has_body(versions.get(platform))
        ]
        if not missing:
            return None
        preserved = [
            platform
            for platform in target_platforms
            if isinstance(platform, str) and platform not in missing
        ]
        return {
            "target_stage": stage.id,
            "instruction": (
                f"上次平台适配遗漏了 {', '.join(missing)}。"
                "请只补齐遗漏平台的 title、body 和 first_comment；"
                "其他平台已有版本必须保留，不得置空或改写。"
            ),
            "missing_platforms": missing,
            "preserve_platforms": preserved,
        }

    # 返修额度按 (task, stage, epoch, error_fingerprint) 同码计数发放
    # （state_store.commit_stage_auto_rework）。对白码与篇幅码本质是同一类
    # 「平台文案契约」失败，必须共用一个预算指纹：否则两种码交替失败时各拿
    # 满 2 次返修额度，同一阶段总尝试可到 5 次，突破「初始 1 + 返修 2」边界。
    # 预算指纹沿用拆码前的历史指纹 PLATFORM_COPY_LENGTH_INVALID：state_store
    # 按 fingerprint 精确相等统计历史失败，换新指纹会让升级前已耗尽的旧任务
    # 重新拿到满额返修（2026-10-13 验收实测三次不阻断）。精确 reason_code 由
    # error_payload / events 承载，诊断不依赖指纹字符串。
    _COPY_CONTRACT_REWORK_CODES = frozenset(
        {"PLATFORM_COPY_LENGTH_INVALID", "PLATFORM_DIALOGUE_INVALID"}
    )
    _COPY_CONTRACT_BUDGET_CODE = "PLATFORM_COPY_LENGTH_INVALID"

    @classmethod
    def _supervision_error_fingerprint(cls, stage_id: str, reason_code: str) -> str:
        budget_code = (
            cls._COPY_CONTRACT_BUDGET_CODE
            if reason_code in cls._COPY_CONTRACT_REWORK_CODES
            else reason_code
        )
        return f"supervisor:{stage_id}:{budget_code}"

    def _schedule_supervision_rework(
        self,
        *,
        task: dict[str, Any],
        stage: StageRuntime,
        run: dict[str, Any],
        output_ids: list[str],
        supervision: dict[str, Any],
        report_artifact_id: str,
    ) -> dict[str, Any]:
        reason_code = supervision["reason_code"]
        error_fingerprint = self._supervision_error_fingerprint(stage.id, reason_code)
        rework_stage = supervision.get("rework_stage")
        if not isinstance(rework_stage, str) or not rework_stage.strip():
            rework_stage = stage.id
        # 同型缺陷分布：确定性检查一次点全，这里把清单带进错误留痕与事件，
        # 便于事后判「这轮到底解析出多少个平台」而不是只看第一条。
        pending_platforms = sorted(
            self._grounding_pending_repair_platforms(supervision, task.get("target_platforms"))
        )
        committed = self._store.commit_stage_auto_rework(
            run["stage_run_id"],
            lease_owner=self._lease_owner,
            error_fingerprint=error_fingerprint,
            max_auto_reworks=supervision["retry_limit"],
            output_artifact_ids=output_ids,
            next_stage=rework_stage,
            error_payload={
                "code": reason_code,
                "message": supervision["message"],
                "report_artifact_id": report_artifact_id,
                "pending_repair_platforms": pending_platforms,
            },
        )
        # ── FIX: 回退到不同阶段时，为目标阶段分配新 epoch ──
        # 防止 reconcile_succeeded_stage_run 用旧 epoch 发现已有
        # succeeded 记录而跳过重新执行。
        if (
            rework_stage != stage.id
            and committed["status"] == "failed"
        ):
            new_epoch = self._store.next_stage_execution_epoch(
                task["task_id"], rework_stage
            )
            self._stage_execution_epochs[rework_stage] = new_epoch
        self._store.record_error(
            task["task_id"],
            category="stage_supervision",
            code=reason_code,
            severity="high" if committed["status"] == "blocked" else "medium",
            stage_id=stage.id,
            agent_id="supervisor",
            message=supervision["message"],
            retryable=True,
            idempotent=True,
            evidence=(
                {
                    "error_fingerprint": error_fingerprint,
                    "report_artifact_id": report_artifact_id,
                },
            ),
        )
        self._store.append_event(
            task["task_id"],
            "supervision.auto_rework_scheduled",
            {
                "stage_id": stage.id,
                "execution_epoch": run["execution_epoch"],
                "reason_code": reason_code,
                "rework_stage": rework_stage,
                "report_artifact_id": report_artifact_id,
                "stage_run_status": committed["status"],
                "pending_repair_platforms": pending_platforms,
            },
            actor="supervisor",
        )
        return {
            "status": "advanced" if committed["status"] == "failed" else "blocked",
            "stage_id": stage.id,
            "next_stage": rework_stage if committed["status"] == "failed" else None,
            "stage_run": committed,
            "supervision": supervision,
        }

    def _block_for_supervision(
        self,
        *,
        task: dict[str, Any],
        stage: StageRuntime,
        run: dict[str, Any],
        output_ids: list[str],
        supervision: dict[str, Any],
        report_artifact_id: str,
        code: str | None = None,
    ) -> dict[str, Any]:
        reason_code = code or supervision["reason_code"]
        error_fingerprint = self._supervision_error_fingerprint(stage.id, reason_code)
        committed = self._store.commit_stage_failure(
            run["stage_run_id"],
            lease_owner=self._lease_owner,
            error_fingerprint=error_fingerprint,
            retryable=False,
            output_artifact_ids=output_ids,
            error_payload={
                "code": reason_code,
                "message": supervision["message"],
                "report_artifact_id": report_artifact_id,
            },
        )
        self._store.record_error(
            task["task_id"],
            category="stage_supervision",
            code=reason_code,
            severity="high",
            stage_id=stage.id,
            agent_id="supervisor",
            message=supervision["message"],
            retryable=False,
            idempotent=True,
            evidence=(
                {
                    "error_fingerprint": error_fingerprint,
                    "report_artifact_id": report_artifact_id,
                },
            ),
        )
        self._store.append_event(
            task["task_id"],
            "supervision.stage_blocked",
            {
                "stage_id": stage.id,
                "execution_epoch": run["execution_epoch"],
                "reason_code": reason_code,
                "report_artifact_id": report_artifact_id,
            },
            actor="supervisor",
        )
        return {
            "status": "blocked",
            "stage_id": stage.id,
            "stage_run": committed,
            "supervision": supervision,
        }

    def _enrich_publication_history(
        self, stage: StageRuntime, result: dict[str, Any], *, include_performance: bool = True
    ) -> dict[str, Any]:
        if self._publication_history_provider is None:
            return result
        if not isinstance(result, dict):
            raise ValueError("执行器结果必须是对象")
        history = self._publication_history_provider()
        if not isinstance(history, dict):
            raise ValueError("publication_history_provider 必须返回对象")
        enriched = deepcopy(result)
        artifacts = enriched.get("artifacts")
        if not isinstance(artifacts, dict):
            raise ValueError("执行器结果必须包含 artifacts 对象")
        if stage.id == "intake":
            task_brief = artifacts.get("task_brief")
            if not isinstance(task_brief, dict):
                raise ValueError("任务受理产物必须是对象")
            model_context = history.get("model_context")
            if not isinstance(model_context, dict):
                raise ValueError("publication_history 缺少 model_context")
            task_brief["publication_history"] = deepcopy(model_context)
        elif stage.id == "topic_research":
            topic_brief = artifacts.get("topic_brief")
            if not isinstance(topic_brief, dict):
                raise ValueError("选题简报产物必须是对象")
            topic_brief = annotate_topic_brief(topic_brief, history)
            if include_performance:
                from tax_agents.topic_performance import annotate_topic_performance

                topic_brief = annotate_topic_performance(topic_brief)
            artifacts["topic_brief"] = topic_brief
        return enriched

    def _topic_fallback_for_previous_model_timeout(
        self,
        task: Mapping[str, Any],
        stage: StageRuntime,
        inputs: Mapping[str, dict[str, Any]],
    ) -> dict[str, Any] | None:
        if stage.id != "topic_research":
            return None
        execution_epoch = task.get("execution_epoch")
        if isinstance(execution_epoch, bool) or not isinstance(execution_epoch, int):
            return None
        for run in reversed(self._store.list_stage_runs(task["task_id"])):
            if (
                run.get("stage_id") != stage.id
                or run.get("execution_epoch") != execution_epoch
            ):
                continue
            error = run.get("error")
            payload = error.get("payload") if isinstance(error, Mapping) else None
            if isinstance(payload, Mapping) and payload.get("code") == "MODEL_TIMEOUT":
                return self._topic_fallback_for_model_error(
                    stage, inputs, "MODEL_TIMEOUT"
                )
        return None

    @staticmethod
    def _topic_fallback_for_model_error(
        stage: StageRuntime,
        inputs: Mapping[str, dict[str, Any]],
        error_code: str,
    ) -> dict[str, Any] | None:
        if stage.id != "topic_research":
            return None
        task_brief = inputs.get("task_brief", {}).get("content")
        if not has_reference_document(task_brief):
            return None
        fallback = ensure_document_topic_outputs(
            {
                "artifacts": {
                    "topic_brief": {"status": "blocked"},
                    "source_candidates": [],
                }
            },
            task_brief,
        )
        topic_brief = fallback["artifacts"]["topic_brief"]
        if not has_topic_candidates(topic_brief):
            return None
        topic_brief["model_status"] = error_code
        topic_brief["generation_notice"] = (
            "选题模型本轮未在时限内返回，系统已依据上传 MD 的已解析摘要生成候选；"
            "系统会自动选择默认选题，并在最终总审前保留事实核查与风险边界。"
        )
        fallback["evidence"] = [
            {
                "generation_mode": "document_summary_fallback",
                "model_error_code": error_code,
            }
        ]
        return fallback

    def _save_stage_outputs(
        self,
        task: dict[str, Any],
        stage: StageRuntime,
        inputs: dict[str, dict[str, Any]],
        result: dict[str, Any],
    ) -> list[str]:
        with self._store.transaction():
            return self._save_stage_outputs_locked(task, stage, inputs, result)

    def _save_stage_outputs_locked(
        self,
        task: dict[str, Any],
        stage: StageRuntime,
        inputs: dict[str, dict[str, Any]],
        result: dict[str, Any],
    ) -> list[str]:
        if not isinstance(result, dict):
            raise ValueError("执行器结果必须是对象")
        artifacts = result.get("artifacts")
        if not isinstance(artifacts, dict):
            raise ValueError("执行器结果必须包含 artifacts 对象")
        expected_outputs = set(stage.produces)
        if set(artifacts) != expected_outputs:
            raise ValueError("执行器输出 artifact 与阶段契约不一致")
        evidence = result.get("evidence", ())
        parent_ids = [
            artifact["artifact_id"]
            for key, artifact in inputs.items()
            if isinstance(artifact, dict)
            and "artifact_id" in artifact
            and not key.startswith("_enrichment_")
        ]
        output_ids: list[str] = []
        for artifact_type in stage.produces:
            content = artifacts[artifact_type]
            if stage.id == "draft" and artifact_type == "draft_copy" and isinstance(content, dict):
                inherited = inputs.get("_enrichment_draft_rework_constraints")
                if isinstance(inherited, Mapping) and inherited:
                    content = deepcopy(content)
                    content["_draft_rework_constraints"] = deepcopy(dict(inherited))
                # Keep a repair instruction with the exact draft it produced, rather
                # than retaining an active task-wide feedback after the repair ends.
                feedback = self._store.get_active_artifact(task["task_id"], "human_rework_feedback")
                if (isinstance(feedback, dict)
                    and isinstance(feedback.get("content"), dict)
                    and feedback["content"].get("target_stage") == "draft"
                    and feedback["content"].get("execution_epoch", task.get("execution_epoch")) == task.get("execution_epoch")):
                    content = deepcopy(content)
                    content.setdefault("_draft_rework_constraints", {}).update({
                        "feedback_artifact_id": feedback["artifact_id"],
                        "execution_epoch": task.get("execution_epoch"),
                        "feedback": deepcopy(feedback["content"]),
                    })
                report = self._store.get_active_artifact(task["task_id"], "supervision_report")
                grounding_feedback = self._grounding_rework_feedback(task, "draft", report)
                if grounding_feedback is not None:
                    content = deepcopy(content)
                    constraints = content.setdefault("_draft_rework_constraints", {})
                    constraints["grounding_review_feedback"] = grounding_feedback
                    plan_artifact = self._store.get_active_artifact(
                        task["task_id"], "grounding_rework_execution_plan"
                    )
                    plan = (
                        plan_artifact.get("content")
                        if isinstance(plan_artifact, Mapping)
                        else None
                    )
                    old_draft_id = (
                        plan.get("previous_approved_draft_artifact_id")
                        if isinstance(plan, Mapping)
                        and plan.get("task_execution_epoch") == task.get("execution_epoch")
                        else None
                    )
                    old_draft = (
                        self._store.get_artifact(old_draft_id)
                        if isinstance(old_draft_id, str)
                        else None
                    )
                    old_content = (
                        old_draft.get("content")
                        if isinstance(old_draft, Mapping)
                        and isinstance(old_draft.get("content"), Mapping)
                        else None
                    )
                    if isinstance(old_content, Mapping):
                        unfailed_slots = self._grounding_unfailed_draft_slots(
                            {"approved_draft": old_draft},
                            {"grounding_review_feedback": grounding_feedback},
                        )
                        content = self._restore_unfailed_draft_slots(
                            content,
                            old_content,
                            unfailed_slots,
                        )
            artifact = self._store.save_artifact(
                task["task_id"],
                artifact_type,
                content=content,
                producer_stage=stage.id,
                producer_agent=stage.owner,
                parent_ids=parent_ids,
                evidence=evidence,
            )
            output_ids.append(artifact["artifact_id"])
        return output_ids

    @staticmethod
    def _error_fingerprint(stage_id: str, exc: Exception) -> str:
        fingerprint_key = getattr(exc, "fingerprint_key", None)
        if not isinstance(fingerprint_key, str) or not fingerprint_key.strip():
            error_code = getattr(exc, "code", None)
            fingerprint_key = (
                error_code
                if isinstance(error_code, str) and error_code.strip()
                else str(exc)
            )
        payload = (
            f"{stage_id}:{type(exc).__name__}:{fingerprint_key.strip()}"
        )
        return sha256(payload.encode("utf-8")).hexdigest()

    def _stage_retry_scope(
        self,
        task: Mapping[str, Any],
        stage: StageRuntime,
        inputs: Mapping[str, dict[str, Any]],
    ) -> str:
        """Bind retry accounting to current inputs and explicit human action."""
        input_bindings: dict[str, dict[str, Any]] = {}
        for artifact_type, artifact in sorted(inputs.items()):
            if artifact_type.startswith("_enrichment_") or not isinstance(
                artifact, Mapping
            ):
                continue
            scope_artifact = self._retry_scope_artifact(
                stage.id, artifact_type, artifact
            )
            input_bindings[artifact_type] = {
                "artifact_id": scope_artifact.get("artifact_id"),
                "content_hash": scope_artifact.get("content_hash"),
            }
        authorization = self._validated_stage_retry_authorization(
            task, stage, inputs
        )
        payload = {
            "stage_id": stage.id,
            "inputs": input_bindings,
            "authorization": (
                self._retry_authorization_scope_binding(stage.id, authorization)
                if isinstance(authorization, Mapping)
                else None
            ),
        }
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        return f"sha256:{sha256(encoded.encode('utf-8')).hexdigest()}"

    @staticmethod
    def _retry_authorization_scope_binding(
        stage_id: str, authorization: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        """Use stable authorization semantics, never a replaceable artifact id."""
        content = authorization.get("content")
        if not isinstance(content, Mapping):
            return {}
        if stage_id == "safe_fill":
            if authorization.get("artifact_type") == (
                "safe_fill_authorization_bundle"
            ):
                skip_authorization = content.get("skip_authorization")
                retry_authorization = content.get("retry_authorization")
                return {
                    "platform_fill_skip_confirmation": (
                        Orchestrator._retry_authorization_scope_binding(
                            stage_id, skip_authorization
                        )
                        if isinstance(skip_authorization, Mapping)
                        else None
                    ),
                    "platform_fill_retry_confirmation": (
                        Orchestrator._retry_authorization_scope_binding(
                            stage_id, retry_authorization
                        )
                        if isinstance(retry_authorization, Mapping)
                        else None
                    ),
                }
            if authorization.get("artifact_type") == (
                "platform_fill_skip_confirmation"
            ):
                skips = content.get("skips")
                normalized_skips = {
                    platform: {
                        key: entry.get(key)
                        for key in (
                            "platform",
                            "reason",
                            "confirmed_by",
                            "approved_artifact_id",
                            "approved_content_hash",
                            "platform_fill_payload_hash",
                        )
                    }
                    for platform, entry in sorted(
                        skips.items() if isinstance(skips, Mapping) else ()
                    )
                    if isinstance(platform, str) and isinstance(entry, Mapping)
                }
                return {
                    "approved_artifact_id": content.get("approved_artifact_id"),
                    "approved_content_hash": content.get(
                        "approved_content_hash"
                    ),
                    "target_platforms": content.get("target_platforms"),
                    "skips": normalized_skips,
                }
            keys = (
                "platform",
                "approved_artifact_id",
                "approved_content_hash",
                "platform_fill_payload_hash",
                "operation_id",
                "operation_key",
            )
            return {key: content.get(key) for key in keys}
        if stage_id == "fill_verify":
            confirmations = content.get("confirmations")
            normalized_confirmations = {
                platform: {
                    key: entry.get(key)
                    for key in (
                        "platform",
                        "approved_artifact_id",
                        "approved_content_hash",
                        "platform_fill_payload_hash",
                        "operation_id",
                        "operation_key",
                        "target_ref",
                        "source_pending_verification_id",
                    )
                }
                for platform, entry in sorted(
                    confirmations.items()
                    if isinstance(confirmations, Mapping)
                    else ()
                )
                if isinstance(platform, str) and isinstance(entry, Mapping)
            }
            return {
                "approved_artifact_id": content.get("approved_artifact_id"),
                "approved_content_hash": content.get("approved_content_hash"),
                "filled_artifact_id": content.get("filled_artifact_id"),
                "confirmations": normalized_confirmations,
            }
        keys = (
            "platform",
            "package_artifact_id",
            "package_content_hash",
            "operation_id",
            "operation_key",
            "source_operation_input_artifact_id",
            "source_operation_input_content_hash",
            "authorized_platforms",
        )
        return {key: content.get(key) for key in keys}

    def _validated_stage_retry_authorization(
        self,
        task: Mapping[str, Any],
        stage: StageRuntime,
        inputs: Mapping[str, dict[str, Any]],
    ) -> Mapping[str, Any] | None:
        task_id = task.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            return None
        skip_authorization: Mapping[str, Any] | None = None
        if stage.id == "safe_fill":
            candidate_skip = self._store.get_active_artifact(
                task_id, "platform_fill_skip_confirmation"
            )
            approved = inputs.get("approved_delivery_package")
            if current_platform_fill_skips(
                task=task,
                approved=approved,
                confirmation=candidate_skip,
            ):
                skip_authorization = candidate_skip
        authorization_type = {
            "safe_fill": "platform_fill_retry_confirmation",
            "fill_verify": "platform_verification_confirmation",
            "first_comment_fill": "first_comment_retry_authorization",
        }.get(stage.id)
        if authorization_type is None:
            return None
        authorization = self._store.get_active_artifact(
            task_id, authorization_type
        )
        if not isinstance(authorization, Mapping):
            return skip_authorization
        expected_stage = {
            "safe_fill": "safe_fill",
            "fill_verify": "fill_verify",
            "first_comment_fill": "first_comment_fill",
        }[stage.id]
        if not (
            authorization.get("task_id") == task_id
            and authorization.get("artifact_type") == authorization_type
            and authorization.get("status") == "active"
            and authorization.get("producer_stage") == expected_stage
            and authorization.get("producer_agent") == "human"
        ):
            return skip_authorization
        if stage.id == "safe_fill":
            valid = self._safe_fill_retry_authorization_is_current(
                task, inputs, authorization
            )
        elif stage.id == "fill_verify":
            valid = self._fill_verify_authorization_is_current(
                task, inputs, authorization
            )
        else:
            valid = self._first_comment_authorization_is_current(
                task, inputs, authorization
            )
        if stage.id == "safe_fill":
            retry_authorization = authorization if valid else None
            if skip_authorization is not None and retry_authorization is not None:
                return {
                    "artifact_type": "safe_fill_authorization_bundle",
                    "content": {
                        "skip_authorization": skip_authorization,
                        "retry_authorization": retry_authorization,
                    },
                }
            return retry_authorization or skip_authorization
        return authorization if valid else None

    def _safe_fill_retry_authorization_is_current(
        self,
        task: Mapping[str, Any],
        inputs: Mapping[str, dict[str, Any]],
        authorization: Mapping[str, Any],
    ) -> bool:
        approved = inputs.get("approved_delivery_package")
        content = authorization.get("content")
        parents = authorization.get("parent_ids")
        approved_content = approved.get("content") if isinstance(approved, Mapping) else None
        if not (
            isinstance(approved, Mapping)
            and isinstance(approved_content, Mapping)
            and isinstance(content, Mapping)
            and isinstance(parents, list)
            and approved.get("artifact_id") in parents
            and content.get("approved_artifact_id") == approved.get("artifact_id")
            and content.get("approved_content_hash") == approved.get("content_hash")
        ):
            return False
        platform = content.get("platform")
        if not (
            isinstance(platform, str)
            and platform in task.get("target_platforms", [])
            and isinstance(content.get("evidence"), str)
            and content["evidence"].strip()
            and isinstance(content.get("confirmed_by"), str)
            and content["confirmed_by"].strip()
        ):
            return False
        try:
            expected_payload_hash = platform_fill_payload_hash(
                approved_content, platform
            )
        except ValueError:
            return False
        if content.get("platform_fill_payload_hash") != expected_payload_hash:
            return False
        operation = self._bound_authorization_operation(task["task_id"], content)
        return self._operation_is_current_for_platform(
            operation,
            approved=approved,
            platform=platform,
            expected_payload_hash=expected_payload_hash,
            require_payload_metadata=True,
        )

    def _fill_verify_authorization_is_current(
        self,
        task: Mapping[str, Any],
        inputs: Mapping[str, dict[str, Any]],
        authorization: Mapping[str, Any],
    ) -> bool:
        approved = inputs.get("approved_delivery_package")
        filled = inputs.get("filled_draft")
        content = authorization.get("content")
        parents = authorization.get("parent_ids")
        approved_content = approved.get("content") if isinstance(approved, Mapping) else None
        confirmations = content.get("confirmations") if isinstance(content, Mapping) else None
        pending = self._store.get_active_artifact(
            task["task_id"], "fill_verification"
        )
        pending_content = pending.get("content") if isinstance(pending, Mapping) else None
        if not (
            isinstance(approved, Mapping)
            and isinstance(filled, Mapping)
            and isinstance(approved_content, Mapping)
            and isinstance(content, Mapping)
            and content.get("verification_source") == "human"
            and content.get("approved_artifact_id") == approved.get("artifact_id")
            and content.get("approved_content_hash") == approved.get("content_hash")
            and content.get("filled_artifact_id") == filled.get("artifact_id")
            and isinstance(parents, list)
            and approved.get("artifact_id") in parents
            and filled.get("artifact_id") in parents
            and isinstance(pending, Mapping)
            and pending.get("artifact_id") in parents
            and isinstance(pending_content, Mapping)
            and pending_content.get("status") == "needs_human_confirmation"
            and pending_content.get("approved_artifact_id")
            == approved.get("artifact_id")
            and pending_content.get("approved_content_hash")
            == approved.get("content_hash")
            and pending_content.get("filled_artifact_id") == filled.get("artifact_id")
            and isinstance(confirmations, Mapping)
            and bool(confirmations)
        ):
            return False
        binds_current_pending = False
        for platform, entry in confirmations.items():
            if not (
                isinstance(platform, str)
                and platform in task.get("target_platforms", [])
                and isinstance(entry, Mapping)
                and entry.get("platform") == platform
                and entry.get("verification_source") == "human"
                and isinstance(entry.get("evidence"), str)
                and entry["evidence"].strip()
                and isinstance(entry.get("confirmed_by"), str)
                and entry["confirmed_by"].strip()
                and entry.get("approved_artifact_id") == approved.get("artifact_id")
                and entry.get("approved_content_hash") == approved.get("content_hash")
            ):
                return False
            try:
                expected_payload_hash = platform_fill_payload_hash(
                    approved_content, platform
                )
            except ValueError:
                return False
            if entry.get("platform_fill_payload_hash") != expected_payload_hash:
                return False
            operation = self._bound_authorization_operation(task["task_id"], entry)
            if not self._operation_is_current_for_platform(
                operation,
                approved=approved,
                platform=platform,
                expected_payload_hash=expected_payload_hash,
                require_payload_metadata=True,
            ):
                return False
            if operation.get("status") not in {"applied", "reconciled"}:
                return False
            evidence = (
                operation.get("receipt")
                if operation.get("status") == "applied"
                else operation.get("probe")
            )
            if not (
                isinstance(evidence, Mapping)
                and evidence.get("target_ref") == entry.get("target_ref")
            ):
                return False
            source_pending_id = entry.get("source_pending_verification_id")
            if source_pending_id == pending.get("artifact_id"):
                binds_current_pending = True
            if not self._pending_verification_binds_entry(
                task_id=task["task_id"],
                source_pending_id=source_pending_id,
                approved=approved,
                filled=filled,
                platform=platform,
                entry=entry,
            ):
                return False
        return binds_current_pending

    def _pending_verification_binds_entry(
        self,
        *,
        task_id: str,
        source_pending_id: Any,
        approved: Mapping[str, Any],
        filled: Mapping[str, Any],
        platform: str,
        entry: Mapping[str, Any],
    ) -> bool:
        if not isinstance(source_pending_id, str) or not source_pending_id:
            return False
        try:
            source_pending = self._store.get_artifact(source_pending_id)
        except KeyError:
            return False
        content = source_pending.get("content")
        parents = source_pending.get("parent_ids")
        unknown = content.get("unknown_platforms") if isinstance(content, Mapping) else None
        operation_ids = content.get("operation_ids") if isinstance(content, Mapping) else None
        operation_keys = content.get("operation_keys") if isinstance(content, Mapping) else None
        target_refs = content.get("target_refs") if isinstance(content, Mapping) else None
        return bool(
            source_pending.get("task_id") == task_id
            and source_pending.get("artifact_type") == "fill_verification"
            and isinstance(content, Mapping)
            and content.get("status") == "needs_human_confirmation"
            and content.get("verified") is False
            and content.get("approved_artifact_id") == approved.get("artifact_id")
            and content.get("approved_content_hash") == approved.get("content_hash")
            and content.get("filled_artifact_id") == filled.get("artifact_id")
            and isinstance(unknown, Mapping)
            and platform in unknown
            and isinstance(operation_ids, Mapping)
            and operation_ids.get(platform) == entry.get("operation_id")
            and isinstance(operation_keys, Mapping)
            and operation_keys.get(platform) == entry.get("operation_key")
            and isinstance(target_refs, Mapping)
            and target_refs.get(platform) == entry.get("target_ref")
            and isinstance(parents, list)
            and approved.get("artifact_id") in parents
            and filled.get("artifact_id") in parents
        )

    def _first_comment_authorization_is_current(
        self,
        task: Mapping[str, Any],
        inputs: Mapping[str, dict[str, Any]],
        authorization: Mapping[str, Any],
    ) -> bool:
        package = inputs.get("first_comment_package")
        content = authorization.get("content")
        parents = authorization.get("parent_ids")
        package_content = package.get("content") if isinstance(package, Mapping) else None
        targets = package_content.get("target_platforms") if isinstance(package_content, Mapping) else None
        if not (
            isinstance(package, Mapping)
            and isinstance(content, Mapping)
            and isinstance(parents, list)
            and package.get("artifact_id") in parents
            and content.get("package_artifact_id") == package.get("artifact_id")
            and content.get("package_content_hash") == package.get("content_hash")
            and isinstance(targets, list)
        ):
            return False
        platform = content.get("platform")
        if not (
            isinstance(platform, str)
            and platform in targets
            and platform in task.get("target_platforms", [])
            and content.get("authorized_platforms") == [platform]
            and isinstance(content.get("authorized_by"), str)
            and content["authorized_by"].strip()
        ):
            return False
        operation = self._bound_authorization_operation(task["task_id"], content)
        package_bindings = self._first_comment_package_bindings(package)
        if not (
            isinstance(operation, Mapping)
            and operation.get("stage_id") == "first_comment_fill"
            and operation.get("status") == "blocked"
            and content.get("source_operation_input_artifact_id")
            == operation.get("input_artifact_id")
            and content.get("source_operation_input_content_hash")
            == operation.get("input_content_hash")
            and (
                operation.get("input_artifact_id"),
                operation.get("input_content_hash"),
            )
            in package_bindings
        ):
            return False
        receipt = operation.get("receipt")
        results = receipt.get("platform_results") if isinstance(receipt, Mapping) else None
        result = results.get(platform) if isinstance(results, Mapping) else None
        return isinstance(result, Mapping) and result.get("status") == "failed"

    def _first_comment_package_bindings(
        self, package: Mapping[str, Any]
    ) -> set[tuple[str, str]]:
        bindings: set[tuple[str, str]] = set()
        current = package
        seen: set[str] = set()
        while True:
            artifact_id = current.get("artifact_id")
            content_hash = current.get("content_hash")
            if isinstance(artifact_id, str) and isinstance(content_hash, str):
                bindings.add((artifact_id, content_hash))
                seen.add(artifact_id)
            if not (
                current.get("producer_stage") == "first_comment_fill"
                and current.get("producer_agent") == "publishing_operator"
            ):
                break
            parent = None
            parent_ids = current.get("parent_ids")
            if not isinstance(parent_ids, list):
                break
            for parent_id in parent_ids:
                if not isinstance(parent_id, str) or parent_id in seen:
                    continue
                try:
                    candidate = self._store.get_artifact(parent_id)
                except KeyError:
                    continue
                if candidate.get("artifact_type") == "first_comment_package":
                    parent = candidate
                    break
            if parent is None:
                break
            current = parent
        return bindings

    def _bound_authorization_operation(
        self, task_id: str, content: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        operation_id = content.get("operation_id")
        operation_key = content.get("operation_key")
        if not all(
            isinstance(value, str) and value.strip()
            for value in (operation_id, operation_key)
        ):
            return {}
        try:
            operation = self._store.get_tool_operation(operation_key)
        except KeyError:
            return {}
        return (
            operation
            if operation.get("task_id") == task_id
            and operation.get("operation_id") == operation_id
            else {}
        )

    @staticmethod
    def _operation_is_current_for_platform(
        operation: Mapping[str, Any],
        *,
        approved: Mapping[str, Any],
        platform: str,
        expected_payload_hash: str,
        require_payload_metadata: bool,
    ) -> bool:
        metadata = operation.get("request_metadata")
        targets = metadata.get("target_platforms") if isinstance(metadata, Mapping) else None
        if not (
            operation.get("stage_id") == "safe_fill"
            and operation.get("input_artifact_id") == approved.get("artifact_id")
            and operation.get("input_content_hash") == approved.get("content_hash")
            and isinstance(metadata, Mapping)
            and (
                metadata.get("platform") == platform
                or (isinstance(targets, list) and platform in targets)
            )
        ):
            return False
        if require_payload_metadata:
            return (
                metadata.get("approved_artifact_id") == approved.get("artifact_id")
                and metadata.get("approved_content_hash") == approved.get("content_hash")
                and metadata.get("platform_fill_payload_hash")
                == expected_payload_hash
            )
        return True

    def _retry_scope_artifact(
        self,
        stage_id: str,
        artifact_type: str,
        artifact: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        if stage_id != "first_comment_fill" or artifact_type != (
            "first_comment_package"
        ):
            return artifact
        current = artifact
        seen: set[str] = set()
        while (
            current.get("producer_stage") == "first_comment_fill"
            and current.get("producer_agent") == "publishing_operator"
        ):
            artifact_id = current.get("artifact_id")
            if not isinstance(artifact_id, str) or artifact_id in seen:
                break
            seen.add(artifact_id)
            parent = None
            for parent_id in current.get("parent_ids", []):
                try:
                    candidate = self._store.get_artifact(parent_id)
                except KeyError:
                    continue
                if (
                    candidate.get("task_id") == current.get("task_id")
                    and candidate.get("artifact_type") == artifact_type
                ):
                    parent = candidate
                    break
            if parent is None:
                break
            current = parent
        return current


__all__ = ["Orchestrator"]
