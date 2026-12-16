from __future__ import annotations

from typing import Any, Callable, Mapping

from tax_agents.work_identity import (
    canonical_platform,
    content_type_for_work,
    extract_work_id,
    normalize_public_work_url,
)


def topic_label_from_brief(topic_brief: Mapping[str, Any] | None, fallback: str = "") -> str:
    content = topic_brief if isinstance(topic_brief, Mapping) else {}
    if isinstance(content.get("content"), Mapping):
        content = content["content"]
    for key in ("selected_topic", "chosen_topic", "topic", "title"):
        value = content.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    for group in (
        "long_form_candidates",
        "longform_topic_candidates",
        "micro_headline_candidates",
        "microheadline_topic_candidates",
        "microblog_candidates",
        "weituotiao_candidates",
    ):
        candidates = content.get(group)
        if not isinstance(candidates, list):
            continue
        for item in candidates:
            if not isinstance(item, Mapping):
                continue
            if item.get("selected") or item.get("chosen"):
                label = item.get("topic") or item.get("title")
                if isinstance(label, str) and label.strip():
                    return label.strip()
        if candidates and isinstance(candidates[0], Mapping):
            label = candidates[0].get("topic") or candidates[0].get("title")
            if isinstance(label, str) and label.strip():
                return label.strip()
    return str(fallback or "").strip()


def topic_label_from_approved_topic(
    approved_topic: Mapping[str, Any] | None,
    *,
    raw_platform: str,
    fallback: str = "",
) -> str:
    """从完整创作子任务的已批准双选题中选择当前平台对应的主题。"""

    content = approved_topic if isinstance(approved_topic, Mapping) else {}
    if isinstance(content.get("content"), Mapping):
        content = content["content"]
    selected_topics = content.get("selected_topics")
    slot = (
        "micro_headline"
        if str(raw_platform).strip().lower() in {"toutiao_micro", "weituotiao"}
        else "long_form"
    )
    if isinstance(selected_topics, Mapping):
        selection = selected_topics.get(slot)
        if isinstance(selection, Mapping):
            candidate = selection.get("selected_topic")
            if isinstance(candidate, Mapping):
                for key in ("topic", "title"):
                    value = candidate.get(key)
                    if isinstance(value, str) and value.strip():
                        return value.strip()
            for key in ("topic", "title"):
                value = selection.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()

    primary = content.get("selected_topic")
    if isinstance(primary, Mapping):
        for key in ("topic", "title"):
            value = primary.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    if isinstance(primary, str) and primary.strip():
        return primary.strip()
    return topic_label_from_brief(content, fallback=fallback)


def build_topic_entry_records(
    *,
    topic: str,
    published_works: Mapping[str, Any],
    titles: Mapping[str, str] | None = None,
    topics: Mapping[str, str] | None = None,
    task_id: str = "",
    publish_date: str = "",
) -> list[dict[str, Any]]:
    titles = titles or {}
    topics = topics or {}
    records = []
    for raw_platform, info in (published_works or {}).items():
        if not isinstance(info, Mapping):
            continue
        platform = canonical_platform(raw_platform)
        url = normalize_public_work_url(platform, info.get("work_url") or info.get("url"))
        if not url:
            continue
        work_id = str(info.get("work_id") or "").strip() or extract_work_id(platform, url)
        record_topic = str(
            topics.get(raw_platform) or topics.get(platform) or topic or ""
        ).strip()
        title = str(
            titles.get(raw_platform)
            or titles.get(platform)
            or info.get("title")
            or record_topic
            or "未命名选题"
        ).strip()
        observed_publish_date = str(
            info.get("publish_date") or publish_date or ""
        ).strip()
        meta = {
            "platform": platform,
            "title": title,
            "topic": record_topic,
            "content_type": content_type_for_work(raw_platform, url),
            "url": url,
            "work_url": url,
            "work_id": work_id,
            "task_id": task_id,
        }
        if observed_publish_date:
            meta["publish_date"] = observed_publish_date
        records.append(
            {
                "meta": meta,
                "metrics": {},
            }
        )
    return records


def persist_topic_entry(store: Any, record: dict[str, Any]) -> dict[str, Any]:
    """以弱写入语义保存发布回传，不复用人工录入的推断时间和来源。"""
    try:
        if not (record.get("meta") or {}).get("title"):
            return {"success": False, "error": "标题不能为空"}
        content_id = store.save_content(record, merge_mode="supplemental")
        publish_date = str((record.get("meta") or {}).get("publish_date") or "").strip()
        if publish_date:
            store.append_to_daily(record, date=publish_date)
            return {
                "success": True,
                "content_id": content_id,
                "daily_synced": True,
            }
        return {
            "success": True,
            "content_id": content_id,
            "daily_synced": False,
            "warning": "publish_date_unknown",
        }
    except Exception as exc:
        return {
            "success": False,
            "error": str(exc),
            "error_code": getattr(exc, "code", type(exc).__name__),
        }


def write_topic_entries(
    records: list[dict[str, Any]],
    execute_entry: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    results = []
    for record in records:
        results.append(execute_entry(record))
    return {
        "ok": all(item.get("success") is True for item in results) if results else False,
        "count": len(results),
        "results": results,
    }
