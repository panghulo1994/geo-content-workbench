"""Opt-in, isolated performance diagnostics for the local GEO execution path."""
from contextlib import contextmanager
import json
import logging
import re
import time


logger = logging.getLogger(__name__)


def enable_performance_logging() -> None:
    """Emit only this logger to the runner's captured stderr, without root changes."""
    if not any(getattr(handler, "_geo_performance_handler", False) for handler in logger.handlers):
        handler = logging.StreamHandler()
        handler._geo_performance_handler = True
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


@contextmanager
def stage_timing(stage: str, dispatch_id: str | None = None):
    if stage not in {"flush", "pending", "maintenance", "pull", "execute", "receipt_ack"}:
        raise ValueError("invalid outbound timing stage")
    started = time.perf_counter()
    try:
        yield
    finally:
        fields = {"stage": stage, "duration_ms": round((time.perf_counter() - started) * 1000, 3)}
        if isinstance(dispatch_id, str) and re.fullmatch(r"disp_[0-9a-f]{32}", dispatch_id):
            fields["dispatch_id"] = dispatch_id
        logger.info("outbound_stage %s", json.dumps(fields, separators=(",", ":")))
