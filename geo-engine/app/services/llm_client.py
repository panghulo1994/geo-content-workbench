import base64
import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException
from app.db.connection import get_execution_mode
from app.services.execution_context import get_execution_database
from app.services.llm_config import (
    build_llm_headers,
    is_llm_primary_enabled,
    require_llm_connection,
    resolve_llm_connection,
    resolve_llm_fallback_connection,
    resolve_llm_fallback_model,
    resolve_llm_fallback_provider,
    resolve_llm_fallback_timeout,
)

logger = logging.getLogger("geo.llm")

# 主代理 → 备用通道（V-055）：任一通道失败/输出不可解析就换下一个，逐档留痕。
_PROXY_MODELS = {"gemini-3.8-flash-high", "gemini-3.7-flash-medium", "gemini-3-pro-image", "gemini-3.1-flash-image"}
_ERROR_CATEGORIES = {
    "json_contract_error", "response_contract_error", "http_error",
    "timeout", "network_error", "configuration_error", "internal_error",
    "EXECUTION_HELD",
}
_FINISH_REASONS = {"stop", "length", "tool_calls", "function_call", "content_filter"}


def _safe_finish_reason(value: Any) -> str | None:
    if value is None:
        return None
    return value if isinstance(value, str) and value in _FINISH_REASONS else "other"


def _answer_bytes(answer: str) -> int:
    return len(answer.encode("utf-8", errors="replace"))


def _safe_attempt(attempt: dict[str, Any]) -> dict[str, Any]:
    error = attempt.get("error")
    safe: dict[str, Any] = {
        "channel": attempt.get("channel") if attempt.get("channel") in {"primary", "fallback"} else "unavailable",
        "error": error if isinstance(error, str) and error in _ERROR_CATEGORIES else "internal_error",
        "finish_reason": _safe_finish_reason(attempt.get("finish_reason")),
        "response_bytes": None,
    }
    if attempt.get("code") == "EXECUTION_HELD":
        safe["code"] = "EXECUTION_HELD"
    size = attempt.get("response_bytes")
    if type(size) is int and size >= 0:
        safe["response_bytes"] = size
    status = attempt.get("http_status")
    if type(status) is int and 100 <= status <= 599:
        safe["http_status"] = status
    return safe


class LLMChannelError(RuntimeError):
    """All configured channels failed; raw_answer stays separated from diagnostic text."""

    def __init__(
        self,
        attempts: list[dict[str, Any]],
        *,
        json_contract_failed: bool = False,
        raw_answer: str | None = None,
    ):
        self.attempts = [_safe_attempt(item) for item in attempts]
        self.json_contract_failed = json_contract_failed
        self.raw_answer = raw_answer
        super().__init__("LLM 通道全部失败：" + json.dumps(self.attempts, ensure_ascii=False))


class LLMJsonContractError(ValueError):
    """Raw model evidence stays separate from the safe diagnostic message."""

    def __init__(self, message: str = "json_contract_error", raw_answer: str = "", finish_reason: Any = None):
        self.raw_answer = raw_answer
        self.finish_reason = _safe_finish_reason(finish_reason)
        self.response_bytes = _answer_bytes(raw_answer)
        super().__init__(message or "json_contract_error")


class LLMResponseError(RuntimeError):
    def __init__(self, category: str, *, response_bytes: int | None = None, http_status: int | None = None):
        self.category = category if category in _ERROR_CATEGORIES else "internal_error"
        self.response_bytes = response_bytes
        self.http_status = http_status
        super().__init__(self.category)


def llm_error_details(exc: Exception, *, channel: str = "unavailable") -> dict[str, Any]:
    """Classify failures without formatting exception text, URLs, headers or bodies."""
    held = (
        isinstance(exc, HTTPException)
        and exc.status_code == 409
        and isinstance(exc.detail, dict)
        and exc.detail.get("code") == "EXECUTION_HELD"
    )
    if held:
        category = "EXECUTION_HELD"
    elif isinstance(exc, LLMJsonContractError):
        category = "json_contract_error"
    elif isinstance(exc, LLMResponseError):
        category = exc.category
    elif isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        category = "timeout"
    elif isinstance(exc, httpx.RequestError):
        category = "network_error"
    elif isinstance(exc, ValueError):
        category = "configuration_error"
    else:
        category = "internal_error"
    return _safe_attempt({
        "channel": channel,
        "error": category,
        **({"code": "EXECUTION_HELD"} if held else {}),
        "finish_reason": getattr(exc, "finish_reason", None),
        "response_bytes": getattr(exc, "response_bytes", None),
        "http_status": getattr(exc, "http_status", None),
    })


def is_simulation_mode() -> bool:
    return get_execution_mode() != "real"


def _candidate_channels(
    model_name: str, image_paths: tuple[Path, ...] = ()
) -> list[dict[str, Any]]:
    """按顺序给出可用通道：主代理 → 备用（备用只用于纯文本调用）。"""
    if is_llm_primary_enabled():
        api_base, api_key, key_name = resolve_llm_connection()
    else:
        api_base, api_key, key_name = None, None, "primary(disabled)"
    channels: list[dict[str, Any]] = []
    missing: list[str] = []
    if api_base:
        try:
            require_llm_connection(api_base, api_key, key_name)
            channels.append(
                {
                    "channel": "primary",
                    "provider": "AT",
                    "base": str(api_base),
                    "key": api_key,
                    "model": model_name if model_name in _PROXY_MODELS else "gemini-3.7-flash-medium",
                    "requested": model_name,
                }
            )
        except ValueError:
            missing.append(key_name)
            logger.warning("LLM channel=primary error=configuration_error")
    fallback_base, fallback_key, fallback_key_name = resolve_llm_fallback_connection()
    if fallback_base and not image_paths:
        try:
            require_llm_connection(fallback_base, fallback_key, fallback_key_name)
            fallback_model = resolve_llm_fallback_model()
            channels.append(
                {
                    "channel": "fallback",
                    "provider": resolve_llm_fallback_provider(str(fallback_base), fallback_model),
                    "base": str(fallback_base),
                    "key": fallback_key,
                    "model": fallback_model,
                    "requested": model_name,
                    "timeout": resolve_llm_fallback_timeout(),
                }
            )
        except ValueError:
            missing.append(fallback_key_name)
            logger.warning("LLM channel=fallback error=configuration_error")
    if not channels:
        raise ValueError("没有可用的 LLM 通道，缺少同组凭据：" + "、".join(missing or [key_name]))
    return channels


def _call_api_chain(
    prompt: str,
    model_name: str,
    system_prompt: str,
    image_paths: tuple[Path, ...] = (),
    validator: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """逐通道尝试；成功返回 (结果, 实际命中通道元数据)，全部失败抛 LLMChannelError。"""
    attempts: list[dict[str, Any]] = []
    json_contract_failed = False
    last_raw_answer: str | None = None
    for candidate in _candidate_channels(model_name, image_paths):
        try:
            _require_channel_allowed(candidate["base"], candidate["model"], candidate.get("provider", ""))
            result = _call_api(
                candidate["base"],
                candidate["key"],
                prompt,
                candidate["model"],
                system_prompt,
                image_paths,
                preserve_model=(candidate["channel"] == "fallback"),
                timeout=float(candidate.get("timeout", 60.0)),
            )
            result = dict(result)
            if validator is not None:
                validator(result)
            meta = {
                "channel": candidate["channel"],
                "provider": candidate["provider"],
                "effective_model": result.get("model_version") or candidate["model"],
                "requested_model": model_name,
                "channel_attempts": list(attempts) + [{"channel": candidate["channel"], "error": None}],
            }
            if attempts:
                logger.warning(
                    "LLM 主通道不可用，已改用 %s（model=%s）；失败链=%s",
                    candidate["channel"], candidate["model"], attempts,
                )
            return result, meta
        except Exception as exc:  # 单个通道失败不终止整条链
            if isinstance(exc, LLMJsonContractError):
                json_contract_failed = True
                if exc.raw_answer:
                    last_raw_answer = exc.raw_answer
            attempt = llm_error_details(exc, channel=candidate["channel"])
            attempts.append(attempt)
            logger.warning("LLM 通道失败：%s", attempt)
    raise LLMChannelError(
        attempts,
        json_contract_failed=json_contract_failed,
        raw_answer=last_raw_answer,
    ) from None


def chat_completion(
    prompt: str,
    model_name: str = "deepseek",
    system_prompt: str = "你是品牌可见度诊断助手，只依据公开信息和提问作答。",
    mock_answer: str | None = None,
    image_paths: tuple[Path, ...] = (),
) -> dict[str, Any]:
    """对外保持原有 4 字段契约；通道元数据与 finish_reason 只在 JSON/meta 路径给。"""
    if is_simulation_mode():
        answer = mock_answer or f"模拟回答（{model_name}）：{prompt[:40]}"
        return {
            "answer": answer,
            "sources": [],
            "model_name": model_name,
            "model_version": f"{model_name}-sim",
        }
    result, _meta = _call_api_chain(prompt, model_name, system_prompt, image_paths)
    # _call_api 现在会带 finish_reason 供 JSON 校验判定截断；旧调用方仍只拿 4 个键。
    return {key: result[key] for key in ("answer", "sources", "model_name", "model_version")}


def _image_content_part(path: Path) -> dict[str, Any]:
    encoded = base64.b64encode(Path(path).read_bytes()).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{encoded}"}}


def _require_channel_allowed(api_base: str, model_name: str, provider: str = "") -> None:
    """Check actual outgoing provider/model, not legacy requested-model aliases."""
    host = (urlsplit(api_base).hostname or "").casefold()
    deepseek = (
        "deepseek" in model_name.casefold()
        or "deepseek" in provider.casefold()
        or host == "deepseek.com" or host.endswith(".deepseek.com")
    )
    if not deepseek:
        return
    database_file = get_execution_database()
    if not database_file.is_file():
        raise RuntimeError("无法读取 GEO 暂停状态，拒绝调用 DeepSeek")
    from app.services.execution_holds import require_execution_allowed
    require_execution_allowed(database_file, "deepseek")


def _call_api(
    api_base: str,
    api_key: str | None,
    prompt: str,
    model_name: str,
    system_prompt: str,
    image_paths: tuple[Path, ...] = (),
    *,
    preserve_model: bool = False,
    timeout: float = 60.0,
) -> dict[str, Any]:
    require_llm_connection(api_base, api_key, "API key")
    url = f"{api_base.rstrip('/')}/chat/completions"
    mapped = model_name if preserve_model or model_name in _PROXY_MODELS else "gemini-3.7-flash-medium"
    _require_channel_allowed(api_base, mapped)
    user_content: Any = (
        [{"type": "text", "text": prompt}, *(_image_content_part(p) for p in image_paths)]
        if image_paths
        else prompt
    )
    payload = {
        "model": mapped,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
        "temperature": 0.2,
    }
    headers = build_llm_headers(api_key)
    with httpx.Client(timeout=timeout) as client:
        resp = client.post(url, headers=headers, json=payload)
        status = getattr(resp, "status_code", None)
        raw_content = getattr(resp, "content", b"")
        response_bytes = len(raw_content) if isinstance(raw_content, (bytes, bytearray)) else None
        if isinstance(status, int) and not 200 <= status < 300:
            raise LLMResponseError("http_error", response_bytes=response_bytes, http_status=status)
        try:
            data = resp.json()
            choice = data["choices"][0]
            content = choice["message"]["content"]
            if not isinstance(content, str):
                raise TypeError
        except (ValueError, KeyError, IndexError, TypeError):
            raise LLMResponseError("response_contract_error", response_bytes=response_bytes) from None
    return {
        "answer": content,
        "sources": [],
        "model_name": model_name,
        "model_version": data.get("model", mapped),
        "finish_reason": _safe_finish_reason(choice.get("finish_reason")),
    }


def _extract_first_balanced_json(
    text: str, *, object_only: bool = False
) -> dict[str, Any] | list[Any] | None:
    """按字符串/转义感知的括号配对返回第一个完整 JSON 对象或数组。"""
    depth = 0
    in_string = False
    escaped = False
    start = -1
    for index, char in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in "{[":
            if depth == 0:
                start = index
            depth += 1
        elif char in "}]" and depth > 0:
            depth -= 1
            if depth == 0 and start != -1:
                try:
                    parsed = json.loads(text[start : index + 1])
                except json.JSONDecodeError:
                    parsed = None
                if isinstance(parsed, dict) or (isinstance(parsed, list) and not object_only):
                    return parsed
                start = -1
    return None


def _reject_json_constant(_value: str) -> None:
    raise ValueError("invalid_json_constant")


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Accept one complete JSON object, optionally inside one complete fence."""
    cleaned = text.strip()
    if not cleaned:
        return None
    fenced_match = re.fullmatch(r"```(?:json)?\s*([\s\S]*?)\s*```", cleaned, re.IGNORECASE)
    if fenced_match:
        cleaned = fenced_match.group(1).strip()
    try:
        parsed = json.loads(cleaned, parse_constant=_reject_json_constant)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def chat_completion_json_with_meta(
    prompt: str,
    model_name: str = "deepseek",
    system_prompt: str = "你是一个专业结构化分析助手，必须且仅返回标准 JSON 数据，不包含任何外部闲聊。",
    mock_json: dict[str, Any] | None = None,
    image_paths: tuple[Path, ...] = (),
) -> tuple[dict[str, Any], dict[str, Any]]:
    """返回 (解析后的 JSON, 通道元数据)；JSON 不合规则换下一个通道再试。"""
    if is_simulation_mode():
        parsed = mock_json if mock_json is not None else {
            "status": "simulation",
            "model_name": model_name,
            "analysis": f"模拟结构化分析：{prompt[:60]}",
        }
        return parsed, {
            "channel": "simulation",
            "provider": "simulation",
            "effective_model": f"{model_name}-sim",
            "channel_attempts": [],
        }

    validated: dict[str, Any] = {}

    def _validate(result: dict[str, Any]) -> None:
        raw = str(result.get("answer") or "")
        parsed = extract_json_object(raw)
        if parsed is None or not isinstance(parsed, dict):
            raise LLMJsonContractError(
                "json_contract_error",
                raw_answer=raw,
                finish_reason=result.get("finish_reason"),
            )
        validated["parsed"] = parsed

    _result, meta = _call_api_chain(prompt, model_name, system_prompt, image_paths, validator=_validate)
    return validated["parsed"], meta


def chat_completion_json(
    prompt: str,
    model_name: str = "deepseek",
    system_prompt: str = "你是一个专业结构化分析助手，必须且仅返回标准 JSON 数据，不包含任何外部闲聊。",
    mock_json: dict[str, Any] | None = None,
    image_paths: tuple[Path, ...] = (),
    meta_sink: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """兼容入口：返回 JSON 本体；需要「实际命中哪个通道/模型」时传 meta_sink 接元数据。"""
    parsed, meta = chat_completion_json_with_meta(
        prompt=prompt,
        model_name=model_name,
        system_prompt=system_prompt,
        mock_json=mock_json,
        image_paths=image_paths,
    )
    if meta_sink is not None:
        meta_sink.update(meta)
    return parsed
