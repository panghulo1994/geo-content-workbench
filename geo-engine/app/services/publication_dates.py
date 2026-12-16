"""Publication time evidence for ordinary GEO observations."""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from fastapi import HTTPException

from app.db.connection import connect
from app.services.observation_windows import INTERVAL_DAYS, is_within_tolerance
from app.services.records import archive_record_version, get_record
from app.services.work_identity import WorkIdentity, extract_work_identity

BEIJING_TZ = timezone(timedelta(hours=8))
PLATFORM_PROOF = "human_verified_platform_evidence"
CAMPAIGN_PROOF = "task_artifact_and_publish_confirmation_same_day"
TIMESTAMP_PROOF = "published_at_metadata"
BASELINE_IMPORT_DATE = "import_date_baseline"
BASELINE_CAMPAIGN_DATE = "campaign_date_baseline"
UNVERIFIED_PUBLICATION_DATE = "unverified_publication_date"


def beijing_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        timestamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return timestamp.astimezone(BEIJING_TZ) if timestamp.utcoffset() is not None else None


def verified_publication_date(metadata: dict[str, Any]) -> tuple[date | None, str | None]:
    published_at = beijing_timestamp(metadata.get("published_at"))
    if published_at is not None:
        basis = PLATFORM_PROOF if metadata.get("publication_date_basis") == PLATFORM_PROOF else TIMESTAMP_PROOF
        return published_at.date(), basis
    if metadata.get("publication_date_basis") == CAMPAIGN_PROOF:
        try:
            return date.fromisoformat(metadata.get("publication_date") or ""), CAMPAIGN_PROOF
        except (TypeError, ValueError):
            pass
    return None, None


def publication_window_issue(
    publication: dict[str, Any], plan: dict[str, Any], *, require_verified: bool = False,
) -> str | None:
    """Detect invalid formal windows without rewriting plans or observations."""
    interval = plan.get("interval") or plan.get("retest_interval")
    if interval == "D0":
        return None
    nominal_days = INTERVAL_DAYS.get(interval) if isinstance(interval, str) else None
    if nominal_days is None:
        return "PUBLICATION_WINDOW_INVALID: 无法识别复测节点"
    actual_date, _ = verified_publication_date(publication)
    if actual_date is None and plan.get("publication_date_basis") == CAMPAIGN_PROOF:
        actual_date, _ = verified_publication_date(plan)
    if actual_date is None:
        if (require_verified or publication.get("source_system") == "content-workbench"
                or plan.get("publication_date_basis") == UNVERIFIED_PUBLICATION_DATE):
            return "PUBLICATION_DATE_UNVERIFIED: 未核实实际发布日期，暂不能执行正式复测"
        return None
    expected_schedule = (actual_date + timedelta(days=nominal_days)).isoformat()
    if plan.get("scheduled_date") != expected_schedule:
        return "PUBLICATION_WINDOW_MISMATCH: 原计划与已核实的发布日不一致，请重新安排未来窗口"
    return None


def formal_observation_issue(publication: dict[str, Any], diagnostic: dict[str, Any]) -> str | None:
    """Classify archived observations without changing their historical evidence."""
    interval = diagnostic.get("retest_interval")
    if interval == "D0" or not diagnostic.get("source_retest_plan_id"):
        return None
    issue = publication_window_issue(publication, diagnostic, require_verified=True)
    if issue is not None:
        return issue
    measured_age = diagnostic.get("measured_age_days")
    nominal = INTERVAL_DAYS[interval]
    if type(measured_age) is not int or not is_within_tolerance(nominal, measured_age):
        return "MEASURED_AGE_UNVERIFIED: 实际观测年龄缺失或超出复测窗口"
    events = diagnostic.get("execution_events")
    measured_at = next((
        parsed for event in reversed(events)
        if isinstance(event, dict) and (parsed := beijing_timestamp(event.get("started_at"))) is not None
    ), None) if isinstance(events, list) else None
    if measured_at is not None:
        actual_date, _ = verified_publication_date(publication)
        if actual_date is None:
            actual_date, _ = verified_publication_date(diagnostic)
        if actual_date is not None and (measured_at.date() - actual_date).days != measured_age:
            return "MEASURED_AGE_MISMATCH: 实测时间与已登记观测年龄不一致"
    return None


def get_project_publication(database_file: Path, project_id: int, publish_record_id: int, *, connection=None) -> dict:
    record = get_record(database_file, publish_record_id, connection=connection)
    if record["project_id"] != project_id or record["kind"] != "publish":
        raise HTTPException(status_code=404, detail="当前项目没有此发布记录")
    if record["status"] != "published" or record["execution_mode"] == "simulation":
        raise HTTPException(status_code=422, detail="只能核实已确认发布的作品")
    return record


def _public_work_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    url = value.strip()
    try:
        parsed = urlsplit(url)
        if parsed.scheme in {"http", "https"} and parsed.hostname and not parsed.username and not parsed.password:
            return url
    except ValueError:
        pass
    return None


def _publication_evidence_identity(url: str) -> WorkIdentity | None:
    parsed = urlsplit(url)
    if parsed.hostname != "api.bilibili.com":
        return extract_work_identity(url)
    try:
        if (
            parsed.scheme != "https" or parsed.port not in {None, 443}
            or parsed.path != "/x/web-interface/view" or parsed.fragment
        ):
            return None
        query = parse_qsl(parsed.query, strict_parsing=True)
    except ValueError:
        return None
    if len(query) != 1 or query[0][0] != "bvid" or not re.fullmatch(r"BV[A-Za-z0-9]{10}", query[0][1]):
        return None
    return WorkIdentity("bilibili", query[0][1])


def same_published_work(left: Any, right: Any) -> bool:
    left_url = _public_work_url(left)
    right_url = _public_work_url(right)
    if not left_url or not right_url:
        return False
    if left_url == right_url and urlsplit(left_url).hostname != "api.bilibili.com":
        return True
    left_identity = _publication_evidence_identity(left_url)
    return left_identity is not None and left_identity == _publication_evidence_identity(right_url)


def preserve_local_publication_evidence(existing: dict[str, Any], incoming: dict[str, Any]) -> bool:
    """Keep local attestation when the source sends a newer version of the same work."""
    if existing.get("publication_date_basis") != PLATFORM_PROOF or not same_published_work(
        existing.get("published_url"), incoming.get("published_url")
    ):
        return False
    old_timestamp = beijing_timestamp(existing.get("published_at"))
    evidence_url = existing.get("publication_date_evidence_url")
    if old_timestamp is None or not same_published_work(existing.get("published_url"), evidence_url):
        return False
    new_timestamp = beijing_timestamp(incoming.get("published_at"))
    if new_timestamp is not None and old_timestamp != new_timestamp:
        raise HTTPException(status_code=409, detail="同步发布时间与已有作品证据冲突")
    incoming.update(
        published_at=old_timestamp.isoformat(),
        publication_date=old_timestamp.date().isoformat(),
        publication_date_basis=PLATFORM_PROOF,
        publication_date_evidence_url=evidence_url,
    )
    return True


def set_verified_publication_date(
    database_file: Path,
    project_id: int,
    publish_record_id: int,
    *,
    published_at: str,
    evidence_url: str,
) -> dict[str, Any]:
    """Record a human-confirmed timestamp from the work's own public platform page."""
    timestamp = beijing_timestamp(published_at)
    if timestamp is None or timestamp > datetime.now(BEIJING_TZ):
        raise HTTPException(status_code=422, detail="实际发布时间须包含时区且不能在未来")

    with connect(database_file) as connection:
        connection.execute("BEGIN IMMEDIATE")
        current = get_project_publication(database_file, project_id, publish_record_id, connection=connection)
        metadata = current["metadata"]
        url = _public_work_url(evidence_url)
        if not url or not same_published_work(metadata.get("published_url"), url):
            raise HTTPException(status_code=422, detail="证据地址必须指向同一已发布作品")

        old_timestamp = beijing_timestamp(metadata.get("published_at"))
        old_date, _ = verified_publication_date(metadata)
        if (old_timestamp is not None and old_timestamp != timestamp) or (old_date is not None and old_date != timestamp.date()):
            raise HTTPException(status_code=409, detail="确认时间与已有发布证据冲突")
        fields = {
            "published_at": timestamp.isoformat(),
            "publication_date": timestamp.date().isoformat(),
            "publication_date_basis": PLATFORM_PROOF,
            "publication_date_evidence_url": url,
        }
        changed = any(metadata.get(key) != value for key, value in fields.items())
        if changed:
            archive_record_version(connection, current)
            connection.execute(
                "UPDATE workspace_records SET metadata = ?, version = version + 1 WHERE id = ?",
                (json.dumps({**metadata, **fields}, ensure_ascii=False), publish_record_id),
            )
        return {
            "publish_record_id": publish_record_id,
            **fields,
            "version": current["version"] + int(changed),
            "changed": changed,
        }


def replan_verified_publication(database_file: Path, project_id: int, publish_record_id: int) -> dict[str, Any]:
    from app.services.accounts import list_accounts
    from app.services.execution_holds import get_execution_hold_in_connection
    from app.services.retests import create_retest_plans, resolve_publish_question_id

    publication = get_project_publication(database_file, project_id, publish_record_id)
    publication_date, _ = verified_publication_date(publication["metadata"])
    if publication_date is None:
        raise HTTPException(status_code=422, detail="须先核实实际发布日期")
    accounts = [
        acc
        for acc in list_accounts(database_file, project_id, platform_type="model")
        if acc.get("auth_status") == "authorized"
        and acc.get("metadata", {}).get("authorization_verified") is True
        and acc.get("metadata", {}).get("authorization_mode") != "simulation"
    ]
    with connect(database_file) as connection:
        paused_models = {
            str(account["platform"]).strip().lower()
            for account in accounts
            if get_execution_hold_in_connection(connection, account["platform"], account["id"])
        }
    model_names = list(dict.fromkeys(
        str(account["platform"]).strip().lower()
        for account in accounts
        if str(account["platform"]).strip().lower() not in paused_models
    ))
    if not model_names:
        raise HTTPException(status_code=422, detail="当前项目没有启用且已授权的采样模型账号")
    question_id = resolve_publish_question_id(database_file, publish_record_id)
    account_ids = [
        int(account["id"]) for account in accounts
        if str(account["platform"]).strip().lower() in model_names
    ]
    return create_retest_plans(
        database_file,
        publish_record_id=publish_record_id,
        model_names=model_names,
        question_id=question_id,
        account_ids=account_ids if question_id is not None else None,
        future_only=True,
    )
