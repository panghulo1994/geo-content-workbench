"""Content task向 GEO 回流的稳定事件映射与持久化 outbox。"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
import logging
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from tax_agents.geo_client import GeoClient, GeoClientError, GeoUpstreamResponse
from tax_agents.geo_export import build_geo_export, topic_keywords
from tax_agents import geo_source_identity as source_identity
from tax_agents.supervision import _fact_entry_is_verified


_LOGGER = logging.getLogger("tax_agents.geo_sync")
CONTRACT_VERSION = "content-geo.sync.v1"
SOURCE_KEY_MIGRATION_PLAN_VERSION = "content-geo.source-key-migration.v1"
SOURCE_SYSTEM = "content-workbench"
GEO_SYNC_MESSAGE_ID_PREFIX = "geo-content"
_IDENTIFIER = re.compile(r"^[A-Za-z0-9_.:-]+$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_SENSITIVE_KEY_PARTS = frozenset(
    {
        "apikey",
        "auth",
        "authentication",
        "authorization",
        "bearer",
        "cookie",
        "cookies",
        "code",
        "credential",
        "credentials",
        "key",
        "password",
        "passwd",
        "pwd",
        "secret",
        "session",
        "sig",
        "signature",
        "token",
    }
)
_SAFE_CONTRACT_KEY_NAMES = frozenset({
    "source_key",
    # 业务幂等键（operation_key / operation_keys），格式为 "<action>:<sha256>"，非凭据，可安全同步
    "operation_key",
    "operation_keys",
    # 执行回执中的业务状态码字段，值为整数或短字符串，非凭据
    "exit_code",
    "error_code",
    "status_code",
    # 监督报告、审批报告中的枚举业务码字段，值为 SCREAMING_SNAKE_CASE 枚举，非凭据
    "code",
    "reason_code",
    "violation_code",
})
_METRIC_FIELDS = (
    "exposure",
    "views",
    "play_count",
    "reads",
    "likes",
    "comments",
    "shares",
    "collects",
    "followers",
    "fans_gain",
    "revenue",
)
_METRIC_TYPES = {
    "exposure": "platform_exposure",
    "views": "platform_views",
    "play_count": "platform_plays",
    "reads": "platform_reads",
    "likes": "platform_likes",
    "comments": "platform_comments",
    "shares": "platform_shares",
    "collects": "platform_collects",
    "followers": "platform_followers",
    "fans_gain": "platform_fans_gain",
    "revenue": "platform_revenue",
}
_DELIVERABLE_STATUSES = frozenset({"applied", "reconciled", "verified", "sent"})
_GEO_RECORD_STATUSES = frozenset(
    {
        "draft",
        "ready",
        "queued",
        "running",
        "waiting_human",
        "completed",
        "failed",
        "stopped",
        "published",
        "archived",
        "stale",
    }
)


def _canonical_hash(value: Any) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return sha256(encoded).hexdigest()


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _validate_identifier(value: Any, label: str, *, maximum: int = 200) -> str:
    text = _text(value)
    if not text or len(text) > maximum or _IDENTIFIER.fullmatch(text) is None:
        raise ValueError(f"{label} 格式无效")
    return text


def _key_parts(key: str) -> set[str]:
    with_camel_boundaries = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key)
    return {
        part.casefold()
        for part in re.split(r"[^A-Za-z0-9]+", with_camel_boundaries)
        if part
    }


def _reject_sensitive_keys(value: Any, *, path: str) -> None:
    if isinstance(value, Mapping):
        for key, nested in value.items():
            key_text = str(key)
            if (
                key_text.casefold() not in _SAFE_CONTRACT_KEY_NAMES
                and _key_parts(key_text) & _SENSITIVE_KEY_PARTS
            ):
                raise ValueError(f"{path}.{key_text} 包含敏感键，拒绝同步")
            _reject_sensitive_keys(nested, path=f"{path}.{key_text}")
        return
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        for index, nested in enumerate(value):
            _reject_sensitive_keys(nested, path=f"{path}[{index}]")


def _artifact(
    task_view: Mapping[str, Any], artifact_type: str
) -> Mapping[str, Any] | None:
    raw_artifacts = task_view.get("active_artifacts")
    if isinstance(raw_artifacts, (str, bytes)) or not isinstance(
        raw_artifacts, Sequence
    ):
        return None
    candidates: list[tuple[int, int, Mapping[str, Any]]] = []
    for index, item in enumerate(raw_artifacts):
        if not isinstance(item, Mapping) or item.get("artifact_type") != artifact_type:
            continue
        version = item.get("version")
        version_number = version if isinstance(version, int) and not isinstance(version, bool) else 0
        candidates.append((version_number, index, item))
    return max(candidates, default=None, key=lambda candidate: candidate[:2])[2] if candidates else None


def _public_url(value: Any) -> str:
    text = _text(value)
    if not text:
        return ""
    try:
        parsed = urlsplit(text)
    except ValueError:
        return ""
    if (
        parsed.scheme.casefold() not in {"http", "https"}
        or parsed.hostname is None
        or parsed.username is not None
        or parsed.password is not None
        or bool(parsed.fragment)
    ):
        return ""
    for key, _ in parse_qsl(parsed.query, keep_blank_values=True):
        if _key_parts(key) & _SENSITIVE_KEY_PARTS:
            return ""
    return text


def _iso_datetime(value: Any, label: str) -> str:
    text = _text(value)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"{label} 必须是 ISO 日期时间") from None
    if parsed.tzinfo is None:
        raise ValueError(f"{label} 必须包含时区")
    return text


def _date_from(value: Any, *, fallback: str) -> str:
    text = _text(value)
    if text:
        try:
            if "T" in text or " " in text:
                return datetime.fromisoformat(text.replace("Z", "+00:00")).date().isoformat()
            return date.fromisoformat(text[:10]).isoformat()
        except ValueError:
            pass
    return datetime.fromisoformat(fallback.replace("Z", "+00:00")).date().isoformat()


def _content_format(value: Any) -> str:
    normalized = _text(value).casefold()
    if normalized in {"short_video", "video", "口播", "短视频"}:
        return "short_video"
    if normalized in {"xhs", "xiaohongshu", "小红书"}:
        return "xhs"
    if normalized in {"faq", "问答"}:
        return "faq"
    if normalized in {"fact_page", "事实页"}:
        return "fact_page"
    return "article"


def _source_key(prefix: str, *identity: Any) -> str:
    digest = _canonical_hash([str(item) for item in identity])[:24]
    return f"{prefix}:{digest}"


# 来源稳定身份统一由 geo_source_identity 提供（导出与同步共用同一字节合同）。
_SourceKeyIdentityError = source_identity.SourceKeyIdentityError


class _DuplicateSourceKeyIdentityError(_SourceKeyIdentityError):
    """当前快照把多个记录折叠到了同一个 source_key。"""


def _fact_identity_parts(
    item: Mapping[str, Any],
    *,
    source_url: str,
    claim: str,
) -> tuple[str, ...]:
    """返回事实记录的稳定身份；顺序必须与 source_key 生成契约一致。"""

    return source_identity.fact_identity_parts(
        item, source_url=source_url, claim=claim,
    )


def _fact_source_key(
    item: Mapping[str, Any],
    *,
    source_url: str,
    claim: str,
) -> str:
    """按稳定来源身份生成 key；可修订正文绝不抢占已有稳定身份。"""

    return _source_key(
        "fact",
        *_fact_identity_parts(item, source_url=source_url, claim=claim),
    )


def _migration_event_envelope(event: Mapping[str, Any], *, label: str) -> dict[str, Any]:
    if not isinstance(event, Mapping):
        raise ValueError(f"{label} 必须是对象")
    records = event.get("records")
    if isinstance(records, (str, bytes)) or not isinstance(records, Sequence):
        raise ValueError(f"{label}.records 必须是数组")
    source_revision = event.get("source_revision")
    if (
        not isinstance(source_revision, int)
        or isinstance(source_revision, bool)
        or source_revision < 1
    ):
        raise ValueError(f"{label}.source_revision 必须是正整数")
    artifact = event.get("artifact")
    project_id = artifact.get("project_id") if isinstance(artifact, Mapping) else None
    if project_id is not None and (
        not isinstance(project_id, int)
        or isinstance(project_id, bool)
        or project_id < 1
    ):
        raise ValueError(f"{label}.artifact.project_id 必须是正整数")
    return {
        "contract_version": _text(event.get("contract_version")),
        "source_system": _text(event.get("source_system")),
        "source_task_id": _text(event.get("source_task_id")),
        "source_revision": source_revision,
        "project_id": project_id,
        "records": records,
    }


def _migration_record_identity(
    record: Mapping[str, Any],
) -> tuple[str, tuple[str, ...]]:
    if not isinstance(record, Mapping):
        raise ValueError("record 必须是对象")
    source_key = _text(record.get("source_key"))
    kind = _text(record.get("kind"))
    if not source_key or not kind:
        raise ValueError("record 缺少 source_key 或 kind")
    if kind != "fact":
        return kind, ("source_key", source_key)
    metadata = record.get("metadata")
    if not isinstance(metadata, Mapping):
        raise ValueError("fact.metadata 必须是对象")
    identity_item = {
        "id": metadata.get("source_reference_id"),
        "source_kind": metadata.get("source_kind"),
        "source": metadata.get("source"),
        "document_number": metadata.get("document_number"),
        "title": record.get("title"),
        "publication_date": metadata.get("publication_date"),
    }
    return "fact", _fact_identity_parts(
        identity_item,
        source_url=_text(metadata.get("source_url")),
        claim=_text(metadata.get("claim")),
    )


def _trusted_delivered_payload(
    delivered_event: Mapping[str, Any],
) -> tuple[Mapping[str, Any], dict[str, Any]]:
    if not isinstance(delivered_event, Mapping):
        raise ValueError("delivered_outbox_event 必须是对象")
    if _text(delivered_event.get("status")) != "delivered":
        raise ValueError("source_key migration 旧基线必须是 delivered outbox payload")
    payload = delivered_event.get("payload")
    if not isinstance(payload, Mapping):
        raise ValueError("delivered_outbox_event.payload 必须是对象")
    payload_hash = _text(delivered_event.get("payload_hash"))
    if _SHA256.fullmatch(payload_hash) is None or _canonical_hash(payload) != payload_hash:
        raise ValueError("delivered outbox payload_hash 校验失败")
    message_id = _text(delivered_event.get("message_id"))
    receipt = delivered_event.get("receipt")
    if not isinstance(receipt, Mapping):
        raise ValueError("delivered receipt 必须是对象")
    if _text(receipt.get("message_id")) != message_id:
        raise ValueError("delivered receipt.message_id 与 wrapper 不一致")
    receipt_hash = _text(receipt.get("source_payload_hash"))
    if receipt_hash and receipt_hash != payload_hash:
        raise ValueError("delivered receipt.source_payload_hash 校验失败")
    task_id = _text(delivered_event.get("task_id"))
    source_revision = delivered_event.get("source_revision")
    project_id = delivered_event.get("project_id")
    if message_id != _text(payload.get("message_id")):
        raise ValueError("delivered wrapper message_id 与 payload 不一致")
    if task_id != _text(payload.get("source_task_id")):
        raise ValueError("delivered wrapper task_id 与 payload 不一致")
    if source_revision != payload.get("source_revision"):
        raise ValueError("delivered wrapper source_revision 与 payload 不一致")
    if (
        not isinstance(project_id, int)
        or isinstance(project_id, bool)
        or project_id < 1
    ):
        raise ValueError("delivered wrapper project_id 必须是正整数")
    payload_artifact = payload.get("artifact")
    payload_project_id = (
        payload_artifact.get("project_id")
        if isinstance(payload_artifact, Mapping)
        else None
    )
    if payload_project_id is not None and payload_project_id != project_id:
        raise ValueError("delivered wrapper project_id 与 payload 不一致")
    return payload, {
        "message_id": message_id,
        "payload_hash": payload_hash,
        "project_id": project_id,
    }


def plan_geo_source_key_migration(
    delivered_outbox_event: Mapping[str, Any],
    current_event: Mapping[str, Any],
) -> dict[str, Any]:
    """只读比较两个快照，分类 source_key 变化并生成稳定审计哈希。"""

    previous_payload, delivered = _trusted_delivered_payload(delivered_outbox_event)
    previous = _migration_event_envelope(previous_payload, label="previous_event.payload")
    previous["project_id"] = delivered["project_id"]
    current = _migration_event_envelope(current_event, label="current_event")
    for field in ("contract_version", "source_system", "source_task_id"):
        if not previous[field] or previous[field] != current[field]:
            raise ValueError(f"GEO source_key migration {field} 不一致")
    if (
        current["project_id"] is not None
        and previous["project_id"] != current["project_id"]
    ):
        raise ValueError("GEO source_key migration project_id 不一致")
    current["project_id"] = previous["project_id"]
    if current["source_revision"] < previous["source_revision"]:
        raise ValueError("current_event.source_revision 不得低于 previous_event")

    sides: dict[str, dict[tuple[str, tuple[str, ...]], list[str]]] = {
        "old": {},
        "new": {},
    }
    key_identities: dict[str, dict[str, list[tuple[str, tuple[str, ...]]]]] = {
        "old": {},
        "new": {},
    }
    invalid: list[dict[str, Any]] = []
    current_key_mismatches: set[tuple[str, tuple[str, ...]]] = set()
    for side, records in (("old", previous["records"]), ("new", current["records"])):
        for record in records:
            source_key = _text(record.get("source_key")) if isinstance(record, Mapping) else ""
            kind = _text(record.get("kind")) if isinstance(record, Mapping) else ""
            try:
                identity = _migration_record_identity(record)
            except ValueError:
                invalid.append(
                    {
                        "kind": kind or "unknown",
                        "identity_hash": _canonical_hash(
                            ["invalid", side, kind, source_key]
                        ),
                        "old_source_keys": [source_key] if side == "old" and source_key else [],
                        "new_source_keys": [source_key] if side == "new" and source_key else [],
                        "reason": "stable_identity_missing",
                    }
                )
                continue
            sides[side].setdefault(identity, []).append(source_key)
            key_identities[side].setdefault(source_key, []).append(identity)
            if side == "new" and identity[0] == "fact":
                expected_source_key = _source_key("fact", *identity[1])
                if source_key != expected_source_key:
                    current_key_mismatches.add(identity)

    forced_ambiguous: dict[tuple[str, tuple[str, ...]], str] = {}
    for identity in current_key_mismatches:
        forced_ambiguous[identity] = "current_source_key_not_stable"
    for side in ("old", "new"):
        for identities in key_identities[side].values():
            if len(identities) > 1:
                for identity in identities:
                    forced_ambiguous[identity] = "duplicate_source_key"
    for source_key in set(key_identities["old"]) & set(key_identities["new"]):
        old_identities = set(key_identities["old"][source_key])
        new_identities = set(key_identities["new"][source_key])
        if old_identities != new_identities:
            for identity in old_identities | new_identities:
                forced_ambiguous[identity] = "source_key_identity_drift"

    unchanged: list[dict[str, Any]] = []
    rekey: list[dict[str, Any]] = []
    added: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    ambiguous = list(invalid)
    for identity in set(sides["old"]) | set(sides["new"]):
        kind, identity_parts = identity
        identity_hash = _canonical_hash([kind, *identity_parts])
        old_keys = sorted(sides["old"].get(identity, []))
        new_keys = sorted(sides["new"].get(identity, []))
        reason = forced_ambiguous.get(identity)
        if reason is None and len(old_keys) <= 1 and len(new_keys) <= 1:
            if old_keys and new_keys:
                if old_keys[0] == new_keys[0]:
                    unchanged.append(
                        {
                            "kind": kind,
                            "identity_hash": identity_hash,
                            "source_key": old_keys[0],
                        }
                    )
                else:
                    rekey.append(
                        {
                            "kind": kind,
                            "identity_hash": identity_hash,
                            "old_source_key": old_keys[0],
                            "new_source_key": new_keys[0],
                        }
                    )
            elif new_keys:
                added.append(
                    {
                        "kind": kind,
                        "identity_hash": identity_hash,
                        "source_key": new_keys[0],
                    }
                )
            else:
                removed.append(
                    {
                        "kind": kind,
                        "identity_hash": identity_hash,
                        "source_key": old_keys[0],
                    }
                )
            continue
        ambiguous.append(
            {
                "kind": kind,
                "identity_hash": identity_hash,
                "old_source_keys": old_keys,
                "new_source_keys": new_keys,
                "reason": reason or "identity_not_one_to_one",
            }
        )

    unchanged.sort(key=lambda item: (item["source_key"], item["kind"]))
    rekey.sort(
        key=lambda item: (
            item["old_source_key"],
            item["new_source_key"],
            item["kind"],
        )
    )
    added.sort(key=lambda item: (item["source_key"], item["kind"]))
    removed.sort(key=lambda item: (item["source_key"], item["kind"]))
    ambiguous.sort(
        key=lambda item: (
            item["kind"],
            item["old_source_keys"],
            item["new_source_keys"],
            item["reason"],
            item["identity_hash"],
        )
    )
    plan = {
        "plan_version": SOURCE_KEY_MIGRATION_PLAN_VERSION,
        "contract_version": previous["contract_version"],
        "source_system": previous["source_system"],
        "source_task_id": previous["source_task_id"],
        "project_id": previous["project_id"],
        "from_message_id": delivered["message_id"],
        "from_revision": previous["source_revision"],
        "from_payload_hash": delivered["payload_hash"],
        "to_message_id": _text(current_event.get("message_id")),
        "to_revision": current["source_revision"],
        "to_payload_hash": _canonical_hash(current_event),
        "unchanged": unchanged,
        "rekey": rekey,
        "new": added,
        "removed": removed,
        "ambiguous": ambiguous,
        "migration_required": bool(rekey or ambiguous),
    }
    plan["plan_hash"] = _canonical_hash(plan)
    return plan


class GeoSourceKeyMigrationRequired(ValueError):
    """历史 delivered key 需要人工迁移审计；调用方不得入队或投递。"""

    code = "GEO_SOURCE_KEY_MIGRATION_REQUIRED"

    def __init__(self, plan: Mapping[str, Any]) -> None:
        self.plan = deepcopy(dict(plan))
        self.plan_hash = _text(self.plan.get("plan_hash"))
        self.rekey_count = len(self.plan.get("rekey", []))
        self.ambiguous_count = len(self.plan.get("ambiguous", []))
        self.baseline_message_id = _text(self.plan.get("from_message_id"))
        self.current_revision = self.plan.get("to_revision")
        super().__init__(
            "检测到历史已送达事实 source_key 迁移或无法唯一映射；"
            "未入队、未投递，请先执行迁移审计"
        )


def _blocked_source_key_plan(
    *,
    task_id: str,
    project_id: int,
    baseline_message_id: str,
    baseline_revision: int,
    baseline_payload_hash: str,
    current_message_id: str,
    current_revision: int,
    reason: str,
    current_payload_hash: str = "",
    current_input_hash: str = "",
) -> dict[str, Any]:
    ambiguous = [
        {
            "kind": "unknown",
            "identity_hash": _canonical_hash(
                [task_id, baseline_message_id, current_message_id, reason]
            ),
            "old_source_keys": [],
            "new_source_keys": [],
            "reason": reason,
        }
    ]
    plan = {
        "plan_version": SOURCE_KEY_MIGRATION_PLAN_VERSION,
        "contract_version": CONTRACT_VERSION,
        "source_system": SOURCE_SYSTEM,
        "source_task_id": task_id,
        "project_id": project_id,
        "from_message_id": baseline_message_id,
        "from_revision": baseline_revision,
        "from_payload_hash": baseline_payload_hash,
        "to_message_id": current_message_id,
        "to_revision": current_revision,
        "to_payload_hash": current_payload_hash,
        "current_input_hash": current_input_hash,
        "unchanged": [],
        "rekey": [],
        "new": [],
        "removed": [],
        "ambiguous": ambiguous,
        "migration_required": True,
    }
    plan["plan_hash"] = _canonical_hash(plan)
    return plan


def _reject_duplicate_source_keys(records: Sequence[Mapping[str, Any]]) -> None:
    seen: dict[str, int] = {}
    for index, record in enumerate(records):
        if not isinstance(record, Mapping):
            raise ValueError(f"records[{index}] 必须是对象")
        source_key = _text(record.get("source_key"))
        if not source_key:
            raise ValueError(f"records[{index}].source_key 不能为空")
        previous = seen.get(source_key)
        if previous is not None:
            raise _DuplicateSourceKeyIdentityError(
                "同一 GEO 同步事件中 source_key 重复: "
                f"{source_key}（records[{previous}] 与 records[{index}]）"
            )
        seen[source_key] = index


def _record(
    *,
    source_key: str,
    kind: str,
    title: str,
    body: str,
    status: str,
    metadata: Mapping[str, Any],
    relation_source_keys: Sequence[str] = (),
) -> dict[str, Any]:
    clean_title = _text(title)
    clean_body = _text(body)
    if not clean_title:
        raise ValueError("GEO 同步记录标题不能为空")
    if len(clean_title) > 200:
        clean_title = clean_title[:200]
    if len(clean_body) > 10_000:
        raise ValueError("GEO 同步记录正文超过 10000 字符")
    if status not in _GEO_RECORD_STATUSES:
        raise ValueError("GEO 同步记录状态无效")
    clean_metadata = deepcopy(dict(metadata))
    if len(clean_metadata) > 80:
        raise ValueError("GEO 同步记录 metadata 字段过多")
    if len(json.dumps(clean_metadata, ensure_ascii=False).encode("utf-8")) > 50_000:
        raise ValueError("GEO 同步记录 metadata 超过 50KB")
    clean_relations = list(dict.fromkeys(relation_source_keys))
    if len(clean_relations) > 20:
        raise ValueError("GEO 同步记录关系超过 20 条")
    return {
        "source_key": _validate_identifier(source_key, "source_key", maximum=240),
        "kind": kind,
        "title": clean_title,
        "body": clean_body,
        "status": status,
        "metadata": clean_metadata,
        "relation_source_keys": clean_relations,
    }


def _fact_records(export: Mapping[str, Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    raw_sources = export.get("content_sources")
    if not isinstance(raw_sources, list):
        return result
    for item in raw_sources:
        if not isinstance(item, Mapping):
            continue
        source_url = source_identity.public_source_url(item.get("url"))
        # 无链接也须经过共用稳定身份门；发布主体/日期本身不足以标识来源。
        claim = _text(item.get("claim"))
        title = _text(item.get("title")) or claim or _text(item.get("source"))
        source_key = _fact_source_key(
            item,
            source_url=source_url,
            claim=claim,
        )
        # 包批准不等于逐条已验证：只有逐条核验边界成立才升级为 verified。
        verification_status = "pending"
        fact_source_kind = _text(item.get("fact_source_kind"))
        provided_policy = (
            item.get("verification_basis") == "provided_material"
            and fact_source_kind not in {"case_news", "qa", "data"}
        )
        if (
            item.get("source_kind") == "approved_fact"
            and not provided_policy
            and not item.get("verification_conflict", False)
            and _fact_entry_is_verified({**item, "source_kind": fact_source_kind})
        ):
            verification_status = "verified"
        metadata = {
            "verification_status": verification_status,
            "source_url": source_url,
            "claim": claim,
            "source": _text(item.get("source")),
            "issuer": _text(item.get("issuer")),
            "publication_date": _text(item.get("publication_date")),
            "document_number": _text(item.get("document_number")),
            "source_kind": _text(item.get("source_kind")),
            "source_reference_id": _text(item.get("id")),
            "applicable_scope": (
                _text(item.get("applicable_subject"))
                or _text(item.get("applicable_scope"))
                or claim
                or "待核验"
            ),
            "conclusion": _text(item.get("conclusion")) or claim or "待核验",
            "limitations": _text(item.get("limitations")),
            "applicable_time": _text(item.get("applicable_time")),
        }
        if item.get("source_kind") == "approved_fact":
            for field in (
                "fact_source_kind", "verification_basis", "validity_status",
                "limitations", "topic_slot", "article_clause", "effective_date",
                "superseded_by", "quantitative_threshold", "applicable_time",
            ):
                metadata[field] = _text(item.get(field))
            if isinstance(item.get("verification_evidence"), list):
                metadata["verification_evidence"] = deepcopy(item["verification_evidence"])
                metadata["topic_slots"] = deepcopy(item["topic_slots"])
                metadata["verification_conflict"] = bool(item["verification_conflict"])
        if isinstance(item.get("issuers"), list):
            metadata["issuers"] = deepcopy(item["issuers"])
        result.append(
            _record(
                source_key=source_key,
                kind="fact",
                title=title or "Verified content source",
                body=claim or title,
                status="ready",
                metadata=metadata,
            )
        )
    return result

def _clean_question_title(raw: Any) -> str:
    title = _text(raw) or "Content task question"
    for suffix in (" · 完整创作", " · 选题确认", " · 选题"):
        if title.endswith(suffix):
            title = title[: -len(suffix)].strip()
    return title or "Content task question"


def _question_record(
    task: Mapping[str, Any], *, primary_keyword: str = ""
) -> dict[str, Any]:
    title = _clean_question_title(task.get("title"))
    body = _text(task.get("user_request")) or title
    # GEO 用 keyword 当检索词跑模型问答。标题是编辑语气的长句，不是用户会输入的
    # 查询；已批准选题的 primary_keyword 才是。存量任务没有该字段时才回落到标题。
    keyword = _text(primary_keyword) or title
    return _record(
        source_key="question:primary",
        kind="question",
        title=title,
        body=body,
        status="ready",
        metadata={
            "keyword": keyword[:120],
            "intent": "information",
            "priority": "medium",
            "target_models": [],
        },
    )

def _content_records(
    export: Mapping[str, Any],
    task: Mapping[str, Any],
    *,
    fact_keys: Sequence[str],
) -> list[dict[str, Any]]:
    raw = export.get("approved_platform_content")
    if not isinstance(raw, Mapping):
        return []
    result: list[dict[str, Any]] = []
    for platform in sorted(raw):
        item = raw.get(platform)
        if not isinstance(item, Mapping):
            continue
        result.append(
            _record(
                source_key=f"content:{_validate_identifier(platform, 'platform', maximum=120)}",
                kind="content",
                title=_text(item.get("title")) or _text(task.get("title")),
                body=_text(item.get("body")) or _text(item.get("publish_text")),
                status="ready",
                metadata={
                    "content_format": _content_format(task.get("content_type")),
                    "target_channel": platform,
                    "review_status": "approved",
                    "publish_text": _text(item.get("publish_text")),
                    "first_comment": _text(item.get("first_comment")),
                    "tags": deepcopy(item.get("tags") or []),
                    "content_hash": _text(item.get("content_hash")),
                },
                relation_source_keys=[*fact_keys[:19], "question:primary"],
            )
        )
    return result


def _supplement_publication_records(task_view: Mapping[str, Any], existing: list[dict[str, Any]]) -> list[dict[str, Any]]:
    from tax_agents.publication_supplement import validate_existing_wechat, validate_publication_chain, validate_published_at, validate_wechat_publication_url

    supplement = _artifact(task_view, "published_work_supplement")
    if not supplement:
        return []
    content = supplement.get("content")
    confirmed = _artifact(task_view, "manual_publish_confirmation")
    approved = _artifact(task_view, "approved_delivery_package")
    if not isinstance(content, Mapping) or not confirmed or not approved:
        raise ValueError("公众号补录缺少批准稿或发布确认")
    decision_id = validate_publication_chain(approved, confirmed)
    if (content.get("approved_artifact_id") != approved.get("artifact_id")
            or content.get("approved_content_hash") != approved.get("content_hash")
            or content.get("decision_id") != decision_id):
        raise ValueError("公众号补录绑定的批准稿或发布决定已变化")
    works = content.get("works")
    if not isinstance(works, Mapping) or set(works) != {"wechat"} or not isinstance(works["wechat"], Mapping):
        raise ValueError("公众号补录格式无效")
    item = works["wechat"]
    url = validate_wechat_publication_url(item.get("work_url"))
    published_at = validate_published_at(item.get("published_at", ""))
    validate_existing_wechat(confirmed, url, published_at)
    prior = next((record for record in existing if record.get("source_key") == "publish:wechat"), None)
    if prior:
        metadata = prior["metadata"]
        if validate_wechat_publication_url(metadata.get("published_url")) != url:
            raise ValueError("公众号补录与已有发布记录冲突")
        old_time = metadata.get("published_at")
        if old_time and published_at and datetime.fromisoformat(old_time) != datetime.fromisoformat(published_at):
            raise ValueError("公众号补录与已有发表时间冲突")
        if published_at and not old_time:
            metadata["published_at"] = published_at
        metadata["supplement_artifact_id"] = supplement["artifact_id"]
        metadata["supplement_source"] = "human_attested_supplement"
        return []
    metadata = {"channel": "wechat", "receipt_status": "published", "published_url": url,
                "confirmation_artifact_id": confirmed["artifact_id"], "supplement_artifact_id": supplement["artifact_id"], "source": "human_attested_supplement"}
    if published_at:
        metadata["published_at"] = published_at
    return [_record(source_key="publish:wechat", kind="publish", title="wechat 发布确认", body=url,
                    status="published", metadata=metadata, relation_source_keys=["content:wechat"])]


def _publication_records(
    task_view: Mapping[str, Any],
    export: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """构建 publish 类型记录。

    数据源优先级：
    1. manual_publish_confirmation.content.published_works（人工确认字典，含 published_at）
    2. export["published_works"]（url_harvest_result 采集列表，无 published_at）
    """
    artifact = _artifact(task_view, "manual_publish_confirmation")
    raw_works: Mapping[str, Any] | None = None
    confirmation_artifact_id = ""
    if artifact is not None and isinstance(artifact.get("content"), Mapping):
        content = artifact["content"]
        _reject_sensitive_keys(content, path="manual_publish_confirmation.content")
        candidate = content.get("published_works")
        if isinstance(candidate, Mapping):
            raw_works = candidate
            confirmation_artifact_id = _text(artifact.get("artifact_id"))

    result: list[dict[str, Any]] = []

    # ── 优先路径：manual_publish_confirmation ──
    if raw_works:
        for platform in sorted(raw_works):
            item = raw_works.get(platform)
            if not isinstance(item, Mapping):
                continue
            url = _public_url(item.get("work_url") or item.get("published_url"))
            if not url:
                continue
            metadata: dict[str, Any] = {
                "channel": str(platform),
                "receipt_status": "published",
                "published_url": url,
                "confirmation_artifact_id": confirmation_artifact_id,
            }
            published_at = _text(item.get("published_at"))
            if published_at:
                metadata["published_at"] = _iso_datetime(published_at, "published_at")
            result.append(
                _record(
                    source_key=f"publish:{_validate_identifier(platform, 'platform', maximum=120)}",
                    kind="publish",
                    title=f"{platform} 发布确认",
                    body=url,
                    status="published",
                    metadata=metadata,
                    relation_source_keys=[f"content:{platform}"],
                )
            )
        return result + _supplement_publication_records(task_view, result)

    # ── 回退路径：export["published_works"]（来自 url_harvest_result）──
    if export is not None:
        harvested_list = export.get("published_works")
        if isinstance(harvested_list, list):
            for item in harvested_list:
                if not isinstance(item, Mapping):
                    continue
                platform = _text(item.get("platform"))
                url = _public_url(item.get("work_url") or item.get("url"))
                if not platform or not url:
                    continue
                metadata = {
                    "channel": platform,
                    "receipt_status": "published",
                    "published_url": url,
                    "source": "url_harvest_result",
                }
                work_id = _text(item.get("work_id", ""))
                if work_id:
                    metadata["work_id"] = work_id
                harvested_at = _text(item.get("harvested_at", ""))
                if harvested_at:
                    metadata["harvested_at"] = harvested_at
                result.append(
                    _record(
                        source_key=f"publish:{_validate_identifier(platform, 'platform', maximum=120)}",
                        kind="publish",
                        title=f"{platform} 发布确认",
                        body=url,
                        status="published",
                        metadata=metadata,
                        relation_source_keys=[f"content:{platform}"],
                    )
                )

    return result + _supplement_publication_records(task_view, result)


def _is_baseline_metric(item: Mapping[str, Any]) -> bool:
    """Workflow placeholders are not observed platform performance, including zeros."""
    return (
        item.get("is_baseline") is True
        or _text(item.get("metrics_type")) == "t0_initial_baseline"
        or _text(item.get("sample_window")) == "0h_baseline"
        or _text(item.get("status")) == "published_t0"
    )


def _metric_rows(export: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    package = export.get("platform_metrics")
    if not isinstance(package, Mapping) or _is_baseline_metric(package):
        return []
    rows: list[Mapping[str, Any]] = []
    raw_rows = package.get("metrics")
    if isinstance(raw_rows, list):
        rows.extend(item for item in raw_rows if isinstance(item, Mapping))
    raw_platforms = package.get("platforms")
    if isinstance(raw_platforms, Mapping):
        for platform, item in raw_platforms.items():
            if isinstance(item, Mapping):
                rows.append({"platform": str(platform), **dict(item)})
    return [row for row in rows if not _is_baseline_metric(row)]


def _metric_records(
    export: Mapping[str, Any], *, generated_at: str
) -> list[dict[str, Any]]:
    package = export.get("platform_metrics")
    package_time = package.get("timestamp") if isinstance(package, Mapping) else None
    result: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for row in _metric_rows(export):
        platform = _text(row.get("platform"))
        if not platform:
            continue
        measured_at = _date_from(
            row.get("recorded_at") or row.get("captured_at") or package_time,
            fallback=generated_at,
        )
        source_url = _public_url(row.get("url") or row.get("work_url"))
        for field in _METRIC_FIELDS:
            value = row.get(field)
            if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            identity = (platform, field, measured_at)
            if identity in seen:
                continue
            seen.add(identity)
            metadata: dict[str, Any] = {
                "platform": platform,
                "metric_type": _METRIC_TYPES[field],
                "metric_value": value,
                "measured_at": measured_at,
                "source_metric": field,
            }
            if source_url:
                metadata["source_url"] = source_url
            for key in ("metrics_type", "sample_window", "captured_at", "recorded_at"):
                if _text(row.get(key)):
                    metadata[key] = row[key]
            relation = [f"publish:{platform}"] if source_url else [f"content:{platform}"]
            result.append(
                _record(
                    source_key=(
                        f"metric:{_validate_identifier(platform, 'platform', maximum=120)}:"
                        f"{field}:{measured_at}"
                    ),
                    kind="metric",
                    title=f"{platform} {field}",
                    body=str(value),
                    status="completed",
                    metadata=metadata,
                    relation_source_keys=relation,
                )
            )
    return result


def _first_comment_records(task_view: Mapping[str, Any]) -> list[dict[str, Any]]:
    artifact = _artifact(task_view, "first_comment_receipt")
    if artifact is None or not isinstance(artifact.get("content"), Mapping):
        return []
    content = artifact["content"]
    _reject_sensitive_keys(content, path="first_comment_receipt.content")
    task_id = _text(task_view.get("task", {}).get("task_id")) if isinstance(task_view.get("task"), Mapping) else ""
    content_task_id = _text(content.get("task_id"))
    if content_task_id and content_task_id != task_id:
        raise ValueError("first_comment_receipt.task_id 与顶层 task_id 不一致")
    raw_results = content.get("platform_results")
    if not isinstance(raw_results, Mapping):
        return []
    result: list[dict[str, Any]] = []
    for platform in sorted(raw_results):
        item = raw_results.get(platform)
        if not isinstance(item, Mapping) or _text(item.get("status")) not in _DELIVERABLE_STATUSES:
            continue
        result.append(
            _record(
                source_key=f"action:first_comment:{_validate_identifier(platform, 'platform', maximum=120)}",
                kind="action",
                title=f"{platform} 首评已核验",
                body=_text(item.get("text")) or "首评已完成并回读核验",
                status="completed",
                metadata={
                    "action_type": "follow_up",
                    "priority": "low",
                    "owner": SOURCE_SYSTEM,
                    "platform": platform,
                    "receipt_status": _text(item.get("status")),
                    "work_url": _public_url(item.get("work_url")),
                    "receipt_artifact_id": _text(artifact.get("artifact_id")),
                },
                relation_source_keys=[f"publish:{platform}"],
            )
        )
    return result


def _manual_self_review_records(export: Mapping[str, Any]) -> list[dict[str, Any]]:
    review = export.get("manual_self_review")
    results = review.get("platform_results") if isinstance(review, Mapping) else None
    if not isinstance(results, Mapping):
        return []
    records: list[dict[str, Any]] = []
    for platform, item in sorted(results.items()):
        if not isinstance(platform, str) or not isinstance(item, Mapping):
            continue
        status = item.get("status")
        if status not in {"posted_manually", "not_posted"}:
            continue
        record_status = "published" if status == "posted_manually" else "ready"
        records.append(
            _record(
                source_key=f"action:self_review:{_validate_identifier(platform, 'platform', maximum=120)}",
                kind="action",
                title=f"{platform} 发布后自评登记",
                body="操作人确认已手动发布自评。平台发布状态为人工声明，非机器回读核验。"
                if status == "posted_manually"
                else "操作人登记本次未发布自评。",
                status=record_status,
                metadata={
                    "action_type": "manual_self_review",
                    "priority": "medium",
                    "owner": "operator",
                    "platform": platform,
                    "operator_attested_status": status,
                    "machine_readback_verified": False,
                    "submission_mode": "manual",
                },
                relation_source_keys=[f"publish:{platform}"],
            )
        )
    return records


def _extra_question_records(
    task_view: Mapping[str, Any], *, primary_keyword: str = ""
) -> list[dict[str, Any]]:
    topic = _artifact(task_view, "approved_topic")
    content = topic.get("content") if isinstance(topic, Mapping) else None
    raw_questions = content.get("geo_questions") if isinstance(content, Mapping) else None
    if not isinstance(raw_questions, list):
        return []
    seen = {_text(primary_keyword).casefold()} if _text(primary_keyword) else set()
    records: list[dict[str, Any]] = []
    for raw in raw_questions:
        text = _text(raw)
        if not text:
            continue
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        idx = len(records) + 1
        records.append(
            _record(
                source_key=f"question:extra:{idx}",
                kind="question",
                title=text[:200],
                body=text,
                status="ready",
                metadata={
                    "keyword": text[:120],
                    "intent": "information",
                    "priority": "medium",
                    "target_models": [],
                },
            )
        )
        if len(records) >= 6:
            break
    return records


def _external_work_records(
    task_view: Mapping[str, Any],
    existing: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    from tax_agents.publication_supplement import (
        normalize_external_video_platform,
        validate_external_video_url,
        validate_published_at,
    )

    artifact = _artifact(task_view, "external_published_works")
    if not artifact or not isinstance(artifact.get("content"), Mapping):
        return []
    works = artifact["content"].get("works")
    if not isinstance(works, Mapping):
        return []
    existing_keys = {str(item.get("source_key") or "") for item in existing}
    result: list[dict[str, Any]] = []
    for raw_platform in sorted(works):
        item = works.get(raw_platform)
        if not isinstance(item, Mapping):
            continue
        platform = normalize_external_video_platform(str(raw_platform))
        source_key = f"publish:{_validate_identifier(platform, 'platform', maximum=120)}"
        if source_key in existing_keys:
            continue
        url = validate_external_video_url(platform, str(item.get("work_url") or item.get("url") or ""))
        published_at = validate_published_at(str(item.get("published_at") or "").strip())
        title = _text(item.get("title")) or f"{platform} 外部视频作品"
        metadata: dict[str, Any] = {
            "channel": platform,
            "receipt_status": "published",
            "published_url": url,
            "source": "external_video_supplement",
            "supplement_artifact_id": _text(artifact.get("artifact_id")),
        }
        if published_at:
            metadata["published_at"] = published_at
        result.append(
            _record(
                source_key=source_key,
                kind="publish",
                title=title,
                body=url,
                status="published",
                metadata=metadata,
                relation_source_keys=["question:primary"],
            )
        )
    return result


def build_geo_sync_event(
    task_view: Mapping[str, Any],
    *,
    project_id: int,
    generated_at: str | None = None,
    daily_root: str | Path | None = None,
    source_execution_mode: str | None = None,
) -> dict[str, Any]:
    """把Content task projection to a native GEO record event；不写库、不联网。"""

    if not isinstance(project_id, int) or isinstance(project_id, bool) or project_id < 1:
        raise ValueError("project_id 必须是正整数")
    if not isinstance(task_view, Mapping):
        raise ValueError("task_view 必须是对象")
    task = task_view.get("task")
    if not isinstance(task, Mapping):
        raise ValueError("task_view.task 必须是对象")
    task_id = _validate_identifier(task.get("task_id"), "task_id")
    revision = task.get("revision")
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
        raise ValueError("task.revision 必须是正整数")
    if generated_at is None:
        generated_at = datetime.now(timezone.utc).isoformat()
    occurred_at = _iso_datetime(generated_at, "generated_at")
    execution_mode = (
        _text(source_execution_mode)
        or _text(task.get("execution_mode"))
        or _text(task_view.get("execution_mode"))
    )
    if execution_mode not in {"real", "simulation", "test_fixture"}:
        raise ValueError("source_execution_mode 无效")
    export = build_geo_export(
        task_view,
        daily_root=daily_root,
        generated_at=occurred_at,
    )

    facts = _fact_records(export)
    primary_kw = topic_keywords(task_view)[0]
    question = _question_record(task, primary_keyword=primary_kw)
    extra_questions = _extra_question_records(task_view, primary_keyword=primary_kw)
    contents = _content_records(
        export,
        task,
        fact_keys=[item["source_key"] for item in facts],
    )
    publications = _publication_records(task_view, export=export)
    external_publications = _external_work_records(task_view, publications)
    metrics = _metric_records(export, generated_at=occurred_at)
    actions = _first_comment_records(task_view)
    self_review_records = _manual_self_review_records(export)
    records = [
        *facts,
        question,
        *extra_questions,
        *contents,
        *publications,
        *external_publications,
        *metrics,
        *actions,
        *self_review_records,
    ]
    _reject_duplicate_source_keys(records)
    available_keys = {item["source_key"] for item in records}
    for item in records:
        item["relation_source_keys"] = [
            key for key in item["relation_source_keys"] if key in available_keys
        ]
    if not records or len(records) > 100:
        raise ValueError("GEO 同步记录必须为 1 到 100 条")
    _reject_sensitive_keys(records, path="records")

    artifact_core = {
        "project_id": project_id,
        "task_id": task_id,
        "revision": revision,
        "records": records,
    }
    artifact_hash = _canonical_hash(artifact_core)
    return {
        "contract_version": CONTRACT_VERSION,
        "message_id": f"{GEO_SYNC_MESSAGE_ID_PREFIX}:{task_id}:r{revision}",
        "event_type": "workspace.snapshot",
        "source_system": SOURCE_SYSTEM,
        "source_task_id": task_id,
        "source_revision": revision,
        "source_execution_mode": execution_mode,
        "occurred_at": occurred_at,
        "artifact": {
            "artifact_id": f"geo-content-snapshot:{task_id}:r{revision}",
            "artifact_type": "content_workflow_snapshot",
            "artifact_version": revision,
            "artifact_hash": artifact_hash,
        },
        "records": records,
        "confirmed": False,
    }

def build_geo_rekey_sync_event(
    task_view: Mapping[str, Any],
    migration_plan: Mapping[str, Any],
    *,
    project_id: int | None = None,
    generated_at: str | None = None,
    daily_root: str | Path | None = None,
    source_execution_mode: str | None = None,
) -> dict[str, Any]:
    """基于任务视图与迁移计划构造附带 previous_source_key 的同步事件。"""
    if not isinstance(task_view, Mapping):
        raise ValueError("task_view 必须是字典对象")
    if not isinstance(migration_plan, Mapping):
        raise ValueError("migration_plan 必须是字典对象")

    resolved_project_id = project_id
    if resolved_project_id is None:
        plan_pid = migration_plan.get("project_id")
        if isinstance(plan_pid, int) and not isinstance(plan_pid, bool) and plan_pid > 0:
            resolved_project_id = plan_pid
        else:
            resolved_project_id = 1

    # 如果传入的已经是事件 payload（含有 records 且不含 task 字典），直接深拷贝使用；否则调用 build_geo_sync_event
    if "records" in task_view and "contract_version" in task_view and "task" not in task_view:
        base_event = deepcopy(dict(task_view))
    else:
        base_event = build_geo_sync_event(
            task_view,
            project_id=resolved_project_id,
            generated_at=generated_at,
            daily_root=daily_root,
            source_execution_mode=source_execution_mode,
        )

    rekey_list = migration_plan.get("rekey")
    if not isinstance(rekey_list, list):
        raise ValueError("migration_plan 中的 rekey 字段必须是列表")

    rekey_map: dict[str, str] = {}
    for entry in rekey_list:
        if not isinstance(entry, Mapping):
            raise ValueError("migration_plan.rekey 列表项必须是字典")
        old_key = _text(entry.get("old_source_key"))
        new_key = _text(entry.get("new_source_key"))
        if not old_key or not new_key:
            raise ValueError("migration_plan.rekey 项必须包含 old_source_key 和 new_source_key")
        rekey_map[new_key] = old_key

    records = base_event.get("records")
    if not isinstance(records, list):
        raise ValueError("事件中的 records 必须是列表")

    found_new_keys: set[str] = set()
    modified_records: list[dict[str, Any]] = []
    for item in records:
        record_copy = deepcopy(dict(item))
        source_key = _text(record_copy.get("source_key"))
        if source_key in rekey_map:
            record_copy["previous_source_key"] = rekey_map[source_key]
            found_new_keys.add(source_key)
        modified_records.append(record_copy)

    missing_new_keys = set(rekey_map.keys()) - found_new_keys
    if missing_new_keys:
        raise ValueError(
            f"migration_plan 中的 new_source_key 未在 event.records 中找到: {sorted(missing_new_keys)}"
        )

    base_event["records"] = modified_records
    task_id = _text(base_event.get("source_task_id"))
    revision = base_event.get("source_revision")
    artifact_core = {
        "task_id": task_id,
        "revision": revision,
        "records": modified_records,
    }
    artifact_hash = _canonical_hash(artifact_core)
    artifact_dict = dict(base_event.get("artifact") or {})
    artifact_dict["artifact_hash"] = artifact_hash
    base_event["artifact"] = artifact_dict

    return base_event


def validate_rekey_import_result(
    import_result: Mapping[str, Any],
    migration_plan: Mapping[str, Any],
) -> bool:
    """校验 GEO 端 rekey 导入执行结果与迁移计划一致性。"""
    if not isinstance(import_result, Mapping):
        raise ValueError("import_result 必须是字典对象")
    if not isinstance(migration_plan, Mapping):
        raise ValueError("migration_plan 必须是字典对象")

    plan_rekeys = migration_plan.get("rekey")
    if not isinstance(plan_rekeys, list):
        raise ValueError("migration_plan 中的 rekey 字段必须是列表")

    expected_rekey_count = len(plan_rekeys)
    actual_rekey_count = import_result.get("rekeyed_count")
    if not isinstance(actual_rekey_count, int) or isinstance(actual_rekey_count, bool) or actual_rekey_count < 0:
        raise ValueError(f"import_result.rekeyed_count 必须是非负整数，实际为: {actual_rekey_count}")
    if actual_rekey_count != expected_rekey_count:
        raise ValueError(
            f"rekeyed_count 不匹配: 计划预期 {expected_rekey_count}，GEO 导入实际返回 {actual_rekey_count}"
        )

    archived_count = import_result.get("archived_count")
    if not isinstance(archived_count, int) or isinstance(archived_count, bool) or archived_count < 0:
        raise ValueError(f"import_result.archived_count 必须是非负整数，实际为: {archived_count}")
    if archived_count != 0:
        raise ValueError(f"rekey 导入不应归档任何记录，实际 archived_count={archived_count}")

    result_rekeyed = import_result.get("rekeyed")
    if not isinstance(result_rekeyed, list):
        raise ValueError("import_result 中的 rekeyed 字段必须是列表")

    result_pairs = {
        (_text(item.get("old_source_key")), _text(item.get("new_source_key")))
        for item in result_rekeyed
        if isinstance(item, Mapping)
    }

    for entry in plan_rekeys:
        if not isinstance(entry, Mapping):
            raise ValueError("migration_plan.rekey 列表项必须是字典")
        plan_pair = (_text(entry.get("old_source_key")), _text(entry.get("new_source_key")))
        if plan_pair not in result_pairs:
            raise ValueError(
                f"import_result.rekeyed 缺少计划中的迁移条目: old={plan_pair[0]}, new={plan_pair[1]}"
            )

    return True


# outbox 中允许在同一 task revision 下改写 payload 的状态：消息尚未出门。
# 注意 geo_sync_outbox 的合法状态里没有 `leased`（那是 orchestrator 阶段的概念），
# 投递中叫 `sending`；`in_doubt` 表示远端可能已收到；`delivered` 已进 GEO。
# 这三种一律拒绝本地改写，变更内容必须提升 revision 重新入队。
_REWRITABLE_OUTBOX_STATUS = frozenset({"pending", "retry_wait", "dead"})


class GeoSyncOutbox:
    """与 state.db 共库但独立表的可靠 outbox；不复制 GEO 业务数据。"""

    def __init__(
        self,
        db_path: str | Path,
        *,
        clock: Callable[[], datetime] | None = None,
        default_source_execution_mode: str | None = None,
    ) -> None:
        selected_default_mode = _text(default_source_execution_mode)
        if selected_default_mode and selected_default_mode not in {
            "real",
            "simulation",
            "test_fixture",
        }:
            raise ValueError("default_source_execution_mode 无效")
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._default_source_execution_mode = selected_default_mode or None
        self._lock = threading.RLock()
        self._closed = False
        self._connection = sqlite3.connect(
            str(self.db_path),
            timeout=5.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._connection.row_factory = sqlite3.Row
        try:
            self._connection.execute("PRAGMA foreign_keys = ON")
            self._connection.execute("PRAGMA busy_timeout = 5000")
            self._connection.execute("PRAGMA journal_mode = WAL")
            self._connection.execute("PRAGMA synchronous = NORMAL")
            self._initialize_schema()
        except Exception:
            self._connection.close()
            self._closed = True
            raise

    def _initialize_schema(self) -> None:
        self._connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS geo_project_bindings (
                task_id TEXT PRIMARY KEY,
                project_id INTEGER NOT NULL CHECK (project_id >= 1),
                status TEXT NOT NULL CHECK (status IN ('active', 'disabled')),
                remote_confirmed INTEGER NOT NULL DEFAULT 1 CHECK (
                    remote_confirmed IN (0, 1)
                ),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS geo_sync_outbox (
                message_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES geo_project_bindings(task_id) ON DELETE RESTRICT,
                project_id INTEGER NOT NULL CHECK (project_id >= 1),
                source_revision INTEGER NOT NULL CHECK (source_revision >= 1),
                payload_hash TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL CHECK (
                    status IN (
                        'pending', 'sending', 'retry_wait',
                        'delivered', 'in_doubt', 'dead'
                    )
                ),
                attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
                lease_owner TEXT,
                lease_expires_at TEXT,
                next_attempt_at TEXT,
                last_error_code TEXT,
                last_error TEXT,
                receipt_json TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                delivered_at TEXT,
                UNIQUE(task_id, source_revision)
            );

            CREATE INDEX IF NOT EXISTS geo_sync_outbox_dispatch
            ON geo_sync_outbox(status, next_attempt_at, created_at);
            """
        )
        binding_columns = {
            str(row[1])
            for row in self._connection.execute(
                "PRAGMA table_info(geo_project_bindings)"
            ).fetchall()
        }
        if "remote_confirmed" not in binding_columns:
            self._connection.execute(
                """
                ALTER TABLE geo_project_bindings
                ADD COLUMN remote_confirmed INTEGER NOT NULL DEFAULT 1
                CHECK (remote_confirmed IN (0, 1))
                """
            )

    def _now(self) -> datetime:
        value = self._clock()
        if not isinstance(value, datetime):
            raise ValueError("clock 必须返回 datetime")
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    @staticmethod
    def _iso(value: datetime) -> str:
        return value.isoformat()

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("GeoSyncOutbox 已关闭")

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._connection.close()
                self._closed = True

    def __enter__(self) -> "GeoSyncOutbox":
        self._require_open()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @staticmethod
    def _binding_view(row: sqlite3.Row) -> dict[str, Any]:
        remote_confirmed = bool(row["remote_confirmed"])
        return {
            "task_id": row["task_id"],
            "project_id": row["project_id"],
            "status": row["status"] if remote_confirmed else "pending_remote",
            "remote_confirmed": remote_confirmed,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _event_view(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "message_id": row["message_id"],
            "task_id": row["task_id"],
            "project_id": row["project_id"],
            "source_revision": row["source_revision"],
            "payload_hash": row["payload_hash"],
            "payload": json.loads(row["payload_json"]),
            "status": row["status"],
            "attempt_count": row["attempt_count"],
            "lease_owner": row["lease_owner"],
            "lease_expires_at": row["lease_expires_at"],
            "next_attempt_at": row["next_attempt_at"],
            "last_error_code": row["last_error_code"],
            "last_error": row["last_error"],
            "receipt": json.loads(row["receipt_json"]) if row["receipt_json"] else None,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "delivered_at": row["delivered_at"],
        }

    def bind_task(self, task_id: str, project_id: int) -> dict[str, Any]:
        clean_task_id = _validate_identifier(task_id, "task_id")
        if not isinstance(project_id, int) or isinstance(project_id, bool) or project_id < 1:
            raise ValueError("project_id 必须是正整数")
        now = self._iso(self._now())
        with self._lock:
            self._require_open()
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                existing = self._connection.execute(
                    "SELECT * FROM geo_project_bindings WHERE task_id = ?",
                    (clean_task_id,),
                ).fetchone()
                if existing is not None and int(existing["project_id"]) != project_id:
                    raise ValueError("Content task is already bound to another GEO project")
                if existing is None:
                    self._connection.execute(
                        """
                        INSERT INTO geo_project_bindings (
                            task_id, project_id, status, remote_confirmed,
                            created_at, updated_at
                        ) VALUES (?, ?, 'active', 1, ?, ?)
                        """,
                        (clean_task_id, project_id, now, now),
                    )
                else:
                    self._connection.execute(
                        """
                        UPDATE geo_project_bindings
                        SET status = 'active', remote_confirmed = 1,
                            updated_at = ? WHERE task_id = ?
                        """,
                        (now, clean_task_id),
                    )
                self._connection.execute("COMMIT")
            except Exception:
                self._connection.execute("ROLLBACK")
                raise
            row = self._connection.execute(
                "SELECT * FROM geo_project_bindings WHERE task_id = ?",
                (clean_task_id,),
            ).fetchone()
        assert row is not None
        return self._binding_view(row)

    def reserve_task_binding(self, task_id: str, project_id: int) -> dict[str, Any]:
        """在远端调用前持久化本地意图；未确认状态不可进入 outbox。"""

        clean_task_id = _validate_identifier(task_id, "task_id")
        if not isinstance(project_id, int) or isinstance(project_id, bool) or project_id < 1:
            raise ValueError("project_id 必须是正整数")
        now = self._iso(self._now())
        with self._lock:
            self._require_open()
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                existing = self._connection.execute(
                    "SELECT * FROM geo_project_bindings WHERE task_id = ?",
                    (clean_task_id,),
                ).fetchone()
                if existing is not None and int(existing["project_id"]) != project_id:
                    raise ValueError("Content task is already bound to another GEO project")
                if existing is None:
                    self._connection.execute(
                        """
                        INSERT INTO geo_project_bindings (
                            task_id, project_id, status, remote_confirmed,
                            created_at, updated_at
                        ) VALUES (?, ?, 'active', 0, ?, ?)
                        """,
                        (clean_task_id, project_id, now, now),
                    )
                else:
                    self._connection.execute(
                        """
                        UPDATE geo_project_bindings
                        SET status = 'active', updated_at = ? WHERE task_id = ?
                        """,
                        (now, clean_task_id),
                    )
                self._connection.execute("COMMIT")
            except Exception:
                self._connection.execute("ROLLBACK")
                raise
            row = self._connection.execute(
                "SELECT * FROM geo_project_bindings WHERE task_id = ?",
                (clean_task_id,),
            ).fetchone()
        assert row is not None
        return self._binding_view(row)

    def confirm_task_binding(self, task_id: str, project_id: int) -> dict[str, Any]:
        clean_task_id = _validate_identifier(task_id, "task_id")
        if not isinstance(project_id, int) or isinstance(project_id, bool) or project_id < 1:
            raise ValueError("project_id 必须是正整数")
        now = self._iso(self._now())
        with self._lock:
            self._require_open()
            cursor = self._connection.execute(
                """
                UPDATE geo_project_bindings
                SET status = 'active', remote_confirmed = 1, updated_at = ?
                WHERE task_id = ? AND project_id = ?
                """,
                (now, clean_task_id, project_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("本地 GEO 绑定意图不存在或目标不一致")
            row = self._connection.execute(
                "SELECT * FROM geo_project_bindings WHERE task_id = ?",
                (clean_task_id,),
            ).fetchone()
        assert row is not None
        return self._binding_view(row)

    def cancel_pending_binding(self, task_id: str, project_id: int) -> bool:
        """仅撤销明确未获远端确认、且从未产生 outbox 的绑定意图。"""

        clean_task_id = _validate_identifier(task_id, "task_id")
        if not isinstance(project_id, int) or isinstance(project_id, bool) or project_id < 1:
            raise ValueError("project_id 必须是正整数")
        with self._lock:
            self._require_open()
            cursor = self._connection.execute(
                """
                DELETE FROM geo_project_bindings
                WHERE task_id = ? AND project_id = ? AND remote_confirmed = 0
                  AND NOT EXISTS (
                      SELECT 1 FROM geo_sync_outbox
                      WHERE geo_sync_outbox.task_id = geo_project_bindings.task_id
                  )
                """,
                (clean_task_id, project_id),
            )
        return cursor.rowcount == 1

    def get_binding(self, task_id: str) -> dict[str, Any] | None:
        clean_task_id = _validate_identifier(task_id, "task_id")
        with self._lock:
            self._require_open()
            row = self._connection.execute(
                "SELECT * FROM geo_project_bindings WHERE task_id = ?",
                (clean_task_id,),
            ).fetchone()
        return None if row is None else self._binding_view(row)

    def _latest_delivered_at_or_before(
        self,
        task_id: str,
        source_revision: int,
    ) -> sqlite3.Row | None:
        return self._connection.execute(
            """
            SELECT * FROM geo_sync_outbox
            WHERE task_id = ? AND status = 'delivered' AND source_revision <= ?
            ORDER BY source_revision DESC, delivered_at DESC, message_id DESC
            LIMIT 1
            """,
            (task_id, source_revision),
        ).fetchone()

    def _source_key_migration_plan_locked(
        self,
        *,
        task_id: str,
        source_revision: int,
        project_id: int,
        candidate_event: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        baseline = self._latest_delivered_at_or_before(task_id, source_revision)
        if baseline is None:
            return None
        if int(baseline["project_id"]) != project_id:
            return _blocked_source_key_plan(
                task_id=task_id,
                project_id=project_id,
                baseline_message_id=str(baseline["message_id"]),
                baseline_revision=int(baseline["source_revision"]),
                baseline_payload_hash=str(baseline["payload_hash"]),
                current_message_id=_text(candidate_event.get("message_id")),
                current_revision=source_revision,
                current_payload_hash=_canonical_hash(candidate_event),
                reason="migration_project_binding_drift",
            )
        try:
            baseline_view = self._event_view(baseline)
            _trusted_delivered_payload(baseline_view)
        except (json.JSONDecodeError, TypeError, ValueError):
            return _blocked_source_key_plan(
                task_id=task_id,
                project_id=project_id,
                baseline_message_id=str(baseline["message_id"]),
                baseline_revision=int(baseline["source_revision"]),
                baseline_payload_hash=str(baseline["payload_hash"]),
                current_message_id=_text(candidate_event.get("message_id")),
                current_revision=source_revision,
                current_payload_hash=_canonical_hash(candidate_event),
                reason="delivered_baseline_invalid",
            )
        try:
            return plan_geo_source_key_migration(
                baseline_view,
                candidate_event,
            )
        except (json.JSONDecodeError, TypeError, ValueError):
            return _blocked_source_key_plan(
                task_id=task_id,
                project_id=project_id,
                baseline_message_id=str(baseline["message_id"]),
                baseline_revision=int(baseline["source_revision"]),
                baseline_payload_hash=str(baseline["payload_hash"]),
                current_message_id=_text(candidate_event.get("message_id")),
                current_revision=source_revision,
                current_payload_hash=_canonical_hash(candidate_event),
                reason="migration_candidate_invalid",
            )

    def _current_identity_failure_plan_locked(
        self,
        *,
        task_id: str,
        source_revision: int,
        project_id: int,
        current_message_id: str,
        reason: str,
        current_input_hash: str,
    ) -> dict[str, Any] | None:
        baseline = self._latest_delivered_at_or_before(task_id, source_revision)
        if baseline is None:
            return None
        if int(baseline["project_id"]) != project_id:
            reason = "migration_project_binding_drift"
        else:
            try:
                baseline_view = self._event_view(baseline)
                _trusted_delivered_payload(baseline_view)
            except (json.JSONDecodeError, TypeError, ValueError):
                # 当前快照本身无法建立稳定身份时，仍不得绕过“旧 key 只信
                # delivered payload + 有效回执”的信任边界。
                reason = "delivered_baseline_invalid"
        return _blocked_source_key_plan(
            task_id=task_id,
            project_id=project_id,
            baseline_message_id=str(baseline["message_id"]),
            baseline_revision=int(baseline["source_revision"]),
            baseline_payload_hash=str(baseline["payload_hash"]),
            current_message_id=current_message_id,
            current_revision=source_revision,
            reason=reason,
            current_input_hash=current_input_hash,
        )

    def _queued_source_key_migration_plan_locked(
        self,
        row: sqlite3.Row,
    ) -> dict[str, Any] | None:
        """在 claim 事务内审计持久化候选，异常时不得改变租约或 attempt。"""

        task_id = str(row["task_id"])
        source_revision = int(row["source_revision"])
        project_id = int(row["project_id"])
        baseline = self._latest_delivered_at_or_before(task_id, source_revision)

        def blocked(reason: str) -> dict[str, Any]:
            return _blocked_source_key_plan(
                task_id=task_id,
                project_id=project_id,
                baseline_message_id=(
                    str(baseline["message_id"]) if baseline is not None else ""
                ),
                baseline_revision=(
                    int(baseline["source_revision"]) if baseline is not None else 0
                ),
                baseline_payload_hash=(
                    str(baseline["payload_hash"]) if baseline is not None else ""
                ),
                current_message_id=str(row["message_id"]),
                current_revision=source_revision,
                current_payload_hash=str(row["payload_hash"]),
                reason=reason,
            )

        higher_advanced = self._connection.execute(
            """
            SELECT source_revision, status FROM geo_sync_outbox
            WHERE task_id = ? AND source_revision > ?
              AND status IN ('sending', 'in_doubt', 'delivered')
            ORDER BY source_revision DESC, message_id DESC
            LIMIT 1
            """,
            (task_id, source_revision),
        ).fetchone()
        if higher_advanced is not None:
            # 兼容升级前遗留的畸形队列：高版本一旦进入过可能触达远端的状态，
            # 低版本就绝不能再次 claim，否则会把远端内容倒退。
            return blocked("higher_revision_already_advanced")

        try:
            candidate = self._event_view(row)
            payload = candidate.get("payload")
            if not isinstance(payload, Mapping):
                raise ValueError("queued payload 必须是对象")
            if _canonical_hash(payload) != str(row["payload_hash"]):
                raise ValueError("queued payload_hash 校验失败")
            if _text(payload.get("message_id")) != str(row["message_id"]):
                raise ValueError("queued wrapper message_id 与 payload 不一致")
            if _text(payload.get("source_task_id")) != task_id:
                raise ValueError("queued wrapper task_id 与 payload 不一致")
            if payload.get("source_revision") != source_revision:
                raise ValueError("queued wrapper source_revision 与 payload 不一致")
            artifact = payload.get("artifact")
            payload_project_id = (
                artifact.get("project_id") if isinstance(artifact, Mapping) else None
            )
            if payload_project_id is not None and payload_project_id != project_id:
                raise ValueError("queued wrapper project_id 与 payload 不一致")
        except (json.JSONDecodeError, TypeError, ValueError):
            return blocked("queued_candidate_invalid")

        try:
            current = _migration_event_envelope(payload, label="queued_event")
            _reject_duplicate_source_keys(current["records"])
            fact_identities: set[tuple[str, tuple[str, ...]]] = set()
            for record in current["records"]:
                if not isinstance(record, Mapping) or _text(record.get("kind")) != "fact":
                    continue
                identity = _migration_record_identity(record)
                if identity in fact_identities:
                    return blocked("duplicate_current_identity")
                fact_identities.add(identity)
                if _text(record.get("source_key")) != _source_key("fact", *identity[1]):
                    return blocked("current_source_key_not_stable")
        except _DuplicateSourceKeyIdentityError:
            return blocked("duplicate_current_source_key")
        except (TypeError, ValueError):
            return blocked("current_identity_invalid")
        return self._source_key_migration_plan_locked(
            task_id=task_id,
            source_revision=source_revision,
            project_id=project_id,
            candidate_event=payload,
        )

    @staticmethod
    def _raise_for_source_key_plan(plan: Mapping[str, Any] | None) -> None:
        if plan is not None and bool(plan.get("migration_required")):
            raise GeoSourceKeyMigrationRequired(plan)

    def require_source_key_sync_safe(
        self,
        task_view: Mapping[str, Any],
        *,
        generated_at: str | None = None,
        daily_root: str | Path | None = None,
        source_execution_mode: str | None = None,
    ) -> dict[str, Any] | None:
        """只读预检；没有 delivered 基线时返回 None，迁移或歧义时抛错。"""

        task = task_view.get("task") if isinstance(task_view, Mapping) else None
        if not isinstance(task, Mapping):
            raise ValueError("task_view.task 必须是对象")
        task_id = _validate_identifier(task.get("task_id"), "task_id")
        revision = task.get("revision")
        if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
            raise ValueError("task.revision 必须是正整数")
        with self._lock:
            self._require_open()
            baseline = self._latest_delivered_at_or_before(task_id, revision)
            if baseline is None:
                return None
            project_id = int(baseline["project_id"])
        selected_generated_at = generated_at
        if selected_generated_at is None:
            selected_generated_at = _text(task.get("updated_at")) or self._iso(
                self._now()
            )
            if (
                selected_generated_at
                and "+" not in selected_generated_at
                and "Z" not in selected_generated_at
            ):
                selected_generated_at = selected_generated_at.rstrip("Z") + "+00:00"
        requested_execution_mode = (
            _text(source_execution_mode)
            or _text(task.get("execution_mode"))
            or _text(task_view.get("execution_mode"))
        )
        if (
            self._default_source_execution_mode in {"simulation", "test_fixture"}
            and requested_execution_mode == "real"
        ):
            raise ValueError("非真实运行边界不得提升为 real")
        try:
            candidate_event = build_geo_sync_event(
                task_view,
                project_id=project_id,
                generated_at=selected_generated_at,
                daily_root=daily_root,
                source_execution_mode=(
                    requested_execution_mode or self._default_source_execution_mode
                ),
            )
        except _SourceKeyIdentityError as exc:
            reason = (
                "duplicate_current_identity"
                if isinstance(exc, _DuplicateSourceKeyIdentityError)
                else "current_identity_invalid"
            )
            with self._lock:
                self._require_open()
                plan = self._current_identity_failure_plan_locked(
                    task_id=task_id,
                    source_revision=revision,
                    project_id=project_id,
                    current_message_id=f"{GEO_SYNC_MESSAGE_ID_PREFIX}:{task_id}:r{revision}",
                    reason=reason,
                    current_input_hash=_canonical_hash(task_view),
                )
            if plan is not None:
                raise GeoSourceKeyMigrationRequired(plan) from exc
            raise
        with self._lock:
            self._require_open()
            plan = self._source_key_migration_plan_locked(
                task_id=task_id,
                source_revision=revision,
                project_id=project_id,
                candidate_event=candidate_event,
            )
        self._raise_for_source_key_plan(plan)
        return plan

    def enqueue_task_view(
        self,
        task_view: Mapping[str, Any],
        *,
        generated_at: str | None = None,
        daily_root: str | Path | None = None,
        source_execution_mode: str | None = None,
    ) -> dict[str, Any]:
        task = task_view.get("task") if isinstance(task_view, Mapping) else None
        if not isinstance(task, Mapping):
            raise ValueError("task_view.task 必须是对象")
        task_id = _validate_identifier(task.get("task_id"), "task_id")
        revision = task.get("revision")
        if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
            raise ValueError("task.revision 必须是正整数")
        message_id = f"{GEO_SYNC_MESSAGE_ID_PREFIX}:{task_id}:r{revision}"
        # 若 r{revision} 已被 delivered/terminal，为内容更新生成 u1/u2... 子消息 ID
        _update_suffix = ""
        with self._lock:
            self._require_open()
            binding = self._connection.execute(
                "SELECT * FROM geo_project_bindings WHERE task_id = ? AND status = 'active'",
                (task_id,),
            ).fetchone()
            if binding is None or not bool(binding["remote_confirmed"]):
                raise ValueError("Content task is not bound to a GEO project")
            existing = self._connection.execute(
                "SELECT * FROM geo_sync_outbox WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            latest_revision_row = self._connection.execute(
                "SELECT MAX(source_revision) AS latest_revision "
                "FROM geo_sync_outbox WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            latest_revision = (
                int(latest_revision_row["latest_revision"])
                if latest_revision_row is not None
                and latest_revision_row["latest_revision"] is not None
                else 0
            )
            if existing is None and revision < latest_revision:
                raise ValueError("Content task revision regressed; refusing GEO outbox import")
            if existing is not None:
                existing_payload = json.loads(existing["payload_json"])
                generated_at = str(existing_payload["occurred_at"])
            elif generated_at is None:
                raw_at = _text(task.get("updated_at")) or self._iso(self._now())
                # 确保时区信息完整（SQLite 存储的 ISO 字符串可能缺少 +00:00）
                if raw_at and "+" not in raw_at and "Z" not in raw_at:
                    raw_at = raw_at.rstrip("Z") + "+00:00"
                generated_at = raw_at or self._iso(self._now())

        requested_execution_mode = (
            _text(source_execution_mode)
            or _text(task.get("execution_mode"))
            or _text(task_view.get("execution_mode"))
        )
        if (
            self._default_source_execution_mode in {"simulation", "test_fixture"}
            and requested_execution_mode == "real"
        ):
            raise ValueError("非真实运行边界不得提升为 real")
        try:
            event = build_geo_sync_event(
                task_view,
                project_id=int(binding["project_id"]),
                generated_at=generated_at,
                daily_root=daily_root,
                source_execution_mode=(
                    requested_execution_mode
                    or self._default_source_execution_mode
                ),
            )
        except _SourceKeyIdentityError as exc:
            reason = (
                "duplicate_current_identity"
                if isinstance(exc, _DuplicateSourceKeyIdentityError)
                else "current_identity_invalid"
            )
            with self._lock:
                self._require_open()
                plan = self._current_identity_failure_plan_locked(
                    task_id=task_id,
                    source_revision=revision,
                    project_id=int(binding["project_id"]),
                    current_message_id=message_id,
                    reason=reason,
                    current_input_hash=_canonical_hash(task_view),
                )
            if plan is not None:
                raise GeoSourceKeyMigrationRequired(plan) from exc
            raise
        with self._lock:
            self._require_open()
            migration_plan = self._source_key_migration_plan_locked(
                task_id=task_id,
                source_revision=revision,
                project_id=int(binding["project_id"]),
                candidate_event=event,
            )
            self._raise_for_source_key_plan(migration_plan)
        payload_hash = _canonical_hash(event)
        payload_json = json.dumps(
            event,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        now = self._iso(self._now())
        with self._lock:
            self._require_open()
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                # SQLite 写事务把最终 delivered 基线复检与 INSERT/UPDATE 绑定成
                # 一个跨连接临界区；Python RLock 只负责本实例线程安全。
                current_binding = self._connection.execute(
                    "SELECT * FROM geo_project_bindings "
                    "WHERE task_id = ? AND status = 'active'",
                    (task_id,),
                ).fetchone()
                if (
                    current_binding is None
                    or not bool(current_binding["remote_confirmed"])
                    or int(current_binding["project_id"]) != int(binding["project_id"])
                ):
                    raise ValueError("Content task GEO project binding changed")
                current_existing = self._connection.execute(
                    "SELECT * FROM geo_sync_outbox WHERE message_id = ?",
                    (message_id,),
                ).fetchone()
                current_latest_row = self._connection.execute(
                    "SELECT MAX(source_revision) AS latest_revision "
                    "FROM geo_sync_outbox WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                current_latest_revision = (
                    int(current_latest_row["latest_revision"])
                    if current_latest_row is not None
                    and current_latest_row["latest_revision"] is not None
                    else 0
                )
                if revision < current_latest_revision and (
                    current_existing is None
                    or str(current_existing["payload_hash"]) != payload_hash
                ):
                    raise ValueError("Content task revision regressed; refusing GEO outbox import")
                migration_plan = self._source_key_migration_plan_locked(
                    task_id=task_id,
                    source_revision=revision,
                    project_id=int(current_binding["project_id"]),
                    candidate_event=event,
                )
                self._raise_for_source_key_plan(migration_plan)

                if (
                    current_existing is not None
                    and str(current_existing["payload_hash"]) == payload_hash
                ):
                    row = current_existing
                elif current_existing is not None:
                    existing_status = str(current_existing["status"])
                    if existing_status == "sending":
                        raise ValueError(
                            "同一任务版本的 GEO 同步内容正在投递中，请稍后重试"
                        )
                    if existing_status == "in_doubt":
                        raise ValueError(
                            "同一任务版本的 GEO 同步内容投递结果未知，"
                            "需先确认远端结果再决定是否改写"
                        )
                    if existing_status == "delivered":
                        raise ValueError(
                            "同一任务版本的 GEO 同步内容已投递，不得改写；"
                            "请提升 revision 后重新入队"
                        )
                    if existing_status not in _REWRITABLE_OUTBOX_STATUS:
                        raise ValueError(
                            "同一任务版本的 GEO 同步内容处于 "
                            f"{existing_status} 状态，不允许改写"
                        )
                    rewritable = tuple(sorted(_REWRITABLE_OUTBOX_STATUS))
                    placeholders = ", ".join("?" * len(rewritable))
                    cursor = self._connection.execute(
                        f"""
                        UPDATE geo_sync_outbox
                        SET payload_hash = ?, payload_json = ?, status = 'pending',
                            lease_owner = NULL, lease_expires_at = NULL,
                            next_attempt_at = ?, last_error_code = NULL,
                            last_error = NULL, receipt_json = NULL,
                            delivered_at = NULL, updated_at = ?
                        WHERE message_id = ? AND status IN ({placeholders})
                        """,
                        (
                            payload_hash,
                            payload_json,
                            now,
                            now,
                            str(current_existing["message_id"]),
                            *rewritable,
                        ),
                    )
                    if cursor.rowcount != 1:
                        raise ValueError(
                            "同一任务版本的 GEO 同步内容已进入投递流程，不允许改写"
                        )
                    row = self._connection.execute(
                        "SELECT * FROM geo_sync_outbox WHERE message_id = ?",
                        (message_id,),
                    ).fetchone()
                else:
                    try:
                        self._connection.execute(
                            """
                            INSERT INTO geo_sync_outbox (
                                message_id, task_id, project_id, source_revision,
                                payload_hash, payload_json, status, attempt_count,
                                next_attempt_at, created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?)
                            """,
                            (
                                message_id,
                                task_id,
                                int(current_binding["project_id"]),
                                revision,
                                payload_hash,
                                payload_json,
                                now,
                                now,
                                now,
                            ),
                        )
                    except sqlite3.IntegrityError as exc:
                        current = self._connection.execute(
                            "SELECT * FROM geo_sync_outbox "
                            "WHERE task_id = ? AND source_revision = ?",
                            (task_id, revision),
                        ).fetchone()
                        if (
                            current is None
                            or str(current["payload_hash"]) != payload_hash
                        ):
                            raise ValueError(
                                "同一任务版本的 GEO 同步内容发生变化"
                            ) from exc
                    row = self._connection.execute(
                        "SELECT * FROM geo_sync_outbox WHERE message_id = ?",
                        (message_id,),
                    ).fetchone()
                self._connection.execute("COMMIT")
            except Exception:
                self._connection.execute("ROLLBACK")
                raise
        assert row is not None
        return self._event_view(row)

    def list_events(self, *, task_id: str | None = None) -> list[dict[str, Any]]:
        parameters: tuple[Any, ...] = ()
        where = ""
        if task_id is not None:
            where = "WHERE task_id = ?"
            parameters = (_validate_identifier(task_id, "task_id"),)
        with self._lock:
            self._require_open()
            rows = self._connection.execute(
                f"SELECT * FROM geo_sync_outbox {where} ORDER BY created_at, message_id",
                parameters,
            ).fetchall()
        return [self._event_view(row) for row in rows]

    def _get_event(self, message_id: str) -> sqlite3.Row:
        clean_id = _validate_identifier(message_id, "message_id", maximum=240)
        row = self._connection.execute(
            "SELECT * FROM geo_sync_outbox WHERE message_id = ?",
            (clean_id,),
        ).fetchone()
        if row is None:
            raise KeyError("GEO 同步消息不存在")
        return row

    def _expire_stale_sending_locked(self, *, now: str) -> None:
        """独立提交过期租约；后续 claim 失败不得撤销这条审计事实。"""

        self._connection.execute("BEGIN IMMEDIATE")
        try:
            self._connection.execute(
                """
                UPDATE geo_sync_outbox
                SET status = 'in_doubt', lease_owner = NULL,
                    lease_expires_at = NULL,
                    last_error_code = 'LEASE_EXPIRED_AFTER_CLAIM',
                    last_error = '发送租约过期，结果未知，需人工重排',
                    updated_at = ?
                WHERE status = 'sending' AND lease_expires_at <= ?
                """,
                (now, now),
            )
            self._connection.execute("COMMIT")
        except Exception:
            self._connection.execute("ROLLBACK")
            raise

    def claim_next(self, *, owner: str, lease_seconds: int = 60) -> dict[str, Any] | None:
        clean_owner = _validate_identifier(owner, "owner", maximum=120)
        if not isinstance(lease_seconds, int) or isinstance(lease_seconds, bool) or not 5 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds 必须在 5 到 3600 之间")
        now_value = self._now()
        now = self._iso(now_value)
        lease_expires = self._iso(now_value + timedelta(seconds=lease_seconds))
        with self._lock:
            self._require_open()
            self._expire_stale_sending_locked(now=now)
            row: sqlite3.Row | None = None
            blocked_error: GeoSourceKeyMigrationRequired | None = None
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                rows = self._connection.execute(
                    """
                    SELECT candidate.* FROM geo_sync_outbox AS candidate
                    WHERE (
                        candidate.status = 'pending'
                        OR (
                            candidate.status = 'retry_wait'
                            AND candidate.next_attempt_at <= ?
                        )
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM geo_sync_outbox AS earlier
                        WHERE earlier.task_id = candidate.task_id
                          AND earlier.source_revision < candidate.source_revision
                          AND earlier.status IN (
                              'pending', 'retry_wait', 'sending', 'in_doubt'
                          )
                    )
                    ORDER BY candidate.created_at, candidate.message_id
                    """,
                    (now,),
                ).fetchall()
                blocked_task_ids: set[str] = set()
                for candidate in rows:
                    candidate_task_id = str(candidate["task_id"])
                    if candidate_task_id in blocked_task_ids:
                        continue
                    migration_plan = self._queued_source_key_migration_plan_locked(
                        candidate
                    )
                    try:
                        self._raise_for_source_key_plan(migration_plan)
                    except GeoSourceKeyMigrationRequired as exc:
                        blocked_task_ids.add(candidate_task_id)
                        if blocked_error is None:
                            blocked_error = exc
                        continue
                    row = candidate
                    break
                if row is not None:
                    self._connection.execute(
                        """
                        UPDATE geo_sync_outbox
                        SET status = 'sending', attempt_count = attempt_count + 1,
                            lease_owner = ?, lease_expires_at = ?, updated_at = ?
                        WHERE message_id = ?
                        """,
                        (clean_owner, lease_expires, now, row["message_id"]),
                    )
                self._connection.execute("COMMIT")
            except Exception:
                self._connection.execute("ROLLBACK")
                raise
            if row is None:
                if blocked_error is not None:
                    raise blocked_error
                return None
            claimed = self._get_event(str(row["message_id"]))
        return self._event_view(claimed)

    def claim_message(
        self,
        message_id: str,
        *,
        owner: str,
        lease_seconds: int = 60,
    ) -> dict[str, Any]:
        clean_message_id = _validate_identifier(
            message_id, "message_id", maximum=240
        )
        clean_owner = _validate_identifier(owner, "owner", maximum=120)
        if (
            not isinstance(lease_seconds, int)
            or isinstance(lease_seconds, bool)
            or not 5 <= lease_seconds <= 3600
        ):
            raise ValueError("lease_seconds 必须在 5 到 3600 之间")
        now_value = self._now()
        now = self._iso(now_value)
        lease_expires = self._iso(now_value + timedelta(seconds=lease_seconds))
        with self._lock:
            self._require_open()
            self._expire_stale_sending_locked(now=now)
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                row = self._connection.execute(
                    "SELECT * FROM geo_sync_outbox WHERE message_id = ?",
                    (clean_message_id,),
                ).fetchone()
                if row is None:
                    raise KeyError("GEO 同步消息不存在")
                is_due = row["status"] == "pending" or (
                    row["status"] == "retry_wait"
                    and str(row["next_attempt_at"] or "") <= now
                )
                if not is_due:
                    raise ValueError("GEO 同步消息当前不可投递")
                earlier_unresolved = self._connection.execute(
                    """
                    SELECT source_revision, status FROM geo_sync_outbox
                    WHERE task_id = ? AND source_revision < ?
                      AND status IN ('pending', 'retry_wait', 'sending', 'in_doubt')
                    ORDER BY source_revision LIMIT 1
                    """,
                    (str(row["task_id"]), int(row["source_revision"])),
                ).fetchone()
                if earlier_unresolved is not None:
                    raise ValueError(
                        "同一任务存在更低版本未决 GEO 消息，必须按 revision 串行投递"
                    )
                migration_plan = self._queued_source_key_migration_plan_locked(row)
                self._raise_for_source_key_plan(migration_plan)
                self._connection.execute(
                    """
                    UPDATE geo_sync_outbox
                    SET status = 'sending', attempt_count = attempt_count + 1,
                        lease_owner = ?, lease_expires_at = ?, updated_at = ?
                    WHERE message_id = ?
                    """,
                    (clean_owner, lease_expires, now, clean_message_id),
                )
                self._connection.execute("COMMIT")
            except Exception:
                self._connection.execute("ROLLBACK")
                raise
            claimed = self._get_event(clean_message_id)
        return self._event_view(claimed)

    def mark_failed(
        self,
        message_id: str,
        *,
        owner: str,
        lease_fence: int,
        error_code: str,
        error_message: str,
        retryable: bool,
        in_doubt: bool = False,
        retry_after_seconds: int = 30,
    ) -> dict[str, Any]:
        clean_owner = _validate_identifier(owner, "owner", maximum=120)
        if (
            not isinstance(lease_fence, int)
            or isinstance(lease_fence, bool)
            or lease_fence < 1
        ):
            raise ValueError("lease_fence 必须是正整数")
        clean_code = _validate_identifier(error_code, "error_code", maximum=120)
        message = _text(error_message)[:2000]
        if not message:
            raise ValueError("error_message 不能为空")
        if not isinstance(retryable, bool) or not isinstance(in_doubt, bool):
            raise ValueError("retryable 和 in_doubt 必须是布尔值")
        if not isinstance(retry_after_seconds, int) or isinstance(retry_after_seconds, bool) or retry_after_seconds < 0:
            raise ValueError("retry_after_seconds 必须是非负整数")
        now_value = self._now()
        now = self._iso(now_value)
        status = "in_doubt" if in_doubt else ("retry_wait" if retryable else "dead")
        next_attempt = (
            self._iso(now_value + timedelta(seconds=retry_after_seconds))
            if status == "retry_wait"
            else None
        )
        with self._lock:
            self._require_open()
            clean_message_id = _validate_identifier(
                message_id, "message_id", maximum=240
            )
            cursor = self._connection.execute(
                """
                UPDATE geo_sync_outbox
                SET status = ?, lease_owner = NULL, lease_expires_at = NULL,
                    next_attempt_at = ?, last_error_code = ?, last_error = ?,
                    updated_at = ?
                WHERE message_id = ? AND status = 'sending'
                  AND lease_owner = ? AND attempt_count = ?
                """,
                (
                    status,
                    next_attempt,
                    clean_code,
                    message,
                    now,
                    clean_message_id,
                    clean_owner,
                    lease_fence,
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError("GEO 同步消息不属于当前发送租约")
            updated = self._get_event(clean_message_id)
        return self._event_view(updated)

    def renew_lease(
        self,
        message_id: str,
        *,
        owner: str,
        lease_fence: int,
        lease_seconds: int,
    ) -> dict[str, Any]:
        clean_message_id = _validate_identifier(
            message_id, "message_id", maximum=240
        )
        clean_owner = _validate_identifier(owner, "owner", maximum=120)
        if (
            not isinstance(lease_fence, int)
            or isinstance(lease_fence, bool)
            or lease_fence < 1
        ):
            raise ValueError("lease_fence 必须是正整数")
        if (
            not isinstance(lease_seconds, int)
            or isinstance(lease_seconds, bool)
            or not 5 <= lease_seconds <= 3600
        ):
            raise ValueError("lease_seconds 必须在 5 到 3600 之间")
        now_value = self._now()
        now = self._iso(now_value)
        lease_expires = self._iso(now_value + timedelta(seconds=lease_seconds))
        with self._lock:
            self._require_open()
            cursor = self._connection.execute(
                """
                UPDATE geo_sync_outbox
                SET lease_expires_at = ?, updated_at = ?
                WHERE message_id = ? AND status = 'sending'
                  AND lease_owner = ? AND attempt_count = ?
                  AND lease_expires_at > ?
                """,
                (
                    lease_expires,
                    now,
                    clean_message_id,
                    clean_owner,
                    lease_fence,
                    now,
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError("GEO 同步消息不属于有效发送租约")
            updated = self._get_event(clean_message_id)
        return self._event_view(updated)

    def make_retry_due(self, message_id: str) -> dict[str, Any]:
        now = self._iso(self._now())
        with self._lock:
            self._require_open()
            row = self._get_event(message_id)
            if row["status"] != "retry_wait":
                raise ValueError("只有等待重试的消息可以提前到期")
            self._connection.execute(
                "UPDATE geo_sync_outbox SET next_attempt_at = ?, updated_at = ? WHERE message_id = ?",
                (now, now, row["message_id"]),
            )
            updated = self._get_event(str(row["message_id"]))
        return self._event_view(updated)

    def requeue_in_doubt(self, message_id: str) -> dict[str, Any]:
        now = self._iso(self._now())
        with self._lock:
            self._require_open()
            row = self._get_event(message_id)
            if row["status"] != "in_doubt":
                raise ValueError("只有结果未知的消息可以人工重排")
            self._connection.execute(
                """
                UPDATE geo_sync_outbox
                SET status = 'pending', next_attempt_at = ?, updated_at = ?
                WHERE message_id = ?
                """,
                (now, now, row["message_id"]),
            )
            updated = self._get_event(str(row["message_id"]))
        return self._event_view(updated)

    def mark_delivered(
        self,
        message_id: str,
        *,
        owner: str,
        lease_fence: int,
        receipt: Mapping[str, Any],
    ) -> dict[str, Any]:
        clean_owner = _validate_identifier(owner, "owner", maximum=120)
        if (
            not isinstance(lease_fence, int)
            or isinstance(lease_fence, bool)
            or lease_fence < 1
        ):
            raise ValueError("lease_fence 必须是正整数")
        if not isinstance(receipt, Mapping):
            raise ValueError("receipt 必须是对象")
        _reject_sensitive_keys(receipt, path="receipt")
        now = self._iso(self._now())
        receipt_json = json.dumps(
            dict(receipt),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        with self._lock:
            self._require_open()
            clean_message_id = _validate_identifier(
                message_id, "message_id", maximum=240
            )
            cursor = self._connection.execute(
                """
                UPDATE geo_sync_outbox
                SET status = 'delivered', lease_owner = NULL,
                    lease_expires_at = NULL, next_attempt_at = NULL,
                    last_error_code = NULL, last_error = NULL,
                    receipt_json = ?, delivered_at = ?, updated_at = ?
                WHERE message_id = ? AND status = 'sending'
                  AND lease_owner = ? AND attempt_count = ?
                """,
                (
                    receipt_json,
                    now,
                    now,
                    clean_message_id,
                    clean_owner,
                    lease_fence,
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError("GEO 同步消息不属于当前发送租约")
            updated = self._get_event(clean_message_id)
        return self._event_view(updated)


class GeoSyncDispatcher:
    """按“只读预览→签名确认导入”顺序投递一条持久化消息。"""

    def __init__(
        self,
        outbox: GeoSyncOutbox,
        client: GeoClient,
        *,
        owner: str,
        lease_seconds: int = 90,
    ) -> None:
        if not isinstance(outbox, GeoSyncOutbox):
            raise ValueError("outbox 必须是 GeoSyncOutbox")
        if not isinstance(client, GeoClient):
            raise ValueError("client 必须是 GeoClient")
        self._outbox = outbox
        self._client = client
        self._owner = _validate_identifier(owner, "owner", maximum=120)
        if (
            not isinstance(lease_seconds, int)
            or isinstance(lease_seconds, bool)
            or not 5 <= lease_seconds <= 3600
        ):
            raise ValueError("lease_seconds 必须在 5 到 3600 之间")
        self._lease_seconds = lease_seconds

    @property
    def lease_seconds(self) -> int:
        return self._lease_seconds

    @staticmethod
    def _json_body(response: GeoUpstreamResponse) -> dict[str, Any] | None:
        try:
            payload = json.loads(response.body)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        return payload if isinstance(payload, dict) else None

    @staticmethod
    def _request_body(payload: Mapping[str, Any]) -> bytes:
        return json.dumps(
            dict(payload),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")

    @staticmethod
    def _receipt_summary(receipt: Mapping[str, Any]) -> dict[str, Any]:
        """只在财税 outbox 留投递证明，不复制 GEO 记录正文与 metadata。"""

        summary: dict[str, Any] = {
            "message_id": _text(receipt.get("message_id")),
        }
        for key in (
            "created_count",
            "updated_count",
            "archived_count",
            "skipped_existing_count",
        ):
            value = receipt.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                summary[key] = value
        raw_check_ids = receipt.get("indexing_check_ids")
        if isinstance(raw_check_ids, list):
            summary["indexing_check_ids"] = [
                item
                for item in raw_check_ids[:100]
                if isinstance(item, int) and not isinstance(item, bool) and item >= 1
            ]
        for source_key, target_key in (
            ("created", "created_record_ids"),
            ("updated", "updated_record_ids"),
            ("archived", "archived_record_ids"),
            ("skipped_existing", "skipped_record_ids"),
        ):
            raw_items = receipt.get(source_key)
            if not isinstance(raw_items, list):
                continue
            record_ids: list[int] = []
            for item in raw_items[:100]:
                if not isinstance(item, Mapping):
                    continue
                record_id = item.get("id", item.get("record_id"))
                if (
                    isinstance(record_id, int)
                    and not isinstance(record_id, bool)
                    and record_id >= 1
                ):
                    record_ids.append(record_id)
            summary[target_key] = list(dict.fromkeys(record_ids))
        return summary

    def _fail_preview_client_error(
        self,
        message_id: str,
        lease_fence: int,
        exc: GeoClientError,
    ) -> dict[str, Any]:
        return self._outbox.mark_failed(
            message_id,
            owner=self._owner,
            lease_fence=lease_fence,
            error_code=f"GEO_PREVIEW_{exc.code}",
            error_message="GEO 预览请求未完成",
            retryable=exc.retryable,
        )

    def _preview(
        self,
        claimed: Mapping[str, Any],
    ) -> tuple[
        dict[str, Any] | None,
        str | None,
        dict[str, Any] | None,
    ]:
        message_id = str(claimed["message_id"])
        lease_fence = int(claimed["attempt_count"])
        project_id = int(claimed["project_id"])
        payload = dict(claimed["payload"])
        path = (
            f"/api/projects/{project_id}/integrations/"
            "content/events/preview"
        )
        try:
            response = self._client.request(
                "POST",
                path,
                body=self._request_body(payload),
                content_type="application/json",
            )
        except GeoClientError as exc:
            return None, None, self._fail_preview_client_error(
                message_id, lease_fence, exc
            )
        if response.status_code != 200:
            retryable = response.status_code in {408, 425, 429} or response.status_code >= 500
            try:
                _err_body = response.body.decode("utf-8", errors="replace")[:2000]
            except Exception:
                _err_body = "(无法读取 response body)"
            _LOGGER.error(
                "GEO preview 返回 %s，body: %s", response.status_code, _err_body
            )
            return None, None, self._outbox.mark_failed(
                message_id,
                owner=self._owner,
                lease_fence=lease_fence,
                error_code=f"GEO_PREVIEW_HTTP_{response.status_code}",
                error_message=f"GEO 预览接口返回非成功状态: {_err_body[:300]}",
                retryable=retryable,
            )
        preview = self._json_body(response)
        receipt = _text(preview.get("preview_receipt")) if preview else ""
        normalized_hash = (
            _text(preview.get("payload_hash")).lower() if preview else ""
        )
        if (
            preview is None
            or _text(preview.get("message_id")) != message_id
            or not receipt
            or len(receipt) > 1000
            or _SHA256.fullmatch(normalized_hash) is None
        ):
            return None, None, self._outbox.mark_failed(
                message_id,
                owner=self._owner,
                lease_fence=lease_fence,
                error_code="GEO_PREVIEW_RESPONSE_INVALID",
                error_message="GEO 预览回执格式无效",
                retryable=False,
            )
        confirmed = dict(payload)
        confirmed["confirmed"] = True
        confirmed["preview_receipt"] = receipt
        return confirmed, normalized_hash, None

    def _import(
        self,
        claimed: Mapping[str, Any],
        confirmed: Mapping[str, Any],
        normalized_payload_hash: str,
    ) -> dict[str, Any]:
        message_id = str(claimed["message_id"])
        lease_fence = int(claimed["attempt_count"])
        project_id = int(claimed["project_id"])
        path = (
            f"/api/projects/{project_id}/integrations/"
            "content/events/import"
        )
        try:
            response = self._client.request(
                "POST",
                path,
                body=self._request_body(confirmed),
                content_type="application/json",
            )
        except GeoClientError as exc:
            return self._outbox.mark_failed(
                message_id,
                owner=self._owner,
                lease_fence=lease_fence,
                error_code=f"GEO_IMPORT_{exc.code}",
                error_message="GEO 确认导入结果未知",
                retryable=False,
                in_doubt=True,
            )
        if response.status_code not in {200, 201}:
            uncertain = response.status_code >= 500
            return self._outbox.mark_failed(
                message_id,
                owner=self._owner,
                lease_fence=lease_fence,
                error_code=f"GEO_IMPORT_HTTP_{response.status_code}",
                error_message=(
                    "GEO 确认导入结果未知"
                    if uncertain
                    else "GEO 确认导入被拒绝"
                ),
                retryable=False,
                in_doubt=uncertain,
            )
        receipt = self._json_body(response)
        if receipt is None or _text(receipt.get("message_id")) != message_id:
            return self._outbox.mark_failed(
                message_id,
                owner=self._owner,
                lease_fence=lease_fence,
                error_code="GEO_IMPORT_RESPONSE_INVALID",
                error_message="GEO 确认导入可能成功但回执无效",
                retryable=False,
                in_doubt=True,
            )
        summary = self._receipt_summary(receipt)
        summary["source_payload_hash"] = str(claimed["payload_hash"])
        summary["normalized_payload_hash"] = normalized_payload_hash
        return self._outbox.mark_delivered(
            message_id,
            owner=self._owner,
            lease_fence=lease_fence,
            receipt=summary,
        )

    def dispatch_one(self) -> dict[str, Any] | None:
        claimed = self._outbox.claim_next(
            owner=self._owner,
            lease_seconds=self._lease_seconds,
        )
        if claimed is None:
            return None
        confirmed, normalized_hash, terminal = self._preview(claimed)
        if terminal is not None:
            return terminal
        assert confirmed is not None
        assert normalized_hash is not None
        self._outbox.renew_lease(
            str(claimed["message_id"]),
            owner=self._owner,
            lease_fence=int(claimed["attempt_count"]),
            lease_seconds=self._lease_seconds,
        )
        return self._import(claimed, confirmed, normalized_hash)

    def dispatch_message(self, message_id: str) -> dict[str, Any]:
        claimed = self._outbox.claim_message(
            message_id,
            owner=self._owner,
            lease_seconds=self._lease_seconds,
        )
        confirmed, normalized_hash, terminal = self._preview(claimed)
        if terminal is not None:
            return terminal
        assert confirmed is not None
        assert normalized_hash is not None
        self._outbox.renew_lease(
            str(claimed["message_id"]),
            owner=self._owner,
            lease_fence=int(claimed["attempt_count"]),
            lease_seconds=self._lease_seconds,
        )
        return self._import(claimed, confirmed, normalized_hash)

    def dispatch_pending(self, *, limit: int = 10) -> list[dict[str, Any]]:
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
            raise ValueError("limit 必须在 1 到 100 之间")
        results: list[dict[str, Any]] = []
        for _ in range(limit):
            try:
                result = self.dispatch_one()
            except GeoSourceKeyMigrationRequired as exc:
                if not results:
                    raise
                _LOGGER.warning(
                    "[GEO_DISPATCH_PARTIAL] code=%s plan_hash=%s "
                    "baseline_message_id=%s rekey_count=%s ambiguous_count=%s "
                    "completed_count=%s blocked_enqueue=0 blocked_dispatch=0",
                    exc.code,
                    exc.plan_hash,
                    exc.baseline_message_id,
                    exc.rekey_count,
                    exc.ambiguous_count,
                    len(results),
                )
                break
            if result is None:
                break
            results.append(result)
        return results


__all__ = [
    "CONTRACT_VERSION",
    "SOURCE_KEY_MIGRATION_PLAN_VERSION",
    "SOURCE_SYSTEM",
    "GeoSyncDispatcher",
    "GeoSyncOutbox",
    "GeoSourceKeyMigrationRequired",
    "build_geo_rekey_sync_event",
    "build_geo_sync_event",
    "plan_geo_source_key_migration",
    "validate_rekey_import_result",
]
