import json
import math
import re
from contextlib import nullcontext
from datetime import date, datetime
from pathlib import Path
from sqlite3 import Connection
from typing import Any
from urllib.parse import parse_qsl, urlsplit
from fastapi import HTTPException

from app.db.connection import ExecutionMode, connect, get_execution_mode, resolve_execution_mode, utc_now
from app.models.schemas import (
    DiagnosticOutcomes,
    RecordKind,
    RecordStatus,
    TestPolicy,
)
from app.services.fact_change_bridge import propagate_fact_change_staleness
from app.services.source_quality import classify_sources

OUTCOME_KEYS = {
    "query_succeeded",
    "web_search_enabled",
    "content_retrieved",
    "cited_as_source",
    "brand_mentioned",
    "fact_accuracy",
    "candidate_recommendation",
    "final_recommendation",
}

DIAGNOSTIC_TRANSITIONS = {
    "queued": {"running", "stopped"},
    "running": {"waiting_human", "completed", "failed", "stopped"},
    "waiting_human": {"running", "stopped"},
    "draft": {"queued", "stopped"},
}

_SENSITIVE_URL_KEY_PARTS = frozenset(
    {
        "apikey",
        "auth",
        "authorization",
        "code",
        "cookie",
        "credential",
        "key",
        "password",
        "secret",
        "session",
        "sig",
        "signature",
        "token",
    }
)


def _url_key_parts(key: str) -> set[str]:
    with_camel_boundaries = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key)
    return {
        part.casefold()
        for part in re.split(r"[^A-Za-z0-9]+", with_camel_boundaries)
        if part
    }


def validate_public_url(value: Any, label: str, *, maximum: int = 1000) -> str:
    if not isinstance(value, str):
        raise HTTPException(status_code=422, detail=f"字段必须是链接：{label}")
    text = value.strip()
    if not text or len(text) > maximum:
        raise HTTPException(status_code=422, detail=f"字段必须是链接：{label}")
    try:
        parsed = urlsplit(text)
    except ValueError:
        raise HTTPException(
            status_code=422, detail=f"字段必须是公开链接：{label}"
        ) from None
    if (
        parsed.scheme.casefold() not in {"http", "https"}
        or parsed.hostname is None
        or parsed.username is not None
        or parsed.password is not None
        or bool(parsed.fragment)
    ):
        raise HTTPException(status_code=422, detail=f"字段必须是公开链接：{label}")
    if any(
        _url_key_parts(key) & _SENSITIVE_URL_KEY_PARTS
        for key, _ in parse_qsl(parsed.query, keep_blank_values=True)
    ):
        raise HTTPException(status_code=422, detail=f"字段必须是公开链接：{label}")
    return text


def execution_event(
    event: str,
    from_status: str | None = None,
    to_status: str | None = None,
    reason: str = "",
    **details: Any,
) -> dict[str, Any]:
    record: dict[str, Any] = {"event": event, "at": utc_now()}
    if from_status is not None:
        record["from_status"] = from_status
    if to_status is not None:
        record["to_status"] = to_status
    if reason:
        record["reason"] = reason
    record.update({key: value for key, value in details.items() if value is not None})
    return record


def build_test_metadata(
    question: dict,
    *,
    model_name: str,
    max_questions: int,
    manual_review_required: bool,
    batch_id: str,
    batch_name: str,
    round_number: int,
    batch_index: int,
    batch_size: int,
) -> dict[str, Any]:
    return {
        "model_name": model_name.strip(),
        "max_questions": max_questions,
        "manual_review_required": manual_review_required,
        "batch_id": batch_id,
        "batch_name": batch_name,
        "round_number": round_number,
        "batch_index": batch_index,
        "batch_size": batch_size,
        "evidence": None,
        "is_stale": False,
        "question_snapshot": {
            "id": question["id"],
            "title": question["title"],
            "body": question["body"],
            "metadata": question["metadata"],
            "version": question["version"],
        },
        "execution_events": [execution_event("created", to_status="queued")],
    }


def status_event_name(current_status: str, next_status: str) -> str:
    if current_status == "waiting_human" and next_status == "running":
        return "resumed"
    if next_status == "running":
        return "started"
    return next_status


def stop_unfinished_batch_records(
    connection: Any,
    stopped_record: dict,
    reason: str,
) -> None:
    batch_id = stopped_record["metadata"].get("batch_id")
    if not batch_id:
        return
    rows = connection.execute(
        """
        SELECT id, status, metadata FROM workspace_records
        WHERE project_id = ? AND kind = 'diagnostic' AND id != ?
        """,
        (stopped_record["project_id"], stopped_record["id"]),
    ).fetchall()
    for row in rows:
        metadata = json.loads(row["metadata"])
        if metadata.get("batch_id") != batch_id:
            continue
        if row["status"] not in {"draft", "queued", "running", "waiting_human"}:
            continue
        metadata["execution_events"] = metadata.get("execution_events", [])
        metadata["execution_events"].append(
            execution_event(
                "stopped",
                from_status=row["status"],
                to_status="stopped",
                reason=f"同批测试已停止：{reason}",
            )
        )
        connection.execute(
            "UPDATE workspace_records SET status = 'stopped', metadata = ? WHERE id = ?",
            (json.dumps(metadata, ensure_ascii=False), row["id"]),
        )


def has_complete_evidence(metadata: dict[str, Any]) -> bool:
    evidence = metadata.get("evidence") or {}
    outcomes = evidence.get("outcomes") or {}
    if not str(evidence.get("answer") or "").strip() or not OUTCOME_KEYS.issubset(outcomes):
        return False
    if outcomes.get("cited_as_source") is True and not evidence.get("sources"):
        return False
    if metadata.get("manual_review_required", True):
        return evidence.get("manual_review") in {"confirmed", "rejected"}
    return True


def diagnostic_evidence_state(status_value: str, metadata: dict[str, Any]) -> str:
    if metadata.get("is_stale"):
        return "stale"
    evidence = metadata.get("evidence") or {}
    if not evidence:
        return "missing"
    if evidence.get("manual_review") == "rejected":
        return "rejected"
    if (
        status_value == "completed"
        and evidence.get("manual_review") == "confirmed"
        and has_complete_evidence(metadata)
    ):
        return "confirmed"
    return "pending"


def validate_diagnostic_outcomes(outcomes: DiagnosticOutcomes) -> None:
    values = outcomes.model_dump()
    query_dependent = {
        "web_search_enabled",
        "content_retrieved",
        "cited_as_source",
        "brand_mentioned",
        "fact_accuracy",
        "candidate_recommendation",
        "final_recommendation",
    }
    if any(values[key] for key in query_dependent) and not values["query_succeeded"]:
        raise HTTPException(status_code=422, detail="确认查询成功后才能记录检索或推荐结果")
    if values["cited_as_source"] and not values["content_retrieved"]:
        raise HTTPException(status_code=422, detail="确认检索到内容后才能标记列为来源")
    if values["final_recommendation"] and not values["brand_mentioned"]:
        raise HTTPException(status_code=422, detail="确认提及主体后才能标记进入最终推荐")
    if values["final_recommendation"] and not values["candidate_recommendation"]:
        raise HTTPException(status_code=422, detail="确认进入候选推荐后才能标记进入最终推荐")


def get_template(database_file: Path, template_id: str) -> dict:
    with connect(database_file) as connection:
        row = connection.execute(
            """
            SELECT id, name, fact_fields, compliance_rules, test_policy, status, version
            FROM templates WHERE id = ?
            """,
            (template_id,),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=422, detail="模板不存在")
    return serialize_template(row)


def get_project(database_file: Path, project_id: int) -> dict:
    with connect(database_file) as connection:
        row = connection.execute(
            """
            SELECT id, name, template_id, objective, audience, fact_fields, compliance_rules, status, version
            FROM projects WHERE id = ?
            """,
            (project_id,),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="项目不存在")
    return serialize_project(row, database_file)


def get_record(database_file: Path, record_id: int, *, connection: Connection | None = None) -> dict:
    """Read through a caller's transaction when supplied, including pending inserts."""
    with nullcontext(connection) if connection is not None else connect(database_file) as connection:
        row = connection.execute(
            """
            SELECT id, project_id, kind, title, body, status, metadata, relations, version, execution_mode, created_at
            FROM workspace_records WHERE id = ?
            """,
            (record_id,),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="记录不存在")
    return serialize_record(row)


def ensure_project_exists(database_file: Path, project_id: int) -> None:
    get_project(database_file, project_id)


def ensure_related_records(
    database_file: Path, project_id: int, record_ids: list[int], exclude_id: int | None = None
) -> None:
    if len(record_ids) != len(set(record_ids)):
        raise HTTPException(status_code=422, detail="关联记录不能重复")
    if exclude_id is not None and exclude_id in record_ids:
        raise HTTPException(status_code=422, detail="记录不能关联自身")
    for record_id in record_ids:
        record = get_record(database_file, record_id)
        if record["project_id"] != project_id:
            raise HTTPException(status_code=422, detail="关联记录必须属于同一项目")


def validate_fact_metadata(project: dict, metadata: dict[str, Any]) -> None:
    for field in project["fact_fields"]:
        key = field["key"]
        value = metadata.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            if field["required"]:
                raise HTTPException(status_code=422, detail=f"缺少必填事实字段：{field['label']}")
            continue
        field_type = field.get("field_type", "text")
        if field_type == "text":
            if not isinstance(value, str) or len(value.strip()) > 2000:
                raise HTTPException(status_code=422, detail=f"事实字段格式不正确：{field['label']}")
        elif field_type == "number":
            try:
                float(value)
            except (TypeError, ValueError):
                raise HTTPException(status_code=422, detail=f"事实字段必须是数字：{field['label']}") from None
        elif field_type == "date":
            if not isinstance(value, str):
                raise HTTPException(status_code=422, detail=f"事实字段必须是日期：{field['label']}")
            try:
                date.fromisoformat(value)
            except ValueError:
                raise HTTPException(status_code=422, detail=f"事实字段必须是日期：{field['label']}") from None
        elif field_type == "url":
            metadata[key] = validate_public_url(value, field["label"])


def validate_record_metadata(
    project: dict, kind: RecordKind, metadata: dict[str, Any], body: str
) -> dict[str, Any]:
    normalized = dict(metadata)
    if len(json.dumps(normalized, ensure_ascii=False).encode("utf-8")) > 50000:
        raise HTTPException(status_code=422, detail="业务字段内容过长")

    if kind == "fact":
        validate_fact_metadata(project, normalized)
        require_enum(
            normalized,
            "verification_status",
            "核验状态",
            {"pending", "verified", "rejected"},
        )
        validate_optional_url(normalized, "source_url", "来源链接")
        validate_optional_date(normalized, "verified_at", "核验日期")
    elif kind == "question":
        require_text(normalized, "keyword", "关键词", max_length=120)
        require_enum(
            normalized,
            "intent",
            "问题意图",
            {
                "information",
                "comparison",
                "recommendation",
                "brand",
                "fixed_baseline",
                "scenario",
                "risk",
                "source_discovery",
                "brand_awareness",
                "adaptive",
            },
        )
        require_enum(normalized, "priority", "优先级", {"high", "medium", "low"})
        validate_string_list(normalized, "target_models", "目标模型", max_items=20)
        optional_text(normalized, "subject", "评测主体", max_length=120)
        optional_text(normalized, "scenario", "应用场景", max_length=120)
        optional_text(normalized, "region", "地理区域", max_length=120)
        optional_text(normalized, "temporal", "时间跨度", max_length=120)
        optional_text(normalized, "cluster_id", "问题簇ID", max_length=120)
        if "core_benchmark" in normalized or "retest_trial_count" in normalized:
            from app.services.core_retest_sampling import question_trial_count

            question_trial_count(normalized)
        require_enum(
            normalized,
            "variant_type",
            "变体类型",
            {
                "fixed_baseline",
                "scenario",
                "risk",
                "comparison",
                "source_discovery",
                "brand_awareness",
                "adaptive",
            },
            default="fixed_baseline",
        ) if "variant_type" in normalized else None
        require_enum(
            normalized,
            "brand_mode",
            "品牌模式",
            {"neutral", "branded"},
            default="neutral",
        ) if "brand_mode" in normalized else None
        optional_text(normalized, "evaluation_goal", "评估目标", max_length=200)
        optional_text(normalized, "benchmark_role", "基准角色", max_length=120)
        require_enum(
            normalized,
            "audit_status",
            "审核状态",
            {"pending_review", "approved", "rejected"},
            default="pending_review",
        ) if "audit_status" in normalized else None
    elif kind == "prompt":
        require_enum(
            normalized,
            "purpose",
            "用途",
            {"analysis", "writing", "review", "repurpose"},
        )
        if not body.strip():
            raise HTTPException(status_code=422, detail="缺少必填字段：提示词内容")
    elif kind == "content":
        require_enum(
            normalized,
            "content_format",
            "内容形式",
            {"article", "short_video", "xhs", "faq", "fact_page"},
        )
        require_text(normalized, "target_channel", "目标渠道", max_length=120)
        require_enum(
            normalized,
            "review_status",
            "审核状态",
            {"draft", "pending", "approved", "rejected"},
        )
    elif kind == "publish":
        require_text(normalized, "channel", "发布渠道", max_length=120)
        optional_text(normalized, "account_name", "账号名称", max_length=120)
        require_enum(
            normalized,
            "receipt_status",
            "发布回执",
            {"pending", "submitted", "published", "failed"},
        )
        validate_optional_url(normalized, "published_url", "作品链接")
        validate_optional_datetime(normalized, "published_at", "发布时间")
    elif kind == "metric":
        require_text(normalized, "platform", "数据平台", max_length=120)
        require_enum(
            normalized,
            "metric_type",
            "指标类型",
            {
                "ai_retrieved",
                "ai_cited",
                "final_recommendation",
                "platform_exposure",
                "platform_views",
                "platform_plays",
                "platform_reads",
                "platform_likes",
                "platform_comments",
                "platform_shares",
                "platform_collects",
                "platform_followers",
                "platform_fans_gain",
                "platform_revenue",
                "consultations",
                "orders",
                "system_execution",
            },
        )
        validate_number(normalized, "metric_value", "指标值")
        validate_required_date(normalized, "measured_at", "统计日期")
        validate_optional_url(normalized, "source_url", "凭证链接")
    elif kind == "action":
        require_enum(
            normalized,
            "action_type",
            "行动类型",
            {"add_fact", "update_content", "retest", "publish", "follow_up", "manual_self_review"},
        )
        require_enum(normalized, "priority", "优先级", {"high", "medium", "low"})
        optional_text(normalized, "owner", "负责人", max_length=120)
        validate_optional_date(normalized, "due_date", "截止日期")
    elif kind == "attribution":
        require_text(normalized, "model_name", "分析模型名称", max_length=120)
        if "diagnostic_record_id" in normalized:
            val = normalized["diagnostic_record_id"]
            if not isinstance(val, int) or val <= 0:
                raise HTTPException(status_code=422, detail="诊断记录ID必须为正整数")
        optional_text(normalized, "model_bias_summary", "模型偏好总结", max_length=1000)

    return normalized


def require_text(
    metadata: dict[str, Any], key: str, label: str, *, max_length: int = 500
) -> str:
    value = metadata.get(key)
    if not isinstance(value, str) or not value.strip():
        raise HTTPException(status_code=422, detail=f"缺少必填字段：{label}")
    value = value.strip()
    if len(value) > max_length:
        raise HTTPException(status_code=422, detail=f"字段内容过长：{label}")
    metadata[key] = value
    return value


def optional_text(
    metadata: dict[str, Any], key: str, label: str, *, max_length: int = 500
) -> None:
    value = metadata.get(key)
    if value is None or value == "":
        metadata.pop(key, None)
        return
    if not isinstance(value, str):
        raise HTTPException(status_code=422, detail=f"字段格式不正确：{label}")
    value = value.strip()
    if not value:
        metadata.pop(key, None)
        return
    if len(value) > max_length:
        raise HTTPException(status_code=422, detail=f"字段内容过长：{label}")
    metadata[key] = value


def require_enum(
    metadata: dict[str, Any],
    key: str,
    label: str,
    allowed_values: set[str],
    *,
    default: str | None = None,
) -> None:
    """校验枚举字段。``default`` 非空时，字段缺失或为空字符串会被静默填充为
    该默认值而不是报"缺少必填字段"——`variant_type`/`brand_mode`/
    `audit_status` 等可选枚举字段的调用方一直在传这个参数，但此函数此前
    完全不接受它，导致但凡 question 记录的 metadata 里带上这三个键中任意
    一个就必定抛 ``TypeError``（而不是预期的 422 校验错误）。
    """
    value = metadata.get(key)
    if default is not None and (value is None or (isinstance(value, str) and not value.strip())):
        metadata[key] = default
        return
    value = require_text(metadata, key, label, max_length=80)
    if value not in allowed_values:
        raise HTTPException(status_code=422, detail=f"字段选项不正确：{label}")


def validate_string_list(
    metadata: dict[str, Any], key: str, label: str, *, max_items: int
) -> None:
    value = metadata.get(key, [])
    if not isinstance(value, list) or len(value) > max_items:
        raise HTTPException(status_code=422, detail=f"字段格式不正确：{label}")
    cleaned: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip() or len(item.strip()) > 120:
            raise HTTPException(status_code=422, detail=f"字段格式不正确：{label}")
        cleaned.append(item.strip())
    if len(cleaned) != len(set(cleaned)):
        raise HTTPException(status_code=422, detail=f"字段不能重复：{label}")
    metadata[key] = cleaned


def validate_number(metadata: dict[str, Any], key: str, label: str) -> None:
    value = metadata.get(key)
    if value is None or isinstance(value, bool):
        raise HTTPException(status_code=422, detail=f"缺少必填字段：{label}")
    try:
        numeric_value = float(value)
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail=f"字段必须是数字：{label}") from None
    if not math.isfinite(numeric_value):
        raise HTTPException(status_code=422, detail=f"字段必须是数字：{label}")


def validate_optional_url(metadata: dict[str, Any], key: str, label: str) -> None:
    value = metadata.get(key)
    if value is None or value == "":
        metadata.pop(key, None)
        return
    metadata[key] = validate_public_url(value, label)


def validate_required_date(metadata: dict[str, Any], key: str, label: str) -> None:
    value = require_text(metadata, key, label, max_length=10)
    try:
        date.fromisoformat(value)
    except ValueError:
        raise HTTPException(status_code=422, detail=f"字段必须是日期：{label}") from None


def validate_optional_date(metadata: dict[str, Any], key: str, label: str) -> None:
    value = metadata.get(key)
    if value is None or value == "":
        metadata.pop(key, None)
        return
    if not isinstance(value, str):
        raise HTTPException(status_code=422, detail=f"字段必须是日期：{label}")
    metadata[key] = value.strip()
    validate_required_date(metadata, key, label)


def validate_optional_datetime(metadata: dict[str, Any], key: str, label: str) -> None:
    value = metadata.get(key)
    if value is None or value == "":
        metadata.pop(key, None)
        return
    if not isinstance(value, str) or len(value.strip()) > 40:
        raise HTTPException(status_code=422, detail=f"字段必须是日期时间：{label}")
    value = value.strip()
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=422, detail=f"字段必须是日期时间：{label}") from None
    metadata[key] = value


def insert_record(
    database_file: Path,
    project_id: int,
    kind: RecordKind,
    title: str,
    body: str,
    status_value: RecordStatus,
    metadata: dict[str, Any],
    relations: list[int],
    execution_mode: ExecutionMode | None = None,
    *,
    connection: Connection | None = None,
) -> dict:
    """Insert and serialize without committing or closing a supplied connection."""
    mode = resolve_execution_mode(execution_mode)
    with nullcontext(connection) if connection is not None else connect(database_file) as connection:
        cursor = connection.execute(
            """
            INSERT INTO workspace_records (
                project_id, kind, title, body, status, metadata, relations, version, execution_mode, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
            """,
            (
                project_id,
                kind,
                title.strip(),
                body.strip(),
                status_value,
                json.dumps(metadata, ensure_ascii=False),
                json.dumps(relations, ensure_ascii=False),
                mode,
                utc_now(),
            ),
        )
        record_id = cursor.lastrowid
        return get_record(database_file, record_id, connection=connection)

def list_records(database_file: Path, project_id: int, kind: RecordKind | None = None, *, include_measurements: bool = False) -> list[dict]:
    with connect(database_file) as connection:
        if kind is None:
            rows = connection.execute(
                "SELECT * FROM workspace_records WHERE project_id = ? ORDER BY id DESC",
                (project_id,),
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT * FROM workspace_records WHERE project_id = ? AND kind = ? ORDER BY id DESC",
                (project_id, kind),
            ).fetchall()
    from app.services.measurement_purpose import is_measurement
    records = [serialize_record(row) for row in rows]
    return records if include_measurements else [record for record in records if not is_measurement(record.get("metadata"))]


def list_project_published_urls(database_file: Path, project_id: int) -> list[str]:
    """项目下所有已发布作品的公开链接（`publish` 记录的 ``published_url``）。

    这是"我们自己的内容"的权威清单，用于判定模型来源里是否出现了自家作品
    （``cited_as_source``）。2026-09-13 之前这个清单根本没被接进评估，
    导致生产库 455 条诊断记录的 ``target_url_match`` 全部为 false——那是
    度量缺陷，不是"没有被引用"。
    只取非 ``stopped`` 的记录，按 id 升序去重，保持结果稳定可比对。
    """
    with connect(database_file) as connection:
        rows = connection.execute(
            """
            SELECT metadata FROM workspace_records
            WHERE project_id = ? AND kind = 'publish' AND status != 'stopped'
            ORDER BY id ASC
            """,
            (project_id,),
        ).fetchall()
    urls: list[str] = []
    for row in rows:
        try:
            metadata = json.loads(row["metadata"]) if row["metadata"] else {}
        except (TypeError, ValueError):
            continue
        if not isinstance(metadata, dict):
            continue
        value = metadata.get("published_url")
        if isinstance(value, str) and value.strip():
            urls.append(value.strip())
    return list(dict.fromkeys(urls))


def list_project_author_urls(database_file: Path, project_id: int) -> list[str]:
    """项目下已配置的创作者主页/空间链接（来自 accounts 表）。

    独立用于作者/品牌级采纳参考，绝不混入作品级 published_urls。
    """
    with connect(database_file) as connection:
        try:
            rows = connection.execute(
                """
                SELECT metadata FROM accounts
                WHERE project_id = ?
                """,
                (project_id,),
            ).fetchall()
        except Exception:
            return []
    urls: list[str] = []
    for row in rows:
        try:
            metadata = json.loads(row["metadata"]) if row["metadata"] else {}
        except (TypeError, ValueError):
            continue
        if not isinstance(metadata, dict):
            continue
        home_url = metadata.get("homepage_url") or metadata.get("home_url") or metadata.get("author_url")
        if isinstance(home_url, str) and home_url.strip():
            urls.append(home_url.strip())
    return list(dict.fromkeys(urls))


def update_record(
    database_file: Path,
    record_id: int,
    *,
    title: str,
    body: str,
    status_value: RecordStatus,
    metadata: dict[str, Any],
    relations: list[int],
) -> dict:
    current = get_record(database_file, record_id)
    from app.services.measurement_purpose import is_measurement
    if is_measurement(current.get("metadata")):
        for key in ("purpose", "baseline_window_id", "baseline_slot_id", "baseline_attempt_id", "protocol_id", "protocol_sha256"):
            if metadata.get(key) != current["metadata"].get(key):
                raise HTTPException(status_code=422, detail="Measurement bindings are immutable")
    with connect(database_file) as connection:
        archive_record_version(connection, current)
        connection.execute(
            """
            UPDATE workspace_records
            SET title = ?, body = ?, status = ?, metadata = ?, relations = ?, version = version + 1
            WHERE id = ?
            """,
            (
                title.strip(),
                body.strip(),
                status_value,
                json.dumps(metadata, ensure_ascii=False),
                json.dumps(relations, ensure_ascii=False),
                record_id,
            ),
        )
    return get_record(database_file, record_id)


def archive_record_version(connection: Any, record: dict) -> None:
    connection.execute(
        """
        INSERT INTO record_versions
            (record_id, version, title, body, status, metadata, relations, execution_mode, snapshot_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            record["id"],
            record["version"],
            record["title"],
            record["body"],
            record["status"],
            json.dumps(record["metadata"], ensure_ascii=False),
            json.dumps(record["relations"], ensure_ascii=False),
            record.get("execution_mode") or "real",
            utc_now(),
        ),
    )


def list_record_versions(database_file: Path, record_id: int) -> list[dict]:
    get_record(database_file, record_id)
    with connect(database_file) as connection:
        rows = connection.execute(
            """
            SELECT id, record_id, version, title, body, status, metadata, relations, execution_mode, snapshot_at
            FROM record_versions WHERE record_id = ? ORDER BY version DESC, id DESC
            """,
            (record_id,),
        ).fetchall()
    return [
        {
            "id": row["id"],
            "record_id": row["record_id"],
            "version": row["version"],
            "title": row["title"],
            "body": row["body"],
            "status": row["status"],
            "metadata": json.loads(row["metadata"]) if row["metadata"] else {},
            "relations": json.loads(row["relations"]) if row["relations"] else [],
            "execution_mode": row["execution_mode"],
            "snapshot_at": row["snapshot_at"],
        }
        for row in rows
    ]


def mark_dependents_stale(
    database_file: Path,
    project_id: int,
    changed_record_id: int,
    previous_relations: list[int] | None = None,
) -> None:
    with connect(database_file) as connection:
        rows = connection.execute(
            """
            SELECT id, kind, metadata, relations FROM workspace_records
            WHERE project_id = ?
            """,
            (project_id,),
        ).fetchall()
        row_by_id = {row["id"]: row for row in rows}
        changed_row = row_by_id.get(changed_record_id)
        if changed_row is None or changed_row["kind"] == "diagnostic":
            return
        relations_by_id = {
            row["id"]: {
                related_id
                for related_id in json.loads(row["relations"])
                if related_id in row_by_id
            }
            for row in rows
        }
        reachable = {changed_record_id}
        pending = [changed_record_id]
        relations_by_id[changed_record_id].update(
            related_id for related_id in previous_relations or [] if related_id in row_by_id
        )
        while pending:
            current_id = pending.pop()
            for related_id in relations_by_id[current_id] - reachable:
                reachable.add(related_id)
                pending.append(related_id)
        reachable.update(
            row["id"]
            for row in rows
            if row["kind"] == "question"
            and changed_record_id in relations_by_id[row["id"]]
        )
        for row in rows:
            diagnostic_relations = set(json.loads(row["relations"]))
            if row["kind"] != "diagnostic" or not diagnostic_relations.intersection(reachable):
                continue
            metadata = json.loads(row["metadata"])
            metadata["is_stale"] = True
            metadata["stale_reason"] = "linked_record_changed"
            metadata["stale_source_record_id"] = changed_record_id
            metadata["execution_events"] = metadata.get("execution_events", [])
            metadata["execution_events"].append(
                execution_event("marked_stale", reason="关联记录发生变化")
            )
            connection.execute(
                "UPDATE workspace_records SET metadata = ? WHERE id = ?",
                (json.dumps(metadata, ensure_ascii=False), row["id"]),
            )
        connection.commit()

    if changed_row["kind"] == "fact":
        propagate_fact_change_staleness(database_file, changed_record_id)


def serialize_template(row: Any) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "fact_fields": json.loads(row["fact_fields"]),
        "compliance_rules": json.loads(row["compliance_rules"]),
        "test_policy": json.loads(row["test_policy"]),
        "status": (row["status"] if "status" in row.keys() else None) or "active",
        "version": (row["version"] if "version" in row.keys() else None) or 1,
    }


def serialize_project(row: Any, database_file: Path) -> dict:
    project = {
        "id": row["id"],
        "name": row["name"],
        "template_id": row["template_id"],
        "objective": row["objective"],
        "audience": row["audience"],
        "fact_fields": json.loads(row["fact_fields"]),
        "compliance_rules": json.loads(row["compliance_rules"]),
        "status": (row["status"] if "status" in row.keys() else None) or "active",
        "version": (row["version"] if "version" in row.keys() else None) or 1,
    }
    try:
        template = get_template(database_file, project["template_id"])
        project["template_name"] = template["name"]
        project["test_policy"] = template["test_policy"]
    except HTTPException:
        project["template_name"] = "已删除的模板"
        project["test_policy"] = TestPolicy().model_dump()
    return project


def serialize_record(row: Any) -> dict:
    metadata = json.loads(row["metadata"]) if row["metadata"] else {}
    if not isinstance(metadata, dict):
        metadata = {}
    raw_relations = json.loads(row["relations"]) if row["relations"] else []
    relations_are_valid = isinstance(raw_relations, list) and all(
        isinstance(item, int) and not isinstance(item, bool) and item >= 1
        for item in raw_relations
    )
    if relations_are_valid:
        relations = raw_relations
    else:
        if raw_relations not in ({}, [], None):
            metadata.setdefault("_legacy_relation_payload", raw_relations)
        relations = []
    # 读取侧计算的来源可信度标注：历史证据一律不改写，但混进来的页面法务链接
    # 必须在界面上被点出来（文心 13 条旧记录的唯一"来源"是页脚《用户协议》）。
    evidence = metadata.get("evidence")
    if row["kind"] == "diagnostic" and isinstance(evidence, dict):
        evidence["source_quality"] = classify_sources(evidence.get("sources"))
    return {
        "id": row["id"],
        "project_id": row["project_id"],
        "kind": row["kind"],
        "title": row["title"],
        "body": row["body"],
        "status": row["status"],
        "metadata": metadata,
        "relations": relations,
        "version": row["version"],
        "execution_mode": row["execution_mode"] if "execution_mode" in row.keys() else "real",
        "created_at": row["created_at"],
    }
