"""Additive migration. Rollback keeps these evidence tables intact."""
import sqlite3


def migrate_industry_review_corrections(connection: sqlite3.Connection) -> None:
    """v33: append-only successor rows, without altering immutable first reviews."""
    connection.execute('''CREATE TABLE IF NOT EXISTS industry_baseline_review_corrections (
        review_id TEXT PRIMARY KEY,
        snapshot_id TEXT NOT NULL REFERENCES industry_baseline_snapshots(snapshot_id),
        supersedes_review_id TEXT NOT NULL UNIQUE,
        revision_number INTEGER NOT NULL CHECK(revision_number >= 1),
        request_id TEXT NOT NULL, actor TEXT NOT NULL,
        outcomes_json TEXT NOT NULL, note TEXT NOT NULL,
        correction_reason TEXT NOT NULL, payload_sha256 TEXT NOT NULL,
        reviewed_at TEXT NOT NULL,
        UNIQUE(snapshot_id, request_id), UNIQUE(snapshot_id, revision_number))''')
    for action in ('UPDATE', 'DELETE'):
        connection.execute(f'''CREATE TRIGGER IF NOT EXISTS industry_baseline_review_corrections_immutable_{action.lower()}
            BEFORE {action} ON industry_baseline_review_corrections BEGIN
            SELECT RAISE(ABORT, 'frozen industry review corrections are immutable'); END''')


def migrate_industry_baselines(connection: sqlite3.Connection) -> None:
    statements = [
        '''CREATE TABLE IF NOT EXISTS industry_baseline_protocols (
            protocol_id TEXT PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id),
            profile_id TEXT NOT NULL, protocol_json TEXT NOT NULL, protocol_sha256 TEXT NOT NULL,
            created_at TEXT NOT NULL, UNIQUE(project_id, protocol_sha256))''',
        '''CREATE TABLE IF NOT EXISTS industry_baseline_windows (
            window_id TEXT PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id),
            protocol_id TEXT NOT NULL REFERENCES industry_baseline_protocols(protocol_id),
            label TEXT NOT NULL, purpose TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'planned',
            planned_start TEXT NOT NULL, planned_end TEXT NOT NULL, idempotency_key TEXT NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL, control_reason TEXT NOT NULL DEFAULT '',
            UNIQUE(project_id, idempotency_key))''',
        '''CREATE TABLE IF NOT EXISTS industry_baseline_slots (
            slot_id TEXT PRIMARY KEY, window_id TEXT NOT NULL REFERENCES industry_baseline_windows(window_id),
            question_id TEXT NOT NULL, model_name TEXT NOT NULL, repeat INTEGER NOT NULL,
            ordinal INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'missing',
            selected_snapshot_id TEXT, UNIQUE(window_id, question_id, model_name, repeat))''',
        '''CREATE TABLE IF NOT EXISTS industry_baseline_attempts (
            attempt_id TEXT PRIMARY KEY, slot_id TEXT NOT NULL REFERENCES industry_baseline_slots(slot_id),
            request_id TEXT NOT NULL, attempt_number INTEGER NOT NULL, job_id INTEGER UNIQUE,
            status TEXT NOT NULL DEFAULT 'reserved', error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL, completed_at TEXT, UNIQUE(slot_id, attempt_number))''',
        '''CREATE TABLE IF NOT EXISTS industry_baseline_snapshots (
            snapshot_id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL UNIQUE REFERENCES industry_baseline_attempts(attempt_id),
            snapshot_json TEXT NOT NULL, snapshot_sha256 TEXT NOT NULL, frozen_at TEXT NOT NULL)''',
        '''CREATE TABLE IF NOT EXISTS industry_baseline_reviews (
            review_id TEXT PRIMARY KEY, snapshot_id TEXT NOT NULL UNIQUE REFERENCES industry_baseline_snapshots(snapshot_id),
            request_id TEXT NOT NULL, actor TEXT NOT NULL, outcomes_json TEXT NOT NULL,
            note TEXT NOT NULL, reviewed_at TEXT NOT NULL)''',
        '''CREATE TABLE IF NOT EXISTS industry_baseline_evidence_refs (
            snapshot_id TEXT NOT NULL REFERENCES industry_baseline_snapshots(snapshot_id),
            relative_path TEXT NOT NULL, sha256 TEXT NOT NULL, size_bytes INTEGER NOT NULL,
            PRIMARY KEY(snapshot_id, relative_path))''',
        '''CREATE TABLE IF NOT EXISTS industry_baseline_dispatches (
            window_id TEXT NOT NULL REFERENCES industry_baseline_windows(window_id),
            request_id TEXT NOT NULL, limit_count INTEGER NOT NULL, status TEXT NOT NULL,
            owner_pid INTEGER NOT NULL DEFAULT 0, owner_token TEXT NOT NULL DEFAULT '',
            result_json TEXT NOT NULL DEFAULT '{}', PRIMARY KEY(window_id, request_id))''',
        '''CREATE TABLE IF NOT EXISTS industry_baseline_actions (
            action_id TEXT PRIMARY KEY, window_id TEXT NOT NULL REFERENCES industry_baseline_windows(window_id),
            request_id TEXT NOT NULL, action_json TEXT NOT NULL, created_at TEXT NOT NULL,
            UNIQUE(window_id, request_id))''',
        '''CREATE TABLE IF NOT EXISTS industry_baseline_metric_snapshots (
            window_id TEXT NOT NULL REFERENCES industry_baseline_windows(window_id),
            metrics_sha256 TEXT NOT NULL, metrics_version INTEGER NOT NULL,
            metrics_json TEXT NOT NULL, frozen_at TEXT NOT NULL,
            PRIMARY KEY(window_id, metrics_sha256))''',
        '''CREATE TABLE IF NOT EXISTS industry_baseline_conversations (
            protocol_id TEXT NOT NULL REFERENCES industry_baseline_protocols(protocol_id),
            model_name TEXT NOT NULL, account_id INTEGER NOT NULL,
            conversation_identity TEXT NOT NULL,
            attempt_id TEXT NOT NULL REFERENCES industry_baseline_attempts(attempt_id),
            snapshot_id TEXT NOT NULL REFERENCES industry_baseline_snapshots(snapshot_id),
            PRIMARY KEY(protocol_id,model_name,account_id,conversation_identity))''',
        '''CREATE INDEX IF NOT EXISTS industry_baseline_project_windows
            ON industry_baseline_windows(project_id, protocol_id, purpose)''',
        '''CREATE INDEX IF NOT EXISTS industry_baseline_window_slots
            ON industry_baseline_slots(window_id, status, ordinal)''',
    ]
    for statement in statements:
        connection.execute(statement)
    for table in ('industry_baseline_protocols', 'industry_baseline_snapshots', 'industry_baseline_reviews',
                  'industry_baseline_evidence_refs', 'industry_baseline_actions', 'industry_baseline_conversations'):
        for action in ('UPDATE', 'DELETE'):
            connection.execute(f'''CREATE TRIGGER IF NOT EXISTS {table}_immutable_{action.lower()}
                BEFORE {action} ON {table} BEGIN
                SELECT RAISE(ABORT, 'frozen industry evidence is immutable'); END''')
    for action in ('UPDATE', 'DELETE'):
        connection.execute(f'''CREATE TRIGGER IF NOT EXISTS industry_baseline_metric_snapshots_immutable_{action.lower()}
            BEFORE {action} ON industry_baseline_metric_snapshots BEGIN
            SELECT RAISE(ABORT, 'frozen industry metrics are immutable'); END''')
