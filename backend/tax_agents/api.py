from __future__ import annotations

import asyncio
from collections import defaultdict, deque
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from ipaddress import ip_address
import hmac
from http import HTTPStatus
import json
import logging
import re
import secrets
from pathlib import Path
from threading import Lock
import time
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Cookie, Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field

from tax_agents.control_service import (
    ControlConflict,
    ControlService,
    ControlUnavailable,
    ControlValidationError,
    MAX_ARTIFACT_VERSION,
    TOOL_OPERATION_SUMMARY_MAX_LIMIT,
)
from tax_agents.geo_export import build_geo_export
from tax_agents.geo_gateway import GeoGateway, GeoGatewayError, community_geo_route_allowed
from tax_agents.industry_baseline_feedback import FeedbackError, create_baseline_task, link_baseline_child
from tax_agents.geo_sync import (
    GeoSourceKeyMigrationRequired,
    GeoSyncDispatcher,
    GeoSyncOutbox,
)
from tax_agents.model_gateway import ModelGatewayError
from tax_agents.model_settings import ModelSettingsRevisionConflict
from tax_agents.service_registry import ServiceRegistry
from tax_agents.gateway_auth import TrustedGatewayAuth
from tax_agents.migration_isolation import MigrationIsolationError
from tax_agents.outbound_assets import AssetError
from tax_agents.archive_transport import ArchiveError


logger = logging.getLogger(__name__)

DEFAULT_ALLOWED_HOSTS = ("127.0.0.1", "localhost", "[::1]")
CONTROL_API_VERSION = "0.2.0"
# 请求侧有界等待窗口（秒）：窗口内跑完就照旧直接回结果；超窗返回"仍在执行"，
# 由前端用 /api/tasks/current 的 run_in_flight 与阶段计时只读轮询继续观察——
# 启动与查询分离，HTTP 连接不再被长步骤（模型降级链最坏 40 分钟）占住，
# 断线、刷新、重复点击都不会中断或重排执行。
RUN_REQUEST_WAIT_SECONDS = 30.0


def _observe_completed_task(observer: Callable[[str], Any], task_id: str) -> None:
    """Candidate registration failures cannot change an already completed task."""
    try:
        observer(task_id)
    except Exception:
        logger.exception("Completed task observer failed for %s", task_id)


async def _await_pooled(
    executor: ThreadPoolExecutor,
    func: Callable[..., Any],
    *args: Any,
    on_done: Callable[[], None],
    wait_seconds: float | None = None,
    on_pending: Callable[[], Any] | None = None,
) -> Any:
    """把阻塞工作交给线程池，并把收尾回调绑定到工作真正结束。

    不能把"释放执行占位"挂在等待协程的 finally 上：客户端断开、等待协程被
    取消时工作线程并不会被取消，提前释放会让下一次提交再排一个执行（同一
    任务被串行推进两次）。只有提交失败才就地回调一次，其余情况由 Future
    的 done 回调在真正完成（或被池取消未执行）时触发。

    `wait_seconds` 是请求侧的有界等待窗口：窗口内完成就像以前一样直接返回
    结果；超窗则返回 `on_pending()` 的"仍在执行"回执，工作线程继续跑（用
    `asyncio.shield` 保证超时不会取消底层工作），调用方改用只读查询
    （`/api/tasks/current` 的 `run_in_flight` 与阶段计时）继续观察——
    HTTP 连接不再被长步骤一直占住，断线/刷新都不影响执行。
    """
    try:
        future = executor.submit(func, *args)
    except RuntimeError:
        on_done()
        raise
    future.add_done_callback(lambda _done: on_done())
    wrapped = asyncio.wrap_future(future)
    if wait_seconds is None or on_pending is None:
        return await wrapped
    try:
        return await asyncio.wait_for(asyncio.shield(wrapped), timeout=wait_seconds)
    except asyncio.TimeoutError:
        return on_pending()


# 作品链接收割要独占 企业 Chrome 9245。重复点击发布确认会起多个收割线程互相抢
# 租约，把彼此都拖成 BROWSER_LEASE_BUSY，所以同一任务同时只允许一个在跑。
_harvest_inflight: set[str] = set()
_harvest_inflight_lock = Lock()


def _reserve_harvest_once(task_id: str) -> Callable[[], None] | None:
    from tax_agents.first_comment import harvest_in_flight

    with _harvest_inflight_lock:
        if task_id in _harvest_inflight:
            return None
        reservation = harvest_in_flight(task_id)
        reservation.__enter__()
        _harvest_inflight.add(task_id)

    def release() -> None:
        with _harvest_inflight_lock:
            _harvest_inflight.discard(task_id)
            reservation.__exit__(None, None, None)

    return release


def _run_harvest_once(service: Any, task_id: str) -> None:
    release = _reserve_harvest_once(task_id)
    if release is None:
        return
    try:
        service.harvest_published_urls(task_id)
    except Exception as exc:
        logger.exception("Background URL harvest failed for task %s", task_id)
        task = service._store.get_task(task_id)
        service._store.record_error(
            task_id, category="url_harvest", code=str(getattr(exc, "code", "URL_HARVEST_FAILED")),
            severity="medium", stage_id=task["current_stage"], agent_id="publishing_operator",
            message="后台作品链接收割失败，请查看任务错误并核对后重试", retryable=True,
            idempotent=True, evidence=(),
        )
    finally:
        release()


def _schedule_harvest_once(executor: Any, service: Any, task_id: str) -> Any:
    """在入队前登记；实际线程完成或排队取消后才释放，不受 ASGI 请求取消影响。"""
    release = _reserve_harvest_once(task_id)
    if release is None:
        return None
    try:
        future = executor.submit(service.harvest_published_urls, task_id)
    except BaseException:
        release()
        raise
    def finished(completed: Any) -> None:
        try:
            if not completed.cancelled():
                error = completed.exception()
                if error is not None:
                    logger.error(
                        "[HARVEST_URLS] task=%s 收割作业失败", task_id,
                        exc_info=(type(error), error, error.__traceback__),
                    )
        finally:
            release()

    future.add_done_callback(finished)
    return future


# 数据回流跑完（任务 completed）后自动推 GEO。前端自动推进会连着调 run，
# 同一任务的同步线程也只允许一个在跑，避免重复 enqueue/dispatch 互相打架。
_geo_sync_inflight: set[str] = set()
_geo_sync_inflight_lock = Lock()


def _sync_geo_once(
    task_id: str,
    *,
    get_view: Any,
    outbox: Any,
    dispatcher: Any,
    ensure_binding: Any = None,
) -> None:
    """把已完成任务推给 GEO：迁移预检 → 按需绑定 → 入队 → 投递。

    绝不抛出。任务已经跑完了，GEO 同步失败不该反过来污染它的状态；
    失败原因（未绑定、同 revision 已投递、GEO 不可达）一律进日志，
    人工仍可在前端 GEO 面板按原来的流程接管。
    """

    with _geo_sync_inflight_lock:
        if task_id in _geo_sync_inflight:
            return
        _geo_sync_inflight.add(task_id)
    try:
        task_view = get_view(task_id)
        outbox.require_source_key_sync_safe(task_view)
        if ensure_binding is not None and outbox.get_binding(task_id) is None:
            ensure_binding(task_id)
        event = outbox.enqueue_task_view(task_view)
        if event.get("status") == "pending" and dispatcher is not None:
            event = dispatcher.dispatch_message(event["message_id"])
        logger.info(
            "[GEO_AUTO_SYNC] task=%s message=%s status=%s",
            task_id,
            event.get("message_id"),
            event.get("status"),
        )
    except GeoSourceKeyMigrationRequired as exc:
        logger.warning(
            "[GEO_AUTO_SYNC] task=%s revision=%s outcome=blocked "
            "error_code=%s baseline_message=%s plan_hash=%s "
            "rekey_count=%d ambiguous_count=%d enqueue=0 dispatch=0",
            task_id,
            exc.current_revision,
            exc.code,
            exc.baseline_message_id,
            exc.plan_hash,
            exc.rekey_count,
            exc.ambiguous_count,
        )
    except Exception as exc:  # noqa: BLE001 - 见 docstring：同步失败不得影响任务
        logger.warning("[GEO_AUTO_SYNC] task=%s 未同步：%s", task_id, exc)
    finally:
        with _geo_sync_inflight_lock:
            _geo_sync_inflight.discard(task_id)


# MCP 令牌只允许命中 MCP 工具实际使用的 method + path 组合。这里使用
# 完整匹配，不把 GEO 通配代理、门禁审批、登录、发布、同步或执行端点纳入范围。
_MCP_SCOPE_EXACT_ROUTES = frozenset(
    {
        ("GET", "/api/tasks"),
        ("POST", "/api/tasks"),
        ("POST", "/api/geo/submit"),
        ("GET", "/api/geo/projects"),
    }
)
_MCP_TASK_SEGMENT = r"(?!current(?:/|$)|history(?:/|$)|delete-batch(?:/|$))[^/]{1,128}"
_MCP_ARTIFACT_SEGMENT = r"[^/]{1,128}"
_MCP_GEO_ID_SEGMENT = r"[1-9][0-9]{0,18}"
_MCP_GEO_MODEL_QUERY_PATH_PATTERN = re.compile(
    rf"/projects/{_MCP_GEO_ID_SEGMENT}/model-query-tasks"
)
_MCP_GEO_MODEL_QUERY_BODY_KEYS = frozenset(
    {
        "question_id",
        "model_name",
        "account_id",
        "round_number",
        "is_web_search",
        "batch_name",
        "priority",
        "auto_dispatch",
    }
)
_MCP_SCOPE_ROUTE_PATTERNS = (
    ("GET", re.compile(rf"/api/geo/records/{_MCP_GEO_ID_SEGMENT}")),
    ("GET", re.compile(rf"/api/tasks/{_MCP_TASK_SEGMENT}")),
    (
        "GET",
        re.compile(rf"/api/tasks/{_MCP_TASK_SEGMENT}/supervision"),
    ),
    (
        "GET",
        re.compile(rf"/api/artifacts/{_MCP_ARTIFACT_SEGMENT}"),
    ),
    (
        "POST",
        re.compile(rf"/api/tasks/{_MCP_TASK_SEGMENT}/create-from-topic"),
    ),
    ("POST", re.compile(rf"/api/tasks/{_MCP_TASK_SEGMENT}/run")),
    ("POST", re.compile(rf"/api/tasks/{_MCP_TASK_SEGMENT}/recover")),
    ("POST", re.compile(rf"/api/tasks/{_MCP_TASK_SEGMENT}/rework")),
    (
        "GET",
        re.compile(rf"/api/geo/projects/{_MCP_GEO_ID_SEGMENT}/records"),
    ),
    (
        "GET",
        re.compile(rf"/api/geo/projects/{_MCP_GEO_ID_SEGMENT}/dashboard"),
    ),
    (
        "GET",
        re.compile(
            rf"/api/geo/projects/{_MCP_GEO_ID_SEGMENT}/reports/overview"
        ),
    ),
    (
        "GET",
        re.compile(
            rf"/api/geo/projects/{_MCP_GEO_ID_SEGMENT}/diagnosis-tasks"
        ),
    ),
    (
        "GET",
        re.compile(rf"/api/geo/diagnosis-tasks/{_MCP_GEO_ID_SEGMENT}"),
    ),
    (
        "POST",
        re.compile(
            rf"/api/geo/projects/{_MCP_GEO_ID_SEGMENT}/model-query-tasks"
        ),
    ),
    (
        "GET",
        re.compile(
            rf"/api/geo/projects/{_MCP_GEO_ID_SEGMENT}/indexing-checks"
        ),
    ),
    (
        "POST",
        re.compile(
            rf"/api/geo/projects/{_MCP_GEO_ID_SEGMENT}/indexing-checks"
        ),
    ),
    (
        "GET",
        re.compile(rf"/api/geo/indexing-checks/{_MCP_GEO_ID_SEGMENT}"),
    ),
)


def mcp_scope_allows(method: str, path: str) -> bool:
    """判断 MCP 专用令牌是否可访问给定的 8787 路由。"""

    if not isinstance(method, str) or not isinstance(path, str):
        return False
    selected_method = method.upper()
    if (selected_method, path) in _MCP_SCOPE_EXACT_ROUTES:
        return True
    return any(
        selected_method == allowed_method and pattern.fullmatch(path) is not None
        for allowed_method, pattern in _MCP_SCOPE_ROUTE_PATTERNS
    )
MODEL_GATEWAY_BAD_REQUEST_CODES = frozenset(
    {
        "MODEL_REQUEST_INVALID",
        "MODEL_ROUTE_INVALID",
        "MODEL_PROFILE_INVALID",
        "MODEL_PROFILE_DISABLED",
        "MODEL_CREDENTIAL_MISSING",
        "MODEL_CREDENTIALS_INVALID",
    }
)
MODEL_GATEWAY_BAD_UPSTREAM_CODES = frozenset(
    {
        "MODEL_AUTH_FAILED",
        "MODEL_REQUEST_REJECTED",
        "MODEL_RESPONSE_INVALID",
        "MODEL_OUTPUT_NOT_JSON",
        "MODEL_OUTPUT_TRUNCATED",
        "MODEL_OUTPUT_CONTRACT_INVALID",
        "MODEL_OUTPUT_SCHEMA_INVALID",
        "MODEL_PROBE_INVALID",
    }
)
MODEL_GATEWAY_UNAVAILABLE_CODES = frozenset(
    {
        "MODEL_TIMEOUT",
        "MODEL_CONNECTION_FAILED",
        "MODEL_RATE_LIMITED",
        "MODEL_UPSTREAM_UNAVAILABLE",
        "MODEL_STREAM_INCOMPLETE",
        "MODEL_STREAM_CORRUPTED",
        "MODEL_GATEWAY_CLOSED",
        "MODEL_GATEWAY_INIT_FAILED",
    }
)


class StrictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ResolveInDoubtRequest(StrictRequest):
    """人工核对现场后作废一条 in_doubt 派发。

    actor 与 reason 都必填：in_doubt 的含义是"动作可能已经真的执行过、结果未知"，
        销这笔账必须留下谁判的、核对了什么现场，否则等于凭空销账。
    """
    actor: str = Field(min_length=1, max_length=120)
    reason: str = Field(min_length=1, max_length=2000)


class ClearCurrentTaskRequest(StrictRequest):
    task_id: str = Field(min_length=1, max_length=128)


class RefreshReviewRequest(StrictRequest):
    metrics: dict[str, Any] | None = None


class MediaRecoveryAuthorizationRequest(StrictRequest):
    expected_revision: int = Field(ge=1)
    plan_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    request_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._:-]+$")
    reason: str = Field(min_length=1, max_length=1000)
    repair_evidence: list[Annotated[str, Field(min_length=1, max_length=256)]] = Field(min_length=1, max_length=8)


class PairingCodeRequest(StrictRequest):
    execution_group: str = Field(min_length=1, max_length=64)
    name: str | None = Field(default=None, max_length=64)
    role: str = Field(min_length=1, max_length=32)


class RevokeExecutionGroupRoleRequest(StrictRequest):
    role: str = Field(min_length=1, max_length=32)


class CreateTaskRequest(StrictRequest):
    title: str = Field(min_length=1, max_length=200)
    user_request: str = Field(min_length=1, max_length=50_000)
    content_type: str = Field(min_length=1, max_length=100)
    target_platforms: list[str] = Field(default_factory=list, max_length=10)
    initial_inputs: dict[str, Any] = Field(default_factory=dict)
    profile_id: str = Field(default="general", min_length=1, max_length=128)
    workflow_mode: str = Field(default="express", min_length=1, max_length=32)
    skip_gates: list[str] = Field(default_factory=list, max_length=16)
    execution_group: str | None = Field(default=None, max_length=64)


class GeoSubmitRequest(StrictRequest):
    """GEO 投稿：已审物料接平台适配，未审参考资料走常规核查。"""
    profile_id: str = Field(default="general", min_length=1, max_length=128)
    materials_reviewed: bool = True
    title: str = Field(min_length=1, max_length=200)
    target_platforms: list[str] = Field(min_length=1, max_length=4)
    approved_draft: dict[str, Any] = Field(
        description="GEO 终稿正文 (fact-checked + copy-edited)"
    )
    approved_topic: dict[str, Any] = Field(
        description="GEO 选题 (title + angle + sources)"
    )
    approved_fact_pack: dict[str, Any] = Field(
        description="GEO 事实核查产物 (fact records mapped to tax pipeline schema)"
    )
    source_project_id: int | None = Field(
        default=None, description="来源 GEO 项目 ID"
    )
    source_record_id: int | None = Field(
        default=None, description="来源 GEO 诊断/事实记录 ID"
    )
    revision: int | None = Field(
        default=None, ge=1, description="GEO 版本修订号"
    )
    submit_hash: str | None = Field(
        default=None, max_length=128, description="幂等性控制哈希"
    )
class TopicCandidateSelectionRequest(StrictRequest):
    candidate_id: str = Field(min_length=1, max_length=200)
    candidate_group: str = Field(min_length=1, max_length=100)


class TopicChildRequest(StrictRequest):
    candidate_selections: list[TopicCandidateSelectionRequest] = Field(
        min_length=1, max_length=2
    )


class RunRequest(StrictRequest):
    max_steps: int = Field(default=100, ge=1, le=100)


class ReworkTaskRequest(StrictRequest):
    reason: str = Field(min_length=1, max_length=2_000)
    platforms: list[
        Annotated[str, Field(min_length=1, max_length=100)]
    ] | None = Field(default=None, min_length=1, max_length=10)
    # "copy"（默认）= 平台文案局部返工；"media" = 已填平台仅重做目标媒体，
    # 保留原平台文案与已填草稿，不重放填充。
    scope: Literal["copy", "media"] = "copy"
    # 显式返工目标只允许回到工作阶段；人工门禁、发布和完成阶段不能由返工请求跳过。
    target_stage: Literal[
        "intake",
        "topic_research",
        "fact_check",
        "outline",
        "draft",
        "platform_adaptation",
        "copy_review",
        "media_production",
        "media_review",
    ] | None = None
    client_request_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9._:-]{1,64}$",
    )


class HumanInterventionApprovalRequest(StrictRequest):
    evidence: str = Field(default="", max_length=2_000)


class PlatformDraftEmptyConfirmationRequest(StrictRequest):
    platform: str = Field(min_length=1, max_length=100)
    evidence: str = Field(min_length=1, max_length=2_000)


class PlatformCoverMissingConfirmationRequest(StrictRequest):
    platform: str = Field(min_length=1, max_length=100)
    evidence: str = Field(min_length=1, max_length=2_000)


class PlatformBodyMissingConfirmationRequest(StrictRequest):
    platform: str = Field(min_length=1, max_length=100)
    evidence: str = Field(min_length=1, max_length=2_000)


class PlatformDraftFilledConfirmationRequest(StrictRequest):
    platform: str = Field(min_length=1, max_length=100)
    evidence: str = Field(min_length=1, max_length=2_000)


class PlatformVerificationConfirmationRequest(StrictRequest):
    platform: str = Field(min_length=1, max_length=100)
    evidence: str = Field(min_length=1, max_length=2_000)


class PlatformFillRetryRequest(StrictRequest):
    platform: str = Field(min_length=1, max_length=100)


class PlatformDraftRecoveryRequest(StrictRequest):
    platform: str = Field(min_length=1, max_length=100)
    mode: Literal["inspect", "open_draft_manager", "restore_pending", "select_existing_draft", "repair_duplicate_body", "search_existing_draft", "recover"]
    recovery_batch_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")
    expected_context_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class PlatformFillSkipRequest(StrictRequest):
    platform: str = Field(min_length=1, max_length=100)
    reason: str = Field(min_length=1, max_length=500)


class FirstCommentRetryRequest(StrictRequest):
    platform: str = Field(min_length=1, max_length=100)
    expected_package_artifact_id: str = Field(min_length=1, max_length=100)
    expected_package_content_hash: str = Field(
        min_length=64,
        max_length=64,
        pattern=r"^[0-9a-f]{64}$",
    )


class FirstCommentVerifyRequest(StrictRequest):
    platform: str = Field(min_length=1, max_length=100)


class FirstCommentSkipRequest(StrictRequest):
    platform: str = Field(min_length=1, max_length=100)
    reason: str = Field(min_length=1, max_length=500)
    expected_package_artifact_id: str = Field(min_length=1, max_length=100)
    expected_package_content_hash: str = Field(
        min_length=64,
        max_length=64,
        pattern=r"^[0-9a-f]{64}$",
    )


class PublishedWorkSupplementRequest(StrictRequest):
    platform: str = Field(min_length=1, max_length=100)
    work_url: str = Field(min_length=1, max_length=500)
    evidence: str = Field(min_length=6, max_length=1000)
    published_at: str = Field(default="", max_length=100)
    expected_revision: int = Field(ge=1, strict=True)
    expected_approved_artifact_id: str = Field(min_length=1, max_length=100)
    expected_approved_content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_confirmation_artifact_id: str = Field(min_length=1, max_length=100)
    expected_confirmation_content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class LocalImportPlatformCopy(StrictRequest):
    title: str = Field(default="", max_length=300)
    body: str = Field(min_length=1, max_length=12_000)
    tags: list[str] = Field(default_factory=list, max_length=10)
    first_comment: str = Field(default="", max_length=500)
    short_title: str = Field(default="", max_length=100)
    summary: str = Field(default="", max_length=500)


class LocalImportFactItem(StrictRequest):
    claim: str = Field(min_length=1, max_length=1_000)
    source: str = Field(default="本地实测记录", max_length=200)
    url: str = Field(default="", max_length=500)


class ExternalPublishedWorkItem(StrictRequest):
    platform: str = Field(min_length=1, max_length=50)
    work_url: str = Field(min_length=1, max_length=800)
    published_at: str = Field(default="", max_length=100)
    title: str = Field(default="", max_length=200)
    evidence: str = Field(default="本地已发布视频作品外链合流", max_length=1_000)


class LocalImportCreateRequest(StrictRequest):
    title: str = Field(min_length=1, max_length=200)
    target_platforms: list[str] = Field(min_length=1, max_length=10)
    platform_versions: dict[str, LocalImportPlatformCopy] = Field(min_length=1)
    profile_id: str = Field(default="general", min_length=1, max_length=100)
    primary_keyword: str = Field(default="", max_length=120)
    search_keywords: list[str] = Field(default_factory=list, max_length=10)
    geo_questions: list[str] = Field(default_factory=list, max_length=6)
    geo_project_id: int | None = Field(default=None, ge=1)
    facts: list[LocalImportFactItem] = Field(default_factory=list, max_length=20)
    external_published_works: list[ExternalPublishedWorkItem] = Field(default_factory=list, max_length=10)
    auto_approve_prefill: bool = False
    finalize: bool = True
    set_current: bool = True
    execution_group: str | None = Field(default=None, min_length=1, max_length=100)


class LocalImportFinalizeRequest(StrictRequest):
    auto_approve_prefill: bool | None = None


class ExternalPublishedWorksRequest(StrictRequest):
    works: list[ExternalPublishedWorkItem] = Field(min_length=1, max_length=10)
    sync_geo_if_completed: bool = True


class FirstCommentWorkUrlRequest(StrictRequest):
    platform: str = Field(min_length=1, max_length=100)
    work_url: str = Field(default="", max_length=2000)
    work_id: str = Field(default="", max_length=200)
    expected_package_artifact_id: str = Field(min_length=1, max_length=100)
    expected_package_content_hash: str = Field(
        min_length=64,
        max_length=64,
        pattern=r"^[0-9a-f]{64}$",
    )


class FirstCommentManualCompleteRequest(StrictRequest):
    platform: str = Field(min_length=1, max_length=100)
    expected_package_artifact_id: str = Field(min_length=1, max_length=100)
    expected_package_content_hash: str = Field(
        min_length=64,
        max_length=64,
        pattern=r"^[0-9a-f]{64}$",
    )


class SkipFillAndAdvanceRequest(StrictRequest):
    evidence: str = Field(min_length=1, max_length=2_000)


class SupplyInputRequest(StrictRequest):
    artifact_type: str = Field(min_length=1, max_length=100)
    content: Any
    expected_revision: int = Field(ge=1)


class DeliveryReworkFeedback(StrictRequest):
    scope: Literal["copy", "cover", "video", "media"]
    platform: str | None = Field(default=None, min_length=1, max_length=100)
    asset_id: str | None = Field(default=None, min_length=1, max_length=200)
    issue_type: Literal[
        "visual", "copy_mismatch", "technical", "audio", "timing", "other"
    ]
    location: str | None = Field(default=None, max_length=500)
    instruction: str = Field(min_length=1, max_length=2_000)


class GateDecisionRequest(StrictRequest):
    decision: Literal["approve", "rework", "confirm_manual_action"]
    evidence: list[Any] = Field(default_factory=list, max_length=100)
    approved_content: Any | None = None
    confirmation_mode: Literal["manual", "document_quick_pass"] = "manual"
    rework_feedback: DeliveryReworkFeedback | None = None


class RuleOverride(StrictRequest):
    agent_id: str = Field(min_length=1, max_length=100)
    mission: str = Field(min_length=1, max_length=10_000)
    responsibilities: list[str] = Field(min_length=1, max_length=30)
    forbidden: list[str] = Field(min_length=1, max_length=30)
    stage_instructions: dict[str, list[str]] = Field(min_length=1, max_length=10)


class SandboxTaskRequest(CreateTaskRequest):
    rule_override: RuleOverride
    model_profile_id: str | None = Field(default=None, min_length=1, max_length=100)


class ModelProfileUpdate(StrictRequest):
    id: str = Field(min_length=1, max_length=100)
    name: str = Field(min_length=1, max_length=200)
    provider: str = Field(min_length=1, max_length=100)
    base_url: str = Field(min_length=1, max_length=2_048)
    model: str = Field(min_length=1, max_length=200)
    timeout_seconds: float = Field(ge=1, le=900)
    max_retries: int = Field(ge=0, le=3)
    enabled: bool
    credential_source_profile_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
    )
    api_key: str | None = Field(default=None, min_length=1, max_length=500)


ModelIdentifier = Annotated[str, Field(min_length=1, max_length=100)]


class ModelAssignmentsUpdate(StrictRequest):
    global_default: ModelIdentifier
    agents: dict[ModelIdentifier, ModelIdentifier] = Field(max_length=100)
    stages: dict[ModelIdentifier, ModelIdentifier] = Field(max_length=200)


class ModelSettingsUpdateRequest(StrictRequest):
    expected_revision: int = Field(ge=1)
    profiles: list[ModelProfileUpdate] = Field(min_length=1, max_length=64)
    assignments: ModelAssignmentsUpdate


class ModelProfileTestRequest(StrictRequest):
    expected_revision: int = Field(ge=1)
    override_base_url: str | None = Field(default=None)
    override_model: str | None = Field(default=None)


class TargetReference(StrictRequest):
    kind: Literal[
        "field", "artifact", "task", "account_preference", "formal_workflow"
    ]
    id: str = Field(min_length=1, max_length=500)


class ChangeRequestCreate(StrictRequest):
    scope: Literal[
        "current_field",
        "current_artifact",
        "current_task",
        "account_preference",
        "formal_workflow",
    ]
    target_refs: list[TargetReference] = Field(min_length=1, max_length=100)
    instruction: str = Field(min_length=1, max_length=20_000)
    allowed_fields: list[str] = Field(default_factory=list, max_length=200)
    protected_fields: list[str] = Field(default_factory=list, max_length=200)
    impact_preview: Any = None


class ChangeDecisionRequest(StrictRequest):
    decision: Literal["approve", "reject", "cancel"]


class TaskBatchDeleteRequest(StrictRequest):
    task_ids: list[str] = Field(min_length=1, max_length=200)


class GeoBindingRequest(StrictRequest):
    project_id: int = Field(ge=1)


class GeoSyncEnqueueRequest(StrictRequest):
    source_execution_mode: Literal["real", "simulation", "test_fixture"] | None = None


class GeoSyncDispatchRequest(StrictRequest):
    limit: int = Field(default=10, ge=1, le=100)


class ApiError(Exception):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def _enforce_mcp_geo_body_scope(
    method: str,
    normalized_geo_path: str,
    body: bytes,
) -> None:
    """阻止 MCP 通过已允许的 GEO 建单路由夹带自动执行授权。"""

    if (
        method != "POST"
        or _MCP_GEO_MODEL_QUERY_PATH_PATTERN.fullmatch(normalized_geo_path)
        is None
    ):
        return
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ApiError(
            status.HTTP_400_BAD_REQUEST,
            "MCP_BODY_INVALID",
            "MCP GEO 请求体必须是有效 JSON 对象",
        ) from exc
    if not isinstance(payload, dict):
        raise ApiError(
            status.HTTP_400_BAD_REQUEST,
            "MCP_BODY_INVALID",
            "MCP GEO 请求体必须是有效 JSON 对象",
        )
    if payload.get("auto_dispatch") is not False:
        raise ApiError(
            status.HTTP_403_FORBIDDEN,
            "MCP_BODY_SCOPE_FORBIDDEN",
            "MCP 只能创建明确禁用自动执行的 GEO 模型查询",
        )
    supplied_keys = frozenset(payload)
    if supplied_keys - _MCP_GEO_MODEL_QUERY_BODY_KEYS:
        raise ApiError(
            status.HTTP_403_FORBIDDEN,
            "MCP_BODY_SCOPE_FORBIDDEN",
            "MCP GEO 请求体包含未授权字段",
        )
    if supplied_keys != _MCP_GEO_MODEL_QUERY_BODY_KEYS:
        raise ApiError(
            status.HTTP_400_BAD_REQUEST,
            "MCP_BODY_INVALID",
            "MCP GEO 请求体缺少受控建单字段",
        )


class FixedWindowRateLimiter:
    def __init__(
        self,
        limit: int,
        *,
        window_seconds: int = 60,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("rate_limit_per_minute 必须是正整数")
        self._limit = limit
        self._window_seconds = window_seconds
        self._clock = clock
        self._entries: dict[str, deque[float]] = {}
        self._max_keys = 10000
        self._lock = Lock()

    def allow(self, key: str) -> bool:
        now = self._clock()
        cutoff = now - self._window_seconds
        with self._lock:
            entries = self._entries.get(key)
            if entries is not None:
                while entries and entries[0] <= cutoff:
                    entries.popleft()
                if not entries:
                    del self._entries[key]
                    entries = None
            if entries is None:
                if len(self._entries) >= self._max_keys:
                    expired_keys = [
                        k for k, timestamps in self._entries.items()
                        if not timestamps or timestamps[-1] <= cutoff
                    ]
                    for k in expired_keys:
                        del self._entries[k]
                if len(self._entries) >= self._max_keys:
                    return False
                entries = deque()
                self._entries[key] = entries
            if len(entries) >= self._limit:
                return False
            entries.append(now)
            return True


def _error_response(
    status_code: int,
    code: str,
    message: str,
    *,
    retryable: bool | None = None,
    details: Mapping[str, Any] | None = None,
) -> JSONResponse:
    error: dict[str, Any] = {"code": code, "message": message}
    if retryable is not None:
        error["retryable"] = retryable
    if details:
        error["details"] = dict(details)
    return JSONResponse(
        status_code=status_code,
        content={"error": error},
    )


def _model_gateway_http_status(code: str, retryable: bool) -> int:
    if code in MODEL_GATEWAY_BAD_REQUEST_CODES:
        return status.HTTP_400_BAD_REQUEST
    if code in MODEL_GATEWAY_BAD_UPSTREAM_CODES:
        return status.HTTP_502_BAD_GATEWAY
    if code in MODEL_GATEWAY_UNAVAILABLE_CODES:
        return status.HTTP_503_SERVICE_UNAVAILABLE
    return (
        status.HTTP_503_SERVICE_UNAVAILABLE
        if retryable
        else status.HTTP_502_BAD_GATEWAY
    )


def _model_gateway_public_message(status_code: int) -> str:
    if status_code == status.HTTP_400_BAD_REQUEST:
        return "模型配置、路由或凭据输入无效"
    if status_code == status.HTTP_502_BAD_GATEWAY:
        return "模型上游服务拒绝请求或返回无效响应"
    return "模型服务暂时不可用"


def _normalize_allowed_hosts(value: Sequence[str] | None) -> tuple[str, ...]:
    supplied = DEFAULT_ALLOWED_HOSTS if value is None else value
    if isinstance(supplied, (str, bytes)) or not isinstance(supplied, Sequence):
        raise ValueError("allowed_hosts 必须是主机名数组")
    normalized: list[str] = []
    for host in supplied:
        if not isinstance(host, str) or not host.strip():
            raise ValueError("allowed_hosts 只能包含非空主机名")
        clean = host.strip().casefold()
        if "*" in clean or "/" in clean or "://" in clean:
            raise ValueError("allowed_hosts 不允许通配符或 URL")
        if clean not in normalized:
            normalized.append(clean)
    if not normalized:
        raise ValueError("allowed_hosts 不得为空")
    return tuple(normalized)


def _origin_matches_request(origin: str, request: Request) -> bool:
    try:
        parsed = urlsplit(origin)
        origin_port = parsed.port
    except ValueError:
        return False
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.hostname is None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        return False
    request_url = request.url
    request_port = request_url.port
    origin_effective_port = origin_port or (443 if parsed.scheme == "https" else 80)
    request_effective_port = request_port or (
        443 if request_url.scheme == "https" else 80
    )
    return (
        parsed.scheme == request_url.scheme
        and parsed.hostname.casefold() == (request_url.hostname or "").casefold()
        and origin_effective_port == request_effective_port
    )


def _normalized_host_header(value: str | None) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = urlsplit(f"//{value.strip()}")
        _ = parsed.port
    except ValueError:
        return None
    if (
        parsed.hostname is None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        return None
    hostname = parsed.hostname.casefold()
    return f"[{hostname}]" if ":" in hostname else hostname


# 已验证设备的限流分桶：heartbeat/ack/reconcile 控制回执路径与 pull/其他普通请求
# 各占独立桶，桶额度仍沿用原 rate_limit_per_minute 配置。
_DEVICE_RATE_CONTROL_PATHS = frozenset({
    "/api/assistant/heartbeat",
    "/api/assistant/ack",
    "/api/assistant/reconcile",
})


def _device_rate_key(app: FastAPI, request: Request) -> str | None:
    """仅严格认证成功的设备获得独立限流桶；任何失败都退回保守host桶。

    每次请求都重新走 DeviceRegistry.authenticate_request，不缓存认证结果，
    重复header、停用设备、错token一律失败（fail closed），撤销即时生效；
    桶key只取认证后的 device_id，绝不采信任意 X-Device-ID 头。
    """
    registry = getattr(getattr(app, "state", None), "device_registry", None)
    if registry is None:
        return None
    try:
        device_id = registry.authenticate_request(request).device_id
    except Exception:
        return None
    bucket = "control" if request.url.path in _DEVICE_RATE_CONTROL_PATHS else "normal"
    return sha256(f"device:{bucket}:{device_id}".encode("utf-8")).hexdigest()


def create_app(
    service: ControlService,
    *,
    api_token: str,
    mcp_api_token: str | None = None,
    session_token: str | None = None,
    geo_submission_token: str | None = None,
    session_bootstrap_mode: str = "local",
    gateway_auth: TrustedGatewayAuth | None = None,
    outbound_router: APIRouter | None = None,
    frontend_root: Path | None = None,
    asset_stream_authorizer: Callable | None = None,
    archive_stream_authorizer: Callable | None = None,
    deployment_gate: Any | None = None,
    migration_gate: Any | None = None,
    allowed_hosts: Sequence[str] | None = None,
    cors_origins: Sequence[str] | None = None,
    max_body_bytes: int = 1024 * 1024,
    rate_limit_per_minute: int = 120,
    browser_starter: Callable[[], dict[str, Any]] | None = None,
    platform_harvest_enabled: bool = True,
    workflow_variant: str = "standard",
    assistant_status_provider: Callable[[], dict[str, Any]] | None = None,
    assistant_jobs_provider: Callable[[int], dict[str, Any]] | None = None,
    protected_routers: Sequence[APIRouter] = (),
    geo_gateway: GeoGateway | None = None,
    service_registry: ServiceRegistry | None = None,
    geo_sync_outbox: GeoSyncOutbox | None = None,
    geo_sync_dispatcher: GeoSyncDispatcher | None = None,
    geo_auto_sync_project_id: int | None = None,
    completed_task_observer: Callable[[str], Any] | None = None,
    operator_service: Any | None = None,
) -> FastAPI:
    if not isinstance(service, ControlService):
        raise ValueError("service 必须是 ControlService")
    service_gate = getattr(service, "_migration_gate", None)
    if migration_gate is not None and service_gate is not None and migration_gate is not service_gate:
        raise ValueError("API migration gate must match ControlService")
    migration_gate = migration_gate or service_gate
    if session_bootstrap_mode not in ("local", "authenticated"):
        raise ValueError("session_bootstrap_mode 必须是 local 或 authenticated")
    if workflow_variant not in {"standard", "community"}:
        raise ValueError("workflow_variant 必须是 standard 或 community")
    if workflow_variant == "community":
        platform_harvest_enabled = False
        browser_starter = None
        operator_service = None
    if not isinstance(api_token, str) or len(api_token) < 32:
        raise ValueError("api_token 必须是至少 32 个字符的非空字符串")
    selected_mcp_api_token = None
    if mcp_api_token is not None:
        if not isinstance(mcp_api_token, str) or len(mcp_api_token) < 32:
            raise ValueError(
                "mcp_api_token 必须是至少 32 个字符的非空字符串"
            )
        if hmac.compare_digest(mcp_api_token, api_token):
            raise ValueError("mcp_api_token 必须与 api_token 独立")
        selected_mcp_api_token = mcp_api_token
    selected_session_token = (
        secrets.token_urlsafe(32) if session_token is None else session_token
    )
    if (
        not isinstance(selected_session_token, str)
        or len(selected_session_token) < 32
    ):
        raise ValueError("session_token 必须是至少 32 个字符的非空字符串")
    if hmac.compare_digest(selected_session_token, api_token):
        raise ValueError("session_token 必须与 api_token 独立")
    if selected_mcp_api_token is not None and hmac.compare_digest(
        selected_session_token,
        selected_mcp_api_token,
    ):
        raise ValueError("session_token 必须与 mcp_api_token 独立")
    if geo_submission_token is not None:
        if not isinstance(geo_submission_token, str) or len(geo_submission_token) < 32:
            raise ValueError("geo_submission_token 必须是至少 32 个字符的非空字符串")
        for name, credential in (
            ("api_token", api_token),
            ("mcp_api_token", selected_mcp_api_token),
            ("session_token", selected_session_token),
        ):
            if credential is not None and hmac.compare_digest(
                geo_submission_token.encode("utf-8"), credential.encode("utf-8")
            ):
                raise ValueError(f"geo_submission_token 必须与 {name} 独立")
    trusted_hosts = _normalize_allowed_hosts(allowed_hosts)
    if (
        isinstance(max_body_bytes, bool)
        or not isinstance(max_body_bytes, int)
        or max_body_bytes < 1
    ):
        raise ValueError("max_body_bytes 必须是正整数")
    read_limiter = FixedWindowRateLimiter(rate_limit_per_minute)
    write_limiter = FixedWindowRateLimiter(rate_limit_per_minute)
    if assistant_status_provider is not None and not callable(
        assistant_status_provider
    ):
        raise ValueError("assistant_status_provider 必须可调用")
    if assistant_jobs_provider is not None and not callable(
        assistant_jobs_provider
    ):
        raise ValueError("assistant_jobs_provider 必须可调用")
    if any(not isinstance(router, APIRouter) for router in protected_routers):
        raise ValueError("protected_routers 必须只包含 APIRouter")
    if geo_gateway is not None and not isinstance(geo_gateway, GeoGateway):
        raise ValueError("geo_gateway 必须是 GeoGateway")
    if service_registry is not None and not isinstance(
        service_registry, ServiceRegistry
    ):
        raise ValueError("service_registry 必须是 ServiceRegistry")
    if geo_sync_outbox is not None and not isinstance(
        geo_sync_outbox, GeoSyncOutbox
    ):
        raise ValueError("geo_sync_outbox 必须是 GeoSyncOutbox")
    if geo_sync_dispatcher is not None and not isinstance(
        geo_sync_dispatcher, GeoSyncDispatcher
    ):
        raise ValueError("geo_sync_dispatcher 必须是 GeoSyncDispatcher")
    if geo_auto_sync_project_id is not None and (
        not isinstance(geo_auto_sync_project_id, int)
        or isinstance(geo_auto_sync_project_id, bool)
        or geo_auto_sync_project_id < 1
    ):
        raise ValueError("geo_auto_sync_project_id 必须是正整数")
    selected_service_registry = service_registry or ServiceRegistry(
        control_plane_id="tax-control",
        control_plane_version=CONTROL_API_VERSION,
        services=(),
    )
    _task_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="task-run")

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            await asyncio.to_thread(_task_executor.shutdown, wait=True, cancel_futures=False)

    app = FastAPI(
        lifespan=lifespan,
        title="企业营销 GEO 控制 API",
        version=CONTROL_API_VERSION,
        docs_url="/docs",
        redoc_url=None,
        openapi_url="/openapi.json",
    )

    def require_platform_execution() -> None:
        if workflow_variant == "community":
            raise ControlConflict(
                "社区基础运行不提供平台登录、编辑器写入、评论或平台采集",
                code="COMMUNITY_PLATFORM_AUTOMATION_DISABLED",
            )
    
    if cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    @app.middleware("http")
    async def security_middleware(request: Request, call_next):
        response: JSONResponse | Any
        request_host = _normalized_host_header(request.headers.get("host"))
        if request_host not in trusted_hosts:
            response = _error_response(
                status.HTTP_400_BAD_REQUEST,
                "HOST_FORBIDDEN",
                "请求主机不允许",
            )
            return _with_security_headers(response)
        if request.url.path.startswith("/api/"):
            if deployment_gate is not None and not deployment_gate.allows(request):
                return _with_security_headers(_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE, "CLOUD_READ_ONLY",
                    "云端正在隔离验收或迁移，暂时只读",
                ))
            stream_limit = None
            asset_match = re.fullmatch(r"/api/assistant/assets/(disp_[a-f0-9]{32})/([^/]+)/content", request.url.path)
            if request.method == "PUT" and asset_match and asset_stream_authorizer is not None:
                try:
                    stream_limit = await asset_stream_authorizer(request, *asset_match.groups())
                except HTTPException as exc:
                    return _with_security_headers(JSONResponse(status_code=exc.status_code, content={"detail": exc.detail}))
            archive_match = re.fullmatch(r'/api/assistant/archive-transfers/([a-f0-9]{64})', request.url.path)
            if request.method == 'PUT' and archive_match and archive_stream_authorizer is not None:
                try:
                    stream_limit = await archive_stream_authorizer(request, archive_match.group(1))
                except HTTPException as exc:
                    return _with_security_headers(JSONResponse(status_code=exc.status_code, content={'detail': exc.detail}))
                except ArchiveError as exc:
                    return _with_security_headers(_error_response(exc.http_status, exc.code, '归档传输授权不可用'))
            local_media_match = re.fullmatch(
                r"/api/tasks/([^/]+)/import-media/([a-z][a-z0-9_]{0,31})/([a-z][a-z0-9_]{0,31})",
                request.url.path,
            )
            if request.method == "PUT" and local_media_match:
                from tax_agents.local_import import (
                    LOCAL_IMPORT_MAX_IMAGE_BYTES,
                    LOCAL_IMPORT_MAX_VIDEO_BYTES,
                )

                req_token = request.headers.get("x-api-token", "")
                req_cookie = request.cookies.get("tax_agents_session", "")
                media_authed = (
                    (bool(req_token) and hmac.compare_digest(req_token, api_token))
                    or (bool(req_cookie) and hmac.compare_digest(req_cookie, selected_session_token))
                    or (
                        not req_token
                        and gateway_auth is not None
                        and "x-tax-gateway-token" in request.headers
                        and gateway_auth.authorize(request) is not None
                    )
                )
                if media_authed:
                    stream_limit = (
                        LOCAL_IMPORT_MAX_VIDEO_BYTES
                        if local_media_match.group(3) == "video"
                        else LOCAL_IMPORT_MAX_IMAGE_BYTES
                    )
            request_limit = stream_limit if stream_limit is not None else max_body_bytes
            origin = request.headers.get("origin")
            if isinstance(origin, str) and not (
                origin in (cors_origins or ()) or _origin_matches_request(origin, request)
            ):
                response = _error_response(
                    status.HTTP_403_FORBIDDEN,
                    "ORIGIN_FORBIDDEN",
                    "请求来源不允许",
                )
                return _with_security_headers(response)
            content_length = request.headers.get("content-length")
            if content_length is not None:
                try:
                    declared_size = int(content_length)
                except ValueError:
                    response = _error_response(
                        status.HTTP_400_BAD_REQUEST,
                        "INVALID_CONTENT_LENGTH",
                        "Content-Length 无效",
                    )
                    return _with_security_headers(response)
                if declared_size < 0 or declared_size > request_limit:
                    response = _error_response(
                        status.HTTP_413_CONTENT_TOO_LARGE,
                        "REQUEST_TOO_LARGE",
                        "请求体超过允许大小",
                    )
                    return _with_security_headers(response)
            client_host = request.client.host if request.client else "local"
            raw_token = request.headers.get("x-api-token", "") or request.cookies.get(
                "tax_agents_session", ""
            )
            if request.url.path.startswith("/api/assistant/"):
                raw_token = request.headers.get("authorization", "") or raw_token
            is_valid_auth = False
            if raw_token:
                if hmac.compare_digest(raw_token, api_token) or (
                    selected_mcp_api_token is not None
                    and hmac.compare_digest(raw_token, selected_mcp_api_token)
                ) or hmac.compare_digest(raw_token, selected_session_token):
                    is_valid_auth = True
            if is_valid_auth:
                rate_key = sha256(f"auth:{client_host}:{raw_token}".encode("utf-8")).hexdigest()
            else:
                # 管理/会话之外：严格认证成功的设备按 设备+桶 独立限流，
                # 未鉴权（含伪造/重复header、错token）一律保守host桶。
                rate_key = _device_rate_key(app, request) or sha256(
                    f"host:{client_host}".encode("utf-8")
                ).hexdigest()
            limiter = (
                read_limiter
                if request.method in {"GET", "HEAD", "OPTIONS"}
                else write_limiter
            )
            if not limiter.allow(rate_key):
                response = _error_response(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    "RATE_LIMITED",
                    "请求过于频繁，请稍后重试",
                )
                response.headers["Retry-After"] = "60"
                return _with_security_headers(response)
            if stream_limit is None:
                body = bytearray()
                async for chunk in request.stream():
                    if len(body) + len(chunk) > max_body_bytes:
                        response = _error_response(
                            status.HTTP_413_CONTENT_TOO_LARGE,
                            "REQUEST_TOO_LARGE",
                            "请求体超过允许大小",
                        )
                        return _with_security_headers(response)
                    body.extend(chunk)
                request._body = bytes(body)
            if migration_gate is not None:
                try:
                    migration_gate.check_http(request, getattr(request, "_body", b""))
                except MigrationIsolationError as exc:
                    return _with_security_headers(_error_response(
                        status.HTTP_409_CONFLICT, exc.code, str(exc),
                    ))
        response = await call_next(request)
        return _with_security_headers(response)

    def _with_security_headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    def require_auth(
        request: Request,
        x_api_token: Annotated[str | None, Header(alias="X-API-Token")] = None,
        tax_agents_session: Annotated[str | None, Cookie()] = None,
    ) -> None:
        if x_api_token is None and gateway_auth is not None and "x-tax-gateway-token" in request.headers:
            gateway_user = gateway_auth.authorize(request)
            if gateway_user is None:
                raise ApiError(status.HTTP_401_UNAUTHORIZED, "GATEWAY_AUTH_INVALID", "网关身份无效")
            request.state.auth_role = "gateway"
            request.state.gateway_user = gateway_user
            return
        bridge_credential = request.headers.get("x-geo-bridge-token")
        if x_api_token is None and bridge_credential is not None and geo_submission_token is not None:
            try:
                loopback_peer = bool(request.client and ip_address(request.client.host).is_loopback)
            except ValueError:
                loopback_peer = False
            forwarded = any(
                name in {"forwarded", "x-real-ip"} or name.startswith("x-forwarded-")
                for name in request.headers
            )
            if not (
                request.method == "POST"
                and request.url.path == "/api/geo/submit"
                and loopback_peer
                and not forwarded
                and hmac.compare_digest(
                    bridge_credential.encode("utf-8"), geo_submission_token.encode("utf-8")
                )
            ):
                raise ApiError(status.HTTP_401_UNAUTHORIZED, "AUTH_INVALID", "GEO 投稿认证无效")
            request.state.auth_role = "geo_submission"
            return
        if x_api_token is not None:
            if hmac.compare_digest(x_api_token, api_token):
                request.state.auth_role = "full_api"
                return
            if selected_mcp_api_token is not None and hmac.compare_digest(
                x_api_token,
                selected_mcp_api_token,
            ):
                if not mcp_scope_allows(request.method, request.url.path):
                    raise ApiError(
                        status.HTTP_403_FORBIDDEN,
                        "MCP_SCOPE_FORBIDDEN",
                        "MCP 凭据无权访问该控制端点",
                    )
                request.state.auth_role = "mcp"
                return
            valid = False
        elif tax_agents_session is not None:
            valid = hmac.compare_digest(
                tax_agents_session,
                selected_session_token,
            )
        else:
            raise ApiError(status.HTTP_401_UNAUTHORIZED, "AUTH_REQUIRED", "需要本地会话")
        if not valid:
            raise ApiError(
                status.HTTP_401_UNAUTHORIZED,
                "AUTH_INVALID",
                "本地认证凭据无效",
            )
        request.state.auth_role = "session"

    authenticated = Depends(require_auth)

    @app.exception_handler(ApiError)
    async def api_error_handler(request: Request, exc: ApiError):
        response = _error_response(exc.status_code, exc.code, exc.message)
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, exc: RequestValidationError):
        issues = [
            {
                "location": [str(item) for item in error.get("loc", ())],
                "message": error.get("msg", "输入无效"),
                "type": error.get("type", "validation_error"),
            }
            for error in exc.errors()
        ]
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": "请求参数无效",
                    "issues": issues,
                }
            },
        )

    @app.exception_handler(ControlConflict)
    async def control_conflict_handler(request: Request, exc: ControlConflict):
        return _error_response(
            status.HTTP_409_CONFLICT,
            exc.code,
            str(exc),
            details=getattr(exc, "details", None),
        )

    async def operator_error_handler(request: Request, exc: Any):
        if exc.code in {
            "RUN_NOT_FOUND",
            "SESSION_NOT_FOUND",
            "TASK_NOT_FOUND",
            "KNOWLEDGE_SOURCE_NOT_FOUND",
        }:
            status_code = status.HTTP_404_NOT_FOUND
        elif exc.code in {
            "SCOPE_DENIED",
            "TOOL_NOT_ALLOWED",
            "KNOWLEDGE_SCOPE_DENIED",
        }:
            status_code = status.HTTP_403_FORBIDDEN
        elif exc.code in {
            "LOCAL_ASSISTANT_OFFLINE",
            "LOCAL_PROTOCOL_VERSION_INCOMPATIBLE",
        }:
            status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        else:
            status_code = status.HTTP_409_CONFLICT
        return _error_response(
            status_code,
            exc.code,
            exc.message,
            retryable=exc.retryable,
            details=exc.details,
        )

    @app.exception_handler(MigrationIsolationError)
    async def migration_isolation_error_handler(request: Request, exc: MigrationIsolationError):
        return _error_response(status.HTTP_409_CONFLICT, exc.code, str(exc))

    @app.exception_handler(ModelSettingsRevisionConflict)
    async def model_settings_revision_handler(
        request: Request,
        exc: ModelSettingsRevisionConflict,
    ):
        return _error_response(
            status.HTTP_409_CONFLICT,
            "MODEL_SETTINGS_REVISION_CONFLICT",
            str(exc),
        )

    @app.exception_handler(ControlUnavailable)
    async def control_unavailable_handler(request: Request, exc: ControlUnavailable):
        return _error_response(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            exc.code,
            str(exc),
        )

    @app.exception_handler(AssetError)
    async def asset_error_handler(request: Request, exc: AssetError):
        return _error_response(exc.status_code, exc.code, '素材或归档暂时不可读取')

    @app.exception_handler(ModelGatewayError)
    async def model_gateway_error_handler(request: Request, exc: ModelGatewayError):
        status_code = _model_gateway_http_status(exc.code, exc.retryable)
        return _error_response(
            status_code,
            exc.code,
            _model_gateway_public_message(status_code),
            retryable=exc.retryable,
        )

    @app.exception_handler(KeyError)
    async def not_found_handler(request: Request, exc: KeyError):
        message = exc.args[0] if exc.args else "资源不存在"
        return _error_response(
            status.HTTP_404_NOT_FOUND,
            "NOT_FOUND",
            str(message),
        )

    @app.exception_handler(GeoSourceKeyMigrationRequired)
    async def geo_source_key_migration_handler(
        request: Request,
        exc: GeoSourceKeyMigrationRequired,
    ):
        return _error_response(
            status.HTTP_409_CONFLICT,
            exc.code,
            str(exc),
        )

    @app.exception_handler(ControlValidationError)
    async def control_validation_handler(
        request: Request, exc: ControlValidationError
    ):
        return _error_response(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            exc.code,
            str(exc),
        )

    from .geo_source_feedback import GeoSourceFeedbackError
    @app.exception_handler(GeoSourceFeedbackError)
    async def source_feedback_error_handler(request: Request, exc: GeoSourceFeedbackError):
        return JSONResponse(status_code=400, content={'error': {'code': exc.code, 'message': str(exc)}})

    @app.exception_handler(ValueError)
    async def value_error_handler(request: Request, exc: ValueError):
        return _error_response(
            status.HTTP_409_CONFLICT,
            "REQUEST_CONFLICT",
            str(exc),
        )

    @app.exception_handler(Exception)
    async def unexpected_error_handler(request: Request, exc: Exception):
        return _error_response(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "INTERNAL_ERROR",
            "服务内部错误",
        )

    @app.get("/health")
    def health() -> dict[str, str]:
        return {
            "status": "ok",
            "service_id": "tax-control",
            "version": CONTROL_API_VERSION,
        }

    @app.get("/api/services", dependencies=[authenticated])
    def get_service_registry() -> dict[str, Any]:
        return selected_service_registry.snapshot()

    @app.get("/api/operator/capabilities", dependencies=[authenticated])
    def operator_capabilities() -> dict[str, Any]:
        if workflow_variant == "community":
            return {"enabled": False, "protocol_version": 0, "tools": []}
        from tax_agents.operator_contract import OPERATOR_PROTOCOL_VERSION, TOOL_SPECS

        enabled = operator_service is not None
        return {
            "enabled": enabled,
            "protocol_version": OPERATOR_PROTOCOL_VERSION,
            "tools": (
                [spec.to_dict() for spec in TOOL_SPECS.values()] if enabled else []
            ),
        }

    @app.get("/api/deployment", dependencies=[authenticated])
    def get_deployment_mode() -> dict[str, Any]:
        mode = deployment_gate.mode if deployment_gate is not None else "active"
        return {"mode": mode, "writable": mode == "active"}

    @app.get("/api/dashboard/system-metrics", dependencies=[authenticated])
    def get_system_metrics() -> dict[str, Any]:
        """Aggregate local content and GEO workspace metrics."""
        import json
        from typing import Any

        # 1. 数据系统指标（全网内容与互动）
        data_metrics = {
            "status": "active",
            "total_reads": 0,
            "total_interactions": 0,
            "total_content": 0,
            "active_platforms": 0,
            "total_tasks": 0,
            "completed_tasks": 0,
            "total_artifacts": 0,
        }
        try:
            # 从已挂载的 analytics 数据路由或底层 datastore 获取
            vis_raw = None
            if workflow_variant != "community":
                from tax_agents.analytics.data_router import router as analytics_router

                vis_raw = analytics_router.execute("analyze", "visuals", {"days": 7})
            if isinstance(vis_raw, dict) and "summary" in vis_raw:
                summary = vis_raw["summary"]
                data_metrics["total_reads"] = summary.get("total_reads", 0)
                data_metrics["total_interactions"] = summary.get("total_interactions", 0)
                data_metrics["total_content"] = summary.get("total_content", 0)
                data_metrics["active_platforms"] = summary.get("active_platforms", 0)
        except Exception:
            pass
        try:
            tasks_view = service.list_tasks()
            data_metrics["total_tasks"] = len(tasks_view)
            data_metrics["completed_tasks"] = sum(
                1 for t in tasks_view if t.get("status") in {"ready", "completed", "approved"}
            )
            store = getattr(service, "_store", getattr(service, "store", None))
            if store is not None and hasattr(store, "_connection"):
                with store._lock:
                    row_art = store._connection.execute("SELECT count(*) FROM artifacts").fetchone()
                    if row_art:
                        data_metrics["total_artifacts"] = row_art[0]
        except Exception:
            pass

        # 2. GEO 诊断系统指标
        geo_metrics = {
            "status": "configured" if geo_gateway is not None else "standby",
            "projects_count": 0,
            "keywords_tracked": 0,
            "ai_models_monitored": 0,
            "brand_recommendation_rate": 0.0,
            "baselines_count": 0,
        }
        if geo_gateway is not None:
            try:
                projects_res = geo_gateway.forward("GET", "projects")
                if isinstance(projects_res, dict):
                    # geo_gateway returns dict with status, body (JSON string or dict)
                    p_body = projects_res.get("body")
                    if isinstance(p_body, str):
                        projects_data = json.loads(p_body)
                    else:
                        projects_data = p_body
                    if isinstance(projects_data, list):
                        geo_metrics["projects_count"] = len(projects_data)
            except Exception:
                pass

        # 检查企业基线库
        try:
            store = getattr(service, "_store", getattr(service, "store", None))
            if store is not None and hasattr(store, "_connection"):
                with store._lock:
                    row = store._connection.execute(
                        "SELECT count(*) FROM enterprise_geo_baselines"
                    ).fetchone()
                    if row:
                        geo_metrics["baselines_count"] = row[0]
        except Exception:
            pass

        return {
            "contract_version": "dashboard.system_metrics.v1",
            "data_system": data_metrics,
            "geo_system": geo_metrics,
        }

    @app.get("/api/session", include_in_schema=False)
    def create_local_session(
        request: Request,
        x_api_token: Annotated[str | None, Header(alias="X-API-Token")] = None,
    ) -> Response:
        # Use the transport peer, never Host/Origin or a forwarded address as
        # proof of local access. The server entrypoint disables proxy_headers.
        try:
            peer_is_loopback = bool(
                request.client and ip_address(request.client.host).is_loopback
            )
        except ValueError:
            peer_is_loopback = False
        has_forwarding_headers = any(
            name in {"forwarded", "x-real-ip"} or name.startswith("x-forwarded-")
            for name in request.headers
        )
        direct_local = peer_is_loopback and not has_forwarding_headers
        if x_api_token is not None:
            # Scoped MCP tokens and existing cookies cannot mint a full session.
            authorized = hmac.compare_digest(
                x_api_token.encode("utf-8"), api_token.encode("utf-8")
            )
        else:
            authorized = (
                gateway_auth is not None and gateway_auth.authorize(request) is not None
            ) or (session_bootstrap_mode == "local" and direct_local)
        if not authorized:
            raise ApiError(
                status.HTTP_401_UNAUTHORIZED,
                "SESSION_BOOTSTRAP_AUTH_REQUIRED",
                "会话初始化需要可信登录或完整 API 凭据",
            )
        response = Response(status_code=status.HTTP_204_NO_CONTENT)
        response.set_cookie(
            "tax_agents_session",
            selected_session_token,
            httponly=True,
            samesite="strict",
            secure=(
                session_bootstrap_mode == "authenticated"
                or not direct_local
                or request.url.scheme == "https"
            ),
            path="/",
        )
        return response

    @app.get("/api/workflow", dependencies=[authenticated])
    def get_workflow() -> dict[str, Any]:
        return service.get_workflow_view()

    @app.get("/api/agents", dependencies=[authenticated])
    def list_agents() -> dict[str, Any]:
        items = service.list_agents()
        return {"items": items, "count": len(items)}

    @app.get("/api/settings/models", dependencies=[authenticated])
    def get_model_settings() -> dict[str, Any]:
        return service.get_model_settings()

    @app.put("/api/settings/models", dependencies=[authenticated])
    def update_model_settings(
        payload: ModelSettingsUpdateRequest,
    ) -> dict[str, Any]:
        try:
            return service.update_model_settings(
                expected_revision=payload.expected_revision,
                profiles=[profile.model_dump() for profile in payload.profiles],
                assignments=payload.assignments.model_dump(),
            )
        except (ModelSettingsRevisionConflict, ControlConflict):
            raise
        except ValueError as exc:
            raise ApiError(
                status.HTTP_400_BAD_REQUEST,
                "MODEL_SETTINGS_INVALID",
                str(exc),
            ) from exc

    @app.post(
        "/api/settings/models/{profile_id}/test",
        dependencies=[authenticated],
    )
    def test_model_profile(
        profile_id: str,
        payload: ModelProfileTestRequest,
    ) -> dict[str, Any]:
        try:
            return service.test_model_profile(
                profile_id,
                expected_revision=payload.expected_revision,
                override_base_url=payload.override_base_url,
                override_model=payload.override_model,
            )
        except ModelSettingsRevisionConflict:
            raise
        except ValueError as exc:
            raise ApiError(
                status.HTTP_400_BAD_REQUEST,
                "MODEL_SETTINGS_INVALID",
                str(exc),
            ) from exc

    @app.post(
        "/api/tasks",
        status_code=HTTPStatus.CREATED,
        dependencies=[authenticated],
    )
    def create_task(payload: CreateTaskRequest) -> dict[str, Any]:
        values=payload.model_dump()
        values["profile_id"] = values.get("profile_id") or "general"
        if workflow_variant == "community":
            values["workflow_mode"] = "community"
            values["skip_gates"] = []
        feedback=(values.get('initial_inputs') or {}).get('geo_feedback')
        if isinstance(feedback,dict) and feedback.get('source_type')=='industry_baseline':
            if 'profile_id' not in payload.model_fields_set:
                raise ApiError(422,'BASELINE_PROFILE_REQUIRED','行业基线采用必须明确选择业务画像')
            try:
                return create_baseline_task(service,geo_gateway,values)
            except FeedbackError as exc:
                raise ApiError(exc.http_status,exc.code,str(exc)) from exc
        return service.create_task(**values)

    @app.post(
        "/api/tasks/{task_id}/create-from-topic",
        status_code=HTTPStatus.CREATED,
        dependencies=[authenticated],
    )
    def create_task_from_topic(
        task_id: str, payload: TopicChildRequest
    ) -> dict[str, Any]:
        view=service.create_task_from_topic(
            task_id,
            **payload.model_dump(),
        )
        return link_baseline_child(service,geo_gateway,view)

    @app.post(
        "/api/sandbox/tasks",
        status_code=HTTPStatus.CREATED,
        dependencies=[authenticated],
    )
    def create_sandbox_task(payload: SandboxTaskRequest) -> dict[str, Any]:
        if workflow_variant == "community":
            raise ApiError(
                status.HTTP_409_CONFLICT,
                "COMMUNITY_SANDBOX_UNAVAILABLE",
                "社区基础运行不提供可绕过人工门禁的 sandbox 任务",
            )
        values = payload.model_dump()
        values["rule_override"] = payload.rule_override.model_dump()
        try:
            return service.create_sandbox_task(**values)
        except ValueError as exc:
            if payload.model_profile_id is None:
                raise
            raise ApiError(
                status.HTTP_400_BAD_REQUEST,
                "MODEL_SETTINGS_INVALID",
                str(exc),
            ) from exc

    @app.post(
        "/api/geo/submit",
        status_code=HTTPStatus.CREATED,
        dependencies=[authenticated],
    )
    def geo_submit(payload: GeoSubmitRequest) -> dict[str, Any]:
        return service.geo_submit(
            profile_id=payload.profile_id,
            materials_reviewed=payload.materials_reviewed,
            title=payload.title,
            target_platforms=payload.target_platforms,
            approved_draft=payload.approved_draft,
            approved_topic=payload.approved_topic,
            approved_fact_pack=payload.approved_fact_pack,
            source_project_id=payload.source_project_id,
            source_record_id=payload.source_record_id,
            revision=payload.revision,
            submit_hash=payload.submit_hash,
        )

    @app.post(
        "/api/tasks/import-ready",
        status_code=HTTPStatus.CREATED,
        dependencies=[authenticated],
    )
    def import_ready_task(payload: LocalImportCreateRequest) -> dict[str, Any]:
        if workflow_variant == "community":
            raise ApiError(
                status.HTTP_409_CONFLICT,
                "COMMUNITY_LOCAL_IMPORT_UNAVAILABLE",
                "社区基础运行不提供跳过内容流程的本地成品导入",
            )
        result = service.create_local_import_task(
            title=payload.title,
            target_platforms=payload.target_platforms,
            platform_versions={
                platform: copy.model_dump()
                for platform, copy in payload.platform_versions.items()
            },
            profile_id=payload.profile_id,
            primary_keyword=payload.primary_keyword,
            search_keywords=payload.search_keywords,
            geo_questions=payload.geo_questions,
            facts=[fact.model_dump() for fact in payload.facts],
            external_published_works=[
                item.model_dump() for item in payload.external_published_works
            ],
            auto_approve_prefill=payload.auto_approve_prefill,
            finalize=payload.finalize,
            set_current=payload.set_current,
            execution_group=payload.execution_group,
        )
        geo_binding: dict[str, Any] | None = None
        if payload.geo_project_id is not None:
            task_id = str(result.get("task_id") or result.get("view", {}).get("task", {}).get("task_id") or "")
            if task_id and geo_sync_outbox is not None and geo_gateway is not None:
                try:
                    geo_binding = bind_task_to_geo(
                        task_id, GeoBindingRequest(project_id=payload.geo_project_id)
                    )
                except ApiError as exc:
                    warnings = list(result.get("warnings") or [])
                    warnings.append(
                        {
                            "code": "GEO_BINDING_DEFERRED",
                            "platform": "geo",
                            "field": "geo_project_id",
                            "severity": "warning",
                            "message": f"任务已创建，但 GEO 项目预绑定暂未完成（{exc.code}）：{exc.message}",
                        }
                    )
                    result["warnings"] = warnings
            elif task_id and geo_sync_outbox is not None:
                try:
                    geo_sync_outbox.reserve_task_binding(task_id, payload.geo_project_id)
                    geo_binding = {"task_id": task_id, "project_id": payload.geo_project_id, "status": "reserved"}
                except ValueError:
                    pass
        if geo_binding is not None:
            result["geo_binding"] = geo_binding
        return result

    @app.put(
        "/api/tasks/{task_id}/import-media/{platform}/{kind}",
        dependencies=[authenticated],
    )
    async def upload_local_import_media(
        task_id: str,
        platform: str,
        kind: str,
        request: Request,
        also_platforms: str = "",
    ) -> dict[str, Any]:
        if workflow_variant == "community":
            raise ApiError(
                status.HTTP_409_CONFLICT,
                "COMMUNITY_LOCAL_IMPORT_UNAVAILABLE",
                "社区基础运行不提供本地成品媒体导入",
            )
        import tempfile
        from urllib.parse import unquote
        from tax_agents.local_import import (
            LOCAL_IMPORT_MAX_IMAGE_BYTES,
            LOCAL_IMPORT_MAX_VIDEO_BYTES,
        )

        extra_platforms = [
            part.strip() for part in also_platforms.split(",") if part.strip()
        ]
        filename = unquote(request.headers.get("x-filename", ""))
        if kind == "video":
            max_bytes = LOCAL_IMPORT_MAX_VIDEO_BYTES
            written = 0
            tmp_path: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    prefix="local-import-video-", suffix=".tmp", delete=False
                ) as tmp_file:
                    tmp_path = Path(tmp_file.name)
                    async for chunk in request.stream():
                        written += len(chunk)
                        if written > max_bytes:
                            raise ApiError(
                                status.HTTP_413_CONTENT_TOO_LARGE,
                                "REQUEST_TOO_LARGE",
                                f"单个视频不能超过 {max_bytes // (1024 * 1024)} MB",
                            )
                        tmp_file.write(chunk)
                return service.save_local_import_media(
                    task_id,
                    platform=platform,
                    kind=kind,
                    source_path=tmp_path,
                    original_filename=filename,
                    also_platforms=extra_platforms,
                )
            finally:
                if tmp_path is not None and tmp_path.exists():
                    tmp_path.unlink(missing_ok=True)

        buf = bytearray()
        async for chunk in request.stream():
            if len(buf) + len(chunk) > LOCAL_IMPORT_MAX_IMAGE_BYTES:
                raise ApiError(
                    status.HTTP_413_CONTENT_TOO_LARGE,
                    "REQUEST_TOO_LARGE",
                    f"单张封面图不能超过 {LOCAL_IMPORT_MAX_IMAGE_BYTES // (1024 * 1024)} MB",
                )
            buf.extend(chunk)
        return service.save_local_import_media(
            task_id,
            platform=platform,
            kind=kind,
            data=bytes(buf),
            original_filename=filename,
            also_platforms=extra_platforms,
        )

    @app.post(
        "/api/tasks/{task_id}/import-finalize",
        dependencies=[authenticated],
    )
    def finalize_local_import(
        task_id: str,
        payload: LocalImportFinalizeRequest | None = None,
    ) -> dict[str, Any]:
        if workflow_variant == "community":
            raise ApiError(
                status.HTTP_409_CONFLICT,
                "COMMUNITY_LOCAL_IMPORT_UNAVAILABLE",
                "社区基础运行不提供本地成品导入",
            )
        auto_approve = payload.auto_approve_prefill if payload is not None else None
        return service.finalize_local_import_task(
            task_id,
            auto_approve_prefill=auto_approve,
        )

    @app.post(
        "/api/tasks/{task_id}/external-published-works",
        dependencies=[authenticated],
    )
    def record_external_published_works(
        task_id: str,
        payload: ExternalPublishedWorksRequest,
    ) -> dict[str, Any]:
        if workflow_variant == "community":
            raise ControlConflict(
                "社区基础运行通过人工发布门禁登记作品",
                code="COMMUNITY_EXTERNAL_PUBLICATION_IMPORT_DISABLED",
            )
        result = service.record_external_published_works(
            task_id,
            works=[item.model_dump() for item in payload.works],
        )
        task_status = str(result.get("view", {}).get("task", {}).get("status") or "")
        if (
            payload.sync_geo_if_completed
            and task_status == "completed"
            and geo_sync_outbox is not None
        ):
            _task_executor.submit(
                _sync_geo_once,
                task_id,
                get_view=service.get_task_view,
                outbox=geo_sync_outbox,
                dispatcher=geo_sync_dispatcher,
                ensure_binding=(
                    None
                    if geo_auto_sync_project_id is None
                    else lambda tid: bind_task_to_geo(
                        tid, GeoBindingRequest(project_id=geo_auto_sync_project_id)
                    )
                ),
            )
            result["geo_sync_triggered"] = True
        return result

    @app.get("/api/tasks", dependencies=[authenticated])
    def list_tasks(
        task_status: Annotated[str | None, Query(alias="status")] = None,
        source: Annotated[str | None, Query()] = "content",
    ) -> dict[str, Any]:
        effective_source = source if source else None
        items = service.list_tasks(task_status, source=effective_source)
        return {"items": items, "count": len(items)}

    @app.get("/api/tasks/current", dependencies=[authenticated])
    def get_current_task() -> dict[str, Any]:
        return service.get_current_task_view()

    @app.post("/api/tasks/current/clear", dependencies=[authenticated])
    def clear_current_task(payload: ClearCurrentTaskRequest) -> dict[str, Any]:
        return service.clear_current_task(payload.task_id)

    @app.get("/api/tasks/history", dependencies=[authenticated])
    def list_history_tasks(
        source: Annotated[str | None, Query()] = "content",
    ) -> dict[str, Any]:
        effective_source = source if source else None
        items = service.list_history_tasks(source=effective_source)
        return {"items": items, "count": len(items)}

    @app.post(
        "/api/tasks/{task_id}/make-current",
        dependencies=[authenticated],
    )
    def make_task_current(task_id: str) -> dict[str, Any]:
        return service.set_current_task(task_id)

    @app.delete("/api/tasks/{task_id}", dependencies=[authenticated])
    def delete_task(task_id: str) -> dict[str, Any]:
        return service.delete_tasks([task_id])

    @app.post("/api/tasks/delete-batch", dependencies=[authenticated])
    def delete_tasks_batch(body: TaskBatchDeleteRequest) -> dict[str, Any]:
        return service.delete_tasks(body.task_ids)

    def _dispatch_queue() -> Any:
        """取云端出站队列；本地单机模式没有队列，必须显式拒绝而不是假装为空。"""
        queue = getattr(service, "dispatch_queue", None)
        if queue is None:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "OUTBOUND_QUEUE_UNAVAILABLE",
                    "message": "当前进程没有出站派发队列（本地单机模式）",
                },
            )
        return queue

    # 2026-09-17 审计：队列里攒了 9 条 in_doubt（最早 09-10），worker 明确"永不重派"，
    # `deploy/cloud/FREEZE_RECEIPT.md:56` 又把它列为数据冻结阻断项 —— 但全仓没有任何
    # 看得见/处置得了它的接口，人只能直接读容器里的 dispatch.db。这两个端点补上这件事。
    @app.get("/api/outbound/dispatches", dependencies=[authenticated])
    def list_outbound_dispatches(
        dispatch_status: Annotated[str, Query(alias="status")] = "in_doubt",
        limit: Annotated[int, Query(ge=1, le=1000)] = 200,
    ) -> dict[str, Any]:
        statuses = [part for part in dispatch_status.split(",") if part.strip()]
        try:
            items = _dispatch_queue().list_by_status(statuses, limit=limit)
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": "INVALID_DISPATCH_QUERY", "message": str(exc)},
            ) from exc
        return {"items": items, "count": len(items)}

    @app.post(
        "/api/outbound/dispatches/{dispatch_id}/resolve-in-doubt",
        dependencies=[authenticated],
    )
    def resolve_outbound_in_doubt(
        dispatch_id: str, body: ResolveInDoubtRequest
    ) -> dict[str, Any]:
        try:
            return _dispatch_queue().resolve_in_doubt(
                dispatch_id=dispatch_id, actor=body.actor, reason=body.reason
            )
        except KeyError as exc:
            raise HTTPException(
                status_code=404,
                detail={"code": "DISPATCH_NOT_FOUND", "message": dispatch_id},
            ) from exc
        except ValueError as exc:
            # 状态不是 in_doubt（含已处置过）时拒绝：这是冲突，不是参数错误。
            raise HTTPException(
                status_code=409,
                detail={"code": "DISPATCH_NOT_IN_DOUBT", "message": str(exc)},
            ) from exc

    @app.get("/api/tasks/{task_id}/timing", dependencies=[authenticated])
    def get_task_timing(task_id: str) -> dict[str, Any]:
        return service.get_task_timing(task_id)

    @app.get("/api/tasks/{task_id}/timing.csv", dependencies=[authenticated])
    def export_task_timing(task_id: str) -> Response:
        from tax_agents.task_timing import timing_csv

        report = service.get_task_timing(task_id)
        return Response(
            content=timing_csv(report).encode("utf-8"),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="task-timing.csv"'},
        )

    @app.get("/api/tasks/{task_id}", dependencies=[authenticated])
    def get_task(task_id: str) -> dict[str, Any]:
        return service.get_task_view(task_id)

    @app.get(
        "/api/tasks/{task_id}/topic-candidate-evidence",
        dependencies=[authenticated],
    )
    def get_topic_candidate_evidence(task_id: str) -> dict[str, Any]:
        return service.get_topic_candidate_evidence(task_id)

    @app.get(
        "/api/tasks/{task_id}/activity/tool-operations",
        dependencies=[authenticated],
    )
    def get_task_tool_operation_summaries(
        task_id: str,
        limit: Annotated[
            int, Query(ge=1, le=TOOL_OPERATION_SUMMARY_MAX_LIMIT)
        ] = TOOL_OPERATION_SUMMARY_MAX_LIMIT,
    ) -> dict[str, Any]:
        return service.get_tool_operation_summaries(task_id, limit=limit)

    @app.get(
        "/api/tasks/{task_id}/artifacts/{artifact_type}/history",
        dependencies=[authenticated],
    )
    def get_task_artifact_history(
        task_id: str,
        artifact_type: str,
        platform: Annotated[str, Query(min_length=1, max_length=100)],
        limit: Annotated[int, Query(ge=1, le=50)] = 20,
        base_version: Annotated[
            int | None, Query(ge=1, le=MAX_ARTIFACT_VERSION)
        ] = None,
        target_version: Annotated[
            int | None, Query(ge=1, le=MAX_ARTIFACT_VERSION)
        ] = None,
    ) -> dict[str, Any]:
        return service.get_artifact_history(
            task_id,
            artifact_type,
            platform=platform,
            limit=limit,
            base_version=base_version,
            target_version=target_version,
        )

    @app.get("/api/tasks/{task_id}/geo-export", dependencies=[authenticated])
    def get_task_geo_export(task_id: str) -> dict[str, Any]:
        return build_geo_export(service.get_task_view(task_id))

    def require_geo_sync_outbox() -> GeoSyncOutbox:
        if geo_sync_outbox is None:
            raise ApiError(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "GEO_SYNC_NOT_CONFIGURED",
                "GEO 数据回流尚未配置",
            )
        return geo_sync_outbox

    @app.put(
        "/api/tasks/{task_id}/geo-binding",
        dependencies=[authenticated],
    )
    def bind_task_to_geo(task_id: str, body: GeoBindingRequest) -> dict[str, Any]:
        outbox = require_geo_sync_outbox()
        service.get_task_view(task_id)
        existing_binding = outbox.get_binding(task_id)
        if (
            existing_binding is not None
            and existing_binding["project_id"] != body.project_id
        ):
            raise ApiError(
                status.HTTP_409_CONFLICT,
                "GEO_BINDING_CONFLICT",
                "Content task is already bound to another GEO project",
            )
        if geo_gateway is None:
            raise ApiError(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "GEO_NOT_CONFIGURED",
                "GEO 内部连接尚未配置",
            )
        try:
            outbox.reserve_task_binding(task_id, body.project_id)
        except ValueError as exc:
            raise ApiError(
                status.HTTP_409_CONFLICT,
                "GEO_BINDING_CONFLICT",
                str(exc),
            ) from exc
        try:
            upstream = geo_gateway.forward(
                "PUT",
                (
                    f"projects/{body.project_id}/integrations/"
                    f"content/bindings/{task_id}"
                ),
                body=json.dumps(
                    {"source_system": "content-workbench"},
                    separators=(",", ":"),
                ).encode("utf-8"),
                content_type="application/json",
            )
        except GeoGatewayError as exc:
            raise ApiError(exc.http_status, exc.code, str(exc)) from exc
        if upstream.status_code not in {200, 201}:
            if 400 <= upstream.status_code < 500:
                outbox.cancel_pending_binding(task_id, body.project_id)
            response_status = (
                upstream.status_code
                if 400 <= upstream.status_code < 500
                else status.HTTP_502_BAD_GATEWAY
            )
            raise ApiError(
                response_status,
                "GEO_BINDING_REJECTED",
                "GEO 项目拒绝任务绑定",
            )
        try:
            remote_binding = json.loads(upstream.body)
        except (UnicodeDecodeError, json.JSONDecodeError):
            remote_binding = None
        if (
            not isinstance(remote_binding, dict)
            or remote_binding.get("source_system") != "content-workbench"
            or remote_binding.get("source_task_id") != task_id
            or remote_binding.get("project_id") != body.project_id
            or remote_binding.get("status") != "active"
        ):
            raise ApiError(
                status.HTTP_502_BAD_GATEWAY,
                "GEO_BINDING_RESPONSE_INVALID",
                "GEO 项目返回的任务绑定身份不一致",
            )
        binding = outbox.confirm_task_binding(task_id, body.project_id)
        return {
            "binding": binding,
            "geo_status_code": upstream.status_code,
        }

    @app.get(
        "/api/tasks/{task_id}/geo-sync",
        dependencies=[authenticated],
    )
    def get_task_geo_sync(task_id: str) -> dict[str, Any]:
        outbox = require_geo_sync_outbox()
        service.get_task_view(task_id)
        binding = outbox.get_binding(task_id)
        remote: dict[str, Any]
        if binding is None:
            remote = {"status": "not_bound", "binding": None, "inbox": []}
        elif binding["status"] != "active":
            remote = {
                "status": "pending_remote",
                "binding": None,
                "inbox": [],
            }
        elif geo_gateway is None:
            remote = {
                "status": "unavailable",
                "binding": None,
                "inbox": [],
                "error_code": "GEO_NOT_CONFIGURED",
            }
        else:
            project_id = int(binding["project_id"])
            try:
                bindings_response = geo_gateway.forward(
                    "GET",
                    f"projects/{project_id}/integrations/content/bindings",
                )
                inbox_response = geo_gateway.forward(
                    "GET",
                    f"projects/{project_id}/integrations/content/inbox",
                )
                if (
                    bindings_response.status_code != 200
                    or inbox_response.status_code != 200
                ):
                    raise GeoGatewayError(
                        "GEO 远端审计状态不可用",
                        code="GEO_RECONCILE_HTTP_ERROR",
                        http_status=status.HTTP_502_BAD_GATEWAY,
                    )
                remote_bindings = json.loads(bindings_response.body)
                remote_inbox = json.loads(inbox_response.body)
                if not isinstance(remote_bindings, list) or not isinstance(
                    remote_inbox, list
                ):
                    raise ValueError("GEO 远端审计响应格式无效")
                matching_bindings = [
                    item
                    for item in remote_bindings
                    if isinstance(item, dict)
                    and item.get("source_system") == "content-workbench"
                    and item.get("source_task_id") == task_id
                    and item.get("project_id") == project_id
                ]
                matching_inbox = [
                    item
                    for item in remote_inbox
                    if isinstance(item, dict)
                    and item.get("source_task_id") == task_id
                ]
                selected_remote_binding = (
                    matching_bindings[0] if matching_bindings else None
                )
                remote = {
                    "status": (
                        "confirmed"
                        if selected_remote_binding is not None
                        and selected_remote_binding.get("status") == "active"
                        else "mismatch"
                    ),
                    "binding": selected_remote_binding,
                    "inbox": matching_inbox,
                }
            except (GeoGatewayError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                remote = {
                    "status": "unavailable",
                    "binding": None,
                    "inbox": [],
                    "error_code": (
                        exc.code
                        if isinstance(exc, GeoGatewayError)
                        else "GEO_RECONCILE_RESPONSE_INVALID"
                    ),
                }
        return {
            "binding": binding,
            "events": outbox.list_events(task_id=task_id),
            "remote": remote,
        }

    @app.post(
        "/api/tasks/{task_id}/geo-sync/enqueue",
        dependencies=[authenticated],
        status_code=status.HTTP_201_CREATED,
    )
    def enqueue_task_geo_sync(
        task_id: str,
        body: GeoSyncEnqueueRequest,
    ) -> dict[str, Any]:
        outbox = require_geo_sync_outbox()
        return outbox.enqueue_task_view(
            service.get_task_view(task_id),
            source_execution_mode=body.source_execution_mode,
        )

    @app.post("/api/geo-sync/dispatch", dependencies=[authenticated])
    def dispatch_geo_sync(body: GeoSyncDispatchRequest) -> dict[str, Any]:
        require_geo_sync_outbox()
        if geo_sync_dispatcher is None:
            raise ApiError(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "GEO_SYNC_DISPATCH_NOT_CONFIGURED",
                "GEO 数据回流发送器尚未配置",
            )
        items = geo_sync_dispatcher.dispatch_pending(limit=body.limit)
        return {"items": items, "count": len(items)}

    @app.post(
        "/api/geo-sync/{message_id}/dispatch",
        dependencies=[authenticated],
    )
    def dispatch_geo_sync_message(message_id: str) -> dict[str, Any]:
        require_geo_sync_outbox()
        if geo_sync_dispatcher is None:
            raise ApiError(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "GEO_SYNC_DISPATCH_NOT_CONFIGURED",
                "GEO 数据回流发送器尚未配置",
            )
        return geo_sync_dispatcher.dispatch_message(message_id)

    @app.post(
        "/api/geo-sync/{message_id}/requeue",
        dependencies=[authenticated],
    )
    def requeue_geo_sync(message_id: str) -> dict[str, Any]:
        return require_geo_sync_outbox().requeue_in_doubt(message_id)

    @app.api_route(
        "/api/geo/{geo_path:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        dependencies=[authenticated],
        include_in_schema=False,
    )
    async def forward_geo_request(geo_path: str, request: Request) -> Response:
        normalized_geo_path = f"/{geo_path.strip('/')}"
        if "/integrations/content/" in normalized_geo_path:
            raise ApiError(
                status.HTTP_404_NOT_FOUND,
                "GEO_SYNC_ROUTE_REQUIRES_CONTROL_API",
                "Content import is only available through the task binding and outbox API",
            )
        if workflow_variant == "community" and not community_geo_route_allowed(request.method, geo_path):
            raise HTTPException(404, "NOT_FOUND")
        if geo_gateway is None:
            raise ApiError(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "GEO_NOT_CONFIGURED",
                "GEO 内部连接尚未配置",
            )
        request_body = await request.body()
        if getattr(request.state, "auth_role", None) == "mcp":
            _enforce_mcp_geo_body_scope(
                request.method,
                normalized_geo_path,
                request_body,
            )
        try:
            upstream = await asyncio.to_thread(
                geo_gateway.forward,
                request.method,
                geo_path,
                query_items=tuple(request.query_params.multi_items()),
                body=request_body,
                content_type=request.headers.get("content-type"),
            )
        except GeoGatewayError as exc:
            raise ApiError(exc.http_status, exc.code, str(exc)) from exc
        return Response(
            content=upstream.body,
            status_code=upstream.status_code,
            headers=upstream.headers,
        )

    @app.get("/api/tasks/{task_id}/supervision", dependencies=[authenticated])
    def get_task_supervision(task_id: str) -> dict[str, Any]:
        return service.get_supervision_view(task_id)

    @app.get("/api/artifacts/{artifact_id}", dependencies=[authenticated])
    def get_artifact(artifact_id: str) -> dict[str, Any]:
        return service.get_artifact(artifact_id)

    @app.get(
        "/api/tasks/{task_id}/assets/{asset_id}/preview",
        dependencies=[authenticated],
    )
    def preview_media_asset(task_id: str, asset_id: str) -> FileResponse:
        path, media_type = service.get_media_asset_preview(task_id, asset_id)
        return FileResponse(
            path,
            media_type=media_type,
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )

    def run_and_sync_geo(
        runner: Callable[..., dict[str, Any]],
        task_id: str,
        max_steps: int,
    ) -> dict[str, Any]:
        """推进任务；跑到 completed（数据回流已写完）就把它推给 GEO。

        GEO 投递要走 preview + import 两次 HTTP，不能卡住这次 run 的响应
        （前端自动推进是一步一个 run），所以扔回线程池异步跑。
        """

        result = runner(task_id, max_steps=max_steps)
        task = result.get("view", {}).get("task", {}) if isinstance(result, dict) else {}
        if task.get("status") == "completed" and geo_sync_outbox is not None:
            _task_executor.submit(
                _sync_geo_once,
                task_id,
                get_view=service.get_task_view,
                outbox=geo_sync_outbox,
                dispatcher=geo_sync_dispatcher,
                ensure_binding=(
                    None
                    if geo_auto_sync_project_id is None
                    else lambda tid: bind_task_to_geo(
                        tid, GeoBindingRequest(project_id=geo_auto_sync_project_id)
                    )
                ),
            )
        return result

    @app.post("/api/tasks/{task_id}/run", dependencies=[authenticated])
    async def run_task(task_id: str, payload: RunRequest) -> dict[str, Any]:
        # 提交线程池之前先原子登记执行占位：只探测执行锁会留下"探测通过、
        # 工作线程尚未取锁"的窗口（线程池排队时两次请求会都通过探测，导致
        # 同一任务被串行推进两次）。重复点击/超时重试必须拿到"仍在执行"的
        # 真实回执，由调用方继续观察，绝不叠加第二次执行。
        service.ensure_task_write_allowed(task_id)
        if not service.claim_run_slot(task_id):
            return service.duplicate_run_response(task_id)

        def run_pending() -> dict[str, Any]:
            """超窗回执：如实写 running，页面据此转入只读观察，不重发动作。"""
            view = service.get_task_view(task_id)
            return {
                "run": {
                    "status": "running",
                    "stage_id": view["task"]["current_stage"],
                    "await_window_exceeded": True,
                },
                "view": view,
            }

        return await _await_pooled(
            _task_executor,
            run_and_sync_geo,
            service.run_task,
            task_id,
            payload.max_steps,
            on_done=lambda: service.release_run_slot(task_id),
            wait_seconds=RUN_REQUEST_WAIT_SECONDS,
            on_pending=run_pending,
        )

    @app.get("/api/tasks/{task_id}/media-recovery/plan", dependencies=[authenticated])
    async def media_recovery_plan(task_id: str) -> dict[str, Any]:
        if workflow_variant == "community":
            raise HTTPException(404, "NOT_FOUND")
        # Full-file integrity checks use the existing bounded worker pool.
        return await asyncio.get_running_loop().run_in_executor(
            _task_executor, lambda: service.get_media_recovery_plan(task_id)
        )

    @app.post("/api/tasks/{task_id}/media-recovery/authorize", dependencies=[authenticated])
    async def authorize_media_recovery(task_id: str, payload: MediaRecoveryAuthorizationRequest) -> dict[str, Any]:
        if workflow_variant == "community":
            raise HTTPException(404, "NOT_FOUND")
        # Authorization is durable but never dispatches, renders, or advances a gate.
        return await asyncio.get_running_loop().run_in_executor(
            _task_executor,
            lambda: service.authorize_media_recovery(task_id, **payload.model_dump()),
        )

    @app.post("/api/tasks/{task_id}/recover", dependencies=[authenticated])
    async def recover_task(task_id: str, payload: RunRequest) -> dict[str, Any]:
        service.ensure_task_write_allowed(task_id)
        if not service.claim_run_slot(task_id):
            return service.duplicate_run_response(task_id)

        def recover_pending() -> dict[str, Any]:
            view = service.get_task_view(task_id)
            return {
                "run": {
                    "status": "running",
                    "stage_id": view["task"]["current_stage"],
                    "await_window_exceeded": True,
                },
                "view": view,
            }

        return await _await_pooled(
            _task_executor,
            run_and_sync_geo,
            service.recover_task,
            task_id,
            payload.max_steps,
            on_done=lambda: service.release_run_slot(task_id),
            wait_seconds=RUN_REQUEST_WAIT_SECONDS,
            on_pending=recover_pending,
        )

    @app.post(
        "/api/tasks/{task_id}/platform-fill/confirm-empty",
        dependencies=[authenticated],
    )
    def confirm_platform_draft_empty(
        task_id: str, payload: PlatformDraftEmptyConfirmationRequest
    ) -> dict[str, Any]:
        require_platform_execution()
        return service.confirm_platform_draft_empty(
            task_id,
            platform=payload.platform,
            evidence=payload.evidence,
        )

    @app.post(
        "/api/tasks/{task_id}/platform-fill/confirm-cover-missing",
        dependencies=[authenticated],
    )
    def confirm_platform_cover_missing(
        task_id: str, payload: PlatformCoverMissingConfirmationRequest
    ) -> dict[str, Any]:
        require_platform_execution()
        return service.confirm_platform_cover_missing(
            task_id,
            platform=payload.platform,
            evidence=payload.evidence,
        )

    @app.post(
        "/api/tasks/{task_id}/platform-fill/confirm-body-missing",
        dependencies=[authenticated],
    )
    def confirm_platform_body_missing(
        task_id: str, payload: PlatformBodyMissingConfirmationRequest
    ) -> dict[str, Any]:
        require_platform_execution()
        return service.confirm_platform_body_missing(
            task_id,
            platform=payload.platform,
            evidence=payload.evidence,
        )

    @app.post(
        "/api/tasks/{task_id}/platform-fill/confirm-filled",
        dependencies=[authenticated],
    )
    def confirm_platform_draft_filled(
        task_id: str, payload: PlatformDraftFilledConfirmationRequest
    ) -> dict[str, Any]:
        require_platform_execution()
        return service.confirm_platform_draft_filled(
            task_id,
            platform=payload.platform,
            evidence=payload.evidence,
        )

    @app.post(
        "/api/tasks/{task_id}/platform-fill/confirm-verification",
        dependencies=[authenticated],
    )
    def confirm_platform_verification(
        task_id: str, payload: PlatformVerificationConfirmationRequest
    ) -> dict[str, Any]:
        require_platform_execution()
        return service.confirm_platform_verification(
            task_id,
            platform=payload.platform,
            evidence=payload.evidence,
        )

    @app.post("/api/tasks/{task_id}/platform-fill/recover", dependencies=[authenticated])
    async def recover_platform_draft(task_id: str, payload: PlatformDraftRecoveryRequest) -> dict[str, Any]:
        require_platform_execution()
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            _task_executor, lambda: service.recover_platform_draft(task_id, **payload.model_dump())
        )

    @app.post(
        "/api/tasks/{task_id}/platform-fill/retry",
        dependencies=[authenticated],
    )
    async def retry_platform_fill(
        task_id: str, payload: PlatformFillRetryRequest
    ) -> dict[str, Any]:
        require_platform_execution()
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            _task_executor,
            lambda: service.retry_platform_fill(
                task_id, platform=payload.platform
            ),
        )

    @app.post(
        "/api/tasks/{task_id}/platform-fill/skip-platform",
        dependencies=[authenticated],
    )
    def skip_platform_fill(
        task_id: str, payload: PlatformFillSkipRequest
    ) -> dict[str, Any]:
        require_platform_execution()
        return service.skip_platform_fill(
            task_id,
            platform=payload.platform,
            reason=payload.reason,
        )

    @app.post(
        "/api/tasks/{task_id}/first-comment/retry",
        dependencies=[authenticated],
    )
    async def retry_first_comment_platform(
        task_id: str, payload: FirstCommentRetryRequest
    ) -> dict[str, Any]:
        require_platform_execution()
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            _task_executor,
            lambda: service.retry_first_comment_platform(
                task_id,
                platform=payload.platform,
                expected_package_artifact_id=payload.expected_package_artifact_id,
                expected_package_content_hash=payload.expected_package_content_hash,
            ),
        )

    @app.post(
        "/api/tasks/{task_id}/first-comment/verify-readback",
        dependencies=[authenticated],
    )
    async def verify_first_comment_platform(
        task_id: str, payload: FirstCommentVerifyRequest
    ) -> dict[str, Any]:
        require_platform_execution()
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            _task_executor,
            lambda: service.verify_first_comment_platform(
                task_id, platform=payload.platform
            ),
        )

    @app.post(
        "/api/tasks/{task_id}/first-comment/skip-platform",
        dependencies=[authenticated],
    )
    async def skip_first_comment_platform(
        task_id: str, payload: FirstCommentSkipRequest
    ) -> dict[str, Any]:
        require_platform_execution()
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            _task_executor,
            lambda: service.skip_first_comment_platform(
                task_id,
                platform=payload.platform,
                reason=payload.reason,
                expected_package_artifact_id=payload.expected_package_artifact_id,
                expected_package_content_hash=payload.expected_package_content_hash,
            ),
        )

    @app.post("/api/tasks/{task_id}/published-work-supplement", dependencies=[authenticated])
    async def supplement_published_work(task_id: str, payload: PublishedWorkSupplementRequest) -> dict[str, Any]:
        require_platform_execution()
        service.ensure_task_write_allowed(task_id)
        if not service.claim_run_slot(task_id):
            raise ControlConflict("任务正在执行，请稍后刷新再补录", code="PUBLICATION_SUPPLEMENT_TASK_BUSY")

        def perform() -> dict[str, Any]:
            try:
                return service.record_published_work_supplement(task_id, **payload.model_dump())
            finally:
                service.release_run_slot(task_id)

        try:
            future = _task_executor.submit(perform)
        except BaseException:
            service.release_run_slot(task_id)
            raise
        return await asyncio.shield(asyncio.wrap_future(future))

    @app.post(
        "/api/tasks/{task_id}/first-comment/update-work-url",
        dependencies=[authenticated],
    )
    async def update_first_comment_work_url(
        task_id: str, payload: FirstCommentWorkUrlRequest
    ) -> dict[str, Any]:
        require_platform_execution()
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            _task_executor,
            lambda: service.update_first_comment_work_url(
                task_id,
                platform=payload.platform,
                work_url=payload.work_url,
                work_id=payload.work_id,
                expected_package_artifact_id=payload.expected_package_artifact_id,
                expected_package_content_hash=payload.expected_package_content_hash,
            ),
        )

    @app.post(
        "/api/tasks/{task_id}/first-comment/mark-manual-complete",
        dependencies=[authenticated],
    )
    async def mark_first_comment_manual_complete(
        task_id: str, payload: FirstCommentManualCompleteRequest
    ) -> dict[str, Any]:
        require_platform_execution()
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            _task_executor,
            lambda: service.mark_first_comment_manual_complete(
                task_id,
                platform=payload.platform,
                expected_package_artifact_id=payload.expected_package_artifact_id,
                expected_package_content_hash=payload.expected_package_content_hash,
            ),
        )

    @app.post(
        "/api/tasks/{task_id}/platform-fill/skip-and-advance",
        dependencies=[authenticated],
    )
    def skip_fill_and_advance(
        task_id: str, payload: SkipFillAndAdvanceRequest
    ) -> dict[str, Any]:
        require_platform_execution()
        return service.skip_fill_and_advance_to_publish(
            task_id,
            evidence=payload.evidence,
        )

    if browser_starter is not None:

        @app.post("/api/studio/browser/ensure", dependencies=[authenticated])
        def ensure_studio_browser(
            execution_group: str | None = Query(default=None),
        ) -> dict[str, Any]:
            """拉起专用浏览器（Chrome 调试实例），供填充前修复环境。"""
            try:
                import inspect
                sig = inspect.signature(browser_starter)
                if "execution_group" in sig.parameters or len(sig.parameters) >= 1:
                    return browser_starter(execution_group=execution_group)
                return browser_starter()
            except Exception as exc:
                raise ApiError(
                    status.HTTP_502_BAD_GATEWAY,
                    "BROWSER_START_FAILED",
                    f"专用浏览器拉起失败：{exc}",
                ) from exc

    if assistant_status_provider is not None:

        @app.get("/api/studio/assistant/status", dependencies=[authenticated])
        def get_assistant_status(
            execution_group: str | None = Query(default=None),
        ) -> dict[str, Any]:
            import inspect
            sig = inspect.signature(assistant_status_provider)
            if "requested_group" in sig.parameters or len(sig.parameters) >= 1:
                return assistant_status_provider(requested_group=execution_group)
            return assistant_status_provider()


    @app.get("/api/studio/execution-groups", dependencies=[authenticated])
    def list_execution_groups() -> dict[str, Any]:
        from tax_agents.execution_groups import ExecutionGroupStore, role_status
        # Try to obtain store from outbound_router or service
        store = getattr(app.state, "execution_group_store", None)
        if store is None:
            reg = getattr(app.state, "device_registry", None)
            if reg is not None and hasattr(reg, "store"):
                store = reg.store
        if store is None:
            return {"items": []}

        groups = store.list_groups()
        devices_by_group = store.get_group_devices()
        records = store.list_device_records()
        enabled_map = {r[0]: r[3] for r in records}

        # Telemetry / online map
        telemetry = getattr(app.state, "telemetry_store", None)
        online_map: dict[str, bool] = {}
        if telemetry is not None:
            for r in records:
                dev_id = r[0]
                t_data = telemetry.get(dev_id)
                online_map[dev_id] = bool(t_data.get("online")) if t_data else False

        queue = getattr(app.state, "dispatch_queue", None)
        active_leases = queue.active_leases() if queue is not None and hasattr(queue, "active_leases") else {}

        items = []
        for grp in groups:
            g_name = grp["execution_group"]
            # Determine browser status for this group
            b_dev = devices_by_group.get(g_name, {}).get("browser")
            b_t = telemetry.get(b_dev) if (telemetry and b_dev) else None
            b_stat = ((b_t or {}).get("telemetry") or {}).get("browser_status")
            if b_stat:
                b_status_dict: dict[str, Any] | None = {"browser": b_stat}
            else:
                b_status_dict = {"browser": {"status": "offline", "state": "offline"}}
            if b_t and "received_at" in b_t:
                b_status_dict["last_seen"] = b_t["received_at"]
            roles = role_status(
                devices_by_group,
                enabled_map,
                online_map,
                group=g_name,
                browser_status=b_status_dict,
                active_leases_by_device=active_leases,
            )
            items.append({
                "execution_group": g_name,
                "name": grp["name"],
                "enabled": grp["enabled"],
                "roles": roles,
            })
        return {"items": items}

    @app.post("/api/studio/execution-groups/pairing-codes", dependencies=[authenticated])
    def create_pairing_code(payload: PairingCodeRequest) -> dict[str, Any]:
        from tax_agents.execution_groups import ExecutionGroupError
        store = getattr(app.state, "execution_group_store", None)
        if store is None:
            reg = getattr(app.state, "device_registry", None)
            if reg is not None and hasattr(reg, "store"):
                store = reg.store
        if store is None:
            raise ApiError(status.HTTP_503_SERVICE_UNAVAILABLE, "EXECUTION_GROUPS_UNAVAILABLE", "执行组存储不可用")
        try:
            code, expires_at = store.create_pairing_code(
                payload.execution_group,
                payload.role,
                name=payload.name,
            )
            return {
                "code": code,
                "expires_at": expires_at,
                "execution_group": payload.execution_group,
                "role": payload.role,
            }
        except ExecutionGroupError as exc:
            status_code = status.HTTP_409_CONFLICT if exc.code == "ROLE_ALREADY_PAIRED" else status.HTTP_400_BAD_REQUEST
            raise ApiError(status_code, exc.code, str(exc)) from exc

    @app.post("/api/studio/execution-groups/{group}/revoke", dependencies=[authenticated])
    def revoke_execution_group_role(group: str, payload: RevokeExecutionGroupRoleRequest) -> dict[str, Any]:
        store = getattr(app.state, "execution_group_store", None)
        if store is None:
            reg = getattr(app.state, "device_registry", None)
            if reg is not None and hasattr(reg, "store"):
                store = reg.store
        if store is None:
            raise ApiError(status.HTTP_503_SERVICE_UNAVAILABLE, "EXECUTION_GROUPS_UNAVAILABLE", "执行组存储不可用")
        revoked_id = store.revoke_role(group, payload.role)
        return {
            "status": "ok",
            "revoked_device_id": revoked_id,
            "execution_group": group,
            "role": payload.role,
        }

    @app.get("/api/studio/assistant/jobs", dependencies=[authenticated])
    def get_assistant_jobs(
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        if assistant_jobs_provider is None:
            raise ApiError(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "ASSISTANT_NOT_CONFIGURED",
                "创作者工具尚未配置",
            )
        return assistant_jobs_provider(limit)

    @app.post("/api/tasks/{task_id}/rework", dependencies=[authenticated])
    def rework_task(task_id: str, payload: ReworkTaskRequest) -> dict[str, Any]:
        return service.rework_task(
            task_id,
            reason=payload.reason,
            platforms=payload.platforms,
            scope=payload.scope,
            target_stage=payload.target_stage,
            client_request_id=payload.client_request_id,
        )

    @app.get("/api/tasks/{task_id}/rework-feedback", dependencies=[authenticated])
    def get_rework_feedback(
        task_id: str,
        client_request_id: str = Query(min_length=1, max_length=64),
    ) -> dict[str, Any]:
        return service.find_rework_feedback(task_id, client_request_id)

    @app.post(
        "/api/tasks/{task_id}/human-intervention/approve",
        dependencies=[authenticated],
    )
    def approve_human_intervention(
        task_id: str, payload: HumanInterventionApprovalRequest
    ) -> dict[str, Any]:
        return service.approve_human_intervention(
            task_id,
            evidence=payload.evidence,
        )

    @app.post("/api/tasks/{task_id}/inputs", dependencies=[authenticated])
    def supply_input(task_id: str, payload: SupplyInputRequest) -> dict[str, Any]:
        return service.supply_input(task_id, **payload.model_dump())

    @app.post("/api/tasks/{task_id}/refresh-review", dependencies=[authenticated])
    async def refresh_review(task_id: str, payload: RefreshReviewRequest | None = None) -> dict[str, Any]:
        metrics = payload.metrics if payload else None
        service.ensure_task_write_allowed(task_id)
        if not service.claim_run_slot(task_id):
            return service.duplicate_run_response(task_id)
        # 1. 准备须等待真实data只读RPC，放在线程中避免阻塞ASGI事件循环。
        try:
            prep = await run_in_threadpool(
                service.prepare_performance_review, task_id, metrics=metrics
            )
        except BaseException:
            service.release_run_slot(task_id)
            raise

        # 2. 后台线程池异步跑 LLM 复盘，不阻塞 HTTP 响应。
        # 执行占位只在工作真正结束（或线程池拒绝/取消）后释放，避免同一任务
        # 在"已受理但尚未取锁"的窗口里被再排一次。
        def run_review() -> dict[str, Any]:
            try:
                return run_and_sync_geo(service.run_task, task_id, 10)
            finally:
                service.release_run_slot(task_id)

        try:
            future = _task_executor.submit(run_review)
        except BaseException:
            service.release_run_slot(task_id)
            raise
        # 只处理尚未执行就被取消的线程池工作。运行过的工作由 finally 释放；
        # 再无条件释放一次可能清掉刚获准的下一次执行占位。
        future.add_done_callback(
            lambda done: service.release_run_slot(task_id) if done.cancelled() else None
        )
        return {**prep, "async": True}

    @app.post(
        "/api/tasks/{task_id}/gates/{gate_instance_id}/decisions",
        dependencies=[authenticated],
    )
    async def decide_gate(
        task_id: str,
        gate_instance_id: str,
        payload: GateDecisionRequest,
    ) -> dict[str, Any]:
        result = service.decide_gate(
            task_id,
            gate_instance_id,
            **payload.model_dump(),
        )
        decision_record = result.get("decision") or {}
        if (
            platform_harvest_enabled
            and decision_record.get("gate_type") == "manual_publish"
            and decision_record.get("decision") == "confirm_manual_action"
        ):
            # 人工确认发布后自动收割各平台作品 URL，供首评直达用；
            # 逐平台探测要跑真实浏览器脚本、可能耗时数十秒，不能卡住这次网关
            # 决定的响应，所以后台异步跑、不 await，失败与否看 server.app.log
            # 里的 [HARVEST_URLS]。
            try:
                _schedule_harvest_once(_task_executor, service, task_id)
            except Exception:
                logger.exception("[HARVEST_URLS] task=%s 无法提交收割作业", task_id)
        return result

    @app.post(
        "/api/tasks/{task_id}/harvest-urls",
        dependencies=[authenticated],
    )
    def harvest_urls(task_id: str) -> dict[str, Any]:
        """发布确认后，自动去各平台管理页抓取作品 URL。"""
        if not platform_harvest_enabled:
            raise ControlConflict(
                "社区基础运行不启用平台页面采集，请人工登记作品链接",
                code="BROWSER_EXECUTION_DISABLED",
            )
        return service.harvest_published_urls(task_id)

    @app.post(
        "/api/tasks/{task_id}/change-requests",
        status_code=HTTPStatus.CREATED,
        dependencies=[authenticated],
    )
    def create_change_request(
        task_id: str, payload: ChangeRequestCreate
    ) -> dict[str, Any]:
        values = payload.model_dump()
        values["target_refs"] = [
            reference.model_dump() for reference in payload.target_refs
        ]
        return service.create_change_request(task_id, **values)

    @app.post(
        "/api/tasks/{task_id}/change-requests/{change_request_id}/decisions",
        dependencies=[authenticated],
    )
    def decide_change_request(
        task_id: str,
        change_request_id: str,
        payload: ChangeDecisionRequest,
    ) -> dict[str, Any]:
        return service.decide_change_request(
            task_id,
            change_request_id,
            decision=payload.decision,
        )

    # Device transport has its own authentication. No admin-cookie claim fallback.
    if outbound_router is not None:
        app.include_router(outbound_router)
    for router in protected_routers:
        app.include_router(router, dependencies=[authenticated])
    if operator_service is not None:
        from tax_agents.operator_api import create_operator_router
        from tax_agents.operator_contract import OperatorError

        app.add_exception_handler(OperatorError, operator_error_handler)

        def operator_owner(request: Request) -> str:
            return getattr(request.state, "gateway_user", None) or "local-owner"

        app.include_router(
            create_operator_router(
                operator_service,
                authenticated=require_auth,
                owner_resolver=operator_owner,
            )
        )

    if frontend_root is not None:
        root = Path(frontend_root).resolve(strict=True)
        if not (root / "index.html").is_file():
            raise ValueError("built frontend index.html is missing")

        @app.get("/{web_path:path}", dependencies=[authenticated], include_in_schema=False)
        def frontend_file(web_path: str):
            if web_path == "api" or web_path.startswith("api/") or "\\" in web_path:
                raise HTTPException(404, "NOT_FOUND")
            selected = (root / web_path).resolve()
            if not selected.is_relative_to(root):
                raise HTTPException(404, "NOT_FOUND")
            if selected.is_file():
                return FileResponse(selected)
            if web_path.startswith("assets/") or Path(web_path).suffix:
                raise HTTPException(404, "NOT_FOUND")
            return FileResponse(root / "index.html")

    return app


__all__ = ["CONTROL_API_VERSION", "create_app"]
