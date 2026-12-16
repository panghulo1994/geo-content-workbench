"""来源导出与 GEO 同步共用的稳定身份规则，不依赖任务状态或网络。"""
from __future__ import annotations

from collections.abc import Mapping
import re
from typing import Any
from urllib.parse import parse_qsl, urlsplit, urlunsplit

SENSITIVE_KEY_PARTS = frozenset({
    "apikey", "auth", "authentication", "authorization", "bearer", "cookie",
    "cookies", "code", "credential", "credentials", "key", "password", "passwd",
    "pwd", "secret", "session", "sig", "signature", "token",
})


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def key_parts(key: str) -> set[str]:
    with_camel_boundaries = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key)
    return {
        part.casefold()
        for part in re.split(r"[^A-Za-z0-9]+", with_camel_boundaries)
        if part
    }


def public_source_url(value: Any) -> str:
    text = _text(value)
    if not text:
        return ""
    try:
        parsed = urlsplit(text)
    except ValueError:
        return ""
    if (
        parsed.scheme.casefold() not in {"http", "https"}
        or parsed.hostname is None
        or parsed.username is not None
        or parsed.password is not None
        or bool(parsed.fragment)
    ):
        return ""
    for key, _ in parse_qsl(parsed.query, keep_blank_values=True):
        if key_parts(key) & SENSITIVE_KEY_PARTS:
            return ""
    return text


def _canonical_source_url(value: Any) -> str:
    """仅用于身份；展示与 metadata 保留原始公开 URL。"""
    public_url = public_source_url(value)
    if not public_url:
        return ""
    parsed = urlsplit(public_url)
    hostname = (parsed.hostname or "").casefold().rstrip(".")
    if not hostname:
        return ""
    try:
        port = parsed.port
    except ValueError:
        return ""
    host = f"[{hostname}]" if ":" in hostname else hostname
    if port is not None and not (
        (parsed.scheme.casefold() == "http" and port == 80)
        or (parsed.scheme.casefold() == "https" and port == 443)
    ):
        host = f"{host}:{port}"
    return urlunsplit((parsed.scheme.casefold(), host, parsed.path or "/", parsed.query, ""))


class SourceKeyIdentityError(ValueError):
    """来源无法生成可跨版本复用的稳定身份。"""


def fact_identity_parts(
    item: Mapping[str, Any], *, source_url: str, claim: str,
) -> tuple[str, ...]:
    """优先级与既有 source_key 字节合同一致，日期/发布主体不能独立作身份。"""
    reference_id = _text(item.get("id"))
    if reference_id:
        return ("id", reference_id)
    source = _text(item.get("source"))
    source_kind = _text(item.get("source_kind"))
    # 文件只能标识来源；无稳定事实 id 时，批准事实仍以事实表述作身份。
    if source_kind == "approved_fact" and claim:
        return ("claim", source, claim)
    canonical_url = _canonical_source_url(source_url)
    if canonical_url:
        if claim:
            return ("url_claim", canonical_url, claim)
        return ("url", canonical_url)
    document_number = _text(item.get("document_number"))
    document_placeholder = bool(re.search(
        r"无.{0,8}(?:文号|字号|编号)|待(?:核实|核验|核查|查证)|"
        r"^(?:n/?a|none|null|unknown|无|[-–—―－]+|未提供|未获取|不详|不适用)$",
        document_number, re.IGNORECASE,
    ))
    if document_number and not document_placeholder:
        return ("document", document_number, source)
    title = _text(item.get("title"))
    publication_date = _text(item.get("publication_date"))
    if title:
        return ("title", title, source, publication_date)
    raise SourceKeyIdentityError("事实来源缺少可跨版本复用的稳定身份")