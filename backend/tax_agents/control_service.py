from __future__ import annotations

import logging
import json
import os
import re
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager, nullcontext, ExitStack
from tax_agents.model_settings import _path_lock
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from threading import Lock, RLock, local
from typing import Any
from urllib.parse import parse_qsl, quote, urlsplit
from uuid import uuid4
from tax_agents.brand_anchor import resolve_platform_identity
from tax_agents.media_assets import (
    build_delivery_contract,
    resolve_asset_path,
    validate_media_assets,
)
from tax_agents.model_config import normalize_model_base_url
from tax_agents.orchestrator import Orchestrator, ScopedReworkError
from tax_agents.platform_plan import (
    SUPPORTED_TARGET_PLATFORMS,
    build_platform_plan,
    delivery_contract_from_plan,
    fill_platforms_from_plan,
    required_topic_slots_from_plan,
)
from tax_agents.platform_cards import (
    build_platform_cards,
    historical_preserved_card_package,
    is_cover_missing_retry_evidence,
)
from tax_agents.platform_registry import PLATFORM_LABELS
from tax_agents.fill_skip import (
    current_platform_fill_skips,
    is_current_human_publish_skip,
)
from tax_agents.platform_content_contract import (
    PLATFORM_CONTENT_POLICY_DIGEST,
    PLATFORM_CONTENT_POLICY_VERSION,
    analyze_platform_version,
    blocking_violations,
    build_delivery_platform_version,
    platform_content_hash,
    platform_fill_payload_hash,
)
from tax_agents.model_settings import (
    ModelSettingsRevisionConflict,
    ModelSettingsStore,
)
from tax_agents.model_routing import ModelRegistry, ModelRoute, load_model_registry
from tax_agents.observed_platform_metrics import (
    merge_observed_metrics,
    normalize_work_url,
)
from tax_agents.publication_history import annotate_topic_brief
from tax_agents.topic_writeback import (
    build_topic_entry_records,
    persist_topic_entry,
    topic_label_from_approved_topic,
    topic_label_from_brief,
    write_topic_entries,
)
from tax_agents.rule_sandbox import build_sandbox_runtime
from tax_agents.outbound_assets import AssetError
from tax_agents.platform_cards import is_human_confirmed_cover_gap
from tax_agents.state_store import ActorAuthority, SQLITE_INTEGER_MAX, StateStore
from tax_agents.supervision import StageSupervisor, reviewed_copy_scope
from tax_agents.workflow_runtime import (
    WorkflowRuntime,
    bind_model_routes,
    load_workflow_runtime,
)


logger = logging.getLogger(__name__)


TOOL_OPERATION_SUMMARY_SCHEMA_VERSION = "tool-operation-summary.v1"
TOOL_OPERATION_STALE_AFTER_SECONDS = 300
TOOL_OPERATION_MAX_FUTURE_SKEW_SECONDS = 60
TOOL_OPERATION_SUMMARY_MAX_LIMIT = 100
ARTIFACT_HISTORY_SCHEMA_VERSION = "artifact-history.v1"
MAX_ARTIFACT_VERSION = SQLITE_INTEGER_MAX
ARTIFACT_HISTORY_SUPPORTED_TYPES = frozenset({"platform_copy"})
TOPIC_CANDIDATE_EVIDENCE_SCHEMA_VERSION = "topic-candidate-evidence.v1"
TOPIC_CANDIDATE_EVIDENCE_MAX_MATCHES = 5
ARTIFACT_DIFF_FIELD_LIMITS = {
    "title": 1_000,
    "short_title": 1_000,
    "hook": 1_000,
    "body": 5_000,
    "first_comment": 1_000,
}
ARTIFACT_DIFF_FIELD_LABELS = {
    "title": "标题",
    "short_title": "短标题",
    "hook": "开头",
    "body": "正文",
    "first_comment": "首评",
    "tags": "标签",
}
_SAFE_TOOL_ERROR_CODE_PATTERN = re.compile(r"[A-Z0-9_.:-]{1,96}")
_SAFE_TOOL_SCOPE_PATTERN = re.compile(r"[A-Za-z0-9_.:-]{1,96}")
_SENSITIVE_TOOL_IDENTIFIER_MARKERS = (
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "COOKIE",
    "BEARER",
    "PRIVATE_KEY",
    "API_KEY",
    "ACCESS_KEY",
)


MAX_REFERENCE_DOCUMENT_CHARACTERS = 256 * 1024
MODEL_CONFIGURATION_RECOVERY_CODES = frozenset(
    {
        "MODEL_AUTH_FAILED",
        "MODEL_CREDENTIAL_MISSING",
        "MODEL_CREDENTIALS_INVALID",
    }
)
# V091: `data_review` 可因 performance_review 自己声明 blocked 而进入
# blocked/OUTPUT_DECLARED_BLOCKED。这不是可重试错误，recover 必须继续拒绝；
# 仅当人工发布身份已确证且出现**新的真实平台样本**时，允许已有的
# refresh-review 入口开一次受控复盘。此时只新增 platform_metrics 版本，
# 不清旧错误、不清重试预算、不回写已发布内容。
BLOCKED_REVIEW_ERROR_CODE = "OUTPUT_DECLARED_BLOCKED"
BLOCKED_REVIEW_STAGE_ID = "data_review"
BLOCKED_REVIEW_ARTIFACT_TYPE = "performance_review"
BLOCKED_REVIEW_OUTPUT_STATUSES = frozenset({"blocked", "failed"})
# 显式人工返工只能指向内容生产/质检工作阶段。门禁、发布和完成阶段必须
# 通过各自的人工决策或状态机转换进入，不能由用户输入直接跳过。
MANUAL_REWORK_TARGET_STAGES = frozenset(
    {
        "intake",
        "topic_research",
        "fact_check",
        "outline",
        "draft",
        "platform_adaptation",
        "copy_review",
        "media_production",
        "media_review",
    }
)
ENVIRONMENT_RECOVERABLE_CODES = frozenset(
    {
        "PREFLIGHT_BLOCKED",
        "PREFLIGHT_UNAVAILABLE",
        "PROBE_UNAVAILABLE",
        "PAGE_NOT_READY",
        "COMMENT_PAGE_NOT_READY",
        "LEGACY_REVALIDATION_UNAVAILABLE",
        "RECOVERY_PROBE_UNAVAILABLE",
        "FILL_ENVIRONMENT_BLOCKED",
    }
)
OPERATOR_CONFIRMATION_CODES = frozenset(
    {
        "TARGET_CHANGED",
        "TARGET_NOT_EMPTY",
        "PLATFORM_FILL_INCOMPLETE",
        "FILL_IN_DOUBT",
        "FILL_RECEIPT_IN_DOUBT",
        "FILL_RECEIPT_MISMATCH",
        "RECOVERY_NOT_CONFIRMED",
        "VERIFY_UNKNOWN",
        "COMMENT_FILL_PARTIAL",
        "FIRST_COMMENT_BLOCKED",
        "FIRST_COMMENT_IN_DOUBT",
    }
)
STAGE_RETRY_BUDGET: dict[str, int] = {
    "safe_fill": 4,
    "fill_verify": 3,
    "first_comment_fill": 4,
    "platform_adaptation": 5,
}
DEFAULT_STAGE_RETRY_BUDGET = 6
SAME_ERROR_RETRY_BUDGET = 3
UNCERTAIN_FILL_CONFIRMATION_CODES = frozenset(
    {
        "FILL_IN_DOUBT",
        "FILL_RECEIPT_IN_DOUBT",
        "FILL_RECEIPT_MISMATCH",
        "RECOVERY_NOT_CONFIRMED",
    }
)
LEGACY_PLATFORM_ALIASES = {
    "toutiao": "toutiao_long",
    "shipinhao": "channels",
    "wechat_channels": "channels",
}
TOPIC_CANDIDATE_GROUPS = (
    "topic_candidates",
    "long_form_candidates",
    "micro_headline_candidates",
)
TOPIC_CANDIDATE_SOURCE_KEYS = {
    "topic_candidates": ("topic_candidates",),
    "long_form_candidates": (
        "long_form_candidates",
        "long_form_topic_candidates",
        "longform_topic_candidates",
        "longform_candidates",
        "long_article_candidates",
        "long_article_topic_candidates",
    ),
    "micro_headline_candidates": (
        "micro_headline_candidates",
        "micro_article_candidates",
        "micro_article_topic_candidates",
        "micro_post_topic_candidates",
        "microheadline_topic_candidates",
        "microheadline_candidates",
        "microblog_candidates",
        "weitoutiao_candidates",
        "weitoutiao_topic_candidates",
        "weituotiao_candidates",
        "weituotiao_topic_candidates",
        "micro_headline_topic_candidates",
        "micro_post_candidates",
        "short_article_candidates",
    ),
}
TOPIC_GROUP_TO_SLOT = {
    "topic_candidates": "long_form",
    "long_form_candidates": "long_form",
    "micro_headline_candidates": "micro_headline",
}
FACT_REVIEW_FIELDS = {
    "claim": ("claim", "assertion", "fact", "statement", "title", "name"),
    "conclusion": ("conclusion", "result", "verification", "status", "finding"),
    "source": ("source", "source_url", "url", "citation", "reference"),
    "publication_date": (
        "publication_date",
        "published_at",
        "source_date",
        "date",
    ),
    "applicable_subject": (
        "applicable_subject",
        "applicable_to",
        "subject",
        "scope",
    ),
    "applicable_time": (
        "applicable_time",
        "effective_period",
        "effective_date",
        "time",
    ),
    "limitations": (
        "limitations",
        "limits",
        "conditions",
        "restriction",
    ),
}
FACT_REVIEW_FIELD_LABELS = {
    "claim": "断言",
    "conclusion": "核验结论",
    "source": "来源",
    "publication_date": "发布日期",
    "applicable_subject": "适用对象",
    "applicable_time": "适用时间",
    "limitations": "限制条件",
}
# 只用于展示，绝不并入 FACT_REVIEW_FIELDS：那份清单同时是必填校验清单
# （missing_fields → evidence_gap_count → 关掉事实闸门快速通过）。topic_slot 是
# 2026-08-29 才加的字段，历史事实条目一条都没有，并进去会把所有旧任务误判成证据缺口。
FACT_REVIEW_DISPLAY_FIELDS = {
    "topic_slot": ("topic_slot", "slot", "topic_group"),
}
FACT_REVIEW_TOPIC_SLOT_LABELS = {
    "long_form": "长文选题",
    "micro_headline": "微头条选题",
}
UNRESOLVED_FACT_MARKERS = (
    "待确认",
    "未核验",
    "无法确认",
    "存在冲突",
    "证据不足",
    "待补充",
    "unknown",
    "unverified",
)


class ControlConflict(ValueError):
    def __init__(
        self,
        message: str,
        *,
        code: str,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.details = dict(details or {})


class ControlValidationError(ValueError):
    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


class ControlUnavailable(RuntimeError):
    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


_CLIENT_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")


def _require_client_request_id(value: str | None) -> str | None:
    """原样保留客户端请求号；None 表示旧调用方，不归一化、不补号。"""
    if value is None:
        return None
    if not isinstance(value, str) or _CLIENT_REQUEST_ID_RE.fullmatch(value) is None:
        raise ControlValidationError(
            "client_request_id 必须是 1 到 64 位的请求号",
            code="REWORK_REQUEST_ID_INVALID",
        )
    return value


class _TaskLockEntry:
    def __init__(self) -> None:
        self.lock = Lock()
        self.users = 0


from tax_agents.migration_isolation import guard_service_class


@guard_service_class
class ControlService:
    def __init__(
        self,
        state_store: StateStore,
        runtime: WorkflowRuntime,
        executors: dict[str, Any],
        *,
        actor_authority: ActorAuthority,
        user_actor_id: str,
        lease_owner: str = "local-api-orchestrator",
        model_settings_store: ModelSettingsStore | None = None,
        model_gateway_router: Any | None = None,
        model_credentials_path: Path | str | None = None,
        legacy_model_info: Mapping[str, Any] | None = None,
        publication_history_provider: Callable[[], dict[str, Any]] | None = None,
        browser_coordinator: Any | None = None,
        work_metrics_provider: Callable[[], Sequence[Mapping[str, Any]]] | None = None,
        review_metrics_provider: Callable[[str], list[dict]] | None = None,
        recent_growth_provider: Callable[..., list[dict]] | None = None,
        migration_gate: Any | None = None,
        media_recovery_renderer: Any | None = None,
    ) -> None:
        if not isinstance(state_store, StateStore):
            raise ValueError("state_store 必须是 StateStore")
        if not isinstance(runtime, WorkflowRuntime):
            raise ValueError("runtime 必须是 WorkflowRuntime")
        if not isinstance(executors, dict):
            raise ValueError("executors 必须是对象")
        if not isinstance(actor_authority, ActorAuthority):
            raise ValueError("actor_authority 必须是 ActorAuthority")
        if not isinstance(user_actor_id, str) or not user_actor_id.strip():
            raise ValueError("user_actor_id 必须是非空字符串")
        if publication_history_provider is not None and not callable(
            publication_history_provider
        ):
            raise ValueError("publication_history_provider 必须可调用")
        if work_metrics_provider is not None and not callable(work_metrics_provider):
            raise ValueError("work_metrics_provider 必须可调用")
        if review_metrics_provider is not None and not callable(review_metrics_provider):
            raise ValueError("review_metrics_provider 必须可调用")
        if recent_growth_provider is not None and not callable(recent_growth_provider):
            raise ValueError("recent_growth_provider 必须可调用")
        store_gate = getattr(state_store, "_migration_gate", None)
        if migration_gate is not None and store_gate is not None and migration_gate is not store_gate:
            raise ValueError("ControlService migration gate must match its StateStore")
        self._migration_gate = migration_gate or store_gate
        self._media_recovery_renderer = media_recovery_renderer
        self._work_metrics_provider = work_metrics_provider
        self._review_metrics_provider = review_metrics_provider
        self._recent_growth_provider = recent_growth_provider
        self._store = state_store
        self._runtime = runtime
        self._executors = dict(executors)
        self._work_metrics_provider = work_metrics_provider
        self._authority = actor_authority
        self._user_actor_id = user_actor_id.strip()
        self._lease_owner = lease_owner
        self._model_settings_store = model_settings_store
        self._model_gateway_router = model_gateway_router
        self._model_credentials_path = (
            Path(model_credentials_path).expanduser().resolve(strict=False)
            if model_credentials_path is not None
            else Path(__file__).resolve().parent.parent / ".env.local"
        )
        self._publication_history_provider = publication_history_provider
        if browser_coordinator is not None:
            for method_name in ("verify_comment", "harvest_url"):
                if not callable(getattr(browser_coordinator, method_name, None)):
                    raise ValueError(
                        f"browser_coordinator 缺少 {method_name} 方法"
                    )
        self._browser_coordinator = browser_coordinator
        self._legacy_model_info = self._normalize_legacy_model_info(
            legacy_model_info
        )
        self._lock = RLock()
        self._task_locks_guard = Lock()
        self._task_locks: dict[str, _TaskLockEntry] = {}
        # run/recover 提交前的原子占位：只探测执行锁无法覆盖"已受理但工作线程
        # 尚未取锁"的排队窗口（重复请求会看到 false 并被排第二次执行）。
        self._run_slots_guard = Lock()
        self._run_slots: set[str] = set()
        # 运营 Agent 所有权仲裁：由 OperatorRunner 注入；未启用时不改变旧行为。
        self._operator_arbiter: Callable[[str], Mapping[str, Any] | None] | None = None
        self._operator_bypass = local()

    def create_task(
        self,
        *,
        title: str,
        user_request: str,
        content_type: str,
        target_platforms: Sequence[str],
        initial_inputs: dict[str, Any] | None = None,
        set_current: bool = True,
        source: str = "content",
        profile_id: str = "general",
        workflow_mode: str = "standard",
        skip_gates: list[str] | None = None,
        execution_group: str | None = None,
    ) -> dict[str, Any]:
        if "manual_handoff" in self._runtime.stages_by_id:
            workflow_mode = "community"
            skip_gates = []
        with self._lock:
            settings_context = (
                nullcontext()
                if self._model_settings_store is None
                else self._model_settings_store.transaction_lock()
            )
            with settings_context:
                runtime = self._runtime
                if self._model_settings_store is not None:
                    _, registry = self._model_settings_store.registry_snapshot(
                        require_assigned_profiles_verified=True,
                    )
                    runtime = bind_model_routes(runtime, registry)
                return self._create_task_with_runtime(
                    runtime,
                    title=title,
                    user_request=user_request,
                    content_type=content_type,
                    target_platforms=target_platforms,
                    initial_inputs=initial_inputs,
                    set_current=set_current,
                    source=source,
                    profile_id=profile_id,
                    workflow_mode=workflow_mode,
                    skip_gates=skip_gates,
                    execution_group=execution_group,
                )

    @staticmethod
    def _worked_example_formats(request: str, platforms: Sequence[str]) -> dict[str, str]:
        """Retain an explicitly addressed format, without carrying request prose as evidence."""
        wanted = set()
        excluded = set()
        example = r"(?:算例|计算示例|计算案例)"
        # A same-sentence correction can retract an earlier instruction for that platform.
        request = re.sub(r"[，,]\s*(?=但(?:是)?(?:不要|不用|无需)(?:讲|演示|演算|展示)"
                         r"(?:任何|一[组个道])?" + example + ")", " ", request)
        for clause in re.split(r"[。！!；;，,\n“”]", request):
            for platform in platforms:
                label = PLATFORM_LABELS.get(platform)
                if not label:
                    continue
                target = re.match(r"(?:请在|请让|请|在)?\s*" + re.escape(label)
                                  + r"\s*(?:(?:视频|口播|成片|稿件|正文|脚本|中|里|上|的)\s*)*[：:]?\s*",
                                  clause.strip(), re.IGNORECASE)
                if not target:
                    continue
                instruction = clause.strip()[target.end():].strip()
                if re.search(r"(?:不必|无需|不用|不要|不需要|不得|禁止|不要求|别|不讲|不展示)[^。；，？?]{0,18}" + example, instruction):
                    excluded.add(platform)
                elif re.fullmatch(r"(?:也)?(?:请|要|需|须|需要|务必|必须|希望)?(?:完整|具体|详细|逐步)?(?:地)?"
                                  r"(?:讲解|讲清楚|讲清|讲|演示|演算|展示|写出|给出)"
                                  r"(?:至少)?(?:一|1)(?:组|个|道|则)(?:完整的|具体的)?" + example,
                                  instruction):
                    wanted.add(platform)
        return {platform: "worked_example" for platform in platforms if platform in wanted and platform not in excluded}

    def create_task_from_topic(
        self,
        task_id: str,
        *,
        candidate_selections: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        """从已完成的选题任务派生一条带来源证据的创作任务。"""
        with self._lock:
            parent = self._store.get_task(task_id)
            if parent["content_type"] != "topic_analysis":
                raise ControlConflict(
                    "只有选题任务可以派生创作任务",
                    code="TOPIC_PARENT_INVALID",
                )
            if parent["status"] not in {"completed", "waiting_human"}:
                raise ControlConflict(
                    "选题任务尚未完成，暂不能派生创作任务",
                    code="TOPIC_PARENT_NOT_READY",
                )
            topic_brief = self._store.get_active_artifact(task_id, "topic_brief")
            if topic_brief is None:
                raise ControlConflict(
                    "选题任务缺少候选清单",
                    code="TOPIC_SELECTION_UNAVAILABLE",
                )
            topic_content = (
                topic_brief.get("content")
                if isinstance(topic_brief.get("content"), dict)
                else {}
            )
            source_candidates = self._store.get_active_artifact(
                task_id, "source_candidates"
            )
            reference_document = self._store.get_active_artifact(
                task_id, "reference_document"
            )
            platforms = self._normalize_target_platforms(parent["target_platforms"])
            plan_artifact = self._store.get_active_artifact(task_id, "platform_plan")
            plan_content = (
                plan_artifact.get("content")
                if isinstance(plan_artifact, Mapping)
                and isinstance(plan_artifact.get("content"), Mapping)
                else build_platform_plan(platforms)
            )
            required_slots = required_topic_slots_from_plan(plan_content)
            selected_topics = self._resolve_topic_selections(
                topic_content,
                candidate_selections,
                required_slots=required_slots,
            )
            baseline_parent=self._store.get_active_artifact(task_id,'geo_feedback')
            baseline_content=baseline_parent.get('content') if isinstance(baseline_parent,dict) else None
            baseline_selection_hash=None
            if isinstance(baseline_content,dict) and baseline_content.get('source_type')=='industry_baseline':
                if baseline_content.get('profile_id')!=parent.get('profile_id'):
                    raise ControlConflict('行业基线画像与父任务不一致',code='BASELINE_PROFILE_CONFLICT')
                baseline_selection_hash=sha256(json.dumps({
                    'parent_id':task_id,'profile_id':parent['profile_id'],
                    'topic_artifact_id':topic_brief.get('artifact_id'),'topic_version':topic_brief.get('version'),
                    'selections':[[slot,selected_topics[slot]['selected_topic_id']] for slot in sorted(selected_topics)],
                },ensure_ascii=False,sort_keys=True).encode('utf-8')).hexdigest()
                for existing in self._store.list_tasks(source=None):
                    item=self._store.get_active_artifact(existing['task_id'],'geo_feedback')
                    content=item.get('content') if isinstance(item,dict) else None
                    if isinstance(content,dict) and content.get('origin_adoption_task_id')==task_id and content.get('origin_topic_selection_sha256')==baseline_selection_hash:
                        if existing.get('profile_id')!=parent['profile_id']:
                            raise ControlConflict('已有子任务画像不一致',code='BASELINE_PROFILE_CONFLICT')
                        view=self.get_task_view(existing['task_id'])
                        view['baseline_child_reused']=True
                        return view
            primary_slot = (
                "long_form" if "long_form" in selected_topics else required_slots[0]
            )
            primary = selected_topics[primary_slot]
            selected_topic = primary["selected_topic"]
            topic_title = self._topic_candidate_title(selected_topic)
            topic_descriptions: list[str] = []
            for slot in required_slots:
                selection = selected_topics[slot]
                label = "长文选题" if slot == "long_form" else "微头条选题"
                selected_title = self._topic_candidate_title(
                    selection["selected_topic"]
                )
                angle = self._topic_candidate_text(
                    selection["selected_topic"],
                    "angle",
                    "entry_angle",
                    "research_direction",
                )
                topic_descriptions.append(
                    f"{label}《{selected_title}》，角度："
                    f"{angle or '按候选选题简报展开'}"
                )
            if "manual_handoff" in self._runtime.stages_by_id:
                user_request = (
                    f"基于已确认的{'；'.join(topic_descriptions)}执行完整内容工作流。"
                    "请沿用该选题的官方来源、适用对象和风险边界，完成事实核查、"
                    "大纲、初稿、平台适配、质检和媒体制作。内容发布由我本人在系统外完成；"
                    "请生成可复制交付包，并保留逐平台发布记录、自评记录和后续复盘。"
                )
            else:
                user_request = (
                    f"基于已确认的{'；'.join(topic_descriptions)}执行完整内容工作流。"
                    "请沿用该选题的官方来源、适用对象和风险边界，按目标平台自动完成"
                    "事实核查、大纲、初稿、平台适配、质检、媒体制作、草稿填充与回读，"
                    "并推进到最终发布总审；不发布、不提交、不发送。"
                )
            initial_inputs: dict[str, Any] = {}
            if baseline_selection_hash is not None:
                child_feedback=deepcopy(baseline_content)
                child_feedback.pop('adoption_key',None)
                child_feedback.pop('adoption_request_scope',None)
                child_feedback['origin_adoption_task_id']=task_id
                child_feedback['origin_topic_selection_sha256']=baseline_selection_hash
                initial_inputs['geo_feedback']=child_feedback
            reference_content = (
                reference_document.get("content")
                if isinstance(reference_document, dict)
                else None
            )
            if isinstance(reference_content, dict):
                initial_inputs["reference_document"] = {
                    "filename": reference_content.get("filename"),
                    "content": reference_content.get("content"),
                }
            reference_payload = initial_inputs.get("reference_document")
            if not isinstance(reference_payload, dict) or not isinstance(
                reference_payload.get("filename"), str
            ) or not isinstance(reference_payload.get("content"), str):
                initial_inputs.pop("reference_document", None)

            parent_source = parent.get("source")
            parent_profile_id = parent.get("profile_id")
            child = self.create_task(
                title=f"{topic_title} · 完整创作",
                user_request=user_request,
                content_type="full_workflow",
                target_platforms=platforms,
                initial_inputs=initial_inputs,
                source=parent_source if parent_source in {"content", "tax", "geo"} else "content",
                profile_id=(
                    parent_profile_id
                    if isinstance(parent_profile_id, str) and parent_profile_id.strip()
                    else "general"
                ),
                workflow_mode=parent.get("workflow_mode") or "express",
                skip_gates=list(parent.get("skip_gates") or []),
                execution_group=parent.get("execution_group"),
            )
            child_id = child["task"]["task_id"]
            approved_topic = {
                **primary,
                "selected_topics": deepcopy(selected_topics),
                "source_topic_brief_artifact_id": topic_brief["artifact_id"],
                "selection_origin": "topic_task",
            }
            formats = self._worked_example_formats(parent["user_request"], platforms)
            if formats:
                approved_topic["platform_delivery_formats"] = formats
            self._store.save_artifact(
                child_id,
                "approved_topic",
                content=approved_topic,
                producer_stage="topic_gate",
                producer_agent="human",
                evidence=tuple(
                    {
                        "source_task_id": task_id,
                        "candidate_id": selection["selected_topic_id"],
                        "candidate_group": selection["candidate_group"],
                        "topic_slot": slot,
                    }
                    for slot, selection in selected_topics.items()
                ),
            )
            self._store.save_artifact(
                child_id,
                "source_candidates",
                content=deepcopy(
                    source_candidates.get("content")
                    if isinstance(source_candidates, dict)
                    else []
                ),
                producer_stage="topic_research",
                producer_agent="topic_knowledge",
                evidence=({"source_task_id": task_id},),
            )
            self._store.save_artifact(
                child_id,
                "topic_lineage",
                content={
                    "parent_task_id": task_id,
                    "parent_topic_brief_artifact_id": topic_brief["artifact_id"],
                    "parent_source_candidates_artifact_id": (
                        source_candidates["artifact_id"]
                        if isinstance(source_candidates, dict)
                        else None
                    ),
                    "candidate_selections": [
                        {
                            "candidate_id": selected_topics[slot][
                                "selected_topic_id"
                            ],
                            "candidate_group": selected_topics[slot][
                                "candidate_group"
                            ],
                            "topic_slot": slot,
                        }
                        for slot in required_slots
                    ],
                },
                producer_stage="intake",
                producer_agent="system",
                evidence=({"source_task_id": task_id},),
            )
            current_child = self._store.get_task(child_id)
            self._store.update_task(
                child_id,
                expected_revision=current_child["revision"],
                status="ready",
                current_stage="fact_check",
            )
            self._store.append_event(
                task_id,
                "control.topic_child_created",
                {
                    "child_task_id": child_id,
                    "candidate_selections": [
                        {
                            "candidate_id": selected_topics[slot][
                                "selected_topic_id"
                            ],
                            "candidate_group": selected_topics[slot][
                                "candidate_group"
                            ],
                            "topic_slot": slot,
                        }
                        for slot in required_slots
                    ],
                    "content_type": "full_workflow",
                },
                actor=self._user_actor_id,
            )
            self._store.append_event(
                child_id,
                "control.task_derived_from_topic",
                {
                    "parent_task_id": task_id,
                    "candidate_selections": [
                        {
                            "candidate_id": selected_topics[slot][
                                "selected_topic_id"
                            ],
                            "candidate_group": selected_topics[slot][
                                "candidate_group"
                            ],
                            "topic_slot": slot,
                        }
                        for slot in required_slots
                    ],
                },
                actor=self._user_actor_id,
            )
            # 用户已经完成选题确认，父任务此时才真正收口。
            current_parent = self._store.get_task(task_id)
            if current_parent["status"] == "waiting_human":
                self._store.update_task(
                    task_id,
                    expected_revision=current_parent["revision"],
                    status="completed",
                    current_stage="complete",
                )
            return self.get_task_view(child_id)

    def create_sandbox_task(
        self,
        *,
        title: str,
        user_request: str,
        content_type: str,
        target_platforms: Sequence[str],
        rule_override: dict[str, Any],
        initial_inputs: dict[str, Any] | None = None,
        profile_id: str = "general",
        workflow_mode: str = "express",
        skip_gates: list[str] | None = None,
        model_profile_id: str | None = None,
        execution_group: str | None = None,
    ) -> dict[str, Any]:
        if "manual_handoff" in self._runtime.stages_by_id:
            raise ControlConflict(
                "社区基础运行不提供可绕过人工门禁的 sandbox 任务",
                code="COMMUNITY_SANDBOX_UNAVAILABLE",
            )
        runtime = build_sandbox_runtime(self._runtime, rule_override)
        with self._lock:
            settings_context = (
                nullcontext()
                if self._model_settings_store is None
                else self._model_settings_store.transaction_lock()
            )
            with settings_context:
                if self._model_settings_store is not None:
                    _, registry = self._model_settings_store.registry_snapshot(
                        required_verified_profile_id=model_profile_id,
                        require_assigned_profiles_verified=True,
                    )
                    if model_profile_id is not None:
                        registry = self._sandbox_registry(
                            runtime,
                            registry,
                            agent_id=rule_override["agent_id"],
                            profile_id=model_profile_id,
                        )
                    runtime = bind_model_routes(runtime, registry)
                elif model_profile_id is not None:
                    raise ControlUnavailable(
                        "模型设置服务未配置",
                        code="MODEL_SETTINGS_UNAVAILABLE",
                    )
                view = self._create_task_with_runtime(
                    runtime,
                    title=title,
                    user_request=user_request,
                    content_type=content_type,
                    target_platforms=target_platforms,
                    initial_inputs=initial_inputs,
                    profile_id=profile_id,
                    workflow_mode=workflow_mode,
                    skip_gates=skip_gates,
                    execution_group=execution_group,
                )
                task_id = view["task"]["task_id"]
                self._store.append_event(
                    task_id,
                    "control.sandbox_rule_bound",
                    {"agent_id": rule_override["agent_id"]},
                    actor=self._user_actor_id,
                )
                sandbox = {"agent_id": rule_override["agent_id"]}
                if model_profile_id is not None:
                    sandbox["model_profile_id"] = model_profile_id
                return {"task": view["task"], "sandbox": sandbox}

    def list_agents(self) -> list[dict[str, Any]]:
        snapshot = self._runtime.to_snapshot()
        stages = {stage["id"]: stage for stage in snapshot["stages"]}
        gates = {gate["stage_id"]: gate for gate in snapshot["gates"]}
        routed_runtime: WorkflowRuntime | None = None
        if self._model_settings_store is not None:
            _, registry = self._model_settings_store.registry_snapshot()
            routed_runtime = bind_model_routes(self._runtime, registry)
        items: list[dict[str, Any]] = []
        for agent_id, agent in snapshot["agents"].items():
            model_assignment = self._agent_model_assignment(
                agent_id,
                agent,
                routed_runtime,
            )
            stage_profiles = agent.get("stages", {})
            items.append(
                {
                    "id": agent_id,
                    "version": agent["version"],
                    "name": agent["name"],
                    "mission": agent["mission"],
                    "responsibilities": agent["responsibilities"],
                    "forbidden": agent["forbidden"],
                    "workflow_sections": agent["workflow_sections"],
                    "tools": agent["tools"],
                    "failure_route": agent["failure_route"],
                    "model_assignment": model_assignment,
                    "stages": [
                        {
                            **self._public_stage(stages[stage_id], gates),
                            "instructions": stage_profiles[stage_id]["instructions"],
                        }
                        for stage_id in snapshot["stage_order"]
                        if stage_id in stage_profiles
                    ],
                }
            )
        return items

    def get_workflow_view(self) -> dict[str, Any]:
        return self._workflow_view_from_snapshot(self._runtime.to_snapshot())

    def get_model_settings(self) -> dict[str, Any]:
        return self._require_model_settings_store().public_view()

    def update_model_settings(
        self,
        *,
        expected_revision: int,
        profiles: list[dict[str, Any]],
        assignments: dict[str, Any],
    ) -> dict[str, Any]:
        with self._lock:
            settings_store = self._require_model_settings_store()
            with settings_store.transaction_lock():
                return self._update_model_settings_locked(
                    expected_revision=expected_revision,
                    profiles=profiles,
                    assignments=assignments,
                )

    def _update_model_settings_locked(
        self,
        *,
        expected_revision: int,
        profiles: list[dict[str, Any]],
        assignments: dict[str, Any],
    ) -> dict[str, Any]:
        settings_store = self._require_model_settings_store()
        revision, current_registry = settings_store.registry_snapshot()
        if revision != expected_revision:
            raise ModelSettingsRevisionConflict(
                f"模型设置修订冲突：期望 {expected_revision}，当前 {revision}"
            )
        document, pending_api_keys = self._merge_model_registry_update(
            current_registry,
            profiles,
            assignments,
        )
        next_registry = load_model_registry(document)
        bind_model_routes(self._runtime, next_registry)
        removed_ids = set(current_registry.profiles_by_id) - set(
            next_registry.profiles_by_id
        )
        referenced_ids = self._referenced_task_profile_ids()
        blocked_ids = sorted(removed_ids & referenced_ids)
        if blocked_ids:
            raise ControlConflict(
                "模型 profile 已被任务快照引用，不能删除："
                + ", ".join(blocked_ids),
                code="MODEL_PROFILE_IN_USE",
            )
        settings_before = (
            settings_store.path.read_bytes() if pending_api_keys else None
        )
        result = settings_store.replace_registry(
            next_registry.to_document(),
            expected_revision=expected_revision,
            actor=self._user_actor_id,
        )
        if not pending_api_keys:
            return result
        try:
            self._persist_api_keys(pending_api_keys)
        except Exception:
            if settings_before is not None:
                self._atomic_replace_bytes(settings_store.path, settings_before)
                settings_store.registry_snapshot()
            raise
        return settings_store.public_view()

    def test_model_profile(
        self,
        profile_id: str,
        *,
        expected_revision: int,
        override_base_url: str | None = None,
        override_model: str | None = None,
    ) -> dict[str, Any]:
        import dataclasses

        settings_store = self._require_model_settings_store()
        router = self._model_gateway_router
        if router is None or not callable(getattr(router, "probe", None)):
            raise ControlUnavailable(
                "模型网关路由器未配置",
                code="MODEL_ROUTER_UNAVAILABLE",
            )
        revision, registry = settings_store.registry_snapshot()
        if revision != expected_revision:
            raise ModelSettingsRevisionConflict(
                f"模型设置修订冲突：期望 {expected_revision}，当前 {revision}"
            )
        profile = registry.profiles_by_id.get(profile_id)
        if profile is None:
            raise ValueError(f"模型设置错误：profile 不存在：{profile_id}")
        if not profile.enabled:
            raise ValueError(f"模型设置错误：profile 已禁用：{profile_id}")
        # 如果前端传来了临时覆盖值（尚未保存），用临时副本去 probe，不写磁盘
        probe_profile = profile
        overrides: dict[str, Any] = {}
        if override_base_url is not None:
            overrides["base_url"] = override_base_url
        if override_model is not None:
            overrides["model"] = override_model
        if overrides:
            probe_profile = dataclasses.replace(profile, **overrides)
        probe = router.probe(probe_profile)
        settings = settings_store.mark_verified(
            profile.id,
            expected_revision=revision,
            actor=self._user_actor_id,
        )
        return {
            "probe": {
                key: probe[key]
                for key in ("profile_id", "model", "latency_ms")
                if key in probe
            },
            "settings": settings,
        }

    def _create_task_with_runtime(
        self,
        runtime: WorkflowRuntime,
        *,
        title: str,
        user_request: str,
        content_type: str,
        target_platforms: Sequence[str],
        initial_inputs: dict[str, Any] | None,
        set_current: bool = True,
        source: str = "content",
        profile_id: str = "general",
        workflow_mode: str = "standard",
        skip_gates: list[str] | None = None,
        execution_group: str | None = None,
    ) -> dict[str, Any]:
        normalized_content_type = (
            content_type.strip() if isinstance(content_type, str) else content_type
        )
        platforms = self._normalize_target_platforms(target_platforms)
        if not platforms:
            raise ControlConflict(
                "任务至少选择一个目标平台",
                code="TARGET_PLATFORM_REQUIRED",
            )
        supplied_inputs = self._normalize_initial_inputs(initial_inputs)
        if "platform_plan" in supplied_inputs:
            raise ControlConflict(
                "platform_plan 由系统根据目标平台生成，不接受外部覆盖",
                code="PLATFORM_PLAN_READ_ONLY",
            )
        supplied_inputs["platform_plan"] = build_platform_plan(platforms)
        normalized_input_names = {
            "target_platform" if name == "target_platforms" else name
            for name in supplied_inputs
        }
        unknown = normalized_input_names - set(runtime.initial_inputs)
        if unknown:
            raise ControlConflict(
                f"initial_inputs 包含工作流未声明的输入：{sorted(unknown)}",
                code="UNKNOWN_INITIAL_INPUT",
            )
        with self._lock:
            task = self._store.create_task(
                title=title,
                user_request=user_request,
                content_type=normalized_content_type,
                target_platforms=platforms,
                workflow_snapshot=runtime.to_snapshot(),
                initial_inputs=supplied_inputs,
                set_current=set_current,
                source=source,
                profile_id=profile_id,
                workflow_mode=workflow_mode,
                skip_gates=skip_gates,
                execution_group=execution_group,
            )
            self._store.append_event(
                task["task_id"],
                "control.task_created",
                {
                    "workflow_digest": task["workflow_digest"],
                    "target_platforms": task["target_platforms"],
                    "source": source,
                    "profile_id": task.get("profile_id", profile_id),
                },
                actor=self._user_actor_id,
            )
        return self.get_task_view(task["task_id"])

    # ── GEO submission ─────────────────────────────────────────────────

    _GEO_ALLOWED_PLATFORMS: frozenset[str] = frozenset(
        {"wechat", "toutiao_long", "toutiao_micro", "baijiahao", "zhihu", "douyin"}
    )
    _GEO_LOSSY_TEXT_PATTERN = re.compile(r"\?{4,}|\ufffd")

    @classmethod
    def _contains_lossy_geo_text(cls, value: Any) -> bool:
        pending = [value]
        visited: set[int] = set()
        while pending:
            item = pending.pop()
            if isinstance(item, str):
                if cls._GEO_LOSSY_TEXT_PATTERN.search(item) is not None:
                    return True
                continue
            if isinstance(item, Mapping):
                identity = id(item)
                if identity not in visited:
                    visited.add(identity)
                    pending.extend(item.values())
                continue
            if isinstance(item, Sequence) and not isinstance(
                item, (str, bytes, bytearray)
            ):
                identity = id(item)
                if identity not in visited:
                    visited.add(identity)
                    pending.extend(item)
        return False

    def geo_submit(
        self,
        *,
        title: str,
        target_platforms: Sequence[str],
        approved_draft: dict[str, Any],
        approved_topic: dict[str, Any],
        approved_fact_pack: dict[str, Any],
        source_project_id: int | None = None,
        source_record_id: int | None = None,
        revision: int | None = None,
        submit_hash: str | None = None,
        profile_id: str = "general",
        materials_reviewed: bool = True,
    ) -> dict[str, Any]:
        """Accept reviewed materials or pending references into the profile workflow.

        Creates a task with ``source='geo'`` and ``set_current=False``,
        injects three GEO-produced artifacts (``approved_draft``,
        ``approved_topic``, ``approved_fact_pack``), then advances
        ``current_stage`` to ``platform_adaptation`` for reviewed materials.
        Pending hypotheses are reference documents at ``intake`` and never
        become approved artifacts until the regular workflow reviews them.

        ``platform_plan`` and ``target_platform`` are auto-generated by
        ``_create_task_with_runtime`` during ``create_task`` and do not
        need to be supplied by the caller.
        """
        from tax_agents.data_paths import normalize_profile_id, resolve_profile_dir
        import json

        if not isinstance(profile_id, str) or not profile_id.strip():
            raise ControlValidationError("GEO 投稿必须选择有效画像", code="GEO_PROFILE_INVALID")
        try:
            profile_id = normalize_profile_id(profile_id)
        except ValueError as exc:
            raise ControlValidationError("GEO 投稿画像格式无效", code="GEO_PROFILE_INVALID") from exc
        try:
            profile_config = json.loads((resolve_profile_dir(profile_id) / "profile.json").read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as exc:
            raise ControlValidationError("GEO 投稿画像不存在或配置不可读", code="GEO_PROFILE_INVALID") from exc
        if not isinstance(profile_config, dict) or profile_config.get("profile_id") != profile_id:
            raise ControlValidationError("GEO 投稿画像配置身份不匹配", code="GEO_PROFILE_INVALID")
        if type(materials_reviewed) is not bool:
            raise ControlValidationError("物料审核状态必须是布尔值", code="GEO_REVIEW_INVALID")
        normalized_title = title.strip()
        if self._contains_lossy_geo_text(
            {
                "title": normalized_title,
                "approved_draft": approved_draft,
                "approved_topic": approved_topic,
                "approved_fact_pack": approved_fact_pack,
            }
        ):
            raise ControlValidationError(
                "GEO 投稿文本疑似经过有损字符编码，已拒绝创建任务，请使用 UTF-8 原文重试",
                code="GEO_TEXT_ENCODING_INVALID",
            )

        normalized = self._normalize_target_platforms(target_platforms)
        invalid = set(normalized) - self._GEO_ALLOWED_PLATFORMS
        if invalid:
            raise ControlConflict(
                f"GEO 只支持图文平台，不支持：{', '.join(sorted(invalid))}",
                code="GEO_PLATFORM_UNSUPPORTED",
            )
        submission_identity = sha256(json.dumps({
            "title": normalized_title,
            "profile_id": profile_id,
            "platforms": sorted(normalized),
            "source_project_id": source_project_id,
            "source_record_id": source_record_id,
            "revision": revision,
            "materials_reviewed": materials_reviewed,
            "approved_topic": approved_topic,
            "approved_draft": approved_draft,
            "approved_fact_pack": approved_fact_pack,
        }, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
        # The lookup and all initial writes must share one SQLite write
        # transaction, and acquire self._lock first to match create_task lock order.
        with self._lock, self._store.transaction():
            if submit_hash:
                existing_tasks = self._store.list_tasks(source="geo")
                for t in existing_tasks:
                    if t.get("status") not in {"cancelled", "failed"}:
                        geo_meta_art = self._store.get_active_artifact(
                            t["task_id"], "geo_metadata"
                        )
                        if (
                            geo_meta_art
                            and isinstance(geo_meta_art.get("content"), Mapping)
                            and geo_meta_art["content"].get("submit_hash")
                            == submit_hash
                            and geo_meta_art["content"].get("submission_identity") == submission_identity
                        ):
                            logger.info(
                                "GEO 投稿命中幂等缓存 task_id=%s submit_hash=%s",
                                t["task_id"],
                                submit_hash,
                            )
                            return self.get_task_view(t["task_id"])

            task = self.create_task(
                title=normalized_title,
                user_request=f"[GEO 投稿] {normalized_title}",
                content_type="article",
                target_platforms=normalized,
                initial_inputs=None if materials_reviewed else {
                    "reference_document": {
                        "filename": "geo-attribution.md",
                        "content": "[GEO 待核实参考资料，尚未通过事实审核]\n" + str(
                            approved_draft.get("body") or approved_draft.get("draft_text") or ""
                        ),
                    },
                },
                set_current=False,
                source="geo",
                profile_id=profile_id,
                workflow_mode="standard",
            )
            task_id = task["task"]["task_id"]

            # Inject the three GEO-produced artifacts. These substitute for
            # the stages that run *before* platform_adaptation in a normal
            # tax workflow (topic → fact_check → draft).
            geo_artifacts: dict[str, dict[str, Any]] = {
                "approved_topic": approved_topic,
                "approved_draft": approved_draft,
                "approved_fact_pack": approved_fact_pack,
            }
            for artifact_type, content in (geo_artifacts.items() if materials_reviewed else []):
                self._store.save_artifact(
                    task_id=task_id,
                    artifact_type=artifact_type,
                    content=content,
                    path=None,
                    producer_stage="intake",
                    producer_agent="geo",
                    status="active",
                )

            # 保存 GEO 溯源元数据产物与幂等凭证
            self._store.save_artifact(
                task_id=task_id,
                artifact_type="geo_metadata",
                content={
                    "source_project_id": source_project_id,
                    "source_record_id": source_record_id,
                    "revision": revision,
                    "submit_hash": submit_hash,
                    "submission_identity": submission_identity,
                    "profile_id": profile_id,
                    "materials_reviewed": materials_reviewed,
                    "review_status": "approved" if materials_reviewed else "pending",
                },
                path=None,
                producer_stage="intake",
                producer_agent="geo",
                status="active",
            )
            # Advance the task to platform_adaptation — GEO has already
            # produced everything that earlier stages would produce.
            if materials_reviewed:
                self._store.update_task(
                    task_id, expected_revision=1,
                    current_stage="platform_adaptation",
                )

            self._store.append_event(
                task_id,
                "geo_artifacts_injected" if materials_reviewed else "geo_reference_submitted",
                {
                    "artifact_types": sorted(geo_artifacts) if materials_reviewed else [],
                    "source": "geo",
                    "advanced_to": "platform_adaptation" if materials_reviewed else "intake",
                    "profile_id": profile_id,
                    "materials_reviewed": materials_reviewed,
                },
                actor=self._user_actor_id,
            )
            return self.get_task_view(task_id)

    # ── Local pre-authored direct import (zero-LLM fast path) ──────────

    def create_local_import_task(
        self,
        *,
        title: str,
        target_platforms: Sequence[str],
        platform_versions: Mapping[str, Mapping[str, Any]],
        profile_id: str = "general",
        primary_keyword: str = "",
        search_keywords: Sequence[str] = (),
        geo_questions: Sequence[str] = (),
        facts: Sequence[Mapping[str, Any]] = (),
        external_published_works: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None = None,
        auto_approve_prefill: bool = False,
        finalize: bool = True,
        set_current: bool = True,
        execution_group: str | None = None,
    ) -> dict[str, Any]:
        """Import locally prepared copy directly to prefill_gate with zero LLM calls."""
        if "manual_handoff" in self._runtime.stages_by_id:
            raise ControlConflict(
                "社区基础运行不提供本地成品导入",
                code="COMMUNITY_LOCAL_IMPORT_UNAVAILABLE",
            )
        from tax_agents.data_paths import normalize_profile_id, resolve_profile_dir
        from tax_agents.local_import import (
            LOCAL_IMPORT_ALLOWED_PLATFORM_SET,
            build_local_import_draft_and_reviews,
            build_local_import_platform_plan,
            build_local_import_topic_and_facts,
            default_local_import_skip_gates,
            normalize_and_validate_local_import_copies,
            normalize_external_published_works,
        )

        if not isinstance(title, str) or not title.strip():
            raise ControlValidationError("本地导入标题不能为空", code="LOCAL_IMPORT_TITLE_REQUIRED")
        clean_title = title.strip()[:200]
        try:
            clean_profile_id = normalize_profile_id(profile_id)
        except ValueError as exc:
            raise ControlValidationError("画像 ID 格式无效", code="LOCAL_IMPORT_PROFILE_INVALID") from exc
        profile_file = resolve_profile_dir(clean_profile_id) / "profile.json"
        if not profile_file.is_file():
            raise ControlValidationError(
                f"画像配置不存在：{clean_profile_id}",
                code="LOCAL_IMPORT_PROFILE_INVALID",
            )
        normalized_platforms = self._normalize_target_platforms(target_platforms)
        invalid_platforms = sorted(set(normalized_platforms) - LOCAL_IMPORT_ALLOWED_PLATFORM_SET)
        if invalid_platforms:
            raise ControlConflict(
                f"本地直通车暂不支持平台：{', '.join(invalid_platforms)}",
                code="LOCAL_IMPORT_PLATFORM_UNSUPPORTED",
            )
        if not isinstance(platform_versions, Mapping) or not platform_versions:
            raise ControlValidationError("请至少提供一个平台的成品文案", code="LOCAL_IMPORT_COPY_REQUIRED")
        if self._contains_lossy_geo_text({"title": clean_title, "platform_versions": dict(platform_versions)}):
            raise ControlValidationError(
                "导入文案包含疑似乱码字符，请确保使用 UTF-8 原文",
                code="LOCAL_IMPORT_ENCODING_INVALID",
            )
        try:
            normalized_external = normalize_external_published_works(external_published_works)
        except ValueError as exc:
            raise ControlValidationError(str(exc), code="EXTERNAL_WORKS_INVALID") from exc

        initial_plan = build_local_import_platform_plan(normalized_platforms, uploaded_assets=())
        temp_topic, temp_facts = build_local_import_topic_and_facts(
            task_id="pending",
            title=clean_title,
            primary_keyword=primary_keyword,
            search_keywords=search_keywords,
            geo_questions=geo_questions,
            facts=facts,
        )
        normalized_versions, copy_errors, copy_warnings = normalize_and_validate_local_import_copies(
            target_platforms=normalized_platforms,
            raw_platform_versions=platform_versions,
            platform_plan=initial_plan,
            approved_topic=temp_topic,
            approved_fact_pack=temp_facts,
            profile_id=clean_profile_id,
        )
        if copy_errors:
            first = copy_errors[0]
            raise ControlConflict(
                f"导入文案未通过平台预检（{first.get('platform', '')} · {first.get('code', '')}）：{first.get('message', '')}",
                code="LOCAL_IMPORT_CONTRACT_INVALID",
                details={"violations": copy_errors, "warnings": copy_warnings},
            )

        skip_gates = default_local_import_skip_gates(auto_approve_prefill=bool(auto_approve_prefill))
        with self._lock:
            runtime = self._runtime
            if self._model_settings_store is not None:
                try:
                    _, registry = self._model_settings_store.registry_snapshot(
                        require_assigned_profiles_verified=False,
                    )
                    runtime = bind_model_routes(runtime, registry)
                except Exception:
                    runtime = self._runtime

            with self._store.transaction():
                # 使用 source="content" 保证任务在默认工作台与历史列表可见且完整走首评链路；
                # 通过 content_type="local_import" 与 platform_plan.delivery_mode 明确标识直通车任务。
                created = self._create_task_with_runtime(
                    runtime,
                    title=clean_title,
                    user_request=f"[本地成品直通车] {clean_title}",
                    content_type="local_import",
                    target_platforms=normalized_platforms,
                    initial_inputs=None,
                    set_current=set_current,
                    source="content",
                    profile_id=clean_profile_id,
                    workflow_mode="custom",
                    skip_gates=skip_gates,
                    execution_group=execution_group,
                )
                task_id = created["task"]["task_id"]
                approved_topic, approved_fact_pack = build_local_import_topic_and_facts(
                    task_id=task_id,
                    title=clean_title,
                    primary_keyword=primary_keyword,
                    search_keywords=search_keywords,
                    geo_questions=geo_questions,
                    facts=facts,
                )
                # 覆盖写入带 delivery_mode="local_import" 的 platform_plan
                self._store.save_artifact(
                    task_id,
                    "platform_plan",
                    content=initial_plan,
                    producer_stage="intake",
                    producer_agent="human",
                    evidence=({"source": "local_import"},),
                )
                self._store.save_artifact(
                    task_id,
                    "approved_topic",
                    content=approved_topic,
                    producer_stage="intake",
                    producer_agent="human",
                    evidence=({"source": "local_import"},),
                )
                self._store.save_artifact(
                    task_id,
                    "approved_fact_pack",
                    content=approved_fact_pack,
                    producer_stage="intake",
                    producer_agent="human",
                    evidence=({"source": "local_import"},),
                )
                approved_draft, platform_copy, reviewed_copy = build_local_import_draft_and_reviews(
                    title=clean_title,
                    platform_plan=initial_plan,
                    platform_versions=normalized_versions,
                    warnings=copy_warnings,
                )
                self._store.save_artifact(
                    task_id,
                    "approved_draft",
                    content=approved_draft,
                    producer_stage="intake",
                    producer_agent="human",
                    evidence=({"source": "local_import"},),
                )
                copy_artifact = self._store.save_artifact(
                    task_id,
                    "platform_copy",
                    content=platform_copy,
                    producer_stage="platform_adaptation",
                    producer_agent="human",
                    evidence=({"source": "local_import"},),
                )
                self._store.save_artifact(
                    task_id,
                    "reviewed_copy",
                    content=reviewed_copy,
                    producer_stage="copy_review",
                    producer_agent="human",
                    parent_ids=[copy_artifact["artifact_id"]],
                    evidence=({"source": "local_import"},),
                )
                self._store.save_artifact(
                    task_id,
                    "local_import_media_staging",
                    content={"assets": [], "finalized": False},
                    producer_stage="intake",
                    producer_agent="human",
                    evidence=({"source": "local_import"},),
                )
                if normalized_external:
                    self._store.save_artifact(
                        task_id,
                        "external_published_works",
                        content={
                            "works": normalized_external,
                            "recorded_by": self._user_actor_id,
                        },
                        producer_stage="intake",
                        producer_agent="human",
                        evidence=({"source": "local_import"},),
                    )
                self._store.append_event(
                    task_id,
                    "control.local_import_created",
                    {
                        "profile_id": clean_profile_id,
                        "target_platforms": normalized_platforms,
                        "auto_approve_prefill": bool(auto_approve_prefill),
                        "geo_questions_count": len(approved_topic.get("geo_questions") or []),
                        "external_works_platforms": sorted(normalized_external),
                        "warnings_count": len(copy_warnings),
                    },
                    actor=self._user_actor_id,
                )

        if finalize:
            finalized = self.finalize_local_import_task(task_id)
            return {
                **finalized,
                "warnings": [*copy_warnings, *(finalized.get("warnings") or [])],
            }
        return {
            "task_id": task_id,
            "finalized": False,
            "warnings": copy_warnings,
            "view": self.get_task_view(task_id),
        }

    def save_local_import_media(
        self,
        task_id: str,
        *,
        platform: str,
        kind: str,
        data: bytes | None = None,
        source_path: Path | None = None,
        original_filename: str = "",
        also_platforms: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Stream-verified local cover/video upload staged before import finalize."""
        if "manual_handoff" in self._runtime.stages_by_id:
            raise ControlConflict(
                "社区基础运行不提供本地成品媒体导入",
                code="COMMUNITY_LOCAL_IMPORT_UNAVAILABLE",
            )
        from tax_agents.local_import import (
            clone_local_import_asset_to_platform,
            validate_local_import_media_target,
            write_local_import_image_bytes,
            write_local_import_video_file,
        )

        self.ensure_task_write_allowed(task_id)
        with self._task_execution_lock(task_id), self._lock, self._store.transaction():
            task = self._store.get_task(task_id)
            if task.get("content_type") != "local_import":
                raise ControlConflict("仅本地直通车任务支持导入媒体文件", code="LOCAL_IMPORT_TASK_REQUIRED")
            if task.get("deleted_at") is not None or task.get("status") in {"completed", "cancelled"}:
                raise ControlConflict("当前任务状态不允许上传导入媒体", code="LOCAL_IMPORT_STATE_INVALID")
            staging = self._store.get_active_artifact(task_id, "local_import_media_staging")
            staging_content = (
                deepcopy(staging["content"])
                if isinstance(staging, Mapping) and isinstance(staging.get("content"), Mapping)
                else {"assets": [], "finalized": False}
            )
            if staging_content.get("finalized") is True:
                raise ControlConflict("导入包已封板，不能重复上传媒体", code="LOCAL_IMPORT_ALREADY_FINALIZED")
            target_platforms = task.get("target_platforms") or ()
            try:
                clean_platform, clean_kind = validate_local_import_media_target(
                    platform, kind, target_platforms
                )
                extra_targets: list[str] = []
                for extra in also_platforms:
                    if not isinstance(extra, str) or not extra.strip():
                        continue
                    extra_plat, _ = validate_local_import_media_target(
                        extra, clean_kind, target_platforms
                    )
                    if extra_plat != clean_platform and extra_plat not in extra_targets:
                        extra_targets.append(extra_plat)
                if clean_kind == "video":
                    asset = write_local_import_video_file(
                        artifact_root=self._store.artifact_root,
                        task_id=task_id,
                        platform=clean_platform,
                        kind=clean_kind,
                        source_path=source_path,
                        data=data,
                        original_filename=original_filename,
                    )
                else:
                    raw_bytes = (
                        Path(source_path).read_bytes()
                        if source_path is not None
                        else (data or b"")
                    )
                    asset = write_local_import_image_bytes(
                        artifact_root=self._store.artifact_root,
                        task_id=task_id,
                        platform=clean_platform,
                        kind=clean_kind,
                        data=raw_bytes,
                        original_filename=original_filename,
                    )
                cloned_assets = [
                    clone_local_import_asset_to_platform(
                        artifact_root=self._store.artifact_root,
                        task_id=task_id,
                        source_asset=asset,
                        target_platform=extra_plat,
                    )
                    for extra_plat in extra_targets
                ]
            except ValueError as exc:
                raise ControlValidationError(str(exc), code="LOCAL_IMPORT_MEDIA_INVALID") from exc

            new_assets = [asset, *cloned_assets]
            replaced_keys = {(item["platform"], item["kind"]) for item in new_assets}
            assets = [
                item
                for item in (staging_content.get("assets") or [])
                if isinstance(item, Mapping)
                and (item.get("platform"), item.get("kind")) not in replaced_keys
            ]
            assets.extend(new_assets)
            staging_content["assets"] = assets
            self._store.save_artifact(
                task_id,
                "local_import_media_staging",
                content=staging_content,
                producer_stage="media_production",
                producer_agent="human",
                evidence=({"source": "local_import_media_upload", "sha256": asset["sha256"]},),
            )
            self._store.append_event(
                task_id,
                "control.local_import_media_uploaded",
                {
                    "platform": clean_platform,
                    "also_platforms": extra_targets,
                    "kind": clean_kind,
                    "asset_id": asset["asset_id"],
                    "bytes": asset["bytes"],
                    "sha256": asset["sha256"],
                },
                actor=self._user_actor_id,
            )
        return {
            "asset": asset,
            "cloned_assets": cloned_assets,
            "view": self.get_task_view(task_id),
        }

    def finalize_local_import_task(
        self,
        task_id: str,
        *,
        auto_approve_prefill: bool | None = None,
    ) -> dict[str, Any]:
        """Seal uploaded covers & copy into verified media_package and advance to prefill_gate."""
        if "manual_handoff" in self._runtime.stages_by_id:
            raise ControlConflict(
                "社区基础运行不提供本地成品导入",
                code="COMMUNITY_LOCAL_IMPORT_UNAVAILABLE",
            )
        from tax_agents.local_import import (
            build_local_import_media_artifacts,
            build_local_import_platform_plan,
            default_local_import_skip_gates,
        )

        self.ensure_task_write_allowed(task_id)
        with self._task_execution_lock(task_id), self._lock, self._store.transaction():
            task = self._store.get_task(task_id)
            if task.get("content_type") != "local_import":
                raise ControlConflict("仅本地直通车任务支持封板", code="LOCAL_IMPORT_TASK_REQUIRED")
            staging = self._store.get_active_artifact(task_id, "local_import_media_staging")
            staging_content = (
                deepcopy(staging["content"])
                if isinstance(staging, Mapping) and isinstance(staging.get("content"), Mapping)
                else {"assets": [], "finalized": False}
            )
            if staging_content.get("finalized") is True:
                return {
                    "task_id": task_id,
                    "finalized": True,
                    "idempotent": True,
                    "warnings": [],
                    "view": self.get_task_view(task_id),
                }
            uploaded_assets = [
                item for item in (staging_content.get("assets") or []) if isinstance(item, Mapping)
            ]
            final_plan = build_local_import_platform_plan(
                task.get("target_platforms") or (),
                uploaded_assets=uploaded_assets,
                require_video=True,
            )
            try:
                media_package, reviewed_media, media_warnings = build_local_import_media_artifacts(
                    platform_plan=final_plan,
                    uploaded_assets=uploaded_assets,
                    asset_root=self._store.artifact_root,
                )
            except ValueError as exc:
                raise ControlConflict(str(exc), code="LOCAL_IMPORT_MEDIA_INVALID") from exc

            self._store.save_artifact(
                task_id,
                "platform_plan",
                content=final_plan,
                producer_stage="media_production",
                producer_agent="human",
                evidence=({"source": "local_import_finalize"},),
            )
            media_artifact = self._store.save_artifact(
                task_id,
                "media_package",
                content=media_package,
                producer_stage="media_production",
                producer_agent="human",
                evidence=({"source": "local_import_finalize"},),
            )
            self._store.save_artifact(
                task_id,
                "reviewed_media_package",
                content=reviewed_media,
                producer_stage="media_review",
                producer_agent="human",
                parent_ids=[media_artifact["artifact_id"]],
                evidence=({"source": "local_import_finalize"},),
            )
            staging_content["finalized"] = True
            self._store.save_artifact(
                task_id,
                "local_import_media_staging",
                content=staging_content,
                producer_stage="media_review",
                producer_agent="human",
                evidence=({"source": "local_import_finalize"},),
            )
            if auto_approve_prefill is not None:
                skip_gates = default_local_import_skip_gates(
                    auto_approve_prefill=bool(auto_approve_prefill)
                )
                with self._store._lock:
                    self._store._connection.execute(
                        "UPDATE tasks SET skip_gates_json = ? WHERE task_id = ?",
                        (json.dumps(skip_gates, ensure_ascii=False), task_id),
                    )
            current = self._store.get_task(task_id)
            self._store.update_task(
                task_id,
                expected_revision=current["revision"],
                status="ready",
                current_stage="prefill_gate",
            )
            # 通过原生 Orchestrator.step 打开 prefill_gate 门禁实例，复用标准产物绑定逻辑
            gate_result = Orchestrator(self._store, {}).step(task_id)
            self._store.append_event(
                task_id,
                "control.local_import_finalized",
                {
                    "asset_count": len(uploaded_assets),
                    "stage_id": "prefill_gate",
                    "gate_status": gate_result.get("status"),
                },
                actor=self._user_actor_id,
            )
        return {
            "task_id": task_id,
            "finalized": True,
            "idempotent": False,
            "warnings": media_warnings,
            "view": self.get_task_view(task_id),
        }

    def record_external_published_works(
        self,
        task_id: str,
        *,
        works: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    ) -> dict[str, Any]:
        """Attach/merge external video platform URLs (douyin/kuaishou/bilibili/shipinhao) into GEO sync."""
        if "manual_handoff" in self._runtime.stages_by_id:
            raise ControlConflict(
                "社区基础运行通过人工发布门禁登记作品",
                code="COMMUNITY_EXTERNAL_PUBLICATION_IMPORT_DISABLED",
            )
        from tax_agents.local_import import normalize_external_published_works

        self.ensure_task_write_allowed(task_id)
        try:
            incoming = normalize_external_published_works(works)
        except ValueError as exc:
            raise ControlValidationError(str(exc), code="EXTERNAL_WORKS_INVALID") from exc
        if not incoming:
            raise ControlValidationError("请至少提供一条有效的外部视频作品链接", code="EXTERNAL_WORKS_REQUIRED")
        with self._task_execution_lock(task_id), self._lock, self._store.transaction():
            task = self._store.get_task(task_id)
            if task.get("deleted_at") is not None or task.get("status") == "deleted":
                raise ControlConflict("已删除任务不能补录外部视频链接", code="EXTERNAL_WORKS_TASK_INVALID")
            existing = self._store.get_active_artifact(task_id, "external_published_works")
            merged: dict[str, dict[str, Any]] = {}
            if isinstance(existing, Mapping) and isinstance(existing.get("content"), Mapping):
                prior_works = existing["content"].get("works")
                if isinstance(prior_works, Mapping):
                    for k, v in prior_works.items():
                        if isinstance(v, Mapping):
                            merged[str(k)] = deepcopy(dict(v))
            merged.update(incoming)
            artifact = self._store.save_artifact(
                task_id,
                "external_published_works",
                content={
                    "works": merged,
                    "recorded_by": self._user_actor_id,
                },
                producer_stage=task["current_stage"],
                producer_agent="human",
                evidence=({"source": "external_video_supplement", "platforms": sorted(incoming)},),
            )
            updated = self._store.update_task(
                task_id,
                expected_revision=task["revision"],
                status=task["status"],
            )
            self._store.append_event(
                task_id,
                "control.external_published_works_recorded",
                {
                    "platforms": sorted(incoming),
                    "total_external_platforms": sorted(merged),
                    "artifact_id": artifact["artifact_id"],
                    "revision": updated["revision"],
                },
                actor=self._user_actor_id,
            )
        return {
            "artifact_id": artifact["artifact_id"],
            "revision": updated["revision"],
            "platforms": sorted(merged),
            "view": self.get_task_view(task_id),
        }

    @staticmethod
    def _normalize_target_platforms(
        target_platforms: Sequence[str],
    ) -> list[str]:
        if isinstance(target_platforms, (str, bytes)) or not isinstance(
            target_platforms, Sequence
        ):
            raise ControlConflict(
                "target_platforms 必须是字符串数组",
                code="TARGET_PLATFORM_INVALID",
            )
        normalized: list[str] = []
        for value in target_platforms:
            if not isinstance(value, str) or not value.strip():
                raise ControlConflict(
                    "目标平台必须是非空字符串",
                    code="TARGET_PLATFORM_INVALID",
                )
            platform = LEGACY_PLATFORM_ALIASES.get(value.strip(), value.strip())
            if platform not in SUPPORTED_TARGET_PLATFORMS:
                raise ControlConflict(
                    f"不支持的目标平台：{platform}",
                    code="TARGET_PLATFORM_UNSUPPORTED",
                )
            if platform in normalized:
                raise ControlConflict(
                    "目标平台不得重复",
                    code="TARGET_PLATFORM_DUPLICATE",
                )
            normalized.append(platform)
        return normalized

    @staticmethod
    def _normalize_initial_inputs(
        initial_inputs: dict[str, Any] | None,
    ) -> dict[str, Any]:
        if initial_inputs is None:
            return {}
        if not isinstance(initial_inputs, dict):
            raise ControlConflict(
                "initial_inputs 必须是对象",
                code="INITIAL_INPUT_INVALID",
            )
        normalized = dict(initial_inputs)
        if "geo_feedback" in normalized:
            from .geo_source_feedback import normalize_geo_feedback
            normalized["geo_feedback"] = normalize_geo_feedback(normalized["geo_feedback"])
        reference_document = normalized.get("reference_document")
        if reference_document is not None:
            normalized["reference_document"] = (
                ControlService._normalize_reference_document(reference_document)
            )
        return normalized

    @staticmethod
    def _normalize_reference_document(value: Any) -> dict[str, Any]:
        if not isinstance(value, dict) or set(value) != {"filename", "content"}:
            raise ControlConflict(
                "参考文档必须包含 filename 和 content",
                code="REFERENCE_DOCUMENT_INVALID",
            )
        filename = value["filename"]
        content = value["content"]
        if not isinstance(filename, str) or not filename.strip():
            raise ControlConflict(
                "参考文档文件名不能为空",
                code="REFERENCE_DOCUMENT_INVALID",
            )
        filename = filename.strip()
        if (
            len(filename) > 255
            or "/" in filename
            or "\\" in filename
            or not filename.casefold().endswith(".md")
        ):
            raise ControlConflict(
                "参考文档仅支持 .md 文件名",
                code="REFERENCE_DOCUMENT_INVALID",
            )
        if not isinstance(content, str) or not content.strip() or "\x00" in content:
            raise ControlConflict(
                "参考文档内容必须是非空 UTF-8 文本",
                code="REFERENCE_DOCUMENT_INVALID",
            )
        if len(content) > MAX_REFERENCE_DOCUMENT_CHARACTERS:
            raise ControlConflict(
                f"参考文档内容超过 {MAX_REFERENCE_DOCUMENT_CHARACTERS} 字符限制",
                code="REFERENCE_DOCUMENT_TOO_LARGE",
            )
        return {
            "filename": filename,
            "content": content,
            "sha256": sha256(content.encode("utf-8")).hexdigest(),
            "char_count": len(content),
        }

    def list_tasks(
        self, status: str | None = None, *, source: str | None = "content"
    ) -> list[dict[str, Any]]:
        current_task_id = self._store.get_current_task_id()
        return [
            {
                **self._public_task(task),
                "is_current": task["task_id"] == current_task_id,
            }
            for task in self._store.list_task_summaries(status, source=source)
        ]

    def get_current_task_view(self) -> dict[str, Any]:
        current = self._store.get_current_task()
        if current is None:
            return {"task": None}
        return self.get_task_view(current["task_id"])

    def list_history_tasks(
        self, *, source: str | None = "content"
    ) -> list[dict[str, Any]]:
        return [
            {**self._public_task(task), "is_current": False}
            for task in self._store.list_history_task_summaries(source=source)
        ]

    def set_current_task(self, task_id: str) -> dict[str, Any]:
        self.ensure_task_write_allowed(task_id)
        with self._lock, self._store.transaction():
            previous = self._store.get_current_task()
            task = self._store.set_current_task(task_id)
            if previous is None or previous["task_id"] != task["task_id"]:
                self._store.append_event(
                    task["task_id"],
                    "control.task_made_current",
                    {
                        "previous_task_id": (
                            None if previous is None else previous["task_id"]
                        )
                    },
                    actor=self._user_actor_id,
                )
        return self.get_task_view(task["task_id"])

    def clear_current_task(self, task_id: str) -> dict[str, Any]:
        """Park the current task into history and leave workspace empty."""
        self.ensure_task_write_allowed(task_id)
        with self._lock, self._store.transaction():
            previous = self._store.get_current_task()
            if previous is None or previous["task_id"] != task_id:
                raise ControlConflict("当前任务已切换，未结束其他任务", code="CURRENT_TASK_CHANGED")
            parked = self._store.clear_current_task(expected_task_id=task_id)
            if parked is not None and not (
                self._migration_gate is not None
                and self._migration_gate.task_isolated(parked["task_id"])
            ):
                self._store.append_event(
                    parked["task_id"],
                    "control.task_parked",
                    {
                        "previous_task_id": (
                            None if previous is None else previous["task_id"]
                        ),
                        "current_stage": parked.get("current_stage"),
                        "status": parked.get("status"),
                    },
                    actor=self._user_actor_id,
                )
        return {"task": None}

    def delete_tasks(self, task_ids: Sequence[str]) -> dict[str, Any]:
        """Soft-delete history tasks. Current task is refused by store layer."""
        if not isinstance(task_ids, Sequence) or isinstance(task_ids, (str, bytes)):
            raise ValueError("task_ids 必须是字符串列表")
        unique_ids: list[str] = []
        seen: set[str] = set()
        for item in task_ids:
            if not isinstance(item, str) or not item.strip():
                raise ValueError("task_id 必须是非空字符串")
            task_id = item.strip()
            if task_id in seen:
                continue
            seen.add(task_id)
            unique_ids.append(task_id)
        for task_id in unique_ids:
            self.ensure_task_write_allowed(task_id)
            if self.task_run_in_flight(task_id):
                raise ControlConflict("任务仍在执行或已排队，不能删除", code="TASK_RUNNING")
        with ExitStack() as locks:
            for task_id in sorted(unique_ids):
                locks.enter_context(self._task_execution_lock(task_id))
            with self._run_slots_guard:
                for task_id in unique_ids:
                    if task_id in self._run_slots:
                        raise ControlConflict("任务仍在执行或已排队，不能删除", code="TASK_RUNNING")
            return self._delete_tasks_locked(unique_ids)

    def _delete_tasks_locked(self, unique_ids: list[str]) -> dict[str, Any]:
        with self._lock, self._store.transaction():
            current = self._store.get_current_task()
            current_id = None if current is None else current["task_id"]
            for task_id in unique_ids:
                if task_id == current_id:
                    raise ValueError("不能删除当前正在处理的任务，请先放回历史")
                task = self._store.get_task(task_id)
                self._store.append_event(
                    task_id,
                    "control.task_deleted",
                    {
                        "title": task.get("title"),
                        "current_stage": task.get("current_stage"),
                        "status": task.get("status"),
                    },
                    actor=self._user_actor_id,
                )
            deleted_ids = self._store.soft_delete_tasks(unique_ids)
        return {
            "deleted_task_ids": deleted_ids,
            "count": len(deleted_ids),
        }

    def get_task_timing(self, task_id: str) -> dict[str, Any]:
        from tax_agents.task_timing import build_timing_report

        return build_timing_report(self._store.get_timing_snapshot(task_id))

    def get_task_view(self, task_id: str) -> dict[str, Any]:
        task = self._store.get_task(task_id)
        runtime = load_workflow_runtime(task["workflow_snapshot"])
        stage = runtime.stages_by_id[task["current_stage"]]
        raw_artifacts = self._store.list_task_view_artifacts(task_id)
        artifacts = raw_artifacts
        artifacts = self._decorate_topic_history_for_view(
            artifacts, include_performance="manual_handoff" not in runtime.stages_by_id
        )
        artifacts = self._decorate_media_assets_for_view(task_id, artifacts)
        operations = self._store.list_tool_operations(task_id)

        def latest_artifact(artifact_type: str) -> Mapping[str, Any]:
            matches = [
                artifact
                for artifact in raw_artifacts
                if artifact.get("artifact_type") == artifact_type
            ]
            return matches[-1] if matches else {}

        approved_package = latest_artifact("approved_delivery_package")
        filled_draft_artifact = latest_artifact("filled_draft")
        fill_verification_artifact = latest_artifact("fill_verification")
        # 填充前预览：`approved_delivery_package` 要等 prefill_gate 审批通过才产生，
        # 但「填充前多平台预览板」正是要在审批之前给人看这一版内容。
        # 缺省时卡片会全部 pending + hasContent=false，前端据此整块不渲染，
        # 连唯一能开门禁的「确认并填充」按钮一起消失，任务就此无路可走。
        # 这里在尚未开始填充时用当前 platform_copy 合成一个只读预览包补上。
        if not approved_package and filled_draft_artifact:
            stale_approved = self._store.get_latest_artifact(
                task_id, "approved_delivery_package", status="stale"
            )
            projected = historical_preserved_card_package(
                stale_approved=stale_approved or {},
                rework_feedback=latest_artifact("human_rework_feedback"),
            )
            if projected is not None:
                approved_package = projected
        if not approved_package and not filled_draft_artifact:
            has_fill_operation = any(
                isinstance(item, Mapping) and item.get("stage_id") == "safe_fill"
                for item in operations
            )
            if not has_fill_operation:
                approved_package = self._preview_delivery_package(
                    task,
                    latest_artifact("platform_copy"),
                    latest_artifact("platform_plan"),
                )
        skip_confirmation = latest_artifact("human_publish_skip_confirmation")
        platform_skip_confirmation = latest_artifact(
            "platform_fill_skip_confirmation"
        )
        filled_draft = filled_draft_artifact.get("content")
        fill_verification = fill_verification_artifact.get("content")
        skip_all_platforms = is_current_human_publish_skip(
            task=task,
            approved=approved_package,
            confirmation=skip_confirmation,
        )
        per_platform_skips = current_platform_fill_skips(
            task=task,
            approved=approved_package,
            confirmation=platform_skip_confirmation,
        )
        skipped_platforms = [
            platform
            for platform in task["target_platforms"]
            if skip_all_platforms or platform in per_platform_skips
        ]
        platform_cards = build_platform_cards(
            target_platforms=task["target_platforms"],
            approved_package=approved_package,
            filled_draft=(
                filled_draft if isinstance(filled_draft, Mapping) else {}
            ),
            fill_verification=(
                fill_verification
                if isinstance(fill_verification, Mapping)
                else {}
            ),
            operations=operations,
            filled_artifact_id=str(
                filled_draft_artifact.get("artifact_id") or ""
            ),
            skipped_platforms=skipped_platforms,
        )
        summary_time = datetime.now(timezone.utc)
        operation_summaries = [
            self._tool_operation_summary(operation, now=summary_time)
            for operation in operations
        ]
        stage_runs = self._store.list_stage_runs(task_id)
        supervision = self._supervision_view(task, artifacts, stage_runs)
        gate_instances = self._store.list_gate_instances(task_id)
        current_stage_gates = [
            gate
            for gate in gate_instances
            if gate["status"] == "open"
            and gate.get("stage_id") == task["current_stage"]
        ]
        latest_gate = max(
            current_stage_gates,
            key=lambda gate: (
                gate.get("execution_epoch", 0),
                str(gate.get("opened_at", "")),
                str(gate.get("gate_instance_id", "")),
            ),
            default=None,
        )
        open_gates = (
            []
            if latest_gate is None
            else [self._gate_with_review(latest_gate, artifacts)]
        )
        gate_decisions = self._store.list_gate_decisions(task_id)
        latest_decision = gate_decisions[-1] if gate_decisions else None
        decision_epochs = {
            gate["decision_id"]: gate["execution_epoch"]
            for gate in gate_instances
            if isinstance(gate.get("decision_id"), str)
        }
        return {
            "task": self._public_task(task),
            "workflow": self._workflow_view_from_snapshot(runtime.to_snapshot()),
            "stage_statuses": self._stage_statuses(runtime, task),
            "stage": {
                "id": stage.id,
                "name": stage.name,
                "owner": stage.owner,
                "kind": stage.kind,
                "requires": list(stage.requires),
                "produces": list(stage.produces),
                "model_route": self._stage_model_route(runtime, stage),
            },
            "active_artifacts": artifacts,
            "supervision": supervision,
            "stage_runs": stage_runs,
            "open_gates": open_gates,
            "latest_gate_decision": self._latest_gate_decision(
                runtime,
                latest_decision,
                execution_epoch=(
                    None
                    if latest_decision is None
                    else decision_epochs.get(latest_decision["decision_id"])
                ),
            ),
            "errors": self._store.list_errors(task_id),
            "change_requests": self._store.list_change_requests(task_id),
            "platform_cards": platform_cards,
            "tool_operations": operation_summaries,
            "events": self._store.list_events(task_id),
            "run_in_flight": self.task_run_in_flight(task_id),
        }

    def get_tool_operation_summaries(
        self, task_id: str, *, limit: int = TOOL_OPERATION_SUMMARY_MAX_LIMIT
    ) -> dict[str, Any]:
        """Project tool operations onto the browser-safe audit contract."""

        task = self._store.get_task(task_id)
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= TOOL_OPERATION_SUMMARY_MAX_LIMIT
        ):
            raise ControlValidationError(
                "limit 必须是 1 到 100 的整数",
                code="TOOL_OPERATION_LIMIT_INVALID",
            )
        now = datetime.now(timezone.utc)
        sources = self._store.list_tool_operation_summary_sources(
            task["task_id"], limit=limit
        )
        has_more = len(sources) > limit
        summaries = [
            self._tool_operation_summary(operation, now=now)
            for operation in sources[:limit]
        ]
        summaries.sort(
            key=lambda item: (
                str(item.get("updated_at") or ""),
                str(item.get("operation_id") or ""),
            ),
            reverse=True,
        )
        return {
            "schema_version": TOOL_OPERATION_SUMMARY_SCHEMA_VERSION,
            "task_id": task["task_id"],
            "items": summaries,
            "count": len(summaries),
            "has_more": has_more,
            "generated_at": now.isoformat(),
        }

    def get_topic_candidate_evidence(self, task_id: str) -> dict[str, Any]:
        """Project persisted topic evidence onto a browser-safe read-only contract."""

        task = self._store.get_task(task_id)
        generated_at = (
            datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        )
        artifact = self._store.get_active_artifact(
            task["task_id"], "topic_brief"
        )
        response: dict[str, Any] = {
            "schema_version": TOPIC_CANDIDATE_EVIDENCE_SCHEMA_VERSION,
            "task_id": task["task_id"],
            "status": "not_ready" if artifact is None else "ready",
            "projection_origin": "persisted_topic_brief",
            "artifact": None,
            "publication_scan": None,
            "groups": [],
            "candidate_count": 0,
            "generated_at": generated_at,
        }
        if artifact is None:
            return response

        response["artifact"] = {
            "artifact_id": artifact["artifact_id"],
            "version": artifact["version"],
            "content_hash": artifact["content_hash"],
            "created_at": artifact["created_at"],
        }
        content = artifact.get("content")
        if not isinstance(content, Mapping):
            response["status"] = "not_ready"
            return response

        response["publication_scan"] = self._topic_publication_scan(content)
        groups: list[dict[str, Any]] = []
        for candidate_group, source_keys in (
            (
                "long_form_candidates",
                TOPIC_CANDIDATE_SOURCE_KEYS["long_form_candidates"]
                + TOPIC_CANDIDATE_SOURCE_KEYS["topic_candidates"],
            ),
            (
                "micro_headline_candidates",
                TOPIC_CANDIDATE_SOURCE_KEYS["micro_headline_candidates"],
            ),
        ):
            candidate_lists = [
                content.get(source_key)
                for source_key in source_keys
                if isinstance(content.get(source_key), list)
            ]
            if not candidate_lists:
                continue
            candidates = next(
                (
                    candidate_list
                    for candidate_list in candidate_lists
                    if any(
                        isinstance(candidate, Mapping)
                        for candidate in candidate_list
                    )
                ),
                candidate_lists[0],
            )
            items = [
                projected
                for candidate in candidates
                if isinstance(candidate, Mapping)
                and (
                    projected := self._topic_candidate_evidence_item(candidate)
                )
                is not None
            ]
            groups.append(
                {
                    "candidate_group": candidate_group,
                    "count": len(items),
                    "items": items,
                }
            )

        response["groups"] = groups
        response["candidate_count"] = sum(group["count"] for group in groups)
        return response

    @classmethod
    def _topic_candidate_evidence_item(
        cls, candidate: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        candidate_id = cls._topic_evidence_text(
            candidate.get("id"), max_length=256
        )
        if candidate_id is None:
            return None
        title = next(
            (
                text
                for key in (
                    "title",
                    "research_direction",
                    "proposed_direction",
                    "topic",
                )
                if (
                    text := cls._topic_evidence_text(
                        candidate.get(key), max_length=1_000
                    )
                )
                is not None
            ),
            candidate_id,
        )
        return {
            "candidate_id": candidate_id,
            "title": title,
            "history_reference": cls._topic_history_reference(
                candidate.get("history_reference")
            ),
            "publication_history_check": cls._topic_publication_check(
                candidate.get("publication_history_check")
            ),
            "source_context": {
                "status": "unavailable",
                "reason_code": "CANDIDATE_SOURCE_MAPPING_NOT_RECORDED",
                "message": "当前产物未记录候选到知识库或来源的稳定映射",
            },
        }

    @staticmethod
    def _topic_evidence_text(value: Any, *, max_length: int) -> str | None:
        if not isinstance(value, str):
            return None
        normalized = re.sub(r"\s+", " ", value).strip()
        if not normalized:
            return None
        return normalized[:max_length]

    @classmethod
    def _topic_publication_scan(
        cls, content: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        raw = content.get("publication_history_check")
        if not isinstance(raw, Mapping):
            return None
        raw_status = raw.get("status")
        scan_status = (
            raw_status
            if isinstance(raw_status, str)
            and raw_status in {"ready", "unavailable", "not_checked"}
            else "not_checked"
        )
        checked_at = cls._topic_evidence_text(
            raw.get("checked_at"), max_length=64
        )
        if cls._parse_utc_timestamp(checked_at) is None:
            checked_at = None
        record_count = raw.get("record_count")
        if (
            isinstance(record_count, bool)
            or not isinstance(record_count, int)
            or record_count < 0
        ):
            record_count = 0
        return {
            "status": scan_status,
            "checked_at": checked_at,
            "record_count": record_count,
            "truncated": raw.get("truncated") is True,
            "scope": "titles_filenames_and_directory_names_only",
        }

    @classmethod
    def _topic_history_reference(cls, raw: Any) -> dict[str, Any]:
        source = raw if isinstance(raw, Mapping) else {}
        status = source.get("status")
        if not isinstance(status, str) or status not in {"ok", "no_history"}:
            status = "unavailable"

        sample_count = source.get("sample_count")
        if (
            isinstance(sample_count, bool)
            or not isinstance(sample_count, int)
            or sample_count < 0
        ):
            sample_count = 0
        if status == "no_history":
            sample_count = 0

        mean_reads = source.get("mean_reads")
        if (
            status != "ok"
            or isinstance(mean_reads, bool)
            or not isinstance(mean_reads, (int, float))
            or mean_reads < 0
            or mean_reads != mean_reads
            or mean_reads in {float("inf"), float("-inf")}
        ):
            mean_reads = None

        confidence = source.get("confidence")
        if not isinstance(confidence, str) or confidence not in {
            "low",
            "medium",
            "high",
        }:
            confidence = None
        return {
            "status": status,
            "sample_count": sample_count,
            "mean_reads": mean_reads,
            "confidence": confidence,
            "source_kind": "historical_publication_performance",
        }

    @classmethod
    def _topic_publication_check(cls, raw: Any) -> dict[str, Any]:
        if isinstance(raw, str):
            return {
                "status": "legacy_note",
                "message": "旧版本产物仅记录了检查说明，无法结构化核验",
                "match_count": 0,
                "matches_truncated": False,
                "matches": [],
            }

        source = raw if isinstance(raw, Mapping) else {}
        raw_status = source.get("status")
        status = (
            raw_status
            if isinstance(raw_status, str)
            and raw_status in {"possible_match", "no_possible_match"}
            else "not_checked"
        )
        messages = {
            "possible_match": "发现可能重复的历史记录，需人工判断",
            "no_possible_match": "未发现明显重复的历史记录",
            "not_checked": "历史发布查重尚未形成可核验结果",
        }

        projected_matches: list[dict[str, str]] = []
        raw_matches = source.get("matches")
        if status == "possible_match" and isinstance(raw_matches, list):
            for match in raw_matches:
                if not isinstance(match, Mapping):
                    continue
                record_id = cls._topic_evidence_text(
                    match.get("record_id"), max_length=256
                )
                title = cls._topic_evidence_text(
                    match.get("title"), max_length=1_000
                )
                platform = cls._topic_evidence_text(
                    match.get("platform"), max_length=100
                )
                if record_id is None or title is None or platform is None:
                    continue
                projected_matches.append(
                    {
                        "record_id": record_id,
                        "title": title,
                        "platform": platform,
                    }
                )

        match_count = len(projected_matches)
        matches_truncated = (
            source.get("matches_truncated") is True
            or match_count > TOPIC_CANDIDATE_EVIDENCE_MAX_MATCHES
        )
        return {
            "status": status,
            "message": messages[status],
            "match_count": match_count,
            "matches_truncated": matches_truncated,
            "matches": projected_matches[
                :TOPIC_CANDIDATE_EVIDENCE_MAX_MATCHES
            ],
        }

    @staticmethod
    def _tool_operation_summary(
        operation: Mapping[str, Any], *, now: datetime
    ) -> dict[str, Any]:
        metadata = operation.get("request_metadata")
        metadata = metadata if isinstance(metadata, Mapping) else {}
        platform = metadata.get("platform", operation.get("summary_platform"))
        if platform not in SUPPORTED_TARGET_PLATFORMS:
            targets = metadata.get("target_platforms")
            if isinstance(targets, list) and len(targets) == 1:
                platform = targets[0]
            elif operation.get("summary_target_platform_count") == 1:
                platform = operation.get("summary_target_platform")
            if platform not in SUPPORTED_TARGET_PLATFORMS:
                platform = None
        scope = metadata.get("scope", operation.get("summary_scope"))
        if not ControlService._safe_tool_identifier(
            scope, pattern=_SAFE_TOOL_SCOPE_PATTERN
        ):
            scope = None

        status = operation.get("status")
        updated_at = operation.get("updated_at")
        parsed_updated_at = ControlService._parse_utc_timestamp(updated_at)
        stale = bool(
            status == "executing"
            and (
                parsed_updated_at is None
                or parsed_updated_at
                > now + timedelta(seconds=TOOL_OPERATION_MAX_FUTURE_SKEW_SECONDS)
                or (now - parsed_updated_at).total_seconds()
                > TOOL_OPERATION_STALE_AFTER_SECONDS
            )
        )
        freshness = (
            "stale"
            if stale
            else "fresh" if status == "executing" else "not_applicable"
        )

        raw_error_value = operation.get("error")
        raw_error = (
            raw_error_value if isinstance(raw_error_value, Mapping) else {}
        )
        has_error = isinstance(raw_error_value, Mapping) or bool(
            operation.get("summary_has_error")
        )
        raw_code = raw_error.get("code", operation.get("summary_error_code"))
        error_code = (
            raw_code
            if ControlService._safe_tool_identifier(
                raw_code, pattern=_SAFE_TOOL_ERROR_CODE_PATTERN
            )
            else "TOOL_OPERATION_ERROR" if has_error else None
        )
        if stale:
            error_message = "工具操作长时间未更新，结果待核验"
        elif has_error and status == "blocked":
            error_message = "工具操作已阻断，请人工核查"
        elif has_error and status == "prepared":
            error_message = "工具操作执行前检查未通过，请人工核查"
        elif has_error:
            error_message = "工具操作结果待核验，请人工处理"
        else:
            error_message = None

        return {
            "operation_id": operation.get("operation_id"),
            "operation_key": operation.get("operation_key"),
            "stage_id": operation.get("stage_id"),
            "actor": operation.get("actor"),
            "status": status,
            "input_artifact_id": operation.get("input_artifact_id"),
            "input_content_hash": operation.get("input_content_hash"),
            "platform": platform,
            "scope": scope,
            "created_at": operation.get("created_at"),
            "updated_at": updated_at,
            "stale": stale,
            "freshness": freshness,
            "error_code": error_code,
            "error_message": error_message,
        }

    @staticmethod
    def _safe_tool_identifier(value: Any, *, pattern: re.Pattern[str]) -> bool:
        if not isinstance(value, str) or pattern.fullmatch(value) is None:
            return False
        normalized = value.upper()
        return not any(
            marker in normalized
            for marker in _SENSITIVE_TOOL_IDENTIFIER_MARKERS
        )

    @staticmethod
    def _parse_utc_timestamp(value: Any) -> datetime | None:
        if not isinstance(value, str) or not value.strip():
            return None
        normalized = value.strip()
        if normalized.endswith("Z"):
            normalized = f"{normalized[:-1]}+00:00"
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(timezone.utc)

    def get_artifact_history(
        self,
        task_id: str,
        artifact_type: str,
        *,
        platform: str,
        limit: int = 20,
        base_version: int | None = None,
        target_version: int | None = None,
    ) -> dict[str, Any]:
        """Build a bounded, read-only comparison for one platform_copy scope."""

        task = self._store.get_task(task_id)
        if artifact_type not in ARTIFACT_HISTORY_SUPPORTED_TYPES:
            raise ControlValidationError(
                "当前只支持 platform_copy 修订历史",
                code="ARTIFACT_TYPE_NOT_SUPPORTED",
            )
        if platform not in SUPPORTED_TARGET_PLATFORMS:
            raise ControlValidationError(
                "平台不在系统支持范围内", code="PLATFORM_NOT_SUPPORTED"
            )
        if platform not in task.get("target_platforms", []):
            raise ControlValidationError(
                "平台不属于当前任务", code="PLATFORM_NOT_IN_TASK"
            )
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
            raise ControlValidationError(
                "limit 必须是 1 到 50 的整数", code="ARTIFACT_HISTORY_LIMIT_INVALID"
            )
        for name, version in (
            ("base_version", base_version),
            ("target_version", target_version),
        ):
            if version is not None and (
                isinstance(version, bool)
                or not isinstance(version, int)
                or version < 1
                or version > MAX_ARTIFACT_VERSION
            ):
                raise ControlValidationError(
                    f"{name} 必须是 SQLite 正整数",
                    code="ARTIFACT_VERSION_INVALID",
                )
        if (
            base_version is not None
            and target_version is not None
            and base_version >= target_version
        ):
            raise ControlValidationError(
                "base_version 必须小于 target_version",
                code="ARTIFACT_VERSION_ORDER_INVALID",
            )

        refs_with_extra = self._store.list_artifact_version_refs(
            task["task_id"], artifact_type, limit=limit
        )
        visible_refs = refs_with_extra[:limit]
        history_truncated = len(refs_with_extra) > limit
        current_ref = self._store.get_current_artifact_version_ref(
            task["task_id"], artifact_type
        )
        empty_comparison = {"rows": [], "truncated": False}

        if target_version is None and current_ref is None:
            return self._artifact_history_response(
                task_id=task["task_id"],
                artifact_type=artifact_type,
                platform=platform,
                code="NO_CURRENT_VERSION",
                versions=self._artifact_history_version_options(
                    visible_refs,
                    limit=limit,
                    current_ref=current_ref,
                ),
                selection=None,
                comparison=empty_comparison,
                history_truncated=history_truncated,
            )

        selected_target_version = (
            target_version
            if target_version is not None
            else int(current_ref["version"])
        )
        target = self._load_artifact_history_version(
            task["task_id"], artifact_type, selected_target_version
        )

        selected_base_ref: Mapping[str, Any] | None = None
        relation = ""
        lineage_confirmed = False
        if base_version is not None:
            if base_version >= selected_target_version:
                raise ControlValidationError(
                    "base_version 必须小于 target_version",
                    code="ARTIFACT_VERSION_ORDER_INVALID",
                )
            selected_base_ref = {
                key: value
                for key, value in self._load_artifact_history_version(
                    task["task_id"], artifact_type, base_version
                ).items()
                if key
                in {
                    "artifact_id",
                    "task_id",
                    "artifact_type",
                    "version",
                    "status",
                    "producer_stage",
                    "producer_agent",
                    "created_at",
                    "content_hash",
                    "parent_ids",
                }
            }
            relation = "explicit_selection"
            lineage_confirmed = selected_base_ref.get("artifact_id") in target.get(
                "parent_ids", []
            )
        else:
            parent_refs: list[Mapping[str, Any]] = []
            for parent_id in target.get("parent_ids", []):
                if not isinstance(parent_id, str):
                    continue
                try:
                    parent_ref = self._store.get_artifact_version_ref_by_id(
                        task["task_id"], artifact_type, parent_id
                    )
                except KeyError:
                    continue
                if int(parent_ref["version"]) < selected_target_version:
                    parent_refs.append(parent_ref)
            unique_parent_refs = {
                str(ref["artifact_id"]): ref for ref in parent_refs
            }
            if len(unique_parent_refs) == 1:
                selected_base_ref = next(iter(unique_parent_refs.values()))
                relation = "direct_parent"
                lineage_confirmed = True
            else:
                selected_base_ref = self._store.get_previous_artifact_version_ref(
                    task["task_id"],
                    artifact_type,
                    before_version=selected_target_version,
                )
                if selected_base_ref is not None:
                    relation = "previous_stored_version"
                    lineage_confirmed = False

        if selected_base_ref is None:
            code = (
                "ONLY_ONE_VERSION"
                if len(refs_with_extra) == 1
                else "NO_BASE_VERSION"
            )
            return self._artifact_history_response(
                task_id=task["task_id"],
                artifact_type=artifact_type,
                platform=platform,
                code=code,
                versions=self._artifact_history_version_options(
                    visible_refs,
                    limit=limit,
                    current_ref=current_ref,
                    selected_refs=(target,),
                ),
                selection={
                    "base_version": None,
                    "target_version": selected_target_version,
                    "relation": (
                        "only_version" if code == "ONLY_ONE_VERSION" else "no_previous_version"
                    ),
                    "lineage_confirmed": False,
                },
                comparison=empty_comparison,
                history_truncated=history_truncated,
            )

        selected_base_version = int(selected_base_ref["version"])
        base = self._load_artifact_history_version(
            task["task_id"], artifact_type, selected_base_version
        )
        comparison = self._compare_platform_copy_versions(
            base, target, platform=platform
        )
        return self._artifact_history_response(
            task_id=task["task_id"],
            artifact_type=artifact_type,
            platform=platform,
            code="COMPARISON_READY",
            versions=self._artifact_history_version_options(
                visible_refs,
                limit=limit,
                current_ref=current_ref,
                selected_refs=(target, selected_base_ref),
            ),
            selection={
                "base_version": selected_base_version,
                "target_version": selected_target_version,
                "relation": relation,
                "lineage_confirmed": lineage_confirmed,
            },
            comparison=comparison,
            history_truncated=history_truncated,
        )

    def _artifact_history_version_options(
        self,
        visible_refs: Sequence[Mapping[str, Any]],
        *,
        limit: int,
        current_ref: Mapping[str, Any] | None,
        selected_refs: Sequence[Mapping[str, Any]] = (),
    ) -> list[dict[str, Any]]:
        """Keep selected versions visible without exceeding the requested limit."""

        pinned: list[Mapping[str, Any]] = []
        seen_ids: set[str] = set()
        for ref in selected_refs:
            artifact_id = ref.get("artifact_id")
            if not isinstance(artifact_id, str) or artifact_id in seen_ids:
                continue
            pinned.append(ref)
            seen_ids.add(artifact_id)

        # A comparison needs both selectors. A limit of one cannot represent a
        # coherent selected pair, so reject it instead of returning a broken
        # controlled-select contract.
        if len(pinned) > limit:
            raise ControlValidationError(
                "limit 不足以容纳已选对比版本",
                code="ARTIFACT_HISTORY_LIMIT_INVALID",
            )

        candidates = list(pinned)
        for ref in visible_refs:
            if len(candidates) >= limit:
                break
            artifact_id = ref.get("artifact_id")
            if not isinstance(artifact_id, str) or artifact_id in seen_ids:
                continue
            candidates.append(ref)
            seen_ids.add(artifact_id)
        candidates.sort(
            key=lambda ref: (
                int(ref.get("version") or 0),
                str(ref.get("artifact_id") or ""),
            ),
            reverse=True,
        )
        return [
            self._public_artifact_version_ref(
                ref,
                is_current=(
                    current_ref is not None
                    and ref.get("artifact_id") == current_ref.get("artifact_id")
                ),
            )
            for ref in candidates[:limit]
        ]

    def _load_artifact_history_version(
        self, task_id: str, artifact_type: str, version: int
    ) -> dict[str, Any]:
        try:
            return self._store.get_artifact_by_version(
                task_id, artifact_type, version=version
            )
        except KeyError:
            raise
        except ValueError as exc:
            raise ControlConflict(
                "修订版本完整性校验失败，已停止生成对比",
                code="ARTIFACT_INTEGRITY_FAILED",
            ) from exc

    @staticmethod
    def _public_artifact_version_ref(
        ref: Mapping[str, Any], *, is_current: bool
    ) -> dict[str, Any]:
        return {
            "artifact_id": ref.get("artifact_id"),
            "version": ref.get("version"),
            "status": ref.get("status"),
            "producer_stage": ref.get("producer_stage"),
            "producer_agent": ref.get("producer_agent"),
            "created_at": ref.get("created_at"),
            "content_hash": ref.get("content_hash"),
            "is_current": is_current,
        }

    @staticmethod
    def _artifact_history_response(
        *,
        task_id: str,
        artifact_type: str,
        platform: str,
        code: str,
        versions: list[dict[str, Any]],
        selection: dict[str, Any] | None,
        comparison: dict[str, Any],
        history_truncated: bool,
    ) -> dict[str, Any]:
        return {
            "schema_version": ARTIFACT_HISTORY_SCHEMA_VERSION,
            "task_id": task_id,
            "artifact_type": artifact_type,
            "platform": platform,
            "code": code,
            "versions": versions,
            "selection": selection,
            "comparison": comparison,
            "history_truncated": history_truncated,
        }

    @staticmethod
    def _compare_platform_copy_versions(
        base: Mapping[str, Any],
        target: Mapping[str, Any],
        *,
        platform: str,
    ) -> dict[str, Any]:
        before_version = ControlService._platform_copy_version(base, platform)
        after_version = ControlService._platform_copy_version(target, platform)
        rows: list[dict[str, Any]] = []
        any_truncated = False
        for field, label in ARTIFACT_DIFF_FIELD_LABELS.items():
            before, before_truncated = ControlService._bounded_diff_value(
                field, before_version.get(field)
            )
            after, after_truncated = ControlService._bounded_diff_value(
                field, after_version.get(field)
            )
            raw_before = before_version.get(field)
            raw_after = after_version.get(field)
            if raw_before == raw_after:
                continue
            if raw_before is None:
                change_type = "added"
            elif raw_after is None:
                change_type = "removed"
            else:
                change_type = "modified"
            rows.append(
                {
                    "field": field,
                    "label": label,
                    "change_type": change_type,
                    "before": before,
                    "after": after,
                    "before_truncated": before_truncated,
                    "after_truncated": after_truncated,
                }
            )
            any_truncated = any_truncated or before_truncated or after_truncated
            if len(rows) >= 32:
                any_truncated = True
                break
        return {"rows": rows, "truncated": any_truncated}

    @staticmethod
    def _platform_copy_version(
        artifact: Mapping[str, Any], platform: str
    ) -> Mapping[str, Any]:
        content = artifact.get("content")
        versions = content.get("platform_versions") if isinstance(content, Mapping) else None
        selected = versions.get(platform) if isinstance(versions, Mapping) else None
        if not isinstance(selected, Mapping):
            raise ControlConflict(
                "所选修订版本缺少该平台的可比文案",
                code="ARTIFACT_CONTENT_INVALID",
            )
        return selected

    @staticmethod
    def _bounded_diff_value(field: str, value: Any) -> tuple[Any, bool]:
        if field == "tags":
            if not isinstance(value, list):
                return (None if value is None else [], value is not None)
            result: list[str] = []
            truncated = len(value) > 20
            for item in value[:20]:
                if not isinstance(item, str):
                    truncated = True
                    continue
                result.append(item[:100])
                truncated = truncated or len(item) > 100
            return result, truncated
        if value is None:
            return None, False
        if not isinstance(value, str):
            return None, True
        limit = ARTIFACT_DIFF_FIELD_LIMITS[field]
        return value[:limit], len(value) > limit

    def get_artifact(self, artifact_id: str) -> dict[str, Any]:
        return self._store.get_artifact(artifact_id)

    def get_supervision_view(self, task_id: str) -> dict[str, Any]:
        view = self.get_task_view(task_id)
        return {
            "task": view["task"],
            "stage": view["stage"],
            "supervision": view["supervision"],
            "stage_runs": view["stage_runs"],
            "open_gates": view["open_gates"],
            "errors": view["errors"],
        }

    @staticmethod
    def _preview_delivery_package(
        task: Mapping[str, Any],
        platform_copy_artifact: Mapping[str, Any],
        platform_plan_artifact: Mapping[str, Any],
    ) -> dict[str, Any]:
        """prefill_gate 审批前的只读预览包，仅供平台卡片取已生成正文。

        不落库、不参与审批与填充判定。`artifact_id` 与 `content_hash` 一律留空，
        确保它永远不会被当成「已审批的当前包」去匹配任何填充操作。
        """

        content = platform_copy_artifact.get("content")
        versions = (
            content.get("platform_versions") if isinstance(content, Mapping) else None
        )
        if not isinstance(versions, Mapping) or not versions:
            return {}
        preview: dict[str, Any] = {
            "status": "pending_approval",
            "preview_only": True,
            "platform_versions": deepcopy(dict(versions)),
            "target_platforms": list(task.get("target_platforms") or []),
        }
        plan_content = platform_plan_artifact.get("content")
        if isinstance(plan_content, Mapping):
            preview["platform_plan"] = deepcopy(dict(plan_content))
        return {"artifact_id": "", "content_hash": "", "content": preview}

    @staticmethod
    def _auto_rework_counting_stage_run(
        stage_runs: Sequence[Mapping[str, Any]], report_stage_id: str | None
    ) -> Mapping[str, Any] | None:
        """最近一次带自动返工计数的 stage_run（阶段优先按监督报告归属匹配）。"""

        candidates: list[Mapping[str, Any]] = []
        for run in stage_runs:
            if not isinstance(run, Mapping) or run.get("status") not in {
                "failed",
                "blocked",
            }:
                continue
            error = run.get("error")
            if not isinstance(error, Mapping):
                continue
            supervision_error = error.get("supervision")
            if not isinstance(supervision_error, Mapping):
                continue
            if not isinstance(supervision_error.get("completed_auto_reworks"), int):
                continue
            candidates.append(run)
        if not candidates:
            return None
        if report_stage_id:
            pool = [
                run for run in candidates if run.get("stage_id") == report_stage_id
            ]
        else:
            pool = candidates
        if not pool:
            return None
        return max(
            pool,
            key=lambda run: (
                run.get("execution_epoch") or 0,
                run.get("attempt_number") or 0,
                str(run.get("finished_at") or ""),
            ),
        )

    @staticmethod
    def _supervision_view(
        task: Mapping[str, Any],
        artifacts: Sequence[Mapping[str, Any]],
        stage_runs: Sequence[Mapping[str, Any]] = (),
    ) -> dict[str, Any]:
        report = next(
            (
                artifact
                for artifact in artifacts
                if artifact.get("artifact_type") == "supervision_report"
            ),
            None,
        )
        content = report.get("content") if isinstance(report, Mapping) else None
        status = (
            content.get("status")
            if isinstance(content, Mapping) and isinstance(content.get("status"), str)
            else "not_started"
        )
        task_status = task.get("status")
        supervision_requires_rework = (
            isinstance(content, Mapping)
            and content.get("outcome") in {"auto_rework", "blocked", "needs_human"}
        )
        if task_status == "waiting_human":
            next_action = "human_gate"
        elif task_status == "blocked" and supervision_requires_rework:
            next_action = "human_rework"
        elif status == "auto_rework":
            next_action = "system_reworking"
        else:
            next_action = "workflow_continue"
        report_summary: str | None = None
        report_stage_id: str | None = None
        retry_count = 0
        max_retries = 0
        if isinstance(content, Mapping):
            for key in ("summary", "message"):
                value = content.get(key)
                if isinstance(value, str) and value.strip():
                    report_summary = value.strip()
                    break
            report_stage = content.get("stage_id")
            if isinstance(report_stage, str) and report_stage.strip():
                report_stage_id = report_stage.strip()
            raw_retry_count = content.get("completed_auto_reworks")
            if isinstance(raw_retry_count, int) and not isinstance(raw_retry_count, bool):
                retry_count = raw_retry_count
            raw_max_retries = content.get("retry_limit")
            if isinstance(raw_max_retries, int) and not isinstance(raw_max_retries, bool):
                max_retries = raw_max_retries
            checks = content.get("checks")
            if not report_summary and isinstance(checks, list):
                for check in checks:
                    if not isinstance(check, Mapping):
                        continue
                    message = check.get("message")
                    if isinstance(message, str) and message.strip():
                        report_summary = message.strip()
                        break
        if report is not None and report_stage_id is None:
            producer_stage = report.get("producer_stage")
            if isinstance(producer_stage, str) and producer_stage.strip():
                report_stage_id = producer_stage.strip()
        # 监督报告产物是在提交返工之前保存的，content 里没有 completed_auto_reworks；
        # 真实计数只落在 stage_runs.error.supervision 里（state_store.commit_stage_auto_rework），
        # 不回读的话前端「自动返工已用尽（x/y）」永远是 0/N。通过的报告不借用失败轮次计数。
        if report is not None and status != "pass":
            persisting_run = ControlService._auto_rework_counting_stage_run(
                stage_runs, report_stage_id
            )
            if persisting_run is not None:
                supervision_error = persisting_run["error"].get("supervision")
                if isinstance(supervision_error, Mapping):
                    stored_count = supervision_error.get("completed_auto_reworks")
                    if (
                        isinstance(stored_count, int)
                        and not isinstance(stored_count, bool)
                        and stored_count > retry_count
                    ):
                        retry_count = stored_count
                    stored_limit = supervision_error.get("auto_rework_limit")
                    if (
                        max_retries == 0
                        and isinstance(stored_limit, int)
                        and not isinstance(stored_limit, bool)
                        and stored_limit > 0
                    ):
                        max_retries = stored_limit
        return {
            "status": status,
            "next_action": next_action,
            "current": report,
            "report": (
                {
                    "stage_id": report_stage_id,
                    "summary": report_summary,
                    "retry_count": retry_count,
                    "max_retries": max_retries,
                }
                if report is not None
                else None
            ),
        }

    def get_media_asset_preview(
        self,
        task_id: str,
        asset_id: str,
    ) -> tuple[Path, str]:
        """Return one verified file declared by the current media package."""
        self._store.get_task(task_id)
        if not isinstance(asset_id, str) or not asset_id.strip():
            raise KeyError("媒体素材不存在")
        media_package = self._store.get_active_artifact(task_id, "media_package")
        if media_package is None:
            raise KeyError("当前任务没有可预览的媒体素材")
        content = media_package.get("content")
        assets = content.get("assets") if isinstance(content, Mapping) else None
        if not isinstance(assets, list):
            raise KeyError("当前任务没有可预览的媒体素材")
        matches = [
            asset
            for asset in assets
            if isinstance(asset, Mapping) and asset.get("asset_id") == asset_id.strip()
        ]
        if len(matches) != 1:
            raise KeyError("媒体素材不存在")
        asset = matches[0]
        platform = asset.get("platform")
        kind = asset.get("kind")
        mime_type = asset.get("mime_type")
        allowed_mimes = {
            "cover": {"image/png", "image/jpeg", "image/webp"},
            "video": {"video/mp4"},
        }
        if (
            not isinstance(platform, str)
            or not platform.strip()
            or not isinstance(kind, str)
            or mime_type not in allowed_mimes.get(kind, set())
        ):
            raise ControlConflict(
                "媒体素材清单包含不支持的预览类型",
                code="MEDIA_ASSET_INVALID",
            )
        # The current task manifest above authorizes these exact media files.
        # Check the whole dependency list before any COS read; frozen metadata
        # continues to be validated by the existing size/hash/dependency checks below.
        relative_paths = [asset.get("relative_path")]
        dependencies = asset.get("outbound_media_files", [])
        if not isinstance(dependencies, list) or any(
            not isinstance(item, Mapping) for item in dependencies
        ):
            raise ControlConflict("媒体素材依赖无效", code="MEDIA_ASSET_INVALID")
        relative_paths.extend(item.get("relative_path") for item in dependencies)
        try:
            candidates = []
            for relative in relative_paths:
                if not isinstance(relative, str) or not relative.strip():
                    raise ValueError("媒体素材路径无效")
                candidate = (self._store.artifact_root / relative).resolve(strict=False)
                if not candidate.is_relative_to(self._store.artifact_root):
                    raise ValueError("媒体素材路径越界")
                candidates.append(candidate)
            for candidate in dict.fromkeys(candidates):
                self._store.resolve_artifact_file(candidate)
        except AssetError as exc:
            if exc.status_code >= 500:
                raise ControlUnavailable('归档暂时不可读取，请检查本机数据通道和E盘归档', code=exc.code) from exc
            raise ControlConflict("媒体素材文件不可读取", code="MEDIA_ASSET_INVALID") from exc
        except (ValueError, OSError) as exc:
            raise ControlConflict("媒体素材文件不可读取", code="MEDIA_ASSET_INVALID") from exc
        checks = validate_media_assets(
            {platform: (kind,)},
            [asset],
            asset_root=self._store.artifact_root,
            validate_ai_audit=False,
        )
        if not checks["passed"]:
            raise ControlConflict(
                "媒体素材文件校验未通过",
                code="MEDIA_ASSET_INVALID",
            )
        try:
            path = resolve_asset_path(
                str(asset.get("relative_path") or ""),
                asset_root=self._store.artifact_root,
            )
        except ValueError as exc:
            raise ControlConflict(
                "媒体素材文件不可读取",
                code="MEDIA_ASSET_INVALID",
            ) from exc
        return path, mime_type

    @staticmethod
    def _decorate_media_assets_for_view(
        task_id: str,
        artifacts: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Expose only authenticated preview routes, never filesystem paths."""
        media_artifact = next(
            (
                artifact
                for artifact in artifacts
                if artifact.get("artifact_type") == "media_package"
                and isinstance(artifact.get("content"), Mapping)
            ),
            None,
        )
        if media_artifact is None:
            return artifacts
        assets = media_artifact["content"].get("assets")
        if not isinstance(assets, list):
            return artifacts
        enriched = deepcopy(artifacts)
        for artifact in enriched:
            if artifact.get("artifact_id") != media_artifact.get("artifact_id"):
                continue
            for asset in artifact["content"].get("assets", []):
                if not isinstance(asset, dict):
                    continue
                asset_id = asset.get("asset_id")
                if isinstance(asset_id, str) and asset_id.strip():
                    asset["preview_url"] = (
                        f"/api/tasks/{quote(task_id, safe='')}/assets/"
                        f"{quote(asset_id.strip(), safe='')}/preview"
                    )
            break
        return enriched

    @classmethod
    def _gate_with_review(
        cls,
        gate: dict[str, Any],
        artifacts: list[dict[str, Any]],
    ) -> dict[str, Any]:
        result = deepcopy(gate)
        if gate["stage_id"] == "fact_gate":
            result["review"] = cls._fact_gate_review(artifacts)
        return result

    @classmethod
    def _fact_gate_review(
        cls,
        artifacts: Sequence[dict[str, Any]],
    ) -> dict[str, Any]:
        artifacts_by_type = {
            artifact.get("artifact_type"): artifact for artifact in artifacts
        }
        reference_content = artifacts_by_type.get("reference_document", {}).get(
            "content"
        )
        has_document = (
            isinstance(reference_content, Mapping)
            and reference_content.get("provided") is not False
            and bool(cls._review_text(reference_content.get("filename")))
        )
        source_document = None
        if has_document:
            source_document = {
                "filename": cls._review_text(reference_content.get("filename")),
                "char_count": reference_content.get("char_count"),
            }

        fact_content = artifacts_by_type.get("fact_pack", {}).get("content")
        risk_content = artifacts_by_type.get("high_risk_flags", {}).get("content")
        fact_items = fact_content if isinstance(fact_content, list) else []
        risk_items = risk_content if isinstance(risk_content, list) else []

        facts: list[dict[str, Any]] = []
        evidence_gap_count = 0
        topic_slot_counts = {slot: 0 for slot in FACT_REVIEW_TOPIC_SLOT_LABELS}
        for index, item in enumerate(fact_items, start=1):
            item_mapping = item if isinstance(item, Mapping) else {}
            preview = {
                field: cls._first_review_value(item_mapping, aliases)
                for field, aliases in FACT_REVIEW_FIELDS.items()
            }
            if not preview["claim"]:
                preview["claim"] = cls._review_text(item) or f"事实 {index}"
            missing_fields = [
                FACT_REVIEW_FIELD_LABELS[field]
                for field in FACT_REVIEW_FIELDS
                if not preview[field]
            ]
            conclusion = preview["conclusion"].casefold()
            if conclusion and any(
                marker.casefold() in conclusion
                for marker in UNRESOLVED_FACT_MARKERS
            ):
                missing_fields.append("明确核验结论")
            topic_slot = cls._first_review_value(
                item_mapping, FACT_REVIEW_DISPLAY_FIELDS["topic_slot"]
            )
            if topic_slot in topic_slot_counts:
                topic_slot_counts[topic_slot] += 1
            preview.update(
                {
                    "index": index,
                    "missing_fields": missing_fields,
                    "has_evidence_gap": bool(missing_fields),
                    "topic_slot": topic_slot,
                    "topic_slot_label": FACT_REVIEW_TOPIC_SLOT_LABELS.get(
                        topic_slot, topic_slot
                    ),
                }
            )
            evidence_gap_count += int(bool(missing_fields))
            facts.append(preview)

        risks: list[dict[str, Any]] = []
        for index, item in enumerate(risk_items, start=1):
            item_mapping = item if isinstance(item, Mapping) else {}
            risks.append(
                {
                    "index": index,
                    "claim": cls._first_review_value(
                        item_mapping, FACT_REVIEW_FIELDS["claim"]
                    )
                    or cls._review_text(item)
                    or f"高风险项 {index}",
                    "level": cls._first_review_value(
                        item_mapping, ("level", "risk_level", "severity")
                    ),
                    "reason": cls._first_review_value(
                        item_mapping, ("reason", "risk", "issue", "description")
                    ),
                    "missing_evidence": cls._first_review_value(
                        item_mapping,
                        ("missing_evidence", "evidence_gap", "gap"),
                    ),
                    "suggested_action": cls._first_review_value(
                        item_mapping,
                        ("suggested_action", "action", "recommendation"),
                    ),
                }
            )

        fact_count = len(facts)
        high_risk_count = len(risks)
        if not has_document:
            quick_pass_reason = "未上传 MD 文档，需按普通人工门禁确认。"
        elif not isinstance(fact_content, list) or not fact_count:
            quick_pass_reason = "暂无可复核的事实条目。"
        elif not isinstance(risk_content, list):
            quick_pass_reason = "高风险核查结果格式无效。"
        elif high_risk_count:
            quick_pass_reason = f"存在 {high_risk_count} 条高风险项，需人工处理。"
        elif evidence_gap_count:
            quick_pass_reason = f"存在 {evidence_gap_count} 条证据缺口，需补齐后再通过。"
        else:
            quick_pass_reason = "核查字段完整，且未发现高风险项。"
        quick_pass_available = bool(
            has_document
            and fact_count
            and isinstance(risk_content, list)
            and not high_risk_count
            and not evidence_gap_count
        )

        return {
            "mode": "document" if has_document else "manual",
            "source_document": source_document,
            "summary": {
                "fact_count": fact_count,
                "verified_count": fact_count - evidence_gap_count,
                "evidence_gap_count": evidence_gap_count,
                "high_risk_count": high_risk_count,
                "topic_slot_counts": topic_slot_counts,
            },
            "facts": facts,
            "risks": risks,
            "quick_pass": {
                "available": quick_pass_available,
                "reason": quick_pass_reason,
            },
        }

    @classmethod
    def _first_review_value(
        cls,
        item: Mapping[str, Any],
        keys: Sequence[str],
    ) -> str:
        for key in keys:
            value = cls._review_text(item.get(key))
            if value:
                return value
        return ""

    @classmethod
    def _review_text(cls, value: Any) -> str:
        if isinstance(value, str):
            return value.strip()
        if isinstance(value, bool):
            return "是" if value else "否"
        if isinstance(value, (int, float)):
            return str(value)
        if isinstance(value, Mapping):
            for key in ("title", "name", "text", "value", "url"):
                text = cls._review_text(value.get(key))
                if text:
                    return text
            parts = [
                f"{key}: {text}"
                for key, item in list(value.items())[:3]
                if (text := cls._review_text(item))
            ]
            return "；".join(parts)
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            return "；".join(
                text
                for item in list(value)[:5]
                if (text := cls._review_text(item))
            )
        return ""

    @staticmethod
    def _latest_gate_decision(
        runtime: WorkflowRuntime,
        decision: dict[str, Any] | None,
        *,
        execution_epoch: int | None = None,
    ) -> dict[str, Any] | None:
        if decision is None:
            return None
        gate = next(
            (
                candidate
                for candidate in runtime.gates_by_stage.values()
                if candidate.id == decision["gate_id"]
            ),
            None,
        )
        stage = None if gate is None else runtime.stages_by_id[gate.stage_id]
        approved = decision["decision"] in {"approve", "confirm_manual_action"}
        next_stage_id = None
        if stage is not None:
            next_stage_id = stage.on_success if approved else stage.on_failure
        next_stage = (
            runtime.stages_by_id.get(next_stage_id)
            if next_stage_id is not None
            else None
        )
        evidence_note = ""
        confirmation_mode = "manual"
        rework_target_stage: str | None = None
        for item in decision.get("evidence", []):
            if not isinstance(item, Mapping):
                continue
            if not evidence_note and isinstance(item.get("note"), str):
                evidence_note = item["note"].strip()
            if isinstance(item.get("confirmation_mode"), str):
                confirmation_mode = item["confirmation_mode"]
            feedback = item.get("rework_feedback")
            if isinstance(feedback, Mapping) and isinstance(
                feedback.get("target_stage"), str
            ):
                rework_target_stage = feedback["target_stage"]
        if not approved and rework_target_stage in runtime.stages_by_id:
            next_stage_id = rework_target_stage
            next_stage = runtime.stages_by_id[rework_target_stage]
        return {
            "gate_id": decision["gate_id"],
            "gate_name": gate.name if gate is not None else decision["gate_id"],
            "stage_id": gate.stage_id if gate is not None else None,
            "decision": decision["decision"],
            "evidence_note": evidence_note,
            "confirmation_mode": confirmation_mode,
            "next_stage_id": next_stage_id,
            "next_stage_name": next_stage.name if next_stage is not None else None,
            "execution_epoch": execution_epoch,
            "created_at": decision["created_at"],
        }

    @classmethod
    def _workflow_view_from_snapshot(cls, snapshot: dict[str, Any]) -> dict[str, Any]:
        gates = {gate["stage_id"]: gate for gate in snapshot["gates"]}
        return {
            "version": snapshot["version"],
            "stage_order": list(snapshot["stage_order"]),
            "initial_inputs": list(snapshot["initial_inputs"]),
            "artifact_catalog": list(snapshot["artifact_catalog"]),
            "stages": [
                cls._public_stage(stage, gates)
                for stage in snapshot["stages"]
            ],
            "gates": [cls._public_gate(gate) for gate in snapshot["gates"]],
        }

    @staticmethod
    def _public_gate(gate: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": gate["id"],
            "stage_id": gate["stage_id"],
            "name": gate["name"],
            "category": gate["category"],
            "reviewer": gate["reviewer"],
            "auto_approve": gate["auto_approve"],
            "manual_action_required": gate["manual_action_required"],
            "decision_options": list(gate["decision_options"]),
            "gate_type": gate.get("gate_type"),
        }

    @classmethod
    def _public_stage(
        cls,
        stage: dict[str, Any],
        gates: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        gate = gates.get(stage["id"])
        return {
            "id": stage["id"],
            "name": stage["name"],
            "owner": stage["owner"],
            "kind": stage["kind"],
            "requires": list(stage["requires"]),
            "produces": list(stage["produces"]),
            "on_success": stage["on_success"],
            "on_failure": stage["on_failure"],
            "max_attempts": stage["max_attempts"],
            "gate": cls._public_gate(gate) if gate is not None else None,
        }

    @classmethod
    def _stage_statuses(
        cls,
        runtime: WorkflowRuntime,
        task: dict[str, Any],
    ) -> list[dict[str, Any]]:
        stage_order = list(runtime.stage_order)
        current_stage_id = task["current_stage"]
        current_index = stage_order.index(current_stage_id)
        task_status = task["status"]
        if task_status == "completed":
            current_status = "completed"
        elif task_status == "cancelled":
            current_status = "cancelled"
        else:
            current_status = task_status

        result: list[dict[str, Any]] = []
        for index, stage_id in enumerate(stage_order):
            stage = runtime.stages_by_id[stage_id]
            if task_status == "completed" or index < current_index:
                status = "completed"
            elif index == current_index:
                status = current_status
            else:
                status = "pending"
            gate = runtime.gates_by_stage.get(stage_id)
            result.append(
                {
                    "id": stage.id,
                    "name": stage.name,
                    "owner": stage.owner,
                    "kind": stage.kind,
                    "position": index + 1,
                    "total": len(stage_order),
                    "status": status,
                    "is_current": index == current_index,
                    "gate_id": gate.id if gate is not None else None,
                }
            )
        return result

    def _decorate_topic_history_for_view(
        self, artifacts: list[dict[str, Any]], *, include_performance: bool = True
    ) -> list[dict[str, Any]]:
        topic_artifact = next(
            (
                artifact
                for artifact in artifacts
                if artifact.get("artifact_type") == "topic_brief"
                and isinstance(artifact.get("content"), dict)
            ),
            None,
        )
        if topic_artifact is None:
            return artifacts

        original_content = topic_artifact["content"]
        enriched_content = deepcopy(original_content)
        publication_decorated = False

        # 正常的 topic_research 产物已经带顶层 publication_history_check。
        # 这个标记只能证明目录查重已做过，不能证明数据系统的
        # history_reference 已注入；因此两条链路必须分别补齐。
        if (
            "publication_history_check" not in original_content
            and self._publication_history_provider is not None
        ):
            try:
                history = self._publication_history_provider()
                enriched_content = annotate_topic_brief(enriched_content, history)
                publication_decorated = True
            except Exception:
                pass

        if include_performance:
            try:
                from tax_agents.topic_performance import annotate_topic_performance

                enriched_content = annotate_topic_performance(enriched_content)
            except Exception:
                pass

        if enriched_content == original_content:
            return artifacts
        enriched = deepcopy(artifacts)
        for artifact in enriched:
            if artifact.get("artifact_id") == topic_artifact.get("artifact_id"):
                artifact["content"] = enriched_content
                if publication_decorated and isinstance(
                    artifact["content"].get("publication_history_check"), dict
                ):
                    artifact["content"]["publication_history_check"][
                        "source"
                    ] = "页面回看补查，未改写任务产物"
                break
        return enriched

    def _require_model_settings_store(self) -> ModelSettingsStore:
        if self._model_settings_store is None:
            raise ControlUnavailable(
                "模型设置服务未配置",
                code="MODEL_SETTINGS_UNAVAILABLE",
            )
        return self._model_settings_store

    def _sandbox_registry(
        self,
        runtime: WorkflowRuntime,
        registry: ModelRegistry,
        *,
        agent_id: str,
        profile_id: str,
    ) -> ModelRegistry:
        profile = registry.profiles_by_id.get(profile_id)
        if profile is None:
            raise ValueError(f"模型设置错误：profile 不存在：{profile_id}")
        if not profile.enabled:
            raise ValueError(f"模型设置错误：profile 已禁用：{profile_id}")
        document = registry.to_document()
        target_stage_ids = [
            stage_id
            for stage_id, stage in runtime.stages_by_id.items()
            if stage.kind == "agent" and stage.owner == agent_id
        ]
        if not target_stage_ids:
            raise ValueError("规则草稿引用的智能体没有 agent 阶段")
        for stage_id in target_stage_ids:
            document["assignments"]["stages"][stage_id] = profile_id
        return load_model_registry(document)

    @staticmethod
    def _merge_model_registry_update(
        current_registry: ModelRegistry,
        profiles: list[dict[str, Any]],
        assignments: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, str]]:
        if not isinstance(profiles, list) or not profiles:
            raise ValueError("模型设置错误：profiles 必须是非空数组")
        if not isinstance(assignments, dict):
            raise ValueError("模型设置错误：assignments 必须是对象")
        editable_fields = {
            "id",
            "name",
            "provider",
            "base_url",
            "model",
            "timeout_seconds",
            "max_retries",
            "enabled",
        }
        allowed_fields = editable_fields | {"credential_source_profile_id", "api_key"}
        merged_profiles: list[dict[str, Any]] = []
        pending_api_keys: dict[str, str] = {}
        seen_ids: set[str] = set()
        for index, supplied in enumerate(profiles):
            if not isinstance(supplied, dict) or not set(supplied) <= allowed_fields:
                raise ValueError(f"模型设置错误：profiles[{index}] 字段无效")
            if set(supplied) - {"credential_source_profile_id", "api_key"} != editable_fields:
                raise ValueError(f"模型设置错误：profiles[{index}] 字段不完整")
            profile_id = supplied["id"]
            if profile_id in seen_ids:
                raise ValueError(f"模型设置错误：profile id 重复：{profile_id}")
            seen_ids.add(profile_id)
            current = current_registry.profiles_by_id.get(profile_id)
            raw_api_key = supplied.get("api_key")
            has_custom_key = isinstance(raw_api_key, str) and raw_api_key.strip()
            source_id = supplied.get("credential_source_profile_id")
            source = None

            if has_custom_key:
                normalized_key = raw_api_key.strip()
                if any(character in normalized_key for character in ("\r", "\n", "\x00")):
                    raise ValueError("模型设置错误：api_key 包含非法换行或空字符")
                safe_id = profile_id.upper().replace("-", "_")
                credential_ref = f"TAX_AGENTS_MODEL_KEY_{safe_id}"
                previous_key = pending_api_keys.get(credential_ref)
                if previous_key is not None and previous_key != normalized_key:
                    raise ValueError("模型设置错误：profile id 生成了冲突的凭据引用")
                pending_api_keys[credential_ref] = normalized_key
            elif current is not None:
                if source_id is not None:
                    source = current_registry.profiles_by_id.get(source_id.strip())
                    if (
                        source is None
                        or source.credential_ref != current.credential_ref
                    ):
                        raise ValueError(
                            "模型设置错误：已有 profile 不得更换本机凭据引用"
                        )
                credential_ref = current.credential_ref
            else:
                if not isinstance(source_id, str) or not source_id.strip():
                    raise ValueError(
                        "模型设置错误：新 profile 必须提供 credential_source_profile_id 或 api_key"
                    )
                source = current_registry.profiles_by_id.get(source_id.strip())
                if source is None:
                    raise ValueError(
                        "模型设置错误：credential_source_profile_id 引用了不存在的 profile"
                    )
                credential_ref = source.credential_ref

            candidate_base_url = normalize_model_base_url(
                supplied["base_url"],
                field_name=f"profiles[{index}].base_url",
            )
            # 未提交新 Key 时，凭据必须锁定其原始 profile 的精确源站。
            credential_source = current if current is not None else source
            if not has_custom_key and credential_source is not None:
                if ControlService._model_origin(
                    candidate_base_url
                ) != ControlService._model_origin(credential_source.base_url):
                    raise ValueError(
                        "模型设置错误：同一本机凭据只能用于来源 profile 的模型服务源站"
                    )
            merged = {
                key: supplied[key]
                for key in editable_fields
            }
            merged["base_url"] = candidate_base_url
            merged["credential_ref"] = credential_ref
            merged_profiles.append(merged)
        return (
            {"profiles": merged_profiles, "assignments": assignments},
            pending_api_keys,
        )

    def _persist_api_keys(self, api_keys: Mapping[str, str]) -> None:
        """校验成功后原子写入 API Key；响应和日志不得包含密钥值。"""
        if not api_keys:
            return
        env_path = self._model_credentials_path
        lines: list[str] = []
        if env_path.exists():
            lines = env_path.read_text(encoding="utf-8").splitlines()
        for env_name, api_key in sorted(api_keys.items()):
            replacement = f"{env_name}={api_key}"
            for index, line in enumerate(lines):
                if line.startswith(f"{env_name}="):
                    lines[index] = replacement
                    break
            else:
                lines.append(replacement)
        serialized = ("\n".join(lines) + "\n").encode("utf-8")
        self._atomic_replace_bytes(env_path, serialized)
        for env_name, api_key in api_keys.items():
            os.environ[env_name] = api_key

    @staticmethod
    def _atomic_replace_bytes(path: Path, content: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
        try:
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _model_origin(base_url: str) -> tuple[str, str, int]:
        parsed = urlsplit(base_url)
        default_port = 443 if parsed.scheme == "https" else 80
        return parsed.scheme, parsed.hostname or "", parsed.port or default_port

    def _referenced_task_profile_ids(self) -> set[str]:
        result: set[str] = set()
        for task in self._store.list_tasks():
            snapshot = task.get("workflow_snapshot")
            if not isinstance(snapshot, dict):
                continue
            model_routes = snapshot.get("model_routes")
            if not isinstance(model_routes, dict):
                continue
            routes = model_routes.get("effective_by_stage")
            if not isinstance(routes, dict):
                continue
            for route in routes.values():
                if isinstance(route, dict) and isinstance(route.get("profile_id"), str):
                    result.add(route["profile_id"])
        return result

    def _agent_model_assignment(
        self,
        agent_id: str,
        agent: dict[str, Any],
        runtime: WorkflowRuntime | None,
    ) -> dict[str, Any] | None:
        if runtime is None:
            return (
                None
                if self._legacy_model_info is None
                else dict(self._legacy_model_info)
            )
        routed_stages: list[dict[str, Any]] = []
        for stage_id in agent["stages"]:
            route = runtime.model_routes_by_stage.get(stage_id)
            if route is None:
                continue
            routed_stages.append(
                {"stage_id": stage_id, **self._public_model_route(route)}
            )
        if not routed_stages:
            return None
        identities = {
            tuple((key, item[key]) for key in item if key != "stage_id")
            for item in routed_stages
        }
        if len(identities) == 1:
            return {
                key: value
                for key, value in routed_stages[0].items()
                if key != "stage_id"
            }
        return {"stages": routed_stages}

    def _stage_model_route(
        self,
        runtime: WorkflowRuntime,
        stage: Any,
    ) -> dict[str, Any] | None:
        if stage.kind != "agent":
            return None
        route = runtime.model_routes_by_stage.get(stage.id)
        if route is not None:
            return self._public_model_route(route)
        return (
            None
            if self._legacy_model_info is None
            else dict(self._legacy_model_info)
        )

    @staticmethod
    def _public_model_route(route: ModelRoute) -> dict[str, Any]:
        return {
            "profile_id": route.profile_id,
            "profile_name": route.profile_name,
            "provider": route.provider,
            "model": route.model,
            "source": route.assignment_source,
        }

    @staticmethod
    def _normalize_legacy_model_info(
        value: Mapping[str, Any] | None,
    ) -> dict[str, Any] | None:
        if value is None:
            return None
        if not isinstance(value, Mapping):
            raise ValueError("legacy_model_info 必须是对象")
        allowed = ("profile_id", "profile_name", "provider", "model")
        result = {key: value[key] for key in allowed if key in value}
        result["source"] = "legacy"
        return result

    def run_task(
        self,
        task_id: str,
        *,
        max_steps: int = 100,
        stage_execution_epochs: Mapping[str, int] | None = None,
    ) -> dict[str, Any]:
        with self._task_execution_lock(task_id):
            task = self._store.get_task(task_id)
            effective_epochs = dict(stage_execution_epochs or {})
            if not effective_epochs and task["status"] == "ready":
                # 监督器触发的自动重做必须沿用原 epoch，才能累计同轮重做上限。
                pending_epoch = self._pending_auto_rework_epoch(task)
                effective_epochs[task["current_stage"]] = (
                    pending_epoch
                    if pending_epoch is not None
                    else self._store.next_stage_execution_epoch(
                        task_id, task["current_stage"]
                    )
                )
            return self._run_task_locked(
                task_id,
                max_steps=max_steps,
                stage_execution_epochs=effective_epochs or None,
            )

    def _can_readonly_reconcile_douyin_video(
        self, task: Mapping[str, Any], latest_error: Mapping[str, Any] | None
    ) -> bool:
        """Only reopen the same uncertain fill operation for an existing live probe.

        This is eligibility to read, never evidence that the saved draft matches.
        SafeFillExecutor retains its strict verification-only reconciliation path.
        """
        if not (
            task.get("status") == "blocked"
            and task.get("current_stage") == "safe_fill"
            and task.get("target_platforms") == ["douyin"]
            and isinstance(latest_error, Mapping)
            and latest_error.get("stage_id") == "safe_fill"
            and latest_error.get("code") == "RECOVERY_NOT_CONFIRMED"
            and latest_error.get("idempotent") is True
        ):
            return False
        task_id = task["task_id"]
        approved = self._store.get_active_artifact(task_id, "approved_delivery_package")
        if not isinstance(approved, dict) or approved.get("status") != "active":
            return False
        if self._store.get_active_artifact(task_id, "manual_publish_confirmation"):
            return False
        package = approved.get("content")
        if not isinstance(package, dict) or package.get("target_platforms") != ["douyin"]:
            return False
        plan = package.get("platform_plan")
        platforms = plan.get("platforms") if isinstance(plan, Mapping) else None
        entry = platforms.get("douyin") if isinstance(platforms, Mapping) else None
        if not (
            isinstance(entry, Mapping)
            and set(platforms) == {"douyin"}
            and entry.get("media_kinds") == ["video"]
            and entry.get("copy_kind") == "dialogue_video"
            and entry.get("fill_mode") == "automatic_draft"
        ):
            return False
        assets = package.get("media_assets")
        if not (
            isinstance(assets, list) and len(assets) == 1
            and isinstance(assets[0], Mapping)
            and assets[0].get("platform") == "douyin"
            and assets[0].get("kind") == "video"
            and isinstance(assets[0].get("asset_id"), str)
            and bool(assets[0]["asset_id"].strip())
        ):
            return False
        # These authorizations select different executor branches/operation keys.
        # A generic recovery must not accidentally inherit permission to write.
        if package.get("grandfather_audit"):
            return False
        for artifact_type in ("platform_fill_retry_confirmation", "platform_fill_skip_confirmation"):
            for artifact in self._store.list_artifacts(task_id, artifact_type=artifact_type, status="active"):
                content = artifact.get("content")
                if isinstance(content, Mapping) and content.get("approved_artifact_id") == approved["artifact_id"]:
                    return False
        try:
            from tax_agents.platform_fill_keys import operation_key as _operation_key

            key = _operation_key(task_id, approved)
            operation = self._store.get_tool_operation(key)
            payload_hash = platform_fill_payload_hash(package, "douyin")
        except (KeyError, ValueError, TypeError):
            return False
        metadata = operation.get("request_metadata")
        error = operation.get("error")
        return bool(
            operation.get("operation_key") == key
            and operation.get("task_id") == task_id
            and operation.get("stage_id") == "safe_fill"
            and operation.get("status") == "blocked"
            and operation.get("input_artifact_id") == approved["artifact_id"]
            and operation.get("input_content_hash") == approved["content_hash"]
            and isinstance(error, Mapping)
            and error.get("code") == "RECOVERY_NOT_CONFIRMED"
            and isinstance(metadata, Mapping)
            and metadata.get("platform") == "douyin"
            and metadata.get("target_platforms") == ["douyin"]
            and metadata.get("approved_artifact_id") == approved["artifact_id"]
            and metadata.get("approved_content_hash") == approved["content_hash"]
            and metadata.get("platform_fill_payload_hash") == payload_hash
            and "manual_retry_confirmation_id" not in metadata
            and "operation_kind" not in metadata
            and "source_operation_key" not in metadata
        )

    def _can_resume_persisted_douyin_video_verification(
        self, task: Mapping[str, Any], latest_error: Mapping[str, Any] | None
    ) -> bool:
        """Only retry consumption of the same complete persisted read-only proof."""
        if not (
            task.get("status") == "blocked" and task.get("current_stage") == "fill_verify"
            and isinstance(latest_error, Mapping)
            and latest_error.get("stage_id") == "fill_verify"
            and latest_error.get("code") == "MEDIA_PROOF_MISSING"
            and latest_error.get("idempotent") is True
        ):
            return False
        task_id = task["task_id"]
        if self._store.get_active_artifact(task_id, "manual_publish_confirmation"):
            return False
        approved = self._store.get_active_artifact(task_id, "approved_delivery_package")
        filled = self._store.get_active_artifact(task_id, "filled_draft")
        if not isinstance(approved, dict) or not isinstance(filled, dict):
            return False
        try:
            operation = self._store.get_tool_operation(_operation_key(task_id, approved))
        except (KeyError, ValueError, TypeError):
            return False
        from tax_agents.safe_fill import strict_reconciled_douyin_video_proof

        return strict_reconciled_douyin_video_proof(dict(task), approved, filled, operation)

    def get_media_recovery_plan(self, task_id: str) -> dict[str, Any]:
        from tax_agents.media_recovery_control import preview

        return preview(self, task_id)

    def authorize_media_recovery(self, task_id: str, **kwargs: Any) -> dict[str, Any]:
        from tax_agents.media_recovery_control import authorize

        return authorize(self, task_id, **kwargs)

    def recover_task(
        self,
        task_id: str,
        *,
        max_steps: int = 100,
        fresh_stage_epoch: bool = False,
    ) -> dict[str, Any]:
        with self._task_execution_lock(task_id):
            task = self._store.get_task(task_id)
            from tax_agents.media_recovery_control import ensure_single_execution, protect_confirmed_alignment_failure

            ensure_single_execution(self._store, task)
            protect_confirmed_alignment_failure(self, task)
            stage_execution_epochs: dict[str, int] | None = None
            if fresh_stage_epoch:
                # 人工决定（跳过 / 补链接 / 手动完成）之后必须开新 epoch。上一轮
                # stage_run 若以 blocked 收尾，claim_stage_run 会把同一 epoch 内的
                # 终态 run 判为不可领取并返回 None，编排器只给出 status=leased 的
                # 空转，阶段就永远停在失败态 —— 2026-09-11 微头条手动完成后任务卡在
                # first_comment_fill 就是这个原因。
                #
                # 2026-09-18 审计第 3 项：这条分支排在下面的 `elif blocked` 之前，
                # 所以 blocked 分支里那四道门（OPERATOR_CONFIRMATION_REQUIRED /
                # TASK_BLOCKED / STAGE_RETRY_BUDGET / SAME_ERROR_BUDGET）在这条路
                # 上全部不执行。**这是有意豁免**：本分支的唯一调用方是
                # `_settle_first_comment_after_manual_decision`，进来的前提就是人
                # 已经做完一次处置动作（跳过平台 / 改 work_url / 标记手动完成），
                # 再用"自动重试预算"拦住人的手反而会把任务彻底锁死 —— 人刚补好链接
                # 却不许再跑一次，那条链路就没有别的出口了。
                # 但豁免必须留痕：blocked 分支会写 control.blocked_retry_authorized，
                # 这条路如果什么都不记，审计就看不出为什么一个 blocked 状态的任务
                # 可以凭空跑起来。所以这里无条件开新 epoch，并记一条
                # control.manual_decision_recovery_authorized 事件。
                stage_id = task["current_stage"]
                execution_epoch = self._store.next_stage_execution_epoch(
                    task_id, stage_id
                )
                stage_execution_epochs = {stage_id: execution_epoch}
                self._store.append_event(
                    task_id=task_id,
                    event_type="control.manual_decision_recovery_authorized",
                    payload={
                        "stage_id": stage_id,
                        "execution_epoch": execution_epoch,
                        "task_status": task["status"],
                        "fresh_stage_epoch": True,
                    },
                )
            elif task["status"] == "blocked":
                errors = self._store.list_errors(task_id)
                latest_error = errors[-1] if errors else None
                model_configuration_reverified = (
                    self._model_configuration_reverified_after_error(
                        task, latest_error
                    )
                )
                latest_code = (
                    latest_error.get("code")
                    if isinstance(latest_error, Mapping)
                    else None
                )
                same_stage = bool(
                    latest_error
                    and latest_error["stage_id"] == task["current_stage"]
                    and latest_error["idempotent"] is True
                )
                readonly_reconcile = self._can_readonly_reconcile_douyin_video(
                    task, latest_error
                )
                persisted_video_verification = self._can_resume_persisted_douyin_video_verification(
                    task, latest_error
                )
                if (
                    same_stage and latest_code in OPERATOR_CONFIRMATION_CODES
                    and not readonly_reconcile
                ):
                    raise ControlConflict(
                        "这一步必须先通过对应的平台人工确认或单平台重试动作处理",
                        code="OPERATOR_CONFIRMATION_REQUIRED",
                    )
                can_retry = bool(
                    same_stage
                    and (
                        latest_error["retryable"] is True
                        or readonly_reconcile
                        or persisted_video_verification
                        or latest_code in ENVIRONMENT_RECOVERABLE_CODES
                        or model_configuration_reverified
                    )
                )
                if not can_retry:
                    raise ControlConflict(
                        "该阻断错误不能安全重试，必须先由用户处理错误",
                        code="TASK_BLOCKED",
                    )
                stage_id = task["current_stage"]
                usage = self._store.get_stage_retry_usage(task_id, stage_id)
                stage_budget = STAGE_RETRY_BUDGET.get(
                    stage_id, DEFAULT_STAGE_RETRY_BUDGET
                )
                if usage["attempts"] >= stage_budget:
                    raise ControlConflict(
                        f"「{stage_id}」已连续失败 {usage['attempts']} 次"
                        f"（预算 {stage_budget} 次），请先人工处理根因。",
                        code="STAGE_RETRY_BUDGET_EXHAUSTED",
                    )
                if usage["same_error_attempts"] >= SAME_ERROR_RETRY_BUDGET:
                    raise ControlConflict(
                        f"同一错误已连续出现 {usage['same_error_attempts']} 次，"
                        "请先处理根因再重试。",
                        code="SAME_ERROR_BUDGET_EXHAUSTED",
                    )
                # A blocked stage run cannot be reclaimed in its terminal epoch.
                # The new lease keeps task.execution_epoch and the fill operation
                # key unchanged; retry usage above counts failures across epochs.
                execution_epoch = self._store.next_stage_execution_epoch(
                    task_id, task["current_stage"]
                )
                stage_execution_epochs = {
                    task["current_stage"]: execution_epoch,
                }
                self._store.append_event(
                    task_id,
                    "control.blocked_retry_authorized",
                    {
                        "stage_id": task["current_stage"],
                        "execution_epoch": execution_epoch,
                        "error_id": latest_error["error_id"],
                        **({"recovery_mode": "verification_only"} if readonly_reconcile else {}),
                        **({"recovery_mode": "persisted_reconciliation_probe"} if persisted_video_verification else {}),
                        "model_configuration_reverified": (
                            model_configuration_reverified
                        ),
                    },
                    actor=self._user_actor_id,
                )
            elif task["status"] == "needs_revision":
                # 普通可重试失败在同一 epoch 内累计；只有阻断后经用户授权才开新轮次。
                retry_epoch = self._pending_failed_stage_epoch(task)
                next_epoch = (
                    retry_epoch
                    if retry_epoch is not None
                    else self._store.next_stage_execution_epoch(
                        task_id, task["current_stage"]
                    )
                )
                stage_execution_epochs = {
                    task["current_stage"]: next_epoch,
                }
            elif task["status"] == "ready":
                # ready 状态时（包括从 completed 回拨进入复盘或重试），分配新 epoch
                # 防止 epoch 判重机制拦住已成功/已执行过的阶段重新执行
                next_epoch = self._store.next_stage_execution_epoch(
                    task_id, task["current_stage"]
                )
                stage_execution_epochs = {
                    task["current_stage"]: next_epoch,
                }
            return self._run_task_locked(
                task_id,
                max_steps=max_steps,
                stage_execution_epochs=stage_execution_epochs,
            )

    def _model_configuration_reverified_after_error(
        self,
        task: Mapping[str, Any],
        error: Mapping[str, Any] | None,
    ) -> bool:
        """仅凭错误之后同一路由的成功探测，放行模型配置类阻断。"""
        if (
            error is None
            or error.get("code") not in MODEL_CONFIGURATION_RECOVERY_CODES
            or error.get("idempotent") is not True
            or self._model_settings_store is None
        ):
            return False
        stage_id = error.get("stage_id")
        error_created_at = error.get("created_at")
        if (
            not isinstance(stage_id, str)
            or not isinstance(error_created_at, str)
            or not error_created_at.endswith("Z")
        ):
            return False
        try:
            runtime = load_workflow_runtime(task["workflow_snapshot"])
            route = runtime.model_routes_by_stage.get(stage_id)
            if not isinstance(route, ModelRoute):
                return False
            settings = self._model_settings_store.public_view()
        except Exception:
            # 配置读取或冻结快照异常时必须 fail closed，且不得修改任务状态。
            return False
        profile_verified = any(
            isinstance(profile, Mapping)
            and profile.get("id") == route.profile_id
            and profile.get("connection_status") == "verified"
            for profile in settings.get("profiles", ())
        )
        if not profile_verified:
            return False
        return any(
            isinstance(entry, Mapping)
            and entry.get("action") == "mark_verified"
            and entry.get("profile_id") == route.profile_id
            and isinstance(entry.get("changed_at"), str)
            and entry["changed_at"].endswith("Z")
            and entry["changed_at"] > error_created_at
            for entry in settings.get("history", ())
        )

    def _pending_platform_verification_context(
        self,
        task: Mapping[str, Any],
        platform: str,
    ) -> dict[str, Any]:
        task_id = task["task_id"]
        approved = self._store.get_active_artifact(
            task_id, "approved_delivery_package"
        )
        filled = self._store.get_active_artifact(task_id, "filled_draft")
        pending = self._store.get_active_artifact(task_id, "fill_verification")
        if approved is None or filled is None or pending is None:
            raise ControlConflict(
                "缺少当前待人工核对的填充验证记录",
                code="PLATFORM_VERIFY_CONFIRM_NOT_REQUIRED",
            )
        approved_content = approved.get("content")
        filled_content = filled.get("content")
        pending_content = pending.get("content")
        unknown_platforms = (
            pending_content.get("unknown_platforms")
            if isinstance(pending_content, Mapping)
            else None
        )
        operation_ids = (
            pending_content.get("operation_ids")
            if isinstance(pending_content, Mapping)
            else None
        )
        operation_keys = (
            pending_content.get("operation_keys")
            if isinstance(pending_content, Mapping)
            else None
        )
        target_refs = (
            pending_content.get("target_refs")
            if isinstance(pending_content, Mapping)
            else None
        )
        if (
            not isinstance(approved_content, Mapping)
            or not isinstance(filled_content, Mapping)
            or not isinstance(pending_content, Mapping)
            or pending_content.get("status") != "needs_human_confirmation"
            or pending_content.get("verified") is not False
            or not isinstance(unknown_platforms, Mapping)
            or platform not in unknown_platforms
            or not isinstance(operation_ids, Mapping)
            or not isinstance(operation_keys, Mapping)
            or not isinstance(target_refs, Mapping)
        ):
            raise ControlConflict(
                "该平台没有待人工核对的未知验证结果",
                code="PLATFORM_VERIFY_CONFIRM_NOT_REQUIRED",
            )
        operation_id = operation_ids.get(platform)
        operation_key = operation_keys.get(platform)
        target_ref = target_refs.get(platform)
        if not all(
            isinstance(value, str) and value.strip()
            for value in (operation_id, operation_key, target_ref)
        ):
            raise ControlConflict(
                "待核对记录缺少完整操作绑定",
                code="PLATFORM_VERIFY_CONFIRM_BINDING_MISMATCH",
            )
        operation = next(
            (
                item
                for item in self._store.list_tool_operations(task_id)
                if item.get("operation_id") == operation_id
                and item.get("operation_key") == operation_key
            ),
            None,
        )
        metadata = (
            operation.get("request_metadata")
            if isinstance(operation, Mapping)
            else None
        )
        operation_evidence = (
            operation.get("receipt")
            if isinstance(operation, Mapping) and operation.get("status") == "applied"
            else operation.get("probe")
            if isinstance(operation, Mapping)
            else None
        )
        try:
            payload_hash = platform_fill_payload_hash(approved_content, platform)
        except ValueError as exc:
            raise ControlConflict(
                "当前批准包缺少可核对的平台填充载荷",
                code="PLATFORM_VERIFY_CONFIRM_BINDING_MISMATCH",
            ) from exc
        pending_parents = pending.get("parent_ids")
        filled_operation_ids = filled_content.get("operation_ids")
        filled_operation_keys = filled_content.get("operation_keys")
        filled_target_refs = filled_content.get("target_refs")
        metadata_targets = (
            metadata.get("target_platforms")
            if isinstance(metadata, Mapping)
            else None
        )
        bindings_match = bool(
            pending_content.get("approved_artifact_id") == approved["artifact_id"]
            and pending_content.get("approved_content_hash")
            == approved["content_hash"]
            and pending_content.get("filled_artifact_id") == filled["artifact_id"]
            and filled_content.get("approved_artifact_id") == approved["artifact_id"]
            and filled_content.get("approved_content_hash")
            == approved["content_hash"]
            and isinstance(pending_parents, list)
            and approved["artifact_id"] in pending_parents
            and filled["artifact_id"] in pending_parents
            and isinstance(filled_operation_ids, Mapping)
            and filled_operation_ids.get(platform) == operation_id
            and isinstance(filled_operation_keys, Mapping)
            and filled_operation_keys.get(platform) == operation_key
            and isinstance(filled_target_refs, Mapping)
            and filled_target_refs.get(platform) == target_ref
            and isinstance(operation, Mapping)
            and operation.get("task_id") == task_id
            and operation.get("stage_id") == "safe_fill"
            and operation.get("status") in {"applied", "reconciled"}
            and operation.get("input_artifact_id") == approved["artifact_id"]
            and operation.get("input_content_hash") == approved["content_hash"]
            and isinstance(metadata, Mapping)
            and (
                metadata.get("platform") == platform
                or (isinstance(metadata_targets, list) and platform in metadata_targets)
            )
            and metadata.get("approved_artifact_id") == approved["artifact_id"]
            and metadata.get("approved_content_hash") == approved["content_hash"]
            and metadata.get("platform_fill_payload_hash") == payload_hash
            and isinstance(operation_evidence, Mapping)
            and operation_evidence.get("target_ref") == target_ref
        )
        if not bindings_match:
            raise ControlConflict(
                "待核对记录与当前批准包或填充操作不匹配",
                code="PLATFORM_VERIFY_CONFIRM_BINDING_MISMATCH",
            )
        return {
            "approved": approved,
            "filled": filled,
            "pending": pending,
            "operation": operation,
            "operation_id": operation_id,
            "operation_key": operation_key,
            "target_ref": target_ref,
            "platform_fill_payload_hash": payload_hash,
        }

    def _incomplete_platform_fill_context(
        self,
        task: Mapping[str, Any],
        platform: str,
    ) -> dict[str, Any]:
        """Return a current, strongly-bound partial-fill operation for retry."""
        task_id = task["task_id"]
        approved = self._store.get_active_artifact(
            task_id, "approved_delivery_package"
        )
        filled = self._store.get_active_artifact(task_id, "filled_draft")
        approved_content = approved.get("content") if approved is not None else None
        filled_content = filled.get("content") if filled is not None else None
        incomplete = (
            filled_content.get("incomplete_platforms")
            if isinstance(filled_content, Mapping)
            else None
        )
        filled_parents = filled.get("parent_ids") if isinstance(filled, Mapping) else None
        if (
            approved is None
            or filled is None
            or not isinstance(approved_content, Mapping)
            or not isinstance(filled_content, Mapping)
            or filled_content.get("status") != "partial"
            or not isinstance(incomplete, Mapping)
            or platform not in incomplete
            or filled_content.get("approved_artifact_id")
            != approved["artifact_id"]
            or filled_content.get("approved_content_hash")
            != approved["content_hash"]
            or not isinstance(filled_parents, list)
            or approved["artifact_id"] not in filled_parents
        ):
            raise ControlConflict(
                "该平台没有绑定当前批准包的未完成填充记录",
                code="PLATFORM_RETRY_NOT_REQUIRED",
            )
        try:
            payload_hash = platform_fill_payload_hash(approved_content, platform)
        except ValueError as exc:
            raise ControlConflict(
                "当前批准包缺少可重试的平台填充载荷",
                code="PLATFORM_RETRY_APPROVED_PACKAGE_INVALID",
            ) from exc

        matching_operations: list[dict[str, Any]] = []
        for operation in self._store.list_tool_operations(task_id):
            metadata = operation.get("request_metadata")
            targets = metadata.get("target_platforms") if isinstance(metadata, Mapping) else None
            if (
                operation.get("stage_id") == "safe_fill"
                and operation.get("input_artifact_id") == approved["artifact_id"]
                and operation.get("input_content_hash") == approved["content_hash"]
                and operation.get("status")
                in {"prepared", "executing", "blocked", "applied", "reconciled"}
                and isinstance(metadata, Mapping)
                and (
                    metadata.get("platform") == platform
                    or (isinstance(targets, list) and platform in targets)
                )
                and metadata.get("approved_artifact_id") == approved["artifact_id"]
                and metadata.get("approved_content_hash") == approved["content_hash"]
                and metadata.get("platform_fill_payload_hash") == payload_hash
            ):
                matching_operations.append(operation)
        if not matching_operations:
            raise ControlConflict(
                "该平台未完成记录缺少当前填充操作绑定",
                code="PLATFORM_RETRY_NOT_REQUIRED",
            )
        return {
            "approved": approved,
            "filled": filled,
            "operation": matching_operations[-1],
            "platform_fill_payload_hash": payload_hash,
        }

    def confirm_platform_draft_empty(
        self, task_id: str, *, platform: str, evidence: str
    ) -> dict[str, Any]:
        """Authorize a new operation for one draft the user verified as empty."""
        from tax_agents.platform_fill_keys import platform_retry_operation_key

        platform = self._normalize_target_platforms([platform])[0]
        if not isinstance(evidence, str) or not evidence.strip():
            raise ValueError("确认说明必须为非空字符串")
        with self._task_execution_lock(task_id), self._store.transaction():
            task = self._store.get_task(task_id)
            if task["current_stage"] not in {"safe_fill", "fill_verify"}:
                raise ControlConflict(
                    "仅安全预填或待人工核验阶段可以确认单个平台草稿为空",
                    code="PLATFORM_RETRY_NOT_AVAILABLE",
                )
            if platform not in task["target_platforms"]:
                raise ControlConflict(
                    "平台不属于当前任务",
                    code="PLATFORM_RETRY_TARGET_INVALID",
                )
            pending_context = None
            incomplete_context = None
            if task["current_stage"] == "fill_verify":
                try:
                    pending_context = self._pending_platform_verification_context(
                        task, platform
                    )
                except ControlConflict as exc:
                    if exc.code != "PLATFORM_VERIFY_CONFIRM_NOT_REQUIRED":
                        raise
                    incomplete_context = self._incomplete_platform_fill_context(
                        task, platform
                    )
            retry_context = pending_context or incomplete_context
            approved = (
                retry_context["approved"]
                if retry_context is not None
                else self._store.get_active_artifact(
                    task_id, "approved_delivery_package"
                )
            )
            if approved is None:
                raise ControlConflict(
                    "缺少当前批准交付包",
                    code="PLATFORM_RETRY_APPROVED_PACKAGE_MISSING",
                )
            matching_operations = (
                [retry_context["operation"]]
                if retry_context is not None
                else [
                    operation
                    for operation in self._store.list_tool_operations(task_id)
                    if operation.get("stage_id") == "safe_fill"
                    and operation.get("input_artifact_id")
                    == approved["artifact_id"]
                    and operation.get("input_content_hash")
                    == approved["content_hash"]
                    and isinstance(operation.get("request_metadata"), dict)
                    and (
                        operation["request_metadata"].get("platform") == platform
                        or platform
                        in operation["request_metadata"].get("target_platforms", [])
                    )
                    and (
                        operation.get("status")
                        in {"executing", "blocked", "prepared"}
                        or operation.get("status") in {"applied", "reconciled"}
                    )
                ]
            )
            if not matching_operations:
                raise ControlConflict(
                    "该平台没有需要人工确认后重试的未完成填充操作",
                    code="PLATFORM_RETRY_NOT_REQUIRED",
                )
            operation = matching_operations[-1]
            try:
                payload_hash = platform_fill_payload_hash(
                    approved["content"], platform
                )
            except ValueError as exc:
                raise ControlConflict(
                    "当前批准包缺少可重试的平台填充载荷",
                    code="PLATFORM_RETRY_APPROVED_PACKAGE_INVALID",
                ) from exc
            confirmation = self._store.save_artifact(
                task_id,
                "platform_fill_retry_confirmation",
                content={
                    "confirmation_kind": "draft_empty",
                    "platform": platform,
                    "evidence": evidence.strip(),
                    "confirmed_by": self._user_actor_id,
                    "approved_artifact_id": approved["artifact_id"],
                    "approved_content_hash": approved["content_hash"],
                    "platform_fill_payload_hash": payload_hash,
                    "operation_id": operation["operation_id"],
                    "operation_key": operation["operation_key"],
                    **(
                        {
                            "source_pending_verification_id": pending_context[
                                "pending"
                            ]["artifact_id"]
                        }
                        if pending_context is not None
                        else {}
                    ),
                    **(
                        {
                            "source_filled_artifact_id": incomplete_context[
                                "filled"
                            ]["artifact_id"]
                        }
                        if incomplete_context is not None
                        else {}
                    ),
                },
                producer_stage="safe_fill",
                producer_agent="human",
                parent_ids=[
                    approved["artifact_id"],
                    *(
                        [retry_context["filled"]["artifact_id"]]
                        if retry_context is not None
                        else []
                    ),
                ],
            )
            if pending_context is not None:
                self._store.set_artifact_status(
                    pending_context["pending"]["artifact_id"], "stale"
                )
            if task["status"] in {"blocked", "ready"} or task["current_stage"] == "fill_verify":
                task = self._store.update_task(
                    task_id,
                    expected_revision=task["revision"],
                    status="needs_revision",
                    current_stage="safe_fill",
                )
            self._store.append_event(
                task_id,
                "control.platform_empty_retry_confirmed",
                {
                    "platform": platform,
                    "confirmation_artifact_id": confirmation["artifact_id"],
                    "operation_key": platform_retry_operation_key(
                        task_id, approved, platform, confirmation["artifact_id"]
                    ),
                },
                actor=self._user_actor_id,
            )
            return {
                "confirmation": confirmation,
                "task": self._public_task(task),
                "view": self.get_task_view(task_id),
            }

    def _cover_missing_platform_fill_context(
        self,
        task: Mapping[str, Any],
        platform: str,
    ) -> dict[str, Any]:
        task_id = task["task_id"]
        approved = self._store.get_active_artifact(
            task_id, "approved_delivery_package"
        )
        approved_content = (
            approved.get("content") if isinstance(approved, Mapping) else None
        )
        if approved is None or not isinstance(approved_content, Mapping):
            raise ControlConflict(
                "缺少当前批准交付包",
                code="PLATFORM_RETRY_APPROVED_PACKAGE_MISSING",
            )
        try:
            payload_hash = platform_fill_payload_hash(approved_content, platform)
        except ValueError as exc:
            raise ControlConflict(
                "当前批准包缺少可重试的平台填充载荷",
                code="PLATFORM_RETRY_APPROVED_PACKAGE_INVALID",
            ) from exc

        current_operations: list[Mapping[str, Any]] = []
        for operation in self._store.list_tool_operations(task_id):
            metadata = operation.get("request_metadata")
            if not isinstance(metadata, Mapping):
                continue
            targets = (
                metadata.get("target_platforms")
                if isinstance(metadata, Mapping)
                else None
            )
            belongs_to_platform = bool(
                isinstance(metadata, Mapping)
                and (
                    metadata.get("platform") == platform
                    or (
                        isinstance(targets, Sequence)
                        and not isinstance(targets, (str, bytes))
                        and platform in targets
                    )
                )
            )
            if not all(
                (
                    operation.get("task_id") == task_id,
                    operation.get("stage_id") == "safe_fill",
                    operation.get("input_artifact_id") == approved["artifact_id"],
                    operation.get("input_content_hash") == approved["content_hash"],
                    belongs_to_platform,
                    metadata.get("approved_artifact_id")
                    == approved["artifact_id"],
                    metadata.get("approved_content_hash")
                    == approved["content_hash"],
                    metadata.get("platform_fill_payload_hash") == payload_hash,
                )
            ):
                continue
            current_operations.append(operation)
        operation = current_operations[-1] if current_operations else None
        if not isinstance(operation, Mapping) or not (
            is_cover_missing_retry_evidence(
                platform=platform,
                approved_content=approved_content,
                approved_content_hash=approved["content_hash"],
                operation=operation,
            )
        ):
            raise ControlConflict(
                "当前没有可确认的正文一致、封面缺失证据",
                code="PLATFORM_COVER_MISSING_CONFIRM_NOT_REQUIRED",
            )

        filled = self._store.get_active_artifact(task_id, "filled_draft")
        filled_content = (
            filled.get("content") if isinstance(filled, Mapping) else None
        )
        if not (
            isinstance(filled_content, Mapping)
            and filled_content.get("approved_artifact_id")
            == approved["artifact_id"]
            and filled_content.get("approved_content_hash")
            == approved["content_hash"]
        ):
            filled = None
            filled_content = None

        verification = self._store.get_active_artifact(
            task_id, "fill_verification"
        )
        verification_content = (
            verification.get("content")
            if isinstance(verification, Mapping)
            else None
        )
        if not (
            isinstance(verification_content, Mapping)
            and verification_content.get("approved_artifact_id")
            == approved["artifact_id"]
            and verification_content.get("approved_content_hash")
            == approved["content_hash"]
            and (
                filled is None
                or verification_content.get("filled_artifact_id")
                == filled["artifact_id"]
            )
        ):
            verification = None

        return {
            "approved": approved,
            "filled": filled,
            "verification": verification,
            "operation": operation,
            "platform_fill_payload_hash": payload_hash,
        }

    def confirm_platform_cover_missing(
        self, task_id: str, *, platform: str, evidence: str
    ) -> dict[str, Any]:
        """确认该平台正文一致且只缺封面，并授权一次单平台安全重试。"""

        from tax_agents.platform_fill_keys import platform_retry_operation_key

        platform = self._normalize_target_platforms([platform])[0]
        if not isinstance(evidence, str) or not evidence.strip():
            raise ValueError("确认说明必须为非空字符串")
        with self._task_execution_lock(task_id), self._store.transaction():
            task = self._store.get_task(task_id)
            # 门禁与同族的 confirm-empty 对齐：只看阶段，不再额外要求
            # status ∈ {blocked, needs_revision}。真正的保护是下面
            # `_cover_missing_platform_fill_context()` 那套证据校验。
            # 09-15 实况就卡在这条多出来的状态门槛上：safe_fill 重跑成功后任务
            # 回到 `ready`，卡片已经给出"仅重试封面"，点下去却 409；而前端在
            # `ready` + 历史 blocked 证据的组合下又不给「继续推进」，等于死路。
            if task["current_stage"] not in {"safe_fill", "fill_verify"}:
                raise ControlConflict(
                    "仅安全预填或待人工核验阶段可以确认封面缺失",
                    code="PLATFORM_RETRY_NOT_AVAILABLE",
                )
            if platform not in task["target_platforms"]:
                raise ControlConflict(
                    "平台不属于当前任务",
                    code="PLATFORM_RETRY_TARGET_INVALID",
                )
            context = self._cover_missing_platform_fill_context(task, platform)
            approved = context["approved"]
            operation = context["operation"]
            filled = context["filled"]
            verification = context["verification"]
            parent_ids = [approved["artifact_id"]]
            if filled is not None:
                parent_ids.append(filled["artifact_id"])
            if verification is not None:
                parent_ids.append(verification["artifact_id"])
            confirmation = self._store.save_artifact(
                task_id,
                "platform_fill_retry_confirmation",
                content={
                    "confirmation_kind": "cover_missing",
                    "platform": platform,
                    "evidence": evidence.strip(),
                    "confirmed_by": self._user_actor_id,
                    "approved_artifact_id": approved["artifact_id"],
                    "approved_content_hash": approved["content_hash"],
                    "platform_fill_payload_hash": context[
                        "platform_fill_payload_hash"
                    ],
                    "operation_id": operation["operation_id"],
                    "operation_key": operation["operation_key"],
                    "confirmed_editor_state": {
                        "text_status": "matches",
                        "media_status": "missing",
                        "media_count": 0,
                    },
                    **(
                        {"source_filled_artifact_id": filled["artifact_id"]}
                        if filled is not None
                        else {}
                    ),
                    **(
                        {
                            "source_fill_verification_artifact_id": verification[
                                "artifact_id"
                            ]
                        }
                        if verification is not None
                        else {}
                    ),
                },
                producer_stage="safe_fill",
                producer_agent="human",
                parent_ids=parent_ids,
            )
            if verification is not None:
                self._store.set_artifact_status(
                    verification["artifact_id"], "stale"
                )
            if task["current_stage"] != "safe_fill" or task["status"] != "needs_revision":
                task = self._store.update_task(
                    task_id,
                    expected_revision=task["revision"],
                    status="needs_revision",
                    current_stage="safe_fill",
                )
            self._store.append_event(
                task_id,
                "control.platform_cover_missing_retry_confirmed",
                {
                    "platform": platform,
                    "confirmation_artifact_id": confirmation["artifact_id"],
                    "approved_artifact_id": approved["artifact_id"],
                    "operation_id": operation["operation_id"],
                    "operation_key": platform_retry_operation_key(
                        task_id, approved, platform, confirmation["artifact_id"]
                    ),
                },
                actor=self._user_actor_id,
            )
            return {
                "confirmation": confirmation,
                "task": self._public_task(task),
                "view": self.get_task_view(task_id),
            }

    def _body_missing_platform_fill_context(
        self,
        task: Mapping[str, Any],
        platform: str,
    ) -> dict[str, Any]:
        task_id = task["task_id"]
        if platform != "baijiahao":
            raise ControlConflict(
                "仅百家号支持确认标题正确但正文为空",
                code="PLATFORM_BODY_MISSING_CONFIRM_NOT_REQUIRED",
            )
        approved = self._store.get_active_artifact(
            task_id, "approved_delivery_package"
        )
        approved_content = (
            approved.get("content") if isinstance(approved, Mapping) else None
        )
        if approved is None or not isinstance(approved_content, Mapping):
            raise ControlConflict(
                "缺少当前批准交付包",
                code="PLATFORM_RETRY_APPROVED_PACKAGE_MISSING",
            )
        try:
            payload_hash = platform_fill_payload_hash(approved_content, platform)
        except ValueError as exc:
            raise ControlConflict(
                "当前批准包缺少可重试的平台填充载荷",
                code="PLATFORM_RETRY_APPROVED_PACKAGE_INVALID",
            ) from exc

        current_operations: list[Mapping[str, Any]] = []
        for operation in self._store.list_tool_operations(task_id):
            metadata = operation.get("request_metadata")
            if not isinstance(metadata, Mapping):
                continue
            targets = metadata.get("target_platforms")
            belongs_to_platform = bool(
                metadata.get("platform") == platform
                or (
                    isinstance(targets, Sequence)
                    and not isinstance(targets, (str, bytes))
                    and platform in targets
                )
            )
            if not all(
                (
                    operation.get("task_id") == task_id,
                    operation.get("stage_id") == "safe_fill",
                    operation.get("input_artifact_id")
                    == approved["artifact_id"],
                    operation.get("input_content_hash")
                    == approved["content_hash"],
                    belongs_to_platform,
                    metadata.get("approved_artifact_id")
                    == approved["artifact_id"],
                    metadata.get("approved_content_hash")
                    == approved["content_hash"],
                    metadata.get("platform_fill_payload_hash") == payload_hash,
                )
            ):
                continue
            current_operations.append(operation)
        operation = current_operations[-1] if current_operations else None

        filled = self._store.get_active_artifact(task_id, "filled_draft")
        filled_content = (
            filled.get("content") if isinstance(filled, Mapping) else None
        )
        if not (
            isinstance(filled_content, Mapping)
            and filled_content.get("approved_artifact_id")
            == approved["artifact_id"]
            and filled_content.get("approved_content_hash")
            == approved["content_hash"]
        ):
            filled = None
            filled_content = None

        verification = self._store.get_active_artifact(
            task_id, "fill_verification"
        )
        verification_content = (
            verification.get("content")
            if isinstance(verification, Mapping)
            else None
        )
        if not (
            isinstance(verification_content, Mapping)
            and verification_content.get("approved_artifact_id")
            == approved["artifact_id"]
            and verification_content.get("approved_content_hash")
            == approved["content_hash"]
            and (
                filled is None
                or verification_content.get("filled_artifact_id")
                == filled["artifact_id"]
            )
        ):
            verification = None
            verification_content = None

        cards = build_platform_cards(
            target_platforms=[platform],
            approved_package=approved,
            filled_draft=(
                dict(filled_content)
                if isinstance(filled_content, Mapping)
                else {}
            ),
            fill_verification=(
                dict(verification_content)
                if isinstance(verification_content, Mapping)
                else {}
            ),
            operations=current_operations,
            filled_artifact_id=(
                filled["artifact_id"] if isinstance(filled, Mapping) else ""
            ),
        )
        card = cards[0] if cards else {}
        if not (
            isinstance(operation, Mapping)
            and card.get("status") == "unverified"
            and card.get("recommendedAction") == "confirm_body_missing"
            and card.get("operationId") == operation.get("operation_id")
        ):
            raise ControlConflict(
                "当前没有可确认的百家号待核验填充操作",
                code="PLATFORM_BODY_MISSING_CONFIRM_NOT_REQUIRED",
            )
        return {
            "approved": approved,
            "filled": filled,
            "verification": verification,
            "operation": operation,
            "platform_fill_payload_hash": payload_hash,
        }

    def confirm_platform_body_missing(
        self, task_id: str, *, platform: str, evidence: str
    ) -> dict[str, Any]:
        """人工声明百家号标题正确且正文为空，授权一次现场复核重试。"""

        from tax_agents.platform_fill_keys import platform_retry_operation_key

        platform = self._normalize_target_platforms([platform])[0]
        if not isinstance(evidence, str) or not evidence.strip():
            raise ValueError("确认说明必须为非空字符串")
        with self._task_execution_lock(task_id), self._store.transaction():
            task = self._store.get_task(task_id)
            if task["current_stage"] not in {"safe_fill", "fill_verify"} or task[
                "status"
            ] not in {"blocked", "needs_revision"}:
                raise ControlConflict(
                    "仅安全预填或待人工核验阶段可以确认百家号正文缺失",
                    code="PLATFORM_RETRY_NOT_AVAILABLE",
                )
            if platform not in task["target_platforms"]:
                raise ControlConflict(
                    "平台不属于当前任务",
                    code="PLATFORM_RETRY_TARGET_INVALID",
                )
            context = self._body_missing_platform_fill_context(task, platform)
            approved = context["approved"]
            operation = context["operation"]
            filled = context["filled"]
            verification = context["verification"]
            parent_ids = [approved["artifact_id"]]
            if filled is not None:
                parent_ids.append(filled["artifact_id"])
            if verification is not None:
                parent_ids.append(verification["artifact_id"])
            confirmation = self._store.save_artifact(
                task_id,
                "platform_fill_retry_confirmation",
                content={
                    "confirmation_kind": "body_missing",
                    "platform": platform,
                    "evidence": evidence.strip(),
                    "confirmed_by": self._user_actor_id,
                    "approved_artifact_id": approved["artifact_id"],
                    "approved_content_hash": approved["content_hash"],
                    "platform_fill_payload_hash": context[
                        "platform_fill_payload_hash"
                    ],
                    "operation_id": operation["operation_id"],
                    "operation_key": operation["operation_key"],
                    "confirmed_editor_state": {
                        "title_status": "matches",
                        "body_status": "empty",
                    },
                    **(
                        {"source_filled_artifact_id": filled["artifact_id"]}
                        if filled is not None
                        else {}
                    ),
                    **(
                        {
                            "source_fill_verification_artifact_id": verification[
                                "artifact_id"
                            ]
                        }
                        if verification is not None
                        else {}
                    ),
                },
                producer_stage="safe_fill",
                producer_agent="human",
                parent_ids=parent_ids,
            )
            if verification is not None:
                self._store.set_artifact_status(
                    verification["artifact_id"], "stale"
                )
            if task["current_stage"] != "safe_fill" or task["status"] != "needs_revision":
                task = self._store.update_task(
                    task_id,
                    expected_revision=task["revision"],
                    status="needs_revision",
                    current_stage="safe_fill",
                )
            self._store.append_event(
                task_id,
                "control.platform_body_missing_retry_confirmed",
                {
                    "platform": platform,
                    "confirmation_artifact_id": confirmation["artifact_id"],
                    "approved_artifact_id": approved["artifact_id"],
                    "operation_id": operation["operation_id"],
                    "operation_key": platform_retry_operation_key(
                        task_id, approved, platform, confirmation["artifact_id"]
                    ),
                },
                actor=self._user_actor_id,
            )
            return {
                "confirmation": confirmation,
                "task": self._public_task(task),
                "view": self.get_task_view(task_id),
            }

    def confirm_platform_verification(
        self, task_id: str, *, platform: str, evidence: str
    ) -> dict[str, Any]:
        """Record a human readback bound to the pending verification operation."""
        platform = self._normalize_target_platforms([platform])[0]
        if not isinstance(evidence, str) or not evidence.strip():
            raise ValueError("确认说明必须为非空字符串")
        with self._task_execution_lock(task_id):
            task = self._store.get_task(task_id)
            if task["current_stage"] != "fill_verify" or task["status"] not in {
                "blocked",
                "needs_revision",
            }:
                raise ControlConflict(
                    "仅待人工核验的填充验证可以确认平台内容一致",
                    code="PLATFORM_VERIFY_CONFIRM_NOT_AVAILABLE",
                )
            if platform not in task["target_platforms"]:
                raise ControlConflict(
                    "平台不属于当前任务",
                    code="PLATFORM_VERIFY_CONFIRM_TARGET_INVALID",
                )
            context = self._pending_platform_verification_context(task, platform)
            approved = context["approved"]
            filled = context["filled"]
            pending = context["pending"]
            existing_confirmation = self._store.get_active_artifact(
                task_id, "platform_verification_confirmation"
            )
            existing_content = (
                existing_confirmation.get("content")
                if isinstance(existing_confirmation, Mapping)
                else None
            )
            existing_confirmations = (
                existing_content.get("confirmations")
                if isinstance(existing_content, Mapping)
                and existing_content.get("approved_artifact_id")
                == approved["artifact_id"]
                and existing_content.get("approved_content_hash")
                == approved["content_hash"]
                and existing_content.get("filled_artifact_id")
                == filled["artifact_id"]
                else None
            )
            confirmations = (
                deepcopy(dict(existing_confirmations))
                if isinstance(existing_confirmations, Mapping)
                else {}
            )
            confirmations[platform] = {
                "platform": platform,
                "evidence": evidence.strip(),
                "verification_source": "human",
                "approved_artifact_id": approved["artifact_id"],
                "approved_content_hash": approved["content_hash"],
                "platform_fill_payload_hash": context[
                    "platform_fill_payload_hash"
                ],
                "operation_id": context["operation_id"],
                "operation_key": context["operation_key"],
                "target_ref": context["target_ref"],
                "source_pending_verification_id": pending["artifact_id"],
                "confirmed_by": self._user_actor_id,
            }
            confirmation = self._store.save_artifact(
                task_id,
                "platform_verification_confirmation",
                content={
                    "verification_source": "human",
                    "approved_artifact_id": approved["artifact_id"],
                    "approved_content_hash": approved["content_hash"],
                    "filled_artifact_id": filled["artifact_id"],
                    "confirmations": confirmations,
                },
                producer_stage="fill_verify",
                producer_agent="human",
                parent_ids=[
                    approved["artifact_id"],
                    filled["artifact_id"],
                    pending["artifact_id"],
                    *(
                        [existing_confirmation["artifact_id"]]
                        if isinstance(existing_confirmation, Mapping)
                        else []
                    ),
                ],
            )
            if task["status"] != "needs_revision":
                task = self._store.update_task(
                    task_id,
                    expected_revision=task["revision"],
                    status="needs_revision",
                    current_stage="fill_verify",
                )
            self._store.append_event(
                task_id,
                "control.platform_verification_confirmed",
                {
                    "platform": platform,
                    "confirmation_artifact_id": confirmation["artifact_id"],
                    "source_pending_verification_id": pending["artifact_id"],
                    "operation_id": context["operation_id"],
                },
                actor=self._user_actor_id,
            )
            return {
                "confirmation": confirmation,
                "task": self._public_task(task),
                "view": self.get_task_view(task_id),
            }

    def _draft_recovery_source(self, task_id: str, platform: str) -> dict[str, Any]:
        task = self._store.get_task(task_id)
        gates = [gate for gate in self._store.list_gate_instances(task_id, "open")
                 if gate["stage_id"] == "manual_publish_gate"]
        if task["current_stage"] != "manual_publish_gate" or len(gates) != 1:
            raise ControlConflict("仅当前开放总审可恢复原草稿", code="DRAFT_RECOVERY_NOT_AVAILABLE")
        if platform not in task["target_platforms"]:
            raise ControlConflict("平台不属于当前任务", code="DRAFT_RECOVERY_TARGET_INVALID")
        published = self._store.get_active_artifact(task_id, "manual_publish_confirmation")
        published_content = published.get("content") if isinstance(published, Mapping) else None
        if isinstance(published_content, Mapping) and platform in (published_content.get("published_works") or {}):
            raise ControlConflict("已发布平台不可恢复草稿", code="DRAFT_RECOVERY_ALREADY_PUBLISHED")
        approved = self._store.get_active_artifact(task_id, "approved_delivery_package")
        filled = self._store.get_active_artifact(task_id, "filled_draft")
        fv = self._store.get_active_artifact(task_id, "fill_verification")
        if (not isinstance(fv, Mapping) or not Orchestrator._fill_verification_is_current(
                approved=approved, filled=filled, verification=fv)):
            raise ControlConflict("总审缺少当前完整批准与填充验收链", code="DRAFT_RECOVERY_SOURCE_INVALID")
        gate = gates[0]
        if (gate["execution_epoch"] != task["execution_epoch"]
                or not {approved["artifact_id"], filled["artifact_id"], fv["artifact_id"]}.issubset(
                    gate["required_artifact_ids"])):
            raise ControlConflict("总审绑定与当前产物不一致", code="DRAFT_RECOVERY_GATE_CHANGED")
        content = filled["content"]
        operations = {}
        for target in task["target_platforms"]:
            key = (content.get("operation_keys") or {}).get(target)
            try:
                operation = self._store.get_tool_operation(key)
            except (KeyError, TypeError) as exc:
                raise ControlConflict("缺少原平台成功操作", code="DRAFT_RECOVERY_OPERATION_INVALID") from exc
            metadata = operation.get("request_metadata") or {}
            if (operation["task_id"] != task_id or operation["stage_id"] != "safe_fill"
                    or operation["status"] not in {"applied", "reconciled"}
                    or operation["input_artifact_id"] != approved["artifact_id"]
                    or operation["input_content_hash"] != approved["content_hash"]
                    or metadata.get("platform") != target or metadata.get("target_platforms") != [target]
                    or metadata.get("approved_artifact_id") != approved["artifact_id"]
                    or metadata.get("approved_content_hash") != approved["content_hash"]
                    or metadata.get("platform_fill_payload_hash") != platform_fill_payload_hash(approved["content"], target)
                    or (content.get("operation_ids") or {}).get(target) != operation["operation_id"]):
                raise ControlConflict("原操作未绑定当前批准载荷", code="DRAFT_RECOVERY_OPERATION_INVALID")
            operations[target] = operation
        return {"task": task, "approved": approved, "filled": filled, "verification": fv,
                "gate": gate, "operations": operations,
                "published_platforms": sorted(published_content.get("published_works") or {}) if isinstance(published_content, Mapping) else []}

    @staticmethod
    def _draft_recovery_source_ref(source: Mapping[str, Any]) -> dict[str, Any]:
        return {"execution_epoch": source["task"]["execution_epoch"],
                "task_revision": source["task"]["revision"],
                "published_platforms": source["published_platforms"],
                "gate_instance_id": source["gate"]["gate_instance_id"],
                "gate_required_artifacts": source["gate"]["required_artifacts"],
                **{f"{name}_{field}": source[key][field] for name, key in (
                    ("approved", "approved"), ("filled", "filled"), ("verification", "verification"))
                   for field in ("artifact_id", "content_hash")}}

    def _assert_publish_gate_recovery_current(
        self, task_id: str, parents: Sequence[Mapping[str, Any]],
    ) -> None:
        """A recovery admission invalidates confirmation of its source FV.

        Finished per-platform reads still cannot certify the other platforms.
        The existing aggregate path creates a different FV and a different
        gate; historical audits of the replaced FV do not block that gate.
        Call inside the same store transaction as recording the decision.
        """
        verification_ids = {parent["artifact_id"] for parent in parents
                            if parent.get("artifact_type") == "fill_verification"}
        if not verification_ids:
            return
        for audit in self._store.list_artifacts(task_id, artifact_type="draft_recovery_audit"):
            content = audit.get("content")
            source = content.get("source") if isinstance(content, Mapping) else None
            source_id = source.get("verification_artifact_id") if isinstance(source, Mapping) else None
            parent_ids = audit.get("parent_ids")
            linked_parent = (isinstance(parent_ids, list)
                             and any(artifact_id in verification_ids for artifact_id in parent_ids))
            if source_id in verification_ids or linked_parent:
                raise ControlConflict(
                    "原草稿已进入恢复核查，须完成全部平台新回读并打开新版总审后再确认",
                    code="DRAFT_RECOVERY_REQUIRED",
                )

    @staticmethod
    def _draft_recovery_unresolved_navigation(
        audits: list[dict[str, Any]], *, platform: str, operation_key: str,
    ) -> bool:
        """A new batch/context cannot replay an uncertain platform-state action.

        Each request has an admitted and possibly finished version. The latter
        supersedes its own admission only. Pure reads and binding CAS are not
        navigation, and an unknown read cannot clear an earlier uncertain click.
        """
        locating_modes = {"open_draft_manager", "restore_pending", "select_existing_draft", "repair_duplicate_body", "search_existing_draft"}
        latest: dict[str, Mapping[str, Any]] = {}
        for audit in audits:
            entry = audit.get("content")
            if (isinstance(entry, Mapping) and entry.get("platform") == platform
                    and entry.get("operation_key") == operation_key and entry.get("mode") in locating_modes):
                latest[str(entry.get("request_id") or audit["artifact_id"])] = entry
        for entry in latest.values():
            if entry.get("phase") != "finished":
                return True
            result = entry.get("result")
            if not isinstance(result, Mapping):
                return True
            if result.get("status") == "located":
                continue
            # This finished path never dispatched the locator: only the earlier
            # binding-introspection read ran. A crash during admission, however,
            # cannot establish that fact and remains blocked above.
            if (entry.get("session_id") is None
                    and result.get("reason") == "binding_introspection_unavailable"):
                continue
            if (result.get("navigation_attempted") is False
                    and not any(result.get(flag) is True for flag in (
                        "restore_state_change_attempted", "body_repair_attempted", "search_attempted"))):
                continue
            # Missing attempt flags include transport/lease errors: the action
            # may already have run. No automatic clear exists without evidence
            # that establishes what happened to that particular action.
            return True
        return False

    @staticmethod
    def _fresh_draft_recovery_verification(
        result: Any, request: Mapping[str, Any], session_id: str,
    ) -> bool:
        if not isinstance(result, Mapping):
            return False
        platform = request["target_platforms"][0]
        assistant = result.get("assistant")
        platforms = result.get("platform_results")
        entry = platforms.get(platform) if isinstance(platforms, Mapping) else None
        media = entry.get("media_verification") if isinstance(entry, Mapping) else None
        required_ids = [asset.get("asset_id") for asset in request["approved_delivery_package"].get("media_assets", [])
                        if (asset.get("platform") or asset.get("platform_id")) == platform]
        return bool(
            result.get("status") == "verified" and result.get("verification_mode") == "editor_content"
            and result.get("expected_content_hash") == request["expected_content_hash"]
            and result.get("actual_content_hash") == request["expected_content_hash"]
            and result.get("target_ref") == request["target_ref"]
            and isinstance(assistant, Mapping) and assistant.get("session_id") == session_id
            and isinstance(assistant.get("page_bindings"), Mapping)
            and set(assistant["page_bindings"]) == {platform} and bool(assistant["page_bindings"][platform])
            and isinstance(platforms, Mapping) and set(platforms) == {platform}
            and isinstance(entry, Mapping) and entry.get("text_status") == "matches"
            and entry.get("body_status") == "matches"
            and entry.get("title_status") in (("matches", "not_required") if platform == "toutiao_micro" else ("matches",))
            and isinstance(media, Mapping) and media.get("status") == "verified"
            and isinstance(media.get("required_asset_ids"), list) and isinstance(media.get("verified_asset_ids"), list)
            and sorted(media["required_asset_ids"]) == sorted(required_ids)
            and sorted(media["verified_asset_ids"]) == sorted(required_ids)
        )

    def recover_platform_draft(
        self, task_id: str, *, platform: str, mode: str, recovery_batch_id: str,
        expected_context_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Recover and freshly read an original draft; never upload or confirm publication."""
        platform = self._normalize_target_platforms([platform])[0]
        locating = mode in {"open_draft_manager", "restore_pending", "select_existing_draft", "repair_duplicate_body", "search_existing_draft"}
        if (mode not in {"inspect", "open_draft_manager", "restore_pending", "select_existing_draft", "repair_duplicate_body", "search_existing_draft", "recover"}
                or (mode in {"select_existing_draft", "repair_duplicate_body"} and platform != "bilibili")
                or (mode == "search_existing_draft" and platform != "wechat")
                or not isinstance(recovery_batch_id, str)
                or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", recovery_batch_id) is None
                or (locating and (not isinstance(expected_context_sha256, str)
                    or re.fullmatch(r"[0-9a-f]{64}", expected_context_sha256) is None))
                or (not locating and expected_context_sha256 is not None)):
            raise ControlConflict("草稿恢复模式或上下文参数无效", code="DRAFT_RECOVERY_REQUEST_INVALID")
        request_id = sha256(json.dumps([task_id, platform, mode, recovery_batch_id, expected_context_sha256],
                                     separators=(",", ":")).encode()).hexdigest()
        with self._task_execution_lock(task_id):
            # Serialize source/gate validation and durable admission with user
            # gate decisions. No confirmation can slip between those steps.
            # Release this transaction before any browser/outbound operation.
            with self._store.transaction():
                source = self._draft_recovery_source(task_id, platform)
                ref = self._draft_recovery_source_ref(source)
                audits = self._store.list_artifacts(task_id, artifact_type="draft_recovery_audit")
                previous = next((audit for audit in reversed(audits) if audit["content"].get("request_id") == request_id), None)
                if previous is not None:
                    old_ref = previous["content"]["source"]
                    if any(old_ref[field] != ref[field] for field in (
                        "execution_epoch", "approved_artifact_id", "approved_content_hash", "filled_artifact_id", "filled_content_hash")):
                        raise ControlConflict("恢复批次原批准输入已变化", code="DRAFT_RECOVERY_BATCH_STALE")
                    return {"audit": previous, "aggregate_status": "verified" if source["verification"]["content"].get(
                        "recovery_batch_id") == recovery_batch_id else "pending", "idempotent": True}
                if locating and self._draft_recovery_unresolved_navigation(
                    audits, platform=platform, operation_key=source["operations"][platform]["operation_key"],
                ):
                    raise ControlConflict(
                        "原草稿定位动作结果未明，换批次或上下文不会重放；请先独立核查原动作及现有草稿",
                        code="DRAFT_RECOVERY_NAVIGATION_IN_DOUBT",
                    )
                coordinator = self._browser_coordinator
                if not callable(getattr(coordinator, "verify_draft", None)):
                    raise ControlUnavailable("浏览器协调服务不可用", code="BROWSER_COORDINATOR_UNAVAILABLE")
                operation = source["operations"][platform]
                base = {"task_id": task_id, "execution_epoch": source["task"]["execution_epoch"],
                        "operation_key": operation["operation_key"], "target_platforms": [platform],
                        "approved_artifact_id": source["approved"]["artifact_id"],
                        "expected_content_hash": source["approved"]["content_hash"]}
                # Persist admission before any outbound request. An interrupted
                # or result-unknown attempt cannot silently dispatch again.
                self._store.save_artifact(task_id, "draft_recovery_audit", content={
                    "request_id": request_id, "platform": platform, "mode": mode,
                    "recovery_batch_id": recovery_batch_id, "session_id": None, "source": ref,
                    "operation_id": operation["operation_id"], "operation_key": operation["operation_key"],
                    "phase": "admitted", "completed": False,
                    "result": {"status": "unknown", "reason": "execution_in_flight_or_result_unknown"}},
                    producer_stage="fill_verify", producer_agent="publishing_operator",
                    parent_ids=[source["approved"]["artifact_id"], source["filled"]["artifact_id"], source["verification"]["artifact_id"]])

            def dispatch_once(payload: dict[str, Any]) -> Any:
                try:
                    return coordinator.verify_draft(payload)
                except Exception as exc:
                    code = str(getattr(exc, "code", "ASSISTANT_RESULT_UNKNOWN"))
                    return {"status": "unknown", "reason": "assistant_result_unknown",
                            "error_code": code if re.fullmatch(r"[A-Z0-9_.:-]{1,96}", code) else "ASSISTANT_RESULT_UNKNOWN"}

            introspection = dispatch_once({**base, "draft_binding_recovery": True,
                                                     "binding_introspection_only": True})
            assistant = introspection.get("assistant") if isinstance(introspection, Mapping) else None
            session_id = assistant.get("session_id") if isinstance(assistant, Mapping) else None
            pages = assistant.get("page_bindings") if isinstance(assistant, Mapping) else None
            old_sha = introspection.get("old_binding_sha256") if isinstance(introspection, Mapping) else None
            usable = (isinstance(introspection, Mapping) and introspection.get("status") == "observed"
                      and isinstance(session_id, str) and bool(session_id)
                      and isinstance(pages, Mapping) and set(pages) == {platform}
                      and isinstance(pages[platform], str) and bool(pages[platform])
                      and isinstance(old_sha, str) and re.fullmatch(r"[0-9a-f]{64}", old_sha) is not None)
            result, verification, completed = {"status": "unknown", "reason": "binding_introspection_unavailable"}, None, False
            if usable:
                request = {**base, "draft_binding_recovery": True,
                           "approved_delivery_package": source["approved"]["content"],
                           "expected_old_binding_sha256": old_sha, "new_session_id": session_id,
                           "new_target_id": pages[platform], "recovery_id": f"api-recovery:{request_id}"}
                if mode == "inspect":
                    request["inspection_only"] = True
                elif locating:
                    request.update(locator_mode=mode, expected_context_sha256=expected_context_sha256)
                result = dispatch_once(request)
                if mode == "recover" and isinstance(result, Mapping) and result.get("status") == "recovered":
                    fresh_request = {**base, "approved_delivery_package": source["approved"]["content"],
                                     "target_ref": source["filled"]["content"]["target_refs"][platform]}
                    verification = dispatch_once(fresh_request)
                    completed = self._fresh_draft_recovery_verification(verification, fresh_request, session_id)
            content = {"request_id": request_id, "platform": platform, "mode": mode,
                       "recovery_batch_id": recovery_batch_id, "session_id": session_id, "source": ref,
                       "operation_id": operation["operation_id"], "operation_key": operation["operation_key"],
                       "introspection": introspection, "result": result, "verification": verification,
                       "completed": completed, "phase": "finished",
                       "observed_at": datetime.now(timezone.utc).isoformat()}
            with self._store.transaction():
                try:
                    current = self._draft_recovery_source(task_id, platform)
                    current_ref = self._draft_recovery_source_ref(current)
                except ControlConflict:
                    current_ref = None
                if current_ref != ref:
                    content.update(completed=False, stale=True)
                audit = self._store.save_artifact(task_id, "draft_recovery_audit", content=content,
                    producer_stage="fill_verify", producer_agent="publishing_operator",
                    parent_ids=[source["approved"]["artifact_id"], source["filled"]["artifact_id"],
                                source["verification"]["artifact_id"]])
                candidates = {}
                for item in [*audits, audit]:
                    entry = item["content"]
                    if (entry.get("recovery_batch_id") == recovery_batch_id and entry.get("session_id") == session_id
                            and entry.get("source") == ref):
                        candidates[entry["platform"]] = item
                full = (current_ref == ref and set(candidates) == set(source["task"]["target_platforms"])
                        and all(item["content"].get("mode") == "recover" and item["content"].get("completed") is True
                                for item in candidates.values()))
                new_gate, new_fv = None, None
                if full:
                    new_content = {"status": "verified", "verified": True, "target_ref": "platform-drafts",
                        "approved_artifact_id": source["approved"]["artifact_id"],
                        "approved_content_hash": source["approved"]["content_hash"],
                        "actual_content_hash": source["approved"]["content_hash"],
                        "filled_artifact_id": source["filled"]["artifact_id"], "recovery_batch_id": recovery_batch_id,
                        "browser_session_id": session_id, "verification_mode": "fresh_recovered_platform_operations",
                        "platform_results": {p: item["content"]["verification"]["platform_results"][p] for p, item in candidates.items()},
                        "operation_ids": {p: item["content"]["operation_id"] for p, item in candidates.items()},
                        "operation_keys": {p: item["content"]["operation_key"] for p, item in candidates.items()},
                        "target_refs": {p: item["content"]["verification"]["target_ref"] for p, item in candidates.items()},
                        "recovery_audit_ids": [item["artifact_id"] for item in candidates.values()]}
                    new_fv = self._store.save_artifact(task_id, "fill_verification", content=new_content,
                        producer_stage="fill_verify", producer_agent="publishing_operator",
                        parent_ids=[source["approved"]["artifact_id"], source["filled"]["artifact_id"],
                                    source["verification"]["artifact_id"], *new_content["recovery_audit_ids"]])
                    self._store.cancel_gate_instance(source["gate"]["gate_instance_id"])
                    workflow = load_workflow_runtime(source["task"]["workflow_snapshot"])
                    new_gate = self._store.open_gate_instance(task_id,
                        gate_id=workflow.gates_by_stage["manual_publish_gate"].id, stage_id="manual_publish_gate",
                        execution_epoch=source["task"]["execution_epoch"], required_artifact_ids=[
                            source["approved"]["artifact_id"], source["filled"]["artifact_id"], new_fv["artifact_id"]])
            return {"audit": audit, "aggregate_status": "verified" if full else "pending",
                    "verification": new_fv, "gate": new_gate, "idempotent": False}

    def confirm_platform_draft_filled(
        self, task_id: str, *, platform: str, evidence: str
    ) -> dict[str, Any]:
        """用人工编辑器核对证据收口结果不确定的写入，绝不重放填充。"""
        platform = self._normalize_target_platforms([platform])[0]
        if not isinstance(evidence, str) or not evidence.strip():
            raise ValueError("确认说明必须为非空字符串")
        with self._task_execution_lock(task_id), self._store.transaction():
            task = self._store.get_task(task_id)
            if task["current_stage"] not in {
                "safe_fill",
                "fill_verify",
                "manual_publish_gate",
            }:
                raise ControlConflict(
                    "当前阶段不能确认平台草稿已填充",
                    code="PLATFORM_FILL_CONFIRM_NOT_AVAILABLE",
                )
            if platform not in task["target_platforms"]:
                raise ControlConflict(
                    "平台不属于当前任务",
                    code="PLATFORM_FILL_CONFIRM_TARGET_INVALID",
                )
            approved = self._store.get_active_artifact(
                task_id, "approved_delivery_package"
            )
            if approved is None:
                raise ControlConflict(
                    "缺少当前批准交付包",
                    code="PLATFORM_FILL_CONFIRM_APPROVED_PACKAGE_MISSING",
                )
            try:
                payload_hash = platform_fill_payload_hash(
                    approved["content"], platform
                )
            except ValueError as exc:
                raise ControlConflict(
                    "当前批准包缺少可确认的平台填充载荷",
                    code="PLATFORM_FILL_CONFIRM_APPROVED_PACKAGE_INVALID",
                ) from exc
            matching_operations = [
                operation
                for operation in self._store.list_tool_operations(task_id)
                if operation.get("stage_id") == "safe_fill"
                and operation.get("input_artifact_id") == approved["artifact_id"]
                and operation.get("input_content_hash") == approved["content_hash"]
                and isinstance(operation.get("request_metadata"), Mapping)
                and operation["request_metadata"].get("platform") == platform
                and operation["request_metadata"].get("target_platforms")
                == [platform]
                and operation["request_metadata"].get("approved_artifact_id")
                == approved["artifact_id"]
                and operation["request_metadata"].get("approved_content_hash")
                == approved["content_hash"]
                and operation["request_metadata"].get(
                    "platform_fill_payload_hash"
                )
                == payload_hash
                and isinstance(operation.get("error"), Mapping)
                and operation["error"].get("code")
                in UNCERTAIN_FILL_CONFIRMATION_CODES
                and (
                    operation.get("status") == "executing"
                    or (
                        operation.get("status") == "blocked"
                        and operation["error"].get("code")
                        == "RECOVERY_NOT_CONFIRMED"
                    )
                )
            ]
            if not matching_operations:
                raise ControlConflict(
                    "该平台没有可由人工证据收口的结果不确定操作",
                    code="PLATFORM_FILL_CONFIRM_NOT_REQUIRED",
                )
            operation = matching_operations[-1]
            source_error_code = operation["error"]["code"]
            source_operation_status = operation["status"]
            source_probe = (
                operation.get("probe")
                if isinstance(operation.get("probe"), Mapping)
                else {}
            )
            script_platform = {
                "channels": "shipinhao",
                "kuaishou": "kuaishou_video",
                "bilibili": "bilibili_video",
            }.get(platform, platform)
            source_target_ref = source_probe.get("target_ref")
            target_ref = (
                source_target_ref.strip()
                if isinstance(source_target_ref, str) and source_target_ref.strip()
                else f"chrome-9245:{script_platform}"
            )
            confirmation = self._store.save_artifact(
                task_id,
                "platform_fill_confirmation",
                content={
                    "platform": platform,
                    "evidence": evidence.strip(),
                    "confirmed_by": self._user_actor_id,
                    "approved_artifact_id": approved["artifact_id"],
                    "approved_content_hash": approved["content_hash"],
                    "platform_fill_payload_hash": payload_hash,
                    "operation_id": operation["operation_id"],
                    "operation_key": operation["operation_key"],
                    "target_ref": target_ref,
                    "source_operation_status": source_operation_status,
                    "source_error_code": source_error_code,
                },
                producer_stage="safe_fill",
                producer_agent="human",
                parent_ids=[approved["artifact_id"]],
            )
            probe = {
                "status": "matches",
                "target_ref": target_ref,
                "content_hash": approved["content_hash"],
                "platform_results": {
                    platform: {
                        "status": "matches",
                        "target_ref": target_ref,
                        "verification_status": "human_editor_confirmed",
                        "verification_mode": "human_editor_confirmation",
                        "confirmation_artifact_id": confirmation["artifact_id"],
                    }
                },
                "verification_mode": "human_editor_confirmation",
            }
            actor_context = self._authority.issue("tool:safe-fill", "tool")
            try:
                if operation["status"] == "blocked":
                    operation = self._store.reopen_prewrite_blocked_tool_operation(
                        operation["operation_id"],
                        actor_context=actor_context,
                        allowed_codes={"RECOVERY_NOT_CONFIRMED"},
                    )
                reconciled = self._store.complete_tool_operation(
                    operation["operation_id"],
                    outcome="reconciled",
                    probe=probe,
                    actor_context=actor_context,
                )
            except Exception:
                self._store.set_artifact_status(
                    confirmation["artifact_id"], "stale"
                )
                raise

            previous = self._store.get_active_artifact(task_id, "filled_draft")
            previous_content = (
                deepcopy(previous["content"])
                if isinstance(previous, dict)
                and isinstance(previous.get("content"), dict)
                and previous["content"].get("approved_artifact_id")
                == approved["artifact_id"]
                and previous["content"].get("approved_content_hash")
                == approved["content_hash"]
                else {}
            )
            platform_results = previous_content.get("platform_results")
            platform_results = (
                deepcopy(platform_results) if isinstance(platform_results, dict) else {}
            )
            platform_results[platform] = {
                "status": "filled",
                "target_ref": target_ref,
                "verification_status": "human_editor_confirmed",
                "verification_mode": "human_editor_confirmation",
                "confirmation_artifact_id": confirmation["artifact_id"],
            }
            incomplete = previous_content.get("incomplete_platforms")
            incomplete = deepcopy(incomplete) if isinstance(incomplete, dict) else {}
            incomplete.pop(platform, None)

            operation_ids = previous_content.get("operation_ids")
            operation_ids = (
                deepcopy(operation_ids) if isinstance(operation_ids, dict) else {}
            )
            operation_ids[platform] = operation["operation_id"]
            operation_keys = previous_content.get("operation_keys")
            operation_keys = (
                deepcopy(operation_keys) if isinstance(operation_keys, dict) else {}
            )
            operation_keys[platform] = operation["operation_key"]
            target_refs = previous_content.get("target_refs")
            target_refs = (
                deepcopy(target_refs) if isinstance(target_refs, dict) else {}
            )
            target_refs[platform] = target_ref

            filled_content = {
                **previous_content,
                "status": "partial" if incomplete else "filled",
                "recovery": "per_platform_operations",
                "target_ref": "platform-drafts",
                "approved_artifact_id": approved["artifact_id"],
                "approved_content_hash": approved["content_hash"],
                "platform_results": platform_results,
                "operation_ids": operation_ids,
                "operation_keys": operation_keys,
                "target_refs": target_refs,
                "verification_mode": "per_platform_operations",
            }
            for singleton_field in ("operation_id", "operation_key"):
                filled_content.pop(singleton_field, None)
            if incomplete:
                filled_content["incomplete_platforms"] = incomplete
            else:
                filled_content.pop("incomplete_platforms", None)
            filled = self._store.save_artifact(
                task_id,
                "filled_draft",
                content=filled_content,
                producer_stage="safe_fill",
                producer_agent="publishing_operator",
                parent_ids=[
                    approved["artifact_id"],
                    *(
                        [previous["artifact_id"]]
                        if isinstance(previous, dict)
                        else []
                    ),
                    confirmation["artifact_id"],
                ],
            )
            cancelled_gate_ids: list[str] = []
            for gate_instance in self._store.list_gate_instances(task_id, "open"):
                if gate_instance["stage_id"] != "manual_publish_gate":
                    continue
                cancelled = self._store.cancel_gate_instance(
                    gate_instance["gate_instance_id"]
                )
                cancelled_gate_ids.append(cancelled["gate_instance_id"])
            invalidated_artifact_ids: list[str] = []
            active_verification = self._store.get_active_artifact(
                task_id, "fill_verification"
            )
            if active_verification is not None:
                invalidated = self._store.set_artifact_status(
                    active_verification["artifact_id"], "stale"
                )
                invalidated_artifact_ids.append(invalidated["artifact_id"])
            active_supervision = self._store.get_active_artifact(
                task_id, "supervision_report"
            )
            if (
                active_supervision is not None
                and active_supervision.get("producer_stage") == "fill_verify"
            ):
                invalidated = self._store.set_artifact_status(
                    active_supervision["artifact_id"], "stale"
                )
                invalidated_artifact_ids.append(invalidated["artifact_id"])
            task = self._store.get_task(task_id)
            if (
                task["current_stage"] != "safe_fill"
                or task["status"] in {"blocked", "waiting_human"}
            ):
                task = self._store.update_task(
                    task_id,
                    expected_revision=task["revision"],
                    status="needs_revision",
                    current_stage="safe_fill",
                )
            self._store.append_event(
                task_id,
                "control.platform_fill_confirmed",
                {
                    "platform": platform,
                    "operation_id": operation["operation_id"],
                    "confirmation_artifact_id": confirmation["artifact_id"],
                    "filled_artifact_id": filled["artifact_id"],
                    "cancelled_gate_ids": cancelled_gate_ids,
                    "invalidated_artifact_ids": invalidated_artifact_ids,
                },
                actor=self._user_actor_id,
            )
            return {
                "task": self._public_task(task),
                "confirmation": confirmation,
                "operation": reconciled,
                "filled_draft": filled,
                "cancelled_gate_ids": cancelled_gate_ids,
                "invalidated_artifact_ids": invalidated_artifact_ids,
            }

    def skip_platform_fill(
        self, task_id: str, *, platform: str, reason: str
    ) -> dict[str, Any]:
        """记录逐平台人工跳过授权，不执行、重放或伪造任何外部写入。"""
        platform = self._normalize_target_platforms([platform])[0]
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("跳过原因必须为非空字符串")
        normalized_reason = reason.strip()
        if len(normalized_reason) > 500:
            raise ValueError("跳过原因不能超过 500 个字符")
        with self._task_execution_lock(task_id), self._store.transaction():
            task = self._store.get_task(task_id)
            if task["current_stage"] not in {"safe_fill", "fill_verify"}:
                raise ControlConflict(
                    "仅安全预填或填充核验阶段可以跳过单个平台",
                    code="PLATFORM_FILL_SKIP_NOT_AVAILABLE",
                )
            if task["status"] not in {"ready", "blocked", "needs_revision"}:
                raise ControlConflict(
                    "当前任务状态不允许跳过单个平台",
                    code="PLATFORM_FILL_SKIP_STATUS_INVALID",
                )
            if platform not in task["target_platforms"]:
                raise ControlConflict(
                    "平台不属于当前任务",
                    code="PLATFORM_FILL_SKIP_TARGET_INVALID",
                )
            approved = self._store.get_active_artifact(
                task_id, "approved_delivery_package"
            )
            if approved is None:
                raise ControlConflict(
                    "缺少当前批准交付包，无法跳过平台填充",
                    code="PLATFORM_FILL_SKIP_APPROVED_PACKAGE_MISSING",
                )
            approved_content = approved.get("content")
            if not isinstance(approved_content, Mapping):
                raise ControlConflict(
                    "当前批准交付包无效",
                    code="PLATFORM_FILL_SKIP_APPROVED_PACKAGE_INVALID",
                )
            try:
                payload_hash = platform_fill_payload_hash(
                    approved_content, platform
                )
            except ValueError as exc:
                raise ControlConflict(
                    "当前批准包缺少该平台的填充载荷",
                    code="PLATFORM_FILL_SKIP_APPROVED_PACKAGE_INVALID",
                ) from exc

            existing_confirmation = self._store.get_active_artifact(
                task_id, "platform_fill_skip_confirmation"
            )
            existing_skips = current_platform_fill_skips(
                task=task,
                approved=approved,
                confirmation=existing_confirmation,
            )
            if platform in existing_skips:
                if existing_skips[platform]["reason"] != normalized_reason:
                    raise ControlConflict(
                        "该平台已经按另一原因跳过；重复请求不能刷新授权",
                        code="PLATFORM_FILL_SKIP_ALREADY_CONFIRMED",
                    )
                return {
                    "confirmation": existing_confirmation,
                    "task": self._public_task(task),
                    "view": self.get_task_view(task_id),
                    "idempotent": True,
                }

            filled_artifact = self._store.get_active_artifact(
                task_id, "filled_draft"
            )
            filled_content = (
                filled_artifact.get("content")
                if isinstance(filled_artifact, Mapping)
                else None
            )
            fill_verification_artifact = self._store.get_active_artifact(
                task_id, "fill_verification"
            )
            fill_verification = (
                fill_verification_artifact.get("content")
                if isinstance(fill_verification_artifact, Mapping)
                else {}
            )
            cards = build_platform_cards(
                target_platforms=task["target_platforms"],
                approved_package=approved,
                filled_draft=(
                    filled_content if isinstance(filled_content, Mapping) else {}
                ),
                fill_verification=(
                    fill_verification
                    if isinstance(fill_verification, Mapping)
                    else {}
                ),
                operations=self._store.list_tool_operations(task_id),
                filled_artifact_id=str(
                    filled_artifact.get("artifact_id")
                    if isinstance(filled_artifact, Mapping)
                    else ""
                ),
                skipped_platforms=tuple(existing_skips),
            )
            requested_card = next(
                card for card in cards if card["platform"] == platform
            )
            if requested_card["status"] in {"filled", "unverified"}:
                raise ControlConflict(
                    "该平台已经产生当前批准包的填充结果，不能改标为跳过",
                    code="PLATFORM_FILL_SKIP_ALREADY_COMPLETED",
                )

            updated_skips = deepcopy(existing_skips)
            updated_skips[platform] = {
                "platform": platform,
                "reason": normalized_reason,
                "confirmed_by": self._user_actor_id,
                "approved_artifact_id": approved["artifact_id"],
                "approved_content_hash": approved["content_hash"],
                "platform_fill_payload_hash": payload_hash,
            }
            parent_ids = [approved["artifact_id"]]
            if isinstance(existing_confirmation, Mapping) and existing_skips:
                parent_ids.append(existing_confirmation["artifact_id"])
            if (
                isinstance(filled_artifact, Mapping)
                and isinstance(filled_content, Mapping)
                and filled_content.get("approved_artifact_id")
                == approved["artifact_id"]
                and filled_content.get("approved_content_hash")
                == approved["content_hash"]
            ):
                parent_ids.append(filled_artifact["artifact_id"])
            confirmation = self._store.save_artifact(
                task_id,
                "platform_fill_skip_confirmation",
                content={
                    "approved_artifact_id": approved["artifact_id"],
                    "approved_content_hash": approved["content_hash"],
                    "target_platforms": list(task["target_platforms"]),
                    "skips": updated_skips,
                },
                producer_stage="safe_fill",
                producer_agent="human",
                parent_ids=parent_ids,
                evidence=(
                    {
                        "source": "explicit_platform_fill_skip",
                        "platform": platform,
                        "reason": normalized_reason,
                        "actor": self._user_actor_id,
                    },
                ),
            )
            invalidated_artifact_ids: list[str] = []
            if isinstance(fill_verification_artifact, Mapping):
                invalidated = self._store.set_artifact_status(
                    fill_verification_artifact["artifact_id"], "stale"
                )
                invalidated_artifact_ids.append(invalidated["artifact_id"])
            if task["current_stage"] != "safe_fill" or task["status"] != "needs_revision":
                task = self._store.update_task(
                    task_id,
                    expected_revision=task["revision"],
                    status="needs_revision",
                    current_stage="safe_fill",
                )
            self._store.append_event(
                task_id,
                "control.platform_fill_skipped",
                {
                    "platform": platform,
                    "reason": normalized_reason,
                    "confirmation_artifact_id": confirmation["artifact_id"],
                    "approved_artifact_id": approved["artifact_id"],
                    "invalidated_artifact_ids": invalidated_artifact_ids,
                },
                actor=self._user_actor_id,
            )
            return {
                "confirmation": confirmation,
                "task": self._public_task(task),
                "view": self.get_task_view(task_id),
                "idempotent": False,
                "invalidated_artifact_ids": invalidated_artifact_ids,
            }

    def retry_platform_fill(self, task_id: str, *, platform: str) -> dict[str, Any]:
        platform = self._normalize_target_platforms([platform])[0]
        with self._task_execution_lock(task_id):
            task = self._store.get_task(task_id)
            manual_publish = self._store.get_active_artifact(
                task_id, "manual_publish_confirmation"
            )
            if isinstance(manual_publish, Mapping):
                pub_content = manual_publish.get("content")
                if isinstance(pub_content, Mapping):
                    published_works = pub_content.get("published_works")
                    if isinstance(published_works, Mapping):
                        platform_record = published_works.get(platform)
                        if isinstance(platform_record, Mapping):
                            work_url = platform_record.get("work_url")
                            work_id = platform_record.get("work_id")
                            has_url = isinstance(work_url, str) and bool(work_url.strip())
                            has_id = isinstance(work_id, str) and bool(work_id.strip())
                            if has_url or has_id:
                                raise ControlConflict(
                                    "该平台已人工发布，不能重试填充",
                                    code="PLATFORM_ALREADY_PUBLISHED",
                                )
            approved = self._store.get_active_artifact(
                task_id, "approved_delivery_package"
            )
            confirmation = self._store.get_active_artifact(
                task_id, "platform_fill_retry_confirmation"
            )
            content = (
                confirmation.get("content")
                if isinstance(confirmation, Mapping)
                else None
            )
            parents = (
                confirmation.get("parent_ids")
                if isinstance(confirmation, Mapping)
                else None
            )
            confirmation_kind = (
                content.get("confirmation_kind")
                if isinstance(content, Mapping)
                else None
            )
            confirmed_editor_state = (
                content.get("confirmed_editor_state")
                if isinstance(content, Mapping)
                else None
            )
            if (
                task["current_stage"] != "safe_fill"
                or task["status"] != "needs_revision"
                or approved is None
                or not isinstance(content, Mapping)
                or content.get("platform") != platform
                or content.get("approved_artifact_id") != approved["artifact_id"]
                or content.get("approved_content_hash") != approved["content_hash"]
                or not isinstance(content.get("evidence"), str)
                or not content["evidence"].strip()
                or not isinstance(parents, list)
                or approved["artifact_id"] not in parents
                or confirmation_kind
                not in {None, "draft_empty", "cover_missing", "body_missing"}
                or (
                    confirmation_kind == "cover_missing"
                    and confirmed_editor_state
                    != {
                        "text_status": "matches",
                        "media_status": "missing",
                        "media_count": 0,
                    }
                )
                or (
                    confirmation_kind == "body_missing"
                    and (
                        platform != "baijiahao"
                        or confirmed_editor_state
                        != {
                            "title_status": "matches",
                            "body_status": "empty",
                        }
                        or content.get("confirmed_by") != self._user_actor_id
                        or confirmation.get("producer_stage") != "safe_fill"
                        or confirmation.get("producer_agent") != "human"
                    )
                )
            ):
                raise ControlConflict(
                    "请先提交与当前平台现场证据绑定的安全重试确认",
                    code="PLATFORM_RETRY_CONFIRMATION_REQUIRED",
                )
            try:
                expected_payload_hash = platform_fill_payload_hash(
                    approved["content"], platform
                )
            except ValueError as exc:
                raise ControlConflict(
                    "当前批准包缺少可重试的平台填充载荷",
                    code="PLATFORM_RETRY_APPROVED_PACKAGE_INVALID",
                ) from exc
            if content.get("platform_fill_payload_hash") != expected_payload_hash:
                raise ControlConflict(
                    "平台重试确认与当前批准内容不匹配",
                    code="PLATFORM_RETRY_CONFIRMATION_REQUIRED",
                )
            if confirmation_kind == "body_missing":
                try:
                    source_operation = self._store.get_tool_operation(
                        content.get("operation_key")
                    )
                except (KeyError, TypeError, ValueError):
                    source_operation = None
                source_metadata = (
                    source_operation.get("request_metadata")
                    if isinstance(source_operation, Mapping)
                    else None
                )
                source_targets = (
                    source_metadata.get("target_platforms")
                    if isinstance(source_metadata, Mapping)
                    else None
                )
                source_evidence = (
                    source_operation.get("receipt")
                    if isinstance(source_operation, Mapping)
                    and source_operation.get("status") == "applied"
                    else source_operation.get("probe")
                    if isinstance(source_operation, Mapping)
                    else None
                )
                source_results = (
                    source_evidence.get("platform_results")
                    if isinstance(source_evidence, Mapping)
                    else None
                )
                source_platform_result = (
                    source_results.get(platform)
                    if isinstance(source_results, Mapping)
                    else None
                )
                if not (
                    isinstance(source_operation, Mapping)
                    and source_operation.get("operation_id")
                    == content.get("operation_id")
                    and source_operation.get("task_id") == task_id
                    and source_operation.get("stage_id") == "safe_fill"
                    and source_operation.get("status")
                    in {"applied", "reconciled"}
                    and source_operation.get("input_artifact_id")
                    == approved["artifact_id"]
                    and source_operation.get("input_content_hash")
                    == approved["content_hash"]
                    and isinstance(source_metadata, Mapping)
                    and (
                        source_metadata.get("platform") == platform
                        or (
                            isinstance(source_targets, Sequence)
                            and not isinstance(source_targets, (str, bytes))
                            and platform in source_targets
                        )
                    )
                    and source_metadata.get("approved_artifact_id")
                    == approved["artifact_id"]
                    and source_metadata.get("approved_content_hash")
                    == approved["content_hash"]
                    and source_metadata.get("platform_fill_payload_hash")
                    == expected_payload_hash
                    and isinstance(source_evidence, Mapping)
                    and source_evidence.get("content_hash")
                    == approved["content_hash"]
                    and isinstance(source_evidence.get("target_ref"), str)
                    and bool(source_evidence["target_ref"].strip())
                    and isinstance(source_platform_result, Mapping)
                ):
                    raise ControlConflict(
                        "百家号正文恢复确认未绑定当前填充操作",
                        code="PLATFORM_RETRY_CONFIRMATION_REQUIRED",
                    )
        recovered = self.recover_task(task_id, max_steps=20)
        view = recovered.get("view") if isinstance(recovered, dict) else None
        if not isinstance(view, dict):
            view = self.get_task_view(task_id)
        filled, message = self._platform_fill_outcome(task_id, platform)
        return {
            "platform": platform,
            "filled": filled,
            "message": message,
            "run": recovered.get("run") if isinstance(recovered, dict) else None,
            "view": view,
        }

    def retry_first_comment_platform(
        self,
        task_id: str,
        *,
        platform: str,
        expected_package_artifact_id: str,
        expected_package_content_hash: str,
    ) -> dict[str, Any]:
        platform = self._normalize_target_platforms([platform])[0]
        with self._task_execution_lock(task_id), self._store.transaction():
            task = self._store.get_task(task_id)
            if task["current_stage"] != "first_comment_fill":
                raise ControlConflict(
                    "仅自评首评填写阶段可以重试单个平台",
                    code="FIRST_COMMENT_RETRY_NOT_AVAILABLE",
                )
            package = self._store.get_active_artifact(
                task_id, "first_comment_package"
            )
            if package is None:
                raise ControlConflict(
                    "缺少当前首评包",
                    code="FIRST_COMMENT_RETRY_PACKAGE_MISSING",
                )
            package_chain = self._first_comment_manual_package_chain(package)
            self._assert_first_comment_package_binding(
                package_chain,
                expected_package_artifact_id=expected_package_artifact_id,
                expected_package_content_hash=expected_package_content_hash,
            )
            package_bindings = {
                (artifact.get("artifact_id"), artifact.get("content_hash"))
                for artifact in package_chain
            }
            operations = [
                operation
                for operation in self._store.list_tool_operations(task_id)
                if operation.get("stage_id") == "first_comment_fill"
                and (
                    operation.get("input_artifact_id"),
                    operation.get("input_content_hash"),
                )
                in package_bindings
            ]
            latest = operations[-1] if operations else None
            existing_authorization = self._store.get_active_artifact(
                task_id, "first_comment_retry_authorization"
            )
            existing_content = (
                existing_authorization.get("content")
                if isinstance(existing_authorization, Mapping)
                else None
            )
            existing_parents = (
                existing_authorization.get("parent_ids")
                if isinstance(existing_authorization, Mapping)
                else None
            )
            existing_source_operation = next(
                (
                    operation
                    for operation in operations
                    if isinstance(existing_content, Mapping)
                    and operation.get("operation_id")
                    == existing_content.get("operation_id")
                    and operation.get("operation_key")
                    == existing_content.get("operation_key")
                ),
                None,
            )
            existing_source_receipt = (
                existing_source_operation.get("receipt")
                if isinstance(existing_source_operation, Mapping)
                else None
            )
            existing_source_results = (
                existing_source_receipt.get("platform_results")
                if isinstance(existing_source_receipt, Mapping)
                else None
            )
            existing_source_result = (
                existing_source_results.get(platform)
                if isinstance(existing_source_results, Mapping)
                else None
            )
            expected_artifact_id = expected_package_artifact_id.strip()
            existing_request_artifact_id = (
                existing_content.get(
                    "request_package_artifact_id",
                    existing_content.get("package_artifact_id"),
                )
                if isinstance(existing_content, Mapping)
                else None
            )
            existing_request_content_hash = (
                existing_content.get(
                    "request_package_content_hash",
                    existing_content.get("package_content_hash"),
                )
                if isinstance(existing_content, Mapping)
                else None
            )
            if (
                isinstance(existing_authorization, Mapping)
                and existing_authorization.get("task_id") == task_id
                and existing_authorization.get("artifact_type")
                == "first_comment_retry_authorization"
                and existing_authorization.get("status") == "active"
                and existing_authorization.get("producer_stage")
                == "first_comment_fill"
                and existing_authorization.get("producer_agent") == "human"
                and isinstance(existing_content, Mapping)
                and existing_content.get("platform") == platform
                and existing_content.get("authorized_platforms") == [platform]
                and isinstance(existing_content.get("authorized_by"), str)
                and existing_content["authorized_by"].strip()
                and existing_request_artifact_id == expected_artifact_id
                and existing_request_content_hash
                == expected_package_content_hash
                and isinstance(existing_source_operation, Mapping)
                and existing_source_operation.get("status") == "blocked"
                and existing_content.get("source_operation_input_artifact_id")
                == existing_source_operation.get("input_artifact_id")
                and existing_content.get("source_operation_input_content_hash")
                == existing_source_operation.get("input_content_hash")
                and isinstance(existing_source_result, Mapping)
                and existing_source_result.get("status") == "failed"
                and isinstance(existing_parents, list)
                and expected_artifact_id in existing_parents
            ):
                return {
                    "platform": platform,
                    "authorization": existing_authorization,
                    "run": None,
                    "view": self.get_task_view(task_id),
                    "idempotent": True,
                }
            receipt = latest.get("receipt") if isinstance(latest, Mapping) else None
            results = receipt.get("platform_results") if isinstance(receipt, Mapping) else None
            result = results.get(platform) if isinstance(results, Mapping) else None
            if not isinstance(result, Mapping) or result.get("status") != "failed":
                raise ControlConflict(
                    "该平台没有需要重试的失败首评操作",
                    code="FIRST_COMMENT_RETRY_NOT_REQUIRED",
                )
            authorization = self._store.save_artifact(
                task_id,
                "first_comment_retry_authorization",
                content={
                    "platform": platform,
                    "authorized_by": self._user_actor_id,
                    "package_artifact_id": package["artifact_id"],
                    "package_content_hash": package["content_hash"],
                    "request_package_artifact_id": expected_artifact_id,
                    "request_package_content_hash": expected_package_content_hash,
                    "operation_id": latest["operation_id"],
                    "operation_key": latest["operation_key"],
                    "source_operation_input_artifact_id": latest[
                        "input_artifact_id"
                    ],
                    "source_operation_input_content_hash": latest[
                        "input_content_hash"
                    ],
                    "authorized_platforms": [platform],
                },
                producer_stage="first_comment_fill",
                producer_agent="human",
                parent_ids=list(
                    dict.fromkeys([package["artifact_id"], expected_artifact_id])
                ),
            )
            if task["status"] == "blocked":
                task = self._store.update_task(
                    task_id,
                    expected_revision=task["revision"],
                    status="needs_revision",
                    current_stage="first_comment_fill",
                )
            self._store.append_event(
                task_id,
                "control.first_comment_retry_authorized",
                {
                    "platform": platform,
                    "authorization_artifact_id": authorization["artifact_id"],
                    "operation_id": latest["operation_id"],
                },
                actor=self._user_actor_id,
            )
        recovered = self.recover_task(task_id, max_steps=20)
        return {
            "platform": platform,
            "authorization": authorization,
            "run": recovered.get("run") if isinstance(recovered, Mapping) else None,
            "view": self.get_task_view(task_id),
            "idempotent": False,
        }

    def verify_first_comment_platform(
        self, task_id: str, *, platform: str
    ) -> dict[str, Any]:
        """Run a read-only readback verification for a single platform's first comment."""
        platform = self._normalize_target_platforms([platform])[0]
        with self._task_execution_lock(task_id):
            task = self._store.get_task(task_id)
            if task["current_stage"] not in {
                "first_comment_fill",
                "first_comment_publish_gate",
            }:
                raise ControlConflict(
                    "仅首评填充或首评发布确认阶段可以验证平台首评",
                    code="FIRST_COMMENT_VERIFY_NOT_AVAILABLE",
                )
            operations = [
                operation
                for operation in self._store.list_tool_operations(task_id)
                if operation.get("stage_id") == "first_comment_fill"
            ]
            latest = operations[-1] if operations else None
            receipt = latest.get("receipt") if isinstance(latest, Mapping) else None
            results = (
                receipt.get("platform_results") if isinstance(receipt, Mapping) else None
            )
            result = results.get(platform) if isinstance(results, Mapping) else None
            if not isinstance(result, Mapping) or result.get("status") not in {
                "filled",
                "failed",
            }:
                raise ControlConflict(
                    "该平台没有可验证的首评记录",
                    code="FIRST_COMMENT_VERIFY_NOT_REQUIRED",
                )
            # Gather comment text + work_url/work_id for verify script
            comment_text = result.get("comment") or result.get("text") or ""
            keyword = result.get("keyword") or result.get("comment_keyword") or ""
            work_url = result.get("work_url") or ""
            work_id = result.get("work_id") or ""

        # 阻塞脚本只允许由 8791 在持有 creator-browser:9245 租约时执行。
        coordinator = self._browser_coordinator
        if coordinator is None:
            raise ControlUnavailable(
                "浏览器资源协调服务未配置，未执行首评核验",
                code="BROWSER_COORDINATOR_UNAVAILABLE",
            )
        execution_epoch = max(
            1,
            int(
                (latest.get("execution_epoch") if isinstance(latest, Mapping) else 0)
                or task.get("revision")
                or 1
            ),
        )
        request = {
            "task_id": task_id,
            "execution_epoch": execution_epoch,
            "operation_key": (
                f"first-comment-verify:{task_id}:{platform}:{execution_epoch}"
            ),
            "platform": platform,
            "comment_text": str(comment_text),
            "keyword": str(keyword),
        }
        if work_url:
            request["work_url"] = str(work_url)
        if work_id:
            request["work_id"] = str(work_id)
        try:
            verify_result = coordinator.verify_comment(request)
        except Exception as exc:
            code = str(getattr(exc, "code", "COMMENT_VERIFY_COORDINATION_FAILED"))
            raise ControlUnavailable(
                "首评核验未取得或失去了 9244 资源租约，未回退直连",
                code=code[:128],
            ) from exc
        if not isinstance(verify_result, Mapping):
            raise ControlUnavailable(
                "浏览器资源协调服务返回了无效首评核验结果",
                code="COMMENT_VERIFY_RESULT_INVALID",
            )

        # Update the receipt in the latest operation
        verify_receipt = verify_result.get("receipt")
        readback_text = ""
        readback_matched = False
        if isinstance(verify_receipt, Mapping):
            rb = verify_receipt.get("editor_readback")
            if isinstance(rb, Mapping):
                readback_text = str(rb.get("text") or "")[:2000]
                readback_matched = rb.get("matched") is True

        with self._task_execution_lock(task_id):
            self._store.append_event(
                task_id,
                "control.first_comment_verified",
                {
                    "platform": platform,
                    "readback_text": readback_text[:200],
                    "readback_matched": readback_matched,
                    "verify_ok": verify_result.get("ok") is True,
                    "verify_exit_code": int(verify_result.get("exit_code", -1)),
                },
                actor=self._user_actor_id,
            )
        return {
            "platform": platform,
            "readback_text": readback_text,
            "readback_matched": readback_matched,
            "verify_ok": verify_result.get("ok") is True,
            "view": self.get_task_view(task_id),
        }

    def _first_comment_manual_package_chain(
        self, package: Mapping[str, Any]
    ) -> list[Mapping[str, Any]]:
        """返回当前首评包到当前人工根版本的恢复链。"""
        chain: list[Mapping[str, Any]] = []
        current = package
        seen: set[str] = set()
        while True:
            artifact_id = current.get("artifact_id")
            if not isinstance(artifact_id, str) or artifact_id in seen:
                break
            seen.add(artifact_id)
            chain.append(current)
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
                if (
                    candidate.get("task_id") == current.get("task_id")
                    and candidate.get("artifact_type") == "first_comment_package"
                ):
                    parent = candidate
                    break
            if parent is None:
                break
            current = parent
        return chain

    @staticmethod
    def _first_comment_manual_decision(
        package_chain: Sequence[Mapping[str, Any]], platform: str
    ) -> dict[str, Any] | None:
        """读取当前包恢复链中的已落盘人工决定，不读取无关历史事件。"""
        manual_reason = "用户已手动在浏览器中粘贴发送首评"
        for package in package_chain:
            content = package.get("content")
            skipped = (
                content.get("skipped_platforms")
                if isinstance(content, Mapping)
                else None
            )
            detail = skipped.get(platform) if isinstance(skipped, Mapping) else None
            if not isinstance(detail, Mapping):
                continue
            evidence = package.get("evidence")
            if not isinstance(evidence, list):
                continue
            evidence_sources = {
                item.get("source")
                for item in evidence
                if isinstance(item, Mapping)
            }
            manual_decisions = (
                content.get("manual_decisions")
                if isinstance(content, Mapping)
                and package.get("producer_agent") == "human"
                and bool(evidence_sources)
                and evidence_sources.issubset(
                    {"skip_platform", "manual_complete", "update_work_url"}
                )
                else None
            )
            structured = (
                manual_decisions.get(platform)
                if isinstance(manual_decisions, Mapping)
                else None
            )
            if isinstance(structured, Mapping):
                source = structured.get("action")
                reason = structured.get("reason")
                source_artifact_id = structured.get(
                    "source_package_artifact_id"
                )
                source_content_hash = structured.get(
                    "source_package_content_hash"
                )
                if (
                    source == "skip_platform"
                    and isinstance(reason, str)
                    and reason.strip()
                    and detail.get("reason") == reason.strip()
                    and isinstance(source_artifact_id, str)
                    and source_artifact_id.strip()
                    and isinstance(source_content_hash, str)
                    and len(source_content_hash) == 64
                ):
                    return {
                        "source": source,
                        "reason": reason.strip(),
                        "package_artifact_id": package.get("artifact_id"),
                        "source_package_artifact_id": source_artifact_id,
                        "source_package_content_hash": source_content_hash,
                    }
                if (
                    source == "manual_complete"
                    and reason == manual_reason
                    and detail.get("reason") == manual_reason
                    and isinstance(source_artifact_id, str)
                    and source_artifact_id.strip()
                    and isinstance(source_content_hash, str)
                    and len(source_content_hash) == 64
                ):
                    return {
                        "source": source,
                        "reason": manual_reason,
                        "package_artifact_id": package.get("artifact_id"),
                        "source_package_artifact_id": source_artifact_id,
                        "source_package_content_hash": source_content_hash,
                    }
            for item in reversed(evidence):
                if not isinstance(item, Mapping) or item.get("platform") != platform:
                    continue
                source = item.get("source")
                if source == "skip_platform":
                    reason = item.get("reason")
                    if (
                        isinstance(reason, str)
                        and reason.strip()
                        and detail.get("reason") == reason.strip()
                    ):
                        return {
                            "source": source,
                            "reason": reason.strip(),
                            "package_artifact_id": package.get("artifact_id"),
                        }
                if (
                    source == "manual_complete"
                    and detail.get("reason") == manual_reason
                ):
                    return {
                        "source": source,
                        "reason": manual_reason,
                        "package_artifact_id": package.get("artifact_id"),
                    }
        return None

    def _assert_first_comment_package_binding(
        self,
        package_chain: Sequence[Mapping[str, Any]],
        *,
        expected_package_artifact_id: str,
        expected_package_content_hash: str,
        allow_decision_source_artifact_id: str | None = None,
        allow_decision_source_binding: tuple[str, str] | None = None,
    ) -> None:
        """校验人工请求绑定当前首评包恢复链，拒绝旧人工根延迟重放。"""
        if not (
            isinstance(expected_package_artifact_id, str)
            and expected_package_artifact_id.strip()
            and isinstance(expected_package_content_hash, str)
            and len(expected_package_content_hash) == 64
        ):
            raise ControlConflict(
                "首评包版本绑定无效，请刷新任务后重试",
                code="FIRST_COMMENT_PACKAGE_VERSION_CONFLICT",
            )
        expected_binding = (
            expected_package_artifact_id.strip(),
            expected_package_content_hash,
        )
        accepted_bindings = {
            (artifact.get("artifact_id"), artifact.get("content_hash"))
            for artifact in package_chain
        }
        if allow_decision_source_binding is not None and package_chain:
            source_id, source_hash = allow_decision_source_binding
            try:
                explicit_source = self._store.get_artifact(source_id)
            except KeyError:
                explicit_source = None
            if (
                isinstance(explicit_source, Mapping)
                and explicit_source.get("task_id")
                == package_chain[0].get("task_id")
                and explicit_source.get("artifact_type")
                == "first_comment_package"
                and explicit_source.get("content_hash") == source_hash
            ):
                accepted_bindings.add((source_id, source_hash))
        if allow_decision_source_artifact_id is not None:
            decision_package = next(
                (
                    artifact
                    for artifact in package_chain
                    if artifact.get("artifact_id")
                    == allow_decision_source_artifact_id
                ),
                None,
            )
            parent_ids = (
                decision_package.get("parent_ids")
                if isinstance(decision_package, Mapping)
                else None
            )
            if isinstance(parent_ids, list):
                for parent_id in parent_ids:
                    if not isinstance(parent_id, str):
                        continue
                    try:
                        source_package = self._store.get_artifact(parent_id)
                    except KeyError:
                        continue
                    if (
                        source_package.get("task_id")
                        == decision_package.get("task_id")
                        and source_package.get("artifact_type")
                        == "first_comment_package"
                    ):
                        accepted_bindings.add(
                            (
                                source_package.get("artifact_id"),
                                source_package.get("content_hash"),
                            )
                        )
        if expected_binding not in accepted_bindings:
            raise ControlConflict(
                "首评包版本已变化，请刷新任务后重新操作",
                code="FIRST_COMMENT_PACKAGE_VERSION_CONFLICT",
            )

    def skip_first_comment_platform(
        self,
        task_id: str,
        *,
        platform: str,
        reason: str,
        expected_package_artifact_id: str,
        expected_package_content_hash: str,
    ) -> dict[str, Any]:
        """Mark a single platform as skipped-by-user in the first comment receipt."""
        platform = self._normalize_target_platforms([platform])[0]
        if not isinstance(reason, str) or not reason.strip():
            raise ControlConflict(
                "跳过首评必须提供原因",
                code="FIRST_COMMENT_SKIP_REASON_REQUIRED",
            )
        reason = reason.strip()[:500]
        with self._task_execution_lock(task_id), self._store.transaction():
            task = self._store.get_task(task_id)
            comment_package = self._store.get_active_artifact(
                task_id, "first_comment_package"
            )
            if comment_package is None or not isinstance(
                comment_package.get("content"), Mapping
            ):
                raise ControlConflict(
                    "缺少有效首评包，无法记录跳过决定",
                    code="FIRST_COMMENT_PACKAGE_MISSING",
                )
            package_chain = self._first_comment_manual_package_chain(comment_package)
            existing_decision = self._first_comment_manual_decision(
                package_chain, platform
            )
            same_decision = bool(
                existing_decision is not None
                and existing_decision["source"] == "skip_platform"
                and existing_decision.get("reason") == reason
            )
            self._assert_first_comment_package_binding(
                package_chain,
                expected_package_artifact_id=expected_package_artifact_id,
                expected_package_content_hash=expected_package_content_hash,
                allow_decision_source_artifact_id=(
                    str(existing_decision["package_artifact_id"])
                    if existing_decision is not None
                    else None
                ),
                allow_decision_source_binding=(
                    (
                        str(existing_decision["source_package_artifact_id"]),
                        str(existing_decision["source_package_content_hash"]),
                    )
                    if existing_decision is not None
                    and existing_decision.get("source_package_artifact_id")
                    and existing_decision.get("source_package_content_hash")
                    else None
                ),
            )
            if existing_decision is not None:
                if not same_decision:
                    raise ControlConflict(
                        "该平台已有另一项人工首评决定，重复请求不能覆盖原审计",
                        code="FIRST_COMMENT_SKIP_ALREADY_CONFIRMED",
                    )
                return {
                    "platform": platform,
                    "reason": existing_decision["reason"],
                    "run": None,
                    "view": self.get_task_view(task_id),
                    "idempotent": True,
                }
            if task["current_stage"] not in {
                "first_comment_fill",
                "first_comment_publish_gate",
            }:
                raise ControlConflict(
                    "仅首评填充或首评发布确认阶段可以跳过平台首评",
                    code="FIRST_COMMENT_SKIP_NOT_AVAILABLE",
                )
            operations = [
                operation
                for operation in self._store.list_tool_operations(task_id)
                if operation.get("stage_id") == "first_comment_fill"
                and (
                    operation.get("input_artifact_id"),
                    operation.get("input_content_hash"),
                )
                in {
                    (artifact.get("artifact_id"), artifact.get("content_hash"))
                    for artifact in package_chain
                }
            ]
            latest = operations[-1] if operations else None
            receipt = latest.get("receipt") if isinstance(latest, Mapping) else None
            results = (
                receipt.get("platform_results") if isinstance(receipt, Mapping) else None
            )
            if not isinstance(results, Mapping) or platform not in results:
                raise ControlConflict(
                    "该平台没有首评操作记录",
                    code="FIRST_COMMENT_SKIP_TARGET_INVALID",
                )
            current_result = results.get(platform)
            if (
                isinstance(current_result, Mapping)
                and current_result.get("status") == "skipped_by_user"
            ):
                raise ControlConflict(
                    "该平台已被跳过",
                    code="FIRST_COMMENT_ALREADY_SKIPPED",
                )
            import time as _time

            timestamp = _time.time()
            content = comment_package["content"]
            existing_skipped = content.get("skipped_platforms") or {}
            skipped = (
                dict(existing_skipped)
                if isinstance(existing_skipped, Mapping)
                else {}
            )
            skipped[platform] = {
                "reason": reason,
                "confirmed_by": self._user_actor_id,
                "timestamp": timestamp,
            }
            updated_content = dict(content)
            updated_content["skipped_platforms"] = skipped
            existing_decisions = content.get("manual_decisions") or {}
            manual_decisions = (
                dict(existing_decisions)
                if isinstance(existing_decisions, Mapping)
                else {}
            )
            manual_decisions[platform] = {
                "action": "skip_platform",
                "reason": reason,
                "confirmed_by": self._user_actor_id,
                "source_package_artifact_id": expected_package_artifact_id.strip(),
                "source_package_content_hash": expected_package_content_hash,
            }
            updated_content["manual_decisions"] = manual_decisions
            updated_package = self._store.save_artifact(
                task_id,
                "first_comment_package",
                content=updated_content,
                producer_stage="first_comment_gate",
                producer_agent="human",
                parent_ids=[comment_package["artifact_id"]],
                evidence=(
                    {
                        "source": "skip_platform",
                        "platform": platform,
                        "reason": reason,
                        "actor": self._user_actor_id,
                    },
                ),
            )
            self._store.append_event(
                task_id,
                "control.first_comment_platform_skipped",
                {
                    "platform": platform,
                    "reason": reason,
                    "confirmed_by": self._user_actor_id,
                    "timestamp": timestamp,
                    "package_artifact_id": updated_package["artifact_id"],
                },
                actor=self._user_actor_id,
            )
            if (
                task["status"] == "blocked"
                and task["current_stage"] == "first_comment_fill"
            ):
                task = self._store.update_task(
                    task_id,
                    expected_revision=task["revision"],
                    status="needs_revision",
                    current_stage="first_comment_fill",
                )
        # If blocked, trigger recovery so executor picks up the skip
        run_result = self._settle_first_comment_after_manual_decision(task_id)
        return {
            "platform": platform,
            "reason": reason,
            "run": run_result,
            "view": self.get_task_view(task_id),
            "idempotent": False,
        }

    def record_published_work_supplement(
        self, task_id: str, *, platform: str, work_url: str, evidence: str,
        published_at: str, expected_revision: int,
        expected_approved_artifact_id: str, expected_approved_content_hash: str,
        expected_confirmation_artifact_id: str, expected_confirmation_content_hash: str,
    ) -> dict[str, Any]:
        from tax_agents.publication_supplement import validate_existing_wechat, validate_publication_chain, validate_published_at, validate_wechat_publication_url

        if platform != "wechat":
            raise ValueError("目前仅支持补充公众号公开作品")
        url = validate_wechat_publication_url(work_url)
        published_at = validate_published_at(published_at)
        if not isinstance(evidence, str) or not 6 <= len(evidence.strip()) <= 1000:
            raise ValueError("请填写人工核实依据（6 至 1000 字）")
        with self._task_execution_lock(task_id), self._store.transaction():
            task = self._store.get_task(task_id)
            if task.get("revision") != expected_revision:
                raise ControlConflict("任务修订已变化，请刷新后重新核对", code="PUBLICATION_SUPPLEMENT_REVISION_CONFLICT")
            if task.get("status") == "deleted" or task.get("deleted_at"):
                raise ControlConflict("已删除任务不能补录", code="PUBLICATION_SUPPLEMENT_TASK_INVALID")
            approved_candidates = [item for item in (
                self._store.get_active_artifact(task_id, "approved_delivery_package"),
                self._store.get_latest_artifact(task_id, "approved_delivery_package", status="published_locked"),
            ) if item]
            approved = max(approved_candidates, key=lambda item: item["version"], default=None)
            confirmation_candidates = [item for item in (
                self._store.get_active_artifact(task_id, "manual_publish_confirmation"),
                self._store.get_latest_artifact(task_id, "manual_publish_confirmation", status="published_locked"),
            ) if item]
            confirmation = max(confirmation_candidates, key=lambda item: item["version"], default=None)
            for artifact, expected_id, expected_hash in (
                (approved, expected_approved_artifact_id, expected_approved_content_hash),
                (confirmation, expected_confirmation_artifact_id, expected_confirmation_content_hash),
            ):
                if not artifact or artifact.get("artifact_id") != expected_id or artifact.get("content_hash") != expected_hash:
                    raise ControlConflict("批准稿或发布确认已变化，请刷新后重新核对", code="PUBLICATION_SUPPLEMENT_BINDING_CONFLICT")
            try:
                decision_id = validate_publication_chain(approved, confirmation)
            except ValueError as exc:
                raise ControlConflict(str(exc), code="PUBLICATION_SUPPLEMENT_CHAIN_CONFLICT") from exc
            package, confirmed = approved.get("content"), confirmation.get("content")
            if (not isinstance(package, Mapping) or package.get("status") != "approved"
                    or platform not in task.get("target_platforms", [])
                    or platform not in (package.get("platform_versions") or {})
                    or not isinstance(confirmed, Mapping) or confirmed.get("confirmed") is not True):
                raise ControlConflict("缺少本平台批准稿或人工发布确认", code="PUBLICATION_SUPPLEMENT_NOT_CONFIRMED")
            try:
                already_has_url = validate_existing_wechat(confirmation, url, published_at)
            except ValueError as exc:
                raise ControlConflict(str(exc), code="PUBLICATION_SUPPLEMENT_CONFLICT") from exc
            previous = self._store.get_active_artifact(task_id, "published_work_supplement")
            if previous:
                prior_content = previous.get("content") or {}
                prior_work = (prior_content.get("works") or {}).get(platform) or {}
                if (prior_content.get("approved_artifact_id") == approved["artifact_id"]
                        and prior_content.get("approved_content_hash") == approved["content_hash"]
                        and prior_content.get("decision_id") == decision_id
                        and prior_work == {"work_url": url, "published_at": published_at, "evidence": evidence.strip()}):
                    return {"platform": platform, "revision": task["revision"], "artifact_id": previous["artifact_id"], "idempotent": True}
                raise ControlConflict("已有补录记录，不能覆盖或重复补录", code="PUBLICATION_SUPPLEMENT_CONFLICT")
            if already_has_url:
                raise ControlConflict("该平台已有确认记录，不能覆盖", code="PUBLICATION_SUPPLEMENT_CONFLICT")
            content = {"confirmation_artifact_id": confirmation["artifact_id"], "confirmation_content_hash": confirmation["content_hash"],
                       "approved_artifact_id": approved["artifact_id"], "approved_content_hash": approved["content_hash"],
                       "decision_id": decision_id,
                       "works": {platform: {"work_url": url, "published_at": published_at, "evidence": evidence.strip()}},
                       "recorded_by": self._user_actor_id}
            supplement = self._store.save_artifact(task_id, "published_work_supplement", content=content,
                producer_stage=task["current_stage"], producer_agent="human", parent_ids=[confirmation["artifact_id"], approved["artifact_id"]])
            task = self._store.update_task(task_id, expected_revision=expected_revision, status=task["status"])
            self._store.append_event(task_id, "control.published_work_supplemented", {"platform": platform, "artifact_id": supplement["artifact_id"], "revision": task["revision"], "actor": self._user_actor_id}, actor=self._user_actor_id)
            return {"platform": platform, "revision": task["revision"], "artifact_id": supplement["artifact_id"]}

    def update_first_comment_work_url(
        self,
        task_id: str,
        *,
        platform: str,
        work_url: str = "",
        work_id: str = "",
        expected_package_artifact_id: str,
        expected_package_content_hash: str,
    ) -> dict[str, Any]:
        """补填某平台的已发布作品链接/ID，更新 first_comment_package。

        在首评填充阶段，当脚本因找不到正确作品而失败时，用户可以手动
        输入作品 URL 或 ID（如 B站 BV号、抖音 aweme_id），系统将
        把这些信息写入 first_comment_package 的对应平台 comment 中，
        下次执行时脚本就能精确定位作品。
        """
        platform = self._normalize_target_platforms([platform])[0]
        work_url = (work_url or "").strip()[:2000]
        work_id = (work_id or "").strip()[:200]
        if not work_url and not work_id:
            raise ControlConflict(
                "至少提供 work_url 或 work_id",
                code="FIRST_COMMENT_WORK_URL_EMPTY",
            )
        with self._task_execution_lock(task_id), self._store.transaction():
            task = self._store.get_task(task_id)
            if task["current_stage"] not in {
                "first_comment_fill",
                "first_comment_publish_gate",
            }:
                raise ControlConflict(
                    "仅首评填充或首评发布确认阶段可以补填作品链接",
                    code="FIRST_COMMENT_WORK_URL_NOT_AVAILABLE",
                )
            comment_package = self._store.get_active_artifact(
                task_id, "first_comment_package"
            )
            if comment_package is None:
                raise ControlConflict(
                    "缺少首评包，无法补填",
                    code="FIRST_COMMENT_PACKAGE_MISSING",
                )
            package_chain = self._first_comment_manual_package_chain(comment_package)
            self._assert_first_comment_package_binding(
                package_chain,
                expected_package_artifact_id=expected_package_artifact_id,
                expected_package_content_hash=expected_package_content_hash,
            )
            content = comment_package.get("content")
            if not isinstance(content, Mapping):
                raise ControlConflict(
                    "首评包内容无效",
                    code="FIRST_COMMENT_PACKAGE_INVALID",
                )
            comments = content.get("comments")
            if not isinstance(comments, Mapping) or platform not in comments:
                raise ControlConflict(
                    f"首评包中不包含平台 {platform}",
                    code="FIRST_COMMENT_PLATFORM_NOT_IN_PACKAGE",
                )
            existing = comments[platform]
            if not isinstance(existing, Mapping):
                raise ControlConflict(
                    f"平台 {platform} 的首评条目无效",
                    code="FIRST_COMMENT_ENTRY_INVALID",
                )
            updated_comment = dict(existing)
            if work_url:
                updated_comment["work_url"] = work_url
                updated_comment["keyword"] = work_url
            if work_id:
                updated_comment["work_id"] = work_id
                if not work_url:
                    updated_comment["keyword"] = work_id
            updated_comments = dict(comments)
            updated_comments[platform] = updated_comment
            updated_content = dict(content)
            updated_content["comments"] = updated_comments
            self._store.save_artifact(
                task_id,
                "first_comment_package",
                content=updated_content,
                producer_stage="first_comment_fill",
                producer_agent="human",
                parent_ids=[comment_package["artifact_id"]],
                evidence=(
                    {
                        "source": "update_work_url",
                        "platform": platform,
                        "work_url": work_url,
                        "work_id": work_id,
                        "actor": self._user_actor_id,
                    },
                ),
            )
            self._store.append_event(
                task_id,
                "control.first_comment_work_url_updated",
                {
                    "platform": platform,
                    "work_url": work_url,
                    "work_id": work_id,
                    "actor": self._user_actor_id,
                },
                actor=self._user_actor_id,
            )
            if (
                task["status"] == "blocked"
                and task["current_stage"] == "first_comment_fill"
            ):
                task = self._store.update_task(
                    task_id,
                    expected_revision=task["revision"],
                    status="needs_revision",
                    current_stage="first_comment_fill",
                )
        # 如果任务因首评失败而阻塞，触发恢复重跑
        run_result = self._settle_first_comment_after_manual_decision(task_id)
        return {
            "platform": platform,
            "work_url": work_url,
            "work_id": work_id,
            "run": run_result,
            "view": self.get_task_view(task_id),
        }

    def mark_first_comment_manual_complete(
        self,
        task_id: str,
        *,
        platform: str,
        expected_package_artifact_id: str,
        expected_package_content_hash: str,
    ) -> dict[str, Any]:
        """手动标记某平台首评为已完成（用户自行在浏览器中粘贴发送）。

        当自动化无法完成填充时（验证码、平台改版等），用户可手动复制
        首评文案并在浏览器中粘贴发送，然后通过此接口标记该平台为
        已完成，不阻塞整个任务流程。
        """
        platform = self._normalize_target_platforms([platform])[0]
        import time as _time

        with self._task_execution_lock(task_id), self._store.transaction():
            task = self._store.get_task(task_id)
            comment_package = self._store.get_active_artifact(
                task_id, "first_comment_package"
            )
            if comment_package is None or not isinstance(
                comment_package.get("content"), Mapping
            ):
                raise ControlConflict(
                    "缺少有效首评包，无法手动标记完成",
                    code="FIRST_COMMENT_PACKAGE_MISSING",
                )
            package_chain = self._first_comment_manual_package_chain(comment_package)
            existing_decision = self._first_comment_manual_decision(
                package_chain, platform
            )
            same_decision = bool(
                existing_decision is not None
                and existing_decision["source"] == "manual_complete"
            )
            self._assert_first_comment_package_binding(
                package_chain,
                expected_package_artifact_id=expected_package_artifact_id,
                expected_package_content_hash=expected_package_content_hash,
                allow_decision_source_artifact_id=(
                    str(existing_decision["package_artifact_id"])
                    if existing_decision is not None
                    else None
                ),
                allow_decision_source_binding=(
                    (
                        str(existing_decision["source_package_artifact_id"]),
                        str(existing_decision["source_package_content_hash"]),
                    )
                    if existing_decision is not None
                    and existing_decision.get("source_package_artifact_id")
                    and existing_decision.get("source_package_content_hash")
                    else None
                ),
            )
            if existing_decision is not None:
                if not same_decision:
                    raise ControlConflict(
                        "该平台已有另一项人工首评决定，不能改标为手动完成",
                        code="FIRST_COMMENT_MANUAL_COMPLETE_CONFLICT",
                    )
                return {
                    "platform": platform,
                    "run": None,
                    "view": self.get_task_view(task_id),
                    "idempotent": True,
                }
            if task["current_stage"] not in {
                "first_comment_fill",
                "first_comment_publish_gate",
            }:
                raise ControlConflict(
                    "仅首评填充或首评发布确认阶段可以手动标记完成",
                    code="FIRST_COMMENT_MANUAL_COMPLETE_NOT_AVAILABLE",
                )
            operations = [
                operation
                for operation in self._store.list_tool_operations(task_id)
                if operation.get("stage_id") == "first_comment_fill"
                and (
                    operation.get("input_artifact_id"),
                    operation.get("input_content_hash"),
                )
                in {
                    (artifact.get("artifact_id"), artifact.get("content_hash"))
                    for artifact in package_chain
                }
            ]
            latest = operations[-1] if operations else None
            receipt = latest.get("receipt") if isinstance(latest, Mapping) else None
            results = (
                receipt.get("platform_results") if isinstance(receipt, Mapping) else None
            )
            if not isinstance(results, Mapping) or platform not in results:
                raise ControlConflict(
                    "该平台没有首评操作记录",
                    code="FIRST_COMMENT_MANUAL_COMPLETE_TARGET_INVALID",
                )
            current_result = results.get(platform)
            if (
                isinstance(current_result, Mapping)
                and current_result.get("status") == "filled"
                and current_result.get("readback_matched") is True
            ):
                raise ControlConflict(
                    "该平台首评已成功填入，无需手动标记",
                    code="FIRST_COMMENT_ALREADY_FILLED",
                )
            content = comment_package["content"]
            comments = content.get("comments")
            if not isinstance(comments, Mapping) or platform not in comments:
                raise ControlConflict(
                    "当前首评包不包含该平台",
                    code="FIRST_COMMENT_MANUAL_COMPLETE_TARGET_INVALID",
                )
            existing = comments[platform]
            updated_comment = dict(existing) if isinstance(existing, Mapping) else {}
            manual_reason = "用户已手动在浏览器中粘贴发送首评"
            timestamp = _time.time()
            updated_comment["status"] = "skipped_by_user"
            updated_comment["reason"] = manual_reason
            updated_comments = dict(comments)
            updated_comments[platform] = updated_comment
            updated_content = dict(content)
            updated_content["comments"] = updated_comments
            existing_skipped = content.get("skipped_platforms") or {}
            skipped = (
                dict(existing_skipped)
                if isinstance(existing_skipped, Mapping)
                else {}
            )
            skipped[platform] = {
                "reason": manual_reason,
                "confirmed_by": self._user_actor_id,
                "timestamp": timestamp,
            }
            updated_content["skipped_platforms"] = skipped
            existing_decisions = content.get("manual_decisions") or {}
            manual_decisions = (
                dict(existing_decisions)
                if isinstance(existing_decisions, Mapping)
                else {}
            )
            manual_decisions[platform] = {
                "action": "manual_complete",
                "reason": manual_reason,
                "confirmed_by": self._user_actor_id,
                "source_package_artifact_id": expected_package_artifact_id.strip(),
                "source_package_content_hash": expected_package_content_hash,
            }
            updated_content["manual_decisions"] = manual_decisions
            updated_package = self._store.save_artifact(
                task_id,
                "first_comment_package",
                content=updated_content,
                producer_stage="first_comment_fill",
                producer_agent="human",
                parent_ids=[comment_package["artifact_id"]],
                evidence=(
                    {
                        "source": "manual_complete",
                        "platform": platform,
                        "actor": self._user_actor_id,
                    },
                ),
            )
            self._store.append_event(
                task_id,
                "control.first_comment_manual_complete",
                {
                    "platform": platform,
                    "confirmed_by": self._user_actor_id,
                    "timestamp": timestamp,
                    "package_artifact_id": updated_package["artifact_id"],
                },
                actor=self._user_actor_id,
            )
            if (
                task["status"] == "blocked"
                and task["current_stage"] == "first_comment_fill"
            ):
                task = self._store.update_task(
                    task_id,
                    expected_revision=task["revision"],
                    status="needs_revision",
                    current_stage="first_comment_fill",
                )
        # 如果任务因首评失败而阻塞，触发恢复
        run_result = self._settle_first_comment_after_manual_decision(task_id)
        return {
            "platform": platform,
            "run": run_result,
            "view": self.get_task_view(task_id),
            "idempotent": False,
        }
    def _settle_first_comment_after_manual_decision(
        self, task_id: str
    ) -> dict[str, Any] | None:
        """Re-settle first_comment_fill after the user resolved a platform by hand.

        The previous attempt usually ended `blocked`, and a blocked stage run is
        terminal inside its own execution epoch, so a plain recover only answers
        `leased` and the stage stays failed forever. A fresh epoch lets the
        executor recompute the receipt: platforms with a verified prior fill and
        platforms the user resolved are carried over, so no browser work repeats.
        """
        task = self._store.get_task(task_id)
        if (
            task["current_stage"] != "first_comment_fill"
            or task["status"] not in {"blocked", "needs_revision"}
        ):
            return None
        try:
            recovered = self.recover_task(
                task_id, max_steps=20, fresh_stage_epoch=True
            )
        except Exception:
            # 人工决定本身已经落库，不能因为结算失败而回滚；但必须留痕，
            # 否则界面只会显示「已标记」而阶段仍旧是失败态。
            logger.warning(
                "[FIRST_COMMENT] 人工决定后结算失败 task=%s", task_id[:8], exc_info=True
            )
            return None
        return recovered.get("run") if isinstance(recovered, Mapping) else None


    def _platform_fill_outcome(
        self, task_id: str, platform: str
    ) -> tuple[bool, str]:
        platform_labels = {
            "wechat": "公众号",
            "toutiao_long": "头条长文",
            "toutiao_micro": "微头条",
            "douyin": "抖音",
            "kuaishou": "快手",
            "bilibili": "B站",
            "channels": "视频号",
            "baijiahao": "百家号",
            "zhihu": "知乎",
        }
        label = platform_labels.get(platform, platform)
        matching = [
            operation
            for operation in self._store.list_tool_operations(task_id)
            if isinstance(operation.get("request_metadata"), dict)
            and operation["request_metadata"].get("platform") == platform
        ]
        if not matching:
            matching = [
                operation
                for operation in self._store.list_tool_operations(task_id)
                if isinstance(operation.get("request_metadata"), dict)
                and operation["request_metadata"].get("target_platforms")
                == [platform]
            ]
        if not matching:
            return False, f"未写入{label}编辑器：没有新的填充回执"
        latest = matching[-1]
        receipt = latest.get("receipt")
        probe = latest.get("probe")
        results = {}
        if isinstance(receipt, dict):
            results = receipt.get("platform_results") or {}
        if isinstance(probe, dict) and not results:
            results = probe.get("platform_results") or {}
        platform_result = results.get(platform) if isinstance(results, dict) else None
        editor = (
            platform_result.get("editor_probe")
            if isinstance(platform_result, dict)
            else None
        )
        editor_status = editor.get("status") if isinstance(editor, dict) else None
        if (
            platform == "wechat"
            and latest.get("status") == "applied"
            and isinstance(receipt, dict)
            and receipt.get("status") == "partial"
            and isinstance(platform_result, dict)
            and platform_result.get("status") == "partial"
            and platform_result.get("media_verification_status")
            == "manual_required"
            and isinstance(editor, dict)
            and editor.get("status") == "different"
            and editor.get("text_status") == "matches"
            and editor.get("media_status") == "missing"
            and editor.get("media_count") == 0
            and isinstance(platform_result.get("media_results"), Mapping)
            and isinstance(
                platform_result["media_results"].get("cover"), Mapping
            )
            and platform_result["media_results"]["cover"].get("status")
            == "clipboard_ready"
            and platform_result["media_results"]["cover"].get(
                "clipboard_prepared"
            )
            is True
            and platform_result["media_results"]["cover"].get(
                "manual_action_required"
            )
            is True
            and platform_result["media_results"]["cover"].get(
                "upload_performed"
            )
            is False
        ):
            return False, "标题正文已填，封面已复制到剪贴板，请手动添加"
        media_count = editor.get("media_count") if isinstance(editor, dict) else None
        media_results = (
            platform_result.get("media_results")
            if isinstance(platform_result, Mapping)
            else None
        )
        cover_result = (
            media_results.get("cover") if isinstance(media_results, Mapping) else None
        )
        media_verification = (
            platform_result.get("media_verification")
            if isinstance(platform_result, Mapping)
            else None
        )
        body_only_recovery = (
            platform == "baijiahao"
            and isinstance(platform_result, Mapping)
            and platform_result.get("recovery_mode") == "body_only"
        )
        if (
            body_only_recovery
            and latest.get("status") in {"applied", "reconciled"}
            and platform_result.get("status") == "filled"
            and platform_result.get("media_verification_status") == "preserved"
            and isinstance(media_verification, Mapping)
            and media_verification.get("status") == "preserved"
            and media_verification.get("required_kinds") == ["cover"]
            and media_verification.get("verified_kinds") == ["cover"]
            and isinstance(cover_result, Mapping)
            and cover_result.get("status") == "preserved"
            and cover_result.get("preserved") is True
            and cover_result.get("upload_performed") is False
            and cover_result.get("verification_mode") == "live_existing_media"
            and "success" not in cover_result
            and isinstance(editor, dict)
            and editor_status == "matches"
            and editor.get("text_status") == "matches"
            and editor.get("title_status") == "matches"
            and editor.get("body_status") == "matches"
            and editor.get("media_status") == "present"
            and isinstance(media_count, int)
            and not isinstance(media_count, bool)
            and media_count > 0
            and editor.get("expected_media_kinds") == ["cover"]
            and editor.get("media_verified_kinds") == ["cover"]
        ):
            return True, "百家号标题正文已核验，原有封面保留（未重新上传）"
        if body_only_recovery:
            return False, "百家号正文恢复回执未经完整现场核验"
        if (
            latest.get("status") == "applied"
            and editor_status == "matches"
        ):
            return True, f"{label}编辑器内容已核对通过"
        error = latest.get("error") if isinstance(latest.get("error"), dict) else {}
        if error.get("message"):
            return False, f"未写入{label}编辑器：{error['message']}"
        if latest.get("status") in {"applied", "reconciled"}:
            return False, f"未写入{label}编辑器：回执未经现场核对"
        return False, f"未写入{label}编辑器：本轮没有完成填充"

    def skip_fill_and_advance_to_publish(
        self, task_id: str, *, evidence: str
    ) -> dict[str, Any]:
        """Skip safe_fill and fill_verify when all platforms were published manually.

        Records a ``human_publish_skip_confirmation`` artifact as audit proof,
        then advances the task directly to ``manual_publish_gate`` without
        producing ``filled_draft`` or ``fill_verification`` artifacts.
        """
        if not isinstance(evidence, str) or not evidence.strip():
            raise ValueError("确认说明必须为非空字符串")
        with self._task_execution_lock(task_id):
            task = self._store.get_task(task_id)
            if task["current_stage"] not in {"safe_fill", "fill_verify"}:
                raise ControlConflict(
                    "仅在安全预填或填充核验阶段可以跳过填充",
                    code="SKIP_FILL_NOT_AVAILABLE",
                )
            if task["status"] not in {"blocked", "needs_revision", "ready"}:
                raise ControlConflict(
                    "当前任务状态不允许跳过填充",
                    code="SKIP_FILL_STATUS_INVALID",
                )
            approved = self._store.get_active_artifact(
                task_id, "approved_delivery_package"
            )
            if approved is None:
                raise ControlConflict(
                    "缺少当前批准交付包，无法跳过填充",
                    code="SKIP_FILL_APPROVED_PACKAGE_MISSING",
                )
            target_platforms = task.get("target_platforms") or []
            confirmation = self._store.save_artifact(
                task_id,
                "human_publish_skip_confirmation",
                content={
                    "confirmed_by": self._user_actor_id,
                    "evidence": evidence.strip(),
                    "skipped_stages": ["safe_fill", "fill_verify"],
                    "target_platforms": target_platforms,
                    "approved_artifact_id": approved["artifact_id"],
                    "approved_content_hash": approved["content_hash"],
                },
                producer_stage=task["current_stage"],
                producer_agent="human",
                parent_ids=[approved["artifact_id"]],
            )
            current = self._store.get_task(task_id)
            task = self._store.update_task(
                task_id,
                expected_revision=current["revision"],
                status="ready",
                current_stage="manual_publish_gate",
            )
            self._store.append_event(
                task_id,
                "control.fill_skipped_manual_publish",
                {
                    "confirmation_artifact_id": confirmation["artifact_id"],
                    "skipped_from_stage": current["current_stage"],
                    "target_platforms": target_platforms,
                    "evidence": evidence.strip(),
                },
                actor=self._user_actor_id,
            )
            return {
                "confirmation": confirmation,
                "task": self._public_task(task),
                "view": self.get_task_view(task_id),
            }

    def _extract_work_url_map(self, task_id: str) -> dict[str, Any]:
        """按权威顺序提取各平台的作品身份，后续产物仅补空。"""
        work_url_map: dict[str, Any] = {}

        def fill_missing(
            platform: Any,
            item: Mapping[str, Any],
            fields: Sequence[str],
        ) -> None:
            existing = work_url_map.setdefault(platform, {})
            for field in fields:
                value = item.get(field)
                if isinstance(value, str):
                    value = value.strip()
                if value and not existing.get(field):
                    existing[field] = value

        for artifact_type in (
            "manual_publish_confirmation",
            "url_harvest_result",
            "first_comment_package",
            "first_comment_receipt",
            "platform_adaptation",
            "publish_plan",
        ):
            art = self._store.get_active_artifact(task_id, artifact_type)
            if art and isinstance(art.get("content"), Mapping):
                content = art["content"]
                if artifact_type == "manual_publish_confirmation":
                    published_works = content.get("published_works") or {}
                    if isinstance(published_works, Mapping):
                        for plat, work_info in published_works.items():
                            if isinstance(work_info, Mapping):
                                fill_missing(
                                    plat,
                                    work_info,
                                    ("work_url", "work_id", "comment_keyword"),
                                )
                elif artifact_type == "url_harvest_result":
                    harvested = content.get("harvested") or {}
                    if isinstance(harvested, Mapping):
                        for plat, harvest_info in harvested.items():
                            if isinstance(harvest_info, Mapping):
                                fill_missing(
                                    plat,
                                    harvest_info,
                                    ("work_url", "work_id"),
                                )
                elif artifact_type == "first_comment_package":
                    comments = content.get("comments") or {}
                    if isinstance(comments, Mapping):
                        for plat, c_info in comments.items():
                            if isinstance(c_info, Mapping):
                                fill_missing(
                                    plat,
                                    c_info,
                                    ("work_url", "work_id", "comment_keyword"),
                                )
                elif artifact_type == "first_comment_receipt":
                    platform_results = content.get("platform_results") or {}
                    if isinstance(platform_results, Mapping):
                        for plat, result in platform_results.items():
                            if not isinstance(result, Mapping):
                                continue
                            receipt_identity = dict(result)
                            keyword = result.get("comment_keyword") or result.get(
                                "keyword"
                            )
                            if isinstance(keyword, str) and keyword.strip():
                                receipt_identity["comment_keyword"] = keyword.strip()
                            fill_missing(
                                plat,
                                receipt_identity,
                                ("work_url", "work_id", "comment_keyword"),
                            )
                elif artifact_type in {"platform_adaptation", "publish_plan"}:
                    for plat, p_info in content.items():
                        if isinstance(p_info, Mapping):
                            fill_missing(
                                plat,
                                p_info,
                                ("title", "work_url", "work_id", "comment_keyword"),
                            )
        return work_url_map

    @staticmethod
    def _normalized_review_status(content: Any) -> str:
        if not isinstance(content, Mapping):
            return ""
        value = content.get("status")
        if not isinstance(value, str):
            return ""
        return value.strip().lower().replace("-", "_").replace(" ", "_")

    def _blocked_review_published_identities(
        self, task: Mapping[str, Any]
    ) -> dict[str, dict[str, str]]:
        """只以人工发布确认中列明的平台为范围；未列明的不默认已发布。"""
        task_id = task["task_id"]
        target_platforms: list[str] = []
        for value in task.get("target_platforms") or []:
            if not isinstance(value, str):
                continue
            platform = value.strip()
            if platform and platform not in target_platforms:
                target_platforms.append(platform)
        confirmation = self._store.get_active_artifact(
            task_id, "manual_publish_confirmation"
        )
        confirmation_content = (
            confirmation.get("content") if isinstance(confirmation, Mapping) else None
        )
        if not (
            isinstance(confirmation_content, Mapping)
            and confirmation_content.get("confirmed") is True
        ):
            raise ControlConflict(
                "缺少人工发布确认，不能刷新复盘",
                code="REFRESH_REVIEW_PUBLISH_IDENTITY_INCOMPLETE",
            )
        published = confirmation_content.get("published_works")
        published = published if isinstance(published, Mapping) else {}
        from tax_agents.work_identity import canonical_platform
        from tax_agents.content_performance import summarize_snapshots

        published_by_canonical: dict[str, list[Any]] = {}
        for key, value in published.items():
            if isinstance(key, str):
                published_by_canonical.setdefault(
                    canonical_platform(key), []
                ).append(value)

        identities: dict[str, dict[str, str]] = {}
        for platform in target_platforms:
            if platform in published:
                candidates = [published[platform]]
            else:
                candidates = published_by_canonical.get(
                    canonical_platform(platform), []
                )
                if candidates and sum(
                    canonical_platform(target) == canonical_platform(platform)
                    for target in target_platforms
                ) > 1:
                    if any(
                        key not in target_platforms
                        and canonical_platform(key) == canonical_platform(platform)
                        for key in published
                    ):
                        raise ControlConflict(
                            f"平台 {platform} 发布确认别名无法唯一绑定作品",
                            code="REFRESH_REVIEW_PUBLISH_IDENTITY_INCOMPLETE",
                        )
                    # 长文的确证不等于微头条的确证，反之亦然。
                    candidates = []
            if any(not isinstance(candidate, Mapping) for candidate in candidates):
                raise ControlConflict(
                    f"平台 {platform} 已列为已发布但身份格式无效，不能刷新复盘",
                    code="REFRESH_REVIEW_PUBLISH_IDENTITY_INCOMPLETE",
                )
            if len(candidates) > 1:
                raise ControlConflict(
                    f"平台 {platform} 有多份发布确认身份，无法唯一绑定作品",
                    code="REFRESH_REVIEW_PUBLISH_IDENTITY_INCOMPLETE",
                )
            if not candidates:
                # 未在人工发布确认中列为 published 的目标平台：不强迫补发布、
                # 不默认 published_t0，也不进入真实样本判断。
                continue
            info = candidates[0]
            work_url = str(info.get("work_url") or "").strip()
            work_id = str(info.get("work_id") or "").strip()
            validated = summarize_snapshots([{"meta": {**info, "platform": platform}}])
            if (not work_url and not work_id) or not validated["works"] or validated["rejected"]:
                raise ControlConflict(
                    f"平台 {platform} 已列为已发布但缺少作品身份，不能刷新复盘",
                    code="REFRESH_REVIEW_PUBLISH_IDENTITY_INCOMPLETE",
                )
            identities[platform] = {"work_url": work_url, "work_id": work_id}
        return identities

    def _data_review_enrichment(self, inputs: dict, task: dict) -> dict:
        from tax_agents import context_enrichment

        if task.get("workflow_mode") == "community":
            return context_enrichment.build_data_review_enrichment(inputs, task, [])
        provider = getattr(self, "_review_metrics_provider", None)
        if provider is None:
            return context_enrichment.enrich_for_stage("data_review", inputs, task)
        try:
            records = provider(task["task_id"])
            if not isinstance(records, list):
                records = []
        except Exception:
            logger.exception("复盘样本只读查询失败，task_id=%s", task["task_id"])
            records = []
        return context_enrichment.build_data_review_enrichment(inputs, task, records)

    def _blocked_review_new_samples(
        self,
        task: Mapping[str, Any],
        identities: Mapping[str, Mapping[str, str]],
        *,
        cutoff: datetime | None,
    ) -> tuple[list[dict[str, Any]], list[Mapping[str, Any]]]:
        """复用 data_review 现有判据：新样本决定资格，当前观测用于指标合并。"""
        from tax_agents.work_identity import canonical_platform
        from tax_agents.content_performance import normalize_observed_metrics, summarize_snapshots
        from tax_agents.review_metrics_projection import review_metrics_rows

        confirmation = self._store.get_active_artifact(
            task["task_id"], "manual_publish_confirmation"
        )
        try:
            enrichment = self._data_review_enrichment(
                {"manual_publish_confirmation": confirmation},
                dict(task),
            )
        except Exception:
            logger.exception(
                "阻断复盘刷新读取 data_review 真实指标失败，task_id=%s",
                task["task_id"],
            )
            enrichment = {}
        real_metrics = (
            enrichment.get("_enrichment_real_metrics")
            if isinstance(enrichment, Mapping)
            else None
        )
        if not (
            isinstance(real_metrics, Mapping)
            and real_metrics.get("status") == "observed_sample"
        ):
            raise ControlConflict(
                "阻断后还没有新的真实平台样本，维持现状，不补 0、不伪造互动",
                code="REFRESH_REVIEW_EVIDENCE_MISSING",
            )
        results = real_metrics.get("results")
        if not isinstance(results, Sequence) or isinstance(results, (str, bytes)):
            results = []
        confirmed_by_platform: dict[str, list[Mapping[str, str]]] = {}
        for platform, identity in identities.items():
            confirmed_by_platform.setdefault(
                canonical_platform(platform), []
            ).append(identity)

        new_samples: list[dict[str, Any]] = []
        current_rows = review_metrics_rows(real_metrics)
        seen: set[tuple[str, str]] = set()
        for work in results:
            if not isinstance(work, Mapping):
                continue
            platform = canonical_platform(work.get("platform"))
            confirmed = confirmed_by_platform.get(platform)
            if not confirmed:
                continue
            work_url = str(work.get("url") or "").strip()
            work_id = str(work.get("work_id") or "").strip()
            work_summary = summarize_snapshots([{"meta": {
                "platform": platform, "work_url": work_url, "work_id": work_id,
            }}])
            if not work_summary["works"] or work_summary["rejected"]:
                continue
            work_key = work_summary["works"][0]["identity"]
            matched_identity = None
            for identity in confirmed:
                confirmed_summary = summarize_snapshots([
                    {"meta": {**identity, "platform": platform}}
                ])
                if confirmed_summary["works"] and confirmed_summary["works"][0]["identity"] == work_key:
                    matched_identity = identity
                    break
            if matched_identity is None:
                continue
            captured_at = self._parse_utc_timestamp(work.get("captured_at"))
            values = normalize_observed_metrics(
                work["metrics"] if isinstance(work.get("metrics"), Mapping)
                else {"reads": work.get("reads_cumulative"), "likes": work.get("likes")}
            )
            reads = values["reads"]
            if captured_at is None or reads is None:
                continue
            sample_key = (platform, work_id or work_url)
            if sample_key in seen:
                continue
            seen.add(sample_key)
            sample_url = work_url or str(matched_identity.get("work_url") or "")
            sample_id = work_id or str(matched_identity.get("work_id") or "")
            fields = ["reads"]
            if values["likes"] is not None:
                fields.append("likes")
            # Payload保留所有确证作品的完整观测；资格仍由有效reads、真实采集时刻
            # 和阻断后cutoff决定，不能为保留其他真实字段而放宽刷新资格。
            if cutoff is not None and captured_at <= cutoff:
                continue
            new_samples.append(
                {
                    "platform": platform,
                    "work_url": sample_url,
                    "work_id": sample_id,
                    "recorded_at": str(work.get("captured_at") or ""),
                    "fields": fields,
                }
            )
        if not new_samples:
            raise ControlConflict(
                "阻断后还没有新的真实平台样本，维持现状，不补 0、不伪造互动",
                code="REFRESH_REVIEW_EVIDENCE_MISSING",
            )
        return new_samples, current_rows

    def _blocked_review_metrics_payload(
        self,
        task: Mapping[str, Any],
        *,
        identities: Mapping[str, Mapping[str, str]],
        samples: Sequence[Mapping[str, Any]],
        sample_rows: Sequence[Mapping[str, Any]],
        authorization: Mapping[str, Any],
    ) -> dict[str, Any]:
        """保留既有基线存在防护，从真实样本重新构造复盘输入。"""
        from tax_agents.review_metrics_projection import build_review_metrics_payload

        task_id = task["task_id"]
        baseline_artifact = self._store.get_active_artifact(task_id, "platform_metrics")
        baseline_content = (
            baseline_artifact.get("content")
            if isinstance(baseline_artifact, Mapping)
            else None
        )
        if not (isinstance(baseline_content, Mapping)
                and isinstance(baseline_content.get("platforms"), Mapping)
                and baseline_content["platforms"]):
            # 首发T0构建器会向DataStore归档作品；复盘检查前不得借它写仓。
            raise ControlConflict(
                "缺少可用的已发布指标基线，不能受控刷新复盘",
                code="REFRESH_REVIEW_BASELINE_MISSING",
            )
        payload = build_review_metrics_payload(task, identities, sample_rows, source="review_refresh")
        confirmation = self._store.get_active_artifact(task_id, "manual_publish_confirmation")
        payload["review_refresh"] = {
            **dict(authorization),
            "baseline_metrics_artifact_id": baseline_artifact["artifact_id"],
            "manual_publish_confirmation_artifact_id": (
                confirmation.get("artifact_id") if isinstance(confirmation, Mapping) else None
            ),
            "new_samples": [dict(sample) for sample in samples],
        }
        return payload

    def _prepare_blocked_performance_review_refresh(
        self,
        task: Mapping[str, Any],
        *,
        metrics: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """V091 窄路径：只重开被 performance_review 自己声明 blocked 的复盘。"""
        task_id = task["task_id"]
        if task.get("current_stage") != BLOCKED_REVIEW_STAGE_ID:
            raise ControlConflict(
                "只有数据复盘阶段的产物声明 blocked 才支持受控刷新",
                code="REFRESH_REVIEW_BLOCKED_SCOPE_INVALID",
            )
        if metrics is not None:
            raise ControlConflict(
                "受控复盘刷新只接受真实平台样本，不接受请求方自带指标",
                code="REFRESH_REVIEW_METRICS_NOT_ALLOWED",
            )
        if self._store.list_gate_instances(task_id, "open"):
            raise ControlConflict(
                "任务仍有开放门禁，不能刷新复盘",
                code="REFRESH_REVIEW_IN_FLIGHT",
            )
        if self._store.list_recoverable_runs(task_id):
            raise ControlConflict(
                "任务仍有在途或结果待核实的执行，不能刷新复盘",
                code="REFRESH_REVIEW_IN_FLIGHT",
            )

        errors = self._store.list_errors(task_id)
        latest_error = errors[-1] if errors else None
        if not (
            isinstance(latest_error, Mapping)
            and latest_error.get("stage_id") == BLOCKED_REVIEW_STAGE_ID
            and latest_error.get("code") == BLOCKED_REVIEW_ERROR_CODE
            and latest_error.get("retryable") is False
            and latest_error.get("idempotent") is True
        ):
            raise ControlConflict(
                "当前阻断不是数据复盘产物声明 blocked，不能使用受控刷新",
                code="REFRESH_REVIEW_BLOCKED_ERROR_INVALID",
            )

        stage_runs = [
            run
            for run in self._store.list_stage_runs(task_id)
            if run.get("stage_id") == BLOCKED_REVIEW_STAGE_ID
        ]
        blocked_run = stage_runs[-1] if stage_runs else None
        run_error = blocked_run.get("error") if isinstance(blocked_run, Mapping) else None
        run_error = run_error if isinstance(run_error, Mapping) else {}
        run_error_payload = run_error.get("payload")
        run_error_payload = (
            run_error_payload if isinstance(run_error_payload, Mapping) else {}
        )
        blocked_finished_at = (
            self._parse_utc_timestamp(blocked_run.get("finished_at"))
            if isinstance(blocked_run, Mapping)
            else None
        )
        if not (
            isinstance(blocked_run, Mapping)
            and blocked_run.get("status") == "blocked"
            and run_error.get("retryable") is False
            and run_error_payload.get("code") == BLOCKED_REVIEW_ERROR_CODE
            and blocked_finished_at is not None
        ):
            raise ControlConflict(
                "最近一次数据复盘不是不可重试的产物声明阻断，不能受控刷新",
                code="REFRESH_REVIEW_BLOCKED_ERROR_INVALID",
            )

        report = self._store.get_active_artifact(task_id, "supervision_report")
        report_content = report.get("content") if isinstance(report, Mapping) else None
        performance_review = self._store.get_active_artifact(
            task_id, BLOCKED_REVIEW_ARTIFACT_TYPE
        )
        performance_review_content = (
            performance_review.get("content")
            if isinstance(performance_review, Mapping)
            else None
        )
        checks = report_content.get("checks") if isinstance(report_content, Mapping) else None
        declared_blocked_check = any(
            isinstance(check, Mapping)
            and check.get("code") == BLOCKED_REVIEW_ERROR_CODE
            and check.get("artifact_type") == BLOCKED_REVIEW_ARTIFACT_TYPE
            for check in (checks or [])
        )
        evaluated_ids = (
            report_content.get("evaluated_artifact_ids")
            if isinstance(report_content, Mapping)
            else None
        )
        if not (
            isinstance(report_content, Mapping)
            and report_content.get("outcome") == "blocked"
            and report_content.get("status") == "blocked"
            and report_content.get("reason_code") == BLOCKED_REVIEW_ERROR_CODE
            and report_content.get("stage_id") == BLOCKED_REVIEW_STAGE_ID
            and report_content.get("execution_epoch")
            == blocked_run.get("execution_epoch")
            and report_content.get("task_execution_epoch")
            == task.get("execution_epoch")
            and run_error_payload.get("report_artifact_id") == report.get("artifact_id")
            and report.get("producer_stage") == BLOCKED_REVIEW_STAGE_ID
            and declared_blocked_check
            and isinstance(performance_review, Mapping)
            and performance_review.get("producer_stage") == BLOCKED_REVIEW_STAGE_ID
            and isinstance(evaluated_ids, list)
            and performance_review.get("artifact_id") in evaluated_ids
            and performance_review.get("artifact_id")
            in (blocked_run.get("output_artifact_ids") or [])
            and self._normalized_review_status(performance_review_content)
            in BLOCKED_REVIEW_OUTPUT_STATUSES
        ):
            raise ControlConflict(
                "阻断不是 performance_review 产物自己声明的，不能受控刷新",
                code="REFRESH_REVIEW_BLOCKED_OUTPUT_INVALID",
            )
        report_evidence = latest_error.get("evidence")
        report_cited = any(
            isinstance(item, Mapping)
            and item.get("report_artifact_id") == report.get("artifact_id")
            for item in (report_evidence or [])
        )
        if not report_cited:
            raise ControlConflict(
                "阻断错误未绑定当前复盘报告，不能受控刷新",
                code="REFRESH_REVIEW_BLOCKED_OUTPUT_INVALID",
            )

        identities = self._blocked_review_published_identities(task)
        samples, sample_rows = self._blocked_review_new_samples(
            task, identities, cutoff=blocked_finished_at
        )
        authorization = {
            "mode": "blocked_performance_review_refresh",
            "blocked_stage_run_id": blocked_run.get("stage_run_id"),
            "blocked_error_id": latest_error.get("error_id"),
            "blocked_artifact_id": performance_review.get("artifact_id"),
            "supervision_report_id": report.get("artifact_id"),
            "blocked_finished_at": blocked_run.get("finished_at"),
            "sample_platforms": sorted(sample["platform"] for sample in samples),
            "sample_recorded_at": {
                sample["platform"]: sample["recorded_at"] for sample in samples
            },
        }
        metrics_payload = self._blocked_review_metrics_payload(
            task,
            identities=identities,
            samples=samples,
            sample_rows=sample_rows,
            authorization=authorization,
        )
        return {"metrics_payload": metrics_payload, "authorization": authorization}

    def _review_sample_was_consumed(
        self, task_id: str, metrics_artifact_id: str | None, sample_digest: str
    ) -> bool:
        """Bind consumption to the successful run, not model-produced status."""
        if not metrics_artifact_id or not sample_digest:
            return False
        review = self._store.get_active_artifact(task_id, "performance_review")
        if not isinstance(review, Mapping):
            return False
        if metrics_artifact_id not in (review.get("parent_ids") or []):
            return False
        return any(
            run.get("stage_id") == "data_review"
            and run.get("status") == "succeeded"
            and review["artifact_id"] in (run.get("output_artifact_ids") or [])
            for run in self._store.list_stage_runs(task_id)
        )

    @staticmethod
    def _review_metrics_artifact_is_observed(artifact: Mapping[str, Any]) -> bool:
        """Service-written marker binding a prepared payload to real samples."""
        return any(
            isinstance(item, Mapping)
            and item.get("input_mode") == "observed_provider"
            for item in (artifact.get("evidence") or [])
        )

    @staticmethod
    def _blocked_review_refresh_authorization(
        refresh: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        """Read the blocked-refresh authorization in its real persisted shape.

        `_blocked_review_metrics_payload` flattens the authorization fields into
        `review_refresh` alongside the baseline/sample metadata; older prepared
        payloads may still carry a nested `authorization` object. Both shapes
        are read without changing the stored external contract.
        """
        nested = refresh.get("authorization")
        if isinstance(nested, Mapping):
            return dict(nested)
        keys = (
            "mode",
            "blocked_stage_run_id",
            "blocked_error_id",
            "blocked_artifact_id",
            "supervision_report_id",
            "blocked_finished_at",
            "sample_platforms",
            "sample_recorded_at",
        )
        if refresh.get("mode") != "blocked_performance_review_refresh" or any(
            key not in refresh for key in keys
        ):
            return None
        return {key: refresh[key] for key in keys}

    def _consumed_review_sample_payloads(self, task_id: str) -> list[dict[str, Any]]:
        """Restore every observation set a succeeded review actually consumed.

        The active platform_metrics may already be an unconsumed pending set;
        that must neither erase nor replace the success baseline. Only
        service-prepared observed payloads bound to a succeeded data_review
        output participate—failed, blocked and pending runs never do.
        """
        payloads: list[dict[str, Any]] = []
        seen: set[str] = set()
        for run in self._store.list_stage_runs(task_id):
            if run.get("stage_id") != "data_review" or run.get("status") != "succeeded":
                continue
            for artifact_id in run.get("output_artifact_ids") or []:
                try:
                    review = self._store.get_artifact(artifact_id)
                except (KeyError, ValueError):
                    continue
                if not isinstance(review, Mapping) or review.get(
                    "artifact_type"
                ) != "performance_review":
                    continue
                for parent_id in review.get("parent_ids") or []:
                    if parent_id in seen:
                        continue
                    try:
                        metrics = self._store.get_artifact(parent_id)
                    except (KeyError, ValueError):
                        continue
                    content = (
                        metrics.get("content")
                        if isinstance(metrics, Mapping)
                        else None
                    )
                    evidence = (
                        metrics.get("evidence")
                        if isinstance(metrics, Mapping)
                        else None
                    )
                    if not isinstance(content, Mapping):
                        continue
                    if not any(
                        isinstance(item, Mapping)
                        and item.get("input_mode") == "observed_provider"
                        for item in (evidence or [])
                    ):
                        continue
                    seen.add(parent_id)
                    payloads.append(content)
        return payloads

    def _pending_review_metrics_is_reusable(
        self, task_id: str, artifact: Mapping[str, Any]
    ) -> bool:
        """A pending sample set may be reused only while no recovery is owed."""
        task = self._store.get_task(task_id)
        if task.get("status") != "ready" or task.get("current_stage") != "data_review":
            return False
        if self._store.list_recoverable_runs(task_id):
            return False
        if self._store.list_gate_instances(task_id, "open"):
            return False
        prepared_at = self._parse_utc_timestamp(artifact.get("created_at"))
        if prepared_at is None:
            return False
        for run in self._store.list_stage_runs(task_id):
            if run.get("stage_id") != "data_review":
                continue
            if run.get("status") not in {"failed", "blocked"}:
                continue
            started = self._parse_utc_timestamp(run.get("started_at"))
            # A failed/blocked attempt after preparation must go through the
            # existing recovery gate instead of silently resuming the sample.
            if started is None or started >= prepared_at:
                return False
        return True

    def prepare_performance_review(
        self,
        task_id: str,
        *,
        metrics: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """保存最新指标并将任务回拨到 data_review 阶段。

        不调用 LLM；真实样本查询可能等待data RPC，HTTP调用方须在线程中执行。
        后续由调用方异步触发 run_task 跑 LLM 复盘。
        """
        with self._task_execution_lock(task_id):
            return self._prepare_performance_review_locked(task_id, metrics=metrics)

    def _prepare_performance_review_locked(
        self,
        task_id: str,
        *,
        metrics: dict[str, Any] | None,
    ) -> dict[str, Any]:
        task = self._store.get_task(task_id)
        blocked_refresh: dict[str, Any] | None = None
        source_artifact_ids: dict[str, str | None] = {}
        if task["status"] == "blocked":
            if task.get("current_stage") != BLOCKED_REVIEW_STAGE_ID:
                raise ControlConflict(
                    "只有已完成或复盘中的任务支持更新复盘报告",
                    code="REFRESH_REVIEW_STATUS_INVALID",
                )
            # V091 窄路径：仅 performance_review 自己声明 blocked + 人工发布身份
            # 已确证 + 出现阻断后的真实新样本。recover 的 TASK_BLOCKED 语义不变。
            for artifact_type in (
                "manual_publish_confirmation", "performance_review",
                "supervision_report", "platform_metrics",
            ):
                artifact = self._store.get_active_artifact(task_id, artifact_type)
                source_artifact_ids[artifact_type] = (
                    artifact.get("artifact_id") if isinstance(artifact, Mapping) else None
                )
            blocked_refresh = self._prepare_blocked_performance_review_refresh(
                task, metrics=metrics
            )
        elif task["status"] not in {"completed", "waiting_input", "ready"}:
            raise ControlConflict(
                "只有已完成或复盘中的任务支持更新复盘报告",
                code="REFRESH_REVIEW_STATUS_INVALID",
            )
        runtime = load_workflow_runtime(task["workflow_snapshot"])
        if "data_review" not in runtime.stages_by_id:
            raise ControlConflict(
                "当前工作流未包含数据复盘阶段",
                code="DATA_REVIEW_STAGE_MISSING",
            )

        # 1. 构造/获取最新 platform_metrics
        refresh_samples: Sequence[Mapping[str, Any]] = []
        if blocked_refresh is not None:
            metrics_payload = blocked_refresh["metrics_payload"]
            refresh_samples = metrics_payload["review_refresh"]["new_samples"]
        elif metrics and isinstance(metrics, dict):
            metrics_payload = metrics
        else:
            from tax_agents.review_metrics_projection import build_review_metrics_payload

            for artifact_type in (
                "manual_publish_confirmation", "performance_review",
                "supervision_report", "platform_metrics",
            ):
                artifact = self._store.get_active_artifact(task_id, artifact_type)
                source_artifact_ids[artifact_type] = (
                    artifact.get("artifact_id") if isinstance(artifact, Mapping) else None
                )
            identities = self._blocked_review_published_identities(task)
            refresh_samples, sample_rows = self._blocked_review_new_samples(task, identities, cutoff=None)
            metrics_payload = build_review_metrics_payload(
                task, identities, sample_rows, source="review_refresh"
            )
            metrics_payload["review_refresh"] = {
                "mode": "automatic_performance_review_refresh",
                "source_artifact_ids": dict(source_artifact_ids),
            }

        if not (blocked_refresh is None and isinstance(metrics, dict) and metrics):
            from tax_agents.content_performance import normalize_observed_metrics, summarize_snapshots

            summary = metrics_payload.get("summary")
            observed_count = summary.get("observed_work_count") if isinstance(summary, Mapping) else None

            def observed_point(platform, item, timestamp):
                captured = self._parse_utc_timestamp(timestamp)
                identity = summarize_snapshots([{"meta": {
                    "platform": platform, "work_id": item.get("work_id"),
                    "work_url": item.get("work_url"),
                }}])
                if captured is None or not identity["works"] or identity["rejected"]:
                    return None
                return (*identity["works"][0]["identity"], captured)

            accepted_points = set()
            for platform, item in (metrics_payload.get("platforms") or {}).items():
                if not isinstance(item, Mapping) or item.get("observation") != "observed":
                    continue
                values = item["metrics"] if isinstance(item.get("metrics"), Mapping) else item
                if normalize_observed_metrics(values)["reads"] is not None:
                    accepted_points.add(observed_point(platform, item, item.get("observed_at")))
            qualifying_points = {
                observed_point(sample.get("platform"), sample, sample.get("recorded_at"))
                for sample in refresh_samples
            }
            accepted_points.discard(None)
            qualifying_points.discard(None)
            if (type(observed_count) is not int or observed_count <= 0
                    or not accepted_points.intersection(qualifying_points)):
                raise ControlConflict(
                    "没有可用于复盘的真实确证作品观测，保留既有复盘与指标",
                    code="REFRESH_REVIEW_EVIDENCE_MISSING",
                )

            # 服务在准备阶段冻结样本摘要：blocked 与普通 prepare 规则一致。
            # 成功消费只认成功执行链，不认项目状态字段。
            from tax_agents.review_metrics_projection import (
                review_sample_history_state,
                review_sample_state,
            )

            current_state = review_sample_state(None, metrics_payload)
            if current_state["state"] == "invalid":
                raise ControlConflict(
                    "复盘样本的身份或采集时刻不可比较，保留既有复盘与指标",
                    code="REFRESH_REVIEW_SAMPLE_INVALID",
                )
            metrics_payload["review_refresh"].update(
                sample_digest=current_state["digest"],
                sample_count=current_state["sample_count"],
            )
            sample_digest = current_state["digest"]
            pending_metrics = self._store.get_active_artifact(
                task_id, "platform_metrics"
            )
            pending_content = (
                pending_metrics.get("content")
                if isinstance(pending_metrics, Mapping)
                and self._review_metrics_artifact_is_observed(pending_metrics)
                else None
            )
            sample_state = review_sample_history_state(
                [
                    *self._consumed_review_sample_payloads(task_id),
                    pending_content,
                ],
                metrics_payload,
            )
        else:
            sample_digest = None
            pending_metrics = None
            pending_content = None
            sample_state = None

        metrics_evidence: dict[str, Any] = {
            "source": (
                "blocked_review_refresh"
                if blocked_refresh is not None
                else "refresh_performance_review"
            ),
            "actor": self._user_actor_id,
            "input_mode": (
                "explicit_metrics"
                if blocked_refresh is None and isinstance(metrics, dict) and metrics
                else "observed_provider"
            ),
        }
        if blocked_refresh is not None:
            metrics_evidence["authorization"] = blocked_refresh["authorization"]

        write_transaction = getattr(self._store, "transaction", None)
        with (
            write_transaction()
            if callable(write_transaction)
            else nullcontext()
        ):
            # 真实 reader 可能跨进程等待；提交时再次绑定任务和所有来源版本，
            # 不能用读取结束后的新 revision 覆盖并发修改或新的阻断依据。
            self.ensure_task_write_allowed(task_id)
            current = self._store.get_task(task_id)
            changed = current["revision"] != task["revision"]
            for artifact_type, artifact_id in source_artifact_ids.items():
                active = self._store.get_active_artifact(task_id, artifact_type)
                active_id = active.get("artifact_id") if isinstance(active, Mapping) else None
                changed = changed or active_id != artifact_id
            if blocked_refresh is not None:
                current_errors = self._store.list_errors(task_id)
                current_runs = [
                    run for run in self._store.list_stage_runs(task_id)
                    if run.get("stage_id") == BLOCKED_REVIEW_STAGE_ID
                ]
                authorization = blocked_refresh["authorization"]
                changed = changed or (
                    not current_errors or not current_runs
                    or current_errors[-1]["error_id"] != authorization["blocked_error_id"]
                    or current_runs[-1]["stage_run_id"] != authorization["blocked_stage_run_id"]
                    or bool(self._store.list_recoverable_runs(task_id))
                    or bool(self._store.list_gate_instances(task_id, "open"))
                )
            if changed:
                raise ControlConflict(
                    "读取复盘证据期间任务或来源版本已变化，请重新核对",
                    code="REFRESH_REVIEW_STATE_CHANGED",
                )
            if sample_state is not None:
                pending_refresh = (
                    pending_content.get("review_refresh")
                    if isinstance(pending_content, Mapping)
                    else None
                )
                # 同一 pending 样本集准备态未被执行链消费：复用原指标工件与
                # 原授权，不新写版本/事件/revision，让现有执行继续。样本集
                # 以规范化内容双向相等判定，不信任模型侧声明。
                pending_matches = (
                    isinstance(pending_metrics, Mapping)
                    and isinstance(pending_refresh, Mapping)
                    and review_sample_state(
                        pending_content, metrics_payload
                    )["state"] == "consumed"
                    and review_sample_state(
                        metrics_payload, pending_content
                    )["state"] == "consumed"
                )
                reusable = (
                    sample_state["state"] == "consumed"
                    and pending_matches
                    and not self._review_sample_was_consumed(
                        task_id, pending_metrics.get("artifact_id"), sample_digest
                    )
                    and self._pending_review_metrics_is_reusable(
                        task_id, pending_metrics
                    )
                )
                if reusable:
                    reused = {
                        "metrics_artifact": pending_metrics,
                        "status": "review_preparing",
                        "reused": True,
                    }
                    if pending_refresh.get("mode") == (
                        "blocked_performance_review_refresh"
                    ):
                        reused["refresh_mode"] = (
                            "blocked_performance_review_refresh"
                        )
                        authorization = (
                            self._blocked_review_refresh_authorization(
                                pending_refresh
                            )
                        )
                        if authorization is not None:
                            reused["authorization"] = authorization
                    return reused
                if sample_state["state"] != "new":
                    code = {
                        "consumed": "REFRESH_REVIEW_SAMPLE_CONSUMED",
                        "conflict": "REFRESH_REVIEW_SAMPLE_CONFLICT",
                    }.get(sample_state["state"], "REFRESH_REVIEW_SAMPLE_INVALID")
                    raise ControlConflict(
                        "本轮没有未消费的新观测，或观测身份/内容冲突；保留原复盘",
                        code=code,
                    )
            metrics_artifact = self._store.save_artifact(
                task_id,
                "platform_metrics",
                content=metrics_payload,
                producer_stage="data_review",
                producer_agent="human",
                evidence=(metrics_evidence,),
            )

            # 2. 如果任务已处于 completed，将其临时回拨为 data_review ready 状态以执行复盘
            self._store.update_task(
                task_id,
                expected_revision=task["revision"],
                status="ready",
                current_stage="data_review",
            )
            event_payload: dict[str, Any] = {
                "metrics_artifact_id": metrics_artifact["artifact_id"],
                "sync_source": metrics_payload.get("sync_source"),
            }
            if blocked_refresh is not None:
                event_payload["refresh_mode"] = "blocked_performance_review_refresh"
                event_payload["authorization"] = blocked_refresh["authorization"]
            self._store.append_event(
                task_id,
                "control.review_refreshed",
                event_payload,
                actor=self._user_actor_id,
            )

        result: dict[str, Any] = {
            "metrics_artifact": metrics_artifact,
            "status": "review_preparing",
        }
        if blocked_refresh is not None:
            result["refresh_mode"] = "blocked_performance_review_refresh"
            result["authorization"] = blocked_refresh["authorization"]
        return result

    def refresh_performance_review(
        self,
        task_id: str,
        *,
        metrics: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """同步版：保存指标 + 跑 LLM 复盘（向后兼容，仅内部调用）。

        blocked/data_review 的窄路径复用同一个 prepare：只有 performance_review
        自己声明 blocked、人工发布身份齐全且出现新真实样本时才会走到这里。
        """
        with self._task_execution_lock(task_id):
            prep = self._prepare_performance_review_locked(task_id, metrics=metrics)
            run_result = self._run_task_locked(task_id, max_steps=10)
            return {
                "metrics_artifact": prep["metrics_artifact"],
                "run_result": run_result,
                "view": self.get_task_view(task_id),
            }

    def rework_task(
        self,
        task_id: str,
        *,
        reason: str,
        platforms: Sequence[str] | None = None,
        scope: str = "copy",
        target_stage: str | None = None,
        client_request_id: str | None = None,
    ) -> dict[str, Any]:
        client_request_id = _require_client_request_id(client_request_id)
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("退回原因必须是非空字符串")
        if scope not in {"copy", "media"}:
            raise ValueError("返工范围必须是 copy 或 media")
        if target_stage is not None and target_stage not in MANUAL_REWORK_TARGET_STAGES:
            raise ControlConflict(
                "返工目标阶段只能是内容生产或质检工作阶段",
                code="REWORK_TARGET_STAGE_INVALID",
            )
        if target_stage is not None and (scope != "copy" or platforms is not None):
            raise ControlConflict(
                "显式目标阶段不能与平台或媒体范围返工同时使用",
                code="REWORK_TARGET_STAGE_CONFLICT",
            )
        with self._task_execution_lock(task_id), self._store.transaction():
            task = self._store.get_task(task_id)
            if task["status"] in {"completed", "cancelled"}:
                raise ControlConflict(
                    "已结束任务不能退回重做", code="TASK_REWORK_NOT_ALLOWED"
                )
            runtime = load_workflow_runtime(task["workflow_snapshot"])
            scoped_feedback: dict[str, Any] | None = None
            preserve_artifact_types: set[str] | None = None
            if scope == "media":
                if platforms is None:
                    raise ControlConflict(
                        "媒体返修必须指定目标平台",
                        code="SCOPED_REWORK_PLATFORMS_INVALID",
                    )
                scoped_feedback = self._prepare_scoped_media_rework(task, platforms)
                rework_stage = "media_production"
                # 已填平台也允许仅重做目标媒体：保留原平台文案与已填草稿，
                # 其余平台的媒体资产由执行器从上一版媒体包原样合并。
                preserve_artifact_types = {"platform_copy", "filled_draft"}
            elif platforms is not None:
                scoped_feedback = self._prepare_scoped_platform_rework(
                    task,
                    platforms,
                )
                rework_stage = "platform_adaptation"
                preserve_artifact_types = {
                    "platform_copy",
                    "filled_draft",
                    "media_package",
                    "reviewed_media_package",
                }
            else:
                if target_stage is not None:
                    current_stage = str(task["current_stage"])
                    if current_stage not in runtime.stage_order:
                        raise ControlConflict(
                            "当前任务阶段无效，无法受理返工",
                            code="TASK_REWORK_NOT_AVAILABLE",
                        )
                    if runtime.stage_order.index(target_stage) > runtime.stage_order.index(current_stage):
                        raise ControlConflict(
                            "返工目标阶段不能晚于当前阶段",
                            code="REWORK_TARGET_STAGE_FORWARD",
                        )
                    rework_stage = target_stage
                else:
                    rework_stage = (
                        "intake"
                        if self._has_stale_initial_task_inputs(task_id)
                        else self._earliest_invalid_stage(task_id)
                    )
            if rework_stage not in runtime.stages_by_id:
                raise ControlConflict(
                    "没有可退回的失效阶段", code="TASK_REWORK_NOT_AVAILABLE"
                )
            self._start_rework_cycle(
                task,
                runtime,
                rework_stage,
                reason=reason.strip(),
                preserve_artifact_types=preserve_artifact_types,
                feedback_details=scoped_feedback,
                client_request_id=client_request_id,
            )
            feedback = self._store.get_active_artifact(
                task_id, "human_rework_feedback"
            )
            updated_task = self._store.get_task(task_id)
            feedback_id = (
                None if feedback is None else str(feedback["artifact_id"])
            )
            execution_epoch = updated_task["execution_epoch"]
        return {
            "rework_stage": rework_stage,
            "view": self.get_task_view(task_id),
            "rework_feedback_artifact_id": feedback_id,
            "execution_epoch": execution_epoch,
            "client_request_id": client_request_id,
        }

    def find_rework_feedback(
        self, task_id: str, client_request_id: str
    ) -> dict[str, Any]:
        """按任务和请求号只读查找返修回执，包含已被后续返修替代的历史行。"""
        request_id = _require_client_request_id(client_request_id)
        if request_id is None:
            raise ControlValidationError(
                "client_request_id 必须是 1 到 64 位的请求号",
                code="REWORK_REQUEST_ID_INVALID",
            )
        self._store.get_task(task_id)
        matches = []
        for artifact in self._store.list_artifacts(
            task_id, "human_rework_feedback"
        ):
            content = artifact.get("content")
            if (
                isinstance(content, dict)
                and content.get("client_request_id") == request_id
            ):
                matches.append(artifact)
        if not matches:
            return {"matched": False, "client_request_id": request_id}
        selected = matches[-1]
        return {
            "matched": True,
            "client_request_id": request_id,
            "artifact_id": selected["artifact_id"],
            "status": selected["status"],
            "content": selected["content"],
        }

    def _prepare_scoped_media_rework(
        self,
        task: Mapping[str, Any],
        platforms: Sequence[str],
    ) -> dict[str, Any]:
        """已填平台的受控媒体返修：只允许 media_production 重做目标媒体。"""
        if isinstance(platforms, (str, bytes)) or not isinstance(platforms, Sequence):
            raise ControlConflict(
                "媒体返修平台必须是非空数组",
                code="SCOPED_REWORK_PLATFORMS_INVALID",
            )
        repair_platforms: list[str] = []
        for raw_platform in platforms:
            if not isinstance(raw_platform, str) or not raw_platform.strip():
                raise ControlConflict(
                    "媒体返修平台必须是非空字符串",
                    code="SCOPED_REWORK_PLATFORMS_INVALID",
                )
            platform = raw_platform.strip()
            if platform in repair_platforms:
                raise ControlConflict(
                    "媒体返修平台不得重复",
                    code="SCOPED_REWORK_PLATFORMS_INVALID",
                )
            repair_platforms.append(platform)
        if not repair_platforms:
            raise ControlConflict(
                "媒体返修平台不能为空",
                code="SCOPED_REWORK_PLATFORMS_INVALID",
            )
        target_platforms = task.get("target_platforms")
        if not isinstance(target_platforms, list) or any(
            platform not in target_platforms for platform in repair_platforms
        ):
            raise ControlConflict(
                "媒体返修平台不属于当前任务",
                code="SCOPED_REWORK_PLATFORM_NOT_TARGETED",
            )
        task_id = str(task["task_id"])
        platform_copy = self._store.get_active_artifact(task_id, "platform_copy")
        media_package = self._store.get_active_artifact(task_id, "media_package")
        if platform_copy is None or media_package is None:
            raise ControlConflict(
                "媒体返修需要保留当前平台文案和上一版媒体包",
                code="SCOPED_REWORK_NOT_AVAILABLE",
            )
        platform_content = platform_copy.get("content")
        platform_versions = (
            platform_content.get("platform_versions")
            if isinstance(platform_content, Mapping)
            else None
        )
        if not isinstance(platform_versions, Mapping):
            raise ControlConflict(
                "当前平台文案缺少逐平台版本",
                code="SCOPED_REWORK_NOT_AVAILABLE",
            )
        platform_plan = self._store.get_active_artifact(task_id, "platform_plan")
        plan_content = (
            platform_plan.get("content")
            if isinstance(platform_plan, Mapping)
            and isinstance(platform_plan.get("content"), Mapping)
            else None
        )
        # 媒体返修的前提是「平台文案一格都不动」。这里同时留下逐平台文案摘要，
        # 批准包阶段会逐平台回核；safe_fill 再凭它把保留平台当作硬只读边界。
        original_hashes: dict[str, str] = {}
        try:
            for platform in target_platforms:
                version = platform_versions.get(platform)
                if not isinstance(version, Mapping):
                    raise ValueError(f"{platform} 平台版本不存在")
                report = analyze_platform_version(platform, version, plan_content, profile_id=task.get("profile_id", "general"))
                original_hashes[platform] = platform_content_hash(report)
        except (TypeError, ValueError) as exc:
            raise ControlConflict(
                f"当前平台文案无法建立媒体返修快照：{exc}",
                code="SCOPED_REWORK_NOT_AVAILABLE",
            ) from exc
        filled_draft = self._store.get_active_artifact(task_id, "filled_draft")
        filled_content = (
            filled_draft.get("content") if isinstance(filled_draft, Mapping) else None
        )
        results = (
            filled_content.get("platform_results")
            if isinstance(filled_content, Mapping)
            else None
        )
        filled_platforms: list[str] = []
        for platform in target_platforms:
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
                filled_platforms.append(platform)
        preserve_platforms = [
            platform for platform in target_platforms
            if platform not in repair_platforms
        ]
        return {
            "scope": "media_repair",
            "source": "scoped_media_repair",
            "repair_platforms": repair_platforms,
            "preserve_platforms": preserve_platforms,
            "grandfathered_filled_platforms": [
                platform
                for platform in preserve_platforms
                if platform in filled_platforms
            ],
            "previous_platform_copy_artifact_id": platform_copy["artifact_id"],
            "previous_media_package_artifact_id": media_package["artifact_id"],
            "filled_draft_artifact_id": (
                filled_draft["artifact_id"]
                if isinstance(filled_draft, Mapping)
                else None
            ),
            "original_platform_content_hashes": original_hashes,
        }

    def _prepare_scoped_platform_rework(
        self,
        task: Mapping[str, Any],
        platforms: Sequence[str],
    ) -> dict[str, Any]:
        if isinstance(platforms, (str, bytes)) or not isinstance(platforms, Sequence):
            raise ControlConflict(
                "局部返工平台必须是非空数组",
                code="SCOPED_REWORK_PLATFORMS_INVALID",
            )
        repair_platforms: list[str] = []
        for raw_platform in platforms:
            if not isinstance(raw_platform, str) or not raw_platform.strip():
                raise ControlConflict(
                    "局部返工平台必须是非空字符串",
                    code="SCOPED_REWORK_PLATFORMS_INVALID",
                )
            platform = raw_platform.strip()
            if platform in repair_platforms:
                raise ControlConflict(
                    "局部返工平台不得重复",
                    code="SCOPED_REWORK_PLATFORMS_INVALID",
                )
            repair_platforms.append(platform)
        if not repair_platforms:
            raise ControlConflict(
                "局部返工平台不能为空",
                code="SCOPED_REWORK_PLATFORMS_INVALID",
            )

        target_platforms = task.get("target_platforms")
        if not isinstance(target_platforms, list) or any(
            platform not in target_platforms for platform in repair_platforms
        ):
            raise ControlConflict(
                "局部返工平台不属于当前任务",
                code="SCOPED_REWORK_PLATFORM_NOT_TARGETED",
            )
        task_id = str(task["task_id"])
        platform_copy = self._store.get_active_artifact(task_id, "platform_copy")
        filled_draft = self._store.get_active_artifact(task_id, "filled_draft")
        if platform_copy is None or filled_draft is None:
            raise ControlConflict(
                "局部返工需要保留当前平台文案和已填草稿",
                code="SCOPED_REWORK_NOT_AVAILABLE",
            )
        platform_content = platform_copy.get("content")
        platform_versions = (
            platform_content.get("platform_versions")
            if isinstance(platform_content, Mapping)
            else None
        )
        if not isinstance(platform_versions, Mapping):
            raise ControlConflict(
                "当前平台文案缺少逐平台版本",
                code="SCOPED_REWORK_NOT_AVAILABLE",
            )

        filled_content = filled_draft.get("content")
        results = (
            filled_content.get("platform_results")
            if isinstance(filled_content, Mapping)
            else None
        )
        filled_platforms: list[str] = []
        for platform in target_platforms:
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
                filled_platforms.append(platform)
        already_filled = [
            platform for platform in repair_platforms if platform in filled_platforms
        ]
        if already_filled:
            raise ControlConflict(
                "已填充平台禁止局部返工：" + ", ".join(already_filled),
                code="SCOPED_REWORK_PLATFORM_ALREADY_FILLED",
            )

        platform_plan = self._store.get_active_artifact(task_id, "platform_plan")
        plan_content = (
            platform_plan.get("content")
            if isinstance(platform_plan, Mapping)
            and isinstance(platform_plan.get("content"), Mapping)
            else None
        )
        original_hashes: dict[str, str] = {}
        try:
            for platform in target_platforms:
                version = platform_versions.get(platform)
                if not isinstance(version, Mapping):
                    raise ValueError(f"{platform} 平台版本不存在")
                report = analyze_platform_version(platform, version, plan_content, profile_id=task.get("profile_id", "general"))
                original_hashes[platform] = platform_content_hash(report)
        except (TypeError, ValueError) as exc:
            raise ControlConflict(
                f"当前平台文案无法建立返工快照：{exc}",
                code="SCOPED_REWORK_NOT_AVAILABLE",
            ) from exc

        preserve_platforms = [
            platform for platform in target_platforms if platform not in repair_platforms
        ]
        return {
            "scope": "platform_copy_repair",
            "source": "scoped_platform_repair",
            "repair_platforms": repair_platforms,
            "preserve_platforms": preserve_platforms,
            "grandfathered_filled_platforms": [
                platform
                for platform in preserve_platforms
                if platform in filled_platforms
            ],
            "previous_platform_copy_artifact_id": platform_copy["artifact_id"],
            "filled_draft_artifact_id": filled_draft["artifact_id"],
            "original_platform_content_hashes": original_hashes,
        }

    def approve_human_intervention(
        self,
        task_id: str,
        *,
        evidence: str = "",
    ) -> dict[str, Any]:
        """人工确认当前可用产物，并进入该产物后的下一创作阶段。"""
        if not isinstance(evidence, str) or len(evidence) > 2_000:
            raise ValueError("人工确认说明必须是不超过 2000 字符的文本")
        approval_routes = {
            "outline": ("outline", "approved_outline", "outline_gate", "draft"),
            "draft": ("draft_copy", "approved_draft", "draft_gate", "platform_adaptation"),
        }
        with self._task_execution_lock(task_id), self._lock, self._store.transaction():
            task = self._store.get_task(task_id)
            supervision_report = self._store.get_active_artifact(
                task_id, "supervision_report"
            )
            report_content = (
                supervision_report.get("content")
                if isinstance(supervision_report, Mapping)
                and isinstance(supervision_report.get("content"), Mapping)
                else None
            )
            if not isinstance(report_content, Mapping) or (
                report_content.get("outcome") or report_content.get("status")
            ) != "needs_human":
                raise ControlConflict(
                    "当前没有等待人工确认的产物",
                    code="HUMAN_INTERVENTION_NOT_PENDING",
                )
            stage_id = report_content.get("stage_id")
            if not isinstance(stage_id, str) or stage_id not in approval_routes:
                raise ControlConflict(
                    "当前人工介入阶段暂不支持直接确认，请补充说明后重做",
                    code="HUMAN_INTERVENTION_APPROVAL_UNAVAILABLE",
                )
            source_type, approved_type, approval_stage, next_stage = approval_routes[
                stage_id
            ]
            source = self._store.get_active_artifact(task_id, source_type)
            if source is None or not isinstance(source.get("content"), Mapping):
                raise ControlConflict(
                    "待确认产物不存在或格式无效",
                    code="HUMAN_INTERVENTION_ARTIFACT_UNAVAILABLE",
                )
            approved_content = deepcopy(dict(source["content"]))
            approved_content["status"] = "approved"
            approved_content["human_approval"] = {
                "approved_by": self._user_actor_id,
                "stage_id": stage_id,
                "evidence": evidence.strip() or None,
            }
            approved = self._store.save_artifact(
                task_id,
                approved_type,
                content=approved_content,
                producer_stage=approval_stage,
                producer_agent="human",
                parent_ids=(source["artifact_id"],),
                evidence=(
                    {
                        "human_intervention_report_id": supervision_report[
                            "artifact_id"
                        ],
                        "evidence": evidence.strip() or None,
                    },
                ),
            )
            self._store.set_artifact_status(
                supervision_report["artifact_id"], "stale"
            )
            current = self._store.get_task(task_id)
            self._store.update_task(
                task_id,
                expected_revision=current["revision"],
                status="ready",
                current_stage=next_stage,
            )
            self._store.append_event(
                task_id,
                "control.human_intervention_approved",
                {
                    "source_stage": stage_id,
                    "approved_artifact_id": approved["artifact_id"],
                    "next_stage": next_stage,
                    "evidence": evidence.strip() or None,
                },
                actor=self._user_actor_id,
            )
        return {"approved_artifact": approved, "view": self.get_task_view(task_id)}

    @staticmethod
    def _is_initial_task_input(artifact: Mapping[str, Any]) -> bool:
        return (
            artifact.get("producer_stage") == "intake"
            and artifact.get("producer_agent") == "system"
        )

    def _has_stale_initial_task_inputs(self, task_id: str) -> bool:
        return any(
            self._is_initial_task_input(artifact)
            for artifact in self._store.list_artifacts(task_id, status="stale")
        )

    def _start_rework_cycle(
        self,
        task: Mapping[str, Any],
        runtime: WorkflowRuntime,
        rework_stage: str,
        *,
        reason: str,
        preserve_artifact_types: set[str] | None = None,
        feedback_details: Mapping[str, Any] | None = None,
        client_request_id: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        start_index = runtime.stage_order.index(rework_stage)
        stale_stages = set(runtime.stage_order[start_index:])
        task_id = str(task["task_id"])
        cancelled_gate_ids: list[str] = []
        for gate in self._store.list_gate_instances(task_id, "open"):
            cancelled = self._store.cancel_gate_instance(gate["gate_instance_id"])
            cancelled_gate_ids.append(cancelled["gate_instance_id"])
        for artifact in self._store.list_artifacts(task_id, status="active"):
            if (
                artifact["producer_stage"] in stale_stages
                and not self._is_initial_task_input(artifact)
                and artifact["artifact_type"] not in (preserve_artifact_types or set())
            ):
                self._store.set_artifact_status(artifact["artifact_id"], "stale")
        if rework_stage == "intake":
            for artifact in self._store.list_artifacts(task_id, status="stale"):
                if self._is_initial_task_input(artifact):
                    self._store.set_artifact_status(artifact["artifact_id"], "active")
        updated = self._store.start_rework_cycle(
            task_id,
            expected_revision=task["revision"],
            current_stage=rework_stage,
        )
        current_snapshot = self._runtime.to_snapshot()
        rework_rules = self._store.save_artifact(
            task_id,
            "rework_rule_snapshot",
            content={
                "status": "active",
                "execution_epoch": updated["execution_epoch"],
                "source_runtime_digest": task["workflow_snapshot"]["digest"],
                "runtime_digest": current_snapshot["digest"],
                "agents": deepcopy(current_snapshot["agents"]),
                "agent_rule_packs": deepcopy(
                    current_snapshot["workflow_snapshot"]["agent_rule_packs"]
                ),
            },
            producer_stage="control_rework",
            producer_agent="system",
        )
        feedback_content = {
            "target_stage": rework_stage,
            "instruction": reason,
            "source": "human_rework",
            "execution_epoch": updated["execution_epoch"],
        }
        if feedback_details is not None:
            feedback_content.update(deepcopy(dict(feedback_details)))
            feedback_content.pop("client_request_id", None)
            feedback_content["target_stage"] = rework_stage
            feedback_content["instruction"] = reason
            feedback_content["execution_epoch"] = updated["execution_epoch"]
        if client_request_id is not None:
            feedback_content["client_request_id"] = client_request_id
        self._store.save_artifact(
            task_id,
            "human_rework_feedback",
            content=feedback_content,
            producer_stage="control_rework",
            producer_agent="human",
        )
        self._store.append_event(
            task_id,
            "control.task_reworked",
            {
                "from_stage": task["current_stage"],
                "to_stage": rework_stage,
                "execution_epoch": updated["execution_epoch"],
                "reason": reason,
                "cancelled_gate_ids": cancelled_gate_ids,
                "rule_snapshot_artifact_id": rework_rules["artifact_id"],
                "rule_runtime_digest": current_snapshot["digest"],
            },
            actor=self._user_actor_id,
        )
        return updated, rework_rules

    def _earliest_invalid_stage(self, task_id: str) -> str:
        # 优先扫描全部 supervision_report（含 superseded）：用户点"退回修改"时，
        # 历史上 needs_human / auto_rework / blocked 的报告才是真正需要重做的阶段。
        # 只读最新 active 报告会漏掉这些历史判定，导致兜底退回 prefill_gate，
        # 绕过 media_production（封面生成）等中间阶段。
        for report in reversed(
            self._store.list_artifacts(task_id, "supervision_report")
        ):
            supervision = (
                report.get("content")
                if isinstance(report.get("content"), Mapping)
                else None
            )
            if not isinstance(supervision, Mapping):
                continue
            outcome = supervision.get("outcome") or supervision.get("status")
            stage_id = supervision.get("rework_stage") or supervision.get("stage_id")
            if outcome in {"auto_rework", "blocked", "needs_human"} and isinstance(
                stage_id, str
            ) and stage_id.strip():
                return stage_id.strip()
        checks = (
            ("outline", "outline"),
            ("draft_copy", "draft"),
            ("platform_copy", "platform_adaptation"),
            ("reviewed_copy", "platform_adaptation"),
            ("media_package", "media_production"),
            ("reviewed_media_package", "media_production"),
            ("approved_delivery_package", "prefill_gate"),
        )
        for artifact_type, stage_id in checks:
            artifact = self._store.get_active_artifact(task_id, artifact_type)
            if artifact_type == "reviewed_copy" and isinstance(artifact, Mapping):
                coverage_inputs = {
                    name: self._store.get_active_artifact(task_id, name)
                    for name in ("approved_draft", "approved_topic", "platform_plan", "platform_copy")
                }
                coverage_inputs["_enrichment_review_scope"] = reviewed_copy_scope(
                    self._store, artifact, coverage_inputs["platform_copy"]
                )
                content = artifact.get("content")
                rows = content.get("grounding_reviews") if isinstance(content, Mapping) else None
                if isinstance(rows, list):
                    for row in rows:
                        if not isinstance(row, Mapping) or row.get("surface") != "draft":
                            continue
                        slots = row.get("slot_reviews")
                        if isinstance(slots, Mapping) and any(
                            isinstance(slot, Mapping)
                            and "unsupported" in (
                                slot.get("policy_status"), slot.get("narrative_status")
                            )
                            for slot in slots.values()
                        ):
                            return "draft"
                if isinstance(content, Mapping) and StageSupervisor.copy_review_coverage_missing(
                    coverage_inputs, content
                ):
                    return "copy_review"
            if artifact is not None and self._artifact_content_is_blocked(
                artifact.get("content"), artifact_type=artifact_type
            ):
                return stage_id
                
        # 强回溯逻辑：如果 downstream (例如平台改编) 阻断，但往前追溯发现草稿实质也是空的（漏网的非标准失败或空正文），则退回至源头
        approved_draft = self._store.get_active_artifact(task_id, "approved_draft")
        if approved_draft is not None:
             draft_content = approved_draft.get("content", {})
             if not isinstance(draft_content, dict) or not draft_content.get("body"):
                 return "draft"

        # 兜底退回文案重生成阶段（而非 prefill_gate）：确保 media_production
        # 等后续媒体阶段会在重跑时被覆盖，避免跳过封面生成。
        return "platform_adaptation"

    @staticmethod
    def _artifact_content_is_blocked(
        content: Any, *, artifact_type: str | None = None
    ) -> bool:
        if not isinstance(content, Mapping):
            return False
        if artifact_type == "reviewed_copy" and (
            StageSupervisor.quality_review_requires_rework("copy_review", content)
        ):
            return True
        status = content.get("status")
        if isinstance(status, str) and status.strip().casefold().startswith(
            ("blocked", "failed", "needs_revision")
        ):
            return True
        platform_versions = content.get("platform_versions")
        if platform_versions is not None and not platform_versions:
            return True
        return False

    def _task_lock_held(self, task_id: str) -> bool:
        """该任务是否有执行锁正被持有（run/recover/门禁动作等入口共用）。"""
        if not isinstance(task_id, str) or not task_id.strip():
            return False
        with self._task_locks_guard:
            entry = self._task_locks.get(task_id.strip())
        if entry is None:
            return False
        if entry.lock.acquire(blocking=False):
            entry.lock.release()
            return False
        return True

    def claim_run_slot(self, task_id: str) -> bool:
        """原子登记一次执行占位，返回 False 表示已有同任务执行在案。

        必须在提交线程池之前登记：只探测执行锁会留下"探测通过、工作线程尚未
        取锁"的窗口，线程池排队时两次请求可能都通过探测，导致同一任务被串行
        推进两次。占位由调用方在 finally 释放。
        """
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id 必须是非空字符串")
        normalized_task_id = task_id.strip()
        with self._run_slots_guard:
            if normalized_task_id in self._run_slots:
                return False
            try:
                task = self._store.get_task(normalized_task_id)
            except KeyError:
                return False
            if task.get("deleted_at") is not None or task.get("status") == "deleted":
                return False
            if self._task_lock_held(normalized_task_id):
                return False
            self._run_slots.add(normalized_task_id)
            return True

    def release_run_slot(self, task_id: str) -> None:
        if not isinstance(task_id, str) or not task_id.strip():
            return
        with self._run_slots_guard:
            self._run_slots.discard(task_id.strip())

    def task_run_in_flight(self, task_id: str) -> bool:
        """只读探测该任务是否已有执行中的 run/recover。

        不阻塞、不入队、不改状态；仅用于对外如实暴露"后台仍在跑"，
        以及拒绝重复启动。
        """
        if not isinstance(task_id, str) or not task_id.strip():
            return False
        normalized_task_id = task_id.strip()
        with self._run_slots_guard:
            if normalized_task_id in self._run_slots:
                return True
        return self._task_lock_held(normalized_task_id)

    def duplicate_run_response(self, task_id: str) -> dict[str, Any]:
        """同一任务已有执行中的 run/recover 时的诚实回执。

        返回当前真实状态：调用方应继续观察，而不是再排一次执行。
        """
        task = self._store.get_task(task_id)
        return {
            "run": {
                "status": "running",
                "stage_id": task["current_stage"],
                "duplicate": True,
            },
            "view": self.get_task_view(task_id),
        }

    def set_operator_arbiter(
        self, arbiter: Callable[[str], Mapping[str, Any] | None] | None
    ) -> None:
        if arbiter is not None and not callable(arbiter):
            raise ValueError("operator arbiter 必须可调用")
        self._operator_arbiter = arbiter

    def task_is_migration_isolated(self, task_id: str) -> bool:
        """只读判断任务是否属于迁移历史；用于阻断运营 Agent 继续旧业务。"""
        gate = getattr(self, "_migration_gate", None)
        return bool(gate is not None and gate.task_isolated(task_id))

    @contextmanager
    def operator_execution(self, *, run_id: str, task_id: str):
        """运营工具执行的显式身份旁路；只对同一线程、同一任务生效。"""
        if not isinstance(run_id, str) or not run_id.strip():
            raise ValueError("run_id 必须是非空字符串")
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id 必须是非空字符串")
        bypass = getattr(self, "_operator_bypass", None)
        if bypass is None:
            bypass = local()
            self._operator_bypass = bypass
        previous = getattr(bypass, "value", None)
        bypass.value = (run_id.strip(), task_id.strip())
        try:
            yield
        finally:
            bypass.value = previous

    def ensure_task_write_allowed(self, task_id: str) -> None:
        """统一写入口仲裁：Agent 持有任务时拒绝旧前端推进。"""
        arbiter = getattr(self, "_operator_arbiter", None)
        if arbiter is None:
            return
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id 必须是非空字符串")
        normalized = task_id.strip()
        bypass = getattr(self, "_operator_bypass", None)
        if bypass is not None:
            context = getattr(bypass, "value", None)
            if context is not None and context[1] == normalized:
                return
        owner = arbiter(normalized)
        if owner is None:
            return
        raise ControlConflict(
            "任务正由运营 Agent 推进，请先暂停或接管",
            code="TASK_OWNED_BY_OPERATOR",
            details={
                "run_id": owner.get("run_id"),
                "fence": owner.get("fence"),
                "lease_until": owner.get("lease_until"),
                "takeover": f"/api/operator/runs/{owner.get('run_id')}/takeover",
            },
        )

    @contextmanager
    def _task_execution_lock(self, task_id: str):
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id 必须是非空字符串")
        normalized_task_id = task_id.strip()
        self.ensure_task_write_allowed(normalized_task_id)
        with self._task_locks_guard:
            entry = self._task_locks.get(normalized_task_id)
            if entry is None:
                entry = _TaskLockEntry()
                self._task_locks[normalized_task_id] = entry
            entry.users += 1
        try:
            with entry.lock:
                yield
        finally:
            with self._task_locks_guard:
                entry.users -= 1
                if entry.users == 0:
                    self._task_locks.pop(normalized_task_id, None)

    def _express_auto_skip_current_gate(self, task_id: str) -> bool:
        from tax_agents.config import skip_gates_for_mode

        task = self._store.get_task(task_id)
        skippable = skip_gates_for_mode(
            str(task.get("workflow_mode") or "standard"),
            task.get("skip_gates") if isinstance(task.get("skip_gates"), list) else None,
        )
        if task["status"] != "waiting_human":
            return False
        stage_id = task["current_stage"]
        if stage_id == "manual_publish_gate" or stage_id not in skippable:
            return False
        open_gates = [
            gate
            for gate in self._store.list_gate_instances(task_id, status="open")
            if gate.get("stage_id") == stage_id
        ]
        if not open_gates:
            return False
        try:
            self.decide_gate(
                task_id,
                open_gates[-1]["gate_instance_id"],
                decision="approve",
                evidence=[
                    {
                        "note": "express_auto_skip",
                        "receipt": "ApprovedSkipReceipt",
                    }
                ],
            )
        except ControlConflict:
            return False
        return True

    def _run_task_locked(
        self,
        task_id: str,
        *,
        max_steps: int,
        stage_execution_epochs: Mapping[str, int] | None = None,
    ) -> dict[str, Any]:
        task = self._store.get_task(task_id)
        from tax_agents.media_recovery_control import ensure_single_execution, protect_confirmed_alignment_failure

        ensure_single_execution(self._store, task)
        protect_confirmed_alignment_failure(self, task)
        effective_stage_epochs = dict(stage_execution_epochs or {})
        if not effective_stage_epochs and task["status"] == "ready":
            pending_epoch = self._pending_auto_rework_epoch(task)
            effective_stage_epochs[task["current_stage"]] = (
                pending_epoch
                if pending_epoch is not None
                else self._store.next_stage_execution_epoch(
                    task_id, task["current_stage"]
                )
            )
        if (
            task["status"] == "needs_revision"
            and task["current_stage"] not in effective_stage_epochs
        ):
            # 恢复入口负责选择可重试的阶段轮次；普通 run 不得沿旧终态空转。
            raise ControlConflict(
                "任务待修订，请使用恢复入口（/recover）继续，不能直接运行（/run）",
                code="TASK_BLOCKED",
                details={
                    "action": "recover",
                    "recovery_endpoint": f"/api/tasks/{task_id}/recover",
                    "stage_id": task["current_stage"],
                },
            )
        if task["current_stage"] == "media_production":
            recovery_artifact = self._store.get_active_artifact(task_id, "media_recovery_plan")
            if recovery_artifact is not None:
                plan = recovery_artifact.get("content")
                expected_epoch = plan.get("execution_epoch") if isinstance(plan, Mapping) else None
                actual_epoch = effective_stage_epochs.get("media_production", task["execution_epoch"])
                if (type(actual_epoch) is not int or actual_epoch != expected_epoch
                        or expected_epoch != task["execution_epoch"]):
                    raise ControlConflict(
                        "素材恢复必须使用本次人工授权绑定的执行轮次",
                        code="MEDIA_RECOVERY_AUTHORIZATION_STALE",
                    )
        if task["status"] == "blocked" and not stage_execution_epochs:
            raise ControlConflict(
                "任务已阻断，必须先处理错误或创建新批准版本",
                code="TASK_BLOCKED",
            )
        if task["status"] in {"completed", "cancelled"}:
            return {
                "run": {"status": task["status"], "stage_id": task["current_stage"]},
                "view": self.get_task_view(task_id),
            }
        if task["status"] in {"waiting_human", "waiting_input"}:
            if self._express_auto_skip_current_gate(task_id):
                return self._run_task_locked(
                    task_id,
                    max_steps=max_steps,
                    stage_execution_epochs=stage_execution_epochs,
                )
            return {
                "run": {
                    "status": self._store.get_task(task_id)["status"],
                    "stage_id": self._store.get_task(task_id)["current_stage"],
                },
                "view": self.get_task_view(task_id),
            }
        orchestrator = Orchestrator(
            self._store,
            self._executors,
            lease_owner=self._lease_owner,
            publication_history_provider=self._publication_history_provider,
            data_review_enricher=self._data_review_enrichment,
            recent_growth_provider=self._recent_growth_provider,
            stage_execution_epochs=effective_stage_epochs or None,
        )
        try:
            result = orchestrator.run_until_pause(task_id, max_steps=max_steps)
        except ValueError as exc:
            if "缺少阶段执行器" in str(exc):
                raise ControlConflict(
                    str(exc), code="EXECUTOR_UNAVAILABLE"
                ) from exc
            raise
        public_result = self._public_run_result(result)
        self._store.append_event(
            task_id,
            "control.run_paused",
            {
                "status": public_result.get("status"),
                "stage_id": public_result.get("stage_id"),
                "next_stage": public_result.get("next_stage"),
            },
            actor="system",
        )
        if self._express_auto_skip_current_gate(task_id):
            return self._run_task_locked(
                task_id,
                max_steps=max_steps,
                stage_execution_epochs=stage_execution_epochs,
            )
        return {"run": public_result, "view": self.get_task_view(task_id)}

    def _pending_auto_rework_epoch(self, task: Mapping[str, Any]) -> int | None:
        """Reuse the epoch assigned by supervised automatic rework on the next run."""
        task_id = task.get("task_id")
        stage_id = task.get("current_stage")
        task_epoch = task.get("execution_epoch")
        if (
            not isinstance(task_id, str)
            or not isinstance(stage_id, str)
            or isinstance(task_epoch, bool)
            or not isinstance(task_epoch, int)
        ):
            return None
        for run in reversed(self._store.list_stage_runs(task_id)):
            if run.get("stage_id") != stage_id or run.get("status") != "failed":
                continue
            error = run.get("error")
            supervision = error.get("supervision") if isinstance(error, Mapping) else None
            epoch = run.get("execution_epoch")
            if (
                isinstance(supervision, Mapping)
                and isinstance(supervision.get("completed_auto_reworks"), int)
                and isinstance(epoch, int)
                and epoch >= task_epoch
            ):
                return epoch
        return None

    def _pending_failed_stage_epoch(self, task: Mapping[str, Any]) -> int | None:
        """Reuse the latest retryable failure epoch until its attempt limit is reached."""
        task_id = task.get("task_id")
        stage_id = task.get("current_stage")
        task_epoch = task.get("execution_epoch")
        if (
            not isinstance(task_id, str)
            or not isinstance(stage_id, str)
            or isinstance(task_epoch, bool)
            or not isinstance(task_epoch, int)
        ):
            return None
        for run in reversed(self._store.list_stage_runs(task_id)):
            if run.get("stage_id") != stage_id or run.get("status") != "failed":
                continue
            error = run.get("error")
            epoch = run.get("execution_epoch")
            if (
                isinstance(error, Mapping)
                and error.get("retryable") is True
                and isinstance(epoch, int)
                and epoch >= task_epoch
            ):
                return epoch
        return None

    def supply_input(
        self,
        task_id: str,
        *,
        artifact_type: str,
        content: Any,
        expected_revision: int,
    ) -> dict[str, Any]:
        self.ensure_task_write_allowed(task_id)
        with self._task_execution_lock(task_id), self._lock, self._store.transaction():
            task = self._store.get_task(task_id)
            if task["revision"] != expected_revision:
                raise ControlConflict(
                    f"任务修订冲突：期望 {expected_revision}，当前 {task['revision']}",
                    code="REVISION_CONFLICT",
                )
            runtime = load_workflow_runtime(task["workflow_snapshot"])
            stage = runtime.stages_by_id[task["current_stage"]]
            if (
                artifact_type not in runtime.initial_inputs
                or artifact_type not in stage.requires
            ):
                raise ControlConflict(
                    f"当前阶段不接受输入 artifact：{artifact_type}",
                    code="INPUT_NOT_ALLOWED",
                )
            active = self._store.get_active_artifact(task_id, artifact_type)
            if active is not None and artifact_type != "platform_metrics":
                raise ControlConflict(
                    f"artifact 已存在，不能通过补资料接口覆盖：{artifact_type}",
                    code="INPUT_ALREADY_EXISTS",
                )
            artifact = self._store.save_artifact(
                task_id,
                artifact_type,
                content=content,
                producer_stage=stage.id,
                producer_agent="human",
                evidence=({"source": "local_api", "actor": self._user_actor_id},),
            )
            current = self._store.get_task(task_id)
            self._store.update_task(
                task_id,
                expected_revision=current["revision"],
                status="ready",
                current_stage=stage.id,
            )
            self._store.append_event(
                task_id,
                "control.input_supplied",
                {
                    "artifact_id": artifact["artifact_id"],
                    "artifact_type": artifact_type,
                },
                actor=self._user_actor_id,
            )
        return {"artifact": artifact, "view": self.get_task_view(task_id)}

    def decide_gate(
        self,
        task_id: str,
        gate_instance_id: str,
        *,
        decision: str,
        evidence: Sequence[Any],
        approved_content: Any = None,
        confirmation_mode: str = "manual",
        rework_feedback: Mapping[str, Any] | None = None,
        delegated_by: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if delegated_by is not None:
            if not isinstance(delegated_by, Mapping):
                raise ControlValidationError(
                    "delegated_by 必须是对象", code="GATE_DELEGATION_INVALID"
                )
            if set(delegated_by) != {"grant_id", "run_id", "initiated_by_user"}:
                raise ControlValidationError(
                    "delegated_by 字段不完整", code="GATE_DELEGATION_INVALID"
                )
            if confirmation_mode != "manual":
                raise ControlValidationError(
                    "委派门禁不能使用人工快速通过模式",
                    code="GATE_DELEGATION_INVALID",
                )
        self.ensure_task_write_allowed(task_id)
        with self._lock, self._store.transaction():
            task = self._store.get_task(task_id)
            runtime = load_workflow_runtime(task["workflow_snapshot"])
            gate_instance = self._store.get_gate_instance(gate_instance_id)
            if gate_instance["task_id"] != task_id:
                raise ControlConflict(
                    "门禁实例不属于当前任务", code="GATE_TASK_MISMATCH"
                )
            if gate_instance["status"] != "open":
                raise ControlConflict(
                    "门禁实例已经关闭", code="GATE_ALREADY_RESOLVED"
                )
            stage_id = gate_instance["stage_id"]
            if task["current_stage"] != stage_id:
                raise ControlConflict(
                    "门禁不是任务当前阶段", code="GATE_NOT_CURRENT"
                )
            gate = runtime.gates_by_stage[stage_id]
            if delegated_by is not None:
                if stage_id != "prefill_gate":
                    raise ControlConflict(
                        "只有填充前门禁可以委派给运营 Agent",
                        code="GATE_NOT_DELEGABLE",
                    )
                if not getattr(gate, "operator_delegable", False):
                    raise ControlConflict(
                        "该人工门禁未获准委派给运营 Agent",
                        code="GATE_NOT_DELEGABLE",
                    )
                if decision != "approve":
                    raise ControlConflict(
                        "委派门禁只允许确认通过", code="GATE_DELEGATION_DECISION_INVALID"
                    )
            if decision not in gate.decision_options:
                raise ControlConflict(
                    f"当前门禁不允许决定：{decision}", code="GATE_DECISION_NOT_ALLOWED"
                )
            if confirmation_mode not in {"manual", "document_quick_pass"}:
                raise ControlConflict(
                    "人工确认模式无效", code="GATE_CONFIRMATION_MODE_INVALID"
                )
            gate_type = gate.gate_type
            stage = runtime.stages_by_id[stage_id]
            if rework_feedback is not None and decision != "rework":
                raise ControlConflict(
                    "结构化退回信息只能用于退回修改",
                    code="REWORK_FEEDBACK_NOT_ALLOWED",
                )
            normalized_rework_feedback = (
                self._normalize_delivery_rework_feedback(
                    task,
                    stage_id,
                    rework_feedback,
                )
                if rework_feedback is not None
                else None
            )
            parents: list[dict[str, Any]] = []
            prefill_package: dict[str, Any] | None = None
            if decision in {"approve", "confirm_manual_action"}:
                if len(stage.produces) != 1 or stage.on_success is None:
                    raise ControlConflict(
                        "人工门禁输出契约无效", code="GATE_OUTPUT_CONTRACT_INVALID"
                    )
                parents = [
                    self._store.get_artifact(artifact_id)
                    for artifact_id in gate_instance["required_artifact_ids"]
                ]
                if stage_id == "manual_publish_gate":
                    self._assert_publish_gate_recovery_current(task_id, parents)
                if stage_id == "topic_gate":
                    approved_content = self._selected_topic_content(
                        parents, approved_content
                    )
                elif stage_id in {"outline_gate", "draft_gate"} and any(
                    self._artifact_content_is_blocked(
                        parent.get("content"),
                        artifact_type=parent.get("artifact_type"),
                    )
                    for parent in parents
                ):
                    raise ControlConflict(
                        "当前产物仍处于阻断状态，请先退回修改",
                        code="GATE_ARTIFACT_BLOCKED",
                    )
                elif stage_id == "prefill_gate":
                    prefill_package = self._build_prefill_delivery_package(
                        task, parents, copy_only="media_production" not in runtime.stages_by_id
                    )
            decision_evidence = list(evidence)
            if delegated_by is not None:
                decision_evidence.append(
                    {
                        "note": (
                            "本人已在前端交办运营 Agent 推进；"
                            "Agent 在有效授权、账号就绪与真实预检均满足后确认本门禁。"
                        ),
                        "confirmation_mode": "operator_delegated",
                    }
                )
            evidence_rework_instruction = (
                self._rework_instruction_from_evidence(decision_evidence)
                if decision == "rework" and normalized_rework_feedback is None
                else None
            )
            if normalized_rework_feedback is not None:
                decision_evidence.append(
                    {"rework_feedback": normalized_rework_feedback}
                )
            if confirmation_mode == "document_quick_pass":
                if stage_id != "fact_gate" or decision != "approve":
                    raise ControlConflict(
                        "文档快捷通过仅适用于高风险事实门禁",
                        code="DOCUMENT_QUICK_PASS_NOT_ALLOWED",
                    )
                active_artifacts = [
                    artifact
                    for artifact in self._store.list_artifacts(task_id)
                    if artifact["status"] in {"active", "published_locked"}
                ]
                review = self._fact_gate_review(active_artifacts)
                if not review["quick_pass"]["available"]:
                    raise ControlConflict(
                        review["quick_pass"]["reason"],
                        code="DOCUMENT_QUICK_PASS_NOT_ALLOWED",
                    )
                filename = review["source_document"]["filename"]
                decision_evidence.append(
                    {
                        "note": (
                            f"已查看上传文档 {filename} 及事实核查摘要，"
                            "确认无高风险项和证据缺口。"
                        ),
                        "confirmation_mode": "document_quick_pass",
                    }
                )
            recorded = self._store.record_gate_decision(
                task_id,
                gate.id,
                decision,
                actor_context=(
                    self._authority.issue("tool:operator", "tool")
                    if delegated_by is not None
                    else self._authority.issue(self._user_actor_id, "user")
                ),
                gate_type=gate_type,
                evidence=decision_evidence,
                delegated_by=delegated_by,
            )
            resolved = self._store.resolve_gate_instance(
                gate_instance_id, recorded["decision_id"]
            )
            approved_artifact: dict[str, Any] | None = None
            feedback_artifact: dict[str, Any] | None = None
            rework_target_stage: str | None = None
            if decision in {"approve", "confirm_manual_action"}:
                if prefill_package is not None:
                    prefill_package["approval"] = {
                        "confirmed_by": recorded["actor"],
                        "decision_id": recorded["decision_id"],
                        "evidence": decision_evidence,
                        **(
                            {"delegated_by": dict(delegated_by)}
                            if delegated_by is not None
                            else {}
                        ),
                    }
                    approved_content = prefill_package
                output_content = self._approved_content(
                    stage_id,
                    parents,
                    recorded,
                    decision_evidence,
                    approved_content,
                )
                approved_artifact = self._store.save_artifact(
                    task_id,
                    stage.produces[0],
                    content=output_content,
                    producer_stage=stage_id,
                    producer_agent=(
                        "tool" if delegated_by is not None else "human"
                    ),
                    parent_ids=gate_instance["required_artifact_ids"],
                    evidence=({"gate_decision_id": recorded["decision_id"]},),
                )
                if stage_id == "prefill_gate":
                    scoped_feedback = self._store.get_active_artifact(
                        task_id, "human_rework_feedback"
                    )
                    if (
                        Orchestrator._scoped_rework_feedback(
                            self._store.get_task(task_id),
                            "prefill_gate",
                            scoped_feedback,
                        )
                        is not None
                    ):
                        self._store.set_artifact_status(
                            scoped_feedback["artifact_id"], "stale"
                        )
                if stage_id == "manual_publish_gate":
                    for parent in parents:
                        self._store.set_artifact_status(
                            parent["artifact_id"],
                            "published_locked",
                            gate_decision_id=recorded["decision_id"],
                        )
                    if task.get("source") == "geo":
                        # GEO 只做发布收录，不做自评；以明确 skip receipt 保留审计事实。
                        skip_receipt = self._store.save_artifact(
                            task_id,
                            "first_comment_receipt",
                            content={
                                "status": "skipped",
                                "reason": "geo_indexing_only",
                                "platform_results": {
                                    platform: {
                                        "status": "skipped",
                                        "reason": "geo_indexing_only",
                                    }
                                    for platform in task["target_platforms"]
                                },
                            },
                            producer_stage=stage_id,
                            producer_agent="system",
                            parent_ids=[approved_artifact["artifact_id"]],
                            evidence=({"gate_decision_id": recorded["decision_id"]},),
                        )
                        self._store.save_artifact(
                            task_id,
                            "first_comment_publish_receipt",
                            content={
                                "status": "skipped",
                                "reason": "geo_indexing_only",
                                "first_comment_receipt_id": skip_receipt["artifact_id"],
                            },
                            producer_stage=stage_id,
                            producer_agent="system",
                            parent_ids=[skip_receipt["artifact_id"]],
                            evidence=({"gate_decision_id": recorded["decision_id"]},),
                        )
                        active_metrics = self._store.get_active_artifact(task_id, "platform_metrics")
                        if active_metrics is None:
                            t0_metrics_content = self._build_t0_platform_metrics(task_id)
                            self._store.save_artifact(
                                task_id,
                                "platform_metrics",
                                content=t0_metrics_content,
                                producer_stage=stage_id,
                                producer_agent="human",
                                parent_ids=gate_instance["required_artifact_ids"],
                                evidence=({"source": "geo_t0_baseline", "gate_decision_id": recorded["decision_id"]},),
                            )
                        self._store.append_event(
                            task_id,
                            "control.geo_first_comment_skipped",
                            {
                                "reason": "geo_indexing_only",
                                "skipped_stages": [
                                    "first_comment_gate",
                                    "first_comment_fill",
                                    "first_comment_publish_gate",
                                ],
                            },
                            actor=self._user_actor_id,
                        )
                        next_stage = "data_review"
                    elif "first_comment_gate" not in runtime.stages_by_id:
                        active_metrics = self._store.get_active_artifact(
                            task_id, "platform_metrics"
                        )
                        if active_metrics is None:
                            self._store.save_artifact(
                                task_id,
                                "platform_metrics",
                                content=self._build_t0_platform_metrics(task_id),
                                producer_stage=stage_id,
                                producer_agent="human",
                                parent_ids=gate_instance["required_artifact_ids"],
                                evidence=({
                                    "source": "manual_publication_baseline",
                                    "gate_decision_id": recorded["decision_id"],
                                },),
                            )
                        next_stage = stage.on_success
                    else:
                        next_stage = stage.on_success
                elif stage_id == "first_comment_publish_gate":
                    # 自动注入 T0 基准指标 (platform_metrics)，保证 data_review 顺利自动推进
                    active_metrics = self._store.get_active_artifact(task_id, "platform_metrics")
                    if active_metrics is None:
                        t0_metrics_content = self._build_t0_platform_metrics(task_id)
                        self._store.save_artifact(
                            task_id,
                            "platform_metrics",
                            content=t0_metrics_content,
                            producer_stage=stage_id,
                            producer_agent="human",
                            parent_ids=gate_instance["required_artifact_ids"],
                            evidence=({"source": "t0_baseline_autogen", "gate_decision_id": recorded["decision_id"]},),
                        )
                    next_stage = stage.on_success
                else:
                    next_stage = stage.on_success
                current = self._store.get_task(task_id)
                self._store.update_task(
                    task_id,
                    expected_revision=current["revision"],
                    status="ready",
                    current_stage=next_stage,
                )
            else:
                if stage.on_failure is None:
                    raise ControlConflict(
                        "人工门禁缺少退回路由", code="GATE_REWORK_ROUTE_MISSING"
                    )
                rework_target_stage = (
                    normalized_rework_feedback["target_stage"]
                    if normalized_rework_feedback is not None
                    else stage.on_failure
                )
                current = self._store.get_task(task_id)
                self._start_rework_cycle(
                    current,
                    runtime,
                    rework_target_stage,
                    reason=(
                        normalized_rework_feedback["instruction"]
                        if normalized_rework_feedback is not None
                        else evidence_rework_instruction
                        or f"人工门禁 {stage_id} 退回修改"
                    ),
                )
                if normalized_rework_feedback is not None:
                    feedback_artifact = self._store.save_artifact(
                        task_id,
                        "delivery_rework_feedback",
                        content=normalized_rework_feedback,
                        producer_stage=stage_id,
                        producer_agent="human",
                        parent_ids=gate_instance["required_artifact_ids"],
                        evidence=({"gate_decision_id": recorded["decision_id"]},),
                    )
            self._store.append_event(
                task_id,
                "control.gate_decided",
                {
                    "gate_instance_id": gate_instance_id,
                    "decision_id": recorded["decision_id"],
                    "decision": decision,
                    "confirmation_mode": confirmation_mode,
                    "approved_artifact_id": (
                        None
                        if approved_artifact is None
                        else approved_artifact["artifact_id"]
                    ),
                    "rework_target_stage": rework_target_stage,
                    "rework_feedback_artifact_id": (
                        None
                        if feedback_artifact is None
                        else feedback_artifact["artifact_id"]
                    ),
                },
                actor=(
                    "tool:operator"
                    if delegated_by is not None
                    else self._user_actor_id
                ),
            )
        return {
            "decision": recorded,
            "gate_instance": resolved,
            "approved_artifact": approved_artifact,
            "view": self.get_task_view(task_id),
        }

    @staticmethod
    def _rework_instruction_from_evidence(evidence: Sequence[Any]) -> str | None:
        for item in evidence:
            value: Any = item.get("note") if isinstance(item, Mapping) else item
            if not isinstance(value, str):
                continue
            if len(value) > 2_000:
                raise ControlConflict(
                    "退回意见不能超过 2000 字",
                    code="REWORK_FEEDBACK_INVALID",
                )
            instruction = value.strip()
            if not instruction:
                continue
            return instruction
        return None

    def _build_t0_platform_metrics(self, task_id: str) -> dict[str, Any]:
        """提取已发布作品信息，构造 T0 初始指标基线。"""
        task = self._store.get_task(task_id)
        workflow_snapshot = task.get("workflow_snapshot")
        if isinstance(workflow_snapshot, Mapping) and "manual_handoff" in (
            workflow_snapshot.get("stage_order") or []
        ):
            from tax_agents.review_metrics_projection import (
                build_review_metrics_payload,
                resolve_review_identities,
            )

            confirmation = self._store.get_active_artifact(
                task_id, "manual_publish_confirmation"
            )
            identities, _ = resolve_review_identities(
                task,
                confirmation or {},
            )
            return build_review_metrics_payload(
                task,
                identities,
                [],
                source="manual_publication_pending_observation",
            )
        target_platforms = list(task.get("target_platforms") or [])

        work_url_map = self._extract_work_url_map(task_id)
        comment_entries: Mapping[str, Any] = {}
        comment_pkg = self._store.get_active_artifact(task_id, "first_comment_package")
        if comment_pkg and isinstance(comment_pkg.get("content"), Mapping):
            comments = comment_pkg["content"].get("comments")
            if isinstance(comments, Mapping):
                comment_entries = comments

        # GEO 不执行自评，缺少首评包时也必须明确记录 0，而不是默认 1。
        geo_no_comment = task.get("source") == "geo"
        platform_data: dict[str, Any] = {}
        for p in target_platforms:
            comment = comment_entries.get(p)
            work_info = work_url_map.get(p)
            work_url = work_info.get("work_url") if isinstance(work_info, Mapping) else ""
            comment_count = (
                0
                if geo_no_comment
                or (isinstance(comment, Mapping) and comment.get("status") == "skipped")
                else 1
            )
            platform_data[p] = {
                "views": 0,
                "reads": 0,
                "likes": 0,
                "comments": comment_count,
                "shares": 0,
                "work_url": work_url.strip()
                if isinstance(work_url, str) and work_url.strip()
                else "",
                "status": "published_t0",
                "sample_window": "0h_baseline",
            }

        # 3. 尝试将本次发布的各个平台作品自动归档进数据系统仓库
        archive_status = "completed"
        archive_error_code = ""
        archived_platforms: list[str] = []
        skipped_platforms: dict[str, str] = {}
        try:
            from tax_agents.analytics.config import DATA_ROOT
            from tax_agents.analytics.agents.datastore import DataStore

            store = DataStore(base_dir=DATA_ROOT)
            from tax_agents.analytics.work_identity import (
                canonical_platform,
                canonical_title,
                classify_work_url,
                content_type_for_work,
            )
            platform_titles = self._platform_titles(task_id)

            for p in target_platforms:
                standard_plat = canonical_platform(p)
                p_item = platform_data.get(p) or {}
                work_info = work_url_map.get(p) if isinstance(work_url_map.get(p), Mapping) else {}
                classified = classify_work_url(
                    standard_plat,
                    p_item.get("work_url") or "",
                    {
                        "work_id": work_info.get("work_id") if isinstance(work_info, Mapping) else "",
                    },
                )
                if not classified["url"] and not classified["work_id"]:
                    skipped_platforms[p] = "missing_work_identity"
                    continue
                raw_title = str(
                    platform_titles.get(p)
                    or platform_titles.get(standard_plat)
                    or task.get("title")
                    or ""
                )
                record = {
                    "meta": {
                        "platform": standard_plat,
                        "title": raw_title,
                        "canonical_title": canonical_title(raw_title),
                        "content_type": content_type_for_work(p, classified["url"]),
                        "topic": raw_title,
                        "url": classified["url"],
                        "work_id": classified["work_id"],
                        "url_status": classified["url_status"],
                        "task_id": task_id,
                    },
                    # platform_data 上的 0/1 仅是工作流推进基线，不是平台观测。
                    # 内容仓首写也不能把它伪装成真实 performance metrics。
                    "metrics": {},
                    "snapshots": [],
                    "comments": [],
                    "platform_extra": {
                        standard_plat: {
                            "url": classified["url"],
                            "work_id": classified["work_id"],
                            "url_status": classified["url_status"],
                            "task_id": task_id,
                            "source": "creation_pipeline",
                        }
                    },
                }
                store.save_content(record, merge_mode="supplemental")
                publish_date = str(
                    (record.get("meta") or {}).get("publish_date") or ""
                ).strip()
                if publish_date:
                    store.append_to_daily(record, date=publish_date)
                archived_platforms.append(standard_plat)
        except Exception as exc:
            archive_status = "failed"
            archive_error_code = type(exc).__name__
            logger.exception("T0 数据归档失败，task_id=%s", task_id)
            try:
                self._store.append_event(
                    task_id,
                    "control.t0_archive_failed",
                    {
                        "error_code": archive_error_code,
                        "message": "T0 数据归档失败",
                        "archived_platforms": archived_platforms,
                    },
                    actor=self._user_actor_id,
                )
            except Exception:
                logger.exception("T0 归档失败事件写入失败，task_id=%s", task_id)

        summary_note = (
            "作品已完成首发与首评确认，基线指标已归档，后续由数据系统定时增量更新。"
            if archive_status == "completed"
            else "作品已完成首发与首评确认，但 T0 数据归档失败；请检查失败事件后重试。"
        )

        baseline = {
            "metrics_type": "t0_initial_baseline",
            "task_id": task_id,
            "title": task.get("title", ""),
            "platforms": platform_data,
            "archive": {
                "status": archive_status,
                "error_code": archive_error_code,
                "archived_platforms": archived_platforms,
                "skipped_platforms": skipped_platforms,
            },
            "summary": {
                "total_platforms": len(target_platforms),
                "baseline_window": "T0 (0-2h)",
                "note": summary_note,
            },
        }

        provider = getattr(self, "_work_metrics_provider", None)
        if provider is not None:
            try:
                rows = provider()
            except Exception:
                logger.exception("真实作品指标读取失败，保留 T0 基线，task_id=%s", task_id)
                rows = None
            if rows:
                try:
                    return merge_observed_metrics(
                        baseline, rows, work_identities=work_url_map
                    )
                except Exception:
                    logger.exception("真实作品指标合并失败，保留 T0 基线，task_id=%s", task_id)
        return baseline

    def _normalize_delivery_rework_feedback(
        self,
        task: Mapping[str, Any],
        stage_id: str,
        feedback: Mapping[str, Any],
    ) -> dict[str, str | None]:
        if stage_id != "prefill_gate":
            raise ControlConflict(
                "结构化媒体退回仅适用于填充前总审",
                code="REWORK_FEEDBACK_NOT_ALLOWED",
            )
        if not isinstance(feedback, Mapping):
            raise ControlConflict(
                "结构化退回信息格式无效",
                code="REWORK_FEEDBACK_INVALID",
            )

        def required_text(name: str, *, limit: int) -> str:
            value = feedback.get(name)
            if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
                raise ControlConflict(
                    f"结构化退回字段 {name} 无效",
                    code="REWORK_FEEDBACK_INVALID",
                )
            return value.strip()

        def optional_text(name: str, *, limit: int) -> str | None:
            value = feedback.get(name)
            if value is None:
                return None
            if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
                raise ControlConflict(
                    f"结构化退回字段 {name} 无效",
                    code="REWORK_FEEDBACK_INVALID",
                )
            return value.strip()

        scope = required_text("scope", limit=30)
        targets = {
            "copy": "platform_adaptation",
            "cover": "media_production",
            "video": "media_production",
            "media": "media_production",
        }
        if scope not in targets:
            raise ControlConflict(
                "结构化退回范围无效", code="REWORK_FEEDBACK_INVALID"
            )
        issue_type = required_text("issue_type", limit=30)
        if issue_type not in {
            "visual",
            "copy_mismatch",
            "technical",
            "audio",
            "timing",
            "other",
        }:
            raise ControlConflict(
                "结构化退回问题类型无效", code="REWORK_FEEDBACK_INVALID"
            )
        platform = optional_text("platform", limit=100)
        target_platforms = task.get("target_platforms")
        if platform is not None and (
            not isinstance(target_platforms, Sequence)
            or platform not in target_platforms
        ):
            raise ControlConflict(
                "结构化退回的平台不属于当前任务",
                code="REWORK_FEEDBACK_INVALID",
            )
        asset_id = optional_text("asset_id", limit=200)
        if scope == "copy" and asset_id is not None:
            raise ControlConflict(
                "文案退回不能绑定媒体素材",
                code="REWORK_FEEDBACK_INVALID",
            )
        if asset_id is not None:
            media_package = self._store.get_active_artifact(
                str(task["task_id"]), "media_package"
            )
            content = (
                media_package.get("content")
                if isinstance(media_package, Mapping)
                else None
            )
            assets = content.get("assets") if isinstance(content, Mapping) else None
            matches = [
                asset
                for asset in assets or []
                if isinstance(asset, Mapping) and asset.get("asset_id") == asset_id
            ]
            if len(matches) != 1:
                raise ControlConflict(
                    "结构化退回引用的媒体素材不存在",
                    code="REWORK_FEEDBACK_INVALID",
                )
            asset = matches[0]
            asset_platform = asset.get("platform")
            if not isinstance(asset_platform, str) or not asset_platform.strip():
                raise ControlConflict(
                    "结构化退回引用的媒体素材无平台信息",
                    code="REWORK_FEEDBACK_INVALID",
                )
            if platform is not None and platform != asset_platform:
                raise ControlConflict(
                    "结构化退回的平台与媒体素材不一致",
                    code="REWORK_FEEDBACK_INVALID",
                )
            platform = asset_platform
            expected_kind = {"cover": "cover", "video": "video"}.get(scope)
            if expected_kind is not None and asset.get("kind") != expected_kind:
                raise ControlConflict(
                    "结构化退回范围与媒体素材类型不一致",
                    code="REWORK_FEEDBACK_INVALID",
                )
        return {
            "scope": scope,
            "platform": platform,
            "asset_id": asset_id,
            "issue_type": issue_type,
            "location": optional_text("location", limit=500),
            "instruction": required_text("instruction", limit=2_000),
            "target_stage": targets[scope],
        }

    def _build_prefill_delivery_package(
        self,
        task: Mapping[str, Any],
        parents: Sequence[dict[str, Any]],
        *,
        copy_only: bool = False,
    ) -> dict[str, Any]:
        by_type = {artifact["artifact_type"]: artifact for artifact in parents}
        reviewed_copy = by_type.get("reviewed_copy")
        reviewed_media = by_type.get("reviewed_media_package")
        platform_copy = by_type.get("platform_copy") if copy_only else self._store.get_active_artifact(
            task["task_id"], "platform_copy"
        )
        required = {"reviewed_copy": reviewed_copy, "platform_copy": platform_copy}
        if copy_only:
            required["platform_plan"] = by_type.get("platform_plan")
        else:
            required.update({
                "reviewed_media_package": reviewed_media,
                "media_package": self._store.get_active_artifact(task["task_id"], "media_package"),
            })
        missing = [name for name, artifact in required.items() if artifact is None]
        if missing:
            raise ControlConflict(
                f"填充前总审缺少产物：{', '.join(missing)}",
                code="PREFILL_NOT_READY",
            )
        contents = {
            name: artifact["content"] for name, artifact in required.items()
        }
        coverage_inputs = {
            name: self._store.get_active_artifact(task["task_id"], name)
            for name in ("approved_draft", "approved_topic", "platform_plan", "platform_copy")
        }
        if copy_only:
            coverage_inputs.update(platform_plan=by_type["platform_plan"], platform_copy=platform_copy)
        coverage_inputs["_enrichment_review_scope"] = reviewed_copy_scope(
            self._store, reviewed_copy, platform_copy
        )
        blocked = [
            name
            for name, content in contents.items()
            if self._artifact_content_is_blocked(content, artifact_type=name)
            or (
                name == "reviewed_copy"
                and isinstance(content, Mapping)
                and StageSupervisor.copy_review_coverage_missing(coverage_inputs, content)
            )
        ]
        if blocked:
            raise ControlConflict(
                f"以下产物仍处于阻断状态：{', '.join(blocked)}",
                code="PREFILL_NOT_READY",
            )
        platform_content = contents["platform_copy"]
        if not isinstance(platform_content, Mapping):
            raise ControlConflict(
                "平台文案产物不可用", code="PREFILL_NOT_READY"
            )
        platform_versions = platform_content.get("platform_versions")
        if not isinstance(platform_versions, Mapping):
            raise ControlConflict(
                "平台文案缺少逐平台版本", code="PREFILL_NOT_READY"
            )
        platform_plan = by_type.get("platform_plan") if copy_only else self._store.get_active_artifact(
            task["task_id"], "platform_plan"
        )
        platform_plan_content = (
            platform_plan.get("content") if isinstance(platform_plan, Mapping) else None
        )
        if copy_only:
            target_platforms = list(task["target_platforms"])
        else:
            target_platforms = (
                fill_platforms_from_plan(platform_plan_content)
                if isinstance(platform_plan_content, Mapping)
                else [platform for platform in task["target_platforms"] if platform != "xiaohongshu"]
            )
        missing_platforms = [
            platform for platform in target_platforms if platform not in platform_versions
        ]
        if missing_platforms:
            raise ControlConflict(
                f"缺少平台文案：{', '.join(missing_platforms)}",
                code="PREFILL_NOT_READY",
            )
        scoped_feedback_artifact = self._store.get_active_artifact(
            task["task_id"], "human_rework_feedback"
        )
        scoped_feedback = Orchestrator._scoped_rework_feedback(
            task, "prefill_gate", scoped_feedback_artifact
        )
        scoped_filled_draft = self._store.get_active_artifact(
            task["task_id"], "filled_draft"
        )
        try:
            grandfather_audit = Orchestrator.validated_grandfather_audit(
                task,
                platform_versions,
                platform_plan_content
                if isinstance(platform_plan_content, Mapping)
                else None,
                scoped_feedback,
                scoped_filled_draft,
            )
        except ScopedReworkError as exc:
            raise ControlConflict(str(exc), code=exc.code) from exc
        readback_only_platforms = {
            platform
            for platform in (
                grandfather_audit.get("preserve_platforms", [])
                if isinstance(grandfather_audit, Mapping)
                else []
            )
            if isinstance(platform, str)
        }
        platform_reports: list[dict[str, Any]] = []
        delivery_platform_versions: dict[str, dict[str, Any]] = {}
        try:
            approved_topic_artifact = self._store.get_active_artifact(
                task["task_id"], "approved_topic"
            )
            approved_topic = (
                approved_topic_artifact.get("content")
                if isinstance(approved_topic_artifact, Mapping)
                else approved_topic_artifact
            )
            approved_fact_pack_artifact = self._store.get_active_artifact(
                task["task_id"], "approved_fact_pack"
            )
            approved_fact_pack = (
                approved_fact_pack_artifact.get("content")
                if isinstance(approved_fact_pack_artifact, Mapping)
                else approved_fact_pack_artifact
            )
            for platform in target_platforms:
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
                    platform_plan_content
                    if isinstance(platform_plan_content, Mapping)
                    else None,
                    identity=identity,
                 profile_id=task.get("profile_id", "general"))
                platform_reports.append(report)
                delivery_platform_versions[platform] = deepcopy(
                    build_delivery_platform_version(version, report)
                )
        except (TypeError, ValueError) as exc:
            raise ControlConflict(
                f"平台内容合同无法分析：{exc}",
                code="PLATFORM_CONTENT_CONTRACT_INVALID",
            ) from exc
        violations = [
            violation
            for report in platform_reports
            if copy_only or report["platform"] not in readback_only_platforms
            for violation in blocking_violations(report["violations"])
        ]
        if violations:
            violation = violations[0]
            limit_part = f", limit={violation['limit']}" if "limit" in violation else ""
            raise ControlConflict(
                "平台内容合同未通过："
                f"platform={violation['platform']}, "
                f"field={violation['field']}, "
                f"actual={violation['actual']}"
                f"{limit_part}；"
                f"code={violation['code']}；共{len(violations)}项",
                code="PLATFORM_CONTENT_CONTRACT_INVALID",
            )
        package = {
            "status": "approved",
            "target_platforms": target_platforms,
            "platform_versions": delivery_platform_versions,
            "policy_version": PLATFORM_CONTENT_POLICY_VERSION,
            "policy_digest": PLATFORM_CONTENT_POLICY_DIGEST,
            **(
                {"platform_plan": deepcopy(dict(platform_plan_content))}
                if isinstance(platform_plan_content, Mapping)
                else {}
            ),
            "reviews": {"copy_artifact_id": reviewed_copy["artifact_id"]},
        }
        if copy_only:
            return package

        media_content = contents["media_package"]
        media_assets = (
            media_content.get("assets", [])
            if isinstance(media_content, Mapping)
            else []
        )
        if not isinstance(media_assets, list):
            raise ControlConflict(
                "媒体素材清单不可用", code="PREFILL_NOT_READY"
            )
        delivery_contract = (
            media_content.get("delivery_contract")
            if isinstance(media_content, Mapping)
            else None
        )
        if not isinstance(delivery_contract, Mapping):
            raise ControlConflict(
                "媒体素材缺少交付契约", code="PREFILL_NOT_READY"
            )
        expected_contract = (
            delivery_contract_from_plan(platform_plan_content)
            if isinstance(platform_plan_content, Mapping)
            else build_delivery_contract(
                content_type=str(task.get("content_type") or ""),
                target_platforms=task["target_platforms"],
            )
        )
        normalized_contract = {
            str(platform): tuple(kinds)
            for platform, kinds in delivery_contract.items()
            if isinstance(platform, str)
            and isinstance(kinds, Sequence)
            and not isinstance(kinds, (str, bytes))
        }
        if normalized_contract != expected_contract:
            raise ControlConflict(
                "媒体交付契约与任务平台不一致", code="PREFILL_NOT_READY"
            )
        technical_checks = (
            contents["reviewed_media_package"].get("technical_checks")
            if isinstance(contents["reviewed_media_package"], Mapping)
            else None
        )
        if not isinstance(technical_checks, Mapping) or technical_checks.get(
            "passed"
        ) is not True:
            raise ControlConflict(
                "媒体技术复核未通过", code="PREFILL_NOT_READY"
            )
        asset_checks = validate_media_assets(
            expected_contract,
            media_assets,
            asset_root=self._store.artifact_root,
        )
        if not asset_checks["passed"]:
            details = "；".join(
                f"{item['platform']} {item['kind']} {item['code']}"
                for item in asset_checks["failures"]
            )
            raise ControlConflict(
                f"媒体素材未满足交付要求：{details}",
                code="PREFILL_NOT_READY",
            )
        return {
            **package,
            "media_assets": media_assets,
            "reviews": {
                **package["reviews"],
                "media_artifact_id": reviewed_media["artifact_id"],
            },
            **(
                {"grandfather_audit": deepcopy(dict(grandfather_audit))}
                if isinstance(grandfather_audit, Mapping)
                else {}
            ),
        }

    def create_change_request(
        self,
        task_id: str,
        *,
        scope: str,
        target_refs: Sequence[dict[str, Any]],
        instruction: str,
        allowed_fields: Sequence[str] = (),
        protected_fields: Sequence[str] = (),
        impact_preview: Any = None,
    ) -> dict[str, Any]:
        self.ensure_task_write_allowed(task_id)
        with self._lock:
            change = self._store.create_change_request(
                task_id,
                scope,
                target_refs,
                instruction,
                allowed_fields=allowed_fields,
                protected_fields=protected_fields,
                impact_preview=impact_preview,
                source="user",
            )
            self._store.append_event(
                task_id,
                "control.change_requested",
                {"change_request_id": change["change_request_id"], "scope": scope},
                actor=self._user_actor_id,
            )
        return {"change_request": change}

    def decide_change_request(
        self,
        task_id: str,
        change_request_id: str,
        *,
        decision: str,
    ) -> dict[str, Any]:
        target_status = {
            "approve": "approved",
            "reject": "rejected",
            "cancel": "cancelled",
        }.get(decision)
        if target_status is None:
            raise ControlConflict(
                f"修改请求决定无效：{decision}", code="CHANGE_DECISION_INVALID"
            )
        self.ensure_task_write_allowed(task_id)
        with self._lock:
            change = self._store.get_change_request(change_request_id)
            if change["task_id"] != task_id:
                raise ControlConflict(
                    "修改请求不属于当前任务", code="CHANGE_TASK_MISMATCH"
                )
            updated = self._store.update_change_request_status(
                change_request_id,
                target_status,
                actor_context=self._authority.issue(self._user_actor_id, "user"),
            )
            self._store.append_event(
                task_id,
                "control.change_decided",
                {
                    "change_request_id": change_request_id,
                    "decision": decision,
                    "status": target_status,
                },
                actor=self._user_actor_id,
            )
        return {"change_request": updated}

    @staticmethod
    def _approved_content(
        stage_id: str,
        parents: list[dict[str, Any]],
        decision: dict[str, Any],
        evidence: Sequence[Any],
        approved_content: Any,
    ) -> Any:
        if stage_id == "self_review_gate":
            approved = next(
                (
                    parent.get("content")
                    for parent in parents
                    if parent.get("artifact_type") == "approved_delivery_package"
                    and isinstance(parent.get("content"), Mapping)
                ),
                None,
            )
            publication = next(
                (
                    parent.get("content")
                    for parent in parents
                    if parent.get("artifact_type") == "manual_publish_confirmation"
                    and isinstance(parent.get("content"), Mapping)
                ),
                None,
            )
            targets = approved.get("target_platforms") if isinstance(approved, Mapping) else None
            published = publication.get("published_works") if isinstance(publication, Mapping) else None
            raw_results = (
                approved_content.get("platform_results")
                if isinstance(approved_content, Mapping)
                else None
            )
            if (
                not isinstance(targets, list)
                or not targets
                or not isinstance(published, Mapping)
                or set(published) != set(targets)
                or not isinstance(raw_results, Mapping)
                or set(raw_results) != set(targets)
            ):
                raise ControlConflict(
                    "自评记录必须对应全部已发布目标平台",
                    code="SELF_REVIEW_RECORD_INCOMPLETE",
                )
            versions = approved.get("platform_versions")
            normalized_results: dict[str, dict[str, str]] = {}
            for platform in targets:
                value = raw_results.get(platform)
                status = value.get("status") if isinstance(value, Mapping) else None
                if status not in {"posted_manually", "not_posted"}:
                    raise ControlConflict(
                        f"{platform} 自评状态无效",
                        code="SELF_REVIEW_RECORD_INVALID",
                    )
                if status == "posted_manually":
                    version = versions.get(platform) if isinstance(versions, Mapping) else None
                    text = version.get("first_comment") if isinstance(version, Mapping) else None
                    if not isinstance(text, str) or not text.strip():
                        raise ControlConflict(
                            f"{platform} 没有可供人工发布的自评内容",
                            code="SELF_REVIEW_CONTENT_MISSING",
                        )
                normalized_results[platform] = {"status": status}
            return {
                "confirmed": True,
                "confirmed_by": decision["actor"],
                "decision_id": decision["decision_id"],
                "platform_results": normalized_results,
                "evidence": list(evidence),
                "submission_mode": "manual",
            }
        if stage_id == "manual_publish_gate":
            result: dict[str, Any] = {
                "confirmed": True,
                "confirmed_by": decision["actor"],
                "decision_id": decision["decision_id"],
                "evidence": list(evidence),
            }
            handoff = next(
                (
                    parent.get("content")
                    for parent in parents
                    if parent.get("artifact_type") == "manual_handoff_package"
                    and isinstance(parent.get("content"), Mapping)
                ),
                None,
            )
            if isinstance(handoff, Mapping):
                targets = handoff.get("target_platforms")
                raw_works = (
                    approved_content.get("published_works")
                    if isinstance(approved_content, Mapping)
                    else None
                )
                if (
                    not isinstance(targets, list)
                    or not targets
                    or not isinstance(raw_works, Mapping)
                    or set(raw_works) != set(targets)
                ):
                    raise ControlConflict(
                        "必须为每个目标平台登记已发布作品链接",
                        code="PUBLISHED_WORKS_INCOMPLETE",
                    )
            # 前端可在发布确认时附带各平台已发布作品的 URL/ID，
            # 供下游 first_comment_gate 构建首评包时精确定位作品。
            if isinstance(approved_content, Mapping):
                raw_works = approved_content.get("published_works")
                if isinstance(raw_works, Mapping) and raw_works:
                    published_works: dict[str, dict[str, str]] = {}
                    for platform, value in raw_works.items():
                        if not isinstance(value, Mapping):
                            continue
                        work: dict[str, str] = {}
                        for field in (
                            "work_url",
                            "work_id",
                            "comment_keyword",
                            "published_at",
                        ):
                            item = value.get(field)
                            if not isinstance(item, str) or not item.strip():
                                continue
                            normalized = item.strip()
                            if len(normalized) > 2_000:
                                raise ControlConflict(
                                    "作品记录字段过长", code="PUBLISHED_WORK_FIELD_INVALID"
                                )
                            if field == "work_url":
                                try:
                                    parsed = urlsplit(normalized)
                                    _ = parsed.port
                                except ValueError as exc:
                                    raise ControlConflict(
                                        "作品链接格式无效",
                                        code="PUBLISHED_WORK_URL_INVALID",
                                    ) from exc
                                sensitive_keys = {
                                    "apikey", "auth", "authorization", "cookie",
                                    "credential", "credentials", "key", "password",
                                    "passwd", "pwd", "secret", "session", "signature",
                                    "sig", "token",
                                }
                                query_keys = {
                                    "".join(char for char in key.casefold() if char.isalnum())
                                    for key, _ in parse_qsl(parsed.query, keep_blank_values=True)
                                }
                                has_sensitive_query = any(
                                    key in sensitive_keys
                                    or (
                                        key != "key"
                                        and key.endswith(
                                            (
                                                "apikey", "authorization", "credential",
                                                "credentials", "password", "passwd", "pwd",
                                                "secret", "session", "signature", "token",
                                            )
                                        )
                                    )
                                    for key in query_keys
                                )
                                if (
                                    parsed.scheme.casefold() not in {"http", "https"}
                                    or parsed.hostname is None
                                    or parsed.username is not None
                                    or parsed.password is not None
                                    or parsed.fragment
                                    or has_sensitive_query
                                ):
                                    raise ControlConflict(
                                        "作品链接必须是公开 HTTP(S) 地址，不能含凭据或片段",
                                        code="PUBLISHED_WORK_URL_INVALID",
                                    )
                            elif field == "published_at":
                                try:
                                    timestamp = datetime.fromisoformat(
                                        normalized.replace("Z", "+00:00")
                                    )
                                except ValueError as exc:
                                    raise ControlConflict(
                                        "作品发布时间必须是 ISO 日期时间",
                                        code="PUBLISHED_AT_INVALID",
                                    ) from exc
                                if timestamp.tzinfo is None:
                                    raise ControlConflict(
                                        "作品发布时间必须包含时区",
                                        code="PUBLISHED_AT_INVALID",
                                    )
                            work[field] = normalized
                        if work:
                            published_works[str(platform)] = work
                    if published_works:
                        result["published_works"] = published_works
            return result
        if stage_id == "first_comment_gate":
            return ControlService._build_first_comment_gate_content(
                parents,
                decision,
                evidence,
                approved_content,
            )
        if (
            stage_id in {"outline_gate", "draft_gate"}
            and approved_content is None
            and len(parents) == 1
            and isinstance(parents[0].get("content"), Mapping)
        ):
            approved = deepcopy(dict(parents[0]["content"]))
            approved["status"] = "approved"
            approved["human_approval"] = {
                "stage_id": stage_id,
                "decision_id": decision["decision_id"],
                "actor": decision["actor"],
            }
            if stage_id == "draft_gate":
                approved["human_gate_notice"] = (
                    "初稿已通过人工确认，可进入受控平台适配；"
                    "仍不得提交、发送、群发或发布。"
                )
            return approved
        if approved_content is not None:
            return approved_content
        if len(parents) == 1:
            return parents[0]["content"]
        return {
            "artifacts": {
                parent["artifact_type"]: parent["content"] for parent in parents
            }
        }

    @staticmethod
    def _build_first_comment_gate_content(
        parents: list[dict[str, Any]],
        decision: dict[str, Any],
        evidence: Sequence[Any],
        approved_content: Any,
    ) -> dict[str, Any]:
        from tax_agents.first_comment import build_first_comment_package

        delivery = next(
            (
                parent
                for parent in parents
                if parent.get("artifact_type") == "approved_delivery_package"
            ),
            None,
        )
        if delivery is None or not isinstance(delivery.get("content"), Mapping):
            raise ControlConflict(
                "自评确认缺少已批准交付包",
                code="FIRST_COMMENT_PACKAGE_UNAVAILABLE",
            )
        package_content = delivery["content"]
        raw_targets = package_content.get("target_platforms")
        if not isinstance(raw_targets, list) or not raw_targets:
            raise ControlConflict(
                "自评确认缺少目标平台",
                code="FIRST_COMMENT_PACKAGE_UNAVAILABLE",
            )
        task_platforms = [
            item.strip()
            for item in raw_targets
            if isinstance(item, str) and item.strip()
        ]
        skipped = None
        overrides = None
        published_works = None
        if isinstance(approved_content, Mapping):
            raw_skipped = approved_content.get("skipped_platforms")
            if isinstance(raw_skipped, list):
                skipped = raw_skipped
            raw_overrides = approved_content.get("comments")
            if isinstance(raw_overrides, Mapping):
                overrides = raw_overrides
            raw_published_works = approved_content.get("published_works")
            if isinstance(raw_published_works, Mapping):
                published_works = raw_published_works
        # Fallback 1: 从 parents 中获取 manual_publish_confirmation 和 url_harvest_result
        works_dict: dict[str, Any] = {}
        if isinstance(published_works, Mapping):
            works_dict.update(published_works)

        # 从 manual_publish_confirmation 中补充
        publish_conf = next(
            (
                parent
                for parent in parents
                if parent.get("artifact_type") == "manual_publish_confirmation"
            ),
            None,
        )
        if publish_conf is not None:
            conf_content = publish_conf.get("content")
            if isinstance(conf_content, Mapping):
                raw_pw = conf_content.get("published_works")
                if isinstance(raw_pw, Mapping):
                    for plat, w_info in raw_pw.items():
                        if plat not in works_dict and isinstance(w_info, Mapping):
                            works_dict[plat] = w_info

        # 从 url_harvest_result 中补充（收割到的最新作品链接）
        harvest_art = next(
            (
                parent
                for parent in parents
                if parent.get("artifact_type") == "url_harvest_result"
            ),
            None,
        )
        if harvest_art is not None:
            h_content = harvest_art.get("content")
            if isinstance(h_content, Mapping):
                harvested_info = h_content.get("harvested")
                if isinstance(harvested_info, Mapping):
                    for plat, h_info in harvested_info.items():
                        if isinstance(h_info, Mapping):
                            if plat not in works_dict:
                                works_dict[plat] = h_info
                            elif not works_dict[plat].get("work_url") and h_info.get("work_url"):
                                works_dict[plat] = dict(works_dict[plat])
                                works_dict[plat]["work_url"] = h_info["work_url"]
                                if h_info.get("work_id"):
                                    works_dict[plat]["work_id"] = h_info["work_id"]
        if works_dict:
            published_works = works_dict
        package = build_first_comment_package(
            target_platforms=task_platforms,
            delivery_package=package_content,
            skipped_platforms=skipped,
            decision=decision,
            evidence=evidence,
            published_works=published_works,
        )
        if overrides is not None:
            for platform, override in overrides.items():
                if not isinstance(override, Mapping):
                    continue
                existing = package["comments"].get(platform)
                if not isinstance(existing, dict):
                    continue
                text = override.get("text")
                if isinstance(text, str) and text.strip():
                    existing["text"] = text.strip()
                    if existing.get("status") != "skipped":
                        existing["status"] = "ready"
                if override.get("status") == "skipped":
                    existing["status"] = "skipped"
                    existing["reason"] = str(override.get("reason") or "user_skip")
            package["skipped_platforms"] = sorted(
                platform
                for platform, item in package["comments"].items()
                if item.get("status") == "skipped"
            )
        return package

    @staticmethod
    def _selected_topic_content(
        parents: Sequence[dict[str, Any]], approved_content: Any
    ) -> dict[str, Any]:
        if not isinstance(approved_content, dict):
            raise ControlConflict(
                "请先选择一条选题建议", code="TOPIC_SELECTION_REQUIRED"
            )
        topic_brief = next(
            (
                artifact
                for artifact in parents
                if artifact["artifact_type"] == "topic_brief"
            ),
            None,
        )
        if topic_brief is None:
            raise ControlConflict(
                "选题门禁缺少选题建议", code="TOPIC_SELECTION_UNAVAILABLE"
            )
        brief_content = topic_brief.get("content")
        if not isinstance(brief_content, dict):
            raise ControlConflict(
                "选题建议不可用，请退回选题研究", code="TOPIC_SELECTION_UNAVAILABLE"
            )
        if "selected_topics" in approved_content:
            if set(approved_content) != {"selected_topics"}:
                raise ControlConflict(
                    "选题确认只能提交所选建议", code="TOPIC_SELECTION_INVALID"
                )
            selected_topics = approved_content.get("selected_topics")
            if not isinstance(selected_topics, dict) or set(selected_topics) != {
                "long_form",
                "micro_headline",
            }:
                raise ControlConflict(
                    "请分别选择长文和微头条选题",
                    code="TOPIC_SELECTION_REQUIRED",
                )
            resolved_topics: dict[str, dict[str, Any]] = {}
            for selection_name in ("long_form", "micro_headline"):
                selection = selected_topics.get(selection_name)
                if not isinstance(selection, dict) or not set(selection) <= {
                    "selected_topic_id",
                    "candidate_group",
                }:
                    raise ControlConflict(
                        "选题确认只能提交所选建议",
                        code="TOPIC_SELECTION_INVALID",
                    )
                candidate_group = selection.get("candidate_group")
                if not isinstance(candidate_group, str):
                    raise ControlConflict(
                        "请分别选择长文和微头条选题",
                        code="TOPIC_SELECTION_REQUIRED",
                    )
                resolved_topics[selection_name] = ControlService._resolve_topic_candidate(
                    brief_content,
                    selection.get("selected_topic_id"),
                    candidate_group,
                )
            long_form = resolved_topics["long_form"]
            micro_headline = resolved_topics["micro_headline"]
            if long_form["selected_topic_id"] == micro_headline["selected_topic_id"]:
                raise ControlConflict(
                    "长文和微头条选题必须不同",
                    code="TOPIC_SELECTION_DUPLICATE",
                )
            return {
                "selected_topic_id": long_form["selected_topic_id"],
                "selected_topic": deepcopy(long_form["selected_topic"]),
                "candidate_group": long_form["candidate_group"],
                "micro_headline_topic_id": micro_headline["selected_topic_id"],
                "micro_headline_topic": deepcopy(micro_headline["selected_topic"]),
                "micro_headline_candidate_group": micro_headline["candidate_group"],
                "selected_topics": resolved_topics,
                "source_topic_brief_artifact_id": topic_brief["artifact_id"],
            }

        if not set(approved_content) <= {"selected_topic_id", "candidate_group"}:
            raise ControlConflict(
                "选题确认只能提交所选建议", code="TOPIC_SELECTION_INVALID"
            )
        resolved = ControlService._resolve_topic_candidate(
            brief_content,
            approved_content.get("selected_topic_id"),
            approved_content.get("candidate_group"),
        )
        return {
            **resolved,
            "source_topic_brief_artifact_id": topic_brief["artifact_id"],
        }

    @staticmethod
    def _resolve_topic_selections(
        brief_content: dict[str, Any],
        candidate_selections: Sequence[Mapping[str, Any]],
        *,
        required_slots: Sequence[str],
    ) -> dict[str, dict[str, Any]]:
        if isinstance(candidate_selections, (str, bytes)) or not isinstance(
            candidate_selections, Sequence
        ):
            raise ControlConflict(
                "选题选择必须是数组", code="TOPIC_SELECTION_INVALID"
            )
        resolved_by_slot: dict[str, dict[str, Any]] = {}
        for raw_selection in candidate_selections:
            if not isinstance(raw_selection, Mapping) or set(raw_selection) != {
                "candidate_id",
                "candidate_group",
            }:
                raise ControlConflict(
                    "选题确认只能提交候选标识和类别",
                    code="TOPIC_SELECTION_INVALID",
                )
            group = raw_selection.get("candidate_group")
            slot = TOPIC_GROUP_TO_SLOT.get(group) if isinstance(group, str) else None
            if slot is None or slot not in required_slots:
                raise ControlConflict(
                    "所选选题类别与目标平台不匹配",
                    code="TOPIC_SELECTION_INVALID",
                )
            if slot in resolved_by_slot:
                raise ControlConflict(
                    "同一内容类别只能选择一个选题",
                    code="TOPIC_SELECTION_DUPLICATE",
                )
            resolved_by_slot[slot] = ControlService._resolve_topic_candidate(
                brief_content,
                raw_selection.get("candidate_id"),
                group,
            )
        missing = [slot for slot in required_slots if slot not in resolved_by_slot]
        if missing:
            labels = [
                "长文选题" if slot == "long_form" else "微头条选题"
                for slot in missing
            ]
            raise ControlConflict(
                f"请补充选择：{'、'.join(labels)}",
                code="TOPIC_SELECTION_REQUIRED",
            )
        selected_ids = [
            resolved_by_slot[slot]["selected_topic_id"] for slot in required_slots
        ]
        if len(selected_ids) != len(set(selected_ids)):
            raise ControlConflict(
                "长文和微头条选题必须不同",
                code="TOPIC_SELECTION_DUPLICATE",
            )
        return {slot: resolved_by_slot[slot] for slot in required_slots}

    @staticmethod
    def _resolve_topic_candidate(
        brief_content: dict[str, Any],
        selected_topic_id: Any,
        candidate_group: Any,
    ) -> dict[str, Any]:
        if not isinstance(selected_topic_id, str) or not selected_topic_id.strip():
            raise ControlConflict(
                "请先选择一条选题建议", code="TOPIC_SELECTION_REQUIRED"
            )
        if candidate_group is not None and (
            not isinstance(candidate_group, str)
            or candidate_group not in TOPIC_CANDIDATE_GROUPS
        ):
            raise ControlConflict(
                "所选选题类别无效", code="TOPIC_SELECTION_INVALID"
            )
        selected_topic: dict[str, Any] | None = None
        selected_group: str | None = None
        requested_slot = (
            TOPIC_GROUP_TO_SLOT.get(candidate_group)
            if isinstance(candidate_group, str)
            else None
        )
        for group in TOPIC_CANDIDATE_GROUPS:
            if (
                candidate_group is not None
                and TOPIC_GROUP_TO_SLOT.get(group) != requested_slot
            ):
                continue
            for source_key in TOPIC_CANDIDATE_SOURCE_KEYS[group]:
                candidates = brief_content.get(source_key)
                if not isinstance(candidates, list):
                    continue
                selected_topic = next(
                    (
                        candidate
                        for candidate in candidates
                        if isinstance(candidate, dict)
                        and candidate.get("id") == selected_topic_id.strip()
                    ),
                    None,
                )
                if selected_topic is not None:
                    selected_group = candidate_group or group
                    break
            if selected_topic is not None:
                break
        if selected_topic is None or selected_group is None:
            raise ControlConflict(
                "所选选题不属于本次建议", code="TOPIC_SELECTION_NOT_FOUND"
            )
        return {
            "selected_topic_id": selected_topic_id.strip(),
            "selected_topic": deepcopy(selected_topic),
            "candidate_group": selected_group,
        }

    @staticmethod
    def _topic_candidate_text(
        candidate: Mapping[str, Any], *keys: str
    ) -> str:
        for key in keys:
            value = candidate.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    @classmethod
    def _topic_candidate_title(cls, candidate: Mapping[str, Any]) -> str:
        return cls._topic_candidate_text(
            candidate,
            "title",
            "research_direction",
            "proposed_direction",
            "topic",
        ) or str(candidate.get("id") or "已确认选题")

    @staticmethod
    def _public_task(task: dict[str, Any]) -> dict[str, Any]:
        return {
            key: value
            for key, value in task.items()
            if key != "workflow_snapshot"
        }

    @classmethod
    def _public_run_result(cls, result: dict[str, Any]) -> dict[str, Any]:
        public = dict(result)
        task = public.get("task")
        if isinstance(task, dict):
            public["task"] = cls._public_task(task)
        return public

    # ------------------------------------------------------------------
    # URL 收割：发布确认后自动去各平台管理页抓取作品 URL
    # ------------------------------------------------------------------

    # 支持 harvest-url 的平台集合（与首评脚本保持对齐）。
    _HARVEST_PLATFORMS: frozenset[str] = frozenset(
        {
            "douyin",
            "toutiao_long",
            "toutiao_micro",
            "kuaishou",
            "bilibili",
            "channels",
            "baijiahao",
            "zhihu",
        }
    )

    # 与 first_comment.py:BODY_KEYWORD_PLATFORMS 保持一致。
    _BODY_KEYWORD_PLATFORMS: frozenset[str] = frozenset(
        {"toutiao_micro", "kuaishou_video", "kuaishou"}
    )

    def harvest_published_urls(
        self, task_id: str
    ) -> dict[str, Any]:
        """发布确认后，对每个需要首评的平台去管理页抓取作品 URL。

        返回 ``{"ok": bool, "harvested": {platform: {work_url, work_id}}, "errors": {platform: str}}``。
        """
        from tax_agents.first_comment import harvest_in_flight

        self.ensure_task_write_allowed(task_id)
        with _path_lock(self._store.db_path.with_name(self._store.db_path.name + ".harvest-" + sha256(task_id.encode("utf-8")).hexdigest())), self._task_execution_lock(task_id), harvest_in_flight(task_id):
            confirmation = self._store.get_active_artifact(task_id, "manual_publish_confirmation")
            if confirmation is None:
                locked = self._store.list_artifacts(task_id, "manual_publish_confirmation", status="published_locked")
                confirmation = locked[-1] if locked else None
            if confirmation is None:
                raise ControlConflict("请先确认本轮作品已发布", code="PUBLISH_CONFIRMATION_REQUIRED")
            return self._harvest_published_urls(task_id)

    def _harvest_published_urls(self, task_id: str) -> dict[str, Any]:
        from tax_agents.first_comment import publish_window

        task = self._store.get_task(task_id)
        if not task:
            return {"ok": False, "harvested": {}, "errors": {"_": "task_not_found"}}

        # ---------- 收集目标平台和对应关键词 ----------
        delivery_art = self._store.get_active_artifact(
            task_id, "approved_delivery_package"
        )
        if delivery_art is None:
            published_locked_packages = self._store.list_artifacts(
                task_id,
                "approved_delivery_package",
                status="published_locked",
            )
            delivery_art = (
                published_locked_packages[-1]
                if published_locked_packages
                else None
            )
        if not delivery_art or not isinstance(delivery_art.get("content"), Mapping):
            return {
                "ok": False,
                "harvested": {},
                "errors": {"_": "no_approved_delivery_package"},
            }

        delivery = delivery_art["content"]
        target_platforms: list[str] = delivery.get("target_platforms") or []
        authoritative_versions = delivery.get("platform_versions")
        if isinstance(authoritative_versions, Mapping):
            versions: Mapping[str, Any] = authoritative_versions
        else:
            legacy_versions = delivery.get("versions")
            versions = legacy_versions if isinstance(legacy_versions, Mapping) else {}

        coordinator = self._browser_coordinator
        if coordinator is None:
            raise ControlUnavailable(
                "浏览器资源协调服务未配置，未执行作品链接收割",
                code="BROWSER_COORDINATOR_UNAVAILABLE",
            )
        execution_epoch = max(1, int(task.get("revision") or 1))

        window = publish_window(self._store, task_id)

        # 已有的 published_works（用户手动补填的，不覆盖）
        existing_urls = self._extract_work_url_map(task_id)

        harvested: dict[str, dict[str, str]] = {}
        errors: dict[str, str] = {}

        for platform in target_platforms:
            # 跳过默认无首评的平台
            if platform in {"wechat", "xiaohongshu"}:
                continue
            # 跳过已有 work_url 的平台
            existing = existing_urls.get(platform) or {}
            if existing.get("work_url"):
                harvested[platform] = {
                    "work_url": existing["work_url"],
                    "work_id": existing.get("work_id", ""),
                    "source": "existing",
                }
                continue

            version = versions.get(platform)
            if not isinstance(version, Mapping):
                errors[platform] = "no_version_data"
                continue

            # ---------- 提取搜索关键词（复用 first_comment.py 的逻辑）----------
            if platform in self._BODY_KEYWORD_PLATFORMS:
                body = version.get("body", "")
                if isinstance(body, str) and body.strip():
                    keyword = body.strip().splitlines()[0].strip()[:60]
                else:
                    keyword = ""
            else:
                title_fields = (
                    ("short_title", "title", "headline")
                    if platform == "channels"
                    else ("title", "headline", "short_title")
                )
                keyword = next(
                    (
                        v.strip()
                        for key in title_fields
                        if isinstance((v := version.get(key)), str) and v.strip()
                    ),
                    "",
                )

            if not keyword:
                errors[platform] = "no_keyword_available"
                continue

            # ---------- 经本仓助手租约协调调用平台脚本 ----------
            try:
                if platform in self._HARVEST_PLATFORMS:
                    request: dict[str, Any] = {
                        "task_id": task_id,
                        "execution_epoch": execution_epoch,
                        "operation_key": (
                            f"url-harvest:{task_id}:{platform}:{execution_epoch}"
                        ),
                        "platform": platform,
                        "keyword": keyword,
                    }
                    for bound, value in zip(("published_after", "published_before"), window):
                        if value:
                            request[bound] = value
                    result = coordinator.harvest_url(request)
                    if not isinstance(result, Mapping):
                        errors[platform] = "assistant_result_invalid"
                    elif result.get("ok") is True and result.get("work_url"):
                        harvested[platform] = {
                            "work_url": str(result.get("work_url") or ""),
                            "work_id": str(result.get("work_id") or ""),
                            "source": "harvest",
                        }
                    else:
                        code = str(result.get("error") or "not_found")[:128]
                        errors[platform] = f"harvest_failed:{code}"
                else:
                    errors[platform] = "unsupported_platform"
            except Exception as exc:
                code = str(getattr(exc, "code", "URL_HARVEST_COORDINATION_FAILED"))
                errors[platform] = f"assistant_failed:{code[:128]}"

        # ---------- 存储为独立 artifact ----------
        if harvested:
            with self._store.transaction():
                self._store.save_artifact(
                    task_id=task_id,
                    artifact_type="url_harvest_result",
                    content={
                        "harvested": harvested,
                        "errors": errors,
                        "harvested_at": datetime.now(timezone.utc)
                        .isoformat()
                        .replace("+00:00", "Z"),
                    },
                    producer_stage=str(task.get("current_stage") or "manual_publish_gate"),
                    producer_agent="publishing_operator",
                    parent_ids=[delivery_art["artifact_id"]],
                    status="active",
                )
                # 将收割到的 URL/work_id 深度回写同步进 manual_publish_confirmation，
                # 修复百家号等自评阶段缺少精确作品身份导致的空链路问题
                pub_conf = self._store.get_active_artifact(task_id, "manual_publish_confirmation")
                if pub_conf and isinstance(pub_conf.get("content"), Mapping):
                    existing_pw = pub_conf["content"].get("published_works") or {}
                    updated_pw = dict(existing_pw) if isinstance(existing_pw, Mapping) else {}
                    changed = False
                    for plat, h_info in harvested.items():
                        if isinstance(h_info, Mapping):
                            cur_info = dict(updated_pw.get(plat) or {})
                            if not cur_info.get("work_url") and h_info.get("work_url"):
                                cur_info["work_url"] = h_info["work_url"]
                                changed = True
                            if not cur_info.get("work_id") and h_info.get("work_id"):
                                cur_info["work_id"] = h_info["work_id"]
                                changed = True
                            updated_pw[plat] = cur_info
                    if changed:
                        updated_conf_content = dict(pub_conf["content"])
                        updated_conf_content["published_works"] = updated_pw
                        self._store.save_artifact(
                            task_id=task_id,
                            artifact_type="manual_publish_confirmation",
                            content=updated_conf_content,
                            producer_stage=str(pub_conf.get("producer_stage") or "manual_publish_gate"),
                            producer_agent="publishing_operator",
                            parent_ids=list(pub_conf.get("parent_ids") or []),
                            status="active",
                        )
                # 收割会给 url_harvest_result 与（有变化时）manual_publish_confirmation
                # 各落一个新版本，`_insert_artifact` 会把同类型的旧 active 置 superseded。
                # 而 `_first_comment_gate_artifacts`（orchestrator.py:839-841）把这两类
                # 都绑进了 open 的 first_comment_gate，`resolve_gate_instance`
                # （state_store.py:3574）又要求绑定项必须仍是 active/published_locked
                # ⇒ 绑定不平移的话，该门禁再也无法决定，api.py 统一转 409。
                #
                # 2026-09-18 审计：原实现只把「等于 pub_conf 旧 id」的那一项换成新 id，
                # 其余 id 原样写回（含刚被顶掉的 url_harvest_result），而且整段还被关在
                # `if changed:` 里 —— URL 早已齐备时 harvested 全是 source=existing、
                # changed=False，新的 url_harvest_result 照样落盘、这段补偿却整段跳过。
                # 所以改成：按 artifact_type 把每个绑定项平移到该类型当前的有效版本，
                # 并提到 `if harvested:` 层（url_harvest_result 的落盘不依赖 changed）。
                try:
                    for gate in self._store.list_gate_instances(task_id, "open"):
                        if gate.get("stage_id") != "first_comment_gate":
                            continue
                        updated_reqs: list[str] = []
                        rebound: dict[str, str] = {}
                        existing_types = set()
                        for ref in gate.get("required_artifacts") or []:
                            art_id = ref.get("artifact_id")
                            current_id = art_id
                            try:
                                bound = self._store.get_artifact(str(art_id))
                                b_type = str(bound.get("artifact_type"))
                                existing_types.add(b_type)
                                latest = self._store.get_active_artifact(task_id, b_type)
                            except KeyError:
                                latest = None
                            if latest and latest.get("artifact_id") != art_id:
                                current_id = str(latest["artifact_id"])
                                rebound[str(bound.get("artifact_type"))] = current_id
                            updated_reqs.append(str(current_id))
                        if "url_harvest_result" not in existing_types:
                            h_active = self._store.get_active_artifact(task_id, "url_harvest_result")
                            if h_active:
                                updated_reqs.append(str(h_active["artifact_id"]))
                                rebound["url_harvest_result"] = str(h_active["artifact_id"])
                        if not rebound:
                            continue
                        self._store.update_open_gate_required_artifacts(
                            gate["gate_instance_id"], updated_reqs
                        )
                        logger.info(
                            "[HARVEST_URLS] rebound open gate %s to current artifact versions: %s",
                            gate["gate_instance_id"],
                            rebound,
                        )
                except Exception:
                    logger.exception(
                        "[HARVEST_URLS] failed to update open gate required artifacts for task %s",
                        task_id,
                    )
                    raise
        logger.info(
            "[HARVEST_URLS] task=%s harvested=%s errors=%s",
            task_id,
            sorted(harvested),
            errors,
        )
        try:
            writeback = self.writeback_topic_to_data_store(task_id)
            logger.info("[TOPIC_WRITEBACK] task=%s result=%s", task_id, writeback)
        except Exception:
            logger.exception("[TOPIC_WRITEBACK] task=%s failed", task_id)
            writeback = {"ok": False, "error": "TOPIC_WRITEBACK_FAILED"}
        return {
            "ok": bool(harvested) and not errors,
            "harvested": harvested,
            "errors": errors,
            "topic_writeback": writeback,
        }

    def _platform_titles(self, task_id: str) -> dict[str, str]:
        titles: dict[str, str] = {}
        body_visible_platforms = {"toutiao_micro", "weituotiao", "kuaishou"}
        for artifact_type in ("approved_delivery_package", "platform_adaptation"):
            art = self._store.get_active_artifact(task_id, artifact_type)
            if art is None:
                # 发布之后交付包会被锁成 published_locked，active 查询拿不到，
                # 各平台标题就会整体回退成任务标题写进数据系统（2026-08-30
                # 任务 ff48e8d1 实证：7 条记录的 title 全是「… · 完整创作」）。
                # harvest_published_urls 早就做了同样的兜底，这里补齐。
                locked = self._store.list_artifacts(
                    task_id, artifact_type, status="published_locked"
                )
                art = locked[-1] if locked else None
            if not art or not isinstance(art.get("content"), Mapping):
                continue
            content = art["content"]
            versions = content.get("platform_versions") or content.get("versions") or content
            if not isinstance(versions, Mapping):
                continue
            for platform, version in versions.items():
                if isinstance(version, Mapping):
                    platform_key = str(platform)
                    title = ""
                    if platform_key in body_visible_platforms:
                        body = version.get("body")
                        if isinstance(body, str) and body.strip():
                            title = body.strip().splitlines()[0].strip()
                    if not title:
                        title = str(
                            version.get("title")
                            or version.get("headline")
                            or version.get("short_title")
                            or ""
                        ).strip()
                    if title and platform_key not in titles:
                        titles[platform_key] = title
        return titles

    def writeback_topic_to_data_store(self, task_id: str) -> dict[str, Any]:
        task = self._store.get_task(task_id) or {}
        if task.get("workflow_mode") == "community":
            return {"ok": False, "count": 0, "results": [], "reason": "community_mode"}
        topic_art = self._store.get_active_artifact(task_id, "topic_brief")
        approved_topic = self._store.get_active_artifact(task_id, "approved_topic")
        topic = topic_label_from_brief(
            topic_art,
            fallback=str(task.get("title") or ""),
        )
        works = self._extract_work_url_map(task_id)
        topics = {
            raw_platform: topic_label_from_approved_topic(
                approved_topic,
                raw_platform=raw_platform,
                fallback=topic,
            )
            for raw_platform in works
        }
        records = build_topic_entry_records(
            topic=topic,
            published_works=works,
            titles=self._platform_titles(task_id),
            topics=topics,
            task_id=task_id,
        )
        if not records:
            return {"ok": False, "count": 0, "results": [], "reason": "no_published_work_url"}
        from tax_agents.analytics.agents.datastore import DataStore
        from tax_agents.analytics.config import DATA_ROOT

        store = DataStore(base_dir=DATA_ROOT)
        return write_topic_entries(
            records,
            lambda record: persist_topic_entry(store, record),
        )

    @staticmethod
    def _parse_harvest_stdout(stdout: str) -> dict[str, Any] | None:
        """从脚本 stdout 中解析 ``HARVEST_RESULT_JSON={...}`` 行。"""
        import json as _json

        for line in reversed(stdout.splitlines()):
            if line.startswith("HARVEST_RESULT_JSON="):
                try:
                    return _json.loads(line[len("HARVEST_RESULT_JSON="):])
                except _json.JSONDecodeError:
                    return None
        return None


__all__ = ["ControlConflict", "ControlService", "ControlUnavailable"]
