from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Collection, Mapping
from urllib.parse import urlsplit, urlunsplit

from fastapi import HTTPException

from app.db.connection import connect, resolve_execution_mode, utc_now
from app.services.records import (
    get_project,
    serialize_record,
    validate_record_metadata,
)


SOURCE_SYSTEM = "content_workbench"
SUPPORTED_PLATFORMS = {
    "wechat",
    "toutiao",
    "toutiao_long",
    "toutiao_micro",
    "douyin",
    "kuaishou",
    "bilibili",
    "shipinhao",
    "baijiahao",
    "zhihu",
}
PLATFORM_LABELS = {
    "wechat": "公众号",
    "toutiao": "头条号",
    "toutiao_long": "头条号长文",
    "toutiao_micro": "微头条",
    "douyin": "抖音",
    "kuaishou": "快手",
    "bilibili": "B站",
    "shipinhao": "视频号",
    "baijiahao": "百家号",
    "zhihu": "知乎",
}
METRIC_FIELDS = {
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
}
METRIC_CONTEXT_FIELDS = {
    "platform",
    "title",
    "work_url",
    "url",
    "captured_at",
    "recorded_at",
    "publish_date",
    "publish_time",
    "published_at",
    "measured_at",
    "task_id",
    "status",
    "sample_window",
}
COMMENT_FIELDS = {
    "task_id",
    "status",
    "reason",
    "section",
    "keyword",
    "work_url",
    "work_id",
    "comment_keyword",
    "text",
}
DATA_META_FIELDS = {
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
}
DATA_SNAPSHOT_FIELDS = {"recorded_at", "hours_after_publish", "source"}
SENSITIVE_KEY_PARTS = {
    "auth",
    "authentication",
    "authorization",
    "bearer",
    "api_key",
    "apikey",
    "access_key",
    "private_key",
    "password",
    "passwd",
    "secret",
    "cookie",
    "credential",
    "credentials",
    "access_token",
    "refresh_token",
    "session_token",
    "token",
    "key",
    "pwd",
}


def _canonical_hash(value: Any) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _reject_sensitive_unknown(value: Any, field: str) -> None:
    if isinstance(value, Mapping):
        for raw_key, nested in value.items():
            key_text = str(raw_key).strip()
            with_camel_boundaries = re.sub(
                r"(?<=[a-z0-9])(?=[A-Z])",
                "_",
                key_text,
            )
            key_parts = {
                part.casefold()
                for part in re.split(r"[^A-Za-z0-9]+", with_camel_boundaries)
                if part
            }
            if key_parts & SENSITIVE_KEY_PARTS:
                raise HTTPException(
                    status_code=422,
                    detail=f"{field} 包含未允许的敏感字段",
                )
            _reject_sensitive_unknown(nested, f"{field}.{raw_key}")
    elif isinstance(value, list):
        for index, nested in enumerate(value):
            _reject_sensitive_unknown(nested, f"{field}[{index}]")


def _normalized_host(value: str) -> str:
    text = value.strip().casefold()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    return text.rstrip(".")


def verify_bridge_access(
    *,
    request_host: str,
    provided_token: str | None,
    configured_token: str,
    allowed_hosts: Collection[str],
) -> None:
    """校验 GEO 内部 API 的回环 Host 与独立强令牌。"""
    if not isinstance(configured_token, str) or len(configured_token) < 32:
        raise HTTPException(status_code=503, detail="GEO 桥接认证未安全配置")
    try:
        parsed_host = urlsplit(f"//{request_host.strip()}").hostname or ""
    except ValueError:
        parsed_host = ""
    allowed = {_normalized_host(str(item)) for item in allowed_hosts if str(item).strip()}
    if not parsed_host or _normalized_host(parsed_host) not in allowed:
        raise HTTPException(status_code=403, detail="GEO 桥接请求 Host 不在允许列表")
    candidate = provided_token if isinstance(provided_token, str) else ""
    if not hmac.compare_digest(candidate.encode("utf-8"), configured_token.encode("utf-8")):
        raise HTTPException(
            status_code=401,
            detail="GEO 桥接认证失败",
            headers={"WWW-Authenticate": "X-GEO-Bridge-Token"},
        )


def _receipt_message(
    *,
    project_id: int,
    task_id: str,
    contract_version: str,
    content_hash: str,
    plan_hash: str,
    expires_at: int,
) -> bytes:
    return json.dumps(
        {
            "project_id": project_id,
            "task_id": task_id,
            "contract_version": contract_version,
            "content_hash": content_hash,
            "plan_hash": plan_hash,
            "expires_at": expires_at,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def attach_preview_receipt(
    plan: Mapping[str, Any],
    *,
    project_id: int,
    secret: str,
    ttl_seconds: int = 300,
) -> dict[str, Any]:
    clean_plan = dict(plan)
    plan_hash = _canonical_hash(clean_plan)
    ttl = min(max(int(ttl_seconds), 30), 900)
    expires_at = int(time.time()) + ttl
    message = _receipt_message(
        project_id=project_id,
        task_id=str(clean_plan["task_id"]),
        contract_version=str(clean_plan["contract_version"]),
        content_hash=str(clean_plan["content_hash"]),
        plan_hash=plan_hash,
        expires_at=expires_at,
    )
    signature = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    clean_plan.update(
        {
            "plan_hash": plan_hash,
            "preview_expires_at": datetime.fromtimestamp(
                expires_at, timezone.utc
            ).isoformat(),
            "preview_receipt": f"v1.{expires_at}.{signature}",
        }
    )
    return clean_plan


def verify_preview_receipt(
    plan: Mapping[str, Any],
    *,
    project_id: int,
    secret: str,
    receipt: str,
) -> None:
    if not receipt:
        raise HTTPException(status_code=409, detail="必须先预览并提供有效收据")
    parts = receipt.split(".")
    if len(parts) != 3 or parts[0] != "v1" or not parts[1].isdigit():
        raise HTTPException(status_code=409, detail="预览收据无效")
    expires_at = int(parts[1])
    if expires_at <= int(time.time()):
        raise HTTPException(status_code=409, detail="预览收据已过期，请重新预览")
    plan_hash = _canonical_hash(dict(plan))
    message = _receipt_message(
        project_id=project_id,
        task_id=str(plan["task_id"]),
        contract_version=str(plan["contract_version"]),
        content_hash=str(plan["content_hash"]),
        plan_hash=plan_hash,
        expires_at=expires_at,
    )
    expected = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(parts[2], expected):
        raise HTTPException(status_code=409, detail="预览收据与当前项目或数据不匹配")


def _artifact_content(value: Mapping[str, Any] | None, field: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise HTTPException(status_code=422, detail=f"{field} 必须是对象")
    content = value.get("content")
    if content is not None:
        if not isinstance(content, Mapping):
            raise HTTPException(status_code=422, detail=f"{field}.content 必须是对象")
        return dict(content)
    return dict(value)


def _validate_task_id(actual: Any, expected: str, field: str, *, required: bool = False) -> None:
    text = str(actual or "").strip()
    if required and not text:
        raise HTTPException(status_code=422, detail=f"{field}.task_id 不能为空")
    if text and text != expected:
        raise HTTPException(status_code=422, detail=f"{field}.task_id 与导入任务不一致")


def _reject_unknown_fields(
    value: Mapping[str, Any],
    allowed: set[str],
    field: str,
) -> None:
    unknown = sorted(str(key) for key in value if str(key) not in allowed)
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=f"{field} 包含未知字段: {', '.join(unknown)}",
        )


def _normalize_http_url(value: Any, field: str, *, field_name: str) -> tuple[str, str, str, str]:
    if not isinstance(value, str) or len(value.strip()) > 1000:
        raise HTTPException(status_code=422, detail=f"{field}.{field_name} 必须是链接")
    clean = value.strip()
    try:
        parsed = urlsplit(clean)
        port = parsed.port
    except ValueError:
        raise HTTPException(status_code=422, detail=f"{field}.{field_name} 链接无效") from None
    scheme = parsed.scheme.casefold()
    host = (parsed.hostname or "").casefold().rstrip(".")
    if scheme not in {"http", "https"} or not host:
        raise HTTPException(
            status_code=422,
            detail=f"{field}.{field_name} 必须是 http/https 链接",
        )
    if parsed.username is not None or parsed.password is not None:
        raise HTTPException(
            status_code=422,
            detail=f"{field}.{field_name} 不允许 userinfo 凭据",
        )
    normalized_port = "" if port is None or (scheme, port) in {("http", 80), ("https", 443)} else f":{port}"
    host_text = f"[{host}]" if ":" in host else host
    path = parsed.path or "/"
    normalized = urlunsplit((scheme, f"{host_text}{normalized_port}", path, parsed.query, ""))
    return normalized, host, path.casefold(), parsed.query


def _is_platform_public_url(platform: str, host: str, path: str, query: str) -> bool:
    if platform == "wechat":
        return host == "mp.weixin.qq.com" and (path == "/s" or path.startswith("/s/"))
    if platform in {"toutiao", "toutiao_long", "toutiao_micro"}:
        return host in {"toutiao.com", "www.toutiao.com", "m.toutiao.com"} and path.startswith(
            ("/article/", "/w/", "/item/", "/a")
        )
    if platform == "douyin":
        return (
            host in {"douyin.com", "www.douyin.com"}
            and path.startswith(("/video/", "/note/"))
        ) or (host == "v.douyin.com" and path not in {"", "/"})
    if platform == "kuaishou":
        return (
            host in {"kuaishou.com", "www.kuaishou.com"}
            and path.startswith("/short-video/")
        ) or (host == "v.kuaishou.com" and path not in {"", "/"})
    if platform == "bilibili":
        return (
            host in {"bilibili.com", "www.bilibili.com"}
            and path.startswith("/video/")
        ) or (host == "b23.tv" and path not in {"", "/"})
    if platform == "shipinhao":
        return (
            host == "channels.weixin.qq.com" and path.startswith("/web/pages/feed")
        ) or (host == "weixin.qq.com" and path.startswith("/sph/"))
    if platform == "baijiahao":
        return host == "baijiahao.baidu.com" and path == "/s" and bool(
            re.search(r"(?:^|&)id=[^&]+", query, re.IGNORECASE)
        )
    if platform == "zhihu":
        return (
            host == "zhuanlan.zhihu.com" and path.startswith("/p/")
        ) or (
            host in {"zhihu.com", "www.zhihu.com"}
            and (path.startswith("/question/") or path.startswith("/pin/"))
        )
    return False


def _clean_work_url(value: Any, field: str, platform: str) -> str:
    if value is None or value == "":
        return ""
    clean, host, path, query = _normalize_http_url(value, field, field_name="work_url")
    if not _is_platform_public_url(platform, host, path, query):
        raise HTTPException(
            status_code=422,
            detail=f"{field}.work_url 必须是 {PLATFORM_LABELS[platform]} 平台公开作品链接，不能是错域或创作者后台",
        )
    return clean


def _clean_source_url(value: Any, field: str) -> str:
    clean, _, _, _ = _normalize_http_url(value, field, field_name="url")
    return clean


def _clean_platform(value: Any, field: str) -> str:
    platform = str(value or "").strip()
    if platform not in SUPPORTED_PLATFORMS:
        raise HTTPException(status_code=422, detail=f"{field}.platform 不受支持: {platform or '空'}")
    return platform


def _numeric_metric(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number


def _metric_value(metrics: Mapping[str, Any]) -> float:
    candidates = [
        _numeric_metric(metrics.get("exposure")),
        _numeric_metric(metrics.get("views")),
        _numeric_metric(metrics.get("reads")),
    ]
    return max((value for value in candidates if value is not None), default=0.0)


def _clean_metric_fields(
    metrics: Mapping[str, Any],
    field: str,
    *,
    allowed_context: set[str] | None = None,
) -> dict[str, int | float]:
    _reject_unknown_fields(
        metrics,
        METRIC_FIELDS | (allowed_context or set()),
        field,
    )
    cleaned: dict[str, int | float] = {}
    for name in METRIC_FIELDS:
        if name not in metrics or metrics[name] is None:
            continue
        number = _numeric_metric(metrics[name])
        if number is None:
            raise HTTPException(status_code=422, detail=f"{field}.{name} 必须是非负有限数值")
        cleaned[name] = int(number) if number.is_integer() else number
    return cleaned


def _latest_data_records(
    task_id: str,
    records: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for index, record in enumerate(records):
        if not isinstance(record, Mapping):
            raise HTTPException(status_code=422, detail=f"data_records[{index}] 必须是对象")
        _reject_unknown_fields(record, {"meta", "metrics", "snapshot"}, f"data_records[{index}]")
        meta = record.get("meta")
        if not isinstance(meta, Mapping):
            raise HTTPException(status_code=422, detail=f"data_records[{index}].meta 必须是对象")
        _reject_unknown_fields(meta, DATA_META_FIELDS, f"data_records[{index}].meta")
        _validate_task_id(meta.get("task_id"), task_id, f"data_records[{index}]", required=True)
        platform = _clean_platform(meta.get("platform"), f"data_records[{index}].meta")
        _clean_work_url(meta.get("url"), f"data_records[{index}].meta", platform)
        raw_metrics = record.get("metrics") or {}
        if not isinstance(raw_metrics, Mapping):
            raise HTTPException(status_code=422, detail=f"data_records[{index}].metrics 必须是对象")
        _reject_unknown_fields(raw_metrics, METRIC_FIELDS, f"data_records[{index}].metrics")
        snapshot = record.get("snapshot") or {}
        if not isinstance(snapshot, Mapping):
            raise HTTPException(status_code=422, detail=f"data_records[{index}].snapshot 必须是对象")
        _reject_unknown_fields(snapshot, DATA_SNAPSHOT_FIELDS, f"data_records[{index}].snapshot")
        captured_at = str(
            snapshot.get("recorded_at")
            or meta.get("publish_time")
            or meta.get("publish_date")
            or ""
        ).strip()
        candidate = dict(record)
        candidate["_captured_at"] = captured_at
        previous = latest.get(platform)
        if previous is None or captured_at >= str(previous.get("_captured_at") or ""):
            latest[platform] = candidate
    return latest


def _clean_content_sources(raw_sources: list[dict[str, Any]]) -> list[dict[str, str]]:
    cleaned: list[dict[str, str]] = []
    seen: set[str] = set()
    optional_fields = {
        "source_kind": 80,
        "id": 200,
        "claim": 2000,
        "source": 300,
        "publication_date": 40,
        "document_number": 300,
        "conclusion": 300,
    }
    for index, raw in enumerate(raw_sources):
        if not isinstance(raw, Mapping):
            raise HTTPException(status_code=422, detail=f"content_sources[{index}] 必须是对象")
        _reject_unknown_fields(
            raw,
            {"title", "url", *optional_fields},
            f"content_sources[{index}]",
        )
        url = _clean_source_url(raw.get("url"), f"content_sources[{index}]")
        if url in seen:
            continue
        seen.add(url)
        title = str(raw.get("title") or "政策/事实来源").strip()[:300]
        item = {"title": title or "政策/事实来源", "url": url}
        for field, max_length in optional_fields.items():
            value = raw.get(field)
            if value is None or value == "":
                continue
            if not isinstance(value, str):
                raise HTTPException(
                    status_code=422,
                    detail=f"content_sources[{index}].{field} 必须是字符串",
                )
            text = value.strip()
            if text:
                item[field] = text[:max_length]
        cleaned.append(item)
    return cleaned


def _clean_approved_content(raw: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    cleaned: dict[str, dict[str, Any]] = {}
    for raw_platform, raw_item in raw.items():
        platform = _clean_platform(raw_platform, "approved_platform_content")
        if not isinstance(raw_item, Mapping):
            raise HTTPException(
                status_code=422,
                detail=f"approved_platform_content.{platform} 必须是对象",
            )
        _reject_unknown_fields(
            raw_item,
            {
                "platform",
                "title",
                "body",
                "publish_text",
                "first_comment",
                "tags",
                "content_hash",
            },
            f"approved_platform_content.{platform}",
        )
        raw_title = raw_item.get("title")
        raw_body = raw_item.get("body")
        raw_publish_text = raw_item.get("publish_text")
        raw_first_comment = raw_item.get("first_comment")
        raw_tags = raw_item.get("tags")
        raw_content_hash = raw_item.get("content_hash")
        if (
            raw_item.get("platform") != platform
            or not isinstance(raw_title, str)
            or not isinstance(raw_body, str)
            or not isinstance(raw_publish_text, str)
            or not isinstance(raw_first_comment, str)
            or not isinstance(raw_tags, list)
            or any(not isinstance(tag, str) for tag in raw_tags)
        ):
            raise HTTPException(
                status_code=422,
                detail=f"approved_platform_content.{platform} 缺少批准标题或正文或平台字段",
            )
        if not isinstance(raw_content_hash, str):
            raise HTTPException(
                status_code=422,
                detail=f"approved_platform_content.{platform}.content_hash 必须是 SHA-256",
            )
        title = raw_title.strip()
        body = raw_body
        content_hash = raw_content_hash.strip().lower()
        if not title or not body:
            raise HTTPException(
                status_code=422,
                detail=f"approved_platform_content.{platform} 缺少批准标题或正文",
            )
        if (
            len(title) > 200
            or len(body) > 50_000
            or len(raw_publish_text) > 50_000
            or len(raw_first_comment) > 10_000
            or len(raw_tags) > 50
            or any(len(tag) > 100 for tag in raw_tags)
        ):
            raise HTTPException(
                status_code=422,
                detail=f"approved_platform_content.{platform} 内容过长",
            )
        if len(content_hash) != 64 or any(ch not in "0123456789abcdef" for ch in content_hash):
            raise HTTPException(
                status_code=422,
                detail=f"approved_platform_content.{platform}.content_hash 必须是 SHA-256",
            )
        canonical_content = {
            "platform": platform,
            "title": raw_title,
            "body": raw_body,
            "publish_text": raw_publish_text,
            "first_comment": raw_first_comment,
            "tags": raw_tags,
        }
        expected_hash = _canonical_hash(canonical_content)
        if not hmac.compare_digest(content_hash, expected_hash):
            raise HTTPException(
                status_code=422,
                detail=f"approved_platform_content.{platform}.content_hash 与内容不匹配",
            )
        cleaned[platform] = {
            "title": title,
            "body": body,
            "content_hash": content_hash,
            "body_length": len(body),
        }
    return cleaned


def _latest_flat_metrics(
    rows: Any,
    *,
    fallback_timestamp: str,
    task_id: str,
) -> dict[str, dict[str, Any]]:
    if rows is None:
        return {}
    if not isinstance(rows, list):
        raise HTTPException(status_code=422, detail="platform_metrics.metrics 必须是数组")
    latest: dict[str, dict[str, Any]] = {}
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise HTTPException(status_code=422, detail=f"platform_metrics.metrics[{index}] 必须是对象")
        _reject_unknown_fields(
            row,
            METRIC_FIELDS | METRIC_CONTEXT_FIELDS,
            f"platform_metrics.metrics[{index}]",
        )
        _validate_task_id(
            row.get("task_id"),
            task_id,
            f"platform_metrics.metrics[{index}]",
            required=True,
        )
        platform = _clean_platform(row.get("platform"), f"platform_metrics.metrics[{index}]")
        _clean_work_url(
            row.get("url") or row.get("work_url"),
            f"platform_metrics.metrics[{index}]",
            platform,
        )
        captured_at = str(
            row.get("captured_at")
            or row.get("recorded_at")
            or fallback_timestamp
            or row.get("publish_date")
            or ""
        ).strip()
        candidate = dict(row)
        candidate["_captured_at"] = captured_at
        previous = latest.get(platform)
        if previous is None or captured_at >= str(previous.get("_captured_at") or ""):
            latest[platform] = candidate
    return latest


def build_content_import_plan(
    *,
    contract_version: str,
    task_id: str,
    generated_at: str,
    content_hash: str,
    content_sources: list[dict[str, Any]],
    approved_platform_content: Mapping[str, Any],
    platform_metrics: Mapping[str, Any],
    first_comment_package: Mapping[str, Any] | None = None,
    data_records: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Normalize a content-workbench export into GEO publication and metric records."""
    if contract_version != "content-geo.v1":
        raise HTTPException(status_code=422, detail="Unsupported content-workbench export contract")
    try:
        datetime.fromisoformat(generated_at.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=422, detail="generated_at 必须是 ISO 日期时间") from None

    _reject_sensitive_unknown(content_sources, "content_sources")
    _reject_sensitive_unknown(approved_platform_content, "approved_platform_content")
    _reject_sensitive_unknown(platform_metrics, "platform_metrics")
    _reject_sensitive_unknown(first_comment_package or {}, "first_comment_package")
    _reject_sensitive_unknown(data_records or [], "data_records")

    clean_content_hash = content_hash.strip().lower()
    clean_sources = _clean_content_sources(content_sources)
    approved_content = _clean_approved_content(approved_platform_content)
    expected_content_hash = _canonical_hash(
        {
            "content_sources": content_sources,
            "approved_platform_content": approved_platform_content,
        }
    )
    if not hmac.compare_digest(clean_content_hash, expected_content_hash):
        raise HTTPException(status_code=422, detail="content_hash 与批准内容不匹配")
    metrics_content = _artifact_content(platform_metrics, "platform_metrics")
    comment_content = _artifact_content(first_comment_package, "first_comment_package")
    _validate_task_id(metrics_content.get("task_id"), task_id, "platform_metrics", required=True)
    _validate_task_id(
        comment_content.get("task_id"),
        task_id,
        "first_comment_package",
        required=True,
    )

    encoded_size = len(
        json.dumps(
            {
                "platform_metrics": metrics_content,
                "first_comment_package": comment_content,
                "data_records": data_records or [],
                "approved_platform_content": approved_content,
                "content_sources": clean_sources,
            },
            ensure_ascii=False,
        ).encode("utf-8")
    )
    if encoded_size > 1_000_000:
        raise HTTPException(status_code=422, detail="桥接数据超过 1 MB")
    try:
        payload_hash = _canonical_hash(
            {
                "contract_version": contract_version,
                "task_id": task_id,
                "generated_at": generated_at,
                "content_hash": clean_content_hash,
                "content_sources": content_sources,
                "approved_platform_content": approved_platform_content,
                "platform_metrics": platform_metrics,
                "first_comment_package": first_comment_package or {},
                "data_records": data_records or [],
            }
        )
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="桥接数据包含不可签名的值") from None

    raw_platforms = metrics_content.get("platforms") or {}
    if not isinstance(raw_platforms, Mapping):
        raise HTTPException(status_code=422, detail="platform_metrics.platforms 必须是对象")
    platform_works = metrics_content.get("platform_works") or {}
    if not isinstance(platform_works, Mapping):
        raise HTTPException(status_code=422, detail="platform_metrics.platform_works 必须是对象")
    target_platforms = metrics_content.get("target_platforms") or []
    if not isinstance(target_platforms, list):
        raise HTTPException(status_code=422, detail="platform_metrics.target_platforms 必须是数组")
    if not raw_platforms and not platform_works and not target_platforms:
        raise HTTPException(
            status_code=422,
            detail="platform_metrics 缺少 platforms/platform_works/target_platforms",
        )
    raw_comments = comment_content.get("comments") or {}
    if not isinstance(raw_comments, Mapping):
        raise HTTPException(status_code=422, detail="first_comment_package.comments 必须是对象")

    latest_records = _latest_data_records(task_id, list(data_records or []))
    metrics_timestamp = str(metrics_content.get("timestamp") or "").strip()
    flat_metrics = _latest_flat_metrics(
        metrics_content.get("metrics"),
        fallback_timestamp=metrics_timestamp,
        task_id=task_id,
    )
    title = str(metrics_content.get("title") or "企业营销创作任务").strip()[:200]
    metrics_type = str(metrics_content.get("metrics_type") or "platform_metrics").strip()[:120]
    publications: list[dict[str, Any]] = []
    metrics: list[dict[str, Any]] = []
    warnings: list[str] = []

    platform_names = (
        set(raw_platforms)
        | set(platform_works)
        | set(raw_comments)
        | set(latest_records)
        | set(flat_metrics)
        | {str(item) for item in target_platforms}
        | set(approved_content)
    )
    for raw_platform in sorted(platform_names):
        platform = _clean_platform(raw_platform, "platform_metrics")
        metric_item = raw_platforms.get(raw_platform) or {}
        work_item = platform_works.get(raw_platform) or {}
        comment_item = raw_comments.get(raw_platform) or {}
        data_record = latest_records.get(platform) or {}
        flat_metric = flat_metrics.get(platform) or {}
        if not isinstance(metric_item, Mapping):
            raise HTTPException(status_code=422, detail=f"platform_metrics.platforms.{platform} 必须是对象")
        _reject_unknown_fields(
            metric_item,
            METRIC_FIELDS | METRIC_CONTEXT_FIELDS,
            f"platform_metrics.platforms.{platform}",
        )
        _validate_task_id(
            metric_item.get("task_id"),
            task_id,
            f"platform_metrics.platforms.{platform}",
        )
        if not isinstance(work_item, Mapping):
            raise HTTPException(status_code=422, detail=f"platform_metrics.platform_works.{platform} 必须是对象")
        _reject_unknown_fields(
            work_item,
            {"task_id", "platform", "title", "work_url", "work_id", "comment_keyword", "primary_keyword", "search_keywords"},
            f"platform_metrics.platform_works.{platform}",
        )
        _validate_task_id(
            work_item.get("task_id"),
            task_id,
            f"platform_metrics.platform_works.{platform}",
        )
        if not isinstance(comment_item, Mapping):
            raise HTTPException(status_code=422, detail=f"first_comment_package.comments.{platform} 必须是对象")
        _reject_unknown_fields(
            comment_item,
            COMMENT_FIELDS,
            f"first_comment_package.comments.{platform}",
        )
        _validate_task_id(
            comment_item.get("task_id"),
            task_id,
            f"first_comment_package.comments.{platform}",
        )

        data_meta = data_record.get("meta") if isinstance(data_record.get("meta"), Mapping) else {}
        data_metrics = data_record.get("metrics") if isinstance(data_record.get("metrics"), Mapping) else {}
        work_item_url = _clean_work_url(
            work_item.get("work_url"),
            f"platform_metrics.platform_works.{platform}",
            platform,
        )
        metric_url = _clean_work_url(
            metric_item.get("work_url") or metric_item.get("url"),
            f"platform_metrics.platforms.{platform}",
            platform,
        )
        comment_url = _clean_work_url(
            comment_item.get("work_url"),
            f"first_comment_package.comments.{platform}",
            platform,
        )
        data_url = _clean_work_url(
            data_meta.get("url"),
            f"data_records.{platform}.meta",
            platform,
        )
        flat_url = _clean_work_url(
            flat_metric.get("url") or flat_metric.get("work_url"),
            f"platform_metrics.metrics.{platform}",
            platform,
        )
        work_url = work_item_url or metric_url or comment_url or data_url or flat_url

        approved_item = approved_content.get(platform) or {}
        record_title = str(
            approved_item.get("title")
            or data_meta.get("title")
            or flat_metric.get("title")
            or work_item.get("title")
            or title
        ).strip()[:200] or title
        captured_at = str(
            data_record.get("_captured_at")
            or flat_metric.get("_captured_at")
            or metrics_timestamp
        ).strip()
        measured_at = (
            captured_at[:10]
            if len(captured_at) >= 10
            else generated_at[:10]
        )
        raw_metrics = _clean_metric_fields(
            metric_item,
            f"platform_metrics.platforms.{platform}",
            allowed_context=METRIC_CONTEXT_FIELDS,
        )
        raw_metrics.update(
            _clean_metric_fields(
                flat_metric,
                f"platform_metrics.metrics.{platform}",
                allowed_context=METRIC_CONTEXT_FIELDS | {"_captured_at"},
            )
        )
        raw_metrics.update(
            _clean_metric_fields(
                data_metrics,
                f"data_records.{platform}.metrics",
            )
        )
        value = _metric_value(raw_metrics)
        snapshot_identity = captured_at or metrics_type or "current"
        metric_content_hash = _canonical_hash(
            {
                "platform": platform,
                "captured_at": captured_at,
                "source_url": work_url,
                "metric_type": "platform_views",
                "raw_metrics": raw_metrics,
            }
        )

        if work_url:
            pub_entry = {
                "platform": platform,
                "title": record_title,
                "published_url": work_url,
                "published_at": captured_at if "T" in captured_at else "",
                "url_status": "confirmed",
                "approved_content_hash": str(approved_item.get("content_hash") or ""),
                "source_key": f"content-workbench:{task_id}:publish:{platform}:{work_url}",
            }
            if str(work_item.get("primary_keyword") or "").strip():
                pub_entry["primary_keyword"] = str(work_item["primary_keyword"]).strip()
            if isinstance(work_item.get("search_keywords"), list):
                pub_entry["search_keywords"] = [str(x).strip() for x in work_item["search_keywords"] if str(x).strip()]
            publications.append(pub_entry)
        else:
            warnings.append(f"{PLATFORM_LABELS[platform]} 缺少真实作品 URL，暂不创建发布记录")

        metrics.append(
            {
                "platform": platform,
                "title": record_title,
                "metric_type": "platform_views",
                "metric_value": value,
                "measured_at": measured_at,
                "captured_at": captured_at,
                "source_url": work_url,
                "url_status": "confirmed" if work_url else "missing",
                "raw_metrics": raw_metrics,
                "approved_content_hash": str(approved_item.get("content_hash") or ""),
                "source_key": f"content-workbench:{task_id}:metric:{platform}:{snapshot_identity}:{metric_content_hash}",
            }
        )

    return {
        "contract_version": contract_version,
        "task_id": task_id,
        "generated_at": generated_at,
        "content_hash": clean_content_hash,
        "payload_hash": payload_hash,
        "content_sources": clean_sources,
        "approved_platform_content": {
            platform: {
                "title": item["title"],
                "content_hash": item["content_hash"],
                "body_length": item["body_length"],
            }
            for platform, item in approved_content.items()
        },
        "source_system": SOURCE_SYSTEM,
        "publication_count": len(publications),
        "metric_count": len(metrics),
        "publications": publications,
        "metrics": metrics,
        "warnings": warnings,
    }


def _existing_record_id(connection: Any, project_id: int, source_key: str) -> int | None:
    row = connection.execute(
        """
        SELECT id FROM workspace_records
        WHERE project_id = ? AND json_extract(metadata, '$.source_key') = ?
        ORDER BY id DESC LIMIT 1
        """,
        (project_id, source_key),
    ).fetchone()
    return None if row is None else int(row["id"])


def _insert_bridge_record(
    connection: Any,
    *,
    project_id: int,
    kind: str,
    title: str,
    status_value: str,
    metadata: Mapping[str, Any],
    relations: list[int],
    execution_mode: str,
) -> dict[str, Any]:
    cursor = connection.execute(
        """
        INSERT INTO workspace_records (
            project_id, kind, title, body, status, metadata, relations,
            version, execution_mode, created_at
        ) VALUES (?, ?, ?, '', ?, ?, ?, 1, ?, ?)
        """,
        (
            project_id,
            kind,
            title.strip(),
            status_value,
            json.dumps(dict(metadata), ensure_ascii=False),
            json.dumps(relations, ensure_ascii=False),
            execution_mode,
            utc_now(),
        ),
    )
    row = connection.execute(
        """
        SELECT id, project_id, kind, title, body, status, metadata, relations,
               version, execution_mode, created_at
        FROM workspace_records WHERE id = ?
        """,
        (cursor.lastrowid,),
    ).fetchone()
    return serialize_record(row)


def import_content_plan(
    database_file: Path,
    *,
    project_id: int,
    plan: Mapping[str, Any],
) -> dict[str, Any]:
    """幂等写入桥接计划，并只排队收录检查；不执行模型或浏览器。"""
    project = get_project(database_file, project_id)
    task_id = str(plan.get("task_id") or "").strip()
    contract_version = str(plan.get("contract_version") or "")
    generated_at = str(plan.get("generated_at") or "")
    content_hash = str(plan.get("content_hash") or "")
    content_sources = list(plan.get("content_sources") or [])
    created: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    publication_specs: list[dict[str, Any]] = []
    metric_specs: list[dict[str, Any]] = []

    for item in plan.get("publications") or []:
        source_key = str(item["source_key"])
        metadata = {
            "channel": str(item["platform"]),
            "receipt_status": "published",
            "published_url": str(item["published_url"]),
            "source_system": SOURCE_SYSTEM,
            "source_task_id": task_id,
            "source_key": source_key,
            "source_contract_version": contract_version,
            "source_generated_at": generated_at,
            "content_hash": content_hash,
            "content_sources": content_sources,
            "approved_content_hash": str(item.get("approved_content_hash") or ""),
            "url_status": str(item.get("url_status") or "confirmed"),
        }
        if item.get("published_at"):
            metadata["published_at"] = str(item["published_at"])
        if item.get("primary_keyword"):
            metadata["primary_keyword"] = str(item["primary_keyword"]).strip()
        if item.get("search_keywords"):
            metadata["search_keywords"] = list(item["search_keywords"])
        metadata = validate_record_metadata(project, "publish", metadata, "")
        publication_specs.append(
            {
                "platform": str(item["platform"]),
                "source_key": source_key,
                "title": f"{PLATFORM_LABELS[str(item['platform'])]}｜{item['title']}"[:200],
                "metadata": metadata,
            }
        )

    for item in plan.get("metrics") or []:
        source_key = str(item["source_key"])
        metadata = {
            "platform": str(item["platform"]),
            "metric_type": str(item["metric_type"]),
            "metric_value": item["metric_value"],
            "measured_at": str(item["measured_at"]),
            "source_system": SOURCE_SYSTEM,
            "source_task_id": task_id,
            "source_key": source_key,
            "captured_at": str(item.get("captured_at") or ""),
            "raw_metrics": dict(item.get("raw_metrics") or {}),
            "source_contract_version": contract_version,
            "source_generated_at": generated_at,
            "content_hash": content_hash,
            "content_sources": content_sources,
            "approved_content_hash": str(item.get("approved_content_hash") or ""),
            "url_status": str(item.get("url_status") or "missing"),
        }
        if item.get("source_url"):
            metadata["source_url"] = str(item["source_url"])
        metadata = validate_record_metadata(project, "metric", metadata, "")
        platform = str(item["platform"])
        metric_specs.append(
            {
                "platform": platform,
                "source_key": source_key,
                "title": f"{PLATFORM_LABELS[platform]}｜{item['title']}｜平台浏览量"[:200],
                "metadata": metadata,
            }
        )

    publication_ids: dict[str, int] = {}
    indexing_check_ids: list[int] = []
    execution_mode = resolve_execution_mode()
    with connect(database_file) as connection:
        connection.execute("BEGIN IMMEDIATE")
        for spec in publication_specs:
            from app.services.publication_indexing import create_indexing_check_for_published_result

            check_result = create_indexing_check_for_published_result(
                database_file,
                project_id=project_id,
                title=str(spec["title"]),
                status="published",
                published_url=str(spec["metadata"]["published_url"]),
                platform=str(spec["platform"]),
                connection=connection,
            )
            if check_result is None:
                continue
            indexing_check_id = check_result["id"]
            indexing_check_ids.append(indexing_check_id)
            publication_metadata = dict(spec["metadata"])
            publication_metadata["indexing_check_id"] = indexing_check_id
            existing_id = _existing_record_id(
                connection,
                project_id,
                str(spec["source_key"]),
            )
            if existing_id is not None:
                existing = connection.execute(
                    "SELECT metadata FROM workspace_records WHERE id = ?",
                    (existing_id,),
                ).fetchone()
                existing_metadata = json.loads(existing["metadata"] or "{}")
                if existing_metadata.get("indexing_check_id") != indexing_check_id:
                    existing_metadata["indexing_check_id"] = indexing_check_id
                    connection.execute(
                        "UPDATE workspace_records SET metadata = ? WHERE id = ?",
                        (json.dumps(existing_metadata, ensure_ascii=False), existing_id),
                    )
                publication_ids[str(spec["platform"])] = existing_id
                skipped.append(
                    {"source_key": spec["source_key"], "record_id": existing_id}
                )
                continue
            record = _insert_bridge_record(
                connection,
                project_id=project_id,
                kind="publish",
                title=str(spec["title"]),
                status_value="published",
                metadata=publication_metadata,
                relations=[],
                execution_mode=execution_mode,
            )
            publication_ids[str(spec["platform"])] = int(record["id"])
            created.append(record)

        for spec in metric_specs:
            existing_id = _existing_record_id(
                connection,
                project_id,
                str(spec["source_key"]),
            )
            if existing_id is not None:
                skipped.append(
                    {"source_key": spec["source_key"], "record_id": existing_id}
                )
                continue
            platform = str(spec["platform"])
            relations = [publication_ids[platform]] if platform in publication_ids else []
            record = _insert_bridge_record(
                connection,
                project_id=project_id,
                kind="metric",
                title=str(spec["title"]),
                status_value="ready",
                metadata=spec["metadata"],
                relations=relations,
                execution_mode=execution_mode,
            )
            created.append(record)

    auto_retest_plan_ids: list[int] = []
    new_publish_records = [record for record in created if record.get("kind") == "publish"]
    if new_publish_records:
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
            for publish_record in new_publish_records:
                publish_record_id = int(publish_record["id"])
                # 绑定到作品对应的选题后计划落库即 ready，Worker 的到期扫描
                # （只看 status='ready'）才能真的看到它；推不出唯一选题时退回
                # draft 占位计划交人工绑定。绑定不越过人工门禁：auto_dispatch
                # 仍为 False，到期只产出 unsealed 任务，仍需人工批准。
                question_id = resolve_publish_question_id(database_file, publish_record_id)
                try:
                    plan_result = create_retest_plans(
                        database_file,
                        publish_record_id=publish_record_id,
                        model_names=model_names,
                        question_id=question_id,
                        account_ids=account_ids if question_id is not None else None,
                    )
                except Exception:
                    if question_id is None:
                        continue
                    try:
                        plan_result = create_retest_plans(
                            database_file,
                            publish_record_id=publish_record_id,
                            model_names=model_names,
                        )
                    except Exception:
                        continue
                auto_retest_plan_ids.extend(
                    int(p["id"]) for p in plan_result.get("created_plans", [])
                )

    return {
        "task_id": task_id,
        "source_system": SOURCE_SYSTEM,
        "created_count": len(created),
        "skipped_existing_count": len(skipped),
        "created": created,
        "skipped_existing": skipped,
        "indexing_check_ids": sorted(set(indexing_check_ids)),
        "auto_retest_plan_ids": auto_retest_plan_ids,
        "warnings": list(plan.get("warnings") or []),
    }


__all__ = [
    "attach_preview_receipt",
    "build_content_import_plan",
    "import_content_plan",
    "verify_bridge_access",
    "verify_preview_receipt",
]
