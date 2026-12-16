from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import math
import os
from pathlib import Path
import secrets
from typing import Any, Mapping, MutableMapping
from urllib.parse import urlparse

from tax_agents.api import CONTROL_API_VERSION, create_app
from tax_agents.agent_runner import build_agent_executors
from tax_agents.auto_approval import build_auto_approval_executors
from tax_agents.config import load_project_config
from tax_agents.control_service import ControlService
from tax_agents.model_gateway import (
    ModelGatewayRouter,
    UnifiedModelGateway,
    load_model_gateway_settings,
)
from tax_agents.model_routing import ModelRoute
from tax_agents.model_settings import (
    ModelSettingsStore,
    build_default_model_registry,
)
from tax_agents.manual_handoff import ManualHandoffExecutor
from tax_agents.publication_history import build_publication_history
from tax_agents.geo_client import GeoClient, validate_geo_base_url
from tax_agents.geo_gateway import GeoGateway
from tax_agents.geo_sync import GeoSyncDispatcher, GeoSyncOutbox
from tax_agents.logging_setup import configure_logging
from tax_agents.service_registry import ServiceRegistration, ServiceRegistry
from tax_agents.state_store import ActorAuthority, StateStore
from tax_agents.workflow_runtime import build_workflow_runtime
from tax_agents.workflow_snapshot import compile_workflow_snapshot
from tax_agents.workflow_source import resolve_formal_workflow_path
from tax_agents.migration_isolation import load_migration_gate
from tax_agents.model_credentials import load_model_credentials, resolve_model_credentials_path


@dataclass(frozen=True, slots=True)
class ServerSettings:
    project_root: Path
    db_path: Path
    artifact_root: Path
    api_token: str = field(repr=False)
    mcp_api_token: str = field(repr=False)
    authority_secret: bytes = field(repr=False)
    model_settings_path: Path | None = None
    host: str = "127.0.0.1"
    port: int = 8788
    max_body_bytes: int = 1024 * 1024
    rate_limit_per_minute: int = 120
    allowed_hosts: list[str] | None = None
    cors_origins: list[str] | None = None
    session_bootstrap_mode: str = "local"
    workflow_md_path: Path | None = None
    workflow_variant: str = "standard"
    assistant_base_url: str = "http://127.0.0.1:8793"
    assistant_token_path: Path | None = None
    geo_base_url: str = "http://127.0.0.1:8013"
    geo_internal_token: str | None = field(default=None, repr=False)
    geo_sync_execution_mode: str | None = None
    # 配置后：任务跑到 completed 时自动绑定该 GEO 项目并推送。留空则只对
    # 已手工绑定的任务自动推送，不会替任何任务新建绑定关系。
    geo_auto_sync_project_id: int | None = None
    geo_connect_timeout_seconds: float = 3.0
    geo_read_timeout_seconds: float = 60.0
    geo_max_response_bytes: int = 32 * 1024 * 1024
    operator_enabled: bool = False
    browser_execution_enabled: bool = False


class DisabledBrowserAdapter:
    actions = ("fill_draft", "preflight", "probe", "verify_draft")
    disabled_methods = frozenset(
        {"comment_draft", "probe_comment_platform", "verify_comment", "harvest_url"}
    )

    def status(self) -> dict[str, Any]:
        return {
            "service": "offline",
            "service_id": "creator-tools",
            "identity_verified": False,
            "error_code": "BROWSER_EXECUTION_DISABLED",
        }

    def close(self) -> None:
        return None

    def start_browser(self) -> dict[str, Any]:
        raise self._disabled_error()

    @staticmethod
    def _disabled_error() -> RuntimeError:
        error = RuntimeError("Browser execution is not configured")
        error.code = "BROWSER_EXECUTION_DISABLED"
        error.retryable = False
        return error

    def _disabled_action(self, *_args: Any, **_kwargs: Any) -> None:
        raise self._disabled_error()

    def list_jobs(self, *, limit: int = 50) -> dict[str, Any]:
        return {"jobs": [], "service": "offline"}

    def __getattr__(self, name: str) -> Any:
        if name in self.actions or name in self.disabled_methods:
            return self._disabled_action
        raise self._disabled_error()


def build_safe_fill_adapter(settings: ServerSettings) -> Any:
    if not isinstance(settings, ServerSettings):
        raise ValueError("settings 必须是 ServerSettings")
    if not settings.browser_execution_enabled:
        return DisabledBrowserAdapter()
    token_path = settings.assistant_token_path
    if not isinstance(token_path, Path):
        raise ValueError("助手令牌路径未配置")
    from tax_agents.assistant_http_adapter import AssistantHttpAdapter
    from tax_agents.assistant_server import ensure_assistant_token

    ensure_assistant_token(token_path)
    return AssistantHttpAdapter(settings.assistant_base_url, token_path)


def build_stage_executors(
    *,
    runtime: Any,
    router: Any,
    state_store: StateStore,
    asset_root: Path,
    safe_fill_adapter: Any,
    actor_context_provider: Any,
    media_renderer: Any | None = None,
) -> dict[str, Any]:
    executors = build_agent_executors(runtime, router)
    executors.update(build_auto_approval_executors(asset_root))
    if "manual_handoff" in runtime.stages_by_id:
        executors["manual_handoff"] = ManualHandoffExecutor()
    if "media_production" in runtime.stages_by_id:
        from tax_agents.media_production import build_media_executors

        if media_renderer is None:
            from tax_agents.ai_image_generation import build_image_generation_client
            from tax_agents.local_media_renderer import LocalMediaRenderer

            media_renderer = LocalMediaRenderer(image_generator=build_image_generation_client())
        executors.update(build_media_executors(asset_root, media_renderer))
    if "safe_fill" in runtime.stages_by_id:
        from tax_agents.safe_fill import build_safe_fill_executors

        executors.update(
            build_safe_fill_executors(
                runtime,
                state_store,
                safe_fill_adapter,
                actor_context_provider=actor_context_provider,
            )
        )
    if "first_comment_fill" in runtime.stages_by_id:
        from tax_agents.first_comment import build_first_comment_executors

        executors.update(
            build_first_comment_executors(
                runtime,
                state_store,
                safe_fill_adapter,
                actor_context_provider=actor_context_provider,
            )
        )
    return executors


def _resolve_local_environment_value(
    value: str,
    environ: Mapping[str, str],
) -> str:
    if value != "${CODEYIZHAN_API_KEY}":
        return value
    provider_key = environ.get("CODEYIZHAN_API_KEY", "").strip()
    if not provider_key:
        raise ValueError("本地环境配置引用的 CODEYIZHAN_API_KEY 不存在")
    return provider_key


def load_local_environment(
    path: Path,
    environ: MutableMapping[str, str] | None = None,
) -> None:
    """把本机 `.env.local` 载入进程；本仓配置覆盖继承来的同名环境变量。

    同机并行运行财税母体时 TAX_AGENTS_API_TOKEN / TAX_AGENTS_AUTHORITY_SECRET
    存在于 Windows 用户级环境变量（财税那一套值），继承值若胜出会让本仓的独立令牌
    静默失效，两套系统共用同一把令牌与同一个单写权威密钥。`${CODEYIZHAN_API_KEY}`
    这类值级引用仍从环境变量取值，不受影响。
    """
    if not isinstance(path, Path):
        raise ValueError("本地环境配置路径必须是 Path")
    values = os.environ if environ is None else environ
    if not path.is_file():
        return
    for line_number, raw_line in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        name, separator, value = line.partition("=")
        name = name.strip()
        if not separator or not name.startswith("TAX_AGENTS_"):
            raise ValueError(
                f"本地环境配置第 {line_number} 行只能配置 TAX_AGENTS_* 变量"
            )
        values[name] = _resolve_local_environment_value(value.strip(), values)


def _positive_int(
    value: str | None,
    *,
    default: int,
    field_name: str,
    maximum: int,
) -> int:
    if value is None:
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} 必须是整数") from exc
    if not 1 <= parsed <= maximum:
        raise ValueError(f"{field_name} 必须在 1 到 {maximum} 之间")
    return parsed


def _bounded_float(
    value: str | None,
    *,
    default: float,
    field_name: str,
    minimum: float,
    maximum: float,
) -> float:
    if value is None:
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} 必须是数字") from exc
    if not minimum <= parsed <= maximum:
        raise ValueError(
            f"{field_name} 必须在 {minimum} 到 {maximum} 之间"
        )
    return parsed


def load_server_settings(
    environ: Mapping[str, str] | None = None,
) -> ServerSettings:
    values = os.environ if environ is None else environ
    api_token = values.get("TAX_AGENTS_API_TOKEN", "")
    if len(api_token) < 32:
        raise ValueError("TAX_AGENTS_API_TOKEN 必须至少 32 个字符")
    mcp_api_token = values.get("TAX_AGENTS_MCP_API_TOKEN", "").strip()
    if len(mcp_api_token) < 32:
        raise ValueError("TAX_AGENTS_MCP_API_TOKEN 必须至少 32 个字符")
    authority_text = values.get("TAX_AGENTS_AUTHORITY_SECRET", "")
    authority_secret = authority_text.encode("utf-8")
    if len(authority_secret) < 32:
        raise ValueError("TAX_AGENTS_AUTHORITY_SECRET 必须至少 32 字节")
    if secrets.compare_digest(mcp_api_token, api_token):
        raise ValueError("MCP 专用令牌必须与浏览器 API Token 独立")
    if secrets.compare_digest(mcp_api_token, authority_text):
        raise ValueError("MCP 专用令牌必须与权威签名密钥独立")

    default_root = Path(__file__).resolve().parents[1]
    project_root = Path(
        values.get("TAX_AGENTS_PROJECT_ROOT", str(default_root))
    ).expanduser().resolve()
    if not project_root.is_dir():
        raise ValueError(f"项目目录不存在：{project_root}")
    legacy_runtime_root = project_root.parent / "runtime"
    runtime_root = (
        legacy_runtime_root
        if (legacy_runtime_root / "state.db").is_file()
        else project_root / "runtime"
    )
    db_path = Path(
        values.get(
            "TAX_AGENTS_DB_PATH",
            str(runtime_root / "state.db"),
        )
    ).expanduser().resolve()
    artifact_root = Path(
        values.get(
            "TAX_AGENTS_ARTIFACT_ROOT",
            str(db_path.parent / "artifacts"),
        )
    ).expanduser().resolve()
    model_settings_path = Path(
        values.get(
            "TAX_AGENTS_MODEL_SETTINGS_PATH",
            str(project_root / "runtime" / "model_settings.json"),
        )
    ).expanduser().resolve()
    port = _positive_int(
        values.get("TAX_AGENTS_PORT"),
        default=8788,
        field_name="TAX_AGENTS_PORT",
        maximum=65535,
    )
    if port < 1024:
        raise ValueError("TAX_AGENTS_PORT 必须不小于 1024")
    max_body_bytes = _positive_int(
        values.get("TAX_AGENTS_MAX_BODY_BYTES"),
        default=1024 * 1024,
        field_name="TAX_AGENTS_MAX_BODY_BYTES",
        maximum=10 * 1024 * 1024,
    )
    rate_limit = _positive_int(
        values.get("TAX_AGENTS_RATE_LIMIT"),
        default=120,
        field_name="TAX_AGENTS_RATE_LIMIT",
        maximum=10_000,
    )
    
    host = values.get("TAX_AGENTS_HOST", "127.0.0.1").strip()
    
    allowed_hosts_val = values.get("TAX_AGENTS_ALLOWED_HOSTS")
    allowed_hosts = [h.strip() for h in allowed_hosts_val.split(",") if h.strip()] if allowed_hosts_val else None

    cors_origins_val = values.get("TAX_AGENTS_CORS_ORIGINS")
    cors_origins = [o.strip() for o in cors_origins_val.split(",") if o.strip()] if cors_origins_val else None

    session_bootstrap_mode = values.get("TAX_AGENTS_SESSION_BOOTSTRAP_MODE", "local").strip()
    if session_bootstrap_mode not in {"local", "authenticated"}:
        raise ValueError("TAX_AGENTS_SESSION_BOOTSTRAP_MODE 必须是 local 或 authenticated")

    workflow_md_val = values.get("TAX_AGENTS_WORKFLOW_MD_PATH")
    workflow_md_path = Path(workflow_md_val).expanduser().resolve() if workflow_md_val else None
    workflow_variant = values.get("TAX_AGENTS_WORKFLOW_VARIANT", "standard").strip().lower()
    if workflow_variant not in {"standard", "community"}:
        raise ValueError("TAX_AGENTS_WORKFLOW_VARIANT 必须是 standard 或 community")
    deployment_mode = values.get("TAX_AGENTS_DEPLOYMENT_MODE", "local").strip().lower()
    if workflow_variant == "community" and deployment_mode != "local":
        raise ValueError("community workflow only supports local deployment mode")

    browser_execution_enabled = values.get(
        "TAX_AGENTS_BROWSER_EXECUTION_ENABLED", "0"
    ).strip().lower() in {"1", "true", "yes", "on"}
    assistant_base_url = values.get(
        "TAX_AGENTS_ASSISTANT_BASE_URL", "http://127.0.0.1:8793"
    ).strip().rstrip("/")
    assistant_url = urlparse(assistant_base_url)
    if browser_execution_enabled and (
        assistant_url.scheme != "http"
        or assistant_url.hostname != "127.0.0.1"
        or assistant_url.port is None
        or assistant_url.path not in {"", "/"}
        or assistant_url.params
        or assistant_url.query
        or assistant_url.fragment
        or assistant_url.username
        or assistant_url.password
    ):
        raise ValueError(
            "TAX_AGENTS_ASSISTANT_BASE_URL 必须是带端口的 http://127.0.0.1"
        )
    if browser_execution_enabled and assistant_url.port == port:
        raise ValueError("控制面与创作者工具必须使用相互隔离的端口")
    assistant_token_path = Path(
        values.get(
            "TAX_AGENTS_ASSISTANT_TOKEN_PATH",
            str(db_path.parent / "assistant" / "assistant.token"),
        )
    ).expanduser().resolve()

    geo_base_url = validate_geo_base_url(
        values.get("TAX_AGENTS_GEO_BASE_URL", "http://127.0.0.1:8013")
    )
    geo_port = urlparse(geo_base_url).port
    if geo_port == port or (
        browser_execution_enabled and geo_port == assistant_url.port
    ):
        raise ValueError("GEO、控制面与创作者工具必须使用相互隔离的端口")
    geo_token_text = values.get("TAX_AGENTS_GEO_INTERNAL_TOKEN", "")
    geo_internal_token = geo_token_text.strip() or None
    if geo_internal_token is not None:
        if len(geo_internal_token) < 32:
            raise ValueError(
                "TAX_AGENTS_GEO_INTERNAL_TOKEN 必须至少 32 个字符"
            )
        if secrets.compare_digest(geo_internal_token, api_token):
            raise ValueError("GEO 内部令牌必须与浏览器 API Token 独立")
        if secrets.compare_digest(geo_internal_token, authority_text):
            raise ValueError("GEO 内部令牌必须与权威签名密钥独立")
        if secrets.compare_digest(geo_internal_token, mcp_api_token):
            raise ValueError("GEO 内部令牌必须与 MCP 专用令牌独立")
    geo_sync_execution_mode = values.get(
        "TAX_AGENTS_GEO_SYNC_EXECUTION_MODE", ""
    ).strip()
    if geo_sync_execution_mode and geo_sync_execution_mode not in {
        "real",
        "simulation",
        "test_fixture",
    }:
        raise ValueError(
            "TAX_AGENTS_GEO_SYNC_EXECUTION_MODE 必须是 real、simulation 或 test_fixture"
        )
    if geo_internal_token is not None and not geo_sync_execution_mode:
        raise ValueError(
            "启用 GEO 同步时必须显式配置 TAX_AGENTS_GEO_SYNC_EXECUTION_MODE"
        )
    geo_auto_sync_project_id = _positive_int(
        values.get("TAX_AGENTS_GEO_AUTO_SYNC_PROJECT_ID") or None,
        default=0,
        field_name="TAX_AGENTS_GEO_AUTO_SYNC_PROJECT_ID",
        maximum=10**9,
    )
    geo_connect_timeout_seconds = _bounded_float(
        values.get("TAX_AGENTS_GEO_CONNECT_TIMEOUT_SECONDS"),
        default=3.0,
        field_name="TAX_AGENTS_GEO_CONNECT_TIMEOUT_SECONDS",
        minimum=0.1,
        maximum=30.0,
    )
    geo_read_timeout_seconds = _bounded_float(
        values.get("TAX_AGENTS_GEO_READ_TIMEOUT_SECONDS"),
        default=60.0,
        field_name="TAX_AGENTS_GEO_READ_TIMEOUT_SECONDS",
        minimum=0.1,
        maximum=300.0,
    )
    geo_max_response_bytes = _positive_int(
        values.get("TAX_AGENTS_GEO_MAX_RESPONSE_BYTES"),
        default=32 * 1024 * 1024,
        field_name="TAX_AGENTS_GEO_MAX_RESPONSE_BYTES",
        maximum=100 * 1024 * 1024,
    )
    if geo_max_response_bytes < 64 * 1024:
        raise ValueError(
            "TAX_AGENTS_GEO_MAX_RESPONSE_BYTES 必须至少为 65536"
        )
    operator_enabled = values.get("TAX_AGENTS_OPERATOR_ENABLED", "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if workflow_variant == "community" and browser_execution_enabled:
        raise ValueError("community workflow does not allow platform browser execution")
    if workflow_variant == "community" and operator_enabled:
        raise ValueError("community workflow does not allow operator automation")

    return ServerSettings(
        project_root=project_root,
        db_path=db_path,
        artifact_root=artifact_root,
        api_token=api_token,
        mcp_api_token=mcp_api_token,
        authority_secret=authority_secret,
        model_settings_path=model_settings_path,
        host=host,
        port=port,
        max_body_bytes=max_body_bytes,
        rate_limit_per_minute=rate_limit,
        allowed_hosts=allowed_hosts,
        cors_origins=cors_origins,
        session_bootstrap_mode=session_bootstrap_mode,
        workflow_md_path=workflow_md_path,
        workflow_variant=workflow_variant,
        assistant_base_url=assistant_base_url,
        assistant_token_path=assistant_token_path,
        geo_base_url=geo_base_url,
        geo_internal_token=geo_internal_token,
        geo_sync_execution_mode=geo_sync_execution_mode or None,
        geo_auto_sync_project_id=geo_auto_sync_project_id or None,
        geo_connect_timeout_seconds=geo_connect_timeout_seconds,
        geo_read_timeout_seconds=geo_read_timeout_seconds,
        geo_max_response_bytes=geo_max_response_bytes,
        operator_enabled=operator_enabled,
        browser_execution_enabled=browser_execution_enabled,
    )


def build_geo_gateway(
    settings: ServerSettings,
) -> tuple[GeoClient | None, GeoGateway | None]:
    if not isinstance(settings, ServerSettings):
        raise ValueError("settings 必须是 ServerSettings")
    if settings.geo_internal_token is None:
        return None, None
    client = GeoClient(
        settings.geo_base_url,
        settings.geo_internal_token,
        connect_timeout_seconds=settings.geo_connect_timeout_seconds,
        read_timeout_seconds=settings.geo_read_timeout_seconds,
        max_request_bytes=settings.max_body_bytes,
        max_response_bytes=settings.geo_max_response_bytes,
    )
    return client, GeoGateway(client)


def build_geo_sync(
    settings: ServerSettings,
    geo_client: GeoClient | None,
) -> tuple[GeoSyncOutbox | None, GeoSyncDispatcher | None]:
    if not isinstance(settings, ServerSettings):
        raise ValueError("settings 必须是 ServerSettings")
    if geo_client is None:
        return None, None
    if not isinstance(geo_client, GeoClient):
        raise ValueError("geo_client 必须是 GeoClient")
    outbox = GeoSyncOutbox(
        settings.db_path,
        default_source_execution_mode=settings.geo_sync_execution_mode,
    )
    return outbox, GeoSyncDispatcher(
        outbox,
        geo_client,
        owner="tax-control-geo-sync",
        lease_seconds=max(
            90,
            math.ceil(
                settings.geo_connect_timeout_seconds
                + settings.geo_read_timeout_seconds
                + 15
            ),
        ),
    )


def build_service_registry(
    settings: ServerSettings,
    *,
    assistant_status_provider: Any,
    geo_status_provider: Any,
) -> ServiceRegistry:
    if not isinstance(settings, ServerSettings):
        raise ValueError("settings 必须是 ServerSettings")
    if not callable(assistant_status_provider) or not callable(
        geo_status_provider
    ):
        raise ValueError("服务状态提供器必须可调用")
    assistant_port = urlparse(settings.assistant_base_url).port
    geo_port = urlparse(settings.geo_base_url).port
    if assistant_port is None or geo_port is None:
        raise ValueError("内部服务端口未配置")
    return ServiceRegistry(
        control_plane_id="tax-control",
        control_plane_version=CONTROL_API_VERSION,
        services=(
            ServiceRegistration(
                service_id="geo-engine",
                role="geo_domain",
                visibility="internal",
                port=geo_port,
                status_provider=geo_status_provider,
            ),
            ServiceRegistration(
                service_id="creator-tools",
                role="creator_browser_tools",
                visibility="internal",
                port=assistant_port,
                status_provider=assistant_status_provider,
            ),
        ),
    )


WORK_METRICS_LOOKBACK_DAYS = "60"
WORK_METRICS_LIMIT = "800"


def _build_recent_growth_provider(data_client: Any | None):
    """Cloud topic research reads only the local data RPC; failures never fall back."""
    def provider(*, days: int, limit: int, tax_only: bool, profile_id: str = "general") -> list[dict]:
        if data_client is None:
            return []
        try:
            response = data_client.request(
                "GET", "/api/data/recent-growth",
                query_items=[("days", str(days)), ("limit", str(limit)),
                             ("tax_only", "true" if tax_only else "false"),
                             ("profile_id", profile_id)],
                timeout_seconds=90,
            )
            if response.status_code != 200:
                raise ValueError("recent growth reader returned non-200 status")
            document = json.loads(bytes(response.body).decode("utf-8"))
            if (not isinstance(document, Mapping) or document.get("schema_version") != 1
                    or document.get("days") != days or document.get("limit") != limit
                    or document.get("tax_only") is not tax_only
                    or document.get("profile_id") != profile_id
                    or not isinstance(document.get("results"), list)
                    or len(document["results"]) > limit
                    or not all(isinstance(item, dict) for item in document["results"])):
                raise ValueError("recent growth response format mismatch")
            return document["results"]
        except Exception:
            logging.getLogger(__name__).warning("经data通道读取近期增长失败，不注入历史表现", exc_info=True)
            return []
    return provider


def _build_review_metrics_provider(data_client: Any | None):
    """与复盘正式输入共用本任务8日原始样本；云端只经data只读RPC。"""
    def provider(task_id: str) -> list[dict]:
        if data_client is None:
            from tax_agents.context_enrichment import read_data_review_records
            return read_data_review_records(task_id)
        try:
            response = data_client.request(
                "GET", "/api/data/review-samples", query_items=[("task_id", task_id)],
                timeout_seconds=90,
            )
            if response.status_code != 200:
                raise ValueError("review sample reader returned non-200 status")
            document = json.loads(bytes(response.body).decode("utf-8"))
            if (not isinstance(document, Mapping) or document.get("schema_version") != 1
                    or document.get("task_id") != task_id
                    or not isinstance(document.get("records"), list)):
                raise ValueError("review sample response identity/format mismatch")
            return document["records"]
        except Exception:
            logging.getLogger(__name__).warning(
                "经data通道读取复盘原样本失败，保持待核实", exc_info=True
            )
            return []
    return provider


def _build_work_metrics_provider(data_client: Any | None):
    """真实作品指标取数口：云端走 data 出站通道，本机单写直读数据仓库。

    任何失败都返回 `[]`（调用方据此保留 T0 基线），绝不让复盘阶段因为取不到数据而失败。
    """

    def provider() -> list[dict[str, Any]]:
        import logging

        logger = logging.getLogger("tax_agents.server")
        query = [("days", WORK_METRICS_LOOKBACK_DAYS), ("limit", WORK_METRICS_LIMIT)]
        if data_client is not None:
            try:
                response = data_client.request(
                    "GET", "/api/data/work-metrics", query_items=query, timeout_seconds=90
                )
                document = json.loads(bytes(response.body).decode("utf-8"))
            except Exception:
                logger.warning("经 data 通道读取真实作品指标失败，保留 T0 基线", exc_info=True)
                return []
            results = document.get("results") if isinstance(document, Mapping) else None
            return [row for row in (results or []) if isinstance(row, Mapping)]
        try:
            from tax_agents.analytics.config import DATA_ROOT
            from tax_agents.analytics.work_metrics import collect_work_metrics

            return collect_work_metrics(
                Path(DATA_ROOT) / "02-数据仓库" / "content",
                days=int(WORK_METRICS_LOOKBACK_DAYS),
                limit=int(WORK_METRICS_LIMIT),
            )
        except Exception:
            logger.warning("本机读取真实作品指标失败，保留 T0 基线", exc_info=True)
            return []

    return provider

def _load_or_create_session_token(project_root: Path) -> str:
    token_path = project_root / "runtime" / "session.token"
    if token_path.is_file():
        existing = token_path.read_text(encoding="utf-8").strip()
        if len(existing) >= 32:
            return existing
    token = secrets.token_urlsafe(32)
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(token, encoding="utf-8")
    return token


def _report_suspected_interrupted_operations(
    store: Any, *, stale_after_seconds: int = 300
) -> list[dict[str, Any]]:
    """启动时只读报告疑似中断操作，绝不改写或重放外部写入。"""

    suspected = store.find_suspected_interrupted_tool_operations(
        stale_after_seconds=stale_after_seconds
    )
    if suspected:
        summary = ", ".join(
            f"{item.get('stage_id', 'unknown')}/"
            f"{str(item.get('operation_id', 'unknown'))[:9]}"
            for item in suspected
        )
        logging.getLogger("tax_agents.server").warning(
            "启动只读检测：发现 %d 条疑似中断工具操作；仅报告、不改写（%s）",
            len(suspected),
            summary,
        )
    return suspected


def _build_model_fallback_provider(
    model_settings_store: ModelSettingsStore,
):
    """三级降级序列来源：主档案之外的启用档案，按注册表顺序兜底。

    顺序即用户在模型设置中的档案顺序（如 gemini→deepseek→mimo）。排除主档案；
    仅对幂等内容生成路径提供，探活/外部提交不使用。registry 读取失败时返回空
    序列（不降级），避免降级来源异常放大为生成故障。
    """

    def fallback(primary: ModelRoute) -> list[ModelRoute]:
        try:
            _, registry = model_settings_store.registry_snapshot()
        except Exception:
            return []
        routes: list[ModelRoute] = []
        for profile in registry.profiles:
            if not profile.enabled or profile.id == primary.profile_id:
                continue
            # 未验证档案不入降级链：避免把没把握的模型当兜底。
            try:
                if not model_settings_store.is_verified(profile.id):
                    continue
            except Exception:
                continue
            routes.append(
                ModelRoute(
                    profile_id=profile.id,
                    profile_name=profile.name,
                    provider=profile.provider,
                    base_url=profile.base_url,
                    credential_ref=profile.credential_ref,
                    model=profile.model,
                    timeout_seconds=profile.timeout_seconds,
                    max_retries=profile.max_retries,
                    assignment_source="global",
                )
            )
        return routes

    return fallback


def _build_directory_link_observer(service, can_read, read_scheduler, cloud_settings, cloud_transport):
    from tax_agents.public_directory_link import PublicDirectoryLinkObserver

    def can_observe():
        if not can_read():
            return False
        if cloud_settings is None:
            return True
        device_id = cloud_settings.geo_device_id
        return bool(device_id and cloud_transport.telemetry.get(device_id)["online"])

    return PublicDirectoryLinkObserver(service, can_reconcile=can_observe, read_scheduler=read_scheduler)


def main() -> None:
    import uvicorn

    default_root = Path(__file__).resolve().parents[1]
    project_root = Path(
        os.environ.get("TAX_AGENTS_PROJECT_ROOT", str(default_root))
    ).expanduser()
    if os.environ.get("TAX_AGENTS_DEPLOYMENT_MODE", "local") != "cloud":
        load_local_environment(project_root / ".env.local")
    settings = load_server_settings()
    if settings.workflow_variant == "community":
        if os.environ.get("TAX_AGENTS_DEPLOYMENT_MODE", "local").strip() != "local":
            raise ValueError("community workflow only supports local deployment mode")
        cloud_settings = None
        build_cloud_transport = None
    else:
        from tax_agents.cloud_runtime import build_cloud_transport, load_cloud_settings
        from tax_agents.cloud_write_gate import CloudWriteGate

        cloud_settings = load_cloud_settings()
    model_credentials_path = resolve_model_credentials_path(runtime_db_path=settings.db_path)
    if model_credentials_path is not None:
        load_model_credentials(model_credentials_path)
    # Verify immutable snapshot/manifest against the restored writable DB before
    # any StateStore schema initialization can touch migrated task history.
    migration_gate = load_migration_gate(runtime_db_path=settings.db_path)
    configure_logging(settings.db_path.parent)
    from tax_agents.geo_performance_timing import enable_performance_logging
    enable_performance_logging()
    session_token = _load_or_create_session_token(project_root if cloud_settings is None else settings.db_path.parent)
    model_settings = load_model_gateway_settings()
    workflow_config_dir = settings.project_root / "config" / "workflow"
    if settings.workflow_variant == "community":
        workflow_config_dir = workflow_config_dir / "community"
    section_map_path = workflow_config_dir / "section_map.json"
    workspace_root = (cloud_settings.history_root if cloud_settings is not None else None) or settings.project_root.parent
    configured_workflow_path = settings.workflow_md_path
    if configured_workflow_path is None and settings.workflow_variant == "community":
        configured_workflow_path = workspace_root / "workflow" / "COMMUNITY_CONTENT_WORKFLOW.md"
    formal_workflow_path = resolve_formal_workflow_path(
        settings.project_root,
        configured_path=configured_workflow_path,
    )
    project_config = load_project_config(
        settings.project_root,
        workflow_variant=settings.workflow_variant,
    )
    workflow_snapshot = compile_workflow_snapshot(
        formal_workflow_path,
        json.loads(section_map_path.read_text(encoding="utf-8")),
    )
    runtime = build_workflow_runtime(project_config, workflow_snapshot)
    authority = ActorAuthority(settings.authority_secret)
    legacy_gateway = UnifiedModelGateway(model_settings)
    router: ModelGatewayRouter | None = None
    store: StateStore | None = None
    safe_fill_adapter: Any | None = None
    geo_client: GeoClient | None = None
    geo_sync_outbox: GeoSyncOutbox | None = None
    cloud_transport = None
    directory_link_observer = None
    completed_task_observer = None
    operator_store = None
    operator_runner = None
    operator_service = None
    operator_decision_model = None
    operator_patch_model = None
    try:
        default_registry = build_default_model_registry(
            model_settings,
            credential_ref="TAX_AGENTS_MODEL_API_KEY",
            name=model_settings.model,
            provider="OpenAI 兼容服务",
        )
        model_settings_store = ModelSettingsStore(
            settings.model_settings_path
            or settings.project_root / "runtime" / "model_settings.json",
            default_registry=default_registry,
            credentials=os.environ,
            default_verified=True,
        )
        router = ModelGatewayRouter(
            legacy_gateway,
            os.environ,
            fallback_provider=_build_model_fallback_provider(model_settings_store),
        )
        store = StateStore(
            settings.db_path,
            artifact_root=settings.artifact_root,
            actor_authority=authority,
            migration_gate=migration_gate,
        )
        _report_suspected_interrupted_operations(store)
        if cloud_settings is None:
            safe_fill_adapter = build_safe_fill_adapter(settings)
            geo_client, geo_gateway = build_geo_gateway(settings)
        else:
            cloud_transport = build_cloud_transport(cloud_settings, artifact_root=settings.artifact_root)
            safe_fill_adapter = cloud_transport.adapter
            if cloud_settings.geo_device_id is not None:
                from tax_agents.outbound_geo import OutboundGeoClient
                geo_client = OutboundGeoClient(
                    cloud_transport.queue, target_client_id=cloud_settings.geo_device_id,
                    telemetry_store=cloud_transport.telemetry, asset_store=cloud_transport.assets,
                    max_response_bytes=settings.geo_max_response_bytes,
                    source_policy_enabled=cloud_settings.geo_source_policy_enabled,
                    curated=cloud_transport.curated,
                )
                geo_gateway = GeoGateway(geo_client)
            else:
                geo_client, geo_gateway = None, None
        geo_sync_outbox, geo_sync_dispatcher = build_geo_sync(
            settings,
            geo_client,
        )
        geo_status_provider = (
            geo_client.status
            if geo_client is not None
            else lambda: {
                "service": "offline",
                "service_id": "geo-engine",
                "identity_verified": False,
                "error_code": "GEO_NOT_CONFIGURED",
            }
        )
        service_registry = build_service_registry(
            settings,
            assistant_status_provider=safe_fill_adapter.status,
            geo_status_provider=geo_status_provider,
        )
        media_renderer = None
        if cloud_settings is not None:
            if cloud_settings.media_device_id is None:
                raise ValueError("cloud startup requires a dedicated registered media device")
            from tax_agents.outbound_media import OutboundMediaRenderer
            media_renderer = OutboundMediaRenderer(
                cloud_transport.queue, target_client_id=cloud_settings.media_device_id,
                asset_store=cloud_transport.assets, asset_root=settings.artifact_root,
            )
        executors = build_stage_executors(
            runtime=runtime,
            router=router,
            state_store=store,
            asset_root=settings.artifact_root,
            safe_fill_adapter=safe_fill_adapter,
            media_renderer=media_renderer,
            actor_context_provider=lambda: authority.issue(
                "tool:safe-fill", "tool"
            ),
        )
        work_metrics_provider = None
        if settings.workflow_variant != "community":
            work_metrics_provider = _build_work_metrics_provider(
                cloud_transport.data_client if cloud_transport is not None else None
            )

        def _scoped_publication_history() -> dict[str, Any]:
            current = store.get_current_task()
            if current is None:
                return build_publication_history(None)
            return build_publication_history(
                store,
                profile_id=current.get("profile_id"),
                execution_group=current.get("execution_group"),
            )

        service = ControlService(
            store,
            runtime,
            executors,
            actor_authority=authority,
            user_actor_id="user:local-owner",
            model_settings_store=model_settings_store,
            model_gateway_router=router,
            model_credentials_path=model_credentials_path,
            legacy_model_info={
                "profile_id": "default",
                "profile_name": model_settings.model,
                "provider": "OpenAI 兼容服务",
                "model": model_settings.model,
            },
            publication_history_provider=_scoped_publication_history,
            browser_coordinator=safe_fill_adapter,
            work_metrics_provider=work_metrics_provider,
            review_metrics_provider=_build_review_metrics_provider(
                cloud_transport.data_client if cloud_transport is not None else None
            ),
            recent_growth_provider=(
                _build_recent_growth_provider(cloud_transport.data_client)
                if cloud_transport is not None else None
            ),
            migration_gate=migration_gate,
            media_recovery_renderer=media_renderer,
        )
        if cloud_transport is not None:
            service.dispatch_queue = cloud_transport.queue
            from tax_agents.execution_groups import (
                DEFAULT_GROUP, bind_execution_routing, catalog_from_records, normalize_group_id, role_status,
            )
            def dynamic_devices():
                devs, _ = catalog_from_records(cloud_transport.registry.records())
                return devs

            def dynamic_enabled():
                _, en = catalog_from_records(cloud_transport.registry.records())
                return en

            def online_devices():
                devs = dynamic_devices()
                ids = [device for group in devs.values() for device in group.values()]
                return {device: bool(cloud_transport.telemetry.get(device)["online"]) for device in ids}

            def group_for_task(task_id: str):
                try:
                    return store.get_task(task_id).get("execution_group")
                except KeyError:
                    return None

            class _DynamicMapping(Mapping):
                def __init__(self, provider):
                    self._provider = provider
                def get(self, k, default=None):
                    return self._provider().get(k, default)
                def __getitem__(self, k):
                    return self._provider()[k]
                def __contains__(self, k):
                    return k in self._provider()
                def __iter__(self):
                    return iter(self._provider())
                def __len__(self):
                    return len(self._provider())
                def __bool__(self):
                    return True
                def items(self):
                    return self._provider().items()
                def values(self):
                    return self._provider().values()
                def keys(self):
                    return self._provider().keys()

            bind_execution_routing(
                (cloud_transport.adapter, geo_client, cloud_transport.data_client, media_renderer),
                devices_by_group=_DynamicMapping(dynamic_devices),
                enabled=_DynamicMapping(dynamic_enabled),
                online_provider=online_devices,
                group_for_task=group_for_task,
            )

            def execution_status(requested_group: str | None = None):
                current = store.get_current_task()
                group = requested_group or (current.get("execution_group") if isinstance(current, dict) else DEFAULT_GROUP)
                group = normalize_group_id(group)
                cur_devs = dynamic_devices()
                cur_en = dynamic_enabled()
                cur_online = online_devices()
                active_leases = cloud_transport.queue.active_leases()

                # Jobs active scoped to this group's devices
                group_dev_ids = set(cur_devs.get(group, {}).values())
                group_active_leases = {d: lease for d, lease in active_leases.items() if d in group_dev_ids}

                # Query browser status from telemetry of this group's browser device
                browser_device_id = cur_devs.get(group, {}).get("browser")
                browser_raw_telemetry = cloud_transport.telemetry.get(browser_device_id) if browser_device_id else None
                is_worker_online = cur_online.get(browser_device_id, False)

                # Telemetry payload contains 'browser_status' directly inside telemetry dict
                t_dict = (browser_raw_telemetry or {}).get("telemetry") or {}
                b_stat = t_dict.get("browser_status")

                if not is_worker_online:
                    browser_info = {"status": "offline", "state": "offline"}
                elif not b_stat:
                    browser_info = {"status": "offline", "state": "offline"}
                else:
                    browser_info = b_stat

                geo_state = geo_client.status() if geo_client is not None and hasattr(geo_client, "status") else None
                data_state = cloud_transport.data_client.status() if cloud_transport.data_client is not None else None
                base_status = {
                    "service": "online" if is_worker_online else "offline",
                    "browser": browser_info,
                    "jobs": {"active": len(group_active_leases), "pending": 0},
                }
                if browser_raw_telemetry and "received_at" in browser_raw_telemetry:
                    base_status["last_seen"] = browser_raw_telemetry["received_at"]

                return {
                    **base_status,
                    "execution_group": group,
                    "roles": role_status(
                        cur_devs, cur_en, cur_online, group=group,
                        browser_status=base_status, geo_status=geo_state,
                        active_leases_by_device=group_active_leases,
                    ),
                    "data_status": data_state,
                }
            assistant_status_provider = execution_status
            def cloud_ensure_browser(execution_group: str | None = None):
                return cloud_transport.adapter.execute_action(
                    "ensure_browser", {}, execution_group=execution_group,
                )
            browser_starter_callable = cloud_ensure_browser
        else:
            assistant_status_provider = safe_fill_adapter.status
            browser_starter_callable = (
                safe_fill_adapter.start_browser
                if settings.browser_execution_enabled
                else None
            )
        deployment_gate = (
            CloudWriteGate(cloud_settings.queue_path.parent / "deployment-mode.json")
            if cloud_settings is not None
            else None
        )
        if settings.operator_enabled:
            from tax_agents.operator_runner import OperatorRunner
            from tax_agents.operator_service import OperatorService
            from tax_agents.operator_store import OperatorStore
            from tax_agents.operator_tools import OperatorToolExecutor

            operator_store = OperatorStore(settings.db_path, migration_gate=migration_gate)
            support = None
            if cloud_transport is not None:
                support = cloud_transport.support_client
            else:
                from tax_agents.operator_support import LocalOperatorSupport

                support = LocalOperatorSupport(project_root=settings.project_root)
            operator_service = OperatorService(
                store=operator_store, control=service, support=support
            )
            service.set_operator_arbiter(operator_store.active_task_owner)
            operator_tools = OperatorToolExecutor(
                store=operator_store, service=service, support=support
            )
            from tax_agents.operator_decision import build_operator_decision_model
            from tax_agents.operator_patch import build_patch_proposal_model

            operator_decision_model = build_operator_decision_model(model_settings, timeout_seconds=20.0)
            operator_patch_model = build_patch_proposal_model(model_settings, timeout_seconds=90.0)
            operator_runner = OperatorRunner(
                store=operator_store,
                service=service,
                tools=operator_tools,
                lease_owner=f"operator-{secrets.token_hex(4)}",
                decision_model=operator_decision_model,
                patch_model=operator_patch_model,
                deployment_mode=(
                    (lambda: deployment_gate.mode)
                    if deployment_gate is not None
                    else None
                ),
            )
            operator_runner.start()
        elif settings.workflow_variant != "community":
            # 先部署只读兼容结构：功能关闭时不注册 API/runner，但 schema 已就位，
            # 后续启用不需要再做一次数据库迁移。
            from tax_agents.operator_store import OperatorStore

            operator_store = OperatorStore(settings.db_path, migration_gate=migration_gate)
        protected_routers = []
        if settings.workflow_variant != "community":
            from tax_agents.supplemental_search import configure_search
            from tax_agents.supplemental_search_api import (
                build_search_key_provider, create_supplemental_search_router,
            )
            from tax_agents.public_directory import PublicDirectoryService
            from tax_agents.public_directory_api import create_public_directory_router
            from tax_agents.public_directory_evidence import build_directory_observation_lookup
            from tax_agents.public_directory_link import (
                PublicDirectoryLinkService, build_directory_link_reader,
            )
            from tax_agents.public_directory_link_api import create_public_directory_link_router

            configure_search(build_search_key_provider(model_settings_store))
            protected_routers.append(create_supplemental_search_router())
            source_library_enabled = cloud_settings.geo_source_policy_enabled if cloud_settings else None

            def directory_geo_read(path, query_items=()):
                if geo_gateway is None:
                    raise ValueError("GEO服务尚未配置，无法关联观测证据")
                response = geo_gateway.forward("GET", path, query_items=query_items)
                if response.status_code != 200:
                    raise ValueError("GEO证据读取未成功，请在模型诊断中核对原记录")
                if source_library_enabled:
                    from tax_agents.geo_source_reader import mark_verified_source_response
                    return mark_verified_source_response(response)
                return json.loads(response.body)

            directory_root = os.environ.get("TAX_AGENTS_PUBLIC_DIRECTORY_ROOT", "").strip()
            directory_service = PublicDirectoryService(
                settings.db_path.parent / "public_directory.db",
                config_path=settings.project_root / "config" / "public_directory.json",
                publication_root=Path(directory_root) if directory_root else None,
            )
            protected_routers.append(create_public_directory_router(
                directory_service,
                task_lookup=service.get_task_view,
                observation_lookup=build_directory_observation_lookup(
                    directory_geo_read, source_library_enabled=source_library_enabled,
                ),
            ))
            directory_link_gate = (
                CloudWriteGate(cloud_settings.queue_path.parent / "deployment-mode.json")
                if cloud_settings else None
            )
            can_read_directory_link = lambda: directory_link_gate is None or directory_link_gate.mode == "active"
            directory_read_scheduler = getattr(geo_client, "read_scheduler", None)
            directory_link_read = build_directory_link_reader(
                directory_geo_read, can_read=can_read_directory_link, read_scheduler=directory_read_scheduler,
            )
            directory_link_service = PublicDirectoryLinkService(
                settings.db_path.parent / "public_directory_link.db", directory=directory_service,
                task_lookup=service.get_task_view, geo_reader=directory_link_read,
                source_library_enabled=source_library_enabled,
            )
            protected_routers.append(create_public_directory_link_router(directory_link_service))
            directory_link_observer = _build_directory_link_observer(
                directory_link_service, can_read_directory_link, directory_read_scheduler, cloud_settings, cloud_transport,
            )
            completed_task_observer = directory_link_service.sync_task
        try:
            from tax_agents.knowledge.kb_router import kb_router

            protected_routers.append(kb_router)
        except Exception as exc:
            import logging

            if cloud_settings is not None:
                raise RuntimeError("cloud knowledge router failed to load") from exc
            logging.getLogger("tax_agents.server").warning(
                "知识库子路由加载失败（跳过）: %s", exc
            )

        try:
            if cloud_transport is not None:
                from tax_agents.outbound_data import create_outbound_data_router
                data_router = create_outbound_data_router(cloud_transport.data_client)
            elif settings.workflow_variant != "community":
                from tax_agents.analytics.data_router import data_router
            else:
                data_router = None

            if data_router is not None:
                protected_routers.append(data_router)
        except Exception as exc:
            import logging

            if cloud_settings is not None:
                raise RuntimeError("cloud analytics router failed to load") from exc
            logging.getLogger("tax_agents.server").warning(
                "数据系统子路由加载失败（跳过）: %s", exc
            )

        app = create_app(
            service,
            api_token=settings.api_token,
            mcp_api_token=settings.mcp_api_token,
            session_token=session_token,
            geo_submission_token=settings.geo_internal_token or None,
            session_bootstrap_mode=settings.session_bootstrap_mode,
            gateway_auth=cloud_transport.gateway_auth if cloud_transport else None,
            outbound_router=cloud_transport.router if cloud_transport else None,
            asset_stream_authorizer=cloud_transport.authorize_asset_stream if cloud_transport else None,
            archive_stream_authorizer=(cloud_transport.archive_transfer.authorize_upload
                if cloud_transport and cloud_transport.archive_transfer else None),
            frontend_root=cloud_settings.frontend_root if cloud_settings else None,
            deployment_gate=deployment_gate,
            migration_gate=migration_gate,
            allowed_hosts=settings.allowed_hosts,
            cors_origins=settings.cors_origins,
            max_body_bytes=settings.max_body_bytes,
            rate_limit_per_minute=settings.rate_limit_per_minute,
            browser_starter=browser_starter_callable,
            workflow_variant=settings.workflow_variant,
            platform_harvest_enabled=(
                cloud_transport is not None or settings.browser_execution_enabled
            ),
            assistant_status_provider=assistant_status_provider,
            assistant_jobs_provider=safe_fill_adapter.list_jobs,
            protected_routers=tuple(protected_routers),
            geo_gateway=geo_gateway,
            service_registry=service_registry,
            geo_sync_outbox=geo_sync_outbox,
            geo_sync_dispatcher=geo_sync_dispatcher,
            geo_auto_sync_project_id=settings.geo_auto_sync_project_id,
            completed_task_observer=completed_task_observer,
            operator_service=operator_service,
        )

        if cloud_transport is not None:
            app.state.device_registry = cloud_transport.registry
            app.state.execution_group_store = cloud_transport.registry.store
            app.state.telemetry_store = cloud_transport.telemetry
            app.state.dispatch_queue = cloud_transport.queue

        # Anonymous local bootstrap must see the real socket peer. Every cloud
        # deployment must use authenticated mode, including loopback proxies.
        uvicorn.run(app, host=settings.host, port=settings.port, proxy_headers=False)
    finally:
        if operator_runner is not None:
            operator_runner.stop()
        if operator_decision_model is not None:
            operator_decision_model.close()
        if operator_patch_model is not None:
            operator_patch_model.close()
        if directory_link_observer is not None:
            directory_link_observer.stop()
        try:
            if router is not None:
                router.close()
        finally:
            try:
                legacy_gateway.close()
            finally:
                try:
                    if geo_sync_outbox is not None:
                        geo_sync_outbox.close()
                finally:
                    try:
                        if operator_store is not None:
                            operator_store.close()
                    finally:
                        try:
                            if store is not None:
                                store.close()
                        finally:
                            try:
                                if safe_fill_adapter is not None:
                                    safe_fill_adapter.close()
                            finally:
                                try:
                                    if geo_client is not None:
                                        geo_client.close()
                                finally:
                                    if cloud_transport is not None:
                                        cloud_transport.close()



__all__ = [
    "ServerSettings",
    "build_safe_fill_adapter",
    "build_geo_gateway",
    "build_geo_sync",
    "build_service_registry",
    "build_stage_executors",
    "load_local_environment",
    "load_server_settings",
    "main",
]


if __name__ == "__main__":
    main()
