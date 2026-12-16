"""Strict identity checks for human-attested public WeChat publications."""

import re
from datetime import datetime
from urllib.parse import urlsplit
from collections.abc import Mapping


def validate_publication_chain(approved, confirmation) -> str:
    if not isinstance(approved, Mapping) or not isinstance(confirmation, Mapping):
        raise ValueError("缺少批准稿或人工发布确认")
    content = confirmation.get("content")
    decision_id = approved.get("gate_decision_id")
    if (approved.get("status") != "published_locked" or not decision_id
            or confirmation.get("status") not in {"active", "published_locked"}
            or approved.get("task_id") != confirmation.get("task_id")
            or approved.get("artifact_id") not in (confirmation.get("parent_ids") or [])
            or not isinstance(content, Mapping) or content.get("confirmed") is not True
            or content.get("decision_id") != decision_id):
        raise ValueError("批准稿与人工发布确认不属于同一发布决定")
    return decision_id


def validate_existing_wechat(confirmation, url: str, published_at: str) -> bool:
    works = confirmation["content"].get("published_works") or {}
    if not isinstance(works, Mapping):
        raise ValueError("现有发布记录格式无效")
    if "wechat" not in works:
        return False
    item = works["wechat"]
    if not isinstance(item, Mapping):
        raise ValueError("现有公众号记录格式无效")
    existing_url = item.get("work_url") or item.get("published_url") or ""
    if existing_url and validate_wechat_publication_url(existing_url) != url:
        raise ValueError("公众号作品链接冲突")
    work_id = item.get("work_id") or ""
    if work_id and not existing_url:
        raise ValueError("现有作品 ID 缺少可验证的公开链接，无法确认对应关系")
    old_time = item.get("published_at") or ""
    if old_time and published_at and datetime.fromisoformat(validate_published_at(old_time)) != datetime.fromisoformat(published_at):
        raise ValueError("公众号发表时间冲突")
    return bool(existing_url)


def validate_wechat_publication_url(value: str) -> str:
    if not isinstance(value, str) or value != value.strip() or len(value) > 500:
        raise ValueError("公众号作品链接无效")
    parts = urlsplit(value)
    if (parts.scheme != "https" or parts.netloc != "mp.weixin.qq.com"
            or parts.query or parts.fragment
            or not re.fullmatch(r"/s/[A-Za-z0-9_-]{6,128}", parts.path)):
        raise ValueError("请填写精确的公众号公开文章链接")
    return value


EXTERNAL_VIDEO_PLATFORM_ALIASES: dict[str, str] = {
    "douyin": "douyin",
    "kuaishou": "kuaishou",
    "kuaishou_video": "kuaishou",
    "bilibili": "bilibili",
    "bilibili_video": "bilibili",
    "shipinhao": "shipinhao",
    "channels": "shipinhao",
}

EXTERNAL_VIDEO_ALLOWED_PLATFORMS = frozenset({"douyin", "kuaishou", "bilibili", "shipinhao"})

_EXTERNAL_VIDEO_HOSTS: dict[str, frozenset[str]] = {
    "douyin": frozenset({"www.douyin.com", "douyin.com", "v.douyin.com", "www.iesdouyin.com", "iesdouyin.com"}),
    "kuaishou": frozenset({"www.kuaishou.com", "kuaishou.com", "v.kuaishou.com", "m.gifshow.com"}),
    "bilibili": frozenset({"www.bilibili.com", "bilibili.com", "m.bilibili.com", "b23.tv"}),
    "shipinhao": frozenset({"channels.weixin.qq.com", "weixin.qq.com", "finder.video.qq.com"}),
}

_SENSITIVE_QUERY_TOKENS = frozenset(
    {"token", "key", "secret", "auth", "cookie", "session", "password", "sig", "signature"}
)


def normalize_external_video_platform(platform: str) -> str:
    if not isinstance(platform, str) or not platform.strip():
        raise ValueError("外部视频平台不能为空")
    canonical = EXTERNAL_VIDEO_PLATFORM_ALIASES.get(platform.strip().casefold())
    if canonical is None:
        raise ValueError(f"不支持的外部视频平台：{platform}")
    return canonical


def validate_external_video_url(platform: str, value: str) -> str:
    canonical = normalize_external_video_platform(platform)
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > 800:
        raise ValueError(f"{canonical} 公开作品链接无效")
    parts = urlsplit(value)
    host = (parts.hostname or "").casefold()
    if (
        parts.scheme != "https"
        or host not in _EXTERNAL_VIDEO_HOSTS[canonical]
        or parts.username is not None
        or parts.password is not None
        or parts.fragment
        or not parts.path
        or parts.path == "/"
    ):
        raise ValueError(f"请填写有效的 {canonical} HTTPS 公开作品链接")
    if parts.query:
        from urllib.parse import parse_qsl
        for key, _ in parse_qsl(parts.query, keep_blank_values=True):
            lowered = key.casefold()
            if any(tok in lowered for tok in _SENSITIVE_QUERY_TOKENS):
                raise ValueError(f"{canonical} 链接包含敏感查询参数，请清理后再提交")
    return value


def validate_published_at(value: str) -> str:
    if not value:
        return ""
    try:
        parsed = datetime.fromisoformat(value)
    except (ValueError, TypeError) as exc:
        raise ValueError("发表时间必须是包含时区的 ISO 时间") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("发表时间必须包含时区")
    return parsed.isoformat()
