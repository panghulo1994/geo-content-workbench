"""Preserve migrated task history without allowing it to resume side effects.

The private, digest-pinned manifest is not a drain receipt. An immutable SQLite
snapshot proves its origin; row digests bind it to the separately writable DB.
No state/receipt is rewritten and no HTTP operation removes this quarantine.
"""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import closing
from functools import wraps
from hashlib import sha256
import inspect
import json
import os
from pathlib import Path
import re
import sqlite3
from urllib.parse import unquote


MAX_MANIFEST_BYTES = 16 * 1024 * 1024
READ_SERVICE_METHODS = frozenset({
    "list_agents", "get_workflow_view", "get_model_settings", "list_tasks",
    "get_current_task_view", "list_history_tasks", "get_task_view", "get_task_timing",
    "get_tool_operation_summaries", "get_topic_candidate_evidence", "get_artifact_history",
    "get_artifact", "get_supervision_view", "get_media_asset_preview",
    "get_media_recovery_plan",
    # Task views expose this read-only observation for both new and old tasks.
    "task_run_in_flight",
    # 按请求号只读查找返修回执；不写任务状态。
    "find_rework_feedback",
    # 运营 Agent：启动配置、写入口仲裁与迁移历史只读判断都不改变任务状态。
    "set_operator_arbiter", "ensure_task_write_allowed", "task_is_migration_isolated",
})
WRITE_SERVICE_METHODS = frozenset({
    "create_task", "create_task_from_topic", "create_sandbox_task", "update_model_settings",
    "create_local_import_task", "save_local_import_media", "finalize_local_import_task",
    "record_external_published_works",
    "test_model_profile", "geo_submit", "set_current_task", "clear_current_task", "delete_tasks",
    "run_task", "recover_task", "confirm_platform_draft_empty", "confirm_platform_cover_missing",
    "authorize_media_recovery",
    "confirm_platform_body_missing", "confirm_platform_verification", "confirm_platform_draft_filled",
    "recover_platform_draft",
    "skip_platform_fill", "retry_platform_fill", "retry_first_comment_platform",
    "verify_first_comment_platform", "skip_first_comment_platform", "update_first_comment_work_url",
    "record_published_work_supplement",
    "mark_first_comment_manual_complete", "skip_fill_and_advance_to_publish", "prepare_performance_review",
    "refresh_performance_review", "rework_task", "approve_human_intervention", "supply_input",
    "decide_gate", "create_change_request", "decide_change_request", "harvest_published_urls",
    "writeback_topic_to_data_store",
    # 运营 Agent 的显式委派执行同样必须经过历史标识检查。
    "operator_execution",
    # Run admission and completion must retain the historical-identifier check.
    "claim_run_slot", "release_run_slot", "duplicate_run_response",
})
_IDENTIFIER_COLUMNS = frozenset({
    "task_id", "artifact_id", "operation_id", "message_id", "gate_instance_id", "decision_id",
    "change_request_id", "stage_run_id", "error_id",
})
_ID = r"[A-Za-z0-9_.:-]+"
_TASK_READ = re.compile(rf"/api/tasks/{_ID}(?:/(?:topic-candidate-evidence|rework-feedback|activity/tool-operations|"
                        rf"supervision|timing(?:\.csv)?|geo-export|geo-sync|media-recovery/plan|artifacts/[^/]+/history|assets/{_ID}/preview))?")
_TASK_POST = re.compile(rf"/api/tasks/{_ID}/(?:create-from-topic|make-current|run|recover|rework|"
                        r"import-finalize|external-published-works|"
                        r"inputs|refresh-review|harvest-urls|published-work-supplement|change-requests|human-intervention/approve|media-recovery/authorize|"
                        rf"gates/{_ID}/decisions|change-requests/{_ID}/decisions|geo-sync/enqueue|"
                        r"platform-fill/(?:confirm-empty|confirm-cover-missing|confirm-body-missing|confirm-filled|"
                        r"confirm-verification|recover|retry|skip-platform|skip-and-advance)|"
                        r"first-comment/(?:retry|verify-readback|skip-platform|update-work-url|mark-manual-complete))")


class MigrationIsolationError(RuntimeError):
    code = "MIGRATION_TASK_ISOLATED"


def canonical_json(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise MigrationIsolationError("duplicate manifest field")
        result[key] = value
    return result


def _path(path) -> Path:
    path = Path(path).absolute()
    for part in (path, *path.parents):
        if part.is_symlink() or getattr(part, "is_junction", lambda: False)():
            raise MigrationIsolationError("migration paths cannot use links")
    return path.resolve(strict=True)


def _file_hash(path):
    digest = sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _quote(name):
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise MigrationIsolationError("unsupported database identifier")
    return '"' + name + '"'


def _open(path, *, immutable=False):
    connection = sqlite3.connect(Path(path).as_uri() + "?mode=ro" + ("&immutable=1" if immutable else ""), uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    connection.execute("BEGIN")
    return connection


def _tables(connection):
    return [r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]


def _rows(connection, table, columns, task_ids=None):
    # Filter in Python to avoid SQLite variable limits for large migrated histories.
    query = "SELECT " + ",".join(map(_quote, columns)) + " FROM " + _quote(table)
    result = []
    for row in connection.execute(query):
        record = dict(zip(columns, row))
        if task_ids is None or record["task_id"] in task_ids:
            result.append(record)
    return result


def _rows_digest(rows):
    # Hash each row before sorting: no business content is written to the manifest.
    hashes = sorted(sha256(canonical_json(row)).hexdigest() for row in rows)
    return sha256(canonical_json(hashes)).hexdigest()


def build_manifest(snapshot_path: Path) -> dict:
    snapshot = _path(snapshot_path)
    wal = Path(str(snapshot) + "-wal")
    if wal.exists() and wal.stat().st_size:
        raise MigrationIsolationError("source must be an immutable, consolidated snapshot without WAL")
    before = _file_hash(snapshot)
    with closing(_open(snapshot, immutable=True)) as connection:
        if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise MigrationIsolationError("source snapshot integrity check failed")
        tables = _tables(connection)
        if "tasks" not in tables:
            raise MigrationIsolationError("source snapshot has no tasks table")
        checks, identifiers, task_rows, protected_ids = {}, set(), [], set()
        operations, stage_runs = [], []
        for table in tables:
            columns = [row["name"] for row in connection.execute("PRAGMA table_info(" + _quote(table) + ")")]
            if "task_id" not in columns:
                if _IDENTIFIER_COLUMNS & set(columns):
                    raise MigrationIsolationError("unclassified identity table without task ownership")
                continue
            rows = _rows(connection, table, columns)
            checks[table] = {"columns": columns, "rows": len(rows), "sha256": _rows_digest(rows)}
            for row in rows:
                if not isinstance(row["task_id"], str) or not row["task_id"]:
                    raise MigrationIsolationError("task-linked history row has no provable owner")
                protected_ids.add(row["task_id"])
                identifiers.update(row[key] for key in _IDENTIFIER_COLUMNS & row.keys() if isinstance(row[key], str) and row[key])
                if table == "tasks":
                    task_rows.append({key: row.get(key) for key in ("task_id", "status", "current_stage", "deleted_at")})
                elif table == "tool_operations":
                    status = row["status"]
                    operations.append({"operation_id": row["operation_id"], "task_id": row["task_id"], "status": status,
                                       "disposition": "preserved_in_doubt" if status == "executing" else "paused_prepared" if status == "prepared" else "preserved_history"})
                elif table == "stage_runs":
                    stage_runs.append({key: row[key] for key in ("stage_run_id", "task_id", "status")})
    if _file_hash(snapshot) != before:
        raise MigrationIsolationError("source snapshot changed during manifest creation")
    return {"schema_version": 1, "scope": "all_source_tasks_read_only", "drained": False,
            "source_database": {"sha256": before, "bytes": snapshot.stat().st_size},
            "tasks": sorted(task_rows, key=lambda x: x["task_id"]),
            "quarantined_task_ids": sorted(protected_ids),
            "operations": sorted(operations, key=lambda x: x["operation_id"]),
            "stage_runs": sorted(stage_runs, key=lambda x: x["stage_run_id"]),
            "identifiers": sorted(identifiers), "table_checks": checks}


class MigrationIsolationGate:
    def __init__(self, document, *, manifest_sha256):
        self._document = json.loads(canonical_json(document))
        self.manifest_sha256 = manifest_sha256
        self._task_ids = frozenset(document["quarantined_task_ids"])
        self._identifiers = frozenset(document["identifiers"])

    @classmethod
    def load(cls, manifest_path, *, expected_sha256, source_snapshot_path, runtime_db_path):
        if not isinstance(expected_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
            raise MigrationIsolationError("manifest digest must be explicitly pinned")
        try:
            manifest = _path(manifest_path)
            with manifest.open("rb") as stream:
                raw = stream.read(MAX_MANIFEST_BYTES + 1)
            if len(raw) > MAX_MANIFEST_BYTES or sha256(raw).hexdigest() != expected_sha256:
                raise MigrationIsolationError("manifest digest mismatch")
            document = json.loads(raw, object_pairs_hook=_pairs)
            snapshot = _path(source_snapshot_path)
            runtime = _path(runtime_db_path)
            if snapshot == runtime or os.path.samefile(snapshot, runtime):
                raise MigrationIsolationError("immutable source and writable runtime DB must be separate files")
            if document != build_manifest(snapshot):
                raise MigrationIsolationError("manifest does not exactly describe source snapshot")
            gate = cls(document, manifest_sha256=expected_sha256)
            gate.verify_runtime(runtime)
            return gate
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
            raise MigrationIsolationError("migration manifest or source database is invalid") from exc

    def verify_runtime(self, runtime_db_path):
        try:
            with closing(_open(_path(runtime_db_path))) as connection:
                self._verify_connection(connection)
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise MigrationIsolationError("runtime migrated history baseline unavailable") from exc

    def _verify_connection(self, connection):
        for table, check in self._document["table_checks"].items():
            rows = _rows(connection, table, check["columns"], self._task_ids)
            if len(rows) != check["rows"] or _rows_digest(rows) != check["sha256"]:
                raise MigrationIsolationError("runtime migrated history baseline mismatch")

    def _verify_metadata(self, connection):
        rows = connection.execute("SELECT id,manifest_sha256,source_sha256 FROM migration_isolation_meta").fetchall()
        if [tuple(row) for row in rows] != [(1, self.manifest_sha256, self._document["source_database"]["sha256"])]:
            raise MigrationIsolationError("persistent migration manifest binding mismatch")
        if {row[0] for row in connection.execute("SELECT id FROM migration_isolated_task_ids")} != self._task_ids:
            raise MigrationIsolationError("persistent migration task set mismatch")

    @staticmethod
    def _guard_statements(connection):
        metadata = {"migration_isolation_meta", "migration_isolated_task_ids"}
        for table in _tables(connection):
            columns = {row[1] for row in connection.execute("PRAGMA table_info(" + _quote(table) + ")")}
            if table not in metadata and "task_id" not in columns:
                continue
            for action in ("INSERT", "UPDATE", "DELETE"):
                condition = ""
                if table not in metadata:
                    refs = (["OLD"] if action == "DELETE" else ["NEW"] if action == "INSERT" else ["OLD", "NEW"])
                    condition = " WHEN " + " OR ".join(f"{ref}.task_id IN (SELECT id FROM migration_isolated_task_ids)" for ref in refs)
                name = "migration_guard_" + table + "_" + action.lower()
                yield name, f"CREATE TRIGGER {_quote(name)} BEFORE {action} ON {_quote(table)}{condition} BEGIN SELECT RAISE(ABORT, 'MIGRATION_TASK_ISOLATED'); END"

    def verify_database_binding(self, connection):
        """Read-only check of durable metadata, ID set and every required trigger."""
        try:
            self._verify_metadata(connection)
            for name, statement in self._guard_statements(connection):
                existing = connection.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (name,)).fetchone()
                if existing is None or existing[0] != statement:
                    raise MigrationIsolationError("persistent migration trigger missing or mismatched")
        except sqlite3.Error as exc:
            raise MigrationIsolationError("persistent migration binding unavailable") from exc

    def bind_database(self, connection):
        """Persist row guards in the restored DB, covering every writer connection.

        This adds only isolation metadata/triggers; original business rows are
        neither updated nor relabelled. There is deliberately no release method.
        """
        connection.execute("SAVEPOINT migration_isolation_install")
        try:
            self._verify_connection(connection)
            tables = set(_tables(connection))
            metadata = {"migration_isolation_meta", "migration_isolated_task_ids"}
            if tables & metadata and not metadata <= tables:
                raise MigrationIsolationError("incomplete persistent migration isolation")
            if not tables & metadata:
                connection.execute("CREATE TABLE migration_isolation_meta (id INTEGER PRIMARY KEY CHECK(id=1), manifest_sha256 TEXT NOT NULL, source_sha256 TEXT NOT NULL)")
                connection.execute("CREATE TABLE migration_isolated_task_ids (id TEXT PRIMARY KEY NOT NULL)")
                connection.execute("INSERT INTO migration_isolation_meta VALUES(1,?,?)", (self.manifest_sha256, self._document["source_database"]["sha256"]))
                connection.executemany("INSERT INTO migration_isolated_task_ids VALUES(?)", [(value,) for value in sorted(self._task_ids)])
            self._verify_metadata(connection)
            for name, statement in self._guard_statements(connection):
                existing = connection.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (name,)).fetchone()
                if existing is not None and existing[0] != statement:
                    raise MigrationIsolationError("persistent migration trigger mismatch")
                if existing is None:
                    connection.execute(statement)
            connection.execute("RELEASE migration_isolation_install")
        except BaseException:
            connection.execute("ROLLBACK TO migration_isolation_install")
            connection.execute("RELEASE migration_isolation_install")
            raise

    def task_isolated(self, task_id):
        return task_id in self._task_ids

    def _contains_old_identifier(self, value):
        if isinstance(value, str):
            return value.strip() in self._identifiers
        if isinstance(value, Mapping):
            return any(self._contains_old_identifier(key) or self._contains_old_identifier(item) for key, item in value.items())
        if isinstance(value, (list, tuple, set, frozenset)):
            return any(self._contains_old_identifier(item) for item in value)
        return False

    def check_service_call(self, name, arguments):
        if name == "clear_current_task" and set(arguments) == {"task_id"}:
            return
        if name in READ_SERVICE_METHODS:
            return
        if name not in WRITE_SERVICE_METHODS or self._contains_old_identifier(arguments):
            raise MigrationIsolationError("迁移历史任务仅供查看，旧动作保持暂停；不能继续执行或解除隔离")

    def decorate_read_result(self, name, result):
        def task_notice(task):
            if isinstance(task, dict) and task.get("task_id") in self._task_ids:
                return {**task, "migration_isolation": {
                    "read_only": True, "manifest_sha256": self.manifest_sha256,
                    "reason": "迁移历史任务仅供查看，原动作与回执保持原样",
                }}
            return task

        if name in {"list_tasks", "list_history_tasks"} and isinstance(result, list):
            return [task_notice(task) for task in result]
        if name in {"get_task_view", "get_current_task_view"} and isinstance(result, dict):
            return {**result, "task": task_notice(result.get("task"))}
        return result

    def check_http(self, request, body=b""):
        path, method = request.url.path, request.method
        if method == "OPTIONS" or not path.startswith("/api/"):
            return
        # Explicit read contracts: a new GET task endpoint is not automatically safe.
        safe_read = path in {
            "/api/tasks", "/api/tasks/current", "/api/tasks/history", "/api/services", "/api/deployment",
            "/api/session", "/api/workflow", "/api/agents", "/api/settings/models",
            "/api/studio/assistant/status", "/api/studio/assistant/jobs",
            "/api/studio/execution-groups",
            "/api/outbound/dispatches",
            "/api/public-directory",
            "/api/public-directory/link", "/api/public-directory/link/campaigns",
            "/api/operator/capabilities", "/api/operator/runs",
        } or bool(_TASK_READ.fullmatch(path) or re.fullmatch(rf"/api/artifacts/{_ID}", path)
                  or re.fullmatch(r"/api/public-directory/link/campaigns/[A-Za-z0-9_-]{1,100}", path)
                  or re.fullmatch(rf"/api/operator/runs/{_ID}", path)
                  or re.fullmatch(rf"/api/operator/runs/{_ID}/events", path)
                  or re.fullmatch(rf"/api/operator/sessions/{_ID}/messages", path)
                  or re.fullmatch(rf"/api/operator/runs/{_ID}/repairs/{_ID}", path))
        if method in {"GET", "HEAD"} and safe_read:
            return
        segments = [unquote(part) for part in path.split("/")]
        try:
            payload = json.loads(body) if body and "json" in request.headers.get("content-type", "") else None
        except (ValueError, UnicodeError, RecursionError) as exc:
            raise MigrationIsolationError("migration gate requires valid bounded JSON") from exc
        if method == "POST" and path == "/api/tasks/current/clear" and isinstance(payload, dict) and set(payload) == {"task_id"}:
            return
        if self._contains_old_identifier([segments, list(request.query_params.multi_items()), payload]):
            raise MigrationIsolationError("迁移历史任务及其操作、产物只读，不能继续旧业务")
        # Read-only discovery never resumes or mutates a ControlService task.
        # Keep the historical identifier check above and allow only this contract.
        if method == "POST" and path == "/api/supplemental-search":
            return
        if path == "/api/geo-sync/dispatch":
            raise MigrationIsolationError("批量 GEO 投递可能包含迁移历史，请使用已核对的新消息 ID")
        # These separate domains own their own contracts and never resolve an
        # implicit ControlService task; explicit old task IDs were rejected above.
        if path.startswith(("/api/assistant/", "/api/kb/", "/api/data/", "/api/geo/")):
            return
        # 运营 Agent：旧任务标识已在上面被拒绝；新交办/控制入口不恢复旧业务。
        if method == "POST" and (
            path in {
                "/api/operator/sessions",
                "/api/operator/runs",
                "/api/operator/account-readiness",
            }
            or re.fullmatch(rf"/api/operator/sessions/{_ID}/messages", path)
            or re.fullmatch(rf"/api/operator/runs/{_ID}/(?:pause|resume|takeover|cancel)", path)
            or re.fullmatch(rf"/api/operator/grants/{_ID}/revoke", path)
            or re.fullmatch(rf"/api/operator/runs/{_ID}/repairs/{_ID}/approve", path)
        ):
            return
        if method == "POST" and (path in {"/api/tasks", "/api/tasks/import-ready", "/api/sandbox/tasks", "/api/tasks/current/clear",
                                          "/api/tasks/delete-batch", "/api/studio/browser/ensure"}
                                 or _TASK_POST.fullmatch(path)
                                 or re.fullmatch(rf"/api/settings/models/{_ID}/test", path)
                                 or re.fullmatch(rf"/api/geo-sync/{_ID}/(?:dispatch|requeue)", path)):
            return
        if method == "PUT" and (
            path == "/api/settings/models"
            or re.fullmatch(rf"/api/tasks/{_ID}/geo-binding", path)
            or re.fullmatch(rf"/api/tasks/{_ID}/import-media/[a-z][a-z0-9_]{{0,31}}/(?:cover|body_image|video)", path)
        ):
            return
        if method == "DELETE" and re.fullmatch(rf"/api/tasks/{_ID}", path):
            return
        raise MigrationIsolationError("未登记的控制入口不能越过迁移历史隔离")


def guard_service_class(cls):
    """Wrap declared public methods, including direct class-method invocation."""
    for name, method in list(vars(cls).items()):
        if name.startswith("_") or not inspect.isfunction(method) or getattr(method, "_migration_guarded", False):
            continue

        def wrap(function, method_name):
            signature = inspect.signature(function)

            @wraps(function)
            def checked(self, *args, **kwargs):
                gate = getattr(self, "_migration_gate", None)
                if gate is not None:
                    bound = signature.bind(self, *args, **kwargs)
                    gate.check_service_call(method_name, {k: v for k, v in bound.arguments.items() if k != "self"})
                result = function(self, *args, **kwargs)
                return gate.decorate_read_result(method_name, result) if gate is not None else result

            checked._migration_guarded = True
            return checked

        setattr(cls, name, wrap(method, name))
    return cls


def load_migration_gate(environ=None, *, runtime_db_path):
    values = os.environ if environ is None else environ
    fields = ("TAX_AGENTS_MIGRATION_MANIFEST_PATH", "TAX_AGENTS_MIGRATION_MANIFEST_SHA256", "TAX_AGENTS_MIGRATION_SOURCE_SNAPSHOT_PATH")
    selected = [values.get(name, "").strip() for name in fields]
    if not any(selected):
        runtime = Path(runtime_db_path)
        if runtime.is_file():
            with closing(_open(_path(runtime))) as connection:
                require_database_gate(connection, None)
        return None
    if not all(selected) or not Path(selected[0]).is_absolute() or not Path(selected[2]).is_absolute():
        raise MigrationIsolationError("migration configuration must provide all explicit paths and pinned digest")
    return MigrationIsolationGate.load(selected[0], expected_sha256=selected[1], source_snapshot_path=selected[2], runtime_db_path=runtime_db_path)


def require_database_gate(connection, gate):
    if gate is None:
        if {"migration_isolation_meta", "migration_isolated_task_ids"} & set(_tables(connection)):
            raise MigrationIsolationError("persistent migration isolation requires pinned configuration")
    else:
        gate.bind_database(connection)
