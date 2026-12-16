"""Explicit, bounded recovery of a blocked partial media generation.

Planning and authorization never execute a stage or amend prior outcomes.  The
authorization is a normal immutable artifact, so existing history and retry
accounting remain the source of truth across restarts.
"""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime
from hashlib import sha256
import json
import re
from typing import Any

from tax_agents.platform_plan import delivery_contract_from_plan


_STAGE = "media_production"
_CONTEXT_TYPES = (
    "human_rework_feedback", "delivery_rework_feedback",
    "rework_rule_snapshot", "supervision_report",
)
_PLAN_FIELDS = (
    "schema_version", "task_id", "source_revision", "source_execution_epoch",
    "workflow_digest", "input_fingerprint", "review_context_fingerprint", "required_slots", "candidates",
    "missing_slots", "dispatch_history", "uncertain_dispatches", "routing",
)
_REQUEST_ID = re.compile(r"[A-Za-z0-9._:-]{1,64}\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")


def _conflict(code: str, message: str) -> None:
    # ControlService imports this module lazily; never create an import cycle.
    from tax_agents.control_service import ControlConflict
    raise ControlConflict(message, code=code)


def _digest(value: Any) -> str:
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(data.encode("utf-8")).hexdigest()


def _inputs_fingerprint(task: Mapping[str, Any], inputs: Mapping[str, Any]) -> str:
    # Include actual content as well as stored hashes: a caller cannot substitute
    # a body while retaining the previous content_hash.  Revision and epoch are
    # separately CAS-bound because granting a recovery increments both.
    identity = {field: deepcopy(task.get(field)) for field in (
        "task_id", "title", "user_request", "content_type", "target_platforms",
        "workflow_digest", "workflow_version", "workflow_snapshot", "source",
        "execution_group",
    )}
    artifacts = {}
    for name, artifact in inputs.items():
        if name == "media_recovery_plan":
            continue
        if name == "_enrichment_media_review_context":
            artifacts[name] = deepcopy(artifact)
            continue
        if not isinstance(artifact, Mapping) or not artifact.get("artifact_id"):
            continue
        artifacts[name] = {field: deepcopy(artifact.get(field)) for field in (
            "artifact_id", "artifact_type", "task_id", "version", "content_hash",
            "status", "content", "path", "parent_ids",
        )}
    return _digest({"task": identity, "inputs": artifacts})


def _collect_inputs(service: Any, task: dict[str, Any]) -> dict[str, Any]:
    from tax_agents.control_service import ControlService
    from tax_agents.orchestrator import Orchestrator
    from tax_agents.workflow_runtime import load_workflow_runtime
    runtime = load_workflow_runtime(task["workflow_snapshot"])
    stage = runtime.stages_by_id.get(_STAGE)
    if stage is None:
        _conflict("MEDIA_RECOVERY_NOT_AVAILABLE", "当前工作流不支持素材恢复")
    inputs, missing = Orchestrator(service._store, {})._collect_inputs(task, stage)
    if missing:
        _conflict("MEDIA_RECOVERY_INPUT_MISSING", "素材恢复依赖的已完成产物不完整")
    for artifact_type in _CONTEXT_TYPES:
        artifact = service._store.get_active_artifact(task["task_id"], artifact_type)
        if artifact is not None:
            inputs[f"_media_recovery_context_{artifact_type}"] = artifact
    for artifact_type in ("reviewed_copy", "platform_copy", "platform_plan"):
        artifact = inputs.get(artifact_type)
        if not isinstance(artifact, Mapping) or artifact.get("status") != "active" or not isinstance(artifact.get("content"), Mapping):
            _conflict("MEDIA_RECOVERY_INPUT_MISSING", "素材恢复依赖的已完成产物不可用")
        if ControlService._artifact_content_is_blocked(artifact["content"], artifact_type=artifact_type):
            _conflict("MEDIA_RECOVERY_INPUT_BLOCKED", "正文或平台质检仍有阻断项，不能通过素材恢复绕过")
    inputs["_enrichment_media_review_context"] = collect_review_context(service._store, task, inputs)
    return inputs

def collect_review_context(store: Any, task: Mapping[str, Any], inputs: Mapping[str, Any]) -> dict[str, Any]:
    """Collect current store-owned review inputs, never data from a recovery plan."""
    from tax_agents.supervision import reviewed_copy_scope

    return {
        "artifacts": {name: store.get_active_artifact(task["task_id"], name)
                      for name in ("approved_draft", "approved_topic", "approved_fact_pack", "reference_document")},
        "scope": reviewed_copy_scope(store, inputs.get("reviewed_copy"), inputs.get("platform_copy")),
    }


def _review_context_fingerprint(task: Mapping[str, Any], inputs: Mapping[str, Any]) -> str:
    """Recheck the persisted review against the current copy-review evidence."""
    from tax_agents.supervision import StageSupervisor

    collected = inputs.get("_enrichment_media_review_context")
    if not isinstance(collected, Mapping) or not isinstance(collected.get("artifacts"), Mapping) or "scope" not in collected:
        _conflict("MEDIA_RECOVERY_INPUT_CHANGED", "素材恢复缺少当前正文审核上下文")
    artifacts = collected["artifacts"]
    if any(name not in artifacts for name in ("approved_draft", "approved_topic", "approved_fact_pack", "reference_document")):
        _conflict("MEDIA_RECOVERY_INPUT_CHANGED", "素材恢复缺少当前正文审核上下文")
    context = dict(inputs)
    context.update(artifacts)
    scope = collected["scope"]
    parents = inputs["reviewed_copy"].get("parent_ids")
    required_parents = ("platform_copy", "platform_plan", "approved_topic", "approved_fact_pack")
    if scope is None:
        required_parents += ("approved_draft",)
    for name in required_parents:
        artifact = context.get(name)
        if not isinstance(artifact, Mapping) or not isinstance(parents, list) or artifact.get("artifact_id") not in parents:
            _conflict("MEDIA_RECOVERY_INPUT_BLOCKED", "正文质检未绑定当前正文及其审核依据，不能恢复素材")
    reference = context["reference_document"]
    narrative = {"user_request": task.get("user_request", "")}
    if isinstance(reference, Mapping):
        narrative["reference_document"] = deepcopy(reference.get("content"))
        narrative["reference_document_artifact_id"] = reference.get("artifact_id")
    context["_enrichment_narrative_evidence"] = narrative
    if scope is not None:
        context["scoped_rework_feedback"] = scope
    if StageSupervisor()._check_copy_grounding("copy_review", context, {"reviewed_copy": inputs["reviewed_copy"]}, []):
        _conflict("MEDIA_RECOVERY_INPUT_BLOCKED", "正文逐槽事实和叙事质检不完整或未通过，不能恢复素材")
    return _digest({"artifacts": dict(artifacts), "narrative": narrative, "scope": scope})


def _check_safe_task(service: Any, task: Mapping[str, Any]) -> None:
    task_id = task["task_id"]
    if task.get("status") not in {"blocked", "needs_revision"} or task.get("current_stage") != _STAGE or task.get("deleted_at") or task.get("archived_at") or task.get("archived") is True:
        _conflict("MEDIA_RECOVERY_NOT_AVAILABLE", "仅支持恢复阻断在素材制作阶段的任务")
    if service._store.get_active_artifact(task_id, "media_package") is not None:
        _conflict("MEDIA_RECOVERY_PACKAGE_EXISTS", "已存在完整素材包，请使用对应返修入口")
    if service._store.list_recoverable_runs(task_id):
        _conflict("MEDIA_RECOVERY_EXECUTION_UNSETTLED", "存在执行中或结果待核对的阶段，不能恢复素材")
    if service._store.list_gate_instances(task_id, status="open"):
        _conflict("MEDIA_RECOVERY_GATE_OPEN", "任务仍有未处理的人工门禁")
    run_slots_guard = getattr(service, "_run_slots_guard", None)
    if run_slots_guard is not None:
        with run_slots_guard:
            if task_id in service._run_slots:
                _conflict("MEDIA_RECOVERY_EXECUTION_UNSETTLED", "任务已排队执行，不能恢复素材")


def _build_plan(service: Any, task: dict[str, Any], *, alignment_run=None) -> dict[str, Any]:
    _check_safe_task(service, task)
    inputs = _collect_inputs(service, task)
    review_context_fingerprint = _review_context_fingerprint(task, inputs)
    try:
        contract = delivery_contract_from_plan(inputs["platform_plan"]["content"])
    except (KeyError, TypeError, ValueError):
        _conflict("MEDIA_RECOVERY_INPUT_MISSING", "平台素材契约无效")
    if list(contract) != list(task.get("target_platforms") or []):
        _conflict("MEDIA_RECOVERY_INPUT_CHANGED", "平台素材契约与任务目标不一致")
    required = [{"platform": platform, "kind": kind} for platform, kinds in contract.items() for kind in kinds]
    renderer = getattr(service, "_media_recovery_renderer", None)
    discover = getattr(renderer, "discover_media_recovery_candidates", None)
    inspect = getattr(renderer, "inspect_media_recovery_dispatches", None)
    describe_routing = getattr(renderer, "describe_media_recovery_routing", None)
    if not callable(discover) or not callable(inspect) or not callable(describe_routing):
        _conflict("MEDIA_RECOVERY_RENDERER_UNAVAILABLE", "当前运行环境未启用安全素材恢复")
    routing = describe_routing(task["task_id"])
    if not isinstance(routing, Mapping) or set(routing) != {"media_render_cover", "media_render_video"} or any(not isinstance(value, str) or not value.strip() for value in routing.values()):
        _conflict("MEDIA_RECOVERY_RENDERER_UNAVAILABLE", "素材执行设备路由无效")
    read_history = getattr(renderer, "media_recovery_history", None)
    history_rows = read_history(task["task_id"]) if callable(read_history) else None
    history = inspect(task["task_id"], history=history_rows) if history_rows is not None else inspect(task["task_id"])
    if not isinstance(history, list) or len(history) > 256:
        _conflict("MEDIA_RECOVERY_CANDIDATES_INVALID", "素材派发历史清单无效")
    safe_history = []
    seen_dispatch_ids: set[str] = set()
    for item in history:
        if (
            not isinstance(item, Mapping)
            or not isinstance(item.get("dispatch_id"), str)
            or not item["dispatch_id"].strip()
            or item["dispatch_id"] in seen_dispatch_ids
            or item.get("status") not in {"queued", "leased", "succeeded", "failed", "cancelled", "in_doubt"}
            or type(item.get("receipt_recorded")) is not bool
            or not isinstance(item.get("platform"), str)
            or item.get("kind") not in {"cover", "video"}
            or not isinstance(item.get("device_id"), str)
        ):
            _conflict("MEDIA_RECOVERY_CANDIDATES_INVALID", "素材派发历史清单无效")
        seen_dispatch_ids.add(item["dispatch_id"])
        if item.get("status") in {"queued", "leased"} or (item.get("status") == "in_doubt" and item["receipt_recorded"] is not True):
            _conflict("MEDIA_RECOVERY_DISPATCH_UNSETTLED", "素材仍有待执行派发或未回执的疑态结果，不能再次制作")
        # Deliberately publish only this fixed metadata allowlist.  Old terminal
        # uncertainty is visible and digest-bound, never rewritten as success.
        safe_history.append({field: deepcopy(item.get(field)) for field in ("dispatch_id", "platform", "kind", "status", "receipt_recorded", "device_id")})
    safe_history.sort(key=lambda item: item["dispatch_id"])
    discover_for_requests = getattr(renderer, "discover_media_recovery_for_requests", None)
    if callable(discover_for_requests):
        from tax_agents.media_production import media_platform_titles, media_render_requests
        from tax_agents.orchestrator import Orchestrator
        plan_content = inputs["platform_plan"]["content"]
        human = inputs.get("_media_recovery_context_human_rework_feedback")
        feedback = Orchestrator._scoped_rework_feedback(task, _STAGE, human)
        if feedback is None:
            for artifact in (human, inputs.get("_media_recovery_context_delivery_rework_feedback")):
                content = artifact.get("content") if isinstance(artifact, Mapping) else None
                if isinstance(content, Mapping) and content.get("target_stage") == _STAGE:
                    feedback = content
                    break
        requests = tuple(media_render_requests(
            task_id=task["task_id"], task_title=task["title"], contract=contract,
            platform_versions=inputs["platform_copy"]["content"]["platform_versions"],
            platform_titles=media_platform_titles(plan_content, inputs.get("approved_topic")), revision_feedback=feedback,
        ))
        if alignment_run is not None:
            expected = next((p for platform, kind, p in requests if (platform, kind) == ("bilibili", "video")), None)
            if expected is not None and any(_alignment_failure_receipt(r, expected, routing)
                    for r in _receipted_attempt_rows(history_rows or [], alignment_run)):
                from tax_agents.control_service import ControlConflict
                raise ControlConflict("B站配音字幕对齐失败。请保留已完成素材，先修复对齐问题，再查看并明确授权补缺计划。",
                    code="MEDIA_ALIGNMENT_RECOVERY_REQUIRED",
                    details={"plan_path": f"/api/tasks/{task['task_id']}/media-recovery/plan",
                             "failed_platform": "bilibili", "failed_kind": "video"})
            _conflict("MEDIA_ALIGNMENT_NO_CURRENT_RECEIPT", "缺少匹配当前稿及本次尝试的配音对齐失败回执")
        candidates = discover_for_requests(task["task_id"], requests, history=history_rows)
    else:
        candidates = discover(task["task_id"])
    if not isinstance(candidates, list) or len(candidates) > len(required):
        _conflict("MEDIA_RECOVERY_CANDIDATES_INVALID", "素材恢复候选清单无效")
    slots = {(entry["platform"], entry["kind"]) for entry in required}
    chosen = {}
    for candidate in candidates:
        if not isinstance(candidate, Mapping):
            _conflict("MEDIA_RECOVERY_CANDIDATES_INVALID", "素材恢复候选清单无效")
        slot = (candidate.get("platform"), candidate.get("kind"))
        if slot not in slots or slot in chosen:
            _conflict("MEDIA_RECOVERY_CANDIDATES_INVALID", "素材恢复候选含重复或非目标素材")
        chosen[slot] = deepcopy(dict(candidate))
    ordered_candidates = [chosen[(entry["platform"], entry["kind"])] for entry in required if (entry["platform"], entry["kind"]) in chosen]
    if task["status"] == "needs_revision":
        # A renewable failure may reuse outputs only after this exact attempt's interrupted
        # receipt and a completed current-copy output can both be proved.
        last = _latest_media_run(service._store, task)
        failure = (last.get("error") or {}).get("payload") or {}
        code = failure.get("code")
        terminal_statuses = {"failed", "blocked"} if code == "NARRATION_ALIGNMENT_FAILED" else {"failed"}
        if (last.get("status") not in terminal_statuses or code not in {"ASSISTANT_JOB_IN_DOUBT", "NARRATION_ALIGNMENT_FAILED"}
                or not last.get("finished_at") or not history_rows or not callable(discover_for_requests)):
            _conflict("MEDIA_RECOVERY_NOT_AVAILABLE", "当前轮次缺少已结算的媒体中断执行证据")
        attempt_rows = _receipted_attempt_rows(history_rows, last)
        interrupted = any(r.get("status") == "in_doubt" and (r.get("error") or {}).get("code")
                          == "LOCAL_EXECUTION_INTERRUPTED" for r in attempt_rows)
        completed = {r["dispatch_id"] for r in attempt_rows if r.get("status") == "succeeded"}
        if code == "NARRATION_ALIGNMENT_FAILED":
            if not _settled_alignment_gap(attempt_rows, requests, chosen, slots, routing):
                _conflict("MEDIA_RECOVERY_NOT_AVAILABLE", "本轮缺少与当前稿和其余已完成素材相匹配的单项配音对齐失败回执")
        elif not interrupted or not any(c["dispatch_id"] in completed for c in ordered_candidates):
            _conflict("MEDIA_RECOVERY_NOT_AVAILABLE", "本轮缺少已确认的中断回执或可复用的当前稿成功素材")
    plan = {
        "schema_version": 1, "task_id": task["task_id"],
        "source_revision": task["revision"],
        "source_execution_epoch": task["execution_epoch"],
        "workflow_digest": task["workflow_digest"],
        "input_fingerprint": _inputs_fingerprint(task, inputs),
        "review_context_fingerprint": review_context_fingerprint,
        "required_slots": required, "candidates": ordered_candidates,
        "missing_slots": [entry for entry in required if (entry["platform"], entry["kind"]) not in chosen],
        "dispatch_history": safe_history,
        "uncertain_dispatches": [item for item in safe_history if item["status"] == "in_doubt"],
        "routing": deepcopy(dict(routing)),
    }
    plan["plan_digest"] = _digest(plan)
    return plan


def _latest_media_run(store, task):
    runs = (run for run in store.list_stage_runs(task["task_id"]) if run.get("stage_id") == _STAGE
            and run.get("task_execution_epoch", run.get("execution_epoch")) == task["execution_epoch"])
    return max(runs, key=lambda run: run["started_at"], default={})


def _receipted_attempt_rows(history, run):
    start = datetime.fromisoformat(run["started_at"]).timestamp()
    finish = datetime.fromisoformat(run["finished_at"]).timestamp()
    return [r for r in history if isinstance(r.get("created_at"), (int, float))
            and start <= r["created_at"] <= finish and r.get("receipt_recorded") is True]


def protect_confirmed_alignment_failure(service, task):
    """A generic retry has no per-slot reuse contract. Point to the explicit recovery instead."""
    if task.get("current_stage") != _STAGE or task.get("status") not in {"blocked", "needs_revision"}:
        return
    run = _latest_media_run(service._store, task)
    error = (run.get("error") or {}).get("payload") or {}
    if (run.get("status") not in {"failed", "blocked"} or not run.get("finished_at")
            or error.get("code") != "NARRATION_ALIGNMENT_FAILED"):
        return
    from tax_agents.control_service import ControlConflict
    try:
        _build_plan(service, task, alignment_run=run)
    except ControlConflict as exc:
        if exc.code in {"MEDIA_ALIGNMENT_NO_CURRENT_RECEIPT", "MEDIA_RECOVERY_NOT_AVAILABLE", "MEDIA_RECOVERY_RENDERER_UNAVAILABLE"}:
            return
        raise


def _settled_alignment_gap(rows, requests, chosen, required, routing):
    """Recover one pre-asset alignment failure with all other outputs from this attempt."""

    gap = ("bilibili", "video")
    if not chosen or required - chosen.keys() != {gap} or len(rows) != len(required):
        return False
    expected = next((params for platform, kind, params in requests if (platform, kind) == gap), None)
    failed = [row for row in rows if row.get("status") != "succeeded"]
    successes = {row["dispatch_id"] for row in rows if row.get("status") == "succeeded"}
    if (expected is None or len(failed) != 1
            or successes != {candidate["dispatch_id"] for candidate in chosen.values()}):
        return False
    return _alignment_failure_receipt(failed[0], expected, routing)


def _alignment_failure_receipt(row, expected, routing):
    from tax_agents.outbound_media_recovery import _normalized_params
    from tax_agents.outbound_queue import canonical_payload_hash
    error = row.get("error") or {}
    payload = row.get("payload")
    diag = error.get("narration_diagnostic") if isinstance(error, Mapping) else None
    if (row.get("action") != "media_render_video" or row.get("status") != "in_doubt"
            or row.get("target_client_id") != routing["media_render_video"]
            or row.get("result") is not None or not isinstance(diag, Mapping)
            or error.get("code") != "NARRATION_ALIGNMENT_FAILED" or not isinstance(payload, Mapping)
            or payload.get("params") != _normalized_params("media_render_video", expected)
            or row.get("payload_hash") != canonical_payload_hash("media_render_video", payload)):
        return False
    index, count = diag.get("segment_index"), diag.get("segments_count")
    limit, attempts = diag.get("min_coverage"), diag.get("attempts")
    return (diag.get("version") == 1 and diag.get("phase") == "alignment"
            and type(index) is int and type(count) is int and 0 <= index < count
            and re.fullmatch(r"[0-9a-f]{64}", str(diag.get("text_sha256", ""))) is not None
            and type(limit) in (float, int) and 0 < limit <= 1 and isinstance(attempts, list)
            and bool(attempts) and all(isinstance(attempt, Mapping)
                and attempt.get("reason") == "alignment_low_coverage"
                and type(attempt.get("coverage_ratio")) in (float, int)
                and 0 <= attempt["coverage_ratio"] < limit for attempt in attempts))


def preview(service: Any, task_id: str) -> dict[str, Any]:
    """Return a server-derived plan without persisting an authorization."""
    with service._task_execution_lock(task_id):
        return _build_plan(service, service._store.get_task(task_id))


def _validate_request(expected_revision: Any, plan_digest: Any, request_id: Any, reason: Any, repair_evidence: Any) -> tuple[str, list[str]]:
    if isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 1:
        raise ValueError("expected_revision 必须是正整数")
    if not isinstance(plan_digest, str) or _DIGEST.fullmatch(plan_digest) is None:
        raise ValueError("plan_digest 必须是 SHA256")
    if not isinstance(request_id, str) or _REQUEST_ID.fullmatch(request_id) is None:
        raise ValueError("request_id 格式无效")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 1000 or any(ord(c) < 32 for c in reason):
        raise ValueError("reason 必须是 1 到 1000 字的单行说明")
    if not isinstance(repair_evidence, list) or not 1 <= len(repair_evidence) <= 8:
        raise ValueError("repair_evidence 必须包含 1 到 8 个验证证据引用")
    for item in repair_evidence:
        if not isinstance(item, str) or not item.strip() or len(item) > 256 or any(ord(c) < 32 for c in item):
            raise ValueError("repair_evidence 必须是有效的单行证据引用")
    return reason.strip(), [item.strip() for item in repair_evidence]


def authorize(service: Any, task_id: str, *, expected_revision: int, plan_digest: str, request_id: str, reason: str, repair_evidence: list[str]) -> dict[str, Any]:
    """Grant exactly one new media execution, without executing or clearing history."""
    reason, repair_evidence = _validate_request(expected_revision, plan_digest, request_id, reason, repair_evidence)
    body_digest = _digest({"expected_revision": expected_revision, "plan_digest": plan_digest, "request_id": request_id, "reason": reason, "repair_evidence": repair_evidence})
    with service._task_execution_lock(task_id):
        with service._store.transaction():
            # This check precedes revision/state validation so a delayed retry
            # after a successful grant can only return the original receipt.
            for artifact in service._store.list_artifacts(task_id, "media_recovery_plan"):
                previous = artifact.get("content")
                if isinstance(previous, Mapping) and previous.get("request_id") == request_id:
                    if previous.get("request_body_digest") != body_digest:
                        _conflict("MEDIA_RECOVERY_REQUEST_CONFLICT", "该请求号已用于不同的素材恢复授权")
                    return {"task": service._store.get_task(task_id), "authorization": artifact, "idempotent_replay": True}
            task = service._store.get_task(task_id)
            if task["revision"] != expected_revision:
                _conflict("MEDIA_RECOVERY_STALE_REVISION", "任务已变化，请重新读取恢复计划")
            plan = _build_plan(service, task)
            if plan["plan_digest"] != plan_digest:
                _conflict("MEDIA_RECOVERY_PLAN_CHANGED", "已完成产物或素材候选已变化，请重新读取恢复计划")
            from tax_agents.control_service import DEFAULT_STAGE_RETRY_BUDGET, STAGE_RETRY_BUDGET
            usage = service._store.get_stage_retry_usage(task_id, _STAGE)
            if usage["attempts"] >= STAGE_RETRY_BUDGET.get(_STAGE, DEFAULT_STAGE_RETRY_BUDGET):
                _conflict("STAGE_RETRY_BUDGET_EXHAUSTED", "素材制作累计失败已达预算，不能通过恢复授权清零")
            updated = service._store.start_rework_cycle(task_id, expected_revision=expected_revision, current_stage=_STAGE)
            updated = service._store.update_task(task_id, updated["revision"], status="ready")
            content = {
                **plan, "execution_epoch": updated["execution_epoch"],
                "request_id": request_id, "request_body_digest": body_digest,
                "reason": reason, "repair_evidence": repair_evidence,
                "authorized_by": service._user_actor_id,
                "max_executions": 1,
            }
            inputs = _collect_inputs(service, updated)
            parent_ids = list(dict.fromkeys(value["artifact_id"] for name, value in inputs.items() if name != "media_recovery_plan" and isinstance(value, Mapping) and isinstance(value.get("artifact_id"), str)))
            artifact = service._store.save_artifact(task_id, "media_recovery_plan", content, producer_stage=_STAGE, producer_agent="user", parent_ids=parent_ids)
            service._store.append_event(task_id, "control.media_recovery_authorized", {
                "request_id": request_id, "plan_digest": plan_digest,
                "authorization_artifact_id": artifact["artifact_id"],
                "execution_epoch": updated["execution_epoch"], "stage_attempts": usage["attempts"],
                "same_error_attempts": usage["same_error_attempts"],
                "reused_slots": len(plan["candidates"]), "missing_slots": plan["missing_slots"],
                "max_executions": 1,
            }, actor=service._user_actor_id)
            return {"task": updated, "authorization": artifact, "idempotent_replay": False}


def validate_execution_plan(task: Mapping[str, Any], inputs: Mapping[str, Any], plan_content: Mapping[str, Any]) -> None:
    """Fail before rendering if any authorization binding has changed."""
    if not isinstance(plan_content, Mapping) or any(field not in plan_content for field in _PLAN_FIELDS):
        _conflict("MEDIA_RECOVERY_PLAN_INVALID", "素材恢复计划结构无效")
    base = {field: plan_content[field] for field in _PLAN_FIELDS}
    if plan_content.get("schema_version") != 1 or _digest(base) != plan_content.get("plan_digest"):
        _conflict("MEDIA_RECOVERY_PLAN_INVALID", "素材恢复计划摘要校验失败")
    artifact = inputs.get("media_recovery_plan")
    if not isinstance(artifact, Mapping) or artifact.get("content") != plan_content:
        _conflict("MEDIA_RECOVERY_PLAN_INVALID", "执行计划与持久化授权不一致")
    if plan_content.get("task_id") != task.get("task_id") or plan_content.get("execution_epoch") != task.get("execution_epoch") or task.get("current_stage") != _STAGE or plan_content.get("max_executions") != 1 or task.get("deleted_at") or task.get("archived_at") or task.get("archived") is True:
        _conflict("MEDIA_RECOVERY_AUTHORIZATION_STALE", "素材恢复授权不属于当前任务执行轮次")
    if plan_content.get("workflow_digest") != task.get("workflow_digest") or plan_content.get("input_fingerprint") != _inputs_fingerprint(task, inputs):
        _conflict("MEDIA_RECOVERY_INPUT_CHANGED", "素材恢复依赖的正文、平台契约或执行上下文已变化")
    if plan_content.get("review_context_fingerprint") != _review_context_fingerprint(task, inputs):
        _conflict("MEDIA_RECOVERY_INPUT_CHANGED", "素材恢复依赖的正文审核上下文已变化")


def ensure_single_execution(store: Any, task: Mapping[str, Any]) -> None:
    """Prevent generic run/recover from allocating a second recovery execution."""
    if task.get("current_stage") != _STAGE:
        return
    artifact = store.get_active_artifact(task["task_id"], "media_recovery_plan")
    plan = artifact.get("content") if isinstance(artifact, Mapping) else None
    if not isinstance(plan, Mapping) or plan.get("execution_epoch") != task.get("execution_epoch"):
        return
    for run in store.list_stage_runs(task["task_id"]):
        if run.get("stage_id") == _STAGE and run.get("execution_epoch") == plan["execution_epoch"] and run.get("status") in {"succeeded", "failed", "blocked", "expired", "in_doubt"}:
            _conflict("MEDIA_RECOVERY_AUTHORIZATION_CONSUMED", "本次素材恢复授权已执行，请处理结果后重新预览并显式授权")
