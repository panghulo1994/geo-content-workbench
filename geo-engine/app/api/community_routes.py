"""Local observation and content sync; no account or automation routes."""

import json
from uuid import uuid4

from fastapi import Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from app.db.connection import connect, utc_now
from app.models.schemas import (
    ContentBindingRequest, ContentSyncEvent, EvidenceUpdate, ProjectCreate,
    RecordKind, TemplateCreate, TestRunCreate, WorkspaceRecordCreate,
)
from app.services.content_bridge import attach_preview_receipt, verify_bridge_access, verify_preview_receipt
from app.services.content_sync import (
    CONTRACT_VERSION, bind_content_task, build_content_sync_plan,
    import_content_sync_plan, list_content_bindings, list_content_inbox,
)
from app.services.records import (
    archive_record_version, build_test_metadata, ensure_related_records, execution_event,
    get_project, get_record, get_template, insert_record, list_records,
    serialize_project, serialize_template, validate_diagnostic_outcomes, validate_record_metadata,
)
from app.services.measurement_purpose import is_measurement
from app.services.reports import get_overview_report
from app.services.templates_projects import create_project, create_template


def register_routes(router, database_file, _upload_dir, *, geo_bridge_api_token,
                    geo_bridge_allowed_hosts, geo_bridge_receipt_ttl_seconds):
    def require_bridge(request: Request, token: str | None = Header(None, alias="X-GEO-Bridge-Token")):
        verify_bridge_access(request_host=request.headers.get("host", ""), provided_token=token,
                             configured_token=geo_bridge_api_token, allowed_hosts=geo_bridge_allowed_hosts)

    bridge = [Depends(require_bridge)]
    project = "/projects/{project_id}"
    integration = project + "/integrations/content"

    @router.get("/integrations/content/health", dependencies=bridge)
    def integration_health():
        return {"service": "online", "service_id": "geo-engine", "contract_version": CONTRACT_VERSION}

    @router.get("/templates")
    def templates():
        with connect(database_file) as db:
            return [serialize_template(row) for row in db.execute("SELECT * FROM templates ORDER BY created_at DESC")]

    @router.post("/templates", status_code=201)
    def add_template(payload: TemplateCreate):
        return create_template(database_file, **payload.model_dump())

    @router.get("/projects")
    def projects():
        with connect(database_file) as db:
            return [serialize_project(row, database_file) for row in db.execute("SELECT * FROM projects ORDER BY id DESC")]

    @router.post("/projects", status_code=201)
    def add_project(payload: ProjectCreate):
        return create_project(database_file, **payload.model_dump())

    @router.get(project + "/records")
    def records(project_id: int, kind: RecordKind | None = None):
        get_project(database_file, project_id)
        return list_records(database_file, project_id, kind)

    @router.post(project + "/records", status_code=201)
    def add_record(project_id: int, payload: WorkspaceRecordCreate):
        selected = get_project(database_file, project_id)
        if payload.kind != "question" or is_measurement(payload.metadata):
            raise HTTPException(422, "社区版在此仅登记普通复测问题")
        ensure_related_records(database_file, project_id, payload.relations)
        metadata = validate_record_metadata(selected, payload.kind, payload.metadata, payload.body)
        return insert_record(database_file, project_id, payload.kind, payload.title, payload.body,
                             payload.status, metadata, payload.relations)

    @router.get("/records/{record_id}")
    def record(record_id: int):
        return get_record(database_file, record_id)

    @router.post(project + "/test-runs", status_code=201)
    def add_test_run(project_id: int, payload: TestRunCreate):
        selected = get_project(database_file, project_id)
        template = get_template(database_file, selected["template_id"])
        question = get_record(database_file, payload.question_id)
        if question["project_id"] != project_id or question["kind"] != "question" or is_measurement(question["metadata"]):
            raise HTTPException(422, "测试必须关联当前项目的普通问题")
        policy = template["test_policy"]
        metadata = build_test_metadata(question, model_name=payload.model_name,
                                       max_questions=payload.max_questions or policy["default_max_questions"],
                                       manual_review_required=policy["manual_review_required"],
                                       batch_id=uuid4().hex, batch_name="人工观测", round_number=1,
                                       batch_index=1, batch_size=1)
        metadata["observation_source"] = "manual"
        return insert_record(database_file, project_id, "diagnostic", f'{payload.model_name} / {question["title"]}',
                             "", "queued", metadata, [payload.question_id])

    @router.put("/test-runs/{record_id}/evidence")
    def save_evidence(record_id: int, payload: EvidenceUpdate):
        validate_diagnostic_outcomes(payload.outcomes)
        if not payload.answer.strip() or (payload.outcomes.cited_as_source and not payload.sources):
            raise HTTPException(422, "需填写回答；确认为引用时还须填写来源")
        if payload.evidence_reference:
            raise HTTPException(422, "社区版不接受服务器文件引用")
        with connect(database_file) as db:
            db.execute("BEGIN IMMEDIATE")
            current = get_record(database_file, record_id, connection=db)
            metadata = current["metadata"]
            if current["kind"] != "diagnostic" or metadata.get("observation_source") != "manual":
                raise HTTPException(422, "只能为社区版人工记录登记证据")
            evidence = payload.model_dump(exclude={"evidence_reference"})
            evidence.update(evaluation_source="manual", answer=payload.answer.strip(),
                            tested_at=payload.tested_at or utc_now())
            archive_record_version(db, current)
            metadata["evidence"] = evidence
            metadata.setdefault("execution_events", []).append(execution_event("evidence_saved"))
            status = "completed" if payload.manual_review == "confirmed" else "waiting_human"
            db.execute("UPDATE workspace_records SET body=?, metadata=?, status=?, version=version+1 WHERE id=?",
                       (evidence["answer"], json.dumps(metadata, ensure_ascii=False), status, record_id))
            return get_record(database_file, record_id, connection=db)

    @router.get(project + "/reports/overview")
    def overview(project_id: int):
        get_project(database_file, project_id)
        return get_overview_report(database_file, project_id)

    @router.put(integration + "/bindings/{source_task_id}", dependencies=bridge)
    def put_binding(project_id: int, source_task_id: str, payload: ContentBindingRequest):
        return bind_content_task(database_file, project_id=project_id, source_system=payload.source_system,
                                 source_task_id=source_task_id)

    @router.get(integration + "/bindings", dependencies=bridge)
    def bindings(project_id: int):
        return list_content_bindings(database_file, project_id=project_id)

    @router.get(integration + "/inbox", dependencies=bridge)
    def inbox(project_id: int):
        return list_content_inbox(database_file, project_id=project_id)

    def sync_plan(project_id: int, payload: ContentSyncEvent):
        return build_content_sync_plan(database_file, project_id=project_id,
                                       event=payload.model_dump(exclude={"confirmed", "preview_receipt"}))

    @router.post(integration + "/events/preview", dependencies=bridge)
    def preview_event(project_id: int, payload: ContentSyncEvent):
        return attach_preview_receipt(sync_plan(project_id, payload), project_id=project_id,
                                      secret=geo_bridge_api_token, ttl_seconds=geo_bridge_receipt_ttl_seconds)

    @router.post(integration + "/events/import", dependencies=bridge)
    def import_event(project_id: int, payload: ContentSyncEvent):
        if not payload.confirmed:
            raise HTTPException(409, "必须明确确认后才能导入 GEO 数据库")
        plan = sync_plan(project_id, payload)
        verify_preview_receipt(plan, project_id=project_id, secret=geo_bridge_api_token,
                               receipt=payload.preview_receipt)
        result = import_content_sync_plan(database_file, project_id=project_id, plan=plan, schedule_automation=False)
        return JSONResponse(status_code=201 if result["created_count"] else 200, content=result)
