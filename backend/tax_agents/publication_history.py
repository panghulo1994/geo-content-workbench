from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import re
from typing import Any


MAX_MODEL_RECORDS = 100
TOKEN_PATTERN = re.compile(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9][A-Za-z0-9_-]{1,}")
STOPWORDS = frozenset(
    {
        "企业",
        "公司",
        "老板",
        "财税",
        "税务",
        "选题",
        "内容",
        "文章",
        "问题",
        "如何",
        "哪些",
        "怎么",
        "建议",
        "风险",
        "合规",
        "分析",
        "发布",
        "头条",
    }
)
# 流程自己的词汇，绝不能当查重关键词。这些词既出现在候选的 entry_angle（模型
# 把查重结论写进了选题字段），也出现在每份 `事实核查.md` 的 `## 1. 历史发布查重初判`
# 小标题里，于是候选拿自己的流程话术反向命中一堆无关的过程产物：2026-08-29 任务
# a18ba888 的微头条候选就是这样拿到 5 条 score=1 的假重复，matched_keywords 全是
# 「历史发布查重」。命中用的是子串包含，所以这里也按子串剔除。
PROCESS_META_TOKENS = (
    "历史发布查重",
    "发布查重",
    "查重",
    "已发布记录",
    "同类主题",
    "未发现",
    "经扫描",
    "索引",
    "publication_history",
)
# 模型写进选题字段的流程括注，形如 `[历史发布查重：……]` 或 `【查重：……】`。
PROCESS_ANNOTATION_PATTERN = re.compile(
    r"[\[【][^\[\]【】]*(?:%s)[^\[\]【】]*[\]】]"
    % "|".join(re.escape(token) for token in PROCESS_META_TOKENS)
)
TOPIC_SOURCE_KEYS = {
    "long_form_candidates": (
        "long_form_candidates",
        "long_article_candidates",
        "longform_topic_candidates",
    ),
    "micro_headline_candidates": (
        "micro_headline_candidates",
        "microheadline_topic_candidates",
        "microblog_candidates",
    ),
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _current_artifact(store: Any, task_id: str, artifact_type: str) -> dict | None:
    # Select metadata first: do not load superseded bodies or old archive paths.
    ref = store.get_current_artifact_version_ref(task_id, artifact_type)
    return store.get_artifact(ref["artifact_id"]) if ref is not None else None


def _resolve_scope(
    profile_id: str | None,
    brand: str | None,
    execution_group: str | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Normalize the marketing isolation scope; invalid scope fails closed.

    营销版多画像/多执行组共用一个 StateStore：查重索引必须能被限定在
    profile（品牌随画像档案解析）与 execution_group 范围内，越界作品不得
    进入本范围的查重证据。范围非法时宁可报不可用，也不冒充“无重复”。
    """
    from tax_agents.data_paths import normalize_profile_id
    from tax_agents.execution_groups import ExecutionGroupError, normalize_group_id

    scope: dict[str, Any] = {}
    try:
        if profile_id is not None:
            scope["profile_id"] = normalize_profile_id(profile_id)
        if execution_group is not None:
            scope["execution_group"] = normalize_group_id(execution_group)
    except (ValueError, ExecutionGroupError):
        return None, {"reason": "publication_scope_invalid"}
    if brand is not None:
        wanted_brand = str(brand).strip()
        if not wanted_brand:
            return None, {"reason": "publication_scope_invalid"}
        scope["brand"] = wanted_brand.casefold()
    return scope, None


def _task_in_scope(task: dict, scope: dict[str, Any], brand_cache: dict[str, str]) -> bool:
    if not scope:
        return True
    task_profile = task.get("profile_id")
    if "profile_id" in scope and task_profile != scope["profile_id"]:
        return False
    if "execution_group" in scope:
        from tax_agents.execution_groups import ExecutionGroupError, normalize_group_id

        try:
            task_group = normalize_group_id(task.get("execution_group"))
        except ExecutionGroupError:
            return False
        if task_group != scope["execution_group"]:
            return False
    if "brand" in scope:
        from tax_agents.author_identity import brand_name

        key = str(task_profile)
        if key not in brand_cache:
            brand_cache[key] = brand_name(profile_id=task_profile).casefold()
        if not brand_cache[key] or brand_cache[key] != scope["brand"]:
            return False
    return True


def build_publication_history(
    store: Any | None = None,
    *,
    profile_id: str | None = None,
    brand: str | None = None,
    execution_group: str | None = None,
) -> dict[str, Any]:
    """Index only system-confirmed published works through the authoritative reader.

    The live StateStore is shared by cloud and local startup. Its integrity checks
    and archive resolver remain in charge; no alternate DB or directory is opened.
    Active confirmation wins over the latest immutable published lock, matching
    StateStore's current-artifact contract. Superseded corrections are not proof.

    营销版范围隔离：可选 profile_id / brand / execution_group 关键字把索引限定
    在本营销范围内（品牌经画像档案 brand_name 解析）；不传则索引整个受管库。
    """
    from .work_identity import canonical_platform
    from .review_metrics_projection import resolve_review_identities

    records: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    status = "unavailable"
    scope, scope_error = _resolve_scope(profile_id, brand, execution_group)
    if scope_error is not None:
        errors.append(scope_error)
    elif store is not None:
        try:
            tasks = store.list_task_summaries()
        except Exception:
            errors.append({"reason": "publication_source_unavailable"})
        else:
            status = "ready"
            brand_cache: dict[str, str] = {}
            for task in tasks:
                if not _task_in_scope(task, scope, brand_cache):
                    continue
                task_id = task["task_id"]
                try:
                    confirmation = _current_artifact(store, task_id, "manual_publish_confirmation")
                    content = confirmation.get("content") if confirmation else None
                    if not isinstance(content, dict) or content.get("confirmed") is not True:
                        continue
                    decision_id = content.get("decision_id") or confirmation.get("gate_decision_id")
                    decision = next((item for item in store.list_gate_decisions(task_id)
                                     if item.get("decision_id") == decision_id
                                     and item.get("gate_type") == "manual_publish"
                                     and item.get("decision") == "confirm_manual_action"
                                     and item.get("actor_type") == "user"), None)
                    if decision is None:
                        errors.append({"task_id": task_id, "reason": "publication_evidence_incomplete"})
                        continue
                    identities, invalid = resolve_review_identities(task, content)
                    targets = {platform for platform in task.get("target_platforms") or []
                               if isinstance(platform, str) and platform.strip()}
                    missing = sorted(targets.difference(identities))
                    if invalid or missing or not identities:
                        errors.append({"task_id": task_id, "reason": "published_identity_incomplete",
                                       "missing_platforms": missing})
                    if not identities:
                        continue
                    package = _current_artifact(store, task_id, "approved_delivery_package")
                    package_content = package.get("content") if package else None
                    package_content = package_content if isinstance(package_content, dict) else {}
                    versions = package_content.get("platform_versions", package_content.get("versions", {}))
                    versions = versions if isinstance(versions, dict) else {}
                    for platform, identity in identities.items():
                        version = versions.get(platform)
                        version = version if isinstance(version, dict) else {}
                        title = _clean_text(str(version.get("title") or task.get("title") or ""))
                        original = content["published_works"].get(platform)
                        if not isinstance(original, dict):
                            original = next(
                                (value for key, value in content["published_works"].items()
                                 if canonical_platform(key) == canonical_platform(platform)
                                 and isinstance(value, dict)), {}
                            )
                        records.append({
                            "record_id": f'{confirmation["artifact_id"]}:{platform}',
                            "task_id": task_id,
                            "artifact_id": confirmation["artifact_id"],
                            "content_artifact_id": package["artifact_id"] if package else None,
                            "title": title,
                            "title_source": "approved_delivery_package" if version.get("title") else "task_title",
                            "relative_path": confirmation.get("path") or "",
                            "platform": platform,
                            "work_id": original.get("work_id") or identity["work_id"],
                            "work_url": original.get("work_url") or identity["work_url"],
                            "work_identity": [canonical_platform(platform), identity["work_id"]],
                            "published_at": original.get("published_at"),
                            "modified_at": confirmation["created_at"],
                            "publication_evidence": {
                                "artifact_id": confirmation["artifact_id"],
                                "content_hash": confirmation["content_hash"],
                                "status": confirmation["status"],
                                "confirmed": True,
                                "confirmed_at": confirmation["created_at"],
                                "gate_decision_id": decision_id,
                                "actor": decision["actor"],
                                "evidence": deepcopy(content.get("evidence", [])),
                                "parent_ids": list(confirmation.get("parent_ids") or []),
                            },
                            "search_text": _clean_text(title).casefold(),
                        })
                except Exception:
                    errors.append({"task_id": task_id, "reason": "publication_artifact_unreadable"})
            if errors:
                status = "partial"

    records.sort(key=lambda item: (item["modified_at"], item["record_id"]), reverse=True)
    model_records = [
        {key: value for key, value in record.items() if key != "search_text"}
        for record in records[:MAX_MODEL_RECORDS]
    ]
    model_context = {
        "status": status,
        "checked_at": _now_iso(),
        "roots": ["state_store:manual_publish_confirmation"] if store is not None else [],
        "missing_roots": [] if status == "ready" else ["verified_publication_source"],
        "record_count": len(records),
        "records": model_records,
        "truncated": len(records) > len(model_records),
        "method": "仅匹配系统当前确证已发布且身份可核验的作品标题；不代表全平台历史，草稿、候选和旧未发布工件不计入",
        "coverage": "system_confirmed_publications",
        "source_errors": errors,
    }
    return {**model_context, "scan_errors": len(errors), "records": records,
            "model_context": model_context}


def _candidate_text(candidate: dict[str, Any]) -> str:
    values = [
        candidate.get("title"),
        candidate.get("topic"),
        candidate.get("research_direction"),
        candidate.get("proposed_direction"),
        candidate.get("angle"),
        candidate.get("entry_angle"),
    ]
    joined = " ".join(value for value in values if isinstance(value, str))
    return _clean_text(PROCESS_ANNOTATION_PATTERN.sub(" ", joined))


def _candidate_tokens(candidate: dict[str, Any]) -> list[str]:
    tokens: list[str] = []
    for match in TOKEN_PATTERN.findall(_candidate_text(candidate)):
        token = match.casefold()
        if len(token) < 3 or token in STOPWORDS or token in tokens:
            continue
        if any(meta in token for meta in PROCESS_META_TOKENS):
            continue
        tokens.append(token)
    return tokens


def _check_candidate(candidate: dict[str, Any], history: dict[str, Any]) -> dict[str, Any]:
    if history.get("status") != "ready":
        return {
            "status": "not_checked",
            "reason": "系统已确认发布作品索引不可用或不完整，不能判定无重复",
            "matches": [],
        }
    tokens = _candidate_tokens(candidate)
    if not tokens:
        return {
            "status": "not_checked",
            "reason": "候选缺少可用于查重的标题或角度",
            "matches": [],
        }
    scored: list[dict[str, Any]] = []
    for record in history.get("records", []):
        search_text = record.get("search_text", "")
        matched = [token for token in tokens if token in search_text]
        strong_match = any(len(token) >= 4 for token in matched)
        if len(matched) < 2 and not strong_match:
            continue
        scored.append(
            {
                "record_id": record["record_id"],
                "title": record["title"],
                "relative_path": record["relative_path"],
                "platform": record["platform"],
                **{key: record[key] for key in (
                    "task_id", "artifact_id", "content_artifact_id", "work_id",
                    "work_url", "work_identity", "published_at", "publication_evidence",
                ) if key in record},
                "matched_keywords": matched,
                "score": len(matched),
            }
        )
    scored.sort(key=lambda item: (item["score"], item["title"]), reverse=True)
    if not scored:
        return {
            "status": "no_possible_match",
            "reason": "在可核验的系统已确认发布作品标题中未发现明显匹配，不代表全平台无重复",
            "matches": [],
        }
    return {
        "status": "possible_match",
        "reason": "发现可能重复的历史记录，需人工判断是否换角度",
        "matches": scored[:5],
    }


def annotate_topic_brief(
    topic_brief: dict[str, Any], history: dict[str, Any]
) -> dict[str, Any]:
    if not isinstance(topic_brief, dict):
        raise ValueError("topic_brief 必须是对象")
    annotated = deepcopy(topic_brief)
    annotated["publication_history_check"] = {
        key: history.get(key)
        for key in (
            "status",
            "checked_at",
            "roots",
            "missing_roots",
            "record_count",
            "truncated",
            "method",
            "coverage",
            "source_errors",
        )
    }
    for canonical_group, source_keys in TOPIC_SOURCE_KEYS.items():
        source_key = next(
            (key for key in source_keys if isinstance(annotated.get(key), list)),
            None,
        )
        if source_key is None:
            continue
        for candidate in annotated[source_key]:
            if isinstance(candidate, dict):
                candidate["publication_history_check"] = {
                    "candidate_group": canonical_group,
                    **_check_candidate(candidate, history),
                }
    return annotated


__all__ = ["annotate_topic_brief", "build_publication_history"]
