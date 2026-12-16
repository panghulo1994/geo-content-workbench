from __future__ import annotations

from collections.abc import Sequence
import json
import re
from urllib.parse import urlencode

from tax_agents.geo_client import (
    GEO_EXECUTION_TIMEOUT_SECONDS, GeoClient, GeoClientError, GeoUpstreamResponse,
)


class GeoGatewayError(RuntimeError):
    def __init__(self, message: str, *, code: str, http_status: int) -> None:
        super().__init__(message)
        self.code = code
        self.http_status = http_status


_INTEGER_ID = r"(?:0|[1-9][0-9]*)"
_TEXT_ID = r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}"
_SYNC_TASK_ID = r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}"


def _route(pattern: str, *methods: str) -> tuple[re.Pattern[str], frozenset[str]]:
    return re.compile(rf"{pattern}\Z"), frozenset(methods)


GEO_ROUTE_ALLOWLIST = (
    _route(r"source-library/responses/[a-f0-9]{64}/content", "GET"),
    _route(r"projects/[1-9][0-9]*/source-library(?:/[a-f0-9]{64}/(?:manifest|content))?", "GET"),
    _route(r"templates", "GET", "POST"),
    _route(rf"templates/{_TEXT_ID}", "PUT", "DELETE"),
    _route(r"projects", "GET", "POST"),
    _route(rf"projects/{_INTEGER_ID}", "PUT", "DELETE"),
    _route(rf"projects/{_INTEGER_ID}/records", "GET", "POST"),
    _route(rf"projects/{_INTEGER_ID}/upgrade/measurement", "GET"),
    _route(rf"projects/{_INTEGER_ID}/upgrade/(?:reviews|business)", "GET", "POST"),
    _route(rf"projects/{_INTEGER_ID}/upgrade/(?:publication-date|future-plans|actions|retests|business-questions)", "POST"),
    _route(
        rf"projects/{_INTEGER_ID}/integrations/content/events/(?:preview|import)",
        "POST",
    ),
    _route(
        rf"projects/{_INTEGER_ID}/integrations/content/bindings/{_SYNC_TASK_ID}",
        "PUT",
    ),
    _route(
        rf"projects/{_INTEGER_ID}/integrations/content/(?:bindings|inbox)",
        "GET",
    ),
    _route(rf"projects/{_INTEGER_ID}/test-runs", "POST"),
    _route(rf"projects/{_INTEGER_ID}/test-batches", "POST"),
    _route(rf"projects/{_INTEGER_ID}/dashboard", "GET"),
    _route(rf"projects/{_INTEGER_ID}/industry-baselines/(?:protocols|windows)", "GET", "POST"),
    _route(rf"projects/{_INTEGER_ID}/industry-baselines/protocols/{_TEXT_ID}", "GET"),
    _route(rf"projects/{_INTEGER_ID}/industry-baselines/windows/{_TEXT_ID}", "GET"),
    _route(rf"projects/{_INTEGER_ID}/industry-baselines/windows/{_TEXT_ID}/(?:dispatch|stop|resume)", "POST"),
    _route(rf"projects/{_INTEGER_ID}/industry-baselines/windows/{_TEXT_ID}/report", "GET"),
    _route(rf"projects/{_INTEGER_ID}/industry-baselines/windows/{_TEXT_ID}/actions", "GET", "POST"),
    _route(rf"projects/{_INTEGER_ID}/industry-baselines/windows/{_TEXT_ID}/samples/{_TEXT_ID}", "GET"),
    _route(rf"projects/{_INTEGER_ID}/industry-baselines/windows/{_TEXT_ID}/samples/{_TEXT_ID}/evidence-file", "GET"),
    _route(rf"projects/{_INTEGER_ID}/industry-baselines/windows/{_TEXT_ID}/samples/{_TEXT_ID}/review", "POST"),
    _route(rf"projects/{_INTEGER_ID}/industry-baselines/windows/{_TEXT_ID}/samples/{_TEXT_ID}/resolve-recovery", "POST"),
    _route(rf"records/{_INTEGER_ID}", "GET", "PATCH", "PUT"),
    _route(rf"records/{_INTEGER_ID}/versions", "GET"),
    _route(rf"test-runs/{_INTEGER_ID}/evidence", "PUT"),
    _route(rf"test-runs/{_INTEGER_ID}/evidence-file", "GET"),
    _route(rf"test-runs/{_INTEGER_ID}/analyze-attribution", "POST"),
    _route(rf"test-runs/{_INTEGER_ID}/attribution", "GET"),
    _route(rf"test-runs/{_INTEGER_ID}/citation-topic-proposal", "POST"),
    _route(rf"projects/{_INTEGER_ID}/citation-sources", "GET"),
    _route(rf"projects/{_INTEGER_ID}/citation-sources/{_INTEGER_ID}/body", "GET"),
    _route(rf"projects/{_INTEGER_ID}/industry-baseline/windows/{_TEXT_ID}/snapshots/{_TEXT_ID}/sources/{_INTEGER_ID}/body", "GET"),
    _route(rf"projects/{_INTEGER_ID}/citation-summary", "GET"),
    _route(rf"projects/{_INTEGER_ID}/claim-reviews", "GET"),
    _route(rf"projects/{_INTEGER_ID}/claim-reviews/{_INTEGER_ID}/annotate", "POST"),
    _route(rf"projects/{_INTEGER_ID}/model-account-runtimes", "GET"),
    _route(rf"projects/{_INTEGER_ID}/jobs", "GET", "POST"),
    _route(rf"jobs/{_INTEGER_ID}", "GET"),
    _route(
        rf"jobs/{_INTEGER_ID}/(?:execute-model-query|resume-model-query|stop|retry)",
        "POST",
    ),
    _route(rf"projects/{_INTEGER_ID}/model-query-tasks", "POST"),
    _route(r"browser-profiles", "GET", "POST"),
    _route(rf"projects/{_INTEGER_ID}/accounts", "GET", "POST"),
    _route(rf"accounts/{_INTEGER_ID}", "PATCH"),
    _route(
        rf"projects/{_INTEGER_ID}/accounts/{_INTEGER_ID}/(?:launch-login|check-status)",
        "POST",
    ),
    _route(r"retest-plans", "POST"),
    _route(rf"retest-plans/{_INTEGER_ID}/bind", "POST"),
    _route(rf"projects/{_INTEGER_ID}/retest-plans", "GET"),
    _route(rf"projects/{_INTEGER_ID}/metrics/snapshot", "GET"),
    _route(rf"projects/{_INTEGER_ID}/keywords", "GET", "POST"),
    _route(rf"keywords/{_INTEGER_ID}", "GET", "PUT", "DELETE"),
    _route(rf"projects/{_INTEGER_ID}/keyword-index", "GET", "POST"),
    _route(rf"projects/{_INTEGER_ID}/keyword-expands", "GET", "POST"),
    _route(rf"keywords/{_INTEGER_ID}/expand-titles", "POST"),
    _route(rf"projects/{_INTEGER_ID}/diagnosis-tasks", "GET", "POST"),
    _route(rf"diagnosis-tasks/{_INTEGER_ID}", "GET"),
    _route(rf"diagnosis-tasks/{_INTEGER_ID}/execute", "POST"),
    _route(rf"projects/{_INTEGER_ID}/indexing-checks", "GET", "POST"),
    _route(rf"indexing-checks/{_INTEGER_ID}", "GET"),
    _route(rf"indexing-checks/{_INTEGER_ID}/evidence-file", "GET"),
    _route(rf"indexing-checks/{_INTEGER_ID}/execute", "POST"),
    _route(r"indexing-checks/batch-review", "POST"),
    _route(rf"indexing-checks/{_INTEGER_ID}/ai-confirm", "POST"),
    _route(rf"indexing-checks/{_INTEGER_ID}/review", "PUT"),
    _route(rf"indexing-checks/{_INTEGER_ID}/audit", "POST"),
    _route(rf"indexing-checks/{_INTEGER_ID}/reopen", "POST"),
    _route(rf"projects/{_INTEGER_ID}/reports/overview", "GET"),
    _route(rf"projects/{_INTEGER_ID}/export", "GET"),
    _route(rf"projects/{_INTEGER_ID}/question-clusters", "GET", "POST"),
    _route(rf"question-clusters/{_TEXT_ID}/approve", "POST"),
    _route(rf"question-clusters/{_TEXT_ID}/dispatch", "POST"),
    _route(rf"projects/{_INTEGER_ID}/campaigns", "GET", "POST"),
    _route(rf"campaigns/{_INTEGER_ID}/bind", "POST"),
    _route(rf"campaigns/{_INTEGER_ID}/advance", "POST"),
    _route(rf"campaigns/{_INTEGER_ID}/reconcile", "POST"),
    _route(r"content-pillars", "GET"),
    _route(rf"questions/{_INTEGER_ID}/review", "POST"),
)

COMMUNITY_GEO_ROUTES = (
    _route(r"templates", "GET", "POST"),
    _route(r"projects", "GET", "POST"),
    _route(rf"projects/{_INTEGER_ID}/records", "GET", "POST"),
    _route(rf"projects/{_INTEGER_ID}/test-runs", "POST"),
    _route(rf"records/{_INTEGER_ID}", "GET"),
    _route(rf"test-runs/{_INTEGER_ID}/evidence", "PUT"),
    _route(rf"projects/{_INTEGER_ID}/reports/overview", "GET"),
)


def community_geo_route_allowed(method: str, path: str) -> bool:
    return any(method in methods and pattern.fullmatch(path) for pattern, methods in COMMUNITY_GEO_ROUTES)


class GeoGateway:
    def __init__(self, client: GeoClient, *, max_query_bytes: int = 8192) -> None:
        if not isinstance(client, GeoClient):
            raise ValueError("client 必须是 GeoClient")
        if (
            isinstance(max_query_bytes, bool)
            or not isinstance(max_query_bytes, int)
            or not 32 <= max_query_bytes <= 64 * 1024
        ):
            raise ValueError("max_query_bytes 必须在 32 到 65536 之间")
        self._client = client
        self._max_query_bytes = max_query_bytes

    @classmethod
    def _redact_private_response_value(cls, value: object) -> object:
        if isinstance(value, dict):
            cleaned: dict[str, object] = {}
            for key, nested in value.items():
                if key == "evidence_reference":
                    cleaned["evidence_available"] = bool(
                        isinstance(nested, str) and nested.strip()
                    )
                    continue
                normalized_key = str(key).casefold().replace("-", "_")
                if (
                    (normalized_key == "path" and not (isinstance(nested, str) and nested in {"deterministic", "gemini_text", "gemini_vision", "jev"}))
                    or normalized_key.endswith(("_path", "_dir", "_directory"))
                    or normalized_key in {
                        "stdout",
                        "stderr",
                        "traceback",
                        "stacktrace",
                        "cookie",
                        "authorization",
                        "password",
                        "api_key",
                        "apikey",
                        "private_key",
                    }
                    or "secret" in normalized_key
                    or "token" in normalized_key
                    or "cookie" in normalized_key
                    or "password" in normalized_key
                    or (
                        "authorization" in normalized_key
                        and normalized_key not in {
                            "authorization_verified",
                            "authorization_mode",
                            "authorization_status",
                        }
                    )
                ):
                    continue
                cleaned[str(key)] = cls._redact_private_response_value(nested)
            return cleaned
        if isinstance(value, list):
            return [cls._redact_private_response_value(item) for item in value]
        if (
            isinstance(value, str)
            and (
                len(value) >= 3
                and value[0].isalpha()
                and value[1] == ":"
                and value[2] in {"\\", "/"}
                or value.startswith("\\\\")
            )
        ):
            return ""
        return value

    @classmethod
    def _redact_private_json_response(
        cls, response: GeoUpstreamResponse
    ) -> GeoUpstreamResponse:
        content_type = response.headers.get("Content-Type", "")
        if content_type.partition(";")[0].strip().casefold() != "application/json":
            return response
        try:
            payload = json.loads(response.body)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return response
        body = json.dumps(
            cls._redact_private_response_value(payload),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        return GeoUpstreamResponse(
            status_code=response.status_code,
            body=body,
            headers=dict(response.headers),
        )

    @staticmethod
    def _route_allowed(method: str, path: str) -> bool:
        return any(
            method in methods and pattern.fullmatch(path) is not None
            for pattern, methods in GEO_ROUTE_ALLOWLIST
        )

    def _validate_query(
        self,
        query_items: Sequence[tuple[str, str]],
    ) -> tuple[tuple[str, str], ...]:
        if len(query_items) > 50:
            raise GeoGatewayError(
                "GEO 查询参数过多",
                code="GEO_QUERY_TOO_LARGE",
                http_status=414,
            )
        selected: list[tuple[str, str]] = []
        for item in query_items:
            if (
                not isinstance(item, tuple)
                or len(item) != 2
                or not all(isinstance(part, str) for part in item)
            ):
                raise GeoGatewayError(
                    "GEO 查询参数无效",
                    code="GEO_QUERY_INVALID",
                    http_status=400,
                )
            key, value = item
            if not key or len(key) > 128 or len(value) > 4096:
                raise GeoGatewayError(
                    "GEO 查询参数无效",
                    code="GEO_QUERY_INVALID",
                    http_status=400,
                )
            selected.append((key, value))
        encoded = urlencode(selected, doseq=True).encode("utf-8")
        if len(encoded) > self._max_query_bytes:
            raise GeoGatewayError(
                "GEO 查询参数超过允许大小",
                code="GEO_QUERY_TOO_LARGE",
                http_status=414,
            )
        return tuple(selected)

    def forward(
        self,
        method: str,
        path: str,
        *,
        query_items: Sequence[tuple[str, str]] = (),
        body: bytes = b"",
        content_type: str | None = None,
    ) -> GeoUpstreamResponse:
        selected_method = method.upper() if isinstance(method, str) else ""
        if (
            not isinstance(path, str)
            or not self._route_allowed(selected_method, path)
        ):
            raise GeoGatewayError(
                "GEO 路由不存在或方法不允许",
                code="GEO_ROUTE_FORBIDDEN",
                http_status=404,
            )
        if not isinstance(body, bytes):
            raise GeoGatewayError(
                "GEO 请求体无效",
                code="GEO_REQUEST_INVALID",
                http_status=400,
            )
        if selected_method in {"GET", "DELETE"} and body:
            raise GeoGatewayError(
                "该 GEO 请求不允许携带请求体",
                code="GEO_REQUEST_BODY_FORBIDDEN",
                http_status=400,
            )
        normalized_content_type: str | None = None
        if body:
            normalized_content_type = (
                content_type.partition(";")[0].strip().casefold()
                if isinstance(content_type, str)
                else ""
            )
            if normalized_content_type != "application/json":
                raise GeoGatewayError(
                    "GEO 网关只接受 JSON 请求体",
                    code="GEO_REQUEST_CONTENT_TYPE_FORBIDDEN",
                    http_status=415,
                )
        selected_query = self._validate_query(query_items)
        # These synchronous operations include browser startup, a 120-second
        # answer wait and evidence capture. Ordinary reads retain the default
        # timeout; a timeout must never cause a second external submission.
        execution_options = {}
        if selected_method == "POST" and re.fullmatch(
            rf"jobs/{_INTEGER_ID}/(?:execute-model-query|resume-model-query)", path
        ):
            execution_options["timeout_seconds"] = GEO_EXECUTION_TIMEOUT_SECONDS
        try:
            response = self._client.request(
                selected_method,
                f"/api/{path}",
                query_items=selected_query,
                body=body,
                content_type=normalized_content_type,
                **execution_options,
            )
            return self._redact_private_json_response(response)
        except GeoClientError as exc:
            raise GeoGatewayError(
                str(exc),
                code=exc.code,
                http_status=exc.http_status,
            ) from exc


__all__ = ["GEO_ROUTE_ALLOWLIST", "GeoGateway", "GeoGatewayError"]
