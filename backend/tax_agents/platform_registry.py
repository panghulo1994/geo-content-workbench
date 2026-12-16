"""Platform registry — single source of truth for every platform constant.

This module replaces the scattered platform definitions that were duplicated
across assistant_contract, assistant_browser, studio_platform_runner,
studio_fill_adapter, and platform_plan.  Each platform has one entry in
``_REGISTRY``; all other modules import derived frozensets / dicts from here.

Convention:
  - ``canonical_id``: the identifier used across the application
    (``wechat``, ``bilibili``, ``channels``, etc.)
  - ``script_code``: the identifier the fill/probe/comment automation scripts
    use (``kuaishou_video``, ``bilibili_video``, ``shipinhao``, etc.)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping


@dataclass(frozen=True, slots=True)
class PlatformSpec:
    """Immutable record describing a single platform."""

    # ── identity ──────────────────────────────────────────────────────
    canonical_id: str
    label_zh: str
    script_code: str  # used by fill/probe/comment scripts

    # ── editor page (assistant_browser) ───────────────────────────────
    editor_hosts: frozenset[str] = frozenset()
    editor_ready_paths: tuple[str, ...] = ()

    # ── comment work-url validation (assistant_contract) ──────────────
    comment_work_url_hosts: frozenset[str] = frozenset()
    direct_url_comment: bool = False  # platform requires work_url in comment

    # ── script code mappings (studio_platform_runner) ─────────────────
    probe_code: str | None = None       # code used for probe_platform
    comment_code: str | None = None     # code used for comment scripts

    # ── platform_plan (content pipeline) ──────────────────────────────
    topic_slot: str = "long_form"
    copy_kind: str = "long_article"
    media_kinds: tuple[str, ...] = ("cover",)
    fill_mode: str = "automatic_draft"

    # ── capability flags ──────────────────────────────────────────────
    text_only: bool = False  # no rich media upload

    # ── Chinese aliases (studio_platform_runner PLATFORM_CODE) ────────
    aliases: tuple[str, ...] = ()

    def as_plan_spec(self) -> dict[str, Any]:
        """Return the dict expected by platform_plan._PLATFORM_SPECS."""
        return {
            "topic_slot": self.topic_slot,
            "copy_kind": self.copy_kind,
            "media_kinds": list(self.media_kinds),
            "fill_mode": self.fill_mode,
            "fill_script": self.script_code,
        }


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  The nine canonical platforms.
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

_REGISTRY: tuple[PlatformSpec, ...] = (
    PlatformSpec(
        canonical_id="wechat",
        label_zh="公众号",
        script_code="wechat",
        editor_hosts=frozenset({"mp.weixin.qq.com"}),
        editor_ready_paths=("/cgi-bin/appmsg",),
        comment_work_url_hosts=frozenset({"mp.weixin.qq.com"}),
        probe_code=None,  # wechat probing uses dedicated path
        comment_code=None,  # wechat comment uses dedicated path
        aliases=("微信公众号", "微信公众平台"),
    ),
    PlatformSpec(
        canonical_id="toutiao_long",
        label_zh="头条号长文",
        script_code="toutiao_long",
        editor_hosts=frozenset({"mp.toutiao.com"}),
        editor_ready_paths=("/profile_v4/graphic/publish",),
        comment_work_url_hosts=frozenset({"www.toutiao.com"}),
        probe_code="toutiao_long",
        comment_code="toutiao",
        aliases=("头条号", "头条长文"),
    ),
    PlatformSpec(
        canonical_id="toutiao_micro",
        label_zh="微头条",
        script_code="toutiao_micro",
        editor_hosts=frozenset({"mp.toutiao.com"}),
        editor_ready_paths=("/profile_v4/weitoutiao/publish",),
        comment_work_url_hosts=frozenset({"www.toutiao.com"}),
        topic_slot="micro_headline",
        copy_kind="micro_post",
        probe_code="toutiao_micro",
        comment_code="toutiao_micro",
        aliases=(),
    ),
    PlatformSpec(
        canonical_id="douyin",
        label_zh="抖音",
        script_code="douyin",
        editor_hosts=frozenset({"creator.douyin.com"}),
        editor_ready_paths=("/creator-micro/content/post/article",),
        comment_work_url_hosts=frozenset({"www.douyin.com", "v.douyin.com"}),
        copy_kind="dialogue_video",
        media_kinds=("video",),
        probe_code=None,  # douyin probing uses dedicated path
        comment_code="douyin",  # douyin is in _COMMENT_PAGE_CODES but not _COMMENT_CODE
        aliases=("抖音视频", "抖音图文"),
    ),
    PlatformSpec(
        canonical_id="kuaishou",
        label_zh="快手",
        script_code="kuaishou_video",
        editor_hosts=frozenset({"creator.kuaishou.com", "cp.kuaishou.com"}),
        editor_ready_paths=("/article/publish/video", "/article/manage/video"),
        comment_work_url_hosts=frozenset({"www.kuaishou.com", "v.kuaishou.com"}),
        copy_kind="video_description",
        media_kinds=("video",),
        probe_code="kuaishou",
        comment_code="kuaishou",
        aliases=("快手",),
    ),
    PlatformSpec(
        canonical_id="bilibili",
        label_zh="B站",
        script_code="bilibili_video",
        editor_hosts=frozenset({"member.bilibili.com", "passport.bilibili.com"}),
        editor_ready_paths=("/platform/upload/video/frame",),
        comment_work_url_hosts=frozenset({"www.bilibili.com", "b23.tv"}),
        copy_kind="video_description",
        media_kinds=("video",),
        probe_code="bilibili",
        comment_code="bilibili",
        aliases=("B站", "b站", "哔哩哔哩"),
    ),
    PlatformSpec(
        canonical_id="channels",
        label_zh="视频号",
        script_code="shipinhao",
        editor_hosts=frozenset({"channels.weixin.qq.com"}),
        editor_ready_paths=("/platform/post/create",),
        comment_work_url_hosts=frozenset({"channels.weixin.qq.com"}),
        copy_kind="video_description",
        media_kinds=("video",),
        probe_code="wechat_channels",
        comment_code=None,  # channels comment not in _COMMENT_CODE
        aliases=("微信视频号",),
    ),
    PlatformSpec(
        canonical_id="baijiahao",
        label_zh="百家号",
        script_code="baijiahao",
        editor_hosts=frozenset({"baijiahao.baidu.com", "passport.baidu.com"}),
        editor_ready_paths=("/builder/rc/edit",),
        comment_work_url_hosts=frozenset({"baijiahao.baidu.com"}),
        direct_url_comment=True,
        probe_code="baijiahao",
        comment_code="baijiahao",
        text_only=True,
        aliases=("百家号文章",),
    ),
    PlatformSpec(
        canonical_id="zhihu",
        label_zh="知乎",
        script_code="zhihu",
        editor_hosts=frozenset({"zhuanlan.zhihu.com", "www.zhihu.com"}),
        editor_ready_paths=("/write", "/edit"),
        comment_work_url_hosts=frozenset({"www.zhihu.com", "zhuanlan.zhihu.com"}),
        direct_url_comment=True,
        media_kinds=(),
        probe_code="zhihu",
        comment_code="zhihu",
        text_only=True,
        aliases=("知乎专栏",),
    ),
)


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Derived constants — importable by consumers.
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

# Lookup by canonical_id
REGISTRY: dict[str, PlatformSpec] = {p.canonical_id: p for p in _REGISTRY}

# ── assistant_contract replacements ───────────────────────────────────────
SUPPORTED_PLATFORMS: frozenset[str] = frozenset(REGISTRY)

COMMENT_WORK_URL_HOSTS: dict[str, frozenset[str]] = {
    p.canonical_id: p.comment_work_url_hosts
    for p in _REGISTRY
    if p.comment_work_url_hosts
}

DIRECT_URL_COMMENT_PLATFORMS: frozenset[str] = frozenset(
    p.canonical_id for p in _REGISTRY if p.direct_url_comment
)

# ── assistant_browser replacements ────────────────────────────────────────
PLATFORM_PAGES: dict[str, dict[str, Any]] = {
    p.canonical_id: {
        "hosts": set(p.editor_hosts),
        "ready_paths": p.editor_ready_paths,
    }
    for p in _REGISTRY
    if p.editor_hosts
}

# ── studio_fill_adapter replacements ──────────────────────────────────────
PLATFORM_TO_SCRIPT: dict[str, str] = {
    p.canonical_id: p.script_code for p in _REGISTRY
}

PLATFORM_LABELS: dict[str, str] = {
    p.canonical_id: p.label_zh for p in _REGISTRY
}

SAFE_TEXT_ONLY_PLATFORMS: frozenset[str] = frozenset(
    p.canonical_id for p in _REGISTRY if p.text_only
)

# ── studio_platform_runner replacements ───────────────────────────────────
PLATFORM_CODE: dict[str, str] = {}
for _p in _REGISTRY:
    # Map label_zh -> script_code
    PLATFORM_CODE[_p.label_zh] = _p.script_code
    for _alias in _p.aliases:
        PLATFORM_CODE[_alias] = _p.script_code
    # Also map canonical_id -> script_code when they differ
    if _p.canonical_id != _p.script_code:
        PLATFORM_CODE[_p.canonical_id] = _p.script_code

KNOWN_SCRIPT_CODES: frozenset[str] = frozenset(
    p.script_code for p in _REGISTRY
)

PROBE_CODE: dict[str, str] = {
    p.script_code: p.probe_code
    for p in _REGISTRY
    if p.probe_code is not None
}

COMMENT_CODE: dict[str, str] = {
    p.script_code: p.comment_code
    for p in _REGISTRY
    if p.comment_code is not None
    and p.canonical_id != "douyin"  # douyin is _COMMENT_PAGE_CODES but not _COMMENT_CODE
}

COMMENT_PAGE_CODES: frozenset[str] = frozenset(
    {*COMMENT_CODE.values(), "douyin"}
)

# ── platform_plan replacements ────────────────────────────────────────────
PLATFORM_PLAN_SPECS: dict[str, dict[str, Any]] = {
    p.canonical_id: p.as_plan_spec() for p in _REGISTRY
}

# xiaohongshu: legacy compatibility — not in the nine active platforms
# but platform_plan included it with fill_mode="skipped".
PLATFORM_PLAN_SPECS_WITH_LEGACY: dict[str, dict[str, Any]] = {
    **PLATFORM_PLAN_SPECS,
    "xiaohongshu": {
        "topic_slot": "long_form",
        "copy_kind": "graphic_post",
        "media_kinds": [],
        "fill_mode": "skipped",
        "fill_script": None,
    },
}


def get_spec(canonical_id: str) -> PlatformSpec:
    """Return platform spec or raise KeyError."""
    return REGISTRY[canonical_id]


def to_script_code(platform: str) -> str:
    """Convert Chinese name, alias, or canonical_id to script code.

    Equivalent to the old ``studio_platform_runner.to_platform_code``.
    """
    name = (platform or "").strip()
    if name in KNOWN_SCRIPT_CODES:
        return name
    return PLATFORM_CODE.get(name, name)


def canonical_from_script_code(script_code: str) -> str | None:
    """Reverse lookup: script_code -> canonical_id, or None if unknown."""
    for p in _REGISTRY:
        if p.script_code == script_code:
            return p.canonical_id
    return None

# ── GEO 异构模型信源偏好映射矩阵 ─────────────────────────────────────────
GEO_MODEL_CHANNEL_TARGETING: dict[str, dict[str, Any]] = {
    "doubao": {
        "primary_channels": ["douyin", "toutiao", "toutiao_micro", "zhihu"],
        "preferred_format": "short_video_plus_ugc",
        "rationale": "豆包已保存抖音信源均为短视频；头条长文与微头条仍有来源，不因抖音转视频删除。",
    },
    "wenxin": {
        "primary_channels": ["baijiahao", "zhihu"],
        "preferred_format": "structured_authoritative_article",
        "rationale": "百度文心一言核心依赖百度搜索生态索引，百家号与百度百科/知道权重最高。",
    },
    "yuanbao": {
        "primary_channels": ["wechat", "zhihu"],
        "preferred_format": "official_account_deep_dive",
        "rationale": "腾讯元宝全面打通微信公众号生态独家语料池，公众号文章具备绝对抓取优势。",
    },
    "deepseek": {
        "primary_channels": ["zhihu", "wechat"],
        "preferred_format": "markdown_technical_qa_and_tables",
        "rationale": "DeepSeek偏好高信息密度、含代码/法规原文表格与严谨逻辑推理的专业问答文本。",
    },
    "qwen": {
        "primary_channels": ["zhihu", "toutiao", "wechat"],
        "preferred_format": "structured_factual_guide",
        "rationale": "通义千问在全网综合检索中偏好权威行业指引与结构化操作清单。",
    },
}

def get_geo_targeting_for_model(model_name: str) -> dict[str, Any]:
    """根据目标模型名称获取最佳信源分发渠道矩阵。"""
    normalized = (model_name or "").lower()
    for k, v in GEO_MODEL_CHANNEL_TARGETING.items():
        if k in normalized:
            return v
    return {
        "primary_channels": ["wechat", "toutiao", "zhihu"],
        "preferred_format": "structured_qa_and_article",
        "rationale": "通用大模型检索信源组合，兼顾公众号深度与问答社区索引。",
    }



__all__ = [
    "COMMENT_CODE",
    "COMMENT_PAGE_CODES",
    "COMMENT_WORK_URL_HOSTS",
    "DIRECT_URL_COMMENT_PLATFORMS",
    "KNOWN_SCRIPT_CODES",
    "PLATFORM_CODE",
    "PLATFORM_LABELS",
    "PLATFORM_PAGES",
    "PLATFORM_PLAN_SPECS",
    "PLATFORM_PLAN_SPECS_WITH_LEGACY",
    "PLATFORM_TO_SCRIPT",
    "PROBE_CODE",
    "REGISTRY",
    "SAFE_TEXT_ONLY_PLATFORMS",
    "SUPPORTED_PLATFORMS",
    "PlatformSpec",
    "canonical_from_script_code",
    "get_spec",
    "to_script_code",
    "GEO_MODEL_CHANNEL_TARGETING",
    "get_geo_targeting_for_model",
]
