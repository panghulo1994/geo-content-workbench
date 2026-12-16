"""Persistence and reporting for human-curated, desktop-Web core retest series."""
from __future__ import annotations

import json
import math
from typing import Any

from fastapi import HTTPException

from app.services.evidence_quality import eligible_for_comparison, has_quality_contract
from app.services.observation_windows import excluded_from_rates
from app.services.publication_dates import formal_observation_issue


MAX_CORE_RETEST_QUESTIONS = 20
TRIAL_COUNTS = {1, 3, 5}
CORE_RETEST_VERSION = 1
ADDITIONAL_CORE_TRIAL_SQL = """NOT (coalesce(json_extract({column}, '$.core_retest_version'), 0) = 1
    AND coalesce(json_extract({column}, '$.trial_index'), 0) > 1)"""


def question_trial_count(metadata: dict[str, Any]) -> int:
    marker = metadata.get("core_benchmark", False)
    count = metadata.get("retest_trial_count", 1)
    if type(marker) is not bool or type(count) is not int or count not in TRIAL_COUNTS:
        raise HTTPException(422, "核心题标记必须是布尔值，复测次数须为 1、3 或 5")
    if count > 1 and marker is not True:
        raise HTTPException(422, "只有人工标记为核心题的问题可配置多次复测")
    return count


def create_core_retest_schema(connection) -> None:
    """Add an empty registry without backfilling existing observations."""
    connection.execute("""
        CREATE TABLE core_retest_series (
            id INTEGER PRIMARY KEY,
            project_id INTEGER NOT NULL,
            question_id INTEGER NOT NULL,
            plan_id INTEGER NOT NULL UNIQUE REFERENCES workspace_records(id) ON DELETE CASCADE,
            question_title TEXT NOT NULL,
            interval TEXT NOT NULL CHECK (interval <> 'D0'),
            scheduled_date TEXT NOT NULL,
            trial_count INTEGER NOT NULL CHECK (trial_count IN (3,5)),
            UNIQUE (project_id, question_id, interval, scheduled_date)
        )
    """)
    connection.execute("""
        CREATE TABLE core_retest_trials (
            series_id INTEGER NOT NULL REFERENCES core_retest_series(id) ON DELETE CASCADE,
            model_name TEXT NOT NULL CHECK (lower(trim(model_name)) <> 'deepseek'),
            trial_index INTEGER NOT NULL CHECK (trial_index BETWEEN 1 AND 5),
            job_id INTEGER NOT NULL UNIQUE REFERENCES jobs(id) ON DELETE CASCADE,
            record_id INTEGER NOT NULL UNIQUE REFERENCES workspace_records(id) ON DELETE CASCADE,
            PRIMARY KEY (series_id, model_name, trial_index)
        )
    """)


def wilson_measure(hits: int, eligible: int) -> dict[str, Any]:
    if not eligible:
        return {"hits": hits, "eligible": eligible, "hit_rate": None, "wilson95": None}
    estimate = hits / eligible
    z = 1.959963984540054
    z2 = z * z
    scale = 1 + z2 / eligible
    center = (estimate + z2 / (2 * eligible)) / scale
    half_width = z * math.sqrt((estimate * (1 - estimate) + z2 / (4 * eligible)) / eligible) / scale
    return {
        "hits": hits, "eligible": eligible, "hit_rate": estimate,
        "wilson95": [max(0.0, center - half_width), min(1.0, center + half_width)],
    }


def _object(raw: str | None) -> dict:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def core_sampling_report(connection, project_id: int) -> list[dict[str, Any]]:
    # Also accept a pre-migration read-only clone.
    if connection.execute("SELECT 1 FROM sqlite_master WHERE name='core_retest_series' AND type='table'").fetchone() is None:
        return []
    rows = connection.execute("""
        SELECT s.id AS series_id,s.question_id,s.question_title,s.interval,s.scheduled_date,s.trial_count,
               t.model_name,t.trial_index,t.job_id,t.record_id,
               r.status,r.execution_mode,r.metadata,
               p.metadata AS plan_metadata,publication.metadata AS publication_metadata
        FROM core_retest_series s
        JOIN core_retest_trials t ON t.series_id=s.id
        JOIN workspace_records r ON r.id=t.record_id AND r.project_id=s.project_id AND r.kind='diagnostic'
        JOIN workspace_records p ON p.id=s.plan_id AND p.project_id=s.project_id
        LEFT JOIN workspace_records publication
          ON publication.id=json_extract(r.metadata,'$.source_publish_record_id')
          AND publication.project_id=s.project_id AND publication.kind='publish'
          AND publication.status='published'
        WHERE s.project_id=? AND r.execution_mode='real'
        ORDER BY s.scheduled_date DESC,s.question_id,s.interval,t.model_name,t.trial_index
    """, (project_id,)).fetchall()
    totals: dict[tuple, dict] = {}
    for row in rows:
        key = (row["series_id"], row["model_name"])
        item = totals.setdefault(key, {
            "question_id": row["question_id"], "question_title": row["question_title"],
            "model_name": row["model_name"], "interval": row["interval"],
            "scheduled_date": row["scheduled_date"], "sample_surface": "desktop_web",
            "requested_trials": row["trial_count"], "metrics": {"cited_as_source": [], "brand_mentioned": []},
        })
        metadata = _object(row["metadata"])
        plan = _object(row["plan_metadata"])
        effective = plan.get("child_job_states") or []
        if (
            row["status"] != "completed"
            or not any(isinstance(state, dict) and state.get("record_id") == row["record_id"]
                       and state.get("status") == "completed" for state in effective)
            or metadata.get("core_retest_version") != CORE_RETEST_VERSION
            or metadata.get("core_retest_series_id") != row["series_id"]
            or metadata.get("trial_index") != row["trial_index"]
            or metadata.get("trial_count") != row["trial_count"]
            or metadata.get("sample_surface") != "desktop_web"
            or metadata.get("model_name") != row["model_name"]
            or metadata.get("retest_interval") != row["interval"]
            or metadata.get("scheduled_date") != row["scheduled_date"]
            or not row["publication_metadata"]
            or excluded_from_rates(metadata)
            or formal_observation_issue(_object(row["publication_metadata"]), metadata) is not None
        ):
            continue
        evidence = metadata.get("evidence") or {}
        if (not has_quality_contract(evidence) or not eligible_for_comparison(evidence)
                or evidence.get("manual_review") != "confirmed"):
            continue
        outcomes = evidence.get("outcomes") or {}
        if outcomes.get("query_succeeded") is not True:
            continue
        semantics = evidence.get("outcome_semantics") or {}
        unstable = semantics.get("field") if semantics.get("comparable_across_versions") is False else None
        for metric, samples in item["metrics"].items():
            value = outcomes.get(metric)
            if metric != unstable and type(value) is bool:
                samples.append(value)
    return [
        {**item, "metrics": {name: wilson_measure(sum(samples), len(samples)) for name, samples in item["metrics"].items()}}
        for item in totals.values()
    ]
