from __future__ import annotations

from collections import OrderedDict
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import re
from threading import Lock
from time import monotonic
from typing import TextIO
from weakref import WeakKeyDictionary


DEFAULT_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_BACKUP_COUNT = 3
LOG_FILE_NAME = "server.app.log"
ERROR_LOG_FILE_NAME = "server.error.log"
PULL_SAMPLE_SECONDS = 60.0
PULL_SAMPLE_MAX_KEYS = 256
PULL_DECISION_MAX_RECORDS = 1024

_AUTHORIZATION_PATTERN = re.compile(
    r"(?i)(\bauthorization\b\s*[\"']?\s*[:=]\s*[\"']?\s*)"
    r"(?:(bearer|basic)\s+)?"
    r"([^\s,;}\"']+)"
)
_COOKIE_PATTERN = re.compile(
    r"(?im)(\b(?:set-cookie|cookie)\b\s*[\"']?\s*:\s*[\"']?\s*)"
    r"[^\r\n\"'}]+"
)
_X_API_TOKEN_PATTERN = re.compile(
    r"(?i)(\bx-api-token\b\s*[\"']?\s*[:=]\s*[\"']?\s*)"
    r"[^\s,;&}\"']+"
)
_QUOTED_ASSIGNMENT_PATTERN = re.compile(
    r"(?i)(?P<prefix>(?<![a-z0-9])"
    r"(?:api[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"token|password|secret)"
    r"\b\s*[\"']?\s*[:=]\s*)"
    r"(?P<quote>[\"'])"
    r"(?P<value>(?:\\.|(?!(?P=quote)).)*)"
    r"(?P=quote)"
)
_UNQUOTED_ASSIGNMENT_PATTERN = re.compile(
    r"(?i)((?<![a-z0-9])"
    r"(?:api[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"token|password|secret)"
    r"\b\s*[\"']?\s*[:=])"
    r"(?!\s*[\"'])(\s*)[^\r\n,}]+"
)


def _redact_sensitive_text(value: str) -> str:
    redacted = _AUTHORIZATION_PATTERN.sub(
        lambda match: (
            f"{match.group(1)}"
            f"{(match.group(2) + ' ') if match.group(2) else ''}"
            "<redacted>"
        ),
        value,
    )
    redacted = _COOKIE_PATTERN.sub(r"\1<redacted>", redacted)
    redacted = _X_API_TOKEN_PATTERN.sub(r"\1<redacted>", redacted)
    redacted = _QUOTED_ASSIGNMENT_PATTERN.sub(
        lambda match: (
            f"{match.group('prefix')}"
            f"{match.group('quote')}<redacted>{match.group('quote')}"
        ),
        redacted,
    )
    return _UNQUOTED_ASSIGNMENT_PATTERN.sub(r"\1\2<redacted>", redacted)


class RedactingFormatter(logging.Formatter):
    """Redact credentials after exception text has been rendered."""

    def format(self, record: logging.LogRecord) -> str:
        return _redact_sensitive_text(super().format(record))


class _QuietAccessFilter(logging.Filter):
    """Keep bounded per-client pull evidence while quieting health successes."""

    def __init__(self) -> None:
        super().__init__()
        self._last_pull: OrderedDict[tuple[str, str, str], float] = OrderedDict()
        # Share normal multi-handler decisions without modifying/retaining records.
        # Bound even externally retained records; replay after eviction is fresh.
        self._decisions: WeakKeyDictionary[logging.LogRecord, bool] = WeakKeyDictionary()
        self._lock = Lock()

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name != "uvicorn.access" or record.levelno >= logging.ERROR:
            return True
        args = record.args
        if not isinstance(args, tuple) or len(args) != 5:
            return True
        client, method, path, http_version, status = args
        if (
            not all(isinstance(value, str) for value in (client, method, path, http_version))
            or type(status) is not int
            or not 200 <= status < 300
        ):
            return True
        route = path.partition("?")[0]
        if (method, route) == ("GET", "/health"):
            return False
        if (method, route) != ("POST", "/api/assistant/pull"):
            return True
        key = (client, method, route)
        with self._lock:
            if record in self._decisions:
                return self._decisions[record]
            previous = self._last_pull.get(key)
            now = monotonic()
            allowed = previous is None or now - previous >= PULL_SAMPLE_SECONDS
            if allowed:
                self._last_pull[key] = now
                self._last_pull.move_to_end(key)
                if len(self._last_pull) > PULL_SAMPLE_MAX_KEYS:
                    self._last_pull.popitem(last=False)
            if len(self._decisions) >= PULL_DECISION_MAX_RECORDS:
                del self._decisions[next(iter(self._decisions))]
            self._decisions[record] = allowed
            return allowed


def configure_logging(
    runtime_dir: Path,
    *,
    logger: logging.Logger | None = None,
    stream: TextIO | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    backup_count: int = DEFAULT_BACKUP_COUNT,
) -> Path:
    """Configure stderr plus size-bounded application and ERROR+ log streams."""

    log_dir = Path(runtime_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / LOG_FILE_NAME
    target = logging.getLogger() if logger is None else logger

    for existing in tuple(target.handlers):
        if getattr(existing, "_tax_agents_managed", False):
            target.removeHandler(existing)
            existing.close()

    formatter = RedactingFormatter(
        "%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    file_handler = RotatingFileHandler(
        log_path,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
        delay=True,
    )
    stream_handler = logging.StreamHandler(stream)
    error_handler = RotatingFileHandler(
        log_dir / ERROR_LOG_FILE_NAME,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
        delay=True,
    )
    error_handler.setLevel(logging.ERROR)
    access_filter = _QuietAccessFilter()
    for handler in (file_handler, error_handler, stream_handler):
        handler.setFormatter(formatter)
        handler.addFilter(access_filter)
        setattr(handler, "_tax_agents_managed", True)
        target.addHandler(handler)
    target.setLevel(logging.INFO)
    target.propagate = False
    if target is logging.getLogger():
        # Replace Uvicorn's default non-propagating console routes with the
        # root-managed, redacted outputs. Leave injected host loggers alone.
        for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
            uvicorn_logger = logging.getLogger(name)
            uvicorn_logger.handlers.clear()
            uvicorn_logger.propagate = True
            uvicorn_logger.disabled = False
            uvicorn_logger.setLevel(logging.INFO)
    return log_path


__all__ = ["RedactingFormatter", "configure_logging"]
