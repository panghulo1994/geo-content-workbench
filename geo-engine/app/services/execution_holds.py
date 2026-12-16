"""Durable GEO execution stops, independent of authentication and wall-clock expiry.

Read checks never initialize a database. Mutations serialize with queue claims.
Manual and platform stops are independent records and require explicit release.
"""
import json
import ntpath
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from fastapi import HTTPException

from app.db.connection import utc_now


def _model(value: str) -> str:
    result = str(value).strip().casefold()
    if not result:
        raise ValueError('model_name is required')
    return result


def _profile_key(connection, account_id):
    if account_id is None:
        return ''
    row = connection.execute(
        'SELECT p.profile_dir FROM accounts a LEFT JOIN browser_profiles p '
        'ON p.id=a.browser_profile_id WHERE a.id=?', (account_id,)
    ).fetchone()
    value = str(row['profile_dir'] or '').strip() if row else ''
    return ntpath.normcase(ntpath.normpath(value)) if value else ''


def _ensure_schema(connection):
    connection.execute('''CREATE TABLE IF NOT EXISTS execution_holds (
        id INTEGER PRIMARY KEY AUTOINCREMENT, model_name TEXT NOT NULL,
        account_id INTEGER, profile_key TEXT NOT NULL DEFAULT '', scope_key TEXT NOT NULL,
        source TEXT NOT NULL CHECK(source IN ('manual','platform')),
        reason TEXT NOT NULL, actor TEXT NOT NULL, created_at TEXT NOT NULL,
        released_at TEXT, released_by TEXT, release_reason TEXT)''')
    connection.execute('''CREATE UNIQUE INDEX IF NOT EXISTS execution_holds_active
        ON execution_holds(model_name,scope_key,source) WHERE released_at IS NULL''')
    connection.execute('''CREATE TABLE IF NOT EXISTS execution_hold_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, hold_id INTEGER NOT NULL,
        event TEXT NOT NULL, actor TEXT NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL,
        FOREIGN KEY(hold_id) REFERENCES execution_holds(id))''')


def get_execution_hold_in_connection(connection, model_name, account_id=None):
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='execution_holds'").fetchone():
        return None
    profile = _profile_key(connection, account_id)
    row = connection.execute('''SELECT * FROM execution_holds
        WHERE model_name=? AND released_at IS NULL AND
        (account_id IS NULL OR account_id=? OR (profile_key<>'' AND profile_key=?))
        ORDER BY CASE WHEN account_id IS NULL THEN 0 ELSE 1 END, id LIMIT 1''',
        (_model(model_name), account_id, profile)).fetchone()
    return dict(row) if row else None


def get_execution_hold(database_file, model_name, account_id=None):
    # URI mode=ro prevents a typo/missing deployment DB silently creating an empty
    # database and turning the safety check into permission to send.
    uri = Path(database_file).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        return get_execution_hold_in_connection(connection, model_name, account_id)


@contextmanager
def _write_connection(database_file):
    uri = Path(database_file).resolve().as_uri() + '?mode=rw'
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute('PRAGMA foreign_keys=ON')
        with connection:
            yield connection


def _raise_hold(hold):
    if hold:
        raise HTTPException(status_code=409, detail={
            'code': 'EXECUTION_HELD', 'hold_id': hold['id'],
            'model_name': hold['model_name'], 'source': hold['source'], 'reason': hold['reason'],
        })


def require_execution_allowed(database_file, model_name, account_id=None):
    _raise_hold(get_execution_hold(database_file, model_name, account_id))


def require_execution_allowed_in_connection(connection, model_name, account_id=None):
    _raise_hold(get_execution_hold_in_connection(connection, model_name, account_id))


def require_job_execution_allowed_in_connection(connection, job_id):
    row = connection.execute('SELECT job_type,payload FROM jobs WHERE id=?', (job_id,)).fetchone()
    if row and row['job_type'] == 'model_query':
        payload = json.loads(row['payload'])
        require_execution_allowed_in_connection(connection, payload.get('model_name', 'doubao'), payload.get('account_id'))


def set_execution_hold(database_file, model_name, *, account_id=None, reason, actor, source='manual'):
    model_name = _model(model_name)
    if not isinstance(reason, str) or not reason.strip() or not isinstance(actor, str) or not actor.strip() or source not in {'manual', 'platform'}:
        raise ValueError('explicit reason, actor and valid source are required')
    if account_id is not None and (isinstance(account_id, bool) or int(account_id) <= 0):
        raise ValueError('account_id must be positive')
    with _write_connection(database_file) as connection:
        connection.execute('BEGIN IMMEDIATE')
        _ensure_schema(connection)
        profile = _profile_key(connection, account_id)
        scope = 'model' if account_id is None else 'profile:' + profile if profile else 'account:' + str(account_id)
        existing = connection.execute('SELECT * FROM execution_holds WHERE model_name=? AND scope_key=? AND source=? AND released_at IS NULL',
            (model_name, scope, source)).fetchone()
        if existing:
            return dict(existing)
        now = utc_now()
        cursor = connection.execute('''INSERT INTO execution_holds
            (model_name,account_id,profile_key,scope_key,source,reason,actor,created_at)
            VALUES(?,?,?,?,?,?,?,?)''', (model_name, account_id, profile, scope, source, reason.strip(), actor.strip(), now))
        hold_id = cursor.lastrowid
        connection.execute("INSERT INTO execution_hold_events(hold_id,event,actor,reason,created_at) VALUES(?,'held',?,?,?)",
            (hold_id, actor.strip(), reason.strip(), now))
        return dict(connection.execute('SELECT * FROM execution_holds WHERE id=?', (hold_id,)).fetchone())


def release_execution_hold(database_file, hold_id, *, actor, reason):
    if not isinstance(actor, str) or not actor.strip() or not isinstance(reason, str) or not reason.strip():
        raise ValueError('release requires explicit actor and reason')
    with _write_connection(database_file) as connection:
        connection.execute('BEGIN IMMEDIATE')
        row = connection.execute('SELECT * FROM execution_holds WHERE id=?', (hold_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail='execution hold not found')
        if row['released_at'] is not None:
            return dict(row)
        now = utc_now()
        connection.execute('UPDATE execution_holds SET released_at=?,released_by=?,release_reason=? WHERE id=?',
            (now, actor.strip(), reason.strip(), hold_id))
        connection.execute("INSERT INTO execution_hold_events(hold_id,event,actor,reason,created_at) VALUES(?,'released',?,?,?)",
            (hold_id, actor.strip(), reason.strip(), now))
        return dict(connection.execute('SELECT * FROM execution_holds WHERE id=?', (hold_id,)).fetchone())
