from __future__ import annotations

import ipaddress
import math
import os
import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit


INVALID_PERCENT_ESCAPE_PATTERN = re.compile(r"%(?![0-9A-Fa-f]{2})")
HOST_LABEL_PATTERN = re.compile(
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\Z"
)


class ModelConfigValidationError(ValueError):
    pass


def _error(message: str) -> ModelConfigValidationError:
    return ModelConfigValidationError(message)


def _require_text(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _error(f"{field_name} 必须是非空字符串")
    return value.strip()


def _is_loopback(hostname: str) -> bool:
    if hostname.casefold() == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def _validate_hostname(hostname: str, field_name: str) -> None:
    if hostname.casefold() == "localhost":
        return
    try:
        ipaddress.ip_address(hostname)
        return
    except ValueError:
        pass
    try:
        ascii_hostname = hostname.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise _error(f"{field_name} 主机名无效") from exc
    domain = ascii_hostname[:-1] if ascii_hostname.endswith(".") else ascii_hostname
    labels = domain.split(".")
    if (
        not domain
        or len(domain) > 253
        or any(HOST_LABEL_PATTERN.fullmatch(label) is None for label in labels)
    ):
        raise _error(f"{field_name} 主机名无效")


def _normalized_http_origin(value: str) -> str | None:
    try:
        parsed = urlsplit(value.strip())
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme != "http"
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        return None
    try:
        _validate_hostname(hostname, "HTTP 白名单源站")
    except ModelConfigValidationError:
        return None
    normalized_host = hostname.casefold()
    if ":" in normalized_host:
        normalized_host = f"[{normalized_host}]"
    return f"http://{normalized_host}:{port or 80}"


def _is_explicitly_allowed_remote_http(parsed) -> bool:
    candidate = _normalized_http_origin(
        urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
    )
    if candidate is None:
        return False
    configured = os.getenv("TAX_AGENTS_INSECURE_MODEL_HTTP_ORIGINS", "")
    return any(
        _normalized_http_origin(item) == candidate
        for item in configured.split(",")
        if item.strip()
    )


def normalize_model_base_url(value: Any, *, field_name: str) -> str:
    if isinstance(value, str) and any(
        ord(character) < 32 or ord(character) == 127 for character in value
    ):
        raise _error(f"{field_name} 不得包含控制字符")
    raw = _require_text(value, field_name)
    if INVALID_PERCENT_ESCAPE_PATTERN.search(raw):
        raise _error(f"{field_name} 包含非法 percent escape")
    try:
        parsed = urlsplit(raw)
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError as exc:
        raise _error(f"{field_name} 必须是有效的 HTTP(S) 地址") from exc
    if parsed.scheme not in {"http", "https"} or not hostname:
        raise _error(f"{field_name} 必须是有效的 HTTP(S) 地址")
    _validate_hostname(hostname, field_name)
    if parsed.username is not None or parsed.password is not None:
        raise _error(f"{field_name} 不得包含用户名或密码")
    if parsed.query or parsed.fragment:
        raise _error(f"{field_name} 不得包含查询参数或片段")
    if (
        parsed.scheme == "http"
        and not _is_loopback(hostname)
        and not _is_explicitly_allowed_remote_http(parsed)
    ):
        raise _error(f"{field_name} 远程模型服务必须使用 HTTPS；HTTP 仅限本机回环地址")
    return urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", "")
    )


def normalize_timeout_seconds(value: Any, *, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _error(f"{field_name} 必须是数字")
    if isinstance(value, float) and not math.isfinite(value):
        raise _error(f"{field_name} 必须在 1 到 900 之间")
    if not 1 <= value <= 900:
        raise _error(f"{field_name} 必须在 1 到 900 之间")
    return float(value)


def normalize_max_retries(value: Any, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 3:
        raise _error(f"{field_name} 必须是 0 到 3 之间的整数")
    return value


__all__ = [
    "ModelConfigValidationError",
    "normalize_max_retries",
    "normalize_model_base_url",
    "normalize_timeout_seconds",
]
