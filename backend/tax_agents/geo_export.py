"""内容系统向 GEO 提供的只读、版本化导出合同。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlsplit

from tax_agents.data_paths import DATA_ROOT
from tax_agents import geo_source_identity as source_identity


CONTRACT_VERSION = "tax-geo.v1"
_DATA_META_FIELDS = (
    "task_id",
    "workflow_id",
    "platform",
    "title",
    "topic",
    "content_type",
    "content_id",
    "publish_date",
    "publish_time",
    "url",
)
_DATA_METRIC_FIELDS = (
    "exposure",
    "views",
    "play_count",
    "reads",
    "likes",
    "comments",
    "shares",
    "collects",
    "followers",
    "finish_rate",
    "click_rate",
    "fans_gain",
    "revenue",
)
_DATA_SNAPSHOT_FIELDS = ("recorded_at", "hours_after_publish", "source")
_FINAL_DELIVERY_STATUSES = frozenset({"approved"})
_SENSITIVE_KEY_PARTS = frozenset(
    {
        "apiKey".casefold(),
        "apikey",
        "auth",
        "authentication",
        "authorization",
        "bearer",
        "cookie",
        "cookies",
        "credential",
        "credentials",
        "key",
        "password",
        "passwd",
        "pwd",
        "secret",
        "token",
    }
)
_PLATFORM_METRIC_FIELDS = (
    *_DATA_METRIC_FIELDS,
    "work_url",
    "status",
    "sample_window",
    "metrics_type",
    "is_baseline",
    "captured_at",
    "recorded_at",
)
_PLATFORM_WORK_FIELDS = (
    "task_id",
    "title",
    "work_url",
    "work_id",
    "comment_keyword",
    "primary_keyword",
    "search_keywords",
)
_FLAT_METRIC_FIELDS = (
    "task_id",
    "title",
    "platform",
    "publish_date",
    "publish_time",
    "url",
    "captured_at",
    "recorded_at",
    "metrics_type",
    "is_baseline",
    "sample_window",
    "status",
    *_DATA_METRIC_FIELDS,
)
_COMMENT_FIELDS = (
    "task_id",
    "status",
    "reason",
    "section",
    "keyword",
    "work_url",
    "work_id",
    "comment_keyword",
    "text",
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


def _first_text(item: Mapping[str, Any], *keys: str) -> str:
    for key in keys:
        value = _text(item.get(key))
        if value:
            return value
    return ""


def _public_http_url(item: Mapping[str, Any], *keys: str) -> str:
    value = _first_text(item, *keys)
    if not value:
        return ""
    parsed = urlsplit(value)
    if (
        parsed.scheme.casefold() not in {"http", "https"}
        or parsed.hostname is None
        or parsed.username is not None
        or parsed.password is not None
    ):
        return ""
    return value


_WORK_URL_KEYS = ("work_url", "work_link")
_SOURCE_URL_KEYS = ("url", "source_url", "official_url", "link")
_URL_SCHEME_PREFIX = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*:")


def _looks_like_link_attempt(value: str) -> bool:
    """区分「给了链接但不可用」与「写了句待核查的话」。

    模型常把 source_url 填成「官方公告待核查」这类散文占位，那是正常的待核查状态；
    而 `javascript:`、`ftp://`、`www.` 开头的值是真想给链接，只是给不出可用的。
    """
    if "://" in value:
        return True
    if value.casefold().startswith("www."):
        return True
    return bool(_URL_SCHEME_PREFIX.match(value))


def _has_unusable_link_attempt(item: Mapping[str, Any], *keys: str) -> bool:
    raw = _first_text(item, *keys)
    if not raw or not _looks_like_link_attempt(raw):
        return False
    return not _public_http_url(item, *keys)


def _artifact(task_view: Mapping[str, Any], artifact_type: str) -> Mapping[str, Any] | None:
    artifacts = task_view.get("active_artifacts")
    if isinstance(artifacts, (str, bytes)) or not isinstance(artifacts, Sequence):
        return None
    candidates: list[tuple[tuple[int, int, int], Mapping[str, Any]]] = []
    for index, item in enumerate(artifacts):
        if not isinstance(item, Mapping) or item.get("artifact_type") != artifact_type:
            continue
        version = item.get("version")
        version_number = version if isinstance(version, int) and not isinstance(version, bool) else 0
        active_priority = 1 if item.get("status") == "active" else 0
        candidates.append(((version_number, active_priority, index), item))
    if not candidates:
        return None
    return max(candidates, key=lambda candidate: candidate[0])[1]


def _source_items(content: Any) -> list[Mapping[str, Any]]:
    if isinstance(content, Mapping):
        for key in ("source_candidates", "candidates", "sources", "items"):
            nested = content.get(key)
            if isinstance(nested, Sequence) and not isinstance(nested, (str, bytes)):
                return [item for item in nested if isinstance(item, Mapping)]
        return [content]
    if isinstance(content, Sequence) and not isinstance(content, (str, bytes)):
        return [item for item in content if isinstance(item, Mapping)]
    return []


def _fact_items(content: Any) -> list[Mapping[str, Any]]:
    if not isinstance(content, Mapping):
        return []
    artifacts = content.get("artifacts")
    if isinstance(artifacts, Mapping):
        content = artifacts
    facts = content.get("fact_pack")
    if isinstance(facts, Mapping):
        facts = facts.get("facts") or facts.get("items")
    if isinstance(facts, Sequence) and not isinstance(facts, (str, bytes)):
        return [item for item in facts if isinstance(item, Mapping)]
    return []


def _normalize_source(item: Mapping[str, Any], *, source_kind: str) -> dict[str, Any] | None:
    # 给了链接却不可用（内嵌凭据、非 http scheme、裸域名）比没给链接更危险：
    # 它声称了可核验性却交付不了，整条拒绝，不能只把 url 抹成空后照常导出。
    if _has_unusable_link_attempt(item, *_SOURCE_URL_KEYS):
        return None
    # 已发布作品链接不是事实来源。条目可以同时带来源链接和 work_url（此时按来源导出，
    # work_url 不会被提升为 url）；但唯一链接就是 work_url 时，它是作品而非来源，拒绝。
    if _first_text(item, *_WORK_URL_KEYS) and not _public_http_url(
        item, *_SOURCE_URL_KEYS
    ):
        return None
    normalized = {
        "source_kind": source_kind,
        "id": _first_text(item, "id", "source_id", "candidate_id"),
        # source_name 来自 source_candidates；document_title 来自政策文件
        "title": _first_text(
            item,
            "title",
            "name",
            "source_name",
            "document_title",
            "document_ref",
        ),
        # claim/fact/statement 来自 approved_fact_pack；pending_verification_items 来自 source_candidates
        "claim": _first_text(
            item,
            "claim",
            "fact",
            "statement",
            "pending_verification_items",
            "verification_pending",
        ),
        # applicable_subject 来自 approved_fact_pack；publisher/authority 来自 source_candidates
        "source": _first_text(
            item,
            "source",
            "publisher",
            "authority",
            "source_name",
            "publisher_name",
        ),
        # issuer 是新增展示证据，不补入参与旧 source_key 的 source。
        "issuer": _text(item.get("issuer")),
        "url": _public_http_url(item, *_SOURCE_URL_KEYS),
        "applicable_subject": _first_text(
            item,
            "applicable_subject",
            "applicable_scope",
            "scope",
        ),
        # applicable_time 来自 approved_fact_pack；publish_date 来自 source_candidates
        "publication_date": _first_text(
            item,
            "publication_date",
            "publish_date",
            "applicable_time",
            "published_at",
            "date",
        ),
        "document_number": _first_text(
            item,
            "document_number",
            "document_no",
            "policy_number",
            "document_ref",
        ),
        "conclusion": _first_text(item, "conclusion", "verification_status", "status"),
    }
    if source_kind == "approved_fact":
        # 包批准只表示流程通过，保留原始事实类型与逐条核验边界。
        normalized["fact_source_kind"] = _text(item.get("source_kind"))
        for field in (
            "verification_basis", "validity_status", "limitations", "topic_slot",
            "article_clause", "effective_date", "superseded_by",
            "quantitative_threshold", "applicable_time",
        ):
            normalized[field] = _text(item.get(field))
    # related_leads 是待核查线索而不是事实断言；只补候选标题，不填 claim。
    if not normalized["title"] and source_kind == "source_candidate":
        leads = item.get("related_leads")
        if isinstance(leads, str):
            normalized["title"] = leads.strip()
        if isinstance(leads, list):
            normalized["title"] = "；".join(
                lead.strip() for lead in leads if isinstance(lead, str) and lead.strip()
            )
    source_identity.fact_identity_parts(
        normalized,
        source_url=normalized["url"],
        claim=normalized["claim"],
    )
    return normalized


def _content_sources(task_view: Mapping[str, Any]) -> list[dict[str, Any]]:
    sources: list[dict[str, Any]] = []
    source_artifact = _artifact(task_view, "source_candidates")
    if source_artifact is not None:
        for index, item in enumerate(_source_items(source_artifact.get("content"))):
            try:
                normalized = _normalize_source(item, source_kind="source_candidate")
            except source_identity.SourceKeyIdentityError as exc:
                raise source_identity.SourceKeyIdentityError(
                    f"source_candidates[{index}]: {exc}"
                ) from exc
            if normalized is not None:
                sources.append(normalized)
    fact_artifact = _artifact(task_view, "approved_fact_pack")
    if fact_artifact is not None:
        for index, item in enumerate(_fact_items(fact_artifact.get("content"))):
            try:
                normalized = _normalize_source(item, source_kind="approved_fact")
            except source_identity.SourceKeyIdentityError as exc:
                raise source_identity.SourceKeyIdentityError(
                    f"approved_fact_pack.fact_pack[{index}]: {exc}"
                ) from exc
            if normalized is not None:
                sources.append(normalized)

    # 只合并旧投影本就相同的记录；新保留的槽位/依据不得制造重复 source_key，
    # 也不得吞掉旧投影已冲突、原本应被稳定身份门拒绝的记录。
    legacy_fields = (
        "source_kind", "id", "title", "claim", "source", "url",
        "applicable_subject", "publication_date", "document_number", "conclusion",
    )
    evidence_fields = (
        "fact_source_kind", "verification_basis", "validity_status", "limitations",
        "topic_slot", "article_clause", "effective_date", "superseded_by",
        "quantitative_threshold", "applicable_time", "issuer",
    )
    unique: dict[tuple[str, ...], dict[str, Any]] = {}
    for source in sources:
        key = tuple(source[field] for field in legacy_fields)
        existing = unique.get(key)
        if existing is None:
            unique[key] = source
            continue
        if source["source_kind"] == "approved_fact":
            evidence = existing.setdefault("verification_evidence", [
                {field: existing[field] for field in evidence_fields},
            ])
        issuers = sorted({
            *existing.get("issuers", [existing["issuer"]]), source["issuer"],
        } - {""})
        if issuers:
            existing["issuers"] = issuers
            if not existing["issuer"]:
                existing["issuer"] = issuers[0]
        if source["source_kind"] != "approved_fact":
            continue
        incoming = {field: source[field] for field in evidence_fields}
        if incoming not in evidence:
            evidence.append(incoming)
        evidence.sort(key=_canonical_hash)
        existing["topic_slots"] = sorted({row["topic_slot"] for row in evidence} - {""})
        if len(existing["topic_slots"]) > 1:
            existing["topic_slot"] = ""
        existing["verification_conflict"] = len({
            _canonical_hash({field: row[field] for field in evidence_fields
                             if field != "topic_slot"})
            for row in evidence
        }) > 1
    return sorted(
        unique.values(),
        key=lambda item: (
            item["source_kind"],
            item["url"],
            item["id"],
            item["title"],
            item["claim"],
        ),
    )


def _tags(value: Any) -> list[str]:
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return [text for item in value if (text := _text(item))]
    return []


def _normalize_platform_content(
    platform: str,
    version: Mapping[str, Any],
    *,
    fallback_title: str,
) -> dict[str, Any]:
    title = _first_text(version, "title", "headline", "short_title") or fallback_title
    body = _first_text(
        version,
        "body",
        "description",
        "copy",
        "script",
        "caption",
        "content",
        "publish_text",
    )
    publish_text = _first_text(version, "publish_text") or body
    first_comment = _first_text(version, "first_comment", "comment")
    normalized: dict[str, Any] = {
        "platform": platform,
        "title": title,
        "body": body,
        "publish_text": publish_text,
        "first_comment": first_comment,
        "tags": _tags(version.get("tags")),
    }
    normalized["content_hash"] = _canonical_hash(normalized)
    return normalized

def topic_keywords(task_view: Mapping[str, Any]) -> tuple[str, list[str]]:
    """已批准长文选题的主关键词与搜索词。

    这是真实用户会输入的检索表述（`topic_research` 1.5.0 起为必填），GEO 侧用它做
    decision_intent 口径的检索词；取不到时返回空值，由调用方回落，不得编造。
    """

    artifact = _artifact(task_view, "approved_topic")
    content = artifact.get("content") if isinstance(artifact, Mapping) else None
    selected = content.get("selected_topic") if isinstance(content, Mapping) else None
    if not isinstance(selected, Mapping):
        return "", []
    primary = str(selected.get("primary_keyword") or "").strip()
    raw_keywords = selected.get("search_keywords")
    keywords = (
        [str(item).strip() for item in raw_keywords if str(item).strip()]
        if isinstance(raw_keywords, list)
        else []
    )
    return primary, keywords



def _approved_platform_content(task_view: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    delivery_artifact = _artifact(task_view, "approved_delivery_package")
    if delivery_artifact is None:
        return {}
    delivery = delivery_artifact.get("content")
    if not isinstance(delivery, Mapping):
        return {}
    delivery_status = _text(delivery.get("status"))
    if delivery_status not in _FINAL_DELIVERY_STATUSES:
        return {}

    delivery_versions = delivery.get("platform_versions")
    if not isinstance(delivery_versions, Mapping):
        return {}

    raw_targets = delivery.get("target_platforms")
    if isinstance(raw_targets, (str, bytes)) or not isinstance(raw_targets, Sequence):
        return {}
    targets = [_text(item) for item in raw_targets if _text(item)]
    if not targets:
        return {}

    task = task_view.get("task")
    fallback_title = _first_text(task, "title") if isinstance(task, Mapping) else ""
    result: dict[str, dict[str, Any]] = {}
    for platform in dict.fromkeys(targets):
        version = delivery_versions.get(platform)
        if not isinstance(version, Mapping):
            continue
        result[platform] = _normalize_platform_content(
            platform,
            version,
            fallback_title=fallback_title,
        )
    return result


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
            if _key_parts(key_text) & _SENSITIVE_KEY_PARTS:
                raise ValueError(f"{path}.{key_text} 包含敏感键，拒绝导出")
            _reject_sensitive_keys(nested, path=f"{path}.{key_text}")
        return
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        for index, nested in enumerate(value):
            _reject_sensitive_keys(nested, path=f"{path}[{index}]")


def _validate_present_task_ids(value: Any, *, task_id: str, path: str) -> None:
    if isinstance(value, Mapping):
        if "task_id" in value and _text(value.get("task_id")) != task_id:
            raise ValueError(f"{path}.task_id 与顶层 task_id 不一致")
        for key, nested in value.items():
            _validate_present_task_ids(
                nested,
                task_id=task_id,
                path=f"{path}.{key}",
            )
        return
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        for index, nested in enumerate(value):
            _validate_present_task_ids(
                nested,
                task_id=task_id,
                path=f"{path}[{index}]",
            )


def _require_task_id(value: Mapping[str, Any], *, task_id: str, path: str) -> None:
    actual = _text(value.get("task_id"))
    if not actual:
        raise ValueError(f"{path}.task_id 不能为空")
    if actual != task_id:
        raise ValueError(f"{path}.task_id 与顶层 task_id 不一致")


def _copy_fields(value: Mapping[str, Any], fields: Sequence[str]) -> dict[str, Any]:
    return {field: deepcopy(value[field]) for field in fields if field in value}


def _bound_artifact(
    task_view: Mapping[str, Any],
    artifact_type: str,
    *,
    task_id: str,
) -> Mapping[str, Any] | None:
    artifact = _artifact(task_view, artifact_type)
    if artifact is None:
        return None
    _require_task_id(artifact, task_id=task_id, path=artifact_type)
    return artifact


def _platform_metrics(
    task_view: Mapping[str, Any],
    *,
    task_id: str,
) -> dict[str, Any]:
    artifact = _bound_artifact(task_view, "platform_metrics", task_id=task_id)
    if artifact is None:
        return {}
    content = artifact.get("content")
    if not isinstance(content, Mapping):
        raise ValueError("platform_metrics.content 必须是对象")
    _reject_sensitive_keys(content, path="platform_metrics.content")
    _require_task_id(content, task_id=task_id, path="platform_metrics.content")
    _validate_present_task_ids(
        content,
        task_id=task_id,
        path="platform_metrics.content",
    )

    normalized = _copy_fields(
        content,
        ("task_id", "metrics_type", "title", "timestamp", "sync_source",
         "is_baseline", "sample_window", "status"),
    )
    raw_platforms = content.get("platforms")
    if raw_platforms is not None:
        if not isinstance(raw_platforms, Mapping):
            raise ValueError("platform_metrics.content.platforms 必须是对象")
        normalized["platforms"] = {
            str(platform): _copy_fields(item, _PLATFORM_METRIC_FIELDS)
            for platform, item in raw_platforms.items()
            if isinstance(platform, str) and isinstance(item, Mapping)
        }

    raw_summary = content.get("summary")
    if raw_summary is not None:
        if not isinstance(raw_summary, Mapping):
            raise ValueError("platform_metrics.content.summary 必须是对象")
        normalized["summary"] = _copy_fields(
            raw_summary,
            ("total_platforms", "baseline_window", "note"),
        )

    raw_targets = content.get("target_platforms")
    if raw_targets is not None:
        if isinstance(raw_targets, (str, bytes)) or not isinstance(
            raw_targets, Sequence
        ):
            raise ValueError("platform_metrics.content.target_platforms 必须是数组")
        normalized["target_platforms"] = [
            item.strip()
            for item in raw_targets
            if isinstance(item, str) and item.strip()
        ]

    raw_works = content.get("platform_works")
    if raw_works is not None:
        if not isinstance(raw_works, Mapping):
            raise ValueError("platform_metrics.content.platform_works 必须是对象")
        primary_kw, search_kws = topic_keywords(task_view)

        enriched_works: dict[str, dict[str, Any]] = {}
        for platform, item in raw_works.items():
            if not (isinstance(platform, str) and isinstance(item, Mapping)):
                continue
            copied = _copy_fields(item, _PLATFORM_WORK_FIELDS)
            if primary_kw and "primary_keyword" not in copied:
                copied["primary_keyword"] = primary_kw
            if search_kws and "search_keywords" not in copied:
                copied["search_keywords"] = list(search_kws)
            enriched_works[str(platform)] = copied
        normalized["platform_works"] = enriched_works

    raw_rows = content.get("metrics")
    if raw_rows is not None:
        if isinstance(raw_rows, (str, bytes)) or not isinstance(raw_rows, Sequence):
            raise ValueError("platform_metrics.content.metrics 必须是数组")
        rows: list[dict[str, Any]] = []
        for index, row in enumerate(raw_rows):
            if not isinstance(row, Mapping):
                raise ValueError(
                    f"platform_metrics.content.metrics[{index}] 必须是对象"
                )
            _require_task_id(
                row,
                task_id=task_id,
                path=f"platform_metrics.content.metrics[{index}]",
            )
            rows.append(_copy_fields(row, _FLAT_METRIC_FIELDS))
        normalized["metrics"] = rows
    return normalized

def _platform_name_list(raw_items: Any) -> list[str]:
    return [
        item.strip()
        for item in raw_items
        if isinstance(item, str) and item.strip()
    ]



def _first_comment_package(
    task_view: Mapping[str, Any],
    *,
    task_id: str,
) -> dict[str, Any]:
    artifact = _bound_artifact(task_view, "first_comment_package", task_id=task_id)
    if artifact is None:
        return {}
    content = artifact.get("content")
    if not isinstance(content, Mapping):
        raise ValueError("first_comment_package.content 必须是对象")
    _reject_sensitive_keys(content, path="first_comment_package.content")
    _validate_present_task_ids(
        content,
        task_id=task_id,
        path="first_comment_package.content",
    )

    normalized: dict[str, Any] = {"task_id": task_id}
    if "status" in content:
        normalized["status"] = deepcopy(content["status"])
    raw_targets = content.get("target_platforms")
    if raw_targets is not None:
        if isinstance(raw_targets, (str, bytes)) or not isinstance(
            raw_targets, Sequence
        ):
            raise ValueError(
                "first_comment_package.content.target_platforms 必须是数组"
            )
        normalized["target_platforms"] = _platform_name_list(raw_targets)
    raw_skipped = content.get("skipped_platforms")
    if raw_skipped is not None:
        # 生成侧（build_first_comment_package）写 [platform]，而人工「跳过平台」/
        # 「已手动发送」和 safe_fill 回写的是 {platform: {reason, confirmed_by, ...}}。
        # 两种形状都是现网真实存量，导出只需要平台名，映射按平台名排序保证导出稳定。
        if isinstance(raw_skipped, Mapping):
            normalized["skipped_platforms"] = sorted(
                _platform_name_list(raw_skipped.keys())
            )
        elif not isinstance(raw_skipped, (str, bytes)) and isinstance(
            raw_skipped, Sequence
        ):
            normalized["skipped_platforms"] = _platform_name_list(raw_skipped)
        else:
            raise ValueError(
                "first_comment_package.content.skipped_platforms 必须是数组或对象"
            )
    raw_comments = content.get("comments")
    if raw_comments is not None:
        if not isinstance(raw_comments, Mapping):
            raise ValueError("first_comment_package.content.comments 必须是对象")
        normalized["comments"] = {
            str(platform): _copy_fields(item, _COMMENT_FIELDS)
            for platform, item in raw_comments.items()
            if isinstance(platform, str) and isinstance(item, Mapping)
        }
    return normalized


def _published_works(task_view: Mapping[str, Any]) -> list[dict[str, Any]]:
    """从 url_harvest_result.harvested 提取各平台已发布作品的公开 URL。"""
    artifact = _artifact(task_view, "url_harvest_result")
    if artifact is None:
        return []
    content = artifact.get("content")
    if not isinstance(content, Mapping):
        return []
    harvested = content.get("harvested")
    if not isinstance(harvested, Mapping):
        return []
    harvested_at = _text(content.get("harvested_at", ""))
    works: list[dict[str, Any]] = []
    for platform, info in harvested.items():
        if not isinstance(platform, str) or not isinstance(info, Mapping):
            continue
        work_url = _public_http_url(info, "work_url", "url")
        if not work_url:
            continue
        work: dict[str, Any] = {
            "platform": platform,
            "work_url": work_url,
        }
        work_id = _text(info.get("work_id", ""))
        if work_id:
            work["work_id"] = work_id
        source = _text(info.get("source", ""))
        if source:
            work["source"] = source
        if harvested_at:
            work["harvested_at"] = harvested_at
        works.append(work)
    return sorted(works, key=lambda w: w["platform"])


def _read_data_records(task_id: str, daily_root: Path) -> list[dict[str, Any]]:
    if not daily_root.is_dir():
        return []
    matches: list[dict[str, Any]] = []
    for path in sorted(daily_root.glob("*.json"), key=lambda item: item.name):
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        records = payload.get("records") if isinstance(payload, Mapping) else None
        if isinstance(records, (str, bytes)) or not isinstance(records, Sequence):
            continue
        for record in records:
            if not isinstance(record, Mapping):
                continue
            meta = record.get("meta")
            if isinstance(meta, Mapping) and meta.get("task_id") == task_id:
                metrics = record.get("metrics")
                snapshot = record.get("snapshot")
                matches.append(
                    {
                        "meta": {
                            field: deepcopy(meta[field])
                            for field in _DATA_META_FIELDS
                            if field in meta
                        },
                        "metrics": {
                            field: deepcopy(metrics[field])
                            for field in _DATA_METRIC_FIELDS
                            if isinstance(metrics, Mapping) and field in metrics
                        },
                        "snapshot": {
                            field: deepcopy(snapshot[field])
                            for field in _DATA_SNAPSHOT_FIELDS
                            if isinstance(snapshot, Mapping) and field in snapshot
                        },
                    }
                )
    # 与 GEO tax-geo.v1 导入模型的上限保持一致，保留最新 200 条。
    return matches[-200:]


def build_geo_export(
    task_view: Mapping[str, Any],
    *,
    daily_root: str | Path | None = None,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """从公开任务视图构造稳定合同；不访问网络，也不修改任何状态。"""

    if not isinstance(task_view, Mapping):
        raise ValueError("task_view 必须是对象")
    task = task_view.get("task")
    if not isinstance(task, Mapping):
        raise ValueError("task_view.task 必须是对象")
    task_id = _text(task.get("task_id"))
    if not task_id:
        raise ValueError("task_id 必须是非空字符串")
    if generated_at is None:
        generated_at = datetime.now(timezone.utc).isoformat()
    elif not _text(generated_at):
        raise ValueError("generated_at 必须是非空字符串")

    sources = _content_sources(task_view)
    approved_content = _approved_platform_content(task_view)
    content_hash = _canonical_hash(
        {
            "content_sources": sources,
            "approved_platform_content": approved_content,
        }
    )
    selected_daily_root = (
        Path(daily_root)
        if daily_root is not None
        else Path(DATA_ROOT) / "02-数据仓库" / "daily"
    )
    return {
        "contract_version": CONTRACT_VERSION,
        "task_id": task_id,
        "generated_at": generated_at,
        "content_hash": content_hash,
        "content_sources": sources,
        "approved_platform_content": approved_content,
        "published_works": _published_works(task_view),
        "manual_self_review": _manual_self_review(task_view, task_id=task_id),
        "platform_metrics": _platform_metrics(task_view, task_id=task_id),
        "first_comment_package": _first_comment_package(
            task_view,
            task_id=task_id,
        ),
        "data_records": [] if task.get("workflow_mode") == "community" else _read_data_records(task_id, selected_daily_root),
        "confirmed": False,
    }


def _manual_self_review(task_view: Mapping[str, Any], *, task_id: str) -> dict[str, Any]:
    artifact = _bound_artifact(task_view, "self_review_confirmation", task_id=task_id)
    if artifact is None:
        return {}
    content = artifact.get("content")
    if not isinstance(content, Mapping):
        raise ValueError("self_review_confirmation.content 必须是对象")
    _reject_sensitive_keys(content, path="self_review_confirmation.content")
    results = content.get("platform_results")
    if not isinstance(results, Mapping):
        raise ValueError("self_review_confirmation.content.platform_results 必须是对象")
    normalized = {}
    for platform, item in results.items():
        if not isinstance(platform, str) or not isinstance(item, Mapping):
            continue
        status = item.get("status")
        if status not in {"posted_manually", "not_posted"}:
            raise ValueError("self_review_confirmation 平台状态无效")
        normalized[platform] = {"status": status}
    return {
        "confirmed": content.get("confirmed") is True,
        "submission_mode": "manual",
        "platform_results": normalized,
    }


__all__ = ["CONTRACT_VERSION", "build_geo_export"]
