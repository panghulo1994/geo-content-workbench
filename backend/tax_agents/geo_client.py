from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import json
import re
from typing import Any
from urllib.parse import urlparse

import httpx


EXPECTED_GEO_CONTRACT_VERSION = "tax-geo.sync.v1"
GEO_EXECUTION_TIMEOUT_SECONDS = 720.0


def geo_request_timeout_limit(method: str, path: str) -> float:
    """Long waits are allowed only for the two synchronous execution routes."""
    if method == "POST" and re.fullmatch(
        r"/api/jobs/(?:0|[1-9][0-9]*)/(?:execute-model-query|resume-model-query)", path
    ):
        return GEO_EXECUTION_TIMEOUT_SECONDS
    return 300.0


ALLOWED_RESPONSE_MEDIA_TYPES = frozenset(
    {
        "application/json",
        "application/zip",
        "text/csv",
        "image/png",
        "image/jpeg",
        "image/webp",
    }
)


class GeoClientError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        code: str,
        http_status: int,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.http_status = http_status
        self.retryable = retryable


@dataclass(frozen=True, slots=True)
class GeoUpstreamResponse:
    status_code: int
    body: bytes
    headers: dict[str, str]


def validate_geo_base_url(base_url: str) -> str:
    if not isinstance(base_url, str):
        raise ValueError("GEO 地址必须是字符串")
    selected = base_url.strip().rstrip("/")
    parsed = urlparse(selected)
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("GEO 地址必须是带端口的 http://127.0.0.1") from exc
    if (
        parsed.scheme != "http"
        or parsed.hostname != "127.0.0.1"
        or port is None
        or port < 1024
        or parsed.path not in {"", "/"}
        or parsed.params
        or parsed.query
        or parsed.fragment
        or parsed.username
        or parsed.password
    ):
        raise ValueError(
            "GEO 地址必须是带非特权端口的 http://127.0.0.1"
        )
    return selected


def _bounded_number(
    value: int | float,
    *,
    name: str,
    minimum: float,
    maximum: float,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} 必须是数字")
    parsed = float(value)
    if not minimum <= parsed <= maximum:
        raise ValueError(f"{name} 必须在 {minimum} 到 {maximum} 之间")
    return parsed


def _bounded_size(value: int, *, name: str, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} 必须是整数")
    if not 1 <= value <= maximum:
        raise ValueError(f"{name} 必须在 1 到 {maximum} 之间")
    return value


class GeoClient:
    """只允许访问本机正式 GEO 服务的受限 HTTP 客户端。"""

    def __init__(
        self,
        base_url: str,
        internal_token: str,
        *,
        connect_timeout_seconds: float = 3.0,
        read_timeout_seconds: float = 60.0,
        max_request_bytes: int = 1024 * 1024,
        max_response_bytes: int = 32 * 1024 * 1024,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._base_url = validate_geo_base_url(base_url)
        if not isinstance(internal_token, str) or len(internal_token) < 32:
            raise ValueError("GEO 内部令牌必须至少 32 个字符")
        self._internal_token = internal_token
        connect_timeout = _bounded_number(
            connect_timeout_seconds,
            name="connect_timeout_seconds",
            minimum=0.1,
            maximum=30.0,
        )
        read_timeout = _bounded_number(
            read_timeout_seconds,
            name="read_timeout_seconds",
            minimum=0.1,
            maximum=300.0,
        )
        self._max_request_bytes = _bounded_size(
            max_request_bytes,
            name="max_request_bytes",
            maximum=10 * 1024 * 1024,
        )
        self._max_response_bytes = _bounded_size(
            max_response_bytes,
            name="max_response_bytes",
            maximum=100 * 1024 * 1024,
        )
        self._client = httpx.Client(
            base_url=self._base_url,
            timeout=httpx.Timeout(read_timeout, connect=connect_timeout),
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        )

    def __enter__(self) -> GeoClient:
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()

    @staticmethod
    def _validate_path(path: str) -> str:
        if not isinstance(path, str) or not path.startswith("/"):
            raise ValueError("GEO 内部路径必须是绝对路径")
        if path.startswith("//") or "://" in path or "\\" in path:
            raise ValueError("GEO 内部路径无效")
        if path != "/openapi.json" and not path.startswith("/api/"):
            raise ValueError("GEO 内部路径不在 API 范围")
        return path

    @staticmethod
    def _safe_response_headers(response: httpx.Response) -> dict[str, str]:
        selected: dict[str, str] = {}
        content_type = response.headers.get("content-type", "").strip()
        if content_type:
            selected["Content-Type"] = content_type
        disposition = response.headers.get("content-disposition")
        if disposition is not None:
            if (
                len(disposition) > 512
                or "\r" in disposition
                or "\n" in disposition
                or any(ord(character) < 32 for character in disposition)
            ):
                raise GeoClientError(
                    "GEO 返回的下载文件头无效",
                    code="GEO_RESPONSE_HEADER_INVALID",
                    http_status=502,
                )
            selected["Content-Disposition"] = disposition
        return selected

    @staticmethod
    def _validate_response_media_type(
        response: httpx.Response,
        body: bytes,
    ) -> None:
        if not body:
            return
        raw_content_type = response.headers.get("content-type", "")
        media_type = raw_content_type.partition(";")[0].strip().casefold()
        if media_type not in ALLOWED_RESPONSE_MEDIA_TYPES:
            raise GeoClientError(
                "GEO 返回了不允许的内容类型",
                code="GEO_RESPONSE_CONTENT_TYPE_FORBIDDEN",
                http_status=502,
            )

    def request(
        self,
        method: str,
        path: str,
        *,
        query_items: Sequence[tuple[str, str]] = (),
        body: bytes = b"",
        content_type: str | None = None,
        timeout_seconds: float | None = None,
    ) -> GeoUpstreamResponse:
        selected_path = self._validate_path(path)
        if not isinstance(body, bytes):
            raise ValueError("GEO 请求体必须是 bytes")
        if len(body) > self._max_request_bytes:
            raise GeoClientError(
                "GEO 请求体超过允许大小",
                code="GEO_REQUEST_TOO_LARGE",
                http_status=413,
            )
        headers = {
            "X-GEO-Bridge-Token": self._internal_token,
            "Accept": (
                "application/json, text/csv, application/zip, "
                "image/png, image/jpeg, image/webp"
            ),
        }
        if body:
            headers["Content-Type"] = content_type or "application/json"
        timeout: httpx.Timeout | float | None = None
        if timeout_seconds is not None:
            read_timeout = _bounded_number(
                timeout_seconds,
                name="timeout_seconds",
                minimum=0.1,
                maximum=geo_request_timeout_limit(method, selected_path),
            )
            timeout = httpx.Timeout(
                read_timeout,
                connect=min(read_timeout, self._client.timeout.connect),
                write=min(read_timeout, self._client.timeout.write),
                pool=min(read_timeout, self._client.timeout.pool),
            )
        try:
            request_options: dict[str, Any] = {
                "params": list(query_items),
                "headers": headers,
                "content": body if body else None,
            }
            if timeout is not None:
                request_options["timeout"] = timeout
            with self._client.stream(
                method,
                selected_path,
                **request_options,
            ) as response:
                if 300 <= response.status_code < 400:
                    raise GeoClientError(
                        "GEO 内部服务返回了重定向",
                        code="GEO_REDIRECT_FORBIDDEN",
                        http_status=502,
                    )
                declared_length = response.headers.get("content-length")
                if declared_length is not None:
                    try:
                        parsed_length = int(declared_length)
                    except ValueError as exc:
                        raise GeoClientError(
                            "GEO 返回的 Content-Length 无效",
                            code="GEO_RESPONSE_INVALID",
                            http_status=502,
                        ) from exc
                    if parsed_length > self._max_response_bytes:
                        raise GeoClientError(
                            "GEO 返回数据超过允许大小",
                            code="GEO_RESPONSE_TOO_LARGE",
                            http_status=502,
                        )
                chunks = bytearray()
                for chunk in response.iter_bytes():
                    if len(chunks) + len(chunk) > self._max_response_bytes:
                        raise GeoClientError(
                            "GEO 返回数据超过允许大小",
                            code="GEO_RESPONSE_TOO_LARGE",
                            http_status=502,
                        )
                    chunks.extend(chunk)
                response_body = bytes(chunks)
                self._validate_response_media_type(response, response_body)
                return GeoUpstreamResponse(
                    status_code=response.status_code,
                    body=response_body,
                    headers=self._safe_response_headers(response),
                )
        except GeoClientError:
            raise
        except httpx.TimeoutException as exc:
            raise GeoClientError(
                "GEO 内部服务响应超时",
                code="GEO_TIMEOUT",
                http_status=504,
                retryable=True,
            ) from exc
        except httpx.RequestError as exc:
            raise GeoClientError(
                "GEO 内部服务未连接",
                code="GEO_UNAVAILABLE",
                http_status=503,
                retryable=True,
            ) from exc

    def status(self) -> dict[str, Any]:
        try:
            response = self.request(
                "GET",
                "/api/integrations/tax-content/health",
                timeout_seconds=2.0,
            )
            if response.status_code != 200:
                return {
                    "service": "degraded",
                    "service_id": "geo-engine",
                    "identity_verified": False,
                    "error_code": "GEO_AUTH_PROBE_FAILED",
                }
            try:
                payload = json.loads(response.body)
            except (UnicodeDecodeError, json.JSONDecodeError):
                payload = None
            if not isinstance(payload, dict):
                return {
                    "service": "degraded",
                    "service_id": "geo-engine",
                    "identity_verified": False,
                    "error_code": "GEO_HEALTH_RESPONSE_INVALID",
                }
            if payload.get("service_id") != "geo-engine":
                return {
                    "service": "degraded",
                    "service_id": "geo-engine",
                    "identity_verified": False,
                    "error_code": "GEO_IDENTITY_MISMATCH",
                }
            if payload.get("contract_version") != EXPECTED_GEO_CONTRACT_VERSION:
                return {
                    "service": "degraded",
                    "service_id": "geo-engine",
                    "identity_verified": True,
                    "error_code": "GEO_CONTRACT_MISMATCH",
                }
            if payload.get("service") != "online":
                return {
                    "service": "degraded",
                    "service_id": "geo-engine",
                    "identity_verified": True,
                    "error_code": "GEO_HEALTH_DEGRADED",
                }
            return {
                "service": "online",
                "service_id": "geo-engine",
                "identity_verified": True,
                "contract_version": EXPECTED_GEO_CONTRACT_VERSION,
            }
        except GeoClientError as exc:
            return {
                "service": "offline",
                "service_id": "geo-engine",
                "identity_verified": False,
                "error_code": exc.code,
            }

    def close(self) -> None:
        self._client.close()


__all__ = [
    "EXPECTED_GEO_CONTRACT_VERSION",
    "GeoClient",
    "GeoClientError",
    "GeoUpstreamResponse",
    "validate_geo_base_url",
]
