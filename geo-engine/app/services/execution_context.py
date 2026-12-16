"""Database identity of the current request/worker, never process-global state."""
from contextlib import contextmanager
from contextvars import ContextVar
import os
from pathlib import Path

from app.services.llm_config import geo_project_root

_database: ContextVar[Path | None] = ContextVar("geo_execution_database", default=None)


def get_execution_database() -> Path:
    current = _database.get()
    if current is not None:
        return current
    configured = os.getenv("GEO_DATABASE_PATH", "").strip()
    return Path(configured).resolve() if configured else geo_project_root() / "geo.db"


@contextmanager
def execution_database(database_file: Path | str):
    token = _database.set(Path(database_file).resolve())
    try:
        yield
    finally:
        _database.reset(token)
