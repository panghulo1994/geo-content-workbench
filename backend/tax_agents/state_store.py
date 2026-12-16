from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import hmac
import json
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Callable, Iterator, Mapping, Sequence
from uuid import uuid4

from tax_agents.migration_isolation import require_database_gate
from tax_agents.execution_groups import DEFAULT_GROUP, ExecutionGroupError, normalize_group_id


TASK_STATUSES = frozenset(
    {
        "created",
        "ready",
        "running",
        "waiting_human",
        "waiting_input",
        "needs_revision",
        "blocked",
        "completed",
        "cancelled",
    }
)
_TASK_SUMMARY_COLUMNS = (
    "task_id",
    "title",
    "user_request",
    "content_type",
    "target_platforms_json",
    "workflow_digest",
    "workflow_version",
    "status",
    "current_stage",
    "execution_epoch",
    "revision",
    "source",
    "execution_group",
    "profile_id",
    "workflow_mode",
    "skip_gates_json",
    "created_at",
    "updated_at",
    "deleted_at",
)
_TASK_SUMMARY_SELECT = ", ".join(_TASK_SUMMARY_COLUMNS)
ARTIFACT_STATUSES = frozenset(
    {"active", "superseded", "stale", "published_locked"}
)
GATE_DECISIONS = frozenset(
    {"approve", "rework", "confirm_manual_action", "reject"}
)
ACTOR_TYPES = frozenset({"user", "model", "system", "tool"})
GATE_TYPES = frozenset({"manual_review", "manual_publish", "automated"})
MANUAL_GATE_TYPES = frozenset({"manual_review", "manual_publish"})
STAGE_RUN_STATUSES = frozenset(
    {"running", "succeeded", "failed", "blocked", "expired", "in_doubt"}
)
TOOL_OPERATION_STATUSES = frozenset(
    {"prepared", "executing", "applied", "reconciled", "blocked"}
)
SQLITE_INTEGER_MAX = (1 << 63) - 1
GATE_INSTANCE_STATUSES = frozenset({"open", "resolved", "cancelled"})
CHANGE_SCOPES = frozenset(
    {
        "current_field",
        "current_artifact",
        "current_task",
        "account_preference",
        "formal_workflow",
    }
)
CHANGE_STATUSES = frozenset(
    {"pending", "approved", "applied", "rejected", "cancelled"}
)
PROTECTED_CHANGE_SCOPES = frozenset({"account_preference", "formal_workflow"})
CHANGE_TARGET_KIND_BY_SCOPE = {
    "current_field": "field",
    "current_artifact": "artifact",
    "current_task": "task",
    "account_preference": "account_preference",
    "formal_workflow": "formal_workflow",
}
CHANGE_TRANSITIONS = {
    "pending": frozenset({"approved", "rejected", "cancelled"}),
    "approved": frozenset({"applied"}),
    "applied": frozenset(),
    "rejected": frozenset(),
    "cancelled": frozenset(),
}
SENSITIVE_FIELD_NAMES = frozenset(
    {
        "api_key",
        "access_token",
        "token",
        "password",
        "client_secret",
        "authorization",
        "cookie",
        "private_key",
    }
)

_SECRET_PATTERNS = (
    re.compile(
        r"-----BEGIN [^-\r\n]*PRIVATE KEY-----.*?"
        r"-----END [^-\r\n]*PRIVATE KEY-----",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(r"(?i)([?&]access_token=)[^&#\s\"']+"),
    re.compile(r"(?i)\bBearer\s+[^\s,;]+"),
    re.compile(r"(?i)\bBasic\s+[A-Za-z0-9+/._=-]+"),
    re.compile(r"(?i)\bsk-[A-Za-z0-9_-]{8,}\b"),
    re.compile(
        r"(?i)(?<![A-Za-z0-9])[\"']?(?:[A-Za-z0-9]+[_-])?"
        r"api[-_ ]?key[\"']?\s*(?:[:=]|\bis\b)\s*[\"']?[^\s\"',;}]+"
    ),
    re.compile(
        r"(?i)(?<![A-Za-z0-9])[\"']?(?:[A-Za-z0-9]+[_-])?"
        r"private[-_ ]?key[\"']?\s*[:=]\s*[\"']?[^\s\"',;}]+"
    ),
)


_utc_now_lock = threading.Lock()
_last_utc_instant: datetime | None = None


def _utc_now() -> str:
    global _last_utc_instant
    instant = datetime.now(timezone.utc)
    with _utc_now_lock:
        if _last_utc_instant is not None and instant <= _last_utc_instant:
            instant = _last_utc_instant + timedelta(microseconds=1)
        _last_utc_instant = instant
    return instant.isoformat(timespec="microseconds").replace(
        "+00:00", "Z"
    )


def _utc_from_timestamp(value: float) -> str:
    return datetime.fromtimestamp(value, timezone.utc).isoformat(
        timespec="microseconds"
    ).replace("+00:00", "Z")


def _new_id() -> str:
    return str(uuid4())


def _require_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} 必须是非空字符串")
    return value.strip()


def _validate_json_keys(value: Any, field: str) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError(f"{field} JSON 对象的键必须是字符串")
            _validate_json_keys(item, field)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _validate_json_keys(item, field)


def _json_dumps(value: Any, field: str) -> str:
    try:
        _validate_json_keys(value, field)
        return json.dumps(
            _redact_value(value),
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        )
    except (RecursionError, TypeError, ValueError) as exc:
        raise ValueError(f"{field} 必须是严格有效的 JSON：{exc}") from exc


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"不允许 JSON 非有限数：{value}")


def _json_loads(value: Any, field: str) -> Any:
    if not isinstance(value, str):
        raise ValueError(f"数据库字段 {field} 不是 JSON 字符串")
    try:
        parsed = json.loads(value, parse_constant=_reject_json_constant)
        _validate_json_keys(parsed, field)
        return parsed
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise ValueError(f"数据库字段 {field} 包含无效 JSON") from exc


def _require_string_sequence(
    value: Any, field: str, *, allow_empty: bool
) -> list[str]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValueError(f"{field} 必须是字符串数组")
    result: list[str] = []
    for item in value:
        result.append(_require_text(item, f"{field} 中的项"))
    if not allow_empty and not result:
        raise ValueError(f"{field} 必须是非空数组")
    if len(result) != len(set(result)):
        raise ValueError(f"{field} 不得包含重复项")
    return result


def _require_target_refs(value: Any, expected_kind: str) -> list[dict[str, Any]]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValueError("target_refs 必须是结构化对象数组")
    if not value:
        raise ValueError("target_refs 必须是非空结构化对象数组")
    normalized: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for index, reference in enumerate(value):
        if not isinstance(reference, dict):
            raise ValueError(f"target_refs[{index}] 必须是包含 kind/id 的对象")
        if "kind" not in reference or "id" not in reference:
            raise ValueError(f"target_refs[{index}] 必须包含 kind 和 id")
        kind = _require_text(reference["kind"], f"target_refs[{index}].kind")
        target_id = _require_text(reference["id"], f"target_refs[{index}].id")
        if kind != expected_kind:
            raise ValueError(
                f"target_refs[{index}].kind 必须与 scope 一致：{expected_kind}"
            )
        identity = (kind, target_id)
        if identity in seen:
            raise ValueError(f"target_refs 不得包含重复引用：{identity}")
        seen.add(identity)
        normalized_reference = dict(reference)
        normalized_reference["kind"] = kind
        normalized_reference["id"] = target_id
        normalized.append(normalized_reference)
    _json_dumps(normalized, "change_request.target_refs")
    return normalized


def _redact_text(value: str) -> str:
    redacted = _SECRET_PATTERNS[0].sub("[REDACTED PRIVATE KEY]", value)
    redacted = _SECRET_PATTERNS[1].sub(r"\1[REDACTED]", redacted)
    redacted = _SECRET_PATTERNS[2].sub("Bearer [REDACTED]", redacted)
    redacted = _SECRET_PATTERNS[3].sub("Basic [REDACTED]", redacted)
    redacted = _SECRET_PATTERNS[4].sub("sk-[REDACTED]", redacted)
    redacted = _SECRET_PATTERNS[5].sub("API_KEY=[REDACTED]", redacted)
    redacted = _SECRET_PATTERNS[6].sub("private_key=[REDACTED]", redacted)
    return redacted


def _normalize_field_name(value: str) -> str:
    snake_case = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", value)
    return re.sub(r"[^a-zA-Z0-9]+", "_", snake_case).strip("_").casefold()


def _is_sensitive_field(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    normalized = _normalize_field_name(value)
    return normalized in SENSITIVE_FIELD_NAMES or any(
        normalized.endswith(f"_{field}") for field in SENSITIVE_FIELD_NAMES
    )


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, tuple):
        return [_redact_value(item) for item in value]
    if isinstance(value, dict):
        return {
            key: "[REDACTED]" if _is_sensitive_field(key) else _redact_value(item)
            for key, item in value.items()
        }
    return value


@dataclass(frozen=True, slots=True)
class ActorContext:
    actor_id: str
    actor_type: str
    issued_at: int
    nonce: str
    signature: str = field(repr=False)


class ActorAuthority:
    def __init__(
        self,
        secret: bytes,
        *,
        ttl_seconds: int = 300,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not isinstance(secret, bytes) or len(secret) < 32:
            raise ValueError("ActorAuthority secret 必须是至少 32 字节")
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or ttl_seconds < 1:
            raise ValueError("ttl_seconds 必须是正整数")
        if not callable(clock):
            raise ValueError("clock 必须可调用")
        self._secret = secret
        self._ttl_seconds = ttl_seconds
        self._clock = clock

    @staticmethod
    def _payload(
        actor_id: str, actor_type: str, issued_at: int, nonce: str
    ) -> bytes:
        return json.dumps(
            {
                "actor_id": actor_id,
                "actor_type": actor_type,
                "issued_at": issued_at,
                "nonce": nonce,
            },
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")

    def _sign(
        self, actor_id: str, actor_type: str, issued_at: int, nonce: str
    ) -> str:
        payload = self._payload(actor_id, actor_type, issued_at, nonce)
        return hmac.new(self._secret, payload, sha256).hexdigest()

    def issue(self, actor_id: str, actor_type: str) -> ActorContext:
        actor_id = _require_text(actor_id, "actor_id")
        if actor_type not in ACTOR_TYPES:
            raise ValueError(f"actor_type 无效：{actor_type!r}")
        issued_at = int(self._clock())
        nonce = uuid4().hex
        return ActorContext(
            actor_id=actor_id,
            actor_type=actor_type,
            issued_at=issued_at,
            nonce=nonce,
            signature=self._sign(actor_id, actor_type, issued_at, nonce),
        )

    def verify(self, context: ActorContext) -> bool:
        if not isinstance(context, ActorContext):
            return False
        try:
            if (
                not isinstance(context.actor_id, str)
                or not context.actor_id.strip()
                or not isinstance(context.actor_type, str)
                or context.actor_type not in ACTOR_TYPES
                or isinstance(context.issued_at, bool)
                or not isinstance(context.issued_at, int)
                or not isinstance(context.nonce, str)
                or not context.nonce
                or not isinstance(context.signature, str)
                or re.fullmatch(r"[0-9a-fA-F]{64}", context.signature) is None
            ):
                return False
            now = int(self._clock())
            if (
                context.issued_at > now + 5
                or now - context.issued_at > self._ttl_seconds
            ):
                return False
            expected = self._sign(
                context.actor_id,
                context.actor_type,
                context.issued_at,
                context.nonce,
            )
            return hmac.compare_digest(context.signature.casefold(), expected)
        except Exception:
            return False


class StateStore:
    def __init__(
        self,
        db_path: Path,
        artifact_root: Path | None = None,
        *,
        actor_authority: ActorAuthority | None = None,
        migration_gate: Any | None = None,
    ) -> None:
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        root = Path(artifact_root) if artifact_root is not None else self.db_path.parent / "artifacts"
        root.mkdir(parents=True, exist_ok=True)
        self.artifact_root = root.resolve(strict=True)
        if actor_authority is not None and not isinstance(
            actor_authority, ActorAuthority
        ):
            raise ValueError("actor_authority 必须是 ActorAuthority")
        self._actor_verifier = (
            None if actor_authority is None else actor_authority.verify
        )
        self._lock = threading.RLock()
        self._transaction_state = threading.local()
        self._closed = False
        self._connection = sqlite3.connect(
            str(self.db_path),
            timeout=5.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._connection.row_factory = sqlite3.Row
        self._migration_gate = migration_gate
        try:
            with self._lock:
                require_database_gate(self._connection, migration_gate)
                self._connection.execute("PRAGMA foreign_keys = ON")
                self._connection.execute("PRAGMA busy_timeout = 5000")
                self._connection.execute("PRAGMA journal_mode = WAL")
                self._connection.execute("PRAGMA synchronous = NORMAL")
                self._initialize_schema()
                if migration_gate is not None:
                    migration_gate.bind_database(self._connection)
        except Exception:
            self._connection.close()
            self._closed = True
            raise

    def _execute_schema_script(self, script: str) -> None:
        # executescript() commits any existing transaction. Execute complete SQL
        # statements ourselves so trigger bodies and their replacement are atomic.
        with self._write_transaction() as connection:
            statement = ""
            for line in script.splitlines(keepends=True):
                statement += line
                if sqlite3.complete_statement(statement):
                    connection.execute(statement)
                    statement = ""
            if statement.strip():
                raise ValueError("数据库迁移 SQL 不完整")

    def _initialize_schema(self) -> None:
        self._execute_schema_script(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                task_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                user_request TEXT NOT NULL,
                content_type TEXT NOT NULL,
                target_platforms_json TEXT NOT NULL,
                workflow_snapshot_json TEXT NOT NULL,
                workflow_digest TEXT NOT NULL,
                workflow_version TEXT NOT NULL,
                status TEXT NOT NULL CHECK (
                    status IN (
                        'created', 'ready', 'running', 'waiting_human',
                        'waiting_input', 'needs_revision',
                        'blocked', 'completed', 'cancelled'
                    )
                ),
                current_stage TEXT NOT NULL,
                execution_epoch INTEGER NOT NULL DEFAULT 1 CHECK (execution_epoch >= 1),
                revision INTEGER NOT NULL CHECK (revision >= 1),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                deleted_at TEXT,
                profile_id TEXT NOT NULL DEFAULT 'general',
                workflow_mode TEXT NOT NULL DEFAULT 'standard',
                skip_gates_json TEXT NOT NULL DEFAULT '[]'
            );

            CREATE TABLE IF NOT EXISTS workspace_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                current_task_id TEXT REFERENCES tasks(task_id) ON DELETE RESTRICT,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS artifacts (
                artifact_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
                artifact_type TEXT NOT NULL,
                version INTEGER NOT NULL CHECK (version >= 1),
                content_json TEXT,
                path TEXT,
                content_hash TEXT NOT NULL,
                producer_stage TEXT NOT NULL,
                producer_agent TEXT NOT NULL,
                status TEXT NOT NULL CHECK (
                    status IN ('active', 'superseded', 'stale', 'published_locked')
                ),
                gate_decision_id TEXT REFERENCES gate_decisions(decision_id) ON DELETE RESTRICT,
                parent_ids_json TEXT NOT NULL,
                evidence_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(task_id, artifact_type, version),
                CHECK(content_json IS NOT NULL OR path IS NOT NULL),
                CHECK(status <> 'published_locked' OR gate_decision_id IS NOT NULL),
                CHECK(status = 'published_locked' OR gate_decision_id IS NULL)
            );

            CREATE UNIQUE INDEX IF NOT EXISTS artifacts_one_active_per_type
            ON artifacts(task_id, artifact_type)
            WHERE status = 'active';

            CREATE INDEX IF NOT EXISTS artifacts_task_type_version
            ON artifacts(task_id, artifact_type, version);

            CREATE TABLE IF NOT EXISTS events (
                event_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
                sequence INTEGER NOT NULL CHECK (sequence >= 1),
                event_type TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                actor TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(task_id, sequence)
            );

            CREATE TABLE IF NOT EXISTS stage_attempts (
                attempt_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
                stage_id TEXT NOT NULL,
                attempt_number INTEGER NOT NULL CHECK (attempt_number >= 1),
                error_fingerprint TEXT,
                outcome TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(task_id, stage_id, attempt_number)
            );

            CREATE INDEX IF NOT EXISTS stage_attempts_fingerprint
            ON stage_attempts(task_id, error_fingerprint);

            CREATE TABLE IF NOT EXISTS stage_runs (
                stage_run_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
                stage_id TEXT NOT NULL,
                execution_epoch INTEGER NOT NULL CHECK (execution_epoch >= 1),
                task_execution_epoch INTEGER NOT NULL DEFAULT 1 CHECK (task_execution_epoch >= 1),
                attempt_number INTEGER NOT NULL CHECK (attempt_number >= 1),
                idempotency_key TEXT NOT NULL,
                lease_owner TEXT NOT NULL,
                claim_key TEXT,
                lease_expires_at TEXT NOT NULL,
                status TEXT NOT NULL CHECK (
                    status IN (
                        'running', 'succeeded', 'failed',
                        'blocked', 'expired', 'in_doubt'
                    )
                ),
                output_artifact_ids_json TEXT NOT NULL,
                error_fingerprint TEXT,
                error_json TEXT,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                UNIQUE(task_id, stage_id, execution_epoch, attempt_number),
                UNIQUE(task_id, stage_id, execution_epoch, idempotency_key),
                CHECK(
                    (status = 'running' AND finished_at IS NULL)
                    OR (status <> 'running' AND finished_at IS NOT NULL)
                )
            );

            CREATE UNIQUE INDEX IF NOT EXISTS stage_runs_one_running_per_epoch
            ON stage_runs(task_id, stage_id, execution_epoch)
            WHERE status = 'running';

            CREATE INDEX IF NOT EXISTS stage_runs_recoverable
            ON stage_runs(task_id, status, lease_expires_at);

            CREATE TABLE IF NOT EXISTS tool_operations (
                operation_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
                stage_id TEXT NOT NULL,
                operation_key TEXT NOT NULL UNIQUE,
                input_artifact_id TEXT NOT NULL REFERENCES artifacts(artifact_id) ON DELETE RESTRICT,
                input_content_hash TEXT NOT NULL,
                actor TEXT NOT NULL,
                status TEXT NOT NULL CHECK (
                    status IN ('prepared', 'executing', 'applied', 'reconciled', 'blocked')
                ),
                request_json TEXT NOT NULL,
                receipt_json TEXT,
                probe_json TEXT,
                error_json TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS tool_operations_task_stage
            ON tool_operations(task_id, stage_id, created_at);

            CREATE TABLE IF NOT EXISTS gate_instances (
                gate_instance_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
                gate_id TEXT NOT NULL,
                stage_id TEXT NOT NULL,
                execution_epoch INTEGER NOT NULL CHECK (execution_epoch >= 1),
                status TEXT NOT NULL CHECK (
                    status IN ('open', 'resolved', 'cancelled')
                ),
                required_artifact_ids_json TEXT NOT NULL,
                required_artifacts_json TEXT NOT NULL,
                decision_id TEXT REFERENCES gate_decisions(decision_id) ON DELETE RESTRICT,
                opened_at TEXT NOT NULL,
                resolved_at TEXT,
                CHECK(
                    (status = 'resolved'
                     AND decision_id IS NOT NULL AND resolved_at IS NOT NULL)
                    OR
                    (status <> 'resolved'
                     AND decision_id IS NULL AND resolved_at IS NULL)
                )
            );

            CREATE UNIQUE INDEX IF NOT EXISTS gate_instances_one_open_per_epoch
            ON gate_instances(task_id, stage_id, execution_epoch)
            WHERE status = 'open';

            CREATE TABLE IF NOT EXISTS errors (
                error_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
                category TEXT NOT NULL,
                code TEXT NOT NULL,
                severity TEXT NOT NULL,
                stage_id TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                message TEXT NOT NULL,
                retryable INTEGER NOT NULL CHECK (retryable IN (0, 1)),
                idempotent INTEGER NOT NULL CHECK (idempotent IN (0, 1)),
                evidence_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS gate_decisions (
                decision_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
                gate_id TEXT NOT NULL,
                decision TEXT NOT NULL CHECK (
                    decision IN ('approve', 'rework', 'confirm_manual_action', 'reject')
                ),
                actor TEXT NOT NULL,
                actor_type TEXT NOT NULL CHECK (
                    actor_type IN ('user', 'model', 'system', 'tool')
                ),
                gate_type TEXT NOT NULL CHECK (
                    gate_type IN ('manual_review', 'manual_publish', 'automated')
                ),
                evidence_json TEXT NOT NULL,
                impact_preview_json TEXT,
                created_at TEXT NOT NULL,
                CHECK(
                    gate_type <> 'manual_publish'
                    OR (decision = 'confirm_manual_action' AND actor_type = 'user')
                )
            );

            CREATE TABLE IF NOT EXISTS change_requests (
                change_request_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
                scope TEXT NOT NULL CHECK (
                    scope IN (
                        'current_field', 'current_artifact', 'current_task',
                        'account_preference', 'formal_workflow'
                    )
                ),
                target_kind TEXT NOT NULL CHECK (
                    target_kind IN (
                        'field', 'artifact', 'task',
                        'account_preference', 'formal_workflow'
                    )
                ),
                target_refs_json TEXT NOT NULL,
                instruction TEXT NOT NULL,
                allowed_fields_json TEXT NOT NULL,
                protected_fields_json TEXT NOT NULL,
                impact_preview_json TEXT,
                source TEXT NOT NULL,
                status TEXT NOT NULL CHECK (
                    status IN ('pending', 'approved', 'applied', 'rejected', 'cancelled')
                ),
                approved_by TEXT,
                approved_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                CHECK(
                    (scope = 'current_field' AND target_kind = 'field')
                    OR (scope = 'current_artifact' AND target_kind = 'artifact')
                    OR (scope = 'current_task' AND target_kind = 'task')
                    OR (
                        scope = 'account_preference'
                        AND target_kind = 'account_preference'
                    )
                    OR (
                        scope = 'formal_workflow'
                        AND target_kind = 'formal_workflow'
                    )
                ),
                CHECK(
                    (status IN ('approved', 'applied')
                     AND approved_by IS NOT NULL AND approved_at IS NOT NULL)
                    OR
                    (status NOT IN ('approved', 'applied')
                     AND approved_by IS NULL AND approved_at IS NULL)
                )
            );

            CREATE TRIGGER IF NOT EXISTS tasks_workflow_pin
            BEFORE UPDATE OF workflow_snapshot_json, workflow_digest, workflow_version ON tasks
            BEGIN
                SELECT RAISE(ABORT, 'workflow snapshot is pinned');
            END;

            CREATE TRIGGER IF NOT EXISTS artifacts_immutable_fields
            BEFORE UPDATE OF
                artifact_id, task_id, artifact_type, version, content_json, path,
                content_hash, producer_stage, producer_agent, parent_ids_json,
                evidence_json, created_at
            ON artifacts
            BEGIN
                SELECT RAISE(ABORT, 'artifact versions are immutable');
            END;

            CREATE TRIGGER IF NOT EXISTS artifacts_locked_status
            BEFORE UPDATE OF status ON artifacts
            WHEN OLD.status = 'published_locked' AND NEW.status <> OLD.status
            BEGIN
                SELECT RAISE(ABORT, 'published artifact is locked');
            END;

            CREATE TRIGGER IF NOT EXISTS artifacts_gate_decision_once
            BEFORE UPDATE OF gate_decision_id ON artifacts
            WHEN OLD.gate_decision_id IS NOT NULL
                 OR NEW.gate_decision_id IS NULL
                 OR NEW.status <> 'published_locked'
            BEGIN
                SELECT RAISE(ABORT, 'artifact gate decision is immutable');
            END;

            CREATE TRIGGER IF NOT EXISTS artifacts_publish_gate_insert
            BEFORE INSERT ON artifacts
            WHEN NEW.status = 'published_locked' AND NOT EXISTS (
                SELECT 1 FROM gate_decisions AS gate
                WHERE gate.decision_id = NEW.gate_decision_id
                  AND gate.task_id = NEW.task_id
                  AND gate.gate_type = 'manual_publish'
                  AND gate.actor_type = 'user'
                  AND gate.decision = 'confirm_manual_action'
            )
            BEGIN
                SELECT RAISE(ABORT, 'valid manual publish confirmation required');
            END;

            CREATE TRIGGER IF NOT EXISTS artifacts_publish_gate_update
            BEFORE UPDATE OF status, gate_decision_id ON artifacts
            WHEN NEW.status = 'published_locked' AND NOT EXISTS (
                SELECT 1 FROM gate_decisions AS gate
                WHERE gate.decision_id = NEW.gate_decision_id
                  AND gate.task_id = NEW.task_id
                  AND gate.gate_type = 'manual_publish'
                  AND gate.actor_type = 'user'
                  AND gate.decision = 'confirm_manual_action'
            )
            BEGIN
                SELECT RAISE(ABORT, 'valid manual publish confirmation required');
            END;

            CREATE TRIGGER IF NOT EXISTS artifacts_no_delete
            BEFORE DELETE ON artifacts
            BEGIN
                SELECT RAISE(ABORT, 'artifact versions cannot be deleted');
            END;

            CREATE TRIGGER IF NOT EXISTS events_no_update
            BEFORE UPDATE ON events
            BEGIN
                SELECT RAISE(ABORT, 'events are append-only');
            END;

            CREATE TRIGGER IF NOT EXISTS events_no_delete
            BEFORE DELETE ON events
            BEGIN
                SELECT RAISE(ABORT, 'events are append-only');
            END;

            CREATE TRIGGER IF NOT EXISTS gate_decisions_no_update
            BEFORE UPDATE ON gate_decisions
            BEGIN
                SELECT RAISE(ABORT, 'gate decisions are immutable');
            END;

            CREATE TRIGGER IF NOT EXISTS gate_decisions_no_delete
            BEFORE DELETE ON gate_decisions
            BEGIN
                SELECT RAISE(ABORT, 'gate decisions are immutable');
            END;

            CREATE TRIGGER IF NOT EXISTS change_requests_status_transition
            BEFORE UPDATE OF status ON change_requests
            WHEN NEW.status <> OLD.status AND NOT (
                (OLD.status = 'pending' AND NEW.status IN ('approved', 'rejected', 'cancelled'))
                OR (OLD.status = 'approved' AND NEW.status = 'applied')
            )
            BEGIN
                SELECT RAISE(ABORT, 'invalid change request status transition');
            END;

            CREATE TRIGGER IF NOT EXISTS tool_operations_immutable_binding
            BEFORE UPDATE OF
                operation_id, task_id, stage_id, operation_key,
                input_artifact_id, input_content_hash, actor,
                request_json, created_at
            ON tool_operations
            BEGIN
                SELECT RAISE(ABORT, 'tool operation binding is immutable');
            END;

            CREATE TRIGGER IF NOT EXISTS tool_operations_status_transition
            BEFORE UPDATE OF status ON tool_operations
            WHEN NEW.status <> OLD.status AND NOT (
                (OLD.status = 'prepared' AND NEW.status IN ('executing', 'reconciled', 'blocked'))
                OR
                (OLD.status = 'executing' AND NEW.status IN ('applied', 'reconciled', 'blocked'))
                OR
                (OLD.status = 'blocked' AND NEW.status = 'prepared')
            )
            BEGIN
                SELECT RAISE(ABORT, 'invalid tool operation status transition');
            END;

            CREATE TRIGGER IF NOT EXISTS tool_operations_terminal_lock
            BEFORE UPDATE ON tool_operations
            WHEN OLD.status IN ('applied', 'reconciled')
               OR (OLD.status = 'blocked' AND NEW.status <> 'prepared')
            BEGIN
                SELECT RAISE(ABORT, 'terminal tool operation is immutable');
            END;

            CREATE TRIGGER IF NOT EXISTS tool_operations_no_delete
            BEFORE DELETE ON tool_operations
            BEGIN
                SELECT RAISE(ABORT, 'tool operations are append-only');
            END;
            """
        )
        # 已有库的 IF NOT EXISTS 触发器不会自动更新，这里强制重建允许
        # pre-write blocked → prepared 重开。
        self._execute_schema_script(
            """
            DROP TRIGGER IF EXISTS tool_operations_status_transition;
            DROP TRIGGER IF EXISTS tool_operations_terminal_lock;
            CREATE TRIGGER tool_operations_status_transition
            BEFORE UPDATE OF status ON tool_operations
            WHEN NEW.status <> OLD.status AND NOT (
                (OLD.status = 'prepared' AND NEW.status IN ('executing', 'reconciled', 'blocked'))
                OR
                (OLD.status = 'executing' AND NEW.status IN ('applied', 'reconciled', 'blocked'))
                OR
                (OLD.status = 'blocked' AND NEW.status = 'prepared')
            )
            BEGIN
                SELECT RAISE(ABORT, 'invalid tool operation status transition');
            END;
            CREATE TRIGGER tool_operations_terminal_lock
            BEFORE UPDATE ON tool_operations
            WHEN OLD.status IN ('applied', 'reconciled')
               OR (OLD.status = 'blocked' AND NEW.status <> 'prepared')
            BEGIN
                SELECT RAISE(ABORT, 'terminal tool operation is immutable');
            END;
            """
        )
        # The durable quarantine is installed before schema initialization. All
        # backfills must exclude its task IDs, including newly added columns.
        has_migration_isolation = self._connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='migration_isolated_task_ids'"
        ).fetchone() is not None
        migration_filter = (
            " AND task_id NOT IN (SELECT id FROM migration_isolated_task_ids)"
            if has_migration_isolation else ""
        )
        task_columns = {
            row["name"]
            for row in self._connection.execute("PRAGMA table_info(tasks)").fetchall()
        }
        if "execution_epoch" not in task_columns:
            self._connection.execute(
                "ALTER TABLE tasks ADD COLUMN execution_epoch "
                "INTEGER NOT NULL DEFAULT 1 CHECK (execution_epoch >= 1)"
            )
        if "deleted_at" not in task_columns:
            self._connection.execute("ALTER TABLE tasks ADD COLUMN deleted_at TEXT")
        if "source" not in task_columns:
            self._connection.execute(
                "ALTER TABLE tasks ADD COLUMN source TEXT NOT NULL DEFAULT 'tax'"
            )
        if "execution_group" not in task_columns:
            self._connection.execute("ALTER TABLE tasks ADD COLUMN execution_group TEXT")
        # Also finish an interrupted migration whose ADD COLUMN already committed.
        self._connection.execute(
            "UPDATE tasks SET execution_group = ? WHERE execution_group IS NULL" + migration_filter,
            (DEFAULT_GROUP,),
        )
        if "profile_id" not in task_columns:
            self._connection.execute(
                "ALTER TABLE tasks ADD COLUMN profile_id TEXT NOT NULL DEFAULT 'general'"
            )
        else:
            self._connection.execute(
                "UPDATE tasks SET profile_id = 'general' "
                "WHERE profile_id IS NULL OR profile_id = ''"
                + migration_filter
            )
        if "workflow_mode" not in task_columns:
            self._connection.execute(
                "ALTER TABLE tasks ADD COLUMN workflow_mode TEXT NOT NULL DEFAULT 'standard'"
            )
        if "skip_gates_json" not in task_columns:
            self._connection.execute(
                "ALTER TABLE tasks ADD COLUMN skip_gates_json TEXT NOT NULL DEFAULT '[]'"
            )
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS enterprise_geo_baselines (
                baseline_id TEXT PRIMARY KEY,
                profile_id TEXT NOT NULL,
                snapshot_json TEXT NOT NULL,
                snapshot_sha256 TEXT NOT NULL,
                frozen_at TEXT NOT NULL
            )
            """
        )
        stage_columns = {
            row["name"] for row in self._connection.execute("PRAGMA table_info(stage_runs)")
        }
        stage_migration_filter = (
            " WHERE task_id NOT IN (SELECT id FROM migration_isolated_task_ids)"
            if has_migration_isolation else ""
        )
        if "task_execution_epoch" not in stage_columns:
            with self._write_transaction() as connection:
                connection.execute(
                    "ALTER TABLE stage_runs ADD COLUMN task_execution_epoch "
                    "INTEGER NOT NULL DEFAULT 1 CHECK (task_execution_epoch >= 1)"
                )
                connection.execute(
                    "UPDATE stage_runs SET task_execution_epoch = "
                    "MIN(execution_epoch, (SELECT execution_epoch FROM tasks WHERE tasks.task_id = stage_runs.task_id))"
                    + stage_migration_filter
                )
        if "claim_key" not in stage_columns:
            with self._write_transaction() as connection:
                connection.execute("ALTER TABLE stage_runs ADD COLUMN claim_key TEXT")
                connection.execute(
                    "UPDATE stage_runs SET claim_key = idempotency_key"
                    + stage_migration_filter
                )
        # Capture old rows before startup recovery can mutate lease history.
        self._initialize_timing_ledger()
        timestamp = _utc_now()
        workspace_state_insert = self._connection.execute(
            "INSERT OR IGNORE INTO workspace_state (id, current_task_id, updated_at) "
            "VALUES (1, NULL, ?)",
            (timestamp,),
        )
        workspace_state_created = workspace_state_insert.rowcount == 1
        # 启动时清理幽灵租约：将上次进程中断遗留的 running 状态 stage_run 标记为 expired
        self._connection.execute(
            """
            UPDATE stage_runs SET status = 'expired', finished_at = ?
            WHERE status = 'running' AND lease_expires_at <= ?
            """ + migration_filter,
            (timestamp, timestamp),
        )
        # 当前任务若已被软删除，清空指针
        self._connection.execute(
            """
            UPDATE workspace_state
            SET current_task_id = NULL,
                updated_at = ?
            WHERE id = 1
              AND current_task_id IS NOT NULL
              AND EXISTS (
                    SELECT 1
                    FROM tasks
                    WHERE tasks.task_id = workspace_state.current_task_id
                      AND tasks.deleted_at IS NOT NULL
              )
            """,
            (timestamp,),
        )
        # 仅为缺少 workspace_state 的旧数据库补一次当前任务；显式停放后的 NULL 必须保留。
        if workspace_state_created:
            self._connection.execute(
                """
                UPDATE workspace_state
                SET current_task_id = (
                        SELECT task_id
                        FROM tasks
                        WHERE deleted_at IS NULL
                          AND status NOT IN ('completed', 'cancelled', 'waiting_human')
                        ORDER BY updated_at DESC, created_at DESC, task_id DESC
                        LIMIT 1
                    ),
                    updated_at = ?
                WHERE id = 1
                  AND current_task_id IS NULL
                  AND EXISTS (
                      SELECT 1 FROM tasks
                      WHERE deleted_at IS NULL
                        AND status NOT IN ('completed', 'cancelled', 'waiting_human')
                  )
                """,
                (timestamp,),
            )
        self._migrate_gate_decisions_delegation()

    def _migrate_gate_decisions_delegation(self) -> None:
        """Allow explicitly delegated tool gate decisions while preserving history.

        旧库的 gate_decisions 有一个 CHECK：manual_review/manual_publish 的
        approve/confirm 只能由 actor_type='user' 记录。显式委派需要 tool 身份，
        因此在不改行、不改列的前提下重建表，移除这一条 DB 级限制；人工门禁的
        身份规则仍由 record_gate_decision 在 Python 层强制执行。
        """
        row = self._connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'gate_decisions'"
        ).fetchone()
        if row is None or "gate_type NOT IN ('manual_review'" not in (row["sql"] or ""):
            return
        self._connection.execute("PRAGMA foreign_keys = OFF")
        self._connection.execute("PRAGMA legacy_alter_table = ON")
        try:
            with self._write_transaction() as connection:
                connection.execute(
                    """
                    CREATE TABLE gate_decisions_delegated (
                        decision_id TEXT PRIMARY KEY,
                        task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
                        gate_id TEXT NOT NULL,
                        decision TEXT NOT NULL CHECK (
                            decision IN ('approve', 'rework', 'confirm_manual_action', 'reject')
                        ),
                        actor TEXT NOT NULL,
                        actor_type TEXT NOT NULL CHECK (
                            actor_type IN ('user', 'model', 'system', 'tool')
                        ),
                        gate_type TEXT NOT NULL CHECK (
                            gate_type IN ('manual_review', 'manual_publish', 'automated')
                        ),
                        evidence_json TEXT NOT NULL,
                        impact_preview_json TEXT,
                        created_at TEXT NOT NULL,
                        CHECK(
                            gate_type <> 'manual_publish'
                            OR (
                                decision = 'confirm_manual_action'
                                AND actor_type = 'user'
                            )
                        )
                    )
                    """
                )
                connection.execute(
                    """
                    INSERT INTO gate_decisions_delegated(
                        decision_id, task_id, gate_id, decision, actor,
                        actor_type, gate_type, evidence_json,
                        impact_preview_json, created_at
                    )
                    SELECT
                        decision_id, task_id, gate_id, decision, actor,
                        actor_type, gate_type, evidence_json,
                        impact_preview_json, created_at
                    FROM gate_decisions
                    """
                )
                connection.execute("DROP TABLE gate_decisions")
                connection.execute(
                    "ALTER TABLE gate_decisions_delegated RENAME TO gate_decisions"
                )
                violations = [
                    item
                    for item in connection.execute("PRAGMA foreign_key_check")
                    if item["parent"] == "gate_decisions"
                ]
                if violations:
                    raise ValueError("gate_decisions 委派迁移外键校验失败")
        finally:
            self._connection.execute("PRAGMA legacy_alter_table = OFF")
            self._connection.execute("PRAGMA foreign_keys = ON")

    def _initialize_timing_ledger(self) -> None:
        """Journal timing transitions in the same transaction as their source write.

        Baselines preserve only surviving evidence. In particular a previously
        overwritten lease or cancelled legacy gate has no invented end timestamp.
        Lease renewal and unrelated task metadata updates intentionally stay quiet.
        """
        specs = (
            ("tasks", "task", "task_id",
             ("task_id", "status", "current_stage", "execution_epoch", "created_at", "updated_at", "deleted_at"),
             ("status", "current_stage", "execution_epoch", "deleted_at")),
            ("stage_runs", "stage_run", "stage_run_id",
             ("stage_run_id", "task_id", "stage_id", "execution_epoch", "attempt_number", "status",
              "started_at", "finished_at", "lease_expires_at", "lease_owner"),
             ("status", "started_at", "finished_at", "execution_epoch", "attempt_number", "lease_owner")),
            ("gate_instances", "gate", "gate_instance_id",
             ("gate_instance_id", "task_id", "gate_id", "stage_id", "execution_epoch", "status", "opened_at", "resolved_at"),
             ("status", "opened_at", "resolved_at", "execution_epoch")),
        )
        with self._write_transaction() as connection:
            # Table creation, baseline and triggers commit together. Its presence
            # is the migration marker, avoiding a full history scan on reconnect.
            initialize_baseline = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='timing_ledger'"
            ).fetchone() is None
            connection.execute("""
                CREATE TABLE IF NOT EXISTS timing_ledger (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    entity_type TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    source TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    data_json TEXT NOT NULL
                )
            """)
            connection.execute("CREATE INDEX IF NOT EXISTS timing_ledger_task ON timing_ledger(task_id, sequence)")
            connection.execute("CREATE INDEX IF NOT EXISTS timing_ledger_entity ON timing_ledger(entity_type, entity_id)")
            for operation in ("UPDATE", "DELETE"):
                connection.execute(f"""
                    CREATE TRIGGER IF NOT EXISTS timing_ledger_no_{operation.lower()}
                    BEFORE {operation} ON timing_ledger BEGIN
                        SELECT RAISE(ABORT, 'timing ledger is append-only');
                    END
                """)
            for table, kind, identity, fields, watched in specs:
                def snapshot(prefix: str) -> str:
                    return "json_object(" + ", ".join(f"'{field}', {prefix}.{field}" for field in fields) + ")"

                # Existing source timestamps remain unchanged.
                if initialize_baseline:
                    connection.execute(f"""
                        INSERT INTO timing_ledger(task_id, entity_type, entity_id, event_type, source, recorded_at, data_json)
                        SELECT old.task_id, '{kind}', old.{identity}, 'baseline', 'legacy_snapshot',
                               strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), {snapshot('old')}
                        FROM {table} AS old
                        WHERE NOT EXISTS (
                            SELECT 1 FROM timing_ledger AS ledger
                            WHERE ledger.entity_type = '{kind}' AND ledger.entity_id = old.{identity}
                        )
                    """)
                for operation in ("INSERT", "UPDATE", "DELETE"):
                    prefix = "OLD" if operation == "DELETE" else "NEW"
                    when = ""
                    if operation == "UPDATE":
                        when = "WHEN " + " OR ".join(f"NEW.{field} IS NOT OLD.{field}" for field in watched)
                    connection.execute(f"""
                        CREATE TRIGGER IF NOT EXISTS timing_{table}_{operation.lower()}
                        AFTER {operation} ON {table} {when} BEGIN
                            INSERT INTO timing_ledger(task_id, entity_type, entity_id, event_type, source, recorded_at, data_json)
                            VALUES ({prefix}.task_id, '{kind}', {prefix}.{identity}, '{operation.lower()}', 'live',
                                    strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), {snapshot(prefix)});
                        END
                    """)

    def get_timing_snapshot(self, task_id: str) -> dict[str, Any]:
        """Read task and its append-only timing history from one SQLite snapshot."""
        _require_text(task_id, "task_id")
        with self._lock:
            self._ensure_open()
            owns_transaction = not self._connection.in_transaction
            try:
                if owns_transaction:
                    self._connection.execute("BEGIN")
                self._require_task_exists(self._connection, task_id)
                row = self._connection.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
                events = []
                for event in self._connection.execute(
                    "SELECT * FROM timing_ledger WHERE task_id = ? ORDER BY sequence", (task_id,)
                ).fetchall():
                    item = dict(event)
                    item["data"] = _json_loads(item.pop("data_json"), "timing_ledger.data_json")
                    events.append(item)
                current_runs = self._connection.execute(
                    "SELECT * FROM stage_runs WHERE task_id = ? ORDER BY started_at, stage_run_id", (task_id,)
                ).fetchall()
                result = {
                    "task": self._task_from_row(row), "events": events,
                    "current_stage_runs": [self._stage_run_from_row(run) for run in current_runs],
                }
                if owns_transaction:
                    self._connection.execute("COMMIT")
                return result
            except BaseException:
                if owns_transaction and self._connection.in_transaction:
                    self._connection.execute("ROLLBACK")
                raise

    @contextmanager
    def transaction(self) -> Iterator[None]:
        with self._write_transaction():
            yield

    @contextmanager
    def _write_transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._ensure_open()
            depth = getattr(self._transaction_state, "depth", 0)
            if depth > 0:
                self._transaction_state.depth = depth + 1
                try:
                    yield self._connection
                finally:
                    self._transaction_state.depth = depth
                return
            try:
                self._connection.execute("BEGIN IMMEDIATE")
                self._transaction_state.depth = 1
                yield self._connection
                self._connection.execute("COMMIT")
            except BaseException:
                if self._connection.in_transaction:
                    self._connection.execute("ROLLBACK")
                raise
            finally:
                self._transaction_state.depth = 0

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("StateStore 已关闭")

    def _require_verified_actor(self, context: Any) -> ActorContext:
        if self._actor_verifier is None:
            raise ValueError("StateStore 未配置身份验证 authority")
        if not isinstance(context, ActorContext):
            raise ValueError("敏感操作必须使用经验证的 ActorContext 身份")
        try:
            verified = self._actor_verifier(context)
        except Exception as exc:
            raise ValueError("ActorContext 身份验证失败") from exc
        if not verified:
            raise ValueError("ActorContext 身份验证失败")
        return context

    def _require_tool_actor(self, context: Any) -> ActorContext:
        verified_actor = self._require_verified_actor(context)
        if verified_actor.actor_type != "tool":
            raise ValueError("工具操作只能由经验证的 tool 身份执行")
        return verified_actor

    @staticmethod
    def _require_task_exists(connection: sqlite3.Connection, task_id: str) -> None:
        row = connection.execute(
            "SELECT 1 FROM tasks WHERE task_id = ? AND deleted_at IS NULL",
            (task_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"任务不存在：{task_id}")

    def create_task(
        self,
        title: str,
        user_request: str,
        content_type: str,
        target_platforms: Sequence[str],
        workflow_snapshot: dict[str, Any],
        initial_inputs: dict[str, Any] | None = None,
        set_current: bool = True,
        source: str = "content",
        profile_id: str = "general",
        workflow_mode: str = "standard",
        skip_gates: list[str] | None = None,
        execution_group: str | None = None,
    ) -> dict[str, Any]:
        _require_text(title, "title")
        _require_text(user_request, "user_request")
        content_type = _require_text(content_type, "content_type")
        platforms = _require_string_sequence(
            target_platforms,
            "target_platforms",
            allow_empty=False,
        )
        if not isinstance(workflow_snapshot, dict):
            raise ValueError("workflow_snapshot 必须是对象")
        if source not in ("content", "tax", "geo"):
            raise ValueError(f"source 必须是 'content'、'tax' 或 'geo'，收到 {source!r}")
        from tax_agents.config import SUPPORTED_WORKFLOW_MODE_IDS, skip_gates_for_mode
        from tax_agents.data_paths import normalize_profile_id

        profile_id = normalize_profile_id(profile_id)
        try:
            normalized_group = normalize_group_id(execution_group)
        except ExecutionGroupError as exc:
            raise ValueError(exc.code) from exc
        if workflow_mode not in SUPPORTED_WORKFLOW_MODE_IDS:
            raise ValueError(
                f"workflow_mode 必须是 {sorted(SUPPORTED_WORKFLOW_MODE_IDS)}，收到 {workflow_mode!r}"
            )
        skip_gates_json = json.dumps(
            sorted(skip_gates_for_mode(workflow_mode, skip_gates)),
            ensure_ascii=False,
        )
        workflow_digest = _require_text(
            workflow_snapshot.get("digest"), "workflow_snapshot.digest"
        )
        workflow_version = _require_text(
            workflow_snapshot.get("version"), "workflow_snapshot.version"
        )
        workflow_json = _json_dumps(workflow_snapshot, "workflow_snapshot")
        platforms_json = _json_dumps(platforms, "target_platforms")
        if initial_inputs is not None and not isinstance(initial_inputs, dict):
            raise ValueError("initial_inputs 必须是对象")

        task_id = _new_id()
        timestamp = _utc_now()
        initial_artifacts: dict[str, Any] = {
            "user_request": user_request,
            "target_platform": platforms,
        }
        for artifact_type, content in (initial_inputs or {}).items():
            normalized_type = _require_text(artifact_type, "initial_inputs 键")
            if normalized_type == "target_platforms":
                normalized_type = "target_platform"
            if normalized_type in initial_artifacts and initial_artifacts[normalized_type] != content:
                raise ValueError(f"initial_inputs.{normalized_type} 与任务参数冲突")
            initial_artifacts[normalized_type] = content
        runtime_initial_inputs = workflow_snapshot.get("initial_inputs")
        if isinstance(runtime_initial_inputs, list) and (
            "reference_document" in runtime_initial_inputs
        ):
            initial_artifacts.setdefault("reference_document", {"provided": False})

        with self._write_transaction() as connection:
            connection.execute(
                """
                INSERT INTO tasks (
                    task_id, title, user_request, content_type,
                    target_platforms_json, workflow_snapshot_json,
                    workflow_digest, workflow_version, status, current_stage,
                    revision, source, profile_id, workflow_mode, skip_gates_json, execution_group,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    title,
                    user_request,
                    content_type,
                    platforms_json,
                    workflow_json,
                    workflow_digest,
                    workflow_version,
                    "ready",
                    "intake",
                    1,
                    source,
                    profile_id,
                    workflow_mode,
                    skip_gates_json,
                    normalized_group,
                    timestamp,
                    timestamp,
                ),
            )
            for artifact_type, content in initial_artifacts.items():
                self._insert_artifact(
                    connection,
                    task_id=task_id,
                    artifact_type=artifact_type,
                    content=content,
                    path=None,
                    producer_stage="intake",
                    producer_agent="system",
                    status="active",
                    parent_ids=(),
                    evidence=(),
                )
            if set_current:
                connection.execute(
                    """
                    INSERT INTO workspace_state (id, current_task_id, updated_at)
                    VALUES (1, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        current_task_id = excluded.current_task_id,
                        updated_at = excluded.updated_at
                    """,
                    (task_id, timestamp),
                )
            row = connection.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
        return self._task_from_row(row)

    def freeze_geo_baseline(self, profile_id: str, snapshot: dict[str, Any]) -> dict[str, Any]:
        from tax_agents.analytics.geo_baselines import freeze_simulation_measurement
        from tax_agents.data_paths import normalize_profile_id

        frozen = freeze_simulation_measurement(snapshot)
        baseline_id = _new_id()
        timestamp = _utc_now()
        pid = normalize_profile_id(profile_id)
        with self._write_transaction() as connection:
            connection.execute(
                """
                INSERT INTO enterprise_geo_baselines (
                    baseline_id, profile_id, snapshot_json, snapshot_sha256, frozen_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    baseline_id,
                    pid,
                    _json_dumps(frozen["snapshot"], "geo_baseline_snapshot"),
                    frozen["snapshot_sha256"],
                    timestamp,
                ),
            )
        return {
            "baseline_id": baseline_id,
            "profile_id": pid,
            "snapshot_sha256": frozen["snapshot_sha256"],
            "frozen_at": timestamp,
            "snapshot": frozen["snapshot"],
        }

    def compare_geo_baseline(self, baseline_id: str, current_snapshot: dict[str, Any]) -> dict[str, Any]:
        from tax_agents.analytics.geo_baselines import compare_frozen

        baseline_id = _require_text(baseline_id, "baseline_id")
        with self._lock:
            self._ensure_open()
            row = self._connection.execute(
                "SELECT snapshot_json FROM enterprise_geo_baselines WHERE baseline_id = ?",
                (baseline_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"GEO 基线不存在：{baseline_id}")
        baseline = _json_loads(row["snapshot_json"], "enterprise_geo_baselines.snapshot_json")
        return compare_frozen(baseline, current_snapshot)

    def get_task(self, task_id: str) -> dict[str, Any]:
        _require_text(task_id, "task_id")
        with self._lock:
            self._ensure_open()
            row = self._connection.execute(
                "SELECT * FROM tasks WHERE task_id = ? AND deleted_at IS NULL",
                (task_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"任务不存在：{task_id}")
        return self._task_from_row(row)

    def list_tasks(
        self, status: str | None = None, *, source: str | None = "content"
    ) -> list[dict[str, Any]]:
        parameters: list[Any] = []
        sql = "SELECT * FROM tasks WHERE deleted_at IS NULL"
        if source == "content":
            sql += " AND source IN (?, ?)"
            parameters.extend(("content", "tax"))
        elif source is not None:
            sql += " AND source = ?"
            parameters.append(source)
        if status is not None:
            self._validate_task_status(status)
            sql += " AND status = ?"
            parameters.append(status)
        sql += " ORDER BY created_at, task_id"
        with self._lock:
            self._ensure_open()
            rows = self._connection.execute(sql, tuple(parameters)).fetchall()
        return [self._task_from_row(row) for row in rows]

    def list_task_summaries(
        self, status: str | None = None, *, source: str | None = "content"
    ) -> list[dict[str, Any]]:
        parameters: list[Any] = []
        sql = f"SELECT {_TASK_SUMMARY_SELECT} FROM tasks WHERE deleted_at IS NULL"
        if source == "content":
            sql += " AND source IN (?, ?)"
            parameters.extend(("content", "tax"))
        elif source is not None:
            sql += " AND source = ?"
            parameters.append(source)
        if status is not None:
            self._validate_task_status(status)
            sql += " AND status = ?"
            parameters.append(status)
        sql += " ORDER BY created_at, task_id"
        with self._lock:
            self._ensure_open()
            rows = self._connection.execute(sql, tuple(parameters)).fetchall()
        return [self._task_summary_from_row(row) for row in rows]

    def get_current_task_id(self) -> str | None:
        with self._lock:
            self._ensure_open()
            row = self._connection.execute(
                "SELECT current_task_id FROM workspace_state WHERE id = 1"
            ).fetchone()
        return None if row is None else row["current_task_id"]

    def get_current_task(self) -> dict[str, Any] | None:
        with self._lock:
            self._ensure_open()
            row = self._connection.execute(
                """
                SELECT tasks.*
                FROM workspace_state
                JOIN tasks ON tasks.task_id = workspace_state.current_task_id
                WHERE workspace_state.id = 1
                  AND tasks.deleted_at IS NULL
                """
            ).fetchone()
        return None if row is None else self._task_from_row(row)

    def list_history_tasks(
        self, *, source: str | None = "content"
    ) -> list[dict[str, Any]]:
        parameters: list[Any] = []
        source_clause = ""
        if source == "content":
            source_clause = " AND tasks.source IN (?, ?)"
            parameters.extend(("content", "tax"))
        elif source is not None:
            source_clause = " AND tasks.source = ?"
            parameters.append(source)
        with self._lock:
            self._ensure_open()
            rows = self._connection.execute(
                f"""
                SELECT tasks.*
                FROM tasks
                WHERE tasks.deleted_at IS NULL{source_clause}
                  AND NOT EXISTS (
                    SELECT 1
                    FROM workspace_state
                    WHERE workspace_state.id = 1
                      AND workspace_state.current_task_id = tasks.task_id
                )
                ORDER BY tasks.updated_at DESC, tasks.created_at DESC, tasks.task_id DESC
                """,
                tuple(parameters),
            ).fetchall()
        return [self._task_from_row(row) for row in rows]

    def list_history_task_summaries(
        self, *, source: str | None = "content"
    ) -> list[dict[str, Any]]:
        parameters: list[Any] = []
        source_clause = ""
        if source == "content":
            source_clause = " AND tasks.source IN (?, ?)"
            parameters.extend(("content", "tax"))
        elif source is not None:
            source_clause = " AND tasks.source = ?"
            parameters.append(source)
        with self._lock:
            self._ensure_open()
            rows = self._connection.execute(
                f"""
                SELECT {_TASK_SUMMARY_SELECT}
                FROM tasks
                WHERE tasks.deleted_at IS NULL{source_clause}
                  AND NOT EXISTS (
                    SELECT 1
                    FROM workspace_state
                    WHERE workspace_state.id = 1
                      AND workspace_state.current_task_id = tasks.task_id
                )
                ORDER BY tasks.updated_at DESC, tasks.created_at DESC, tasks.task_id DESC
                """,
                tuple(parameters),
            ).fetchall()
        return [self._task_summary_from_row(row) for row in rows]

    def set_current_task(self, task_id: str) -> dict[str, Any]:
        _require_text(task_id, "task_id")
        timestamp = _utc_now()
        with self._write_transaction() as connection:
            self._require_task_exists(connection, task_id)
            row = connection.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"任务不存在：{task_id}")
            if row["deleted_at"] is not None:
                raise ValueError("已删除的任务不能设为当前")
            connection.execute(
                """
                INSERT INTO workspace_state (id, current_task_id, updated_at)
                VALUES (1, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    current_task_id = excluded.current_task_id,
                    updated_at = excluded.updated_at
                """,
                (task_id, timestamp),
            )
            row = connection.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
        return self._task_from_row(row)

    def soft_delete_tasks(self, task_ids: Sequence[str]) -> list[str]:
        """Soft-delete tasks. Refuses current workspace task. Returns deleted ids."""
        if not isinstance(task_ids, Sequence) or isinstance(task_ids, (str, bytes)):
            raise ValueError("task_ids 必须是字符串列表")
        normalized: list[str] = []
        seen: set[str] = set()
        for item in task_ids:
            _require_text(item, "task_id")
            if item in seen:
                continue
            seen.add(item)
            normalized.append(item)
        if not normalized:
            return []
        timestamp = _utc_now()
        deleted: list[str] = []
        with self._write_transaction() as connection:
            current_row = connection.execute(
                "SELECT current_task_id FROM workspace_state WHERE id = 1"
            ).fetchone()
            current_id = None if current_row is None else current_row["current_task_id"]
            for task_id in normalized:
                if task_id == current_id:
                    raise ValueError("不能删除当前正在处理的任务，请先放回历史")
                row = connection.execute(
                    "SELECT task_id, deleted_at FROM tasks WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                if row is None:
                    raise KeyError(f"任务不存在：{task_id}")
                if row["deleted_at"] is not None:
                    continue
                active_run = connection.execute(
                    "SELECT 1 FROM stage_runs WHERE task_id = ? AND status IN ('running', 'in_doubt') LIMIT 1",
                    (task_id,),
                ).fetchone()
                if active_run is not None:
                    raise ValueError(f"任务 {task_id} 存在运行中或未决阶段，不能删除")
                connection.execute(
                    """
                    UPDATE tasks
                    SET deleted_at = ?, updated_at = ?, revision = revision + 1
                    WHERE task_id = ? AND deleted_at IS NULL
                    """,
                    (timestamp, timestamp, task_id),
                )
                deleted.append(task_id)
        return deleted

    def clear_current_task(self, expected_task_id: str | None = None) -> dict[str, Any] | None:
        """Park current task into history by clearing workspace current pointer."""
        if expected_task_id is not None:
            expected_task_id = _require_text(expected_task_id, "expected_task_id")
        timestamp = _utc_now()
        with self._write_transaction() as connection:
            row = connection.execute(
                """
                SELECT tasks.*
                FROM workspace_state
                JOIN tasks ON tasks.task_id = workspace_state.current_task_id
                WHERE workspace_state.id = 1
                """
            ).fetchone()
            if expected_task_id is not None and (row is None or row["task_id"] != expected_task_id):
                raise ValueError("当前任务不匹配")
            connection.execute(
                """
                INSERT INTO workspace_state (id, current_task_id, updated_at)
                VALUES (1, NULL, ?)
                ON CONFLICT(id) DO UPDATE SET
                    current_task_id = NULL,
                    updated_at = excluded.updated_at
                """,
                (timestamp,),
            )
        return None if row is None else self._task_from_row(row)

    def update_task(
        self, task_id: str, expected_revision: int, **changes: Any
    ) -> dict[str, Any]:
        if "execution_group" in changes:
            raise ValueError("EXECUTION_GROUP_IMMUTABLE")
        _require_text(task_id, "task_id")
        if isinstance(expected_revision, bool) or not isinstance(expected_revision, int):
            raise ValueError("expected_revision 必须是正整数")
        if expected_revision < 1:
            raise ValueError("expected_revision 必须是正整数")
        allowed_fields = {
            "title": "title",
            "user_request": "user_request",
            "content_type": "content_type",
            "target_platforms": "target_platforms_json",
            "status": "status",
            "current_stage": "current_stage",
        }
        unknown = set(changes) - set(allowed_fields)
        if unknown:
            raise ValueError(f"任务字段不允许修改：{sorted(unknown)}")
        if not changes:
            raise ValueError("至少需要修改一个任务字段")

        normalized: dict[str, Any] = {}
        for field, value in changes.items():
            if field in {"title", "user_request", "content_type", "current_stage"}:
                _require_text(value, field)
                normalized[allowed_fields[field]] = value
            elif field == "target_platforms":
                platforms = _require_string_sequence(
                    value, "target_platforms", allow_empty=False
                )
                normalized[allowed_fields[field]] = _json_dumps(
                    platforms, "target_platforms"
                )
            else:
                self._validate_task_status(value)
                normalized[allowed_fields[field]] = value

        timestamp = _utc_now()
        assignments = [f"{column} = ?" for column in normalized]
        assignments.extend(["revision = revision + 1", "updated_at = ?"])
        parameters = [*normalized.values(), timestamp, task_id, expected_revision]
        with self._write_transaction() as connection:
            cursor = connection.execute(
                f"UPDATE tasks SET {', '.join(assignments)} "
                "WHERE task_id = ? AND revision = ?",
                parameters,
            )
            if cursor.rowcount != 1:
                row = connection.execute(
                    "SELECT revision FROM tasks WHERE task_id = ?", (task_id,)
                ).fetchone()
                if row is None:
                    raise KeyError(f"任务不存在：{task_id}")
                raise ValueError(
                    f"任务修订冲突：期望 {expected_revision}，当前 {row['revision']}"
                )
            row = connection.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
        return self._task_from_row(row)

    def start_rework_cycle(
        self,
        task_id: str,
        *,
        expected_revision: int,
        current_stage: str,
    ) -> dict[str, Any]:
        task_id = _require_text(task_id, "task_id")
        current_stage = _require_text(current_stage, "current_stage")
        if (
            isinstance(expected_revision, bool)
            or not isinstance(expected_revision, int)
            or expected_revision < 1
        ):
            raise ValueError("expected_revision 必须是正整数")
        timestamp = _utc_now()
        with self._write_transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE tasks
                SET status = 'needs_revision', current_stage = ?,
                    execution_epoch = MAX(
                        execution_epoch + 1,
                        (
                            SELECT COALESCE(MAX(execution_epoch), 0) + 1
                            FROM stage_runs
                            WHERE task_id = ?
                        )
                    ),
                    revision = revision + 1, updated_at = ?
                WHERE task_id = ? AND revision = ?
                """,
                (current_stage, task_id, timestamp, task_id, expected_revision),
            )
            if cursor.rowcount != 1:
                row = connection.execute(
                    "SELECT revision FROM tasks WHERE task_id = ?", (task_id,)
                ).fetchone()
                if row is None:
                    raise KeyError(f"任务不存在：{task_id}")
                raise ValueError(
                    f"任务修订冲突：期望 {expected_revision}，当前 {row['revision']}"
                )
            row = connection.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
        return self._task_from_row(row)

    @staticmethod
    def _validate_task_status(status: Any) -> None:
        if status not in TASK_STATUSES:
            raise ValueError(f"任务状态无效：{status!r}")

    @staticmethod
    def _task_from_row(row: sqlite3.Row) -> dict[str, Any]:
        keys = set(row.keys())
        return {
            "task_id": row["task_id"],
            "title": row["title"],
            "user_request": row["user_request"],
            "content_type": row["content_type"],
            "target_platforms": _json_loads(
                row["target_platforms_json"], "tasks.target_platforms_json"
            ),
            "workflow_snapshot": _json_loads(
                row["workflow_snapshot_json"], "tasks.workflow_snapshot_json"
            ),
            "workflow_digest": row["workflow_digest"],
            "workflow_version": row["workflow_version"],
            "status": row["status"],
            "current_stage": row["current_stage"],
            "execution_epoch": row["execution_epoch"],
            "revision": row["revision"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "source": row["source"] if "source" in keys else "tax",
            "execution_group": row["execution_group"] if "execution_group" in keys and row["execution_group"] else DEFAULT_GROUP,
            "profile_id": row["profile_id"] if "profile_id" in keys and row["profile_id"] else "general",
            "workflow_mode": row["workflow_mode"] if "workflow_mode" in keys else "standard",
            "skip_gates": _json_loads(row["skip_gates_json"], "tasks.skip_gates_json") if "skip_gates_json" in keys else [],
            "deleted_at": row["deleted_at"] if "deleted_at" in keys else None,
        }

    @staticmethod
    def _task_summary_from_row(row: sqlite3.Row) -> dict[str, Any]:
        keys = set(row.keys())
        return {
            "task_id": row["task_id"],
            "title": row["title"],
            "user_request": row["user_request"],
            "content_type": row["content_type"],
            "target_platforms": _json_loads(
                row["target_platforms_json"], "tasks.target_platforms_json"
            ),
            "workflow_digest": row["workflow_digest"],
            "workflow_version": row["workflow_version"],
            "status": row["status"],
            "current_stage": row["current_stage"],
            "execution_epoch": row["execution_epoch"],
            "revision": row["revision"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "source": row["source"] if "source" in keys else "tax",
            "execution_group": row["execution_group"] if "execution_group" in keys and row["execution_group"] else DEFAULT_GROUP,
            "profile_id": row["profile_id"] if "profile_id" in keys and row["profile_id"] else "general",
            "workflow_mode": row["workflow_mode"] if "workflow_mode" in keys else "standard",
            "skip_gates": _json_loads(row["skip_gates_json"], "tasks.skip_gates_json") if "skip_gates_json" in keys else [],
            "deleted_at": row["deleted_at"] if "deleted_at" in keys else None,
        }

    def append_event(
        self,
        task_id: str,
        event_type: str,
        payload: Any,
        actor: str = "system",
    ) -> dict[str, Any]:
        _require_text(task_id, "task_id")
        _require_text(event_type, "event_type")
        _require_text(actor, "actor")
        payload_json = _json_dumps(_redact_value(payload), "event.payload")
        event_id = _new_id()
        timestamp = _utc_now()
        with self._write_transaction() as connection:
            self._require_task_exists(connection, task_id)
            sequence = connection.execute(
                "SELECT COALESCE(MAX(sequence), 0) + 1 FROM events WHERE task_id = ?",
                (task_id,),
            ).fetchone()[0]
            connection.execute(
                """
                INSERT INTO events (
                    event_id, task_id, sequence, event_type,
                    payload_json, actor, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    task_id,
                    sequence,
                    event_type,
                    payload_json,
                    actor,
                    timestamp,
                ),
            )
            row = connection.execute(
                "SELECT * FROM events WHERE event_id = ?", (event_id,)
            ).fetchone()
        return self._event_from_row(row)

    def list_events(self, task_id: str) -> list[dict[str, Any]]:
        _require_text(task_id, "task_id")
        with self._lock:
            self._ensure_open()
            rows = self._connection.execute(
                "SELECT * FROM events WHERE task_id = ? ORDER BY sequence", (task_id,)
            ).fetchall()
        return [self._event_from_row(row) for row in rows]

    @staticmethod
    def _event_from_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "event_id": row["event_id"],
            "task_id": row["task_id"],
            "sequence": row["sequence"],
            "event_type": row["event_type"],
            "payload": _json_loads(row["payload_json"], "events.payload_json"),
            "actor": row["actor"],
            "created_at": row["created_at"],
        }

    def save_artifact(
        self,
        task_id: str,
        artifact_type: str,
        content: Any = None,
        path: str | Path | None = None,
        *,
        producer_stage: str,
        producer_agent: str,
        status: str = "active",
        parent_ids: Sequence[str] = (),
        evidence: Sequence[Any] = (),
        gate_decision_id: str | None = None,
    ) -> dict[str, Any]:
        with self._write_transaction() as connection:
            self._require_task_exists(connection, task_id)
            row = self._insert_artifact(
                connection,
                task_id=task_id,
                artifact_type=artifact_type,
                content=content,
                path=path,
                producer_stage=producer_stage,
                producer_agent=producer_agent,
                status=status,
                parent_ids=parent_ids,
                evidence=evidence,
                gate_decision_id=gate_decision_id,
            )
        return self._artifact_from_row(row)

    def _insert_artifact(
        self,
        connection: sqlite3.Connection,
        *,
        task_id: str,
        artifact_type: str,
        content: Any,
        path: str | Path | None,
        producer_stage: str,
        producer_agent: str,
        status: str,
        parent_ids: Sequence[str],
        evidence: Sequence[Any],
        gate_decision_id: str | None = None,
    ) -> sqlite3.Row:
        _require_text(task_id, "task_id")
        artifact_type = _require_text(artifact_type, "artifact_type")
        producer_stage = _require_text(producer_stage, "producer_stage")
        producer_agent = _require_text(producer_agent, "producer_agent")
        self._validate_artifact_status(status)
        if status == "published_locked":
            if gate_decision_id is None:
                raise ValueError("published_locked 必须传入 gate_decision_id")
            gate_decision_id = _require_text(gate_decision_id, "gate_decision_id")
            self._validate_publish_gate_decision(
                connection, task_id, gate_decision_id
            )
        elif gate_decision_id is not None:
            raise ValueError("只有 published_locked 可以绑定 gate_decision_id")
        normalized_parent_ids = _require_string_sequence(
            parent_ids, "parent_ids", allow_empty=True
        )
        for parent_id in normalized_parent_ids:
            parent = connection.execute(
                "SELECT task_id FROM artifacts WHERE artifact_id = ?", (parent_id,)
            ).fetchone()
            if parent is None:
                raise ValueError(f"父 artifact 不存在：{parent_id}")
            if parent["task_id"] != task_id:
                raise ValueError(f"父 artifact 不属于当前任务：{parent_id}")
        if isinstance(evidence, (str, bytes)) or not isinstance(evidence, (list, tuple)):
            raise ValueError("evidence 必须是数组")

        content_json = None if content is None else _json_dumps(content, "artifact.content")
        path_value = None if path is None else str(self._resolve_artifact_path(path))
        if content_json is None and path_value is None:
            raise ValueError("artifact 至少需要 content 或 path 之一")

        parent_ids_json = _json_dumps(normalized_parent_ids, "artifact.parent_ids")
        evidence_json = _json_dumps(list(evidence), "artifact.evidence")
        content_hash = self._calculate_artifact_hash(content_json, path_value)
        version = connection.execute(
            """
            SELECT COALESCE(MAX(version), 0) + 1
            FROM artifacts
            WHERE task_id = ? AND artifact_type = ?
            """,
            (task_id, artifact_type),
        ).fetchone()[0]
        if status in {"active", "published_locked"}:
            connection.execute(
                """
                UPDATE artifacts
                SET status = 'superseded'
                WHERE task_id = ? AND artifact_type = ? AND status = 'active'
                """,
                (task_id, artifact_type),
            )
        artifact_id = _new_id()
        connection.execute(
            """
            INSERT INTO artifacts (
                artifact_id, task_id, artifact_type, version, content_json, path,
                content_hash, producer_stage, producer_agent, status, gate_decision_id,
                parent_ids_json, evidence_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                artifact_id,
                task_id,
                artifact_type,
                version,
                content_json,
                path_value,
                content_hash,
                producer_stage,
                producer_agent,
                status,
                gate_decision_id,
                parent_ids_json,
                evidence_json,
                _utc_now(),
            ),
        )
        return connection.execute(
            "SELECT * FROM artifacts WHERE artifact_id = ?", (artifact_id,)
        ).fetchone()

    @staticmethod
    def _validate_artifact_status(status: Any) -> None:
        if status not in ARTIFACT_STATUSES:
            raise ValueError(f"artifact 状态无效：{status!r}")

    def set_artifact_path_resolver(self, resolver: Callable[[Path], Path] | None) -> None:
        """Install a service-owned exact-alias resolver, never a client path source."""
        if resolver is not None and not callable(resolver):
            raise ValueError("artifact resolver 必须可调用")
        self._artifact_path_resolver = resolver


    def resolve_artifact_file(self, path: str | Path) -> Path:
        """Read an already-authorized artifact file, preserving its original path."""
        return self._resolve_artifact_path(path)


    def _resolve_artifact_path(self, path: str | Path) -> Path:
        if not isinstance(path, (str, Path)) or not str(path).strip():
            raise ValueError("artifact.path 必须是非空路径")
        candidate = Path(path)
        if not candidate.is_absolute():
            candidate = self.artifact_root / candidate
        # Reject traversal and links leaving the artifact root before remote I/O.
        bounded = candidate.resolve(strict=False)
        if not bounded.is_relative_to(self.artifact_root):
            raise ValueError("artifact.path 必须位于 artifact_root 内")
        if not bounded.exists() and getattr(self, "_artifact_path_resolver", None) is not None:
            restored = Path(self._artifact_path_resolver(bounded)).resolve(strict=False)
            if restored != bounded:
                raise ValueError("artifact resolver 必须保持原路径")
            candidate = restored
        try:
            resolved = candidate.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"artifact.path 不存在或无法访问：{path}") from exc
        if not resolved.is_relative_to(self.artifact_root):
            raise ValueError("artifact.path 必须位于 artifact_root 内")
        if not resolved.is_file():
            raise ValueError("artifact.path 必须指向普通文件")
        return resolved

    @staticmethod
    def _hash_file(path: Path) -> str:
        digest = sha256()
        try:
            with path.open("rb") as file_handle:
                for chunk in iter(lambda: file_handle.read(1024 * 1024), b""):
                    digest.update(chunk)
        except OSError as exc:
            raise ValueError(f"artifact 文件无法读取：{path}") from exc
        return digest.hexdigest()

    def _calculate_artifact_hash(
        self, content_json: str | None, path_value: str | None
    ) -> str:
        if content_json is not None and path_value is not None:
            content_digest = sha256(content_json.encode("utf-8")).digest()
            file_digest = bytes.fromhex(self._hash_file(Path(path_value)))
            combined = sha256()
            combined.update(b"tax-agents:artifact:combined:v1\x00")
            combined.update(b"content-json-sha256\x00")
            combined.update(content_digest)
            combined.update(b"\x00file-bytes-sha256\x00")
            combined.update(file_digest)
            return combined.hexdigest()
        if path_value is not None:
            return self._hash_file(Path(path_value))
        if content_json is None:
            raise ValueError("artifact 缺少可校验内容")
        return sha256(content_json.encode("utf-8")).hexdigest()

    @staticmethod
    def _validate_publish_gate_decision(
        connection: sqlite3.Connection, task_id: str, gate_decision_id: str
    ) -> None:
        decision = connection.execute(
            """
            SELECT task_id, gate_type, actor_type, decision
            FROM gate_decisions WHERE decision_id = ?
            """,
            (gate_decision_id,),
        ).fetchone()
        if decision is None:
            raise ValueError("未找到有效的人工发布确认")
        if decision["task_id"] != task_id:
            raise ValueError("人工发布确认不属于当前任务")
        if (
            decision["gate_type"] != "manual_publish"
            or decision["actor_type"] != "user"
            or decision["decision"] != "confirm_manual_action"
        ):
            raise ValueError("gate_decision_id 不是有效的人工发布确认")

    def get_artifact(self, artifact_id: str) -> dict[str, Any]:
        _require_text(artifact_id, "artifact_id")
        with self._lock:
            self._ensure_open()
            row = self._connection.execute(
                "SELECT * FROM artifacts WHERE artifact_id = ?", (artifact_id,)
            ).fetchone()
        if row is None:
            raise KeyError(f"artifact 不存在：{artifact_id}")
        self._verify_artifact_row(row)
        return self._artifact_from_row(row)

    def verify_artifact(self, artifact_id: str) -> bool:
        _require_text(artifact_id, "artifact_id")
        with self._lock:
            self._ensure_open()
            row = self._connection.execute(
                "SELECT * FROM artifacts WHERE artifact_id = ?", (artifact_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"artifact 不存在：{artifact_id}")
            self._verify_artifact_row(row)
        return True

    def _verify_artifact_row(self, row: sqlite3.Row) -> None:
        path_value = row["path"]
        if path_value is not None:
            try:
                resolved = self._resolve_artifact_path(path_value)
                current_hash = self._calculate_artifact_hash(
                    row["content_json"], str(resolved)
                )
            except ValueError as exc:
                from .outbound_assets import AssetError
                if isinstance(exc, AssetError) and exc.status_code >= 500:
                    raise
                raise ValueError(
                    f"artifact 完整性校验失败：{row['artifact_id']}"
                ) from exc
        else:
            current_hash = self._calculate_artifact_hash(row["content_json"], None)
        if current_hash != row["content_hash"]:
            raise ValueError(f"artifact 完整性校验失败：{row['artifact_id']}")

    def list_artifacts(
        self,
        task_id: str,
        artifact_type: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        _require_text(task_id, "task_id")
        clauses = ["task_id = ?"]
        parameters: list[Any] = [task_id]
        if artifact_type is not None:
            clauses.append("artifact_type = ?")
            parameters.append(_require_text(artifact_type, "artifact_type"))
        if status is not None:
            self._validate_artifact_status(status)
            clauses.append("status = ?")
            parameters.append(status)
        with self._lock:
            self._ensure_open()
            rows = self._connection.execute(
                f"SELECT * FROM artifacts WHERE {' AND '.join(clauses)} "
                "ORDER BY artifact_type, version",
                parameters,
            ).fetchall()
            for row in rows:
                self._verify_artifact_row(row)
        return [self._artifact_from_row(row) for row in rows]

    def list_task_view_artifacts(self, task_id: str) -> list[dict[str, Any]]:
        """Verify only the current artifacts included in the task view.

        Historical rows must be filtered in SQL before file resolution; the
        default list_artifacts and explicit history readers remain strict.
        """
        task_id = _require_text(task_id, "task_id")
        with self._lock:
            self._ensure_open()
            rows = self._connection.execute(
                "SELECT * FROM artifacts WHERE task_id = ? "
                "AND status IN ('active', 'published_locked') "
                "ORDER BY artifact_type, version",
                (task_id,),
            ).fetchall()
            for row in rows:
                self._verify_artifact_row(row)
        return [self._artifact_from_row(row) for row in rows]

    def get_latest_artifact(
        self, task_id: str, artifact_type: str, *, status: str
    ) -> dict[str, Any] | None:
        """Load and integrity-check the latest artifact in one selected status."""
        task_id = _require_text(task_id, "task_id")
        artifact_type = _require_text(artifact_type, "artifact_type")
        self._validate_artifact_status(status)
        with self._lock:
            self._ensure_open()
            row = self._connection.execute(
                "SELECT * FROM artifacts WHERE task_id = ? "
                "AND artifact_type = ? AND status = ? "
                "ORDER BY version DESC LIMIT 1",
                (task_id, artifact_type, status),
            ).fetchone()
            if row is None:
                return None
            self._verify_artifact_row(row)
        return self._artifact_from_row(row)

    def get_active_artifact(
        self, task_id: str, artifact_type: str
    ) -> dict[str, Any] | None:
        _require_text(task_id, "task_id")
        _require_text(artifact_type, "artifact_type")
        with self._lock:
            self._ensure_open()
            row = self._connection.execute(
                """
                SELECT * FROM artifacts
                WHERE task_id = ? AND artifact_type = ? AND status = 'active'
                """,
                (task_id, artifact_type),
            ).fetchone()
        if row is None:
            return None
        self._verify_artifact_row(row)
        return self._artifact_from_row(row)

    def list_artifact_version_refs(
        self,
        task_id: str,
        artifact_type: str,
        *,
        limit: int,
    ) -> list[dict[str, Any]]:
        """Return bounded metadata-only version references, newest first.

        One extra row is intentionally returned so callers can report that the
        visible history was truncated without loading artifact bodies or paths.
        """

        task_id = _require_text(task_id, "task_id")
        artifact_type = _require_text(artifact_type, "artifact_type")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
            raise ValueError("limit 必须是 1 到 50 的整数")
        with self._lock:
            self._ensure_open()
            self._require_task_exists(self._connection, task_id)
            rows = self._connection.execute(
                """
                SELECT artifact_id, task_id, artifact_type, version,
                       content_hash, producer_stage, producer_agent, status,
                       parent_ids_json, created_at
                FROM artifacts
                WHERE task_id = ? AND artifact_type = ?
                ORDER BY version DESC, artifact_id DESC
                LIMIT ?
                """,
                (task_id, artifact_type, limit + 1),
            ).fetchall()
        return [self._artifact_version_ref_from_row(row) for row in rows]

    def get_current_artifact_version_ref(
        self, task_id: str, artifact_type: str
    ) -> dict[str, Any] | None:
        """Return the unique active ref, or the highest published lock."""

        task_id = _require_text(task_id, "task_id")
        artifact_type = _require_text(artifact_type, "artifact_type")
        with self._lock:
            self._ensure_open()
            self._require_task_exists(self._connection, task_id)
            row = self._connection.execute(
                """
                SELECT artifact_id, task_id, artifact_type, version,
                       content_hash, producer_stage, producer_agent, status,
                       parent_ids_json, created_at
                FROM artifacts
                WHERE task_id = ? AND artifact_type = ?
                  AND status IN ('active', 'published_locked')
                ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END,
                         version DESC, artifact_id DESC
                LIMIT 1
                """,
                (task_id, artifact_type),
            ).fetchone()
        return None if row is None else self._artifact_version_ref_from_row(row)

    def get_artifact_version_ref_by_id(
        self,
        task_id: str,
        artifact_type: str,
        artifact_id: str,
    ) -> dict[str, Any]:
        task_id = _require_text(task_id, "task_id")
        artifact_type = _require_text(artifact_type, "artifact_type")
        artifact_id = _require_text(artifact_id, "artifact_id")
        with self._lock:
            self._ensure_open()
            self._require_task_exists(self._connection, task_id)
            row = self._connection.execute(
                """
                SELECT artifact_id, task_id, artifact_type, version,
                       content_hash, producer_stage, producer_agent, status,
                       parent_ids_json, created_at
                FROM artifacts
                WHERE task_id = ? AND artifact_type = ? AND artifact_id = ?
                """,
                (task_id, artifact_type, artifact_id),
            ).fetchone()
        if row is None:
            raise KeyError(f"artifact 版本引用不存在：{artifact_id}")
        return self._artifact_version_ref_from_row(row)

    def get_previous_artifact_version_ref(
        self,
        task_id: str,
        artifact_type: str,
        *,
        before_version: int,
    ) -> dict[str, Any] | None:
        task_id = _require_text(task_id, "task_id")
        artifact_type = _require_text(artifact_type, "artifact_type")
        if (
            isinstance(before_version, bool)
            or not isinstance(before_version, int)
            or before_version < 1
            or before_version > SQLITE_INTEGER_MAX
        ):
            raise ValueError("before_version 必须是 SQLite 正整数")
        with self._lock:
            self._ensure_open()
            self._require_task_exists(self._connection, task_id)
            row = self._connection.execute(
                """
                SELECT artifact_id, task_id, artifact_type, version,
                       content_hash, producer_stage, producer_agent, status,
                       parent_ids_json, created_at
                FROM artifacts
                WHERE task_id = ? AND artifact_type = ? AND version < ?
                ORDER BY version DESC, artifact_id DESC
                LIMIT 1
                """,
                (task_id, artifact_type, before_version),
            ).fetchone()
        return None if row is None else self._artifact_version_ref_from_row(row)

    def get_artifact_by_version(
        self,
        task_id: str,
        artifact_type: str,
        *,
        version: int,
    ) -> dict[str, Any]:
        """Load and integrity-check exactly one selected artifact version."""

        task_id = _require_text(task_id, "task_id")
        artifact_type = _require_text(artifact_type, "artifact_type")
        if (
            isinstance(version, bool)
            or not isinstance(version, int)
            or version < 1
            or version > SQLITE_INTEGER_MAX
        ):
            raise ValueError("version 必须是 SQLite 正整数")
        with self._lock:
            self._ensure_open()
            self._require_task_exists(self._connection, task_id)
            row = self._connection.execute(
                """
                SELECT * FROM artifacts
                WHERE task_id = ? AND artifact_type = ? AND version = ?
                """,
                (task_id, artifact_type, version),
            ).fetchone()
            if row is None:
                raise KeyError(f"artifact 版本不存在：{version}")
            self._verify_artifact_row(row)
        return self._artifact_from_row(row)

    @staticmethod
    def _artifact_version_ref_from_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "artifact_id": row["artifact_id"],
            "task_id": row["task_id"],
            "artifact_type": row["artifact_type"],
            "version": row["version"],
            "status": row["status"],
            "producer_stage": row["producer_stage"],
            "producer_agent": row["producer_agent"],
            "created_at": row["created_at"],
            "content_hash": row["content_hash"],
            "parent_ids": _json_loads(
                row["parent_ids_json"], "artifacts.parent_ids_json"
            ),
        }

    def set_artifact_status(
        self,
        artifact_id: str,
        status: str,
        *,
        gate_decision_id: str | None = None,
    ) -> dict[str, Any]:
        _require_text(artifact_id, "artifact_id")
        self._validate_artifact_status(status)
        with self._write_transaction() as connection:
            row = connection.execute(
                "SELECT * FROM artifacts WHERE artifact_id = ?", (artifact_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"artifact 不存在：{artifact_id}")
            if status == "published_locked":
                if gate_decision_id is None:
                    raise ValueError("published_locked 必须传入 gate_decision_id")
                gate_decision_id = _require_text(
                    gate_decision_id, "gate_decision_id"
                )
                self._validate_publish_gate_decision(
                    connection, row["task_id"], gate_decision_id
                )
            elif gate_decision_id is not None:
                raise ValueError("只有 published_locked 可以绑定 gate_decision_id")
            if row["status"] == "published_locked" and status != "published_locked":
                raise ValueError("发布锁定的 artifact 不得改变状态")
            if row["status"] == "published_locked" and gate_decision_id != row[
                "gate_decision_id"
            ]:
                raise ValueError("发布锁定的 artifact 不得更换门禁记录")
            if row["status"] != status:
                if status == "published_locked":
                    self._verify_artifact_row(row)
                if status == "active":
                    connection.execute(
                        """
                        UPDATE artifacts
                        SET status = 'superseded'
                        WHERE task_id = ? AND artifact_type = ?
                          AND status = 'active' AND artifact_id <> ?
                        """,
                        (row["task_id"], row["artifact_type"], artifact_id),
                    )
                if status == "published_locked":
                    connection.execute(
                        """
                        UPDATE artifacts
                        SET status = ?, gate_decision_id = ?
                        WHERE artifact_id = ?
                        """,
                        (status, gate_decision_id, artifact_id),
                    )
                else:
                    connection.execute(
                        "UPDATE artifacts SET status = ? WHERE artifact_id = ?",
                        (status, artifact_id),
                    )
                row = connection.execute(
                    "SELECT * FROM artifacts WHERE artifact_id = ?", (artifact_id,)
                ).fetchone()
        return self._artifact_from_row(row)

    @staticmethod
    def _artifact_from_row(row: sqlite3.Row) -> dict[str, Any]:
        content = (
            None
            if row["content_json"] is None
            else _json_loads(row["content_json"], "artifacts.content_json")
        )
        return {
            "artifact_id": row["artifact_id"],
            "task_id": row["task_id"],
            "artifact_type": row["artifact_type"],
            "version": row["version"],
            "content": content,
            "path": row["path"],
            "content_hash": row["content_hash"],
            "producer_stage": row["producer_stage"],
            "producer_agent": row["producer_agent"],
            "status": row["status"],
            "gate_decision_id": row["gate_decision_id"],
            "parent_ids": _json_loads(
                row["parent_ids_json"], "artifacts.parent_ids_json"
            ),
            "evidence": _json_loads(
                row["evidence_json"], "artifacts.evidence_json"
            ),
            "created_at": row["created_at"],
        }

    def record_stage_attempt(
        self,
        task_id: str,
        stage_id: str,
        error_fingerprint: str | None = None,
        outcome: str = "started",
    ) -> int:
        _require_text(task_id, "task_id")
        stage_id = _require_text(stage_id, "stage_id")
        if error_fingerprint is not None:
            error_fingerprint = _require_text(
                error_fingerprint, "error_fingerprint"
            )
        outcome = _require_text(outcome, "outcome")
        with self._write_transaction() as connection:
            self._require_task_exists(connection, task_id)
            attempt_number = connection.execute(
                """
                SELECT COALESCE(MAX(attempt_number), 0) + 1
                FROM stage_attempts
                WHERE task_id = ? AND stage_id = ?
                """,
                (task_id, stage_id),
            ).fetchone()[0]
            connection.execute(
                """
                INSERT INTO stage_attempts (
                    attempt_id, task_id, stage_id, attempt_number,
                    error_fingerprint, outcome, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _new_id(),
                    task_id,
                    stage_id,
                    attempt_number,
                    error_fingerprint,
                    outcome,
                    _utc_now(),
                ),
            )
        return attempt_number

    def count_stage_attempts(
        self,
        task_id: str,
        stage_id: str,
        error_fingerprint: str | None = None,
    ) -> int:
        _require_text(task_id, "task_id")
        _require_text(stage_id, "stage_id")
        sql = "SELECT COUNT(*) FROM stage_attempts WHERE task_id = ? AND stage_id = ?"
        parameters: list[Any] = [task_id, stage_id]
        if error_fingerprint is not None:
            sql += " AND error_fingerprint = ?"
            parameters.append(_require_text(error_fingerprint, "error_fingerprint"))
        with self._lock:
            self._ensure_open()
            return self._connection.execute(sql, parameters).fetchone()[0]

    def count_fingerprint_attempts(
        self, task_id: str, error_fingerprint: str
    ) -> int:
        _require_text(task_id, "task_id")
        _require_text(error_fingerprint, "error_fingerprint")
        with self._lock:
            self._ensure_open()
            return self._connection.execute(
                """
                SELECT COUNT(*) FROM stage_attempts
                WHERE task_id = ? AND error_fingerprint = ?
                """,
                (task_id, error_fingerprint),
            ).fetchone()[0]

    def get_stage_retry_usage(
        self, task_id: str, stage_id: str
    ) -> dict[str, int]:
        """返回阶段最近一次成功后的失败预算用量。

        `commit_stage_failure` 会用错误指纹和当前人工授权/输入
        组成 retry_scope。恢复门禁必须读取同一口径，否则 blocked
        每次新开 epoch 仍会无限重试。
        """
        task_id = _require_text(task_id, "task_id")
        stage_id = _require_text(stage_id, "stage_id")
        with self._lock:
            self._ensure_open()
            latest_success = self._connection.execute(
                """
                SELECT MAX(finished_at) FROM stage_runs
                WHERE task_id = ? AND stage_id = ? AND status = 'succeeded'
                """,
                (task_id, stage_id),
            ).fetchone()[0]
            parameters: list[Any] = [task_id, stage_id]
            success_clause = ""
            if latest_success is not None:
                success_clause = " AND finished_at > ?"
                parameters.append(latest_success)
            rows = self._connection.execute(
                """
                SELECT error_fingerprint, error_json
                FROM stage_runs
                WHERE task_id = ? AND stage_id = ?
                  AND status IN ('failed', 'blocked')
                """
                + success_clause
                + " ORDER BY finished_at, stage_run_id",
                tuple(parameters),
            ).fetchall()
        if not rows:
            return {"attempts": 0, "same_error_attempts": 0}

        def error_key(row: sqlite3.Row) -> tuple[str | None, str | None]:
            error = _json_loads(row["error_json"], "stage_run.error")
            retry_scope = (
                error.get("retry_scope") if isinstance(error, dict) else None
            )
            return row["error_fingerprint"], retry_scope

        latest_key = error_key(rows[-1])
        return {
            "attempts": len(rows),
            "same_error_attempts": sum(error_key(row) == latest_key for row in rows),
        }

    @staticmethod
    def _require_positive_int(value: Any, field: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"{field} 必须是正整数")
        return value

    def next_stage_execution_epoch(self, task_id: str, stage_id: str) -> int:
        task_id = _require_text(task_id, "task_id")
        stage_id = _require_text(stage_id, "stage_id")
        with self._lock:
            self._ensure_open()
            task = self._connection.execute(
                """
                SELECT execution_epoch FROM tasks
                WHERE task_id = ? AND deleted_at IS NULL
                """,
                (task_id,),
            ).fetchone()
            if task is None:
                raise KeyError(f"task not found: {task_id}")
            row = self._connection.execute(
                """
                SELECT COALESCE(MAX(execution_epoch), 0) + 1
                FROM stage_runs
                WHERE task_id = ? AND stage_id = ?
                """,
                (task_id, stage_id),
            ).fetchone()
        return max(int(task["execution_epoch"]), int(row[0]))

    def claim_stage_run(
        self,
        task_id: str,
        stage_id: str,
        *,
        lease_owner: str,
        idempotency_key: str,
        lease_seconds: int = 300,
        execution_epoch: int = 1,
    ) -> dict[str, Any] | None:
        _require_text(task_id, "task_id")
        stage_id = _require_text(stage_id, "stage_id")
        lease_owner = _require_text(lease_owner, "lease_owner")
        idempotency_key = _require_text(idempotency_key, "idempotency_key")
        lease_seconds = self._require_positive_int(lease_seconds, "lease_seconds")
        execution_epoch = self._require_positive_int(
            execution_epoch, "execution_epoch"
        )
        now = _utc_now()
        lease_expires_at = _utc_from_timestamp(time.time() + lease_seconds)
        with self._write_transaction() as connection:
            self._require_task_exists(connection, task_id)
            task_epoch = connection.execute(
                "SELECT execution_epoch FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()[0]
            connection.execute(
                """
                UPDATE stage_runs
                SET status = 'expired', finished_at = ?
                WHERE task_id = ? AND stage_id = ? AND execution_epoch = ?
                  AND status = 'running' AND lease_expires_at <= ?
                """,
                (now, task_id, stage_id, execution_epoch, now),
            )
            existing = connection.execute(
                """
                SELECT * FROM stage_runs
                WHERE task_id = ? AND stage_id = ? AND execution_epoch = ?
                  AND COALESCE(claim_key, idempotency_key) = ?
                ORDER BY attempt_number DESC LIMIT 1
                """,
                (task_id, stage_id, execution_epoch, idempotency_key),
            ).fetchone()
            if existing is not None:
                if existing["task_execution_epoch"] != task_epoch:
                    return None
                if existing["status"] != "expired":
                    return None
                # Preserve the expired row. A new run ID fences even a paused
                # worker that uses the same owner name after takeover.
                idempotency_storage_key = idempotency_key + ":lease:" + _new_id()
            else:
                idempotency_storage_key = idempotency_key

            terminal = connection.execute(
                """
                SELECT 1 FROM stage_runs
                WHERE task_id = ? AND stage_id = ? AND execution_epoch = ?
                  AND status IN ('succeeded', 'blocked')
                """,
                (task_id, stage_id, execution_epoch),
            ).fetchone()
            if terminal is not None:
                return None
            active = connection.execute(
                """
                SELECT 1 FROM stage_runs
                WHERE task_id = ? AND stage_id = ? AND execution_epoch = ?
                  AND status = 'running' AND lease_expires_at > ?
                """,
                (task_id, stage_id, execution_epoch, now),
            ).fetchone()
            if active is not None:
                return None

            attempt_number = connection.execute(
                """
                SELECT COALESCE(MAX(attempt_number), 0) + 1
                FROM stage_runs
                WHERE task_id = ? AND stage_id = ? AND execution_epoch = ?
                """,
                (task_id, stage_id, execution_epoch),
            ).fetchone()[0]
            stage_run_id = _new_id()
            connection.execute(
                """
                INSERT INTO stage_runs (
                    stage_run_id, task_id, stage_id, execution_epoch,
                    attempt_number, idempotency_key, lease_owner,
                    lease_expires_at, status, output_artifact_ids_json,
                    error_fingerprint, error_json, started_at, finished_at,
                    task_execution_epoch, claim_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    stage_run_id,
                    task_id,
                    stage_id,
                    execution_epoch,
                    attempt_number,
                    idempotency_storage_key,
                    lease_owner,
                    lease_expires_at,
                    "running",
                    _json_dumps([], "stage_run.output_artifact_ids"),
                    None,
                    None,
                    now,
                    None,
                    task_epoch,
                    idempotency_key,
                ),
            )
            connection.execute(
                """
                UPDATE tasks
                SET status = 'running', current_stage = ?,
                    revision = revision + 1, updated_at = ?
                WHERE task_id = ?
                """,
                (stage_id, now, task_id),
            )
            row = connection.execute(
                "SELECT * FROM stage_runs WHERE stage_run_id = ?",
                (stage_run_id,),
            ).fetchone()
        return self._stage_run_from_row(row)

    def renew_stage_run_lease(
        self,
        stage_run_id: str,
        *,
        lease_owner: str,
        lease_seconds: int = 300,
    ) -> bool:
        """Extend a live stage lease without changing its execution state."""
        stage_run_id = _require_text(stage_run_id, "stage_run_id")
        lease_owner = _require_text(lease_owner, "lease_owner")
        lease_seconds = self._require_positive_int(lease_seconds, "lease_seconds")
        now = _utc_now()
        lease_expires_at = _utc_from_timestamp(time.time() + lease_seconds)
        with self._write_transaction() as connection:
            updated = connection.execute(
                """
                UPDATE stage_runs
                SET lease_expires_at = ?
                WHERE stage_run_id = ? AND lease_owner = ? AND status = 'running'
                  AND lease_expires_at > ?
                """,
                (lease_expires_at, stage_run_id, lease_owner, now),
            ).rowcount
        return updated == 1

    def has_live_stage_run(
        self, task_id: str, *, stage_id: str, execution_epoch: int
    ) -> bool:
        """Return whether an unexpired execution lease already owns this stage."""
        task_id = _require_text(task_id, "task_id")
        stage_id = _require_text(stage_id, "stage_id")
        execution_epoch = self._require_positive_int(
            execution_epoch, "execution_epoch"
        )
        now = _utc_now()
        with self._lock:
            self._ensure_open()
            row = self._connection.execute(
                """
                SELECT 1 FROM stage_runs
                WHERE task_id = ? AND stage_id = ? AND execution_epoch = ?
                  AND status = 'running' AND lease_expires_at > ?
                """,
                (task_id, stage_id, execution_epoch, now),
            ).fetchone()
        return row is not None

    def reconcile_succeeded_stage_run(
        self,
        task_id: str,
        *,
        stage_id: str,
        execution_epoch: int,
        next_stage: str | None,
    ) -> dict[str, Any] | None:
        """Advance a task when a prior successful run was committed but not observed."""
        task_id = _require_text(task_id, "task_id")
        stage_id = _require_text(stage_id, "stage_id")
        execution_epoch = self._require_positive_int(
            execution_epoch, "execution_epoch"
        )
        if next_stage is not None:
            next_stage = _require_text(next_stage, "next_stage")
        now = _utc_now()
        with self._write_transaction() as connection:
            self._require_task_exists(connection, task_id)
            task = connection.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            if task["current_stage"] != stage_id or task["status"] not in {
                "ready",
                "running",
            }:
                return None
            succeeded = connection.execute(
                """
                SELECT stage_run_id FROM stage_runs
                WHERE task_id = ? AND stage_id = ? AND execution_epoch = ?
                  AND status = 'succeeded'
                  AND task_execution_epoch = ?
                ORDER BY finished_at DESC, stage_run_id DESC
                LIMIT 1
                """,
                (task_id, stage_id, execution_epoch, task["execution_epoch"]),
            ).fetchone()
            if succeeded is None:
                return None
            connection.execute(
                """
                UPDATE tasks
                SET status = 'ready', current_stage = ?,
                    revision = revision + 1, updated_at = ?
                WHERE task_id = ?
                """,
                (next_stage or stage_id, now, task_id),
            )
            updated = connection.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
        return self._task_from_row(updated)

    def commit_stage_success(
        self,
        stage_run_id: str,
        *,
        lease_owner: str,
        output_artifact_ids: Sequence[str] = (),
        next_stage: str | None = None,
    ) -> dict[str, Any]:
        stage_run_id = _require_text(stage_run_id, "stage_run_id")
        lease_owner = _require_text(lease_owner, "lease_owner")
        output_ids = _require_string_sequence(
            output_artifact_ids, "output_artifact_ids", allow_empty=True
        )
        if next_stage is not None:
            next_stage = _require_text(next_stage, "next_stage")
        now = _utc_now()
        with self._write_transaction() as connection:
            row = self._require_running_stage_run(
                connection, stage_run_id, lease_owner, now
            )
            for artifact_id in output_ids:
                artifact = connection.execute(
                    "SELECT task_id FROM artifacts WHERE artifact_id = ?",
                    (artifact_id,),
                ).fetchone()
                if artifact is None or artifact["task_id"] != row["task_id"]:
                    raise ValueError("output_artifact_ids 必须属于当前任务")
            connection.execute(
                """
                UPDATE stage_runs
                SET status = 'succeeded',
                    output_artifact_ids_json = ?,
                    finished_at = ?
                WHERE stage_run_id = ?
                """,
                (
                    _json_dumps(output_ids, "stage_run.output_artifact_ids"),
                    now,
                    stage_run_id,
                ),
            )
            task_stage = next_stage if next_stage is not None else row["stage_id"]
            connection.execute(
                """
                UPDATE tasks
                SET status = 'ready', current_stage = ?,
                    revision = revision + 1, updated_at = ?
                WHERE task_id = ?
                """,
                (task_stage, now, row["task_id"]),
            )
            committed = connection.execute(
                "SELECT * FROM stage_runs WHERE stage_run_id = ?",
                (stage_run_id,),
            ).fetchone()
        return self._stage_run_from_row(committed)

    def commit_stage_failure(
        self,
        stage_run_id: str,
        *,
        lease_owner: str,
        error_fingerprint: str,
        retry_scope: str | None = None,
        retryable: bool,
        max_attempts: int = 2,
        error_payload: Any = None,
        output_artifact_ids: Sequence[str] = (),
    ) -> dict[str, Any]:
        stage_run_id = _require_text(stage_run_id, "stage_run_id")
        lease_owner = _require_text(lease_owner, "lease_owner")
        error_fingerprint = _require_text(error_fingerprint, "error_fingerprint")
        if retry_scope is not None:
            retry_scope = _require_text(retry_scope, "retry_scope")
        if type(retryable) is not bool:
            raise ValueError("retryable 必须是布尔值")
        max_attempts = self._require_positive_int(max_attempts, "max_attempts")
        output_ids = _require_string_sequence(
            output_artifact_ids, "output_artifact_ids", allow_empty=True
        )
        error_json = _json_dumps(
            {
                "retryable": retryable,
                "payload": error_payload,
                **({"retry_scope": retry_scope} if retry_scope is not None else {}),
            },
            "stage_run.error",
        )
        now = _utc_now()
        with self._write_transaction() as connection:
            row = self._require_running_stage_run(
                connection, stage_run_id, lease_owner, now
            )
            for artifact_id in output_ids:
                artifact = connection.execute(
                    "SELECT task_id FROM artifacts WHERE artifact_id = ?",
                    (artifact_id,),
                ).fetchone()
                if artifact is None or artifact["task_id"] != row["task_id"]:
                    raise ValueError("output_artifact_ids 必须属于当前任务")
            if retry_scope is None:
                same_fingerprint_count = connection.execute(
                    """
                    SELECT COUNT(*) FROM stage_runs
                    WHERE task_id = ? AND stage_id = ? AND execution_epoch = ?
                      AND error_fingerprint = ?
                      AND status IN ('failed', 'blocked')
                    """,
                    (
                        row["task_id"],
                        row["stage_id"],
                        row["execution_epoch"],
                        error_fingerprint,
                    ),
                ).fetchone()[0]
            else:
                scoped_fingerprint = "sha256:" + sha256(
                    _json_dumps(
                        {
                            "error_fingerprint": error_fingerprint,
                            "retry_scope": retry_scope,
                        },
                        "stage_attempt.scoped_fingerprint",
                    ).encode("utf-8")
                ).hexdigest()
                latest_success = connection.execute(
                    """
                    SELECT MAX(finished_at) FROM stage_runs
                    WHERE task_id = ? AND stage_id = ? AND status = 'succeeded'
                    """,
                    (row["task_id"], row["stage_id"]),
                ).fetchone()[0]
                parameters: list[Any] = [
                    row["task_id"],
                    row["stage_id"],
                    scoped_fingerprint,
                ]
                success_clause = ""
                if latest_success is not None:
                    success_clause = " AND created_at > ?"
                    parameters.append(latest_success)
                same_fingerprint_count = connection.execute(
                    """
                    SELECT COUNT(*) FROM stage_attempts
                    WHERE task_id = ? AND stage_id = ?
                      AND error_fingerprint = ?
                    """
                    + success_clause,
                    tuple(parameters),
                ).fetchone()[0]
            status = (
                "blocked"
                if not retryable or same_fingerprint_count + 1 >= max_attempts
                else "failed"
            )
            task_status = "blocked" if status == "blocked" else "needs_revision"
            if retry_scope is not None:
                attempt_number = connection.execute(
                    """
                    SELECT COALESCE(MAX(attempt_number), 0) + 1
                    FROM stage_attempts
                    WHERE task_id = ? AND stage_id = ?
                    """,
                    (row["task_id"], row["stage_id"]),
                ).fetchone()[0]
                connection.execute(
                    """
                    INSERT INTO stage_attempts (
                        attempt_id, task_id, stage_id, attempt_number,
                        error_fingerprint, outcome, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        _new_id(),
                        row["task_id"],
                        row["stage_id"],
                        attempt_number,
                        scoped_fingerprint,
                        status,
                        now,
                    ),
                )
            connection.execute(
                """
                UPDATE stage_runs
                SET status = ?, output_artifact_ids_json = ?, error_fingerprint = ?,
                    error_json = ?, finished_at = ?
                WHERE stage_run_id = ?
                """,
                (
                    status,
                    _json_dumps(output_ids, "stage_run.output_artifact_ids"),
                    error_fingerprint,
                    error_json,
                    now,
                    stage_run_id,
                ),
            )
            connection.execute(
                """
                UPDATE tasks
                SET status = ?, current_stage = ?,
                    revision = revision + 1, updated_at = ?
                WHERE task_id = ?
                """,
                (task_status, row["stage_id"], now, row["task_id"]),
            )
            failed = connection.execute(
                "SELECT * FROM stage_runs WHERE stage_run_id = ?",
                (stage_run_id,),
            ).fetchone()
        return self._stage_run_from_row(failed)

    def commit_stage_auto_rework(
        self,
        stage_run_id: str,
        *,
        lease_owner: str,
        error_fingerprint: str,
        max_auto_reworks: int,
        output_artifact_ids: Sequence[str] = (),
        error_payload: Any = None,
        next_stage: str | None = None,
    ) -> dict[str, Any]:
        """结束本次运行，并在限额内让同一阶段自动重做。"""
        stage_run_id = _require_text(stage_run_id, "stage_run_id")
        lease_owner = _require_text(lease_owner, "lease_owner")
        error_fingerprint = _require_text(error_fingerprint, "error_fingerprint")
        max_auto_reworks = self._require_positive_int(
            max_auto_reworks, "max_auto_reworks"
        )
        output_ids = _require_string_sequence(
            output_artifact_ids, "output_artifact_ids", allow_empty=True
        )
        if next_stage is not None:
            next_stage = _require_text(next_stage, "next_stage")
        now = _utc_now()
        with self._write_transaction() as connection:
            row = self._require_running_stage_run(
                connection, stage_run_id, lease_owner, now
            )
            for artifact_id in output_ids:
                artifact = connection.execute(
                    "SELECT task_id FROM artifacts WHERE artifact_id = ?",
                    (artifact_id,),
                ).fetchone()
                if artifact is None or artifact["task_id"] != row["task_id"]:
                    raise ValueError("output_artifact_ids 必须属于当前任务")
            same_fingerprint_count = connection.execute(
                """
                SELECT COUNT(*) FROM stage_runs
                WHERE task_id = ? AND stage_id = ? AND execution_epoch = ?
                  AND error_fingerprint = ?
                  AND status IN ('failed', 'blocked')
                """,
                (
                    row["task_id"],
                    row["stage_id"],
                    row["execution_epoch"],
                    error_fingerprint,
                ),
            ).fetchone()[0]
            retrying = same_fingerprint_count < max_auto_reworks
            status = "failed" if retrying else "blocked"
            task_status = "ready" if retrying else "blocked"
            task_stage = next_stage if next_stage is not None else row["stage_id"]
            error_json = _json_dumps(
                {
                    "retryable": True,
                    "payload": error_payload,
                    "supervision": {
                        "auto_rework_limit": max_auto_reworks,
                        "completed_auto_reworks": same_fingerprint_count + 1,
                    },
                },
                "stage_run.error",
            )
            connection.execute(
                """
                UPDATE stage_runs
                SET status = ?, output_artifact_ids_json = ?,
                    error_fingerprint = ?, error_json = ?, finished_at = ?
                WHERE stage_run_id = ?
                """,
                (
                    status,
                    _json_dumps(output_ids, "stage_run.output_artifact_ids"),
                    error_fingerprint,
                    error_json,
                    now,
                    stage_run_id,
                ),
            )
            connection.execute(
                """
                UPDATE tasks
                SET status = ?, current_stage = ?,
                    revision = revision + 1, updated_at = ?
                WHERE task_id = ?
                """,
                (task_status, task_stage, now, row["task_id"]),
            )
            committed = connection.execute(
                "SELECT * FROM stage_runs WHERE stage_run_id = ?",
                (stage_run_id,),
            ).fetchone()
        return self._stage_run_from_row(committed)

    def list_recoverable_runs(self, task_id: str | None = None) -> list[dict[str, Any]]:
        clauses = ["status IN ('running', 'in_doubt')"]
        parameters: list[Any] = []
        if task_id is not None:
            clauses.append("task_id = ?")
            parameters.append(_require_text(task_id, "task_id"))
        with self._lock:
            self._ensure_open()
            rows = self._connection.execute(
                f"SELECT * FROM stage_runs WHERE {' AND '.join(clauses)} "
                "ORDER BY started_at, stage_run_id",
                parameters,
            ).fetchall()
        return [self._stage_run_from_row(row) for row in rows]

    def list_stage_runs(self, task_id: str) -> list[dict[str, Any]]:
        task_id = _require_text(task_id, "task_id")
        with self._lock:
            self._ensure_open()
            self._require_task_exists(self._connection, task_id)
            rows = self._connection.execute(
                """
                SELECT * FROM stage_runs
                WHERE task_id = ?
                ORDER BY started_at, stage_run_id
                """,
                (task_id,),
            ).fetchall()
        return [self._stage_run_from_row(row) for row in rows]

    def prepare_tool_operation(
        self,
        task_id: str,
        *,
        stage_id: str,
        operation_key: str,
        input_artifact_id: str,
        input_content_hash: str,
        request_metadata: dict[str, Any],
        actor_context: ActorContext,
    ) -> dict[str, Any]:
        task_id = _require_text(task_id, "task_id")
        stage_id = _require_text(stage_id, "stage_id")
        operation_key = _require_text(operation_key, "operation_key")
        input_artifact_id = _require_text(
            input_artifact_id, "input_artifact_id"
        )
        input_content_hash = _require_text(
            input_content_hash, "input_content_hash"
        )
        if not isinstance(request_metadata, dict):
            raise ValueError("request_metadata 必须是对象")
        verified_actor = self._require_tool_actor(actor_context)
        request_json = _json_dumps(
            request_metadata, "tool_operation.request_metadata"
        )
        now = _utc_now()
        with self._write_transaction() as connection:
            self._require_task_exists(connection, task_id)
            artifact = connection.execute(
                """
                SELECT task_id, content_hash, status
                FROM artifacts WHERE artifact_id = ?
                """,
                (input_artifact_id,),
            ).fetchone()
            if artifact is None:
                raise KeyError(f"输入 artifact 不存在：{input_artifact_id}")
            if artifact["task_id"] != task_id:
                raise ValueError("工具操作输入 artifact 不属于当前任务")
            if artifact["content_hash"] != input_content_hash:
                raise ValueError("工具操作输入 artifact 哈希不匹配")
            if artifact["status"] != "active":
                raise ValueError("工具操作只能绑定当前 active artifact")

            existing = connection.execute(
                "SELECT * FROM tool_operations WHERE operation_key = ?",
                (operation_key,),
            ).fetchone()
            if existing is not None:
                expected_binding = (
                    task_id,
                    stage_id,
                    input_artifact_id,
                    input_content_hash,
                    verified_actor.actor_id,
                    request_json,
                )
                actual_binding = (
                    existing["task_id"],
                    existing["stage_id"],
                    existing["input_artifact_id"],
                    existing["input_content_hash"],
                    existing["actor"],
                    existing["request_json"],
                )
                if actual_binding != expected_binding:
                    raise ValueError("operation_key 已绑定到不同的工具操作")
                return self._tool_operation_from_row(existing)

            operation_id = _new_id()
            connection.execute(
                """
                INSERT INTO tool_operations (
                    operation_id, task_id, stage_id, operation_key,
                    input_artifact_id, input_content_hash, actor, status,
                    request_json, receipt_json, probe_json, error_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    operation_id,
                    task_id,
                    stage_id,
                    operation_key,
                    input_artifact_id,
                    input_content_hash,
                    verified_actor.actor_id,
                    "prepared",
                    request_json,
                    None,
                    None,
                    None,
                    now,
                    now,
                ),
            )
            row = connection.execute(
                "SELECT * FROM tool_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
        return self._tool_operation_from_row(row)

    def mark_tool_operation_executing(
        self,
        operation_id: str,
        *,
        actor_context: ActorContext,
        target_ref: str | None = None,
    ) -> dict[str, Any]:
        operation_id = _require_text(operation_id, "operation_id")
        verified_actor = self._require_tool_actor(actor_context)
        if target_ref is not None:
            target_ref = _require_text(target_ref, "target_ref")
        with self._write_transaction() as connection:
            row = connection.execute(
                "SELECT * FROM tool_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"工具操作不存在：{operation_id}")
            if row["actor"] != verified_actor.actor_id:
                raise ValueError("工具操作 actor 不匹配")
            if row["status"] == "executing":
                raise ValueError("工具操作已有执行者，禁止重复执行")
            if row["status"] != "prepared":
                raise ValueError(f"工具操作状态不可进入 executing：{row['status']}")
            connection.execute(
                """
                UPDATE tool_operations
                SET status = 'executing', updated_at = ?,
                    probe_json = COALESCE(?, probe_json)
                WHERE operation_id = ? AND status = 'prepared'
                """,
                (_utc_now(), None if target_ref is None else _json_dumps(
                    {"target_ref": target_ref}, "tool_operation.probe"
                ), operation_id),
            )
            row = connection.execute(
                "SELECT * FROM tool_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
        return self._tool_operation_from_row(row)

    def record_tool_operation_prewrite_refusal(
        self,
        operation_id: str,
        *,
        actor_context: ActorContext,
        error: Mapping[str, Any],
        probe: Any = None,
    ) -> dict[str, Any]:
        """写入前拒绝：保留 prepared，只记录最近一次 probe/error。"""
        operation_id = _require_text(operation_id, "operation_id")
        if not isinstance(error, Mapping):
            raise ValueError("tool_operation.error 必须是对象")
        code = error.get("code")
        message = error.get("message")
        if not isinstance(code, str) or not code.strip():
            raise ValueError("tool_operation.error.code 必须是非空字符串")
        if not isinstance(message, str) or not message.strip():
            raise ValueError("tool_operation.error.message 必须是非空字符串")
        verified_actor = self._require_tool_actor(actor_context)
        probe_json = (
            None if probe is None else _json_dumps(probe, "tool_operation.probe")
        )
        error_json = _json_dumps(
            {"code": code.strip(), "message": message.strip()},
            "tool_operation.error",
        )
        with self._write_transaction() as connection:
            row = connection.execute(
                "SELECT * FROM tool_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"工具操作不存在：{operation_id}")
            if row["actor"] != verified_actor.actor_id:
                raise ValueError("工具操作 actor 不匹配")
            if row["status"] != "prepared":
                raise ValueError(
                    f"仅 prepared 工具操作可记录写入前拒绝：{row['status']}"
                )
            connection.execute(
                """
                UPDATE tool_operations
                SET probe_json = ?, error_json = ?, updated_at = ?
                WHERE operation_id = ?
                """,
                (probe_json, error_json, _utc_now(), operation_id),
            )
            row = connection.execute(
                "SELECT * FROM tool_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
        return self._tool_operation_from_row(row)

    def record_tool_operation_execution_note(
        self,
        operation_id: str,
        *,
        actor_context: ActorContext,
        error: Mapping[str, Any],
        probe: Any = None,
    ) -> dict[str, Any]:
        """Persist an uncertain write outcome while retaining executing for reconciliation."""
        operation_id = _require_text(operation_id, "operation_id")
        if not isinstance(error, Mapping):
            raise ValueError("tool_operation.error 必须是对象")
        code = _require_text(error.get("code"), "tool_operation.error.code")
        message = _require_text(error.get("message"), "tool_operation.error.message")
        verified_actor = self._require_tool_actor(actor_context)
        probe_json = (
            None if probe is None else _json_dumps(probe, "tool_operation.probe")
        )
        error_json = _json_dumps(
            {"code": code, "message": message}, "tool_operation.error"
        )
        with self._write_transaction() as connection:
            row = connection.execute(
                "SELECT * FROM tool_operations WHERE operation_id = ?", (operation_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"工具操作不存在：{operation_id}")
            if row["actor"] != verified_actor.actor_id:
                raise ValueError("工具操作 actor 不匹配")
            if row["status"] != "executing":
                raise ValueError(
                    f"仅 executing 工具操作可记录执行注记：{row['status']}"
                )
            connection.execute(
                """
                UPDATE tool_operations
                SET probe_json = COALESCE(?, probe_json), error_json = ?, updated_at = ?
                WHERE operation_id = ?
                """,
                (probe_json, error_json, _utc_now(), operation_id),
            )
            row = connection.execute(
                "SELECT * FROM tool_operations WHERE operation_id = ?", (operation_id,)
            ).fetchone()
        return self._tool_operation_from_row(row)

    def reopen_prewrite_blocked_tool_operation(
        self,
        operation_id: str,
        *,
        actor_context: ActorContext,
        allowed_codes: frozenset[str] | set[str],
    ) -> dict[str, Any]:
        """把写入前误终态的 blocked 操作重开为 prepared，供环境修复后重试。"""
        operation_id = _require_text(operation_id, "operation_id")
        if not isinstance(allowed_codes, (set, frozenset)) or not allowed_codes:
            raise ValueError("allowed_codes 必须是非空集合")
        verified_actor = self._require_tool_actor(actor_context)
        with self._write_transaction() as connection:
            row = connection.execute(
                "SELECT * FROM tool_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"工具操作不存在：{operation_id}")
            if row["actor"] != verified_actor.actor_id:
                raise ValueError("工具操作 actor 不匹配")
            if row["status"] != "blocked":
                raise ValueError(f"仅 blocked 工具操作可重开：{row['status']}")
            error = {}
            if row["error_json"]:
                try:
                    parsed = json.loads(row["error_json"])
                except json.JSONDecodeError as exc:
                    raise ValueError("工具操作 error 损坏，禁止重开") from exc
                if isinstance(parsed, dict):
                    error = parsed
            code = error.get("code")
            if code not in allowed_codes:
                raise ValueError(f"该阻断码不可自动重开：{code!r}")
            connection.execute(
                """
                UPDATE tool_operations
                SET status = 'prepared',
                    receipt_json = NULL,
                    error_json = NULL,
                    updated_at = ?
                WHERE operation_id = ?
                """,
                (_utc_now(), operation_id),
            )
            row = connection.execute(
                "SELECT * FROM tool_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
        return self._tool_operation_from_row(row)

    def complete_tool_operation(
        self,
        operation_id: str,
        *,
        outcome: str,
        actor_context: ActorContext,
        receipt: Any = None,
        probe: Any = None,
        error: Any = None,
    ) -> dict[str, Any]:
        operation_id = _require_text(operation_id, "operation_id")
        if outcome not in {"applied", "reconciled", "blocked"}:
            raise ValueError(f"工具操作 outcome 无效：{outcome!r}")
        verified_actor = self._require_tool_actor(actor_context)
        receipt_json = (
            None
            if receipt is None
            else _json_dumps(receipt, "tool_operation.receipt")
        )
        probe_json = (
            None if probe is None else _json_dumps(probe, "tool_operation.probe")
        )
        error_json = (
            None if error is None else _json_dumps(error, "tool_operation.error")
        )
        if outcome == "applied" and receipt_json is None:
            raise ValueError("applied 工具操作必须包含 receipt")
        if outcome == "reconciled" and probe_json is None:
            raise ValueError("reconciled 工具操作必须包含 probe")
        if outcome == "blocked" and error_json is None:
            raise ValueError("blocked 工具操作必须包含 error")

        with self._write_transaction() as connection:
            row = connection.execute(
                "SELECT * FROM tool_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"工具操作不存在：{operation_id}")
            if row["actor"] != verified_actor.actor_id:
                raise ValueError("工具操作 actor 不匹配")
            if row["status"] in {"applied", "reconciled", "blocked"}:
                if (
                    row["status"] == outcome
                    and row["receipt_json"] == receipt_json
                    and row["probe_json"] == probe_json
                    and row["error_json"] == error_json
                ):
                    return self._tool_operation_from_row(row)
                raise ValueError(f"工具操作终态不可修改：{row['status']}")
            allowed = {
                "prepared": {"reconciled", "blocked"},
                "executing": {"applied", "reconciled", "blocked"},
            }
            if outcome not in allowed[row["status"]]:
                raise ValueError(
                    f"工具操作状态流转无效：{row['status']} -> {outcome}"
                )
            connection.execute(
                """
                UPDATE tool_operations
                SET status = ?, receipt_json = ?, probe_json = ?,
                    error_json = ?, updated_at = ?
                WHERE operation_id = ?
                """,
                (
                    outcome,
                    receipt_json,
                    probe_json,
                    error_json,
                    _utc_now(),
                    operation_id,
                ),
            )
            row = connection.execute(
                "SELECT * FROM tool_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
        return self._tool_operation_from_row(row)

    def get_tool_operation(self, operation_key: str) -> dict[str, Any]:
        operation_key = _require_text(operation_key, "operation_key")
        with self._lock:
            self._ensure_open()
            row = self._connection.execute(
                "SELECT * FROM tool_operations WHERE operation_key = ?",
                (operation_key,),
            ).fetchone()
        if row is None:
            raise KeyError(f"工具操作不存在：{operation_key}")
        return self._tool_operation_from_row(row)

    def list_tool_operations(self, task_id: str) -> list[dict[str, Any]]:
        task_id = _require_text(task_id, "task_id")
        with self._lock:
            self._ensure_open()
            rows = self._connection.execute(
                """
                SELECT * FROM tool_operations
                WHERE task_id = ? ORDER BY created_at, operation_id
                """,
                (task_id,),
            ).fetchall()
        return [self._tool_operation_from_row(row) for row in rows]

    def list_tool_operation_summary_sources(
        self, task_id: str, *, limit: int
    ) -> list[dict[str, Any]]:
        """Return only fields permitted by the browser audit projection.

        Raw request, receipt, probe, and error documents intentionally never
        cross the StateStore boundary for the formal read-only endpoint.
        """

        task_id = _require_text(task_id, "task_id")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("limit 必须是 1 到 100 的整数")
        with self._lock:
            self._ensure_open()
            self._require_task_exists(self._connection, task_id)
            rows = self._connection.execute(
                """
                SELECT operation_id, operation_key, stage_id, actor, status,
                       input_artifact_id, input_content_hash,
                       created_at, updated_at,
                       CASE
                           WHEN json_valid(request_json)
                           THEN json_extract(request_json, '$.platform')
                       END AS summary_platform,
                       CASE
                           WHEN json_valid(request_json)
                           THEN json_extract(request_json, '$.scope')
                       END AS summary_scope,
                       CASE
                           WHEN json_valid(request_json)
                                AND json_type(
                                    request_json, '$.target_platforms'
                                ) = 'array'
                           THEN json_extract(
                               request_json, '$.target_platforms[0]'
                           )
                       END AS summary_target_platform,
                       CASE
                           WHEN json_valid(request_json)
                                AND json_type(
                                    request_json, '$.target_platforms'
                                ) = 'array'
                           THEN json_array_length(
                               request_json, '$.target_platforms'
                           )
                       END AS summary_target_platform_count,
                       CASE
                           WHEN error_json IS NOT NULL
                                AND json_valid(error_json)
                           THEN json_extract(error_json, '$.code')
                       END AS summary_error_code,
                       CASE WHEN error_json IS NULL THEN 0 ELSE 1 END
                           AS summary_has_error
                FROM tool_operations
                WHERE task_id = ?
                ORDER BY created_at DESC, operation_id DESC
                LIMIT ?
                """,
                (task_id, limit + 1),
            ).fetchall()
        return [
            {key: row[key] for key in row.keys()}
            for row in rows
        ]

    def find_suspected_interrupted_tool_operations(
        self, *, stale_after_seconds: float = 300
    ) -> list[dict[str, Any]]:
        """Report stale executing operations without changing recovery state."""
        if (
            isinstance(stale_after_seconds, bool)
            or not isinstance(stale_after_seconds, (int, float))
            or stale_after_seconds < 0
        ):
            raise ValueError("stale_after_seconds 必须是非负数")
        cutoff = _utc_from_timestamp(time.time() - float(stale_after_seconds))
        with self._lock:
            self._ensure_open()
            rows = self._connection.execute(
                """
                SELECT * FROM tool_operations
                WHERE status = 'executing' AND updated_at <= ?
                ORDER BY updated_at, operation_id
                """,
                (cutoff,),
            ).fetchall()
        return [self._tool_operation_from_row(row) for row in rows]

    def list_filled_platform_fingerprints(
        self, platform: str
    ) -> list[dict[str, Any]]:
        """跨任务收集本系统历史成功填充回执中的编辑器内容指纹。

        指纹来自填充后回读（editor_probe.status == "matches"），
        用于识别“旧草稿内容是否为本系统上次填充残留”，从而允许安全覆盖。

        回读同时带有 ``title_hash`` / ``body_hash``（正文规范化后的 SHA-256）。
        只交出长度与媒体数量时，调用方拿不到任何精确身份，旧自动草稿永远
        认不出来；因此这里把两个文本指纹一并透出，长度仅作诊断参考。
        """
        platform = _require_text(platform, "platform")
        fingerprints: list[dict[str, Any]] = []
        with self._lock:
            self._ensure_open()
            rows = self._connection.execute(
                """
                SELECT receipt_json FROM tool_operations
                WHERE status = 'applied' AND receipt_json IS NOT NULL
                ORDER BY created_at DESC
                LIMIT 500
                """
            ).fetchall()
        for row in rows:
            try:
                receipt = _json_loads(row["receipt_json"], "tool_operations.receipt_json")
            except ValueError:
                continue
            if not isinstance(receipt, dict):
                continue
            results = receipt.get("platform_results")
            if not isinstance(results, dict):
                continue
            result = results.get(platform)
            if not isinstance(result, dict):
                continue
            editor_probe = result.get("editor_probe")
            if not isinstance(editor_probe, dict):
                continue
            if editor_probe.get("status") != "matches":
                continue
            body_length = editor_probe.get("body_length")
            if not isinstance(body_length, (int, float)) or isinstance(
                body_length, bool
            ):
                continue
            fingerprints.append(
                {
                    "title_length": editor_probe.get("title_length"),
                    "body_length": float(body_length),
                    "media_count": editor_probe.get("media_count"),
                    **{
                        field: digest
                        for field in ("title_hash", "body_hash")
                        if isinstance(
                            digest := editor_probe.get(field), str
                        )
                        and len(digest.strip()) == 64
                    },
                }
            )
        return fingerprints

    def open_gate_instance(
        self,
        task_id: str,
        *,
        gate_id: str,
        stage_id: str,
        required_artifact_ids: Sequence[str],
        execution_epoch: int = 1,
    ) -> dict[str, Any]:
        _require_text(task_id, "task_id")
        gate_id = _require_text(gate_id, "gate_id")
        stage_id = _require_text(stage_id, "stage_id")
        execution_epoch = self._require_positive_int(
            execution_epoch, "execution_epoch"
        )
        artifact_ids = _require_string_sequence(
            required_artifact_ids, "required_artifact_ids", allow_empty=False
        )
        artifact_ids_json = _json_dumps(
            artifact_ids, "gate_instance.required_artifact_ids"
        )
        now = _utc_now()
        with self._write_transaction() as connection:
            self._require_task_exists(connection, task_id)
            existing = connection.execute(
                """
                SELECT * FROM gate_instances
                WHERE task_id = ? AND stage_id = ? AND execution_epoch = ?
                  AND status = 'open'
                """,
                (task_id, stage_id, execution_epoch),
            ).fetchone()
            if existing is not None:
                if existing["gate_id"] != gate_id:
                    raise ValueError("已打开门禁的 gate_id 不一致")
                if existing["required_artifact_ids_json"] != artifact_ids_json:
                    raise ValueError("已打开门禁的 artifact 绑定不一致")
                return self._gate_instance_from_row(existing)
            required_artifacts: list[dict[str, str]] = []
            for artifact_id in artifact_ids:
                artifact = connection.execute(
                    "SELECT * FROM artifacts WHERE artifact_id = ?",
                    (artifact_id,),
                ).fetchone()
                if artifact is None or artifact["task_id"] != task_id:
                    raise ValueError("required_artifact_ids 必须属于当前任务")
                self._verify_artifact_row(artifact)
                required_artifacts.append(
                    {
                        "artifact_id": artifact["artifact_id"],
                        "content_hash": artifact["content_hash"],
                    }
                )
            gate_instance_id = _new_id()
            connection.execute(
                """
                INSERT INTO gate_instances (
                    gate_instance_id, task_id, gate_id, stage_id,
                    execution_epoch, status, required_artifact_ids_json,
                    required_artifacts_json, decision_id, opened_at, resolved_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    gate_instance_id,
                    task_id,
                    gate_id,
                    stage_id,
                    execution_epoch,
                    "open",
                    artifact_ids_json,
                    _json_dumps(
                        required_artifacts, "gate_instance.required_artifacts"
                    ),
                    None,
                    now,
                    None,
                ),
            )
            connection.execute(
                """
                UPDATE tasks
                SET status = 'waiting_human', current_stage = ?,
                    revision = revision + 1, updated_at = ?
                WHERE task_id = ?
                """,
                (stage_id, now, task_id),
            )
            row = connection.execute(
                "SELECT * FROM gate_instances WHERE gate_instance_id = ?",
                (gate_instance_id,),
            ).fetchone()
        return self._gate_instance_from_row(row)

    def get_gate_instance(self, gate_instance_id: str) -> dict[str, Any]:
        gate_instance_id = _require_text(
            gate_instance_id, "gate_instance_id"
        )
        with self._lock:
            self._ensure_open()
            row = self._connection.execute(
                "SELECT * FROM gate_instances WHERE gate_instance_id = ?",
                (gate_instance_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"门禁实例不存在：{gate_instance_id}")
        return self._gate_instance_from_row(row)

    def list_gate_instances(
        self, task_id: str, status: str | None = None
    ) -> list[dict[str, Any]]:
        task_id = _require_text(task_id, "task_id")
        parameters: list[Any] = [task_id]
        sql = "SELECT * FROM gate_instances WHERE task_id = ?"
        if status is not None:
            if status not in GATE_INSTANCE_STATUSES:
                raise ValueError(f"门禁实例状态无效：{status!r}")
            sql += " AND status = ?"
            parameters.append(status)
        sql += " ORDER BY opened_at, gate_instance_id"
        with self._lock:
            self._ensure_open()
            rows = self._connection.execute(sql, parameters).fetchall()
        return [self._gate_instance_from_row(row) for row in rows]

    def resolve_gate_instance(
        self, gate_instance_id: str, decision_id: str
    ) -> dict[str, Any]:
        gate_instance_id = _require_text(gate_instance_id, "gate_instance_id")
        decision_id = _require_text(decision_id, "decision_id")
        now = _utc_now()
        with self._write_transaction() as connection:
            gate = connection.execute(
                "SELECT * FROM gate_instances WHERE gate_instance_id = ?",
                (gate_instance_id,),
            ).fetchone()
            if gate is None:
                raise KeyError(f"门禁实例不存在：{gate_instance_id}")
            if gate["status"] == "resolved":
                if gate["decision_id"] != decision_id:
                    raise ValueError("门禁实例已由其他决定关闭")
                return self._gate_instance_from_row(gate)
            if gate["status"] != "open":
                raise ValueError("只有 open 门禁实例可以关闭")
            decision = connection.execute(
                "SELECT * FROM gate_decisions WHERE decision_id = ?",
                (decision_id,),
            ).fetchone()
            if decision is None:
                raise ValueError("门禁决定不存在")
            if decision["task_id"] != gate["task_id"]:
                raise ValueError("门禁决定不属于当前任务")
            if decision["gate_id"] != gate["gate_id"]:
                raise ValueError("门禁决定与门禁实例不匹配")
            if decision["created_at"] <= gate["opened_at"]:
                raise ValueError("门禁决定早于当前门禁实例，不能复用")
            if gate["stage_id"] in {
                "manual_publish_gate",
                "first_comment_publish_gate",
            }:
                if (
                    decision["gate_type"] not in {"manual_publish", "manual_review"}
                    or decision["actor_type"] != "user"
                    or decision["decision"] != "confirm_manual_action"
                ):
                    raise ValueError("手动发布门禁必须由用户人工确认")
            elif (
                decision["gate_type"] != "manual_review"
                or decision["actor_type"] != "user"
                or decision["decision"] == "confirm_manual_action"
            ):
                raise ValueError("人工门禁只能由用户的人工复核决定关闭")
            for reference in _json_loads(
                gate["required_artifacts_json"],
                "gate_instances.required_artifacts_json",
            ):
                artifact_id = _require_text(
                    reference.get("artifact_id"),
                    "gate_instance.required_artifacts.artifact_id",
                )
                expected_hash = _require_text(
                    reference.get("content_hash"),
                    "gate_instance.required_artifacts.content_hash",
                )
                artifact = connection.execute(
                    "SELECT * FROM artifacts WHERE artifact_id = ?",
                    (artifact_id,),
                ).fetchone()
                if artifact is None or artifact["task_id"] != gate["task_id"]:
                    raise ValueError("门禁绑定 artifact 不属于当前任务")
                if artifact["content_hash"] != expected_hash:
                    raise ValueError("门禁绑定 artifact hash 不一致")
                if artifact["status"] not in {"active", "published_locked"}:
                    raise ValueError("门禁绑定 artifact 已不是当前有效版本")
                self._verify_artifact_row(artifact)
            connection.execute(
                """
                UPDATE gate_instances
                SET status = 'resolved', decision_id = ?, resolved_at = ?
                WHERE gate_instance_id = ?
                """,
                (decision_id, now, gate_instance_id),
            )
            task_status = (
                "needs_revision"
                if decision["decision"] in {"rework", "reject"}
                else "ready"
            )
            connection.execute(
                """
                UPDATE tasks
                SET status = ?, current_stage = ?,
                    revision = revision + 1, updated_at = ?
                WHERE task_id = ?
                """,
                (task_status, gate["stage_id"], now, gate["task_id"]),
            )
            row = connection.execute(
                "SELECT * FROM gate_instances WHERE gate_instance_id = ?",
                (gate_instance_id,),
            ).fetchone()
        return self._gate_instance_from_row(row)

    def cancel_gate_instance(self, gate_instance_id: str) -> dict[str, Any]:
        """撤销因流程回退而失效的开放门禁，不伪造人工决定。"""
        gate_instance_id = _require_text(gate_instance_id, "gate_instance_id")
        with self._write_transaction() as connection:
            gate = connection.execute(
                "SELECT * FROM gate_instances WHERE gate_instance_id = ?",
                (gate_instance_id,),
            ).fetchone()
            if gate is None:
                raise KeyError(f"门禁实例不存在：{gate_instance_id}")
            if gate["status"] == "cancelled":
                return self._gate_instance_from_row(gate)
            if gate["status"] != "open":
                raise ValueError("只有 open 门禁实例可以撤销")
            connection.execute(
                """
                UPDATE gate_instances
                SET status = 'cancelled'
                WHERE gate_instance_id = ?
                """,
                (gate_instance_id,),
            )
            row = connection.execute(
                "SELECT * FROM gate_instances WHERE gate_instance_id = ?",
                (gate_instance_id,),
            ).fetchone()
        return self._gate_instance_from_row(row)
    def update_open_gate_required_artifacts(
        self,
        gate_instance_id: str,
        required_artifact_ids: Sequence[str],
    ) -> dict[str, Any]:
        """更新处于 open 状态门禁绑定的有效 artifact 列表（用于前置产物被最新有效版本替换时的同步）。"""
        gate_instance_id = _require_text(gate_instance_id, "gate_instance_id")
        artifact_ids = _require_string_sequence(
            required_artifact_ids, "required_artifact_ids", allow_empty=False
        )
        artifact_ids_json = _json_dumps(
            artifact_ids, "gate_instance.required_artifact_ids"
        )
        with self._write_transaction() as connection:
            gate = connection.execute(
                "SELECT * FROM gate_instances WHERE gate_instance_id = ?",
                (gate_instance_id,),
            ).fetchone()
            if gate is None:
                raise KeyError(f"门禁实例不存在：{gate_instance_id}")
            if gate["status"] != "open":
                raise ValueError("只有 open 状态的门禁实例可以更新绑定产物")
            task_id = gate["task_id"]
            required_artifacts: list[dict[str, str]] = []
            for artifact_id in artifact_ids:
                artifact = connection.execute(
                    "SELECT * FROM artifacts WHERE artifact_id = ?",
                    (artifact_id,),
                ).fetchone()
                if artifact is None or artifact["task_id"] != task_id:
                    raise ValueError("required_artifact_ids 必须属于当前任务")
                self._verify_artifact_row(artifact)
                required_artifacts.append(
                    {
                        "artifact_id": artifact["artifact_id"],
                        "content_hash": artifact["content_hash"],
                    }
                )
            connection.execute(
                """
                UPDATE gate_instances
                SET required_artifact_ids_json = ?,
                    required_artifacts_json = ?
                WHERE gate_instance_id = ?
                """,
                (
                    artifact_ids_json,
                    _json_dumps(required_artifacts, "gate_instance.required_artifacts"),
                    gate_instance_id,
                ),
            )
            row = connection.execute(
                "SELECT * FROM gate_instances WHERE gate_instance_id = ?",
                (gate_instance_id,),
            ).fetchone()
        return self._gate_instance_from_row(row)


    def require_stage_run_current(self, stage_run_id: str, *, lease_owner: str) -> None:
        with self._write_transaction() as connection:
            self._require_running_stage_run(connection, stage_run_id, lease_owner, _utc_now())

    def _require_running_stage_run(
        self,
        connection: sqlite3.Connection,
        stage_run_id: str,
        lease_owner: str,
        now: str,
    ) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM stage_runs WHERE stage_run_id = ?",
            (stage_run_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"阶段运行不存在：{stage_run_id}")
        if row["status"] != "running":
            raise ValueError("阶段运行不是 running 状态")
        if row["lease_owner"] != lease_owner:
            raise ValueError("阶段运行 lease 所有者不匹配")
        if row["lease_expires_at"] <= now:
            raise ValueError("阶段运行 lease 已过期")
        task = connection.execute(
            "SELECT execution_epoch, deleted_at FROM tasks WHERE task_id = ?", (row["task_id"],)
        ).fetchone()
        if task is None or task["deleted_at"] is not None:
            raise ValueError("阶段所属任务已删除")
        if task["execution_epoch"] != row["task_execution_epoch"]:
            raise ValueError("阶段运行属于已失效的任务轮次")
        return row

    @staticmethod
    def _stage_run_from_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "stage_run_id": row["stage_run_id"],
            "task_id": row["task_id"],
            "stage_id": row["stage_id"],
            "execution_epoch": row["execution_epoch"],
            "task_execution_epoch": row["task_execution_epoch"],
            "attempt_number": row["attempt_number"],
            "idempotency_key": row["idempotency_key"],
            "lease_owner": row["lease_owner"],
            "lease_expires_at": row["lease_expires_at"],
            "status": row["status"],
            "output_artifact_ids": _json_loads(
                row["output_artifact_ids_json"],
                "stage_runs.output_artifact_ids_json",
            ),
            "error_fingerprint": row["error_fingerprint"],
            "error": (
                None
                if row["error_json"] is None
                else _json_loads(row["error_json"], "stage_runs.error_json")
            ),
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
        }

    @staticmethod
    def _tool_operation_from_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "operation_id": row["operation_id"],
            "task_id": row["task_id"],
            "stage_id": row["stage_id"],
            "operation_key": row["operation_key"],
            "input_artifact_id": row["input_artifact_id"],
            "input_content_hash": row["input_content_hash"],
            "actor": row["actor"],
            "status": row["status"],
            "request_metadata": _json_loads(
                row["request_json"], "tool_operations.request_json"
            ),
            "receipt": (
                None
                if row["receipt_json"] is None
                else _json_loads(
                    row["receipt_json"], "tool_operations.receipt_json"
                )
            ),
            "probe": (
                None
                if row["probe_json"] is None
                else _json_loads(row["probe_json"], "tool_operations.probe_json")
            ),
            "error": (
                None
                if row["error_json"] is None
                else _json_loads(row["error_json"], "tool_operations.error_json")
            ),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _gate_instance_from_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "gate_instance_id": row["gate_instance_id"],
            "task_id": row["task_id"],
            "gate_id": row["gate_id"],
            "stage_id": row["stage_id"],
            "execution_epoch": row["execution_epoch"],
            "status": row["status"],
            "required_artifact_ids": _json_loads(
                row["required_artifact_ids_json"],
                "gate_instances.required_artifact_ids_json",
            ),
            "required_artifacts": _json_loads(
                row["required_artifacts_json"],
                "gate_instances.required_artifacts_json",
            ),
            "decision_id": row["decision_id"],
            "opened_at": row["opened_at"],
            "resolved_at": row["resolved_at"],
        }

    def record_error(
        self,
        task_id: str,
        category: str,
        code: str,
        severity: str,
        stage_id: str,
        agent_id: str,
        message: str,
        retryable: bool,
        idempotent: bool,
        evidence: Sequence[Any] = (),
    ) -> dict[str, Any]:
        _require_text(task_id, "task_id")
        category = _require_text(category, "category")
        code = _require_text(code, "code")
        severity = _require_text(severity, "severity")
        stage_id = _require_text(stage_id, "stage_id")
        agent_id = _require_text(agent_id, "agent_id")
        message = _require_text(message, "message")
        if type(retryable) is not bool or type(idempotent) is not bool:
            raise ValueError("retryable 和 idempotent 必须是布尔值")
        if isinstance(evidence, (str, bytes)) or not isinstance(evidence, (list, tuple)):
            raise ValueError("evidence 必须是数组")
        redacted_message = _redact_text(message)
        evidence_json = _json_dumps(
            _redact_value(list(evidence)), "error.evidence"
        )
        error_id = _new_id()
        with self._write_transaction() as connection:
            self._require_task_exists(connection, task_id)
            connection.execute(
                """
                INSERT INTO errors (
                    error_id, task_id, category, code, severity, stage_id,
                    agent_id, message, retryable, idempotent, evidence_json,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    error_id,
                    task_id,
                    category,
                    code,
                    severity,
                    stage_id,
                    agent_id,
                    redacted_message,
                    int(retryable),
                    int(idempotent),
                    evidence_json,
                    _utc_now(),
                ),
            )
            row = connection.execute(
                "SELECT * FROM errors WHERE error_id = ?", (error_id,)
            ).fetchone()
        return self._error_from_row(row)

    def list_errors(self, task_id: str) -> list[dict[str, Any]]:
        _require_text(task_id, "task_id")
        with self._lock:
            self._ensure_open()
            rows = self._connection.execute(
                "SELECT * FROM errors WHERE task_id = ? ORDER BY created_at, error_id",
                (task_id,),
            ).fetchall()
        return [self._error_from_row(row) for row in rows]

    @staticmethod
    def _error_from_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "error_id": row["error_id"],
            "task_id": row["task_id"],
            "category": row["category"],
            "code": row["code"],
            "severity": row["severity"],
            "stage_id": row["stage_id"],
            "agent_id": row["agent_id"],
            "message": row["message"],
            "retryable": bool(row["retryable"]),
            "idempotent": bool(row["idempotent"]),
            "evidence": _json_loads(row["evidence_json"], "errors.evidence_json"),
            "created_at": row["created_at"],
        }

    def record_gate_decision(
        self,
        task_id: str,
        gate_id: str,
        decision: str,
        *,
        actor_context: ActorContext,
        gate_type: str,
        evidence: Sequence[Any] = (),
        impact_preview: Any = None,
        delegated_by: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        _require_text(task_id, "task_id")
        gate_id = _require_text(gate_id, "gate_id")
        verified_actor = self._require_verified_actor(actor_context)
        actor = verified_actor.actor_id
        actor_type = verified_actor.actor_type
        if gate_type not in GATE_TYPES:
            raise ValueError(f"gate_type 无效：{gate_type!r}")
        if decision not in GATE_DECISIONS:
            raise ValueError(f"gate decision 无效：{decision!r}")
        if gate_type == "manual_publish" and decision != "confirm_manual_action":
            raise ValueError("manual_publish 只允许 confirm_manual_action")
        if delegated_by is not None:
            if gate_type == "manual_publish":
                raise ValueError("发布门禁不得委派给工具身份")
            if actor_type != "tool" or actor != "tool:operator":
                raise ValueError("委派门禁决定必须由经验证的运营工具身份执行")
            if not isinstance(delegated_by, Mapping):
                raise ValueError("delegated_by 必须是对象")
            if set(delegated_by) != {"grant_id", "run_id", "initiated_by_user"}:
                raise ValueError("delegated_by 字段不完整")
            for field_name in ("grant_id", "run_id", "initiated_by_user"):
                _require_text(delegated_by.get(field_name), f"delegated_by.{field_name}")
        elif gate_type in MANUAL_GATE_TYPES and actor_type != "user":
            raise ValueError("人工门禁决定只能由经验证的用户执行")
        if actor_type == "model":
            raise ValueError("模型身份不得记录门禁决定")
        if isinstance(evidence, (str, bytes)) or not isinstance(evidence, (list, tuple)):
            raise ValueError("evidence 必须是数组")
        evidence_items = list(evidence)
        if delegated_by is not None:
            evidence_items.append(
                {
                    "delegated_by": {
                        key: delegated_by[key]
                        for key in ("grant_id", "run_id", "initiated_by_user")
                    }
                }
            )
        evidence_json = _json_dumps(evidence_items, "gate.evidence")
        impact_json = (
            None
            if impact_preview is None
            else _json_dumps(impact_preview, "gate.impact_preview")
        )
        decision_id = _new_id()
        with self._write_transaction() as connection:
            self._require_task_exists(connection, task_id)
            connection.execute(
                """
                INSERT INTO gate_decisions (
                    decision_id, task_id, gate_id, decision, actor,
                    actor_type, gate_type, evidence_json,
                    impact_preview_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    decision_id,
                    task_id,
                    gate_id,
                    decision,
                    actor,
                    actor_type,
                    gate_type,
                    evidence_json,
                    impact_json,
                    _utc_now(),
                ),
            )
            row = connection.execute(
                "SELECT * FROM gate_decisions WHERE decision_id = ?", (decision_id,)
            ).fetchone()
        return self._gate_decision_from_row(row)

    def list_gate_decisions(self, task_id: str) -> list[dict[str, Any]]:
        _require_text(task_id, "task_id")
        with self._lock:
            self._ensure_open()
            rows = self._connection.execute(
                """
                SELECT * FROM gate_decisions
                WHERE task_id = ? ORDER BY created_at, decision_id
                """,
                (task_id,),
            ).fetchall()
        return [self._gate_decision_from_row(row) for row in rows]

    @staticmethod
    def _gate_decision_from_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "decision_id": row["decision_id"],
            "task_id": row["task_id"],
            "gate_id": row["gate_id"],
            "decision": row["decision"],
            "actor": row["actor"],
            "actor_type": row["actor_type"],
            "gate_type": row["gate_type"],
            "evidence": _json_loads(
                row["evidence_json"], "gate_decisions.evidence_json"
            ),
            "impact_preview": (
                None
                if row["impact_preview_json"] is None
                else _json_loads(
                    row["impact_preview_json"],
                    "gate_decisions.impact_preview_json",
                )
            ),
            "created_at": row["created_at"],
        }

    def create_change_request(
        self,
        task_id: str,
        scope: str,
        target_refs: Sequence[dict[str, Any]],
        instruction: str,
        allowed_fields: Sequence[str] = (),
        protected_fields: Sequence[str] = (),
        impact_preview: Any = None,
        source: str = "user",
    ) -> dict[str, Any]:
        _require_text(task_id, "task_id")
        if scope not in CHANGE_SCOPES:
            raise ValueError(f"change request scope 无效：{scope!r}")
        target_kind = CHANGE_TARGET_KIND_BY_SCOPE[scope]
        targets = _require_target_refs(
            target_refs, target_kind
        )
        if scope == "current_task" and any(
            reference["id"] != task_id for reference in targets
        ):
            raise ValueError("current_task 的 target_refs.id 必须等于当前 task_id")
        instruction = _require_text(instruction, "instruction")
        allowed = _require_string_sequence(
            allowed_fields, "allowed_fields", allow_empty=True
        )
        protected = _require_string_sequence(
            protected_fields, "protected_fields", allow_empty=True
        )
        if set(allowed) & set(protected):
            raise ValueError("allowed_fields 与 protected_fields 不得重叠")
        source = _require_text(source, "source")
        impact_json = (
            None
            if impact_preview is None
            else _json_dumps(impact_preview, "change_request.impact_preview")
        )
        timestamp = _utc_now()
        change_request_id = _new_id()
        with self._write_transaction() as connection:
            task = connection.execute(
                "SELECT workflow_digest FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            if task is None:
                raise KeyError(f"任务不存在：{task_id}")
            if scope == "formal_workflow" and any(
                reference["id"] != task["workflow_digest"] for reference in targets
            ):
                raise ValueError(
                    "formal_workflow 的 target_refs.id 必须等于任务 workflow_digest"
                )
            if scope == "current_artifact":
                for reference in targets:
                    artifact = connection.execute(
                        "SELECT task_id FROM artifacts WHERE artifact_id = ?",
                        (reference["id"],),
                    ).fetchone()
                    if artifact is None or artifact["task_id"] != task_id:
                        raise ValueError(
                            "current_artifact 引用必须存在且属于当前任务"
                        )
            connection.execute(
                """
                INSERT INTO change_requests (
                    change_request_id, task_id, scope, target_kind, target_refs_json,
                    instruction, allowed_fields_json, protected_fields_json,
                    impact_preview_json, source, status, approved_by, approved_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    change_request_id,
                    task_id,
                    scope,
                    target_kind,
                    _json_dumps(targets, "change_request.target_refs"),
                    instruction,
                    _json_dumps(allowed, "change_request.allowed_fields"),
                    _json_dumps(protected, "change_request.protected_fields"),
                    impact_json,
                    source,
                    "pending",
                    None,
                    None,
                    timestamp,
                    timestamp,
                ),
            )
            row = connection.execute(
                "SELECT * FROM change_requests WHERE change_request_id = ?",
                (change_request_id,),
            ).fetchone()
        return self._change_request_from_row(row)

    def get_change_request(self, change_request_id: str) -> dict[str, Any]:
        _require_text(change_request_id, "change_request_id")
        with self._lock:
            self._ensure_open()
            row = self._connection.execute(
                "SELECT * FROM change_requests WHERE change_request_id = ?",
                (change_request_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"修改请求不存在：{change_request_id}")
        return self._change_request_from_row(row)

    def list_change_requests(self, task_id: str) -> list[dict[str, Any]]:
        _require_text(task_id, "task_id")
        with self._lock:
            self._ensure_open()
            rows = self._connection.execute(
                """
                SELECT * FROM change_requests
                WHERE task_id = ? ORDER BY created_at, change_request_id
                """,
                (task_id,),
            ).fetchall()
        return [self._change_request_from_row(row) for row in rows]

    def update_change_request_status(
        self,
        change_request_id: str,
        status: str,
        *,
        actor_context: ActorContext,
    ) -> dict[str, Any]:
        _require_text(change_request_id, "change_request_id")
        verified_actor = self._require_verified_actor(actor_context)
        actor = verified_actor.actor_id
        actor_type = verified_actor.actor_type
        if status not in CHANGE_STATUSES:
            raise ValueError(f"修改请求状态无效：{status!r}")
        with self._write_transaction() as connection:
            row = connection.execute(
                "SELECT * FROM change_requests WHERE change_request_id = ?",
                (change_request_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"修改请求不存在：{change_request_id}")
            current_status = row["status"]
            if current_status == status:
                return self._change_request_from_row(row)
            if status not in CHANGE_TRANSITIONS[current_status]:
                if not CHANGE_TRANSITIONS[current_status]:
                    raise ValueError(f"修改请求终态 {current_status} 不可回退")
                raise ValueError(
                    f"修改请求状态流转无效：{current_status} -> {status}"
                )
            if (
                status == "approved"
                and row["scope"] in PROTECTED_CHANGE_SCOPES
                and actor_type != "user"
            ):
                raise ValueError("长期偏好或正式工作流只能由用户显式批准")
            if status == "applied":
                if actor_type != "system":
                    raise ValueError("applied 只能由经验证的 system 身份执行")
            if status == "approved":
                timestamp = _utc_now()
                connection.execute(
                    """
                    UPDATE change_requests
                    SET status = ?, approved_by = ?, approved_at = ?, updated_at = ?
                    WHERE change_request_id = ?
                    """,
                    (status, actor, timestamp, timestamp, change_request_id),
                )
            else:
                connection.execute(
                    """
                    UPDATE change_requests SET status = ?, updated_at = ?
                    WHERE change_request_id = ?
                    """,
                    (status, _utc_now(), change_request_id),
                )
            row = connection.execute(
                "SELECT * FROM change_requests WHERE change_request_id = ?",
                (change_request_id,),
            ).fetchone()
        return self._change_request_from_row(row)

    @staticmethod
    def _change_request_from_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "change_request_id": row["change_request_id"],
            "task_id": row["task_id"],
            "scope": row["scope"],
            "target_kind": row["target_kind"],
            "target_refs": _json_loads(
                row["target_refs_json"], "change_requests.target_refs_json"
            ),
            "instruction": row["instruction"],
            "allowed_fields": _json_loads(
                row["allowed_fields_json"], "change_requests.allowed_fields_json"
            ),
            "protected_fields": _json_loads(
                row["protected_fields_json"],
                "change_requests.protected_fields_json",
            ),
            "impact_preview": (
                None
                if row["impact_preview_json"] is None
                else _json_loads(
                    row["impact_preview_json"],
                    "change_requests.impact_preview_json",
                )
            ),
            "source": row["source"],
            "status": row["status"],
            "approved_by": row["approved_by"],
            "approved_at": row["approved_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._connection.close()
                self._closed = True

    def __enter__(self) -> StateStore:
        self._ensure_open()
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()


__all__ = ["ActorAuthority", "ActorContext", "StateStore"]
