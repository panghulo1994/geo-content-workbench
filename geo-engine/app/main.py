import os
from pathlib import Path
from collections.abc import Collection
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.db.connection import connect, ensure_column, utc_now
from app.db.migration import apply_migrations, initialize_database
from app.models.schemas import (
    DiagnosticOutcomes,
    EvidenceSource,
    EvidenceUpdate,
    ManualReview,
    ProjectCreate,
    ProjectUpdate,
    RecordEdit,
    RecordKind,
    RecordStatus,
    RecordStatusUpdate,
    TemplateCreate,
    TemplateField,
    TemplateUpdate,
    TestBatchCreate,
    TestPolicy,
    TestRunCreate,
    WorkspaceRecordCreate,
)
from app.services.records import (
    DIAGNOSTIC_TRANSITIONS,
    OUTCOME_KEYS,
    build_test_metadata,
    diagnostic_evidence_state,
    ensure_project_exists,
    ensure_related_records,
    execution_event,
    get_project,
    get_record,
    get_template,
    has_complete_evidence,
    insert_record,
    mark_dependents_stale,
    optional_text,
    require_enum,
    require_text,
    serialize_project,
    serialize_record,
    serialize_template,
    status_event_name,
    stop_unfinished_batch_records,
    validate_diagnostic_outcomes,
    validate_fact_metadata,
    validate_number,
    validate_optional_date,
    validate_optional_datetime,
    validate_optional_url,
    validate_record_metadata,
    validate_required_date,
    validate_string_list,
)
from app.services.content_bridge import verify_bridge_access


def create_app(
    database_path: str | None = None,
    *,
    geo_bridge_api_token: str | None = None,
    geo_bridge_allowed_hosts: Collection[str] | None = None,
    geo_bridge_receipt_ttl_seconds: int = 300,
    allow_unauthenticated_local_api: bool | None = None,
) -> FastAPI:
    database_file = Path(database_path or os.getenv("GEO_DATABASE_PATH", "geo.db"))
    database_file.parent.mkdir(parents=True, exist_ok=True)
    initialize_database(database_file)

    upload_dir = database_file.parent / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)

    app = FastAPI(title="通用 GEO 工作台")
    from app.services.execution_context import execution_database

    @app.middleware("http")
    async def bind_execution_database(request, call_next):
        with execution_database(database_file):
            return await call_next(request)

    app.mount("/uploads", StaticFiles(directory=upload_dir), name="uploads")

    api_router = APIRouter(prefix="/api")
    configured_bridge_token = (
        os.getenv("GEO_BRIDGE_API_TOKEN", "")
        if geo_bridge_api_token is None
        else geo_bridge_api_token
    )
    if geo_bridge_allowed_hosts is None:
        raw_allowed_hosts = os.getenv("GEO_BRIDGE_ALLOWED_HOSTS", "")
        configured_bridge_hosts = (
            {item.strip() for item in raw_allowed_hosts.split(",") if item.strip()}
            if raw_allowed_hosts
            else {"localhost", "127.0.0.1", "[::1]"}
        )
    else:
        configured_bridge_hosts = set(geo_bridge_allowed_hosts)

    if allow_unauthenticated_local_api is None:
        raw_dev_override = os.getenv("GEO_ALLOW_UNAUTHENTICATED_LOCAL_API", "")
        normalized_dev_override = raw_dev_override.strip().casefold()
        if normalized_dev_override not in {"", "0", "false", "1", "true"}:
            raise ValueError(
                "GEO_ALLOW_UNAUTHENTICATED_LOCAL_API 必须是 0/1/false/true"
            )
        allow_local_without_auth = normalized_dev_override in {"1", "true"}
    elif isinstance(allow_unauthenticated_local_api, bool):
        allow_local_without_auth = allow_unauthenticated_local_api
    else:
        raise ValueError("allow_unauthenticated_local_api 必须是布尔值")

    if configured_bridge_token or not allow_local_without_auth:
        @app.middleware("http")
        async def require_internal_api_access(
            request: Request,
            call_next,
        ):
            protected_path = (
                request.url.path == "/api"
                or request.url.path.startswith("/api/")
                or request.url.path == "/uploads"
                or request.url.path.startswith("/uploads/")
            )
            if protected_path:
                try:
                    verify_bridge_access(
                        request_host=request.headers.get("host", ""),
                        provided_token=request.headers.get("X-GEO-Bridge-Token"),
                        configured_token=configured_bridge_token,
                        allowed_hosts=configured_bridge_hosts,
                    )
                except HTTPException as exc:
                    return JSONResponse(
                        status_code=exc.status_code,
                        content={"detail": exc.detail},
                        headers=exc.headers,
                    )
            return await call_next(request)

    variant = os.getenv("GEO_WORKFLOW_VARIANT", "standard")
    if variant == "community":
        from app.api.community_routes import register_routes
    elif variant == "standard":
        from app.api.routes import register_routes
    else:
        raise ValueError("Unsupported GEO_WORKFLOW_VARIANT")
    register_routes(
        api_router,
        database_file,
        upload_dir,
        geo_bridge_api_token=configured_bridge_token,
        geo_bridge_allowed_hosts=configured_bridge_hosts,
        geo_bridge_receipt_ttl_seconds=geo_bridge_receipt_ttl_seconds,
    )
    if variant == "standard":
        from app.api.industry_baseline_routes import register_industry_baseline_routes
        from app.api.upgrade_routes import register_upgrade_routes

        register_industry_baseline_routes(api_router, database_file)
        register_upgrade_routes(api_router, database_file)
    app.include_router(api_router)

    @app.get("/", include_in_schema=False)
    def workspace_homepage() -> HTMLResponse:
        return HTMLResponse(
            """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>GEO Engine</title></head><body style="font-family:system-ui;margin:3rem;max-width:48rem">
<h1>GEO Content Workbench</h1><p>This service stores GEO questions, observations, and supporting evidence.</p>
<p>Open the configured workbench interface to manage projects and review results.</p>
</body></html>""",
            headers={"Cache-Control": "no-store"},
        )

    return app
