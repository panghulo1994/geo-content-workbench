"""Bind industry-baseline feedback to authoritative GEO evidence.

This input is a measurement-based suggestion, never an approved fact pack.
The GEO report owns the strategy, evidence references and aggregate identity.
"""

from copy import deepcopy
from hashlib import sha256
import json
import re


_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_SHA = re.compile(r"[a-f0-9]{64}\Z")


class FeedbackError(ValueError):
    def __init__(self, message="行业基线建议与当前证据不匹配", *, http_status=422, code="BASELINE_FEEDBACK_INVALID"):
        super().__init__(message)
        self.code = code
        self.http_status = http_status


def _require(condition):
    if not condition:
        raise FeedbackError()


def _identifier(value):
    _require(type(value) is str and _ID.fullmatch(value) is not None)
    return value


def validate_feedback(feedback, report):
    _require(type(feedback) is dict and type(report) is dict)
    try:
        _require(len(json.dumps(feedback, ensure_ascii=False, allow_nan=False).encode("utf-8")) <= 32768)
    except (ValueError, TypeError, RecursionError) as error:
        raise FeedbackError() from error
    _require(feedback.get("source_type") == "industry_baseline")
    project_id = feedback.get("project_id")
    _require(type(project_id) is int and 0 < project_id < 2**53)
    protocol_id = _identifier(feedback.get("protocol_id"))
    window_id = _identifier(feedback.get("window_id"))
    suggestion_id = _identifier(feedback.get("suggestion_id"))
    digest = feedback.get("aggregate_sha256", feedback.get("metrics_sha256"))
    _require(type(digest) is str and _SHA.fullmatch(digest) is not None)
    for alias in ("aggregate_sha256", "metrics_sha256"):
        if alias in feedback:
            _require(feedback[alias] == digest)
    if "run_id" in feedback:
        _require(feedback["run_id"] == window_id)
    window, protocol = report.get("window"), report.get("protocol")
    _require(type(window) is dict and type(protocol) is dict)
    _require(window.get("id") == window_id and window.get("protocol_id") == protocol_id)
    _require(window.get("project_id") == project_id and protocol.get("project_id") == project_id)
    _require(protocol.get("id") == protocol_id and window.get("purpose") == "industry_baseline")
    _require(window.get("execution_mode") == "real")
    server_digest = report.get("metrics_sha256", report.get("aggregate_sha256"))
    _require(server_digest == digest)
    _require(feedback.get("metrics_version") == report.get("metrics_version") and type(feedback.get("metrics_version")) is int)
    suggestions = report.get("suggestions")
    _require(type(suggestions) is list)
    matching = [s for s in suggestions if type(s) is dict and s.get("id") == suggestion_id]
    _require(len(matching) == 1)
    suggestion = matching[0]
    refs = suggestion.get("evidence_refs")
    _require(type(refs) is list and 0 < len(refs) <= 1000)
    _require(all(type(ref) is str and 0 < len(ref) <= 256 for ref in refs))
    _require(feedback.get("evidence_refs") == refs)
    strategy = suggestion.get("strategy", {})
    _require(type(strategy) is dict)
    profile_id=_identifier(feedback.get('profile_id'))
    _require(profile_id==protocol.get('profile_id'))
    key = sha256(json.dumps([project_id, protocol_id, window_id, suggestion_id], separators=(",", ":")).encode()).hexdigest()
    return {
        "source_type": "industry_baseline", "project_id": project_id,
        "profile_id": profile_id,
        "protocol_id": protocol_id, "window_id": window_id, "run_id": window_id,
        "metrics_version": report["metrics_version"], "aggregate_sha256": digest,
        "metrics_sha256": digest, "suggestion_id": suggestion_id,
        "evidence_refs": deepcopy(refs), "adoption_key": key,
        "strategy": deepcopy(strategy),
        "content_gaps": deepcopy(suggestion.get("content_gaps", [])),
        "evidence_scope": {"source_type": "industry_baseline", "original_content_read": False,
                           "policy_facts_verified": False},
    }


def create_baseline_task(service, gateway, values):
    """Validate server evidence, create at most one task, then attach the action.

    The control store's process lock and cloud single-writer contract serialize
    duplicate adoption. A remote action-link failure never hides the created task.
    """
    from .geo_gateway import GeoGatewayError

    inputs = deepcopy(values.get("initial_inputs") or {})
    supplied = inputs.get("geo_feedback")
    _require(type(supplied) is dict)
    pid = supplied.get("project_id")
    _require(type(pid) is int and pid > 0)
    wid = _identifier(supplied.get("window_id"))
    protocol_id = _identifier(supplied.get("protocol_id"))
    sid = _identifier(supplied.get("suggestion_id"))
    stable_key = sha256(json.dumps([pid, protocol_id, wid, sid], separators=(",", ":")).encode()).hexdigest()
    base = f"projects/{pid}/industry-baselines/windows/{wid}"
    requested = deepcopy(values)
    profile_id = _identifier(requested.get('profile_id'))
    _require(supplied.get('profile_id')==profile_id)
    requested_scope = {key: requested.get(key) for key in ("content_type", "target_platforms", "execution_group", "source", "workflow_mode", "skip_gates")}
    requested_scope["profile_id"] = profile_id
    def find_adopted():
        for task in service._store.list_tasks(source=None):
            artifact = service._store.get_active_artifact(task["task_id"], "geo_feedback")
            previous = artifact.get("content") if artifact else None
            if isinstance(previous, dict) and previous.get("source_type") == "industry_baseline" and previous.get("adoption_key") == stable_key:
                return task["task_id"], previous
        return None, None
    with service._lock:
        existing_id, previous = find_adopted()
    canonical = None
    # A stored, previously verified adoption can recover its original snapshot
    # even if a later review changed the current report. The engine independently
    # validates the historic frozen snapshot when attaching the action.
    supplied_digest = supplied.get("aggregate_sha256", supplied.get("metrics_sha256"))
    if previous is not None and supplied_digest == previous.get("metrics_sha256"):
        stored_report = {
            "window": {"id": wid, "project_id": pid, "protocol_id": protocol_id, "purpose": "industry_baseline", "execution_mode":"real"},
            "protocol": {"id": protocol_id, "project_id": pid, "profile_id": previous["profile_id"]},
            "metrics_version": previous["metrics_version"], "metrics_sha256": previous["metrics_sha256"],
            "suggestions": [{"id": sid, "evidence_refs": previous["evidence_refs"],
                             "strategy": previous["strategy"], "content_gaps": previous["content_gaps"]}],
        }
        canonical = validate_feedback(supplied, stored_report)
    if canonical is None:
        if gateway is None:
            raise FeedbackError("GEO内部连接尚未配置", http_status=503, code="GEO_NOT_CONFIGURED")
        try:
            upstream = gateway.forward("GET", base + "/report", query_items=(("profile_id", profile_id),))
        except GeoGatewayError as error:
            raise FeedbackError("行业基线证据暂时无法核验", http_status=503, code="BASELINE_EVIDENCE_UNAVAILABLE") from error
        if upstream.status_code != 200:
            raise FeedbackError("行业基线证据暂时无法核验", http_status=503, code="BASELINE_EVIDENCE_UNAVAILABLE")
        try:
            canonical = validate_feedback(supplied, json.loads(upstream.body))
        except (ValueError, TypeError, RecursionError) as error:
            if isinstance(error, FeedbackError):
                raise
            raise FeedbackError() from error
    _require(canonical["profile_id"] == profile_id)
    reused = False
    with service._lock:
        existing_id, previous = find_adopted()
        if existing_id is not None:
            if previous.get("adoption_request_scope") != requested_scope:
                raise FeedbackError("该建议已有创作任务，请在原任务中修改", http_status=409, code="BASELINE_ADOPTION_CONFLICT")
            view = service.get_task_view(existing_id)
            canonical = previous
            reused = True
        else:
            canonical["adoption_request_scope"] = deepcopy(requested_scope)
            inputs["geo_feedback"] = canonical
            requested["initial_inputs"] = inputs
            view = service.create_task(**requested)
    task_id = view["task"]["task_id"]
    action = {
        "task_id": task_id, "suggestion_id": canonical["suggestion_id"],
        "adoption_key": canonical["adoption_key"], "actor": "system:industry-baseline-task-link",
        "metrics_sha256": canonical["metrics_sha256"],
    }
    linked = False
    try:
        if gateway is not None:
            response = gateway.forward("POST", base + "/actions", query_items=(("profile_id", profile_id),), body=json.dumps(action, ensure_ascii=False).encode("utf-8"), content_type="application/json")
            linked = response.status_code in {200, 201}
    except GeoGatewayError:
        linked = False
    view["baseline_action"] = {"status": "linked" if linked else "pending", "window_id": wid,
                               "adoption_key": canonical["adoption_key"], "reused": reused}
    service._store.append_event(task_id, "industry_baseline.action_linked" if linked else "industry_baseline.action_link_pending",
                                view["baseline_action"], actor="system:industry-baseline-task-link")
    return view


def link_baseline_child(service, gateway, view):
    """Attach a derived content task without claiming another adoption."""
    from .geo_gateway import GeoGatewayError
    task_id = view["task"]["task_id"]
    artifact = service._store.get_active_artifact(task_id, "geo_feedback")
    feedback = artifact.get("content") if artifact else None
    if not isinstance(feedback, dict) or feedback.get("source_type") != "industry_baseline" or not feedback.get("origin_adoption_task_id"):
        return view
    key = sha256(json.dumps([feedback["origin_adoption_task_id"], task_id, "task_link"]).encode()).hexdigest()
    action = {"task_id": task_id, "suggestion_id": feedback["suggestion_id"],
              "adoption_key": key, "actor": "system:industry-baseline-task-link", "action_type": "task_link",
              "metrics_sha256": feedback["metrics_sha256"],
              "note": "由已采用建议的选题任务派生：" + feedback["origin_adoption_task_id"]}
    linked = False
    if gateway is not None:
        try:
            response = gateway.forward("POST", f'projects/{feedback["project_id"]}/industry-baselines/windows/{feedback["window_id"]}/actions',
                                       query_items=(("profile_id", feedback["profile_id"]),),
                                       body=json.dumps(action, ensure_ascii=False).encode("utf-8"), content_type="application/json")
            linked = response.status_code in {200, 201}
        except GeoGatewayError:
            linked = False
    view["baseline_action"] = {"status": "linked" if linked else "pending", "window_id": feedback["window_id"],
                               "adoption_key": key, "origin_adoption_task_id": feedback["origin_adoption_task_id"]}
    service._store.append_event(task_id, "industry_baseline.child_linked" if linked else "industry_baseline.child_link_pending",
                               view["baseline_action"], actor="system:industry-baseline-task-link")
    return view
