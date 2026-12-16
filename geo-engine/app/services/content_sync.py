from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
import json
from pathlib import Path
import re
from typing import Any

from fastapi import HTTPException

from app.db.connection import connect, utc_now
from app.services.publication_dates import preserve_local_publication_evidence
from app.services.records import (
    archive_record_version,
    get_project,
    serialize_record,
    validate_record_metadata,
)
from app.services.content_bridge import _canonical_hash, _reject_sensitive_unknown


SOURCE_SYSTEM = "content-workbench"
CONTRACT_VERSION = "content-geo.sync.v1"
_IDENTIFIER = re.compile(r"^[A-Za-z0-9_.:-]+$")
_ALLOWED_KINDS_BY_EVENT = {
    "workspace.snapshot": {
        "fact",
        "question",
        "asset",
        "prompt",
        "content",
        "publish",
        "diagnostic",
        "metric",
        "action",
    },
    "fact_pack.approved": {"fact"},
    "questions.approved": {"question"},
    "content.approved": {"content"},
    "publication.confirmed": {"publish"},
    "metrics.captured": {"metric"},
    "first_comment.verified": {"action", "metric"},
}
_SNAPSHOT_STATE_KINDS = {
    "fact",
    "question",
    "asset",
    "prompt",
    "content",
    "publish",
}

# Only provenance written by build_content_sync_plan is excluded from fact semantics.
# Unknown fields (including business fields named source_*) remain significant.
_FACT_TRANSPORT_METADATA_KEYS = frozenset(
    {
        "source_system",
        "source_task_id",
        "source_key",
        "source_revision",
        "source_contract_version",
        "source_message_id",
        "source_artifact_id",
        "source_artifact_type",
        "source_artifact_version",
        "source_artifact_hash",
        "source_occurred_at",
        "previous_source_key",
    }
)


def _fact_semantics_changed(
    existing: Mapping[str, Any], incoming: Mapping[str, Any], execution_mode: str
) -> bool:
    if any(existing[key] != incoming[key] for key in ("kind", "title", "body", "status")):
        return True
    if existing["execution_mode"] != execution_mode:
        return True
    return _canonical_hash({
        key: value
        for key, value in existing["metadata"].items()
        if key not in _FACT_TRANSPORT_METADATA_KEYS
    }) != _canonical_hash({
        key: value
        for key, value in incoming["metadata"].items()
        if key not in _FACT_TRANSPORT_METADATA_KEYS
    })


def _ensure_stream_revision_is_current(
    connection: Any,
    *,
    project_id: int,
    source_system: str,
    source_task_id: str,
    source_revision: int,
    message_id: str,
    payload_hash: str,
) -> None:
    existing_message = connection.execute(
        "SELECT payload_hash FROM integration_inbox WHERE message_id = ?",
        (message_id,),
    ).fetchone()
    if (
        existing_message is not None
        and str(existing_message["payload_hash"]) == payload_hash
    ):
        return
    latest = connection.execute(
        """
        SELECT MAX(source_revision) AS latest_revision
        FROM integration_inbox
        WHERE project_id = ? AND source_system = ? AND source_task_id = ?
          AND status = 'applied'
        """,
        (project_id, source_system, source_task_id),
    ).fetchone()
    latest_revision = (
        int(latest["latest_revision"])
        if latest is not None and latest["latest_revision"] is not None
        else 0
    )
    if source_revision <= latest_revision:
        raise HTTPException(
            status_code=409,
            detail=(
                f"来源任务版本已应用到 {latest_revision}，拒绝重复或倒退版本 "
                f"{source_revision}"
            ),
        )


def _archive_missing_snapshot_records(
    connection: Any,
    *,
    project_id: int,
    source_system: str,
    source_task_id: str,
    source_revision: int,
    message_id: str,
    incoming_source_keys: set[str],
    now: str,
) -> tuple[list[dict[str, Any]], set[int]]:
    rows = connection.execute(
        """
        SELECT links.source_key, links.record_id, records.kind
        FROM integration_record_links AS links
        JOIN workspace_records AS records ON records.id = links.record_id
        WHERE links.project_id = ? AND links.source_system = ?
          AND links.source_task_id = ? AND links.is_active = 1
        ORDER BY links.source_key
        """,
        (project_id, source_system, source_task_id),
    ).fetchall()
    archived: list[dict[str, Any]] = []
    changed_fact_ids: set[int] = set()
    for row in rows:
        source_key = str(row["source_key"])
        kind = str(row["kind"])
        if source_key in incoming_source_keys or kind not in _SNAPSHOT_STATE_KINDS:
            continue
        record_id = int(row["record_id"])
        existing = serialize_record(_record_row(connection, record_id))
        archive_record_version(connection, existing)
        metadata = dict(existing["metadata"])
        metadata.update(
            {
                "source_tombstone": True,
                "source_archived_at": now,
                "source_archived_revision": source_revision,
                "source_archived_message_id": message_id,
            }
        )
        connection.execute(
            """
            UPDATE workspace_records
            SET status = 'archived', metadata = ?, version = version + 1
            WHERE id = ?
            """,
            (json.dumps(metadata, ensure_ascii=False), record_id),
        )
        connection.execute(
            """
            UPDATE integration_record_links
            SET source_revision = ?, is_active = 0, archived_at = ?, updated_at = ?
            WHERE project_id = ? AND source_system = ?
              AND source_task_id = ? AND source_key = ?
            """,
            (
                source_revision,
                now,
                now,
                project_id,
                source_system,
                source_task_id,
                source_key,
            ),
        )
        archived.append(serialize_record(_record_row(connection, record_id)))
        if kind == "fact":
            changed_fact_ids.add(record_id)
    return archived, changed_fact_ids


def _mark_fact_dependents_stale_in_transaction(
    connection: Any,
    *,
    project_id: int,
    fact_record_ids: set[int],
    fresh_record_ids: set[int],
    now: str,
) -> None:
    if not fact_record_ids:
        return
    rows = connection.execute(
        """
        SELECT id, kind, metadata, relations FROM workspace_records
        WHERE project_id = ?
        """,
        (project_id,),
    ).fetchall()
    dependents_by_id: dict[int, list[int]] = {}
    for row in rows:
        record_id = int(row["id"])
        try:
            relations = json.loads(row["relations"] or "[]")
        except (TypeError, ValueError):
            relations = []
        for relation_id in relations:
            if isinstance(relation_id, int):
                dependents_by_id.setdefault(relation_id, []).append(record_id)

    # Exhaust each sorted root before the next, retaining the previous minimum
    # reachable root attribution while visiting each node/edge only once.
    source_fact_by_id: dict[int, int] = {}
    for fact_record_id in sorted(fact_record_ids):
        pending = [fact_record_id]
        while pending:
            record_id = pending.pop()
            if record_id in source_fact_by_id:
                continue
            source_fact_by_id[record_id] = fact_record_id
            pending.extend(dependents_by_id.get(record_id, ()))

    content_ids = [
        int(row["id"])
        for row in rows
        if str(row["kind"]) == "content" and int(row["id"]) in source_fact_by_id
    ]
    if content_ids:
        placeholders = ",".join("?" for _ in content_ids)
        connection.execute(
            f"""
            UPDATE content_packages SET review_status = 'stale', updated_at = ?
            WHERE content_id IN ({placeholders}) AND review_status != 'stale'
            """,
            [now, *content_ids],
        )
        connection.execute(
            f"""
            UPDATE platform_variants SET status = 'stale', updated_at = ?
            WHERE content_package_id IN (
                SELECT id FROM content_packages
                WHERE content_id IN ({placeholders})
            ) AND status != 'stale'
            """,
            [now, *content_ids],
        )

    for row in rows:
        record_id = int(row["id"])
        if (
            str(row["kind"]) != "diagnostic"
            or record_id not in source_fact_by_id
            or record_id in fresh_record_ids
        ):
            continue
        try:
            metadata = json.loads(row["metadata"] or "{}")
        except (TypeError, ValueError):
            metadata = {}
        if metadata.get("is_stale"):
            continue
        metadata["is_stale"] = True
        metadata["stale_reason"] = "linked_fact_changed"
        metadata["stale_source_record_id"] = source_fact_by_id[record_id]
        metadata["execution_events"] = metadata.get("execution_events", [])
        metadata["execution_events"].append(
            {
                "event": "marked_stale",
                "at": now,
                "reason": "同步事实发生变化",
            }
        )
        connection.execute(
            "UPDATE workspace_records SET metadata = ? WHERE id = ?",
            (json.dumps(metadata, ensure_ascii=False), record_id),
        )


def _validate_identifier(value: str, field: str, *, maximum: int = 240) -> str:
    text = str(value or "").strip()
    if not text or len(text) > maximum or _IDENTIFIER.fullmatch(text) is None:
        raise HTTPException(status_code=422, detail=f"{field} 格式无效")
    return text


def bind_content_task(
    database_file: Path,
    *,
    project_id: int,
    source_system: str,
    source_task_id: str,
) -> dict[str, Any]:
    get_project(database_file, project_id)
    clean_system = _validate_identifier(source_system, "source_system", maximum=120)
    clean_task = _validate_identifier(source_task_id, "source_task_id", maximum=200)
    if clean_system != SOURCE_SYSTEM:
        raise HTTPException(status_code=422, detail="不支持的来源系统")
    now = utc_now()
    with connect(database_file) as connection:
        existing = connection.execute(
            """
            SELECT id, source_system, source_task_id, project_id, status, created_at, updated_at
            FROM integration_bindings
            WHERE source_system = ? AND source_task_id = ?
            """,
            (clean_system, clean_task),
        ).fetchone()
        if existing is not None and int(existing["project_id"]) != project_id:
            raise HTTPException(status_code=409, detail="Content task is already bound to another GEO project")
        if existing is None:
            cursor = connection.execute(
                """
                INSERT INTO integration_bindings (
                    source_system, source_task_id, project_id, status, created_at, updated_at
                ) VALUES (?, ?, ?, 'active', ?, ?)
                """,
                (clean_system, clean_task, project_id, now, now),
            )
            binding_id = int(cursor.lastrowid)
            created_at = now
        else:
            binding_id = int(existing["id"])
            created_at = str(existing["created_at"])
            connection.execute(
                """
                UPDATE integration_bindings
                SET status = 'active', updated_at = ?
                WHERE id = ?
                """,
                (now, binding_id),
            )
    return {
        "id": binding_id,
        "source_system": clean_system,
        "source_task_id": clean_task,
        "project_id": project_id,
        "status": "active",
        "created_at": created_at,
        "updated_at": now,
    }


def _require_binding(
    database_file: Path,
    *,
    project_id: int,
    source_system: str,
    source_task_id: str,
) -> None:
    with connect(database_file) as connection:
        row = connection.execute(
            """
            SELECT project_id, status FROM integration_bindings
            WHERE source_system = ? AND source_task_id = ?
            """,
            (source_system, source_task_id),
        ).fetchone()
    if row is None or row["status"] != "active" or int(row["project_id"]) != project_id:
        raise HTTPException(status_code=409, detail="Content task is not bound to this GEO project")


def list_content_bindings(database_file: Path, *, project_id: int) -> list[dict[str, Any]]:
    get_project(database_file, project_id)
    with connect(database_file) as connection:
        rows = connection.execute(
            """
            SELECT id, source_system, source_task_id, project_id, status, created_at, updated_at
            FROM integration_bindings WHERE project_id = ? ORDER BY id DESC
            """,
            (project_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def list_content_inbox(database_file: Path, *, project_id: int) -> list[dict[str, Any]]:
    get_project(database_file, project_id)
    with connect(database_file) as connection:
        rows = connection.execute(
            """
            SELECT message_id, project_id, source_system, source_task_id, event_type,
                   source_revision, payload_hash, status, error, received_at, applied_at
            FROM integration_inbox WHERE project_id = ?
            ORDER BY received_at DESC, message_id DESC LIMIT 200
            """,
            (project_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def _parse_datetime(value: str, field: str) -> str:
    text = str(value or "").strip()
    try:
        datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=422, detail=f"{field} 必须是 ISO 日期时间") from None
    return text


def _project_fact_metadata(
    project: Mapping[str, Any],
    metadata: Mapping[str, Any],
    *,
    title: str,
    body: str,
) -> dict[str, Any]:
    """只按明确语义别名补项目事实字段，未知字段继续失败关闭。"""

    normalized = dict(metadata)
    mappings: dict[str, str] = {}
    text_sources: dict[str, tuple[str, ...]] = {
        "statement": ("claim", "fact", "body"),
        "claim": ("statement", "fact", "body"),
        "fact": ("claim", "statement", "body"),
        "fact_statement": ("claim", "statement", "fact", "body"),
        "content": ("claim", "statement", "fact", "body"),
        "source": ("source", "publisher", "authority"),
        "publisher": ("publisher", "source", "authority"),
        "authority": ("authority", "source", "publisher"),
        "document_number": ("document_number", "policy_number"),
        "policy_number": ("policy_number", "document_number"),
        "title": ("title",),
        "name": ("title",),
    }
    for field in project.get("fact_fields") or []:
        if not isinstance(field, Mapping):
            continue
        key = str(field.get("key") or "").strip()
        existing_value = normalized.get(key)
        if not key or (existing_value is not None and existing_value != ""):
            continue
        field_type = str(field.get("field_type") or "text")
        candidates: list[tuple[str, Any]] = []
        if field_type == "text":
            for source_key in text_sources.get(key.casefold(), ()):
                value = body if source_key == "body" else title if source_key == "title" else normalized.get(source_key)
                candidates.append((source_key, value))
        elif field_type == "url" and key.casefold() in {"url", "source_url", "official_url"}:
            candidates.append(("source_url", normalized.get("source_url")))
        elif field_type == "date" and key.casefold() in {
            "publication_date",
            "publish_date",
            "verified_at",
        }:
            source_keys = (
                ("verified_at", "publication_date", "publish_date")
                if key.casefold() == "verified_at"
                else ("publication_date", "publish_date", "verified_at")
            )
            candidates.extend((source_key, normalized.get(source_key)) for source_key in source_keys)
        for source_key, value in candidates:
            if isinstance(value, str) and value.strip():
                normalized[key] = value.strip()
                mappings[key] = source_key
                break
    if mappings:
        normalized["source_field_mapping"] = mappings
    return normalized


def build_content_sync_plan(
    database_file: Path,
    *,
    project_id: int,
    event: Mapping[str, Any],
) -> dict[str, Any]:
    project = get_project(database_file, project_id)
    values = dict(event)
    source_system = _validate_identifier(
        str(values.get("source_system") or ""),
        "source_system",
        maximum=120,
    )
    if source_system != SOURCE_SYSTEM:
        raise HTTPException(status_code=422, detail="不支持的来源系统")
    source_task_id = _validate_identifier(
        str(values.get("source_task_id") or ""),
        "source_task_id",
        maximum=200,
    )
    _require_binding(
        database_file,
        project_id=project_id,
        source_system=source_system,
        source_task_id=source_task_id,
    )
    if values.get("contract_version") != CONTRACT_VERSION:
        raise HTTPException(status_code=422, detail="Unsupported content sync contract version")
    message_id = _validate_identifier(
        str(values.get("message_id") or ""),
        "message_id",
        maximum=200,
    )
    event_type = str(values.get("event_type") or "")
    allowed_kinds = _ALLOWED_KINDS_BY_EVENT.get(event_type)
    if allowed_kinds is None:
        raise HTTPException(status_code=422, detail="Unsupported content sync event")
    source_revision = values.get("source_revision")
    if isinstance(source_revision, bool) or not isinstance(source_revision, int) or source_revision < 1:
        raise HTTPException(status_code=422, detail="source_revision 必须是正整数")
    execution_mode = str(values.get("source_execution_mode") or "")
    if execution_mode not in {"real", "simulation", "test_fixture"}:
        raise HTTPException(status_code=422, detail="source_execution_mode 无效")
    occurred_at = _parse_datetime(str(values.get("occurred_at") or ""), "occurred_at")
    artifact = values.get("artifact")
    if not isinstance(artifact, Mapping):
        raise HTTPException(status_code=422, detail="artifact 必须是对象")
    raw_records = values.get("records")
    if not isinstance(raw_records, list) or not 1 <= len(raw_records) <= 100:
        raise HTTPException(status_code=422, detail="records 必须包含 1 到 100 条记录")

    source_keys: set[str] = set()
    previous_source_keys: set[str] = set()
    normalized_records: list[dict[str, Any]] = []
    for index, raw_record in enumerate(raw_records):
        if not isinstance(raw_record, Mapping):
            raise HTTPException(status_code=422, detail=f"records[{index}] 必须是对象")
        source_key = _validate_identifier(
            str(raw_record.get("source_key") or ""),
            f"records[{index}].source_key",
        )
        if source_key in source_keys:
            raise HTTPException(status_code=422, detail="同一同步事件内 source_key 不能重复")
        raw_prev_key = raw_record.get("previous_source_key")
        previous_source_key = ""
        if raw_prev_key is not None and str(raw_prev_key).strip():
            previous_source_key = _validate_identifier(
                str(raw_prev_key).strip(),
                f"records[{index}].previous_source_key",
            )
            if previous_source_key == source_key:
                raise HTTPException(
                    status_code=422,
                    detail=f"records[{index}].previous_source_key 不能等于自身 source_key",
                )
            if previous_source_key in previous_source_keys:
                raise HTTPException(
                    status_code=422,
                    detail="同一同步事件内 previous_source_key 不能重复",
                )
            previous_source_keys.add(previous_source_key)
        source_keys.add(source_key)
        kind = _validate_identifier(str(raw_record.get("kind") or ""), f"records[{index}].kind")
        if kind not in allowed_kinds:
            raise HTTPException(status_code=422, detail=f"{event_type} 不允许同步 {kind} 记录")
        title = str(raw_record.get("title") or "").strip()
        body = str(raw_record.get("body") or "").strip()
        status_value = str(raw_record.get("status") or "ready")
        metadata = raw_record.get("metadata")
        if not isinstance(metadata, Mapping):
            raise HTTPException(status_code=422, detail=f"records[{index}].metadata 必须是对象")
        clean_metadata = dict(metadata)
        _reject_sensitive_unknown(clean_metadata, f"records[{index}].metadata")
        if kind == "fact":
            clean_metadata = _project_fact_metadata(
                project,
                clean_metadata,
                title=title,
                body=body,
            )
        clean_metadata = validate_record_metadata(project, kind, clean_metadata, body)
        relation_keys_raw = raw_record.get("relation_source_keys") or []
        if not isinstance(relation_keys_raw, list) or len(relation_keys_raw) > 20:
            raise HTTPException(
                status_code=422,
                detail=f"records[{index}].relation_source_keys 必须是数组",
            )
        relation_keys = [
            _validate_identifier(str(item), f"records[{index}].relation_source_keys")
            for item in relation_keys_raw
        ]
        if len(relation_keys) != len(set(relation_keys)) or source_key in relation_keys:
            raise HTTPException(status_code=422, detail="同步记录关系不能重复或指向自身")
        metadata_updates: dict[str, Any] = {
            "source_system": source_system,
            "source_task_id": source_task_id,
            "source_key": source_key,
            "source_revision": source_revision,
            "source_contract_version": CONTRACT_VERSION,
            "source_message_id": message_id,
            "source_artifact_id": str(artifact.get("artifact_id") or ""),
            "source_artifact_type": str(artifact.get("artifact_type") or ""),
            "source_artifact_version": artifact.get("artifact_version"),
            "source_artifact_hash": str(artifact.get("artifact_hash") or "").lower(),
            "source_occurred_at": occurred_at,
        }
        if previous_source_key:
            metadata_updates["previous_source_key"] = previous_source_key
        clean_metadata.update(metadata_updates)
        record_core = {
            "source_key": source_key,
            "kind": kind,
            "title": title,
            "body": body,
            "status": status_value,
            "metadata": clean_metadata,
            "relation_source_keys": relation_keys,
        }
        if previous_source_key:
            record_core["previous_source_key"] = previous_source_key
        record_core["content_hash"] = _canonical_hash(record_core)
        normalized_records.append(record_core)

    overlap_keys = source_keys & previous_source_keys
    if overlap_keys:
        raise HTTPException(
            status_code=422,
            detail=f"同一同步事件内 source_key 与 previous_source_key 不能冲突: {', '.join(sorted(overlap_keys))}",
        )

    with connect(database_file) as connection:
        known_keys = {
            str(row["source_key"])
            for row in connection.execute(
                """
                SELECT source_key FROM integration_record_links
                WHERE project_id = ? AND source_system = ?
                  AND source_task_id = ? AND is_active = 1
                """,
                (project_id, source_system, source_task_id),
            ).fetchall()
        }
    for item in normalized_records:
        missing = set(item["relation_source_keys"]) - source_keys - known_keys
        if missing:
            raise HTTPException(
                status_code=422,
                detail=f"同步记录引用了不存在的 source_key: {', '.join(sorted(missing))}",
            )

    canonical_event = {
        "contract_version": CONTRACT_VERSION,
        "message_id": message_id,
        "event_type": event_type,
        "source_system": source_system,
        "source_task_id": source_task_id,
        "source_revision": source_revision,
        "source_execution_mode": execution_mode,
        "occurred_at": occurred_at,
        "artifact": dict(artifact),
        "records": normalized_records,
    }
    payload_hash = _canonical_hash(canonical_event)
    with connect(database_file) as connection:
        _ensure_stream_revision_is_current(
            connection,
            project_id=project_id,
            source_system=source_system,
            source_task_id=source_task_id,
            source_revision=source_revision,
            message_id=message_id,
            payload_hash=payload_hash,
        )
    return {
        "contract_version": CONTRACT_VERSION,
        "task_id": source_task_id,
        "message_id": message_id,
        "event_type": event_type,
        "source_system": source_system,
        "source_task_id": source_task_id,
        "source_revision": source_revision,
        "source_execution_mode": execution_mode,
        "occurred_at": occurred_at,
        "artifact": dict(artifact),
        "records": normalized_records,
        "record_count": len(normalized_records),
        "content_hash": payload_hash,
        "payload_hash": payload_hash,
    }


def _record_row(connection: Any, record_id: int) -> Any:
    row = connection.execute(
        """
        SELECT id, project_id, kind, title, body, status, metadata, relations,
               version, execution_mode, created_at
        FROM workspace_records WHERE id = ?
        """,
        (record_id,),
    ).fetchone()
    if row is None:
        raise RuntimeError("同步记录写入后无法回读")
    return row


def import_content_sync_plan(
    database_file: Path,
    *,
    project_id: int,
    plan: Mapping[str, Any],
    schedule_automation: bool = True,
) -> dict[str, Any]:
    values = dict(plan)
    message_id = str(values["message_id"])
    payload_hash = str(values["payload_hash"])
    source_system = str(values["source_system"])
    source_task_id = str(values["source_task_id"])
    source_revision = int(values["source_revision"])
    execution_mode = str(values["source_execution_mode"])
    now = utc_now()
    created: list[dict[str, Any]] = []
    updated: list[dict[str, Any]] = []
    archived: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    rekeyed: list[dict[str, Any]] = []
    indexing_check_ids: list[int] = []
    published_record_ids_for_retest: list[int] = []
    retained_publication_evidence: set[int] = set()

    with connect(database_file) as connection:
        connection.execute("BEGIN IMMEDIATE")
        inbox = connection.execute(
            "SELECT payload_hash FROM integration_inbox WHERE message_id = ?",
            (message_id,),
        ).fetchone()
        if inbox is not None:
            if str(inbox["payload_hash"]) != payload_hash:
                raise HTTPException(status_code=409, detail="同一消息 ID 的同步数据发生变化")
            for item in values.get("records") or []:
                link = connection.execute(
                    """
                    SELECT record_id FROM integration_record_links
                    WHERE project_id = ? AND source_system = ?
                      AND source_task_id = ? AND source_key = ?
                    """,
                    (
                        project_id,
                        source_system,
                        source_task_id,
                        str(item["source_key"]),
                    ),
                ).fetchone()
                if link is not None:
                    skipped.append(
                        {
                            "source_key": str(item["source_key"]),
                            "record_id": int(link["record_id"]),
                        }
                    )
            return {
                "message_id": message_id,
                "created_count": 0,
                "updated_count": 0,
                "archived_count": 0,
                "rekeyed_count": 0,
                "skipped_existing_count": len(skipped),
                "created": [],
                "updated": [],
                "archived": [],
                "rekeyed": [],
                "skipped_existing": skipped,
                "indexing_check_ids": [],
                "auto_retest_plan_ids": [],
                "retest_plan_errors": [],
            }
        _ensure_stream_revision_is_current(
            connection,
            project_id=project_id,
            source_system=source_system,
            source_task_id=source_task_id,
            source_revision=source_revision,
            message_id=message_id,
            payload_hash=payload_hash,
        )
        touched: dict[str, int] = {}
        changed_fact_ids: set[int] = set()
        original_facts: dict[int, dict[str, Any]] = {}

        for item in values.get("records") or []:
            source_key = str(item["source_key"])
            prev_source_key = str(item.get("previous_source_key") or "").strip()
            if prev_source_key:
                old_link = connection.execute(
                    """
                    SELECT record_id, source_revision, content_hash, is_active
                    FROM integration_record_links
                    WHERE project_id = ? AND source_system = ?
                      AND source_task_id = ? AND source_key = ?
                    """,
                    (project_id, source_system, source_task_id, prev_source_key),
                ).fetchone()
                new_link = connection.execute(
                    """
                    SELECT record_id, source_revision, content_hash, is_active
                    FROM integration_record_links
                    WHERE project_id = ? AND source_system = ?
                      AND source_task_id = ? AND source_key = ?
                    """,
                    (project_id, source_system, source_task_id, source_key),
                ).fetchone()
                if old_link is not None:
                    if new_link is not None and int(new_link["record_id"]) != int(old_link["record_id"]):
                        raise HTTPException(
                            status_code=409,
                            detail=f"source_key rekey 冲突: {prev_source_key} -> {source_key} 指向不同记录",
                        )
                    if new_link is None:
                        connection.execute(
                            """
                            UPDATE integration_record_links
                            SET source_key = ?, updated_at = ?
                            WHERE project_id = ? AND source_system = ?
                              AND source_task_id = ? AND source_key = ?
                            """,
                            (source_key, now, project_id, source_system, source_task_id, prev_source_key),
                        )
                        rekeyed.append(
                            {
                                "old_source_key": prev_source_key,
                                "new_source_key": source_key,
                                "record_id": int(old_link["record_id"]),
                            }
                        )
            link = connection.execute(
                """
                SELECT record_id, source_revision, content_hash, is_active
                FROM integration_record_links
                WHERE project_id = ? AND source_system = ?
                  AND source_task_id = ? AND source_key = ?
                """,
                (project_id, source_system, source_task_id, source_key),
            ).fetchone()
            if link is not None and source_revision <= int(link["source_revision"]):
                if (
                    source_revision == int(link["source_revision"])
                    and str(link["content_hash"]) != str(item["content_hash"])
                ):
                    raise HTTPException(
                        status_code=409,
                        detail=f"{source_key} 在相同来源版本下内容发生变化",
                    )
                touched[source_key] = int(link["record_id"])
                skipped.append(
                    {"source_key": source_key, "record_id": int(link["record_id"])}
                )
                continue

            if link is None:
                cursor = connection.execute(
                    """
                    INSERT INTO workspace_records (
                        project_id, kind, title, body, status, metadata, relations,
                        version, execution_mode, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, '[]', 1, ?, ?)
                    """,
                    (
                        project_id,
                        str(item["kind"]),
                        str(item["title"]),
                        str(item["body"]),
                        str(item["status"]),
                        json.dumps(dict(item["metadata"]), ensure_ascii=False),
                        execution_mode,
                        now,
                    ),
                )
                record_id = int(cursor.lastrowid)
                connection.execute(
                    """
                    INSERT INTO integration_record_links (
                        project_id, source_system, source_task_id, source_key,
                        record_id, source_revision, content_hash, is_active,
                        archived_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, '', ?)
                    """,
                    (
                        project_id,
                        source_system,
                        source_task_id,
                        source_key,
                        record_id,
                        source_revision,
                        str(item["content_hash"]),
                        now,
                    ),
                )
                touched[source_key] = record_id
                created.append(serialize_record(_record_row(connection, record_id)))
            else:
                record_id = int(link["record_id"])
                existing = serialize_record(_record_row(connection, record_id))
                incoming_metadata = dict(item["metadata"])
                if existing["kind"] == item["kind"] == "publish" and preserve_local_publication_evidence(
                    existing["metadata"], incoming_metadata,
                ):
                    retained_publication_evidence.add(record_id)
                archive_record_version(connection, existing)
                if existing["kind"] == "fact" or str(item["kind"]) == "fact":
                    original_facts[record_id] = existing
                connection.execute(
                    """
                    UPDATE workspace_records
                    SET kind = ?, title = ?, body = ?, status = ?, metadata = ?,
                        relations = '[]', version = version + 1, execution_mode = ?
                    WHERE id = ?
                    """,
                    (
                        str(item["kind"]),
                        str(item["title"]),
                        str(item["body"]),
                        str(item["status"]),
                        json.dumps(incoming_metadata, ensure_ascii=False),
                        execution_mode,
                        record_id,
                    ),
                )
                connection.execute(
                    """
                    UPDATE integration_record_links
                    SET source_revision = ?, content_hash = ?, is_active = 1,
                        archived_at = '', updated_at = ?
                    WHERE project_id = ? AND source_system = ?
                      AND source_task_id = ? AND source_key = ?
                    """,
                    (
                        source_revision,
                        str(item["content_hash"]),
                        now,
                        project_id,
                        source_system,
                        source_task_id,
                        source_key,
                    ),
                )
                touched[source_key] = record_id
                updated.append(serialize_record(_record_row(connection, record_id)))

        all_links = {
            str(row["source_key"]): int(row["record_id"])
            for row in connection.execute(
                """
                SELECT source_key, record_id FROM integration_record_links
                WHERE project_id = ? AND source_system = ?
                  AND source_task_id = ? AND is_active = 1
                """,
                (project_id, source_system, source_task_id),
            ).fetchall()
        }
        for item in values.get("records") or []:
            source_key = str(item["source_key"])
            if source_key not in touched or any(
                skipped_item["source_key"] == source_key for skipped_item in skipped
            ):
                continue
            relation_ids = [
                all_links[str(relation_key)]
                for relation_key in item.get("relation_source_keys") or []
            ]
            record_id = touched[source_key]
            original_fact = original_facts.get(record_id)
            # Compare stored identities only after all source keys (including
            # rekeys) resolve, retaining native relations cleared by the update.
            if original_fact is not None and (
                _fact_semantics_changed(original_fact, item, execution_mode)
                or set(original_fact["relations"]) != set(relation_ids)
            ):
                changed_fact_ids.add(record_id)
            connection.execute(
                "UPDATE workspace_records SET relations = ? WHERE id = ?",
                (json.dumps(relation_ids, ensure_ascii=False), touched[source_key]),
            )
            if (
                schedule_automation
                and execution_mode == "real"
                and item["kind"] == "publish"
                and item["status"] == "published"
                and item["metadata"].get("receipt_status") == "published"
            ):
                from app.services.indexing import reconcile_indexing_check_title
                from app.services.publication_indexing import create_indexing_check_for_published_result

                if touched[source_key] not in retained_publication_evidence:
                    published_record_ids_for_retest.append(touched[source_key])
                check = create_indexing_check_for_published_result(
                    database_file,
                    project_id=project_id,
                    title=str(item["title"]),
                    status="published",
                    published_url=str(item["metadata"].get("published_url") or ""),
                    platform=str(item["metadata"].get("channel") or "web"),
                    connection=connection,
                )
                if check is not None:
                    indexing_check_ids.append(int(check["id"]))
                    stored = serialize_record(_record_row(connection, touched[source_key]))
                    metadata = dict(stored["metadata"])
                    metadata["indexing_check_id"] = int(check["id"])
                    connection.execute(
                        "UPDATE workspace_records SET metadata = ? WHERE id = ?",
                        (
                            json.dumps(metadata, ensure_ascii=False),
                            touched[source_key],
                        ),
                    )
                    reconcile_indexing_check_title(
                        database_file,
                        int(check["id"]),
                        connection=connection,
                    )

        if str(values["event_type"]) == "workspace.snapshot":
            archived, archived_fact_ids = _archive_missing_snapshot_records(
                connection,
                project_id=project_id,
                source_system=source_system,
                source_task_id=source_task_id,
                source_revision=source_revision,
                message_id=message_id,
                incoming_source_keys={
                    str(item["source_key"]) for item in values.get("records") or []
                },
                now=now,
            )
            changed_fact_ids.update(archived_fact_ids)

        fresh_record_ids = set(touched.values())
        _mark_fact_dependents_stale_in_transaction(
            connection,
            project_id=project_id,
            fact_record_ids=changed_fact_ids,
            fresh_record_ids=fresh_record_ids,
            now=now,
        )

        connection.execute(
            """
            INSERT INTO integration_inbox (
                message_id, project_id, source_system, source_task_id, event_type,
                source_revision, payload_hash, status, error, received_at, applied_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'applied', '', ?, ?)
            """,
            (
                message_id,
                project_id,
                source_system,
                source_task_id,
                str(values["event_type"]),
                source_revision,
                payload_hash,
                now,
                now,
            ),
        )

        created = [serialize_record(_record_row(connection, item["id"])) for item in created]
        updated = [serialize_record(_record_row(connection, item["id"])) for item in updated]

    # D0/D7/D14/D30 复测计划挂载：必须在上面的事务提交之后再开新连接调用
    # create_retest_plans（它自己 BEGIN IMMEDIATE），否则会与本函数尚未提交的
    # 事务在同一 database_file 上产生嵌套写锁。
    #
    # 计划在这里就绑定到作品对应的选题与已授权账号，落库即 ready——
    # `dispatch_due_retest_plans()` 只扫 status='ready'，若继续只建
    # draft 占位计划，复测这一环永远不会被 Worker 看到（09-12 核查：生产
    # 292 条计划全是 draft，116 条已到期零派发）。绑定不等于自动开跑：
    # auto_dispatch 仍为 False，到期后只产出 unsealed 任务，仍需人工批准。
    # 推不出唯一选题时退回 draft 占位计划交人工绑定，绝不猜。
    # 发布同步链路失败绝不能影响本次同步的主返回结果，但失败原因必须留痕。
    auto_retest_plan_ids: list[int] = []
    retest_plan_errors: list[str] = []

    # Imported topic proposals remain reviewable drafts until an operator approves them.
    created_question_ids = [
        int(r["id"]) for r in created if r.get("kind") == "question"
    ]
    if schedule_automation and created_question_ids:
        from app.services.question_campaigns import generate_question_cluster
        with connect(database_file) as qc_conn:
            for q_id in created_question_ids:
                q_row = _record_row(qc_conn, q_id)
                if q_row is not None and str(q_row["title"]).strip():
                    try:
                        generate_question_cluster(
                            database_file,
                            project_id=project_id,
                            subject=str(q_row["title"]).strip(),
                            generation_mode="heuristic",  # 同步导入时使用启发式快速生成，不阻塞等待 LLM API
                            execution_mode=execution_mode,
                        )
                    except Exception as qc_err:
                        retest_plan_errors.append(f"question_id={q_id} 生成问题簇草稿提示：{qc_err}")
    if published_record_ids_for_retest:
        from app.services.accounts import list_accounts
        from app.services.retests import create_retest_plans, resolve_publish_question_id

        real_accounts = [
            acc
            for acc in list_accounts(database_file, project_id, platform_type="model")
            if acc.get("auth_status") == "authorized"
            and acc.get("metadata", {}).get("authorization_verified") is True
            and acc.get("metadata", {}).get("authorization_mode") != "simulation"
        ]
        model_names = list(dict.fromkeys(acc["platform"] for acc in real_accounts))
        account_ids = [int(acc["id"]) for acc in real_accounts]
        if model_names:
            for publish_record_id in sorted(set(published_record_ids_for_retest)):
                question_id = resolve_publish_question_id(database_file, publish_record_id)
                try:
                    plan_result = create_retest_plans(
                        database_file,
                        publish_record_id=publish_record_id,
                        model_names=model_names,
                        question_id=question_id,
                        account_ids=account_ids if question_id is not None else None,
                    )
                except Exception as exc:
                    if question_id is None:
                        retest_plan_errors.append(f"publish_record_id={publish_record_id}: {exc}")
                        continue
                    # 绑定校验失败（例如账号已被回收）时退回 draft 占位计划，
                    # 不能因此把整条作品的复测计划丢掉。
                    retest_plan_errors.append(
                        f"publish_record_id={publish_record_id}: 绑定失败退回草稿计划：{exc}"
                    )
                    try:
                        plan_result = create_retest_plans(
                            database_file,
                            publish_record_id=publish_record_id,
                            model_names=model_names,
                        )
                    except Exception as fallback_exc:
                        retest_plan_errors.append(
                            f"publish_record_id={publish_record_id}: {fallback_exc}"
                        )
                        continue
                auto_retest_plan_ids.extend(
                    int(p["id"]) for p in plan_result.get("created_plans", [])
                )

    return {
        "message_id": message_id,
        "created_count": len(created),
        "updated_count": len(updated),
        "archived_count": len(archived),
        "rekeyed_count": len(rekeyed),
        "skipped_existing_count": len(skipped),
        "created": created,
        "updated": updated,
        "archived": archived,
        "rekeyed": rekeyed,
        "skipped_existing": skipped,
        "indexing_check_ids": sorted(set(indexing_check_ids)),
        "auto_retest_plan_ids": auto_retest_plan_ids,
        "retest_plan_errors": retest_plan_errors,
    }
__all__ = [
    "CONTRACT_VERSION",
    "SOURCE_SYSTEM",
    "bind_content_task",
    "build_content_sync_plan",
    "import_content_sync_plan",
    "list_content_bindings",
    "list_content_inbox",
]
