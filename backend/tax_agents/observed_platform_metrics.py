"""把数据仓库的真实互动指标合并进 `platform_metrics`。

背景（2026-09-19 实测）：`platform_metrics` 一直是 `first_comment_publish_gate` 自动注入的
**全 0 T0 基线**（`ControlService._build_t0_platform_metrics`），而真实阅读/点赞/评论数只落在
本机数据仓库里，云端读不到 ⇒ `data_review` 复盘永远看不到数据。

这里只做纯粹的对齐与合并，不做 IO：
- 优先按 `work_url` 归一化后精确匹配，其次按 `work_id`，**都不做标题模糊匹配**
  （标题在各平台被改写过，模糊匹配会把 A 的数据记到 B 上）；
- 匹配到的平台写真实指标并标 `observation="observed"`；
- 没匹配到的平台**保留 T0 基线原样**并标 `observation="unavailable"`，绝不编造；
- 一条都没匹配上就原样返回基线（`metrics_type` 不变），避免把「没采到」伪装成「已观测」。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import math
from typing import Any
from urllib.parse import parse_qs, urlsplit

from tax_agents.work_identity import (
    canonical_platform, derive_public_work_url, extract_work_id, normalize_public_work_url,
)
from tax_agents.content_performance import OBSERVED_METRIC_FIELDS, normalize_observed_metrics

OBSERVED_METRICS_TYPE = "observed_from_warehouse"
_TZ = timezone(timedelta(hours=8))


def normalize_work_url(value: Any) -> str:
    """只做安全的形态归一：去空白、去末尾斜杠、头条 `/article/` 与 `/item/` 同一篇。"""
    text = str(value or "").strip()
    if not text:
        return ""
    text = text.split("#", 1)[0]
    text = text.rstrip("/")
    text = text.replace("://m.", "://www.")
    if "toutiao.com" in text:
        text = text.replace("/article/", "/item/")
    return text.lower()


def _row_metrics(row: Mapping[str, Any]) -> dict[str, Any]:
    metrics = row.get("metrics") if isinstance(row.get("metrics"), Mapping) else {}
    return normalize_observed_metrics(metrics)


def _time(value):
    if not isinstance(value, str) or not ("T" in value or " " in value):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return (parsed.replace(tzinfo=_TZ) if parsed.tzinfo is None else parsed).astimezone(_TZ)
    except ValueError:
        return None


def _age(value):
    return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None


def _flags(value):
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _identity(platform, work_id, work_url):
    """Canonical platform plus precise public identity, never title or bare ID."""
    platform = canonical_platform(platform)
    if not platform or (work_id not in (None, "") and not isinstance(work_id, str)):
        return None
    stated = str(work_id or "").strip()
    url = normalize_public_work_url(platform, work_url) if work_url else ""
    if work_url and not url:
        return None
    from_url = extract_work_id(platform, url) if url else ""
    if platform == "wechat":
        # /s is shared by many WeChat articles; it is never a work ID.
        query = parse_qs(urlsplit(url).query) if url else {}
        if url and urlsplit(url).path == "/s":
            if not all(query.get(k) for k in ("__biz", "mid", "idx", "sn")):
                return None
            return (platform, "url:" + url), url, stated
    if stated and from_url and stated != from_url:
        return None
    resolved = from_url or stated
    if not url and resolved:
        url = derive_public_work_url(platform, {"work_id": resolved})
        if not url or extract_work_id(platform, url) != resolved:
            return None
    if not resolved or not url:
        return None
    return (platform, "id:" + resolved), url, resolved


def _snapshots(row):
    history = row.get("snapshots")
    if isinstance(history, list) and history:
        candidates = history
    else:
        candidates = [{"captured_at": row.get("recorded_at"), "metrics": row.get("metrics"),
                       "age_hours": row.get("hours_after_publish"), "publish_time": row.get("publish_time"),
                       "quality_flags": row.get("quality_flags")}]
    result = []
    for sample in candidates:
        if not isinstance(sample, Mapping):
            continue
        captured = _time(sample.get("captured_at"))
        if captured is None:
            continue
        published = _time(sample.get("publish_time"))
        result.append({"captured_at": captured.isoformat(),
                       "metrics": normalize_observed_metrics(sample.get("metrics") or {}),
                       "age_hours": _age(sample.get("age_hours")),
                       "publish_time": published.isoformat() if published is not None else "",
                       "quality_flags": _flags(sample.get("quality_flags"))})
    return result


def _combine(rows):
    """Keep every real point, resolve same-instant counter conflicts as None."""
    by_time = defaultdict(list)
    for row in rows:
        for sample in _snapshots(row):
            by_time[_time(sample["captured_at"])].append(sample)
    snapshots = []
    for captured, batch in sorted(by_time.items()):
        values, flags = {}, {flag for item in batch for flag in item["quality_flags"]}
        for field in OBSERVED_METRIC_FIELDS:
            known = {item["metrics"][field] for item in batch if item["metrics"][field] is not None}
            values[field] = next(iter(known)) if len(known) == 1 else None
            if len(known) > 1:
                flags.add(f"conflicting_{field}_capture")
                if field == "reads":
                    flags.add("conflicting_capture")
            if f"conflicting_{field}_capture" in flags or (field == "reads" and "conflicting_capture" in flags):
                values[field] = None
        publications = {item["publish_time"] for item in batch if item["publish_time"]}
        ages = {item["age_hours"] for item in batch if item["age_hours"] is not None}
        if len(publications) > 1:
            flags.add("publication_time_conflict")
        snapshots.append({"captured_at": captured.isoformat(), "metrics": values,
                          "age_hours": next(iter(ages)) if len(ages) == 1 else None,
                          "publish_time": next(iter(publications)) if len(publications) == 1 else "",
                          "quality_flags": sorted(flags)})
    if not snapshots:
        return None
    latest = snapshots[-1]
    newest_rows = [r for r in rows if _time(r.get("recorded_at")) == _time(latest["captured_at"])]
    source = newest_rows[0] if newest_rows else rows[-1]
    flags = sorted({flag for sample in snapshots for flag in sample["quality_flags"]}
                   | {flag for row in newest_rows for flag in _flags(row.get("quality_flags"))})
    increment = source.get("reads_increment")
    increment = _age(increment)
    interval = source.get("latest_interval")
    interval_fields = ("platform", "work_id", "url", "identity", "content_type", "start", "end",
                       "elapsed_hours", "reads_increment", "raw_reads_delta", "quality_flags")
    interval = ({key: deepcopy(interval[key]) for key in interval_fields if key in interval}
                if isinstance(interval, Mapping) else None)
    previous = snapshots[-2] if len(snapshots) > 1 else None
    before = previous["metrics"]["reads"] if previous else None
    after = latest["metrics"]["reads"]
    delta = after - before if before is not None and after is not None else None
    pair_flags = set(latest["quality_flags"] + (previous["quality_flags"] if previous else []))
    invalid_pair = pair_flags & {"conflicting_capture", "content_type_conflict", "publication_time_conflict"}
    if increment is None or delta is None or delta < 0 or increment != delta or invalid_pair:
        increment, interval = None, None
    elif interval is not None:
        start, end = _time(interval.get("start")), _time(interval.get("end"))
        elapsed = (_time(latest["captured_at"]) - _time(previous["captured_at"])).total_seconds() / 3600
        if (start != _time(previous["captured_at"]) or end != _time(latest["captured_at"])
                or interval.get("reads_increment") != increment
                or ("raw_reads_delta" in interval and interval["raw_reads_delta"] != delta)
                or ("elapsed_hours" in interval and
                    (_age(interval["elapsed_hours"]) is None or
                     not math.isclose(interval["elapsed_hours"], elapsed)))):
            increment, interval = None, None
    first_time, last_time = _time(snapshots[0]["captured_at"]), _time(latest["captured_at"])
    result = {"recorded_at": latest["captured_at"], "metrics": deepcopy(latest["metrics"]),
              "hours_after_publish": latest["age_hours"], "publish_time": latest["publish_time"],
              "snapshots": snapshots, "reads_increment": increment, "latest_interval": interval,
              "quality_flags": flags, "observation_window": {
                  "start": first_time.isoformat(), "end": last_time.isoformat(),
                  "elapsed_hours": (last_time - first_time).total_seconds() / 3600,
                  "observation_count": len(snapshots),
                  "kind": "multiple_snapshots" if len(snapshots) > 1 else "single_snapshot"}}
    for name in ("platform", "work_id", "work_url", "content_type"):
        if isinstance(source.get(name), str):
            result[name] = source[name]
    if type(source.get("comments_stored")) is int and source["comments_stored"] >= 0:
        result["comments_stored"] = source["comments_stored"]
    return result


def index_rows(rows: Sequence[Mapping[str, Any]]) -> tuple[dict, dict]:
    """Index by canonical platform and exact work; compare real datetime instants."""
    grouped = defaultdict(list)
    for row in rows or []:
        if not isinstance(row, Mapping):
            continue
        identity = _identity(row.get("platform"), row.get("work_id"), row.get("work_url"))
        if identity is not None and _time(row.get("recorded_at")) is not None:
            grouped[identity[0]].append(row)
    by_url, by_id = {}, {}
    for key, candidates in grouped.items():
        row = _combine(candidates)
        if row is None:
            continue
        identity = _identity(candidates[0].get("platform"), candidates[0].get("work_id"), candidates[0].get("work_url"))
        row.update(platform=key[0], work_url=identity[1], work_id=identity[2])
        by_url[(key[0], normalize_work_url(identity[1]))] = row
        by_id[key] = row
    return by_url, by_id


def merge_observed_metrics(
    baseline: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    *,
    work_identities: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """返回合并后的 platform_metrics；输入不被修改。

    `work_identities` 可选，形如 `{platform: {"work_url": ..., "work_id": ...}}`，
    用于补齐基线里没写 `work_url` 的平台（例如只收割到 work_id 的作品）。
    """
    if not isinstance(baseline, Mapping):
        raise ValueError("baseline 必须是对象")
    merged = deepcopy(dict(baseline))
    platforms_in = baseline.get("platforms")
    if not isinstance(platforms_in, Mapping):
        return merged

    by_url, by_id = index_rows(rows)
    identities = work_identities if isinstance(work_identities, Mapping) else {}

    platforms_out: dict[str, Any] = {}
    observed: list[str] = []
    unavailable: list[str] = []
    for platform, entry in platforms_in.items():
        item = deepcopy(dict(entry)) if isinstance(entry, Mapping) else {}
        identity = identities.get(platform) if isinstance(identities.get(platform), Mapping) else {}
        existing = _identity(platform, item.get("work_id"), item.get("work_url"))
        confirmed = _identity(platform, identity.get("work_id"), identity.get("work_url"))
        existing_supplied = bool(item.get("work_id") or item.get("work_url"))
        confirmed_supplied = bool(identity.get("work_id") or identity.get("work_url"))
        identity_conflict = ((existing_supplied and existing is None)
                             or (confirmed_supplied and confirmed is None)
                             or (existing is not None and confirmed is not None and existing[0] != confirmed[0]))
        wanted = None if identity_conflict else existing or confirmed
        row = by_id.get(wanted[0]) if wanted is not None else None
        if row is None:
            item["observation"] = "unavailable"
            unavailable.append(platform)
            platforms_out[platform] = item
            continue
        item.update(_row_metrics(row))
        item["metrics"] = _row_metrics(row)
        for name in ("sample_window", "is_baseline", "views"):
            item.pop(name, None)
        item["status"] = "published_observed"
        item["observation"] = "observed"
        item["observed_at"] = str(row.get("recorded_at") or "")
        item["hours_after_publish"] = row.get("hours_after_publish")
        if "comments_stored" in row:
            item["comments_stored"] = row["comments_stored"]
        for name in ("work_id", "work_url", "publish_time", "content_type", "snapshots",
                     "reads_increment", "latest_interval", "quality_flags", "observation_window"):
            if name in row:
                item[name] = deepcopy(row[name])
        if not item.get("work_url") and row.get("work_url"):
            item["work_url"] = str(row.get("work_url"))
        observed.append(platform)
        platforms_out[platform] = item

    if not observed:
        # 一条都没对上：原样返回基线，不改 metrics_type，也不留半真半假的标记。
        return merged

    merged["platforms"] = platforms_out
    merged["metrics_type"] = OBSERVED_METRICS_TYPE
    summary = dict(merged.get("summary")) if isinstance(merged.get("summary"), Mapping) else {}
    summary.pop("baseline_window", None)
    summary.pop("note", None)
    summary["observed_platforms"] = sorted(observed)
    summary["unobserved_platforms"] = sorted(unavailable)
    summary["observation_source"] = "local_data_warehouse"
    points = {}
    for platform in observed:
        item = platforms_out[platform]
        identity = _identity(platform, item.get("work_id"), item.get("work_url"))
        for sample in item.get("snapshots") or []:
            captured = _time(sample.get("captured_at"))
            if captured is not None:
                points[(*identity[0], captured)] = captured
    times = list(points.values())
    start, end = (min(times), max(times)) if times else (None, None)
    summary["observation_window"] = {
        "start": start.isoformat() if start else "", "end": end.isoformat() if end else "",
        "elapsed_hours": (end - start).total_seconds() / 3600 if times else None,
        "observation_count": len(points), "kind": "observed_samples" if times else "unavailable"}
    merged["summary"] = summary
    return merged
