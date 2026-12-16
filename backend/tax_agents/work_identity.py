"""Shared rules for platform codes, public work links, and titles."""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit, urlunsplit

PLATFORM_ALIASES = {
    "channels": "shipinhao",
    "wechat_channels": "shipinhao",
    "toutiao_long": "toutiao",
    "toutiao_micro": "toutiao",
    "kuaishou_video": "kuaishou",
    "bilibili_video": "bilibili",
}

ARTICLE_PLATFORMS = frozenset({"toutiao", "wechat", "baijiahao", "zhihu"})

TITLE_SUFFIXES = (" · 完整创作", "·完整创作")

PUBLIC_WORK_URL_RULES = {
    "toutiao": (
        {"toutiao.com", "www.toutiao.com"},
        re.compile(r"^/(?:item|article)/\d+/?$"),
        "www.toutiao.com",
    ),
    "wechat": (
        {"mp.weixin.qq.com"},
        re.compile(r"^/s(?:/.*)?$"),
        "mp.weixin.qq.com",
    ),
    "douyin": (
        {"douyin.com", "www.douyin.com"},
        re.compile(r"^/(?:video|note|article)/\d+/?$"),
        "www.douyin.com",
    ),
    "kuaishou": (
        {"kuaishou.com", "www.kuaishou.com"},
        re.compile(r"^/short-video/[0-9A-Za-z_-]+/?$"),
        "www.kuaishou.com",
    ),
    "bilibili": (
        {"bilibili.com", "www.bilibili.com"},
        re.compile(r"^/video/BV[0-9A-Za-z]{10}/?$"),
        "www.bilibili.com",
    ),
    "baijiahao": (
        {"baijiahao.baidu.com"},
        re.compile(r"^/s/?$"),
        "baijiahao.baidu.com",
    ),
    "zhihu": (
        {"zhuanlan.zhihu.com", "www.zhihu.com", "zhihu.com"},
        re.compile(r"^/p/\d+/?$"),
        "zhuanlan.zhihu.com",
    ),
    "shipinhao": (
        {"channels.weixin.qq.com"},
        re.compile(r"^/platform/post/detail$"),
        "channels.weixin.qq.com",
    ),
}


def canonical_platform(platform) -> str:
    raw = str(platform or "").strip().lower()
    return PLATFORM_ALIASES.get(raw, raw)


def canonical_title(title) -> str:
    text = str(title or "").strip()
    for suffix in TITLE_SUFFIXES:
        if text.endswith(suffix):
            text = text[: -len(suffix)].rstrip()
    return re.sub(r"\s+", "", text)


def normalize_public_work_url(platform: str, value) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    platform = canonical_platform(platform)
    rule = PUBLIC_WORK_URL_RULES.get(platform)
    if not rule:
        return ""
    try:
        parsed = urlsplit(value.strip())
    except ValueError:
        return ""
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return ""
    allowed_hosts, path_pattern, canonical_host = rule
    host = parsed.hostname.rstrip(".").lower()
    if host not in allowed_hosts or not path_pattern.fullmatch(parsed.path or ""):
        return ""
    path = parsed.path.rstrip("/")
    if platform == "toutiao":
        path = path.replace("/article/", "/item/", 1)
        path += "/"
    query = parsed.query if platform in {"wechat", "baijiahao", "shipinhao"} else ""
    return urlunsplit(("https", canonical_host, path, query, ""))


def derive_public_work_url(platform: str, item: dict | None) -> str:
    if not isinstance(item, dict):
        return ""
    platform = canonical_platform(platform)
    direct_fields = (
        "url",
        "link",
        "article_url",
        "content_url",
        "share_url",
        "publish_url",
        "work_url",
    )
    candidates = [item.get(field) for field in direct_fields]
    share_info = item.get("share_info")
    if isinstance(share_info, dict):
        candidates.extend(share_info.get(field) for field in ("share_url", "url"))
    for candidate in candidates:
        normalized = normalize_public_work_url(platform, candidate)
        if normalized:
            return normalized

    if platform == "bilibili":
        bvid = str(item.get("bvid") or item.get("work_id") or "").strip()
        if re.fullmatch(r"BV[0-9A-Za-z]{10}", bvid):
            return f"https://www.bilibili.com/video/{bvid}"
    elif platform == "douyin":
        work_id = str(
            item.get("aweme_id")
            or item.get("item_id")
            or item.get("item_id_str")
            or item.get("work_id")
            or ""
        ).strip()
        if re.fullmatch(r"\d{8,24}", work_id):
            return f"https://www.douyin.com/video/{work_id}"
    elif platform == "kuaishou":
        photo_id = str(
            item.get("photo_id") or item.get("photoId") or item.get("work_id") or ""
        ).strip()
        if re.fullmatch(r"[0-9A-Za-z_-]{6,80}", photo_id):
            return f"https://www.kuaishou.com/short-video/{photo_id}"
    elif platform == "toutiao":
        item_id = str(
            item.get("item_id") or item.get("group_id") or item.get("work_id") or ""
        ).strip()
        if re.fullmatch(r"\d{8,24}", item_id):
            return f"https://www.toutiao.com/item/{item_id}/"
    elif platform == "baijiahao":
        article_id = str(
            item.get("article_id")
            or item.get("id")
            or item.get("app_id")
            or item.get("work_id")
            or ""
        ).strip()
        if re.fullmatch(r"\d{10,24}", article_id):
            return f"https://baijiahao.baidu.com/s?id={article_id}"
    elif platform == "zhihu":
        article_id = str(
            item.get("article_id") or item.get("id") or item.get("work_id") or ""
        ).strip()
        if re.fullmatch(r"\d{6,24}", article_id):
            return f"https://zhuanlan.zhihu.com/p/{article_id}"
    elif platform == "shipinhao":
        feed_id = str(
            item.get("objectId")
            or item.get("exportId")
            or item.get("feed_id")
            or item.get("content_id")
            or item.get("work_id")
            or ""
        ).strip()
        if feed_id and len(feed_id) >= 10:
            return f"https://channels.weixin.qq.com/platform/post/detail?feedId={feed_id}"
    return ""


def extract_work_id(platform: str, url: str) -> str:
    platform = canonical_platform(platform)
    normalized = normalize_public_work_url(platform, url)
    if not normalized:
        return ""
    parsed = urlsplit(normalized)
    parts = [part for part in parsed.path.split("/") if part]
    if platform == "baijiahao":
        values = parse_qs(parsed.query).get("id") or []
        return str(values[0]).strip() if values else ""
    if platform == "shipinhao":
        values = parse_qs(parsed.query).get("feedId") or []
        return str(values[0]).strip() if values else ""
    if platform == "wechat":
        return parts[-1] if parts else ""
    if not parts:
        return ""
    return parts[-1]


def classify_work_url(platform: str, value, extra: dict | None = None) -> dict:
    platform = canonical_platform(platform)
    payload = dict(extra or {})
    if value:
        payload.setdefault("url", value)
    derived = derive_public_work_url(platform, payload)
    if derived:
        return {
            "url": derived,
            "work_id": extract_work_id(platform, derived),
            "url_status": "ok",
        }
    raw = str(value or "").strip()
    if raw:
        return {"url": "", "work_id": "", "url_status": "invalid"}
    return {"url": "", "work_id": "", "url_status": "missing"}


def content_type_for_platform(platform: str, work_url: str = "") -> str:
    """按来源子类型和作品 URL 返回内容形态，同时兼容旧调用名。"""
    raw_platform = str(platform or "").strip().lower()
    if raw_platform in {"toutiao_micro", "weituotiao"}:
        return "微头条"
    if raw_platform == "toutiao_long":
        return "文章"
    if raw_platform == "douyin_graphic":
        return "图文"
    if raw_platform == "douyin_video":
        return "视频"

    canonical = canonical_platform(raw_platform)
    if canonical == "douyin":
        normalized = normalize_public_work_url(canonical, work_url)
        path = urlsplit(normalized).path if normalized else ""
        if path.startswith(("/note/", "/article/")):
            return "图文"
    return "文章" if canonical in ARTICLE_PLATFORMS else "视频"


def content_type_for_work(platform: str, work_url: str = "") -> str:
    """按来源平台和公开作品 URL 保留比 canonical platform 更细的形态。"""
    return content_type_for_platform(platform, work_url)
