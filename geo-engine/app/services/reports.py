import datetime
import json
from pathlib import Path

from app.db.connection import connect, utc_now
from app.services.core_retest_sampling import ADDITIONAL_CORE_TRIAL_SQL, core_sampling_report
from app.services.geo_evaluator import FAILURE_ANSWER_SIGNALS, evaluate_geo_outcomes
from app.services.metric_truth import OBSERVED_METRIC_SQL
from app.services.observation_windows import WINDOW_TOLERANCE_DAYS
from app.services.publication_dates import formal_observation_issue
from app.services.work_identity import build_target_matcher, extract_work_identity, group_indexing_checks


def _table_exists(connection, table_name: str) -> bool:
    """兼容旧库：可选统计表不存在时返回 0，而不是中断概览接口。"""
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone() is not None


def _historical_citation_recovered(evidence, outcomes, sources, diagnosed_at, published_work_dates) -> bool:
    """Re-evaluate only the known false-negative failure detector on saved evidence."""
    if (
        outcomes.get("query_succeeded") is not False
        or outcomes.get("cited_as_source") is not False
        or diagnosed_at is None
    ):
        return False
    version = evidence.get("evaluation_schema_version")
    if version is not None and (type(version) is not int or version not in {1, 2}):
        return False
    answer = evidence.get("answer")
    normalized_answer = answer.strip().lower() if isinstance(answer, str) else ""
    if len(normalized_answer) <= 20 or not any(marker in normalized_answer for marker in FAILURE_ANSWER_SIGNALS):
        return False
    for source in sources:
        if not isinstance(source, dict):
            continue
        url = source.get("url")
        if not isinstance(url, str):
            continue
        published_at = published_work_dates.get(extract_work_identity(url))
        if published_at is not None and published_at <= diagnosed_at:
            return evaluate_geo_outcomes(answer, [source], target_urls=[url])["cited_as_source"]
    return False


def get_overview_report(database_file: Path, project_id: int, *, include_uncertain: bool = False,
                        cockpit: bool = False, detail_check_id: int | None = None,
                        detail_model: str | None = None) -> dict:
    lightweight = cockpit or detail_check_id is not None
    with connect(database_file) as connection:
        keyword_count = connection.execute(
            "SELECT COUNT(*) AS total FROM keywords WHERE project_id = ?", (project_id,)
        ).fetchone()["total"] if not lightweight else 0
        diagnosis_count = connection.execute(
            "SELECT COUNT(*) AS total FROM diagnosis_tasks WHERE project_id = ?", (project_id,)
        ).fetchone()["total"] if not lightweight else 0
        package_count = connection.execute(
            "SELECT COUNT(*) AS total FROM content_packages WHERE project_id = ?", (project_id,)
        ).fetchone()["total"] if not lightweight else 0
        submission_count = connection.execute(
            "SELECT COUNT(*) AS total FROM media_submissions WHERE project_id = ?", (project_id,)
        ).fetchone()["total"] if not lightweight else 0
        seo_count = connection.execute(
            "SELECT COUNT(*) AS total FROM seo_tasks WHERE project_id = ?", (project_id,)
        ).fetchone()["total"] if not lightweight and _table_exists(connection, "seo_tasks") else 0

        # Count unique works, not legacy check rows. Contradictory/unknown
        # conclusions remain outside the confirmed denominator.
        raw_checks = connection.execute(
            "SELECT * FROM indexing_checks WHERE project_id = ? ORDER BY id ASC",
            (project_id,),
        ).fetchall()
        checks_rows = group_indexing_checks(raw_checks)
        indexing_total = len(checks_rows)
        completed_count = sum(
            row["indexing_outcome"] in {"indexed", "not_indexed"} for row in checks_rows
        )
        indexed = sum(row["indexing_outcome"] == "indexed" for row in checks_rows)
        indexing_unknown = sum(row["indexing_outcome"] == "unknown" for row in checks_rows)
        indexing_identity_conflicts = sum(row["indexing_outcome"] == "conflict" for row in checks_rows)

        indexing_queued = sum(row["work_status"] == "queued" for row in checks_rows)
        indexing_waiting_human = sum(row["work_status"] == "waiting_human" for row in checks_rows)
        indexing_evidence_ready = sum(row["work_evidence_ready"] for row in checks_rows)
        indexing_conflict = indexing_identity_conflicts

        diagnosis_score = connection.execute(
            "SELECT AVG(visibility_score) AS avg_score FROM diagnosis_tasks WHERE project_id = ?",
            (project_id,),
        ).fetchone()["avg_score"] if not lightweight else 0
        metric_rows = connection.execute(
            """
            SELECT json_extract(metadata, '$.metric_type') AS metric_type,
                   SUM(COALESCE(json_extract(metadata, '$.metric_value'), 0)) AS total_value,
                   COUNT(*) AS total_count
            FROM workspace_records
            WHERE project_id = ? AND kind = 'metric' AND COALESCE(json_extract(metadata, '$.purpose'), '') NOT IN ('industry_baseline', 'canary')
              AND (execution_mode IS NULL OR execution_mode = 'real')
              AND """ + OBSERVED_METRIC_SQL + """
            GROUP BY metric_type
            """,
            (project_id,),
        ).fetchall() if not lightweight else []
        retest_rows = connection.execute(
            """
            SELECT metadata, status FROM workspace_records
            WHERE project_id = ? AND kind = 'diagnostic' AND COALESCE(json_extract(metadata, '$.purpose'), '') NOT IN ('industry_baseline', 'canary')
              AND json_extract(metadata, '$.scheduled_date') IS NOT NULL
            """,
            (project_id,),
        ).fetchall() if not lightweight else []

        # 聚合作品与大模型采纳矩阵数据 (Model Adoption Matrix)
        if detail_check_id is not None:
            requested = next(
                (row for row in checks_rows if detail_check_id in row["related_check_ids"]), None
            )
            if requested is None:
                raise LookupError("Indexing check not found in project")
            detail_check_id = requested["primary_check_id"]

        core_retest_sampling = core_sampling_report(connection, project_id) if detail_check_id is None else []
        all_diagnostic_rows = connection.execute(
            f"""
            SELECT d.id, d.metadata, julianday(d.created_at), publication.metadata
            FROM workspace_records d
            LEFT JOIN workspace_records publication
              ON publication.id = json_extract(d.metadata, '$.source_publish_record_id')
              AND publication.project_id = d.project_id AND publication.kind = 'publish'
            WHERE d.project_id = ? AND d.kind = 'diagnostic'
              AND d.status = 'completed'
              AND (d.execution_mode IS NULL OR d.execution_mode = 'real')
              AND COALESCE(json_extract(d.metadata, '$.purpose'), '') NOT IN ('industry_baseline', 'canary')
              AND {ADDITIONAL_CORE_TRIAL_SQL.format(column="d.metadata")}
            ORDER BY d.id
            """,
            (project_id,),
        ).fetchall()
        published_work_dates = {}
        if detail_check_id is None:
            published_rows = connection.execute(
                """
                SELECT json_extract(metadata, '$.published_url') AS url, MIN(julianday(created_at))
                FROM workspace_records
                WHERE project_id = ? AND kind = 'publish' AND status != 'stopped'
                  AND json_type(metadata, '$.published_url') = 'text'
                GROUP BY url
                """,
                (project_id,),
            )
            for url, published_at in published_rows:
                identity = extract_work_identity(url)
                if identity is not None and published_at is not None:
                    published_work_dates[identity] = min(published_work_dates.get(identity, published_at), published_at)

        # 采纳语义判定 + 选题缺口（影子层，只读）。这层刻意不参与下面任何既有
        # 指标的计算：结果只在 semantic_adoption / content_gaps 里单独呈现，人工
        # 比对确认后再决定是否并入正式口径。旧库未迁移时返回 enabled=False。
        semantic_adoption = {"enabled": False}
        content_gaps = []
        semantic_rows = []
    metric_totals = {}
    for row in metric_rows:
        metric_totals[row["metric_type"]] = {
            "count": row["total_count"],
            "total_value": row["total_value"],
        }
    today = datetime.date.today()
    retest_due_today = 0
    retest_overdue = 0
    for row in retest_rows:
        if row["status"] in ("completed", "published"):
            continue
        metadata = json.loads(row["metadata"]) if row["metadata"] else {}
        scheduled = metadata.get("scheduled_date") or ""
        if not scheduled:
            continue
        try:
            scheduled_date = datetime.date.fromisoformat(scheduled)
        except ValueError:
            continue
        # 观测点有 WINDOW_TOLERANCE_DAYS 天容差：迟到 1–2 天仍算「现在可做」，
        # 报成逾期会让人以为这个观测点废了（107 条 expired_window_missed 的教训）。
        late_days = (today - scheduled_date).days
        if late_days < 0:
            continue
        if late_days <= WINDOW_TOLERANCE_DAYS:
            retest_due_today += 1
        else:
            retest_overdue += 1

    # 正式收录率：分母严格按 completed_count 计算（只算已完成人工核验项）
    indexed_rate = round((indexed / completed_count), 4) if completed_count > 0 else None

    # 项目级机器命中与作品级来源匹配分别统计。

    urls_to_check = {}
    for ch in checks_rows:
        u = (ch["target_url"] or "").strip()
        if u:
            urls_to_check[u] = ch["id"]

    matcher = build_target_matcher(list(urls_to_check.keys()))
    check_citations: dict[int, dict] = {}
    requested_citations = []
    detail_model_exists = False
    seen_work_citations: set[tuple[int, int]] = set()
    # 项目级机器命中次数按诊断记录计；逐作品引用按诊断记录×真实作品计。
    # 两者不能互换，且同一回答重复采集同篇来源不能增加作品被引次数。
    model_citation_counts = {"wenxin": 0, "doubao": 0, "yuanbao": 0, "deepseek": 0}
    historical_citation_recoveries = []
    brand_mention_counts = {"wenxin": 0, "doubao": 0, "yuanbao": 0, "deepseek": 0}
    from app.services.evidence_quality import has_quality_contract, eligible_for_comparison, quality_evidence
    evidence_quality_stats = {'accepted': 0, 'unknown': 0, 'rejected': 0, 'legacy_unversioned': 0}
    pending_evidence_samples = []
    pending_check_citations = {}
    # 分时间窗口统计：D0 是发布当天基线（不计入核心有效采纳分母），D7+ 才是正式观测窗口
    window_citation_stats = {
        "d0_baseline": {"citations": 0, "diagnostics": 0},
        "post_d0_active": {"citations": 0, "diagnostics": 0},
    }
    unverified_observation_count = 0
    for did, m_raw, diagnosed_at, publication_raw in all_diagnostic_rows:
        if not m_raw:
            continue
        try:
            meta = json.loads(m_raw)
            publication = json.loads(publication_raw or "{}")
        except Exception:
            continue
        if formal_observation_issue(publication, meta) is not None:
            unverified_observation_count += 1
            continue
        model = (meta.get("model_name") or "").lower()
        if not model:
            continue
        if model == detail_model:
            detail_model_exists = True
        ev = quality_evidence(meta)
        if has_quality_contract(ev):
            accepted = ev.get('quality_accepted')
            quality_key = 'accepted' if eligible_for_comparison(ev) else ('rejected' if accepted is False else 'unknown')
            evidence_quality_stats[quality_key] += 1
            if quality_key != 'accepted':
                pending_sources = ev.get('sources') or []
                if not lightweight:
                    pending_evidence_samples.append({'record_id': did, 'model_name': model,
                        'quality_accepted': accepted, 'quality_reasons': ev.get('quality_reasons') or [],
                        'outcomes': ev.get('outcomes') or {},
                        'source_urls': [s.get('url') for s in pending_sources if isinstance(s, dict) and s.get('url')],
                        'interval': meta.get('retest_interval') or meta.get('age_bucket')})
                for source in pending_sources:
                    if not isinstance(source, dict):
                        continue
                    hit = matcher.first_match([source.get('url') or ''])
                    if hit and hit['match_kind'] == 'work_identity':
                        check_id = urls_to_check.get(hit['target_url'])
                        if check_id:
                            pending_check_citations.setdefault(check_id, {}).setdefault(model, set()).add(did)
                continue
        else:
            evidence_quality_stats['legacy_unversioned'] += 1
        if model not in model_citation_counts:
            model_citation_counts[model] = 0
            brand_mention_counts[model] = 0
        is_d0 = (meta.get("retest_interval") == "D0" or meta.get("age_bucket") == "D0")
        window_key = "d0_baseline" if is_d0 else "post_d0_active"
        window_citation_stats[window_key]["diagnostics"] += 1
        ev = meta.get("evidence")
        if isinstance(ev, dict):
            outcomes = ev.get("outcomes") or {}
            sources = ev.get("sources") or []
            cited_as_source = bool(outcomes.get("cited_as_source"))
            if published_work_dates and _historical_citation_recovered(
                ev, outcomes, sources, diagnosed_at, published_work_dates
            ):
                cited_as_source = True
                historical_citation_recoveries.append({
                    "record_id": did,
                    "model_name": model,
                    "window": "D0" if is_d0 else meta.get("retest_interval") or meta.get("age_bucket"),
                })
            if cited_as_source:
                window_citation_stats[window_key]["citations"] += 1
            if is_d0:
                continue
            if outcomes.get("brand_mentioned"):
                brand_mention_counts[model] += 1
            if cited_as_source:
                model_citation_counts[model] += 1
            for s in sources:
                u = s.get("url") or ""
                if not u:
                    continue
                hit = matcher.first_match([u])
                if hit and hit["match_kind"] == "work_identity":
                    ch_id = urls_to_check.get(hit["target_url"])
                    if ch_id and (did, ch_id) not in seen_work_citations:
                        seen_work_citations.add((did, ch_id))
                        if lightweight:
                            counts = check_citations.setdefault(ch_id, {})
                            counts[model] = counts.get(model, 0) + 1
                            if ch_id == detail_check_id and model == detail_model:
                                requested_citations.append({
                                    "question": (meta.get("question_snapshot") or {}).get("title", ""),
                                    "source_title": s.get("title", ""),
                                    "source_url": u,
                                })
                        else:
                            check_citations.setdefault(ch_id, {}).setdefault(model, []).append({
                                "question": (meta.get("question_snapshot") or {}).get("title", ""),
                                "source_title": s.get("title", ""),
                                "source_url": u,
                            })

    if detail_check_id is not None:
        if not detail_model_exists:
            raise LookupError("Model not found in project diagnostics")
        return {"view": "citation_details", "project_id": project_id, "check_id": detail_check_id,
                "model": detail_model, "citations": requested_citations}

    # 组装采纳矩阵条目
    adoption_matrix = []
    for ch in checks_rows:
        ch_id = ch["id"]
        c_dict = check_citations.get(ch_id, {})
        model_counts = c_dict if lightweight else {m: len(citations) for m, citations in c_dict.items()}
        total_citations = sum(model_counts.values())
        item = {
            "id": ch_id,
            "title": ch["title"],
            "platform": ch["platform"],
            "target_url": ch["target_url"],
            "is_indexed": ch["confirmed_is_indexed"],
            "machine_status": ch["work_machine_status"],
            "review_status": ch["work_review_status"],
            "primary_check_id": ch["primary_check_id"],
            "related_check_ids": ch["related_check_ids"],
            "indexing_outcome": ch["indexing_outcome"],
            "evidence_check_id": ch["evidence_check_id"],
            "model_citations": model_counts,
            "pending_model_citations": {m: len(ids) for m, ids in pending_check_citations.get(ch_id, {}).items()},
            "total_model_citations": total_citations,
        }
        if not lightweight:
            item["citation_details"] = c_dict
        adoption_matrix.append(item)

    # Preserve the existing newest-first tie-breaker after unique-work grouping.
    adoption_matrix.sort(
        key=lambda item: (item["total_model_citations"], item["is_indexed"] is True, item["id"]),
        reverse=True,
    )
    cited_work_identities: set[tuple[str, str]] = set()
    model_work_identities: dict[str, set[tuple[str, str]]] = {model: set() for model in model_citation_counts}
    for item in adoption_matrix:
        if item["total_model_citations"] > 0:
            identity = extract_work_identity(item["target_url"])
            if identity is not None:
                work_key = identity.as_tuple()
                cited_work_identities.add(work_key)
                for model, count in item["model_citations"].items():
                    if count > 0:
                        model_work_identities[model].add(work_key)
    model_matched_work_counts = {model: len(identities) for model, identities in model_work_identities.items()}

    if cockpit:
        return {
            "view": "cockpit",
            "project_id": project_id,
            "generated_at": utc_now(),
            "indexing_count": indexing_total,
            "indexing_completed_count": completed_count,
            "indexing_check_row_count": len(raw_checks),
            "indexing_unknown_count": indexing_unknown,
            "indexing_identity_conflict_count": indexing_identity_conflicts,
            "indexed_rate": indexed_rate,
            "total_works_adopted": len(cited_work_identities),
            "model_citation_counts": model_citation_counts,
            "model_matched_work_counts": model_matched_work_counts,
            "historical_citation_recoveries": historical_citation_recoveries,
            "brand_mention_counts": brand_mention_counts,
            "pending_review_count": sum(
                row["work_pending_review"]
                for row in checks_rows
            ),
            "adoption_matrix": adoption_matrix[:30],
            "core_retest_sampling": core_retest_sampling,
        }


    return {
        "project_id": project_id,
        "keyword_count": keyword_count,
        "diagnosis_count": diagnosis_count,
        "avg_visibility_score": round(float(diagnosis_score or 0), 2),
        "content_package_count": package_count,
        "media_submission_count": submission_count,
        "seo_task_count": seo_count,
        "indexing_count": indexing_total,
        "indexing_completed_count": completed_count,
        "indexing_check_row_count": len(raw_checks),
        "indexing_unknown_count": indexing_unknown,
        "indexing_identity_conflict_count": indexing_identity_conflicts,
        "indexing_queued_count": indexing_queued,
        "indexing_waiting_human_count": indexing_waiting_human,
        "indexing_evidence_ready_count": indexing_evidence_ready,
        "indexing_conflict_count": indexing_conflict,
        "indexed_rate": indexed_rate,
        "metric_totals": metric_totals,
        "retest_due_today": retest_due_today,
        "retest_overdue": retest_overdue,
        "model_citation_counts": model_citation_counts,
        "model_matched_work_counts": model_matched_work_counts,
        "historical_citation_recoveries": historical_citation_recoveries,
        "brand_mention_counts": brand_mention_counts,
        "evidence_quality_stats": evidence_quality_stats,
        "pending_evidence_samples": pending_evidence_samples[:30],
        "window_citation_stats": window_citation_stats,
        "unverified_observation_count": unverified_observation_count,
        "adoption_matrix": adoption_matrix[:30],  # 取前 30 条核心采纳矩阵
        "core_retest_sampling": core_retest_sampling,
        "total_works_adopted": len(cited_work_identities),
        # 影子层：与上面 total_works_adopted 并列呈现，不改它的口径。
        "semantic_adoption": {
            **semantic_adoption,
            "recovered_samples": [
                {
                    "diagnostic_record_id": row["diagnostic_record_id"],
                    "model_name": row["model_name"],
                    "brand_mentioned_p": row["brand_mentioned_p"],
                    "substantive_p": row["substantive_p"],
                    "stance": row["stance"],
                }
                for row in semantic_rows
            ],
        },
        # 近零采纳现实下真正可行动的产出：这道题该写新稿还是该加推已有作品。
        "content_gaps": content_gaps,
        "generated_at": utc_now(),
    }
