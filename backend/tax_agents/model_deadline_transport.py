"""Bound each network operation by the model call's remaining wall-clock budget."""
from __future__ import annotations

from contextvars import ContextVar
import time

import httpcore
import httpx
from httpcore._backends.sync import SyncBackend

CALL_DEADLINE: ContextVar[float | None] = ContextVar("model_call_deadline", default=None)


def remaining_timeout(timeout: float | None) -> float | None:
    deadline = CALL_DEADLINE.get()
    if deadline is None:
        return timeout
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise httpcore.ReadTimeout("model call deadline exceeded")
    return remaining if timeout is None else min(timeout, remaining)


class DeadlineStream:
    def __init__(self, stream) -> None:
        self.stream = stream

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self.stream.read(max_bytes, timeout=remaining_timeout(timeout))

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self.stream.write(buffer, timeout=remaining_timeout(timeout))

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        return DeadlineStream(self.stream.start_tls(ssl_context, server_hostname=server_hostname, timeout=remaining_timeout(timeout)))

    def close(self) -> None:
        self.stream.close()

    def get_extra_info(self, info: str):
        return self.stream.get_extra_info(info)


class DeadlineBackend(SyncBackend):
    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        return DeadlineStream(super().connect_tcp(host, port, timeout=remaining_timeout(timeout),
            local_address=local_address, socket_options=socket_options))

    def connect_unix_socket(self, path, timeout=None, socket_options=None):
        return DeadlineStream(super().connect_unix_socket(path, timeout=remaining_timeout(timeout), socket_options=socket_options))


def bind_client_deadline(client: httpx.Client) -> None:
    # httpx has no public synchronous network-backend injection. Keep this single
    # compatibility boundary tied to the declared httpx/httpcore versions.
    transports = [client._transport, *client._mounts.values()]
    for transport in transports:
        if not isinstance(transport, httpx.HTTPTransport):
            continue
        pool = transport._pool
        if not isinstance(pool._network_backend, DeadlineBackend):
            pool._network_backend = DeadlineBackend()
