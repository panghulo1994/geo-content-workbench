import ipaddress
import json
import os
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlsplit


def _clean(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None


def resolve_llm_connection(
    environ: Mapping[str, str] | None = None,
) -> tuple[str | None, str | None, str]:
    """按 GEO、通用 LLM、OpenAI 的顺序成对解析连接配置。"""
    env = environ if environ is not None else os.environ
    geo_base = _clean(env.get("GEO_LLM_API_BASE"))
    if geo_base:
        return geo_base, _clean(env.get("GEO_LLM_API_KEY")), "GEO_LLM_API_KEY"

    llm_base = _clean(env.get("LLM_API_BASE"))
    if llm_base:
        return llm_base, _clean(env.get("LLM_API_KEY")), "LLM_API_KEY"

    openai_base = _clean(env.get("OPENAI_API_BASE"))
    if openai_base:
        return openai_base, _clean(env.get("OPENAI_API_KEY")), "OPENAI_API_KEY"

    return None, None, "LLM_API_KEY"


FALLBACK_BASE_ENV = "GEO_LLM_FALLBACK_API_BASE"
FALLBACK_KEY_ENV = "GEO_LLM_FALLBACK_API_KEY"
FALLBACK_MODEL_ENV = "GEO_LLM_FALLBACK_MODEL"
FALLBACK_PROVIDER_ENV = "GEO_LLM_FALLBACK_PROVIDER"
FALLBACK_TIMEOUT_ENV = "GEO_LLM_FALLBACK_TIMEOUT_SECONDS"
FALLBACK_DEFAULT_MODEL = "deepseek-v4-flash"
FALLBACK_DEFAULT_TIMEOUT = 60.0
CHANNELS_FILE_ENV = "GEO_LLM_CHANNELS_FILE"
CHANNELS_FILE_NAME = "llm_channels.json"


def geo_project_root() -> Path:
    """GEO 项目根目录（app/services/llm_config.py 往上两级）。"""
    return Path(__file__).resolve().parents[2]


def channels_config_path(environ: Mapping[str, str] | None = None) -> Path:
    env = environ if environ is not None else os.environ
    explicit = _clean(env.get(CHANNELS_FILE_ENV))
    if explicit:
        return Path(explicit)
    return geo_project_root() / "runtime" / CHANNELS_FILE_NAME


def read_channels_file(environ: Mapping[str, str] | None = None) -> dict:
    """读 runtime/llm_channels.json（gitignore 内，本机凭据，不进仓库）。"""
    path = channels_config_path(environ)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _file_channel(name: str, environ: Mapping[str, str] | None = None) -> dict:
    section = read_channels_file(environ).get(name)
    return section if isinstance(section, dict) else {}


def is_llm_primary_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """旧主代理默认停用；只有显式布尔值 true 才允许使用。"""
    # 非敏感策略与凭据分开保存；测试/隔离配置沿同一通道目录查找。
    policy_path = channels_config_path(environ).with_name("llm_policy.json")
    if not policy_path.is_file():
        return False
    try:
        policy = json.loads(policy_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("LLM 路由策略不可读取，拒绝尝试旧主代理") from exc
    if not isinstance(policy, dict):
        raise ValueError("LLM 路由策略必须是JSON对象")
    enabled = policy.get("primary_enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError("LLM primary.enabled 必须是布尔值 (boolean)")
    return enabled


def resolve_llm_fallback_connection(
    environ: Mapping[str, str] | None = None,
) -> tuple[str | None, str | None, str]:
    """备用通道：主代理 503/契约失败时使用，未配置则返回空。

    当主代理返回 503 或响应契约失败时，可显式配置一个可单独撤销的备用通道
    （GEO_LLM_FALLBACK_* 三个环境变量）。
    """
    env = environ if environ is not None else os.environ
    base = _clean(env.get(FALLBACK_BASE_ENV))
    key = _clean(env.get(FALLBACK_KEY_ENV))
    if not base:
        section = _file_channel("fallback", environ)
        base = _clean(str(section.get("api_base") or ""))
        key = _clean(str(section.get("api_key") or ""))
    if not base:
        return None, None, FALLBACK_KEY_ENV
    return base, key, FALLBACK_KEY_ENV


def resolve_llm_fallback_model(environ: Mapping[str, str] | None = None) -> str:
    env = environ if environ is not None else os.environ
    model = _clean(env.get(FALLBACK_MODEL_ENV))
    if model:
        return model
    section = _file_channel("fallback", environ)
    return _clean(str(section.get("model") or "")) or FALLBACK_DEFAULT_MODEL


def resolve_llm_fallback_provider(
    api_base: str | None = None,
    model_name: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    env = environ if environ is not None else os.environ
    explicit = _clean(env.get(FALLBACK_PROVIDER_ENV))
    if explicit:
        return explicit
    section = _file_channel("fallback", environ)
    file_base = _clean(str(section.get("api_base") or ""))
    file_provider = _clean(str(section.get("provider") or ""))
    effective_base = _clean(api_base) or _clean(env.get(FALLBACK_BASE_ENV)) or file_base or ""
    effective_model = _clean(model_name) or resolve_llm_fallback_model(environ)
    if file_provider and not _clean(env.get(FALLBACK_BASE_ENV)) and (not api_base or effective_base == file_base):
        return file_provider
    host = (urlsplit(effective_base).hostname or "").rstrip(".").casefold()
    if "deepseek" in effective_model.casefold() or host == "deepseek.com" or host.endswith(".deepseek.com"):
        return "deepseek-official"
    if host == "xiaomimimo.com" or host.endswith(".xiaomimimo.com") or "mimo" in effective_model.casefold():
        return "mimo"
    return host or "custom-fallback"


def resolve_llm_fallback_timeout(environ: Mapping[str, str] | None = None) -> float:
    env = environ if environ is not None else os.environ
    raw = _clean(env.get(FALLBACK_TIMEOUT_ENV))
    if raw is None:
        raw_cfg = _file_channel("fallback", environ).get("timeout_seconds")
        if isinstance(raw_cfg, (int, float)) and not isinstance(raw_cfg, bool):
            val = float(raw_cfg)
            return val if 5.0 <= val <= 300.0 else FALLBACK_DEFAULT_TIMEOUT
        raw = _clean(str(raw_cfg)) if raw_cfg is not None else None
    if raw is not None:
        try:
            val = float(raw)
            if 5.0 <= val <= 300.0:
                return val
        except ValueError:
            pass
    return FALLBACK_DEFAULT_TIMEOUT


def is_loopback_api_base(api_base: str | None) -> bool:
    """仅允许真实 localhost 或回环 IP 使用无密钥连接。"""
    if not api_base:
        return False
    try:
        parsed = urlsplit(api_base)
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False

    hostname = parsed.hostname.rstrip(".").lower()
    if hostname == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def require_llm_connection(
    api_base: str | None,
    api_key: str | None,
    key_name: str,
) -> None:
    if not api_base:
        raise ValueError("未配置 LLM API Base URL，real 模式下不允许使用模拟回答")
    if api_key or is_loopback_api_base(api_base):
        return
    raise ValueError(f"非回环 LLM API 必须配置同组凭据 {key_name}")


def build_llm_headers(api_key: str | None) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers
