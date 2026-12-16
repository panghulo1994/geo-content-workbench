import os
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Iterator, Literal

ExecutionMode = Literal["real", "simulation", "test_fixture"]


@contextmanager
def connect(database_file: Path | str) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(str(database_file))
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA foreign_keys=ON")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def ensure_column(connection: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    columns = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}
    if column not in columns:
        connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def get_execution_mode() -> ExecutionMode:
    """Return current execution mode from environment. Default is 'real'."""
    env_val = os.getenv("GEO_SIMULATION_MODE", "0")
    if env_val == "1":
        return "simulation"
    env_fixture = os.getenv("GEO_TEST_FIXTURE_MODE", "0")
    if env_fixture == "1":
        return "test_fixture"
    return "real"


def resolve_execution_mode(explicit: ExecutionMode | None = None) -> ExecutionMode:
    """P0-07: Determine execution mode with safety guard.

    If an explicit mode is provided, use it — unless the environment says
    simulation/test_fixture while the explicit value is 'real', in which case
    the environment wins to prevent accidental pollution of real statistics.
    """
    env_mode = get_execution_mode()
    if explicit is None:
        return env_mode
    # Safety: env says non-real but caller says real → env wins
    if explicit == "real" and env_mode != "real":
        return env_mode
    return explicit
