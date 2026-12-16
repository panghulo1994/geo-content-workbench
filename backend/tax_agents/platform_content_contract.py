from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from copy import deepcopy
from hashlib import sha256
from typing import Any

from .dialogue_contract import (
    DIALOGUE_SPOKEN_NET_CHARS_ACCEPT_MAX,
    DIALOGUE_SPOKEN_NET_CHARS_ACCEPT_MIN,
    DIALOGUE_SPOKEN_NET_CHARS_TARGET_MAX,
    DIALOGUE_SPOKEN_NET_CHARS_TARGET_MIN,
    DIALOGUE_VERSION,
    dialogue_digest,
    normalize_dialogue,
)
from . import content_quality_checker
from .author_output_contract import check_platform_public_content


PLATFORM_CONTENT_POLICY_VERSION = "v1.4.0"
PLATFORM_BODY_FIELDS = ("body", "content", "copy", "script", "description")
# 新增字段完整性要求先观察，不改变既有百家号/知乎首评严格合同。
OBSERVATION_ONLY_CODES = frozenset({
    "TAGS_MISSING", "BRAND_TAG_MISSING", "TITLE_MISSING",
    "HOOK_MISSING", "HOOK_TOO_SHORT", "HOOK_TOO_LONG",
})
_SOURCE_REFERENCE_TAIL_PATTERN = re.compile(r"(信源|参考资料|来源)[:：]")
_INLINE_HASHTAG_PATTERN = re.compile(r"#[^\s#]+")
_TAG_SEQUENCE_PATTERN = re.compile(r"(?:#[^\s#*]+\s*)+")
_TAG_LABEL_PREFIX_PATTERN = re.compile(
    r"^\s*(?:\*\*)?(?:(?:发布)?标签|话题)(?:\*\*)?"
    r"(?:[:：]\s*|\s+(?=#))"
)
_QUOTED_TAG_PREFIX_PATTERN = re.compile(
    r"^\s*>\s*(?:🏷️?\s*)?(?:(?:发布)?标签|话题)[:：]\s*"
)
_TEMPLATE_TAG_PREFIX_PATTERN = re.compile(r"^\s*【(?:发布)?标签】\s*")
_TOPIC_TAG_SECTION_HEADING_PATTERN = re.compile(r"^\s*##\s*话题标签\s*$")
MAX_PLATFORM_TAGS = 4
FIRST_COMMENT_SOLICITATION_PATTERNS = (
    "评论区扣",
    "评论区打",
    "私信发你",
    "私信我",
    "专家发你",
    "专家私信",
    "加我微信",
    "扫码领取",
    "关注领取",
)
_FIRST_COMMENT_SOLICITATION_LITERALS = FIRST_COMMENT_SOLICITATION_PATTERNS
_FIRST_COMMENT_SOLICITATION_REGEX = re.compile(r"评论区回复[\s\S]{0,15}?(?:领取|发你|发您)")
_PARAGRAPH_SPLIT_PATTERN = re.compile(r"\n[ \t\u3000]*\n+")
# 品牌锚点校验豁免：这些平台的发布表单没有标题输入位（policy.title_max is None
# 即契约层认定无标题），channels（视频号）虽有 16 字短标题但塞不进搜索词。
_TITLE_KEYWORD_EXEMPT_PLATFORMS = frozenset({"channels"})




_DEFAULT_COPY_KINDS = {
    "wechat": "long_article",
    "toutiao_long": "long_article",
    "toutiao_micro": "micro_post",
    "douyin": "video_description",
    "kuaishou": "video_description",
    "bilibili": "video_description",
    "channels": "video_description",
    "baijiahao": "long_article",
    "zhihu": "long_article",
    "xiaohongshu": "graphic_post",
}


def _policy(
    *,
    body_min: int,
    workflow_max: int | None,
    hard_max: int | None,
    title_max: int | None,
    first_comment_min: int | None = None,
    first_comment_max: int | None = None,
    append_tags: bool = False,
    strip_body_tag_lines: bool | None = None,
    tag_max_count: int = MAX_PLATFORM_TAGS,
) -> dict[str, Any]:
    limits = [value for value in (workflow_max, hard_max) if value is not None]
    return {
        "body_min": body_min,
        "workflow_max": workflow_max,
        "hard_max": hard_max,
        "effective_max": min(limits) if limits else None,
        "title_max": title_max,
        "first_comment_min": first_comment_min,
        "first_comment_max": first_comment_max,
        "append_tags": append_tags,
        "strip_body_tag_lines": (
            append_tags if strip_body_tag_lines is None else strip_body_tag_lines
        ),
        "tag_max_count": tag_max_count,
    }


_POLICIES: dict[tuple[str, str], dict[str, Any]] = {
    ("wechat", "long_article"): _policy(
        body_min=50,
        workflow_max=1000,
        hard_max=None,
        title_max=64,
        append_tags=True,
    ),
    ("toutiao_long", "long_article"): _policy(
        body_min=50,
        workflow_max=800,
        hard_max=None,
        title_max=30,
        first_comment_min=15,
        first_comment_max=100,
        append_tags=True,
    ),
    ("toutiao_micro", "micro_post"): _policy(
        body_min=300,
        # 2026-10-27：500 是本系统自设工作流上限（平台事实上限远高于此），但上限
        # 算的是「正文＋标签」合计。正文必须含品牌串与关键词同段，裁剪会先删锚点
        # 被守卫拒绝，于是 571 这类合计值永远过不去（任务 245c8068，PF-0546）。
        # 放宽到 600；body_min 与锚点校验不变。
        workflow_max=600,
        hard_max=600,
        title_max=None,
        first_comment_min=15,
        first_comment_max=100,
        append_tags=True,
    ),
    ("douyin", "graphic_post"): _policy(
        body_min=50,
        workflow_max=1500,
        hard_max=1500,
        title_max=30,
        first_comment_min=15,
        first_comment_max=40,
        strip_body_tag_lines=True,
    ),
    ("douyin", "video_description"): _policy(
        body_min=300,
        workflow_max=450,
        hard_max=1500,
        title_max=30,
        first_comment_min=15,
        first_comment_max=40,
        strip_body_tag_lines=True,
    ),
    ("douyin", "dialogue_video"): _policy(
        body_min=60,
        # 2026-10-27：视频简介要同时装下品牌串「示例品牌」、结论、适用条件与依据，
        # 300 字上限会与「必须含品牌实体锚点」直接冲突，且锚点不可静默截断，
        # 只能反复回给模型重写（任务 245c8068 连续多轮非 JSON 失败，PF-0546）。
        # 放宽到 400，hard_max 1000 不变；口播净字数仍由口播规则单独约束。
        workflow_max=400,
        hard_max=1000,
        title_max=30,
        first_comment_min=15,
        first_comment_max=40,
        strip_body_tag_lines=True,
    ),
    ("kuaishou", "video_description"): _policy(
        body_min=300,
        workflow_max=450,
        hard_max=500,
        title_max=None,
        first_comment_min=15,
        first_comment_max=40,
        append_tags=True,
    ),
    ("bilibili", "video_description"): _policy(
        body_min=300,
        workflow_max=450,
        hard_max=800,
        title_max=80,
        first_comment_min=15,
        first_comment_max=40,
        append_tags=True,
    ),
    ("channels", "video_description"): _policy(
        body_min=300,
        workflow_max=450,
        hard_max=1000,
        title_max=16,
        append_tags=True,
    ),
    # 以下篇幅仅为本系统稳定交付的工作流上限，不代表平台官方硬上限。
    ("baijiahao", "long_article"): _policy(
        body_min=50,
        workflow_max=1000,
        hard_max=None,
        title_max=30,
        first_comment_min=15,
        first_comment_max=100,
        append_tags=True,
    ),
    ("zhihu", "long_article"): _policy(
        body_min=50,
        workflow_max=2000,
        hard_max=None,
        title_max=100,
        first_comment_min=15,
        first_comment_max=100,
        append_tags=True,
    ),
    # 小红书仅为历史任务兼容且默认不填充，不额外施加未经确认的篇幅上限。
    ("xiaohongshu", "graphic_post"): _policy(
        body_min=1,
        workflow_max=None,
        hard_max=None,
        title_max=None,
    ),
}


# Stored plans without append_video_tags retain their original canonical publish text.
_DOUYIN_VIDEO_TAG_POLICIES = {
    copy_kind: {**_POLICIES[("douyin", copy_kind)], "append_tags": True, "tag_max_count": 5}
    for copy_kind in ("dialogue_video", "video_description")
}


def _policy_digest() -> str:
    payload = [
        {"platform": platform, "copy_kind": copy_kind, **policy}
        for (platform, copy_kind), policy in sorted(_POLICIES.items())
    ]
    encoded = json.dumps(
        {
            "version": PLATFORM_CONTENT_POLICY_VERSION,
            "policies": payload,
            "douyin_video_tags": _DOUYIN_VIDEO_TAG_POLICIES,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return sha256(encoded).hexdigest()


PLATFORM_CONTENT_POLICY_DIGEST = _policy_digest()


# 本地成品直通车（local_import）专属篇幅策略：
# 刻意独立于 _POLICIES，不改变 PLATFORM_CONTENT_POLICY_DIGEST 与既有回归测试。
# 上限严守 geo_sync 单条正文 ≤ 10,000 字与 multi_platform_fill 本地硬校验。
_LOCAL_IMPORT_POLICIES: dict[str, dict[str, Any]] = {
    "wechat": _policy(
        body_min=50,
        workflow_max=8000,
        hard_max=9500,
        title_max=64,
        append_tags=True,
    ),
    "toutiao_long": _policy(
        body_min=50,
        workflow_max=5000,
        hard_max=9500,
        title_max=30,
        first_comment_min=None,
        first_comment_max=200,
        append_tags=True,
    ),
    "toutiao_micro": _policy(
        body_min=220,
        workflow_max=600,
        hard_max=600,
        title_max=None,
        first_comment_min=None,
        first_comment_max=200,
        append_tags=True,
    ),
    "baijiahao": _policy(
        body_min=50,
        workflow_max=5000,
        hard_max=9500,
        title_max=30,
        first_comment_min=None,
        first_comment_max=200,
        append_tags=True,
    ),
    "zhihu": _policy(
        body_min=50,
        workflow_max=8000,
        hard_max=9500,
        title_max=100,
        first_comment_min=None,
        first_comment_max=200,
        append_tags=True,
    ),
    "douyin": _policy(
        body_min=10,
        workflow_max=1000,
        hard_max=1500,
        title_max=30,
        first_comment_min=None,
        first_comment_max=150,
        append_tags=True,
        tag_max_count=5,
    ),
    "kuaishou": _policy(
        body_min=10,
        workflow_max=500,
        hard_max=500,
        title_max=None,
        first_comment_min=None,
        first_comment_max=150,
        append_tags=True,
        tag_max_count=4,
    ),
    "channels": _policy(
        body_min=10,
        workflow_max=1000,
        hard_max=1000,
        title_max=16,
        first_comment_min=None,
        first_comment_max=150,
        append_tags=True,
        tag_max_count=5,
    ),
    "bilibili": _policy(
        body_min=10,
        workflow_max=2000,
        hard_max=2000,
        title_max=80,
        first_comment_min=None,
        first_comment_max=150,
        append_tags=True,
        tag_max_count=5,
    ),
}

_LOCAL_IMPORT_ADVISORY_CODES = frozenset({
    "BRAND_ANCHOR_MISSING",
    "BRAND_KEYWORD_NOT_COLOCATED",
    "SEARCH_KEYWORD_MISSING_IN_TITLE",
    "SOURCE_REFERENCE_TAIL_NOT_CLEANED",
    "FIRST_COMMENT_MISSING",
    "PUBLISH_TAGS_NOT_CANONICAL",
})


def _is_local_import_plan(platform_plan: Mapping[str, Any] | None) -> bool:
    return (
        isinstance(platform_plan, Mapping)
        and platform_plan.get("delivery_mode") == "local_import"
    )


def _first_text(
    version: Mapping[str, Any], fields: Sequence[str]
) -> tuple[str | None, str]:
    for field in fields:
        value = version.get(field)
        if isinstance(value, str) and value.strip():
            return field, value.strip()
    return None, ""


def _tag_names(value: Any) -> list[str]:
    if isinstance(value, str):
        items: list[Any] = [value]
    elif isinstance(value, list):
        items = value
    else:
        items = []
    names: list[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        text = _TAG_LABEL_PREFIX_PATTERN.sub("", item.strip(), count=1)
        if not text:
            continue
        # 兼容旧格式：tags 可能是“财税知识 #老板必看”这样的字符串。
        # 外部填充适配器一直按空白切分，合同层必须采用相同语义，不能因
        # 字符串中出现了一个 # 就丢掉此前未带 # 的标签。
        tokens: list[str] = []
        for raw_token in text.split():
            if "#" not in raw_token:
                tokens.append(raw_token)
                continue
            plain_prefix = raw_token.split("#", 1)[0].strip("*").strip()
            if plain_prefix:
                tokens.append(plain_prefix)
            tokens.extend(_INLINE_HASHTAG_PATTERN.findall(raw_token))
        for token in tokens:
            name = token.strip("*").lstrip("#").strip("*").strip()
            if name:
                names.append(name)
    return names


def _deduplicate_tags(tags: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for tag in tags:
        key = tag.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(tag)
    return result


def _tag_only_line_names(line: str) -> list[str] | None:
    text = line.strip()
    for prefix_pattern in (
        _QUOTED_TAG_PREFIX_PATTERN,
        _TEMPLATE_TAG_PREFIX_PATTERN,
        _TAG_LABEL_PREFIX_PATTERN,
    ):
        without_label = prefix_pattern.sub("", text, count=1)
        if without_label != text:
            text = without_label
            break
    else:
        without_label = text
    if without_label == line.strip() and text.startswith("**") and text.endswith("**"):
        text = text[2:-2].strip()
    if not _TAG_SEQUENCE_PATTERN.fullmatch(text):
        return None
    return _tag_names(text)


def _strip_body_tag_lines(body: str) -> tuple[str, list[str], int]:
    kept_lines: list[str] = []
    body_tags: list[str] = []
    removed = 0
    lines = body.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        if _TOPIC_TAG_SECTION_HEADING_PATTERN.fullmatch(line):
            removed += 1
            index += 1
            continue
        parsed_tags = _tag_only_line_names(line)
        if parsed_tags is not None:
            body_tags.extend(parsed_tags)
            removed += 1
            index += 1
            continue
        kept_lines.append(line)
        index += 1
    return "\n".join(kept_lines).strip(), body_tags, removed


def _normalize_platform_version_tag_data(
    platform: str,
    version: Mapping[str, Any],
    platform_plan: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, int]]:
    copy_kind = _copy_kind(platform, platform_plan)
    selected_policy = _select_policy(platform, copy_kind, platform_plan)
    body_field, raw_body = _first_text(version, PLATFORM_BODY_FIELDS)
    canonical_body = raw_body
    body_tags: list[str] = []
    body_tag_lines_removed = 0
    if selected_policy["strip_body_tag_lines"] and raw_body:
        canonical_body, body_tags, body_tag_lines_removed = _strip_body_tag_lines(
            raw_body
        )
    inline_tags = _tag_names(_INLINE_HASHTAG_PATTERN.findall(canonical_body))
    explicit_tags = _tag_names(version.get("tags"))
    structured_tags = [*explicit_tags, *body_tags]
    input_tags = [*inline_tags, *structured_tags]
    maximum = selected_policy["tag_max_count"]
    inline_seen = {tag.casefold() for tag in inline_tags}
    seen = set(inline_seen)
    unique_structured_tags: list[str] = []
    duplicates_removed = 0
    for tag in structured_tags:
        key = tag.casefold()
        if key in seen:
            duplicates_removed += 1
            continue
        seen.add(key)
        unique_structured_tags.append(tag)
    remaining_slots = (
        max(0, maximum - len(inline_tags))
        if selected_policy["append_tags"] and canonical_body
        else maximum
    )
    normalized_tags = unique_structured_tags[:remaining_slots]
    excess_unique_tags_removed = max(
        0, len(unique_structured_tags) - remaining_slots
    )
    inline_unique_count = len(inline_seen)
    appended_tag_count = (
        len(normalized_tags)
        if selected_policy["append_tags"] and canonical_body
        else 0
    )
    publish_tag_occurrences = len(inline_tags) + appended_tag_count
    normalized = dict(version)
    if body_field is not None:
        normalized[body_field] = canonical_body
    normalized["tags"] = normalized_tags
    return normalized, {
        "body_tag_lines_removed": body_tag_lines_removed,
        "body_inline_tag_occurrences": len(inline_tags),
        "body_inline_duplicate_occurrences": len(inline_tags) - inline_unique_count,
        "input_tag_occurrences": len(input_tags),
        "input_unique_tags": len(seen),
        "duplicates_removed": duplicates_removed,
        "excess_unique_tags_removed": excess_unique_tags_removed,
        "normalized_tag_count": len(normalized_tags),
        "publish_tag_occurrences": publish_tag_occurrences,
        "maximum": maximum,
    }


def normalize_platform_version_tags(
    platform: str,
    version: Mapping[str, Any],
    platform_plan: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """按真实填充语义清理正文标签，并将结构化标签去重、限制为四个。"""

    if not isinstance(platform, str) or not platform.strip():
        raise ValueError("platform 必须是非空字符串")
    if not isinstance(version, Mapping):
        raise ValueError("version 必须是对象")
    normalized, _ = _normalize_platform_version_tag_data(
        platform.strip(), version, platform_plan
    )
    return normalized


def _normalize_tags(value: Any) -> str:
    return " ".join(f"#{tag}" for tag in _deduplicate_tags(_tag_names(value)))


def _plan_spec(
    platform: str, platform_plan: Mapping[str, Any] | None
) -> Mapping[str, Any]:
    if isinstance(platform_plan, Mapping):
        platforms = platform_plan.get("platforms")
        spec = platforms.get(platform) if isinstance(platforms, Mapping) else None
        if isinstance(spec, Mapping):
            return spec
    return {}


def _copy_kind(platform: str, platform_plan: Mapping[str, Any] | None) -> str:
    value = _plan_spec(platform, platform_plan).get("copy_kind")
    if isinstance(value, str) and value.strip():
        return value.strip()
    default = _DEFAULT_COPY_KINDS.get(platform)
    if default is None:
        raise ValueError(f"不支持的平台内容策略：{platform}")
    return default


def _select_policy(
    platform: str, copy_kind: str, platform_plan: Mapping[str, Any] | None
) -> dict[str, Any]:
    if _is_local_import_plan(platform_plan) and platform in _LOCAL_IMPORT_POLICIES:
        return _LOCAL_IMPORT_POLICIES[platform]
    if (
        platform == "douyin"
        and copy_kind in _DOUYIN_VIDEO_TAG_POLICIES
        and _plan_spec(platform, platform_plan).get("append_video_tags") is True
    ):
        return _DOUYIN_VIDEO_TAG_POLICIES[copy_kind]
    policy = _POLICIES.get((platform, copy_kind))
    if policy is None:
        raise ValueError(f"不支持的平台内容策略：{platform}+{copy_kind}")
    return policy


def _violation(
    code: str,
    *,
    platform: str,
    copy_kind: str,
    field: str,
    actual: Any,
    message: str,
    minimum: int | None = None,
    maximum: int | None = None,
    severity: str | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "code": code,
        "platform": platform,
        "copy_kind": copy_kind,
        "field": field,
        "actual": actual,
    }
    if severity is not None:
        result["severity"] = severity
    if minimum is not None:
        result["limit"] = minimum
        result["minimum"] = minimum
    if maximum is not None:
        result["limit"] = maximum
        result["maximum"] = maximum
    result["message"] = message
    return result
def _identity_anchors(identity: Mapping[str, Any] | None) -> tuple[str, str]:
    """解析 identity 参数为 (brand_name, primary_keyword)，缺省即空串。

    `None` 表示调用方没有身份上下文（存量调用、自动缩字复算等），三项锚点校验
    全部跳过；传了非 Mapping 属接线错误，直接报错而不是静默跳过。
    """

    if identity is None:
        return "", ""
    if not isinstance(identity, Mapping):
        raise ValueError("identity 必须是对象")
    brand_name = identity.get("brand_name")
    primary_keyword = identity.get("primary_keyword")
    return (
        brand_name.strip() if isinstance(brand_name, str) else "",
        primary_keyword.strip() if isinstance(primary_keyword, str) else "",
    )




def analyze_platform_version(
    platform: str,
    version: Mapping[str, Any],
    platform_plan: Mapping[str, Any] | None = None,
    *,
    identity: Mapping[str, Any] | None = None,
    profile_id: str = "general",
) -> dict[str, Any]:
    """规范化单个平台文案，并返回可持久化的篇幅分析报告。"""

    if not isinstance(platform, str) or not platform.strip():
        raise ValueError("platform 必须是非空字符串")
    if not isinstance(version, Mapping):
        raise ValueError("version 必须是对象")
    platform = platform.strip()
    copy_kind = _copy_kind(platform, platform_plan)
    selected_policy = _select_policy(platform, copy_kind, platform_plan)

    normalized_version, tag_normalization = _normalize_platform_version_tag_data(
        platform, version, platform_plan
    )
    body_field, raw_body = _first_text(normalized_version, PLATFORM_BODY_FIELDS)
    title_fields = (
        ("short_title", "title", "headline")
        if platform == "channels"
        else ("title", "headline", "short_title")
    )
    title_field, title_text = _first_text(normalized_version, title_fields)
    _, first_comment_text = _first_text(normalized_version, ("first_comment",))
    tags_text = _normalize_tags(normalized_version.get("tags"))
    publish_text = raw_body
    tags_appended = False
    if (
        raw_body
        and selected_policy["append_tags"]
        and tags_text
    ):
        publish_text = f"{publish_text}\n\n{tags_text}"
        tags_appended = True

    raw_body_length = len(raw_body)
    publish_text_length = len(publish_text)
    title_length = len(title_text)
    first_comment_length = len(first_comment_text)
    violations: list[dict[str, Any]] = []

    if not _tag_names(version.get("tags")):
        violations.append(_violation(
            "TAGS_MISSING", platform=platform, copy_kind=copy_kind,
            field="tags", actual=0, message="平台必须提供非空话题标签。"
        ))
    if platform in {"douyin", "kuaishou", "bilibili", "channels"} and copy_kind == "video_description":
        hook_field, hook = _first_text(version, ("hook", "opening_hook"))
        code = "HOOK_MISSING" if not hook else (
            "HOOK_TOO_SHORT" if len(hook) < 12 else "HOOK_TOO_LONG" if len(hook) > 25 else ""
        )
        if code:
            violations.append(_violation(
                code, platform=platform, copy_kind=copy_kind, field=hook_field or "hook",
                actual=len(hook), **({"maximum": 25} if code == "HOOK_TOO_LONG" else {"minimum": 12}),
                message="视频开场 hook 必须为 12–25 字。"
            ))

    invalid_douyin_video_tag_format = (
        platform == "douyin" and tags_appended and not _TAG_SEQUENCE_PATTERN.fullmatch(tags_text)
    )
    if invalid_douyin_video_tag_format or any(
        tag_normalization[field]
        for field in (
            "body_tag_lines_removed",
            "duplicates_removed",
            "excess_unique_tags_removed",
        )
    ):
        violations.append(
            _violation(
                "PUBLISH_TAGS_NOT_CANONICAL",
                platform=platform,
                copy_kind=copy_kind,
                field="tags",
                actual=tag_normalization["input_tag_occurrences"],
                maximum=tag_normalization["maximum"],
                message=(
                    "抖音视频话题使用普通词组，请重写含星号 * 的话题标签。"
                    if invalid_douyin_video_tag_format
                    else f"正文标签与 tags 字段必须合并去重，且最多保留 {tag_normalization['maximum']} 个。"
                ),
            )
        )

    if (
        tag_normalization["publish_tag_occurrences"]
        > tag_normalization["maximum"]
    ):
        violations.append(
            _violation(
                "PUBLISH_TAGS_TOO_MANY",
                platform=platform,
                copy_kind=copy_kind,
                field=body_field or "body",
                actual=tag_normalization["publish_tag_occurrences"],
                maximum=tag_normalization["maximum"],
                message=f"正文自身的话题标签已超过平台最多 {tag_normalization['maximum']} 个的限制。",
            )
        )

    provided_publish_text = version.get("publish_text")
    if (
        isinstance(provided_publish_text, str)
        and provided_publish_text.strip()
        and provided_publish_text.strip() != publish_text
    ):
        violations.append(
            {
                "code": "PUBLISH_TEXT_CANONICAL_MISMATCH",
                "platform": platform,
                "copy_kind": copy_kind,
                "field": "publish_text",
                "actual": len(provided_publish_text.strip()),
                "limit": publish_text_length,
                "expected": publish_text_length,
                "message": "已有最终发布文本与当前正文、标签重新计算结果不一致。",
            }
        )

    body_min = selected_policy["body_min"]
    body_min_length = raw_body_length if platform == "douyin" else publish_text_length
    if body_min_length < body_min:
        violations.append(
            _violation(
                "PUBLISH_TEXT_TOO_SHORT",
                platform=platform,
                copy_kind=copy_kind,
                field=body_field or "body",
                actual=body_min_length,
                minimum=body_min,
                message="平台最终发布正文低于篇幅下限。",
            )
        )
    effective_max = selected_policy["effective_max"]
    if effective_max is not None and publish_text_length > effective_max:
        violations.append(
            _violation(
                "PUBLISH_TEXT_TOO_LONG",
                platform=platform,
                copy_kind=copy_kind,
                field=body_field or "body",
                actual=publish_text_length,
                maximum=effective_max,
                message="平台最终发布正文超过篇幅上限。",
            )
        )

    title_max = selected_policy["title_max"]
    if title_max is not None and not title_text:
        violations.append(
            _violation(
                "TITLE_MISSING",
                platform=platform,
                copy_kind=copy_kind,
                field="title",
                actual=0,
                message="平台缺少必需的标题。",
            )
        )
    if title_max is not None and title_length > title_max:
        violations.append(
            _violation(
                "TITLE_TOO_LONG",
                platform=platform,
                copy_kind=copy_kind,
                field=title_field or "title",
                actual=title_length,
                maximum=title_max,
                message="平台标题超过长度上限。",
            )
        )

    first_comment_min = selected_policy["first_comment_min"]
    first_comment_max = selected_policy["first_comment_max"]
    if first_comment_min is not None and not first_comment_text:
        violations.append(
            _violation(
                "FIRST_COMMENT_MISSING",
                platform=platform,
                copy_kind=copy_kind,
                field="first_comment",
                actual=0,
                minimum=first_comment_min,
                message="平台缺少必需的首评文案。",
            )
        )
    elif first_comment_min is not None and first_comment_length < first_comment_min:
        violations.append(
            _violation(
                "FIRST_COMMENT_TOO_SHORT",
                platform=platform,
                copy_kind=copy_kind,
                field="first_comment",
                actual=first_comment_length,
                minimum=first_comment_min,
                message="平台首评低于长度下限。",
            )
        )
    elif first_comment_max is not None and first_comment_length > first_comment_max:
        violations.append(
            _violation(
                "FIRST_COMMENT_TOO_LONG",
                platform=platform,
                copy_kind=copy_kind,
                field="first_comment",
                actual=first_comment_length,
                maximum=first_comment_max,
                message="平台首评超过长度上限。",
            )
        )
    if first_comment_text:
        matched_literal = next(
            (lit for lit in _FIRST_COMMENT_SOLICITATION_LITERALS if lit in first_comment_text),
            None,
        )
        if matched_literal:
            violations.append(
                _violation(
                    "FIRST_COMMENT_SOLICITATION",
                    platform=platform,
                    copy_kind=copy_kind,
                    field="first_comment",
                    actual=matched_literal,
                    message=f"自评中严禁出现承诺发资料或诱导私联表述（命中「{matched_literal}」）：此类资料并不存在且平台严禁评论换资料与站外导流。",
                )
            )
        else:
            regex_match = _FIRST_COMMENT_SOLICITATION_REGEX.search(first_comment_text)
            if regex_match:
                matched_text = regex_match.group(0)
                violations.append(
                    _violation(
                        "FIRST_COMMENT_SOLICITATION",
                        platform=platform,
                        copy_kind=copy_kind,
                        field="first_comment",
                        actual=matched_text,
                        message=f"自评中严禁出现承诺发资料或诱导私联表述（命中「{matched_text}」）：此类资料并不存在且平台严禁评论换资料与站外导流。",
                    )
                )

    brand_name, primary_keyword = _identity_anchors(identity)
    if brand_name and _tag_names(version.get("tags")) and brand_name not in _tag_names(normalized_version.get("tags")):
        violations.append(_violation(
            "BRAND_TAG_MISSING", platform=platform, copy_kind=copy_kind,
            field="tags", actual=brand_name, message="话题标签必须包含完整品牌名。"
        ))
    keyword_anchor_exempt = bool(
        isinstance(identity, Mapping) and identity.get("keyword_anchor_exempt")
    )
    if brand_name and raw_body.strip():
        if brand_name not in raw_body:
            violations.append(
                _violation(
                    "BRAND_ANCHOR_MISSING",
                    platform=platform,
                    copy_kind=copy_kind,
                    field=body_field or "body",
                    actual=brand_name,
                    message=f"平台正文缺少品牌实体锚点，必须出现完整品牌串「{brand_name}」。",
                )
            )
        elif (
            primary_keyword
            and not keyword_anchor_exempt
            and not any(
                brand_name in paragraph and primary_keyword in paragraph
                for paragraph in _PARAGRAPH_SPLIT_PATTERN.split(raw_body)
            )
        ):
            violations.append(
                _violation(
                    "BRAND_KEYWORD_NOT_COLOCATED",
                    platform=platform,
                    copy_kind=copy_kind,
                    field=body_field or "body",
                    actual=primary_keyword,
                    message=(
                        f"品牌串「{brand_name}」与搜索关键词「{primary_keyword}」"
                        "必须出现在同一个自然段内，否则搜索引擎与大模型无法把两者关联成同一实体。"
                    ),
                )
            )
    if (
        primary_keyword
        and not keyword_anchor_exempt
        and selected_policy["title_max"] is not None
        and platform not in _TITLE_KEYWORD_EXEMPT_PLATFORMS
        and primary_keyword not in title_text
    ):
        violations.append(
            _violation(
                "SEARCH_KEYWORD_MISSING_IN_TITLE",
                platform=platform,
                copy_kind=copy_kind,
                field=title_field or "title",
                actual=primary_keyword,
                message=f"平台标题必须包含搜索关键词「{primary_keyword}」。",
            )
        )


    source_tail_count = sum(
        1 for _ in _SOURCE_REFERENCE_TAIL_PATTERN.finditer(publish_text)
    )
    if source_tail_count:
        violations.append(
            _violation(
                "SOURCE_REFERENCE_TAIL_NOT_CLEANED",
                platform=platform,
                copy_kind=copy_kind,
                field=body_field or "body",
                actual=source_tail_count,
                maximum=0,
                message="平台正文含信源、参考资料或来源尾巴，必须在填充前清洗。",
            )
        )
    normalized_dialogue: dict[str, Any] | None = None
    dialogue_digest_value = ""
    if copy_kind == "dialogue_video" and not _is_local_import_plan(platform_plan):
        raw_dialogue = version.get("dialogue")
        if raw_dialogue is None:
            violations.append(
                _violation(
                    "DIALOGUE_MISSING",
                    platform=platform,
                    copy_kind=copy_kind,
                    field="dialogue",
                    actual=0,
                    message="抖音双人问答视频必须提供 dialogue 对白结构。",
                )
            )
        else:
            try:
                normalized_dialogue = normalize_dialogue(raw_dialogue)
                dialogue_digest_value = dialogue_digest(normalized_dialogue)
            except ValueError as exc:
                raw_version = (
                    raw_dialogue.get("version", DIALOGUE_VERSION)
                    if isinstance(raw_dialogue, Mapping) else DIALOGUE_VERSION
                )
                version_mismatch = raw_version != DIALOGUE_VERSION
                violations.append(
                    _violation(
                        "DIALOGUE_INVALID",
                        platform=platform,
                        copy_kind=copy_kind,
                        field="dialogue.version" if version_mismatch else "dialogue",
                        # 不再填 turns 数量当 actual：它与结构错误无关，
                        # 只会把排查引向"轮数不对"（2026-10-13 84d7a29e 误报为 4）。
                        actual=raw_version if version_mismatch and type(raw_version) is int else None,
                        message=f"抖音双人问答 dialogue 结构非法：{exc}",
                    )
                )
                if version_mismatch:
                    violations[-1]["expected"] = DIALOGUE_VERSION

    for issue in content_quality_checker.check_platform_text(publish_text, profile_id=profile_id):
        violations.append(
            {
                **issue,
                "platform": platform,
                "copy_kind": copy_kind,
                "field": body_field or "body",
            }
        )


    for issue in check_platform_public_content(
        platform,
        normalized_version,
        copy_kind=copy_kind,
        publish_text=publish_text,
        profile_id=profile_id,
    ):
        violations.append(issue)
    local_import_mode = _is_local_import_plan(platform_plan)
    for violation in violations:
        if (violation.get("code") in OBSERVATION_ONLY_CODES
                or (violation.get("code") == "FIRST_COMMENT_MISSING"
                    and platform not in {"baijiahao", "zhihu"})
                or (local_import_mode
                    and violation.get("code") in _LOCAL_IMPORT_ADVISORY_CODES)):
            violation["severity"] = "warning"
    blocking_violations = [
        violation
        for violation in violations
        if violation.get("severity", "error") in {"error", "critical"}
    ]


    return {
        "platform": platform,
        "copy_kind": copy_kind,
        "policy_version": PLATFORM_CONTENT_POLICY_VERSION,
        "policy_digest": PLATFORM_CONTENT_POLICY_DIGEST,
        "policy": dict(selected_policy),
        "body_field": body_field,
        "title_field": title_field,
        "title_text": title_text,
        "first_comment_text": first_comment_text,
        "tags_text": tags_text,
        "canonical_body": raw_body,
        "normalized_tags": list(normalized_version.get("tags", [])),
        "tag_normalization": tag_normalization,
        "publish_text": publish_text,
        "raw_body_length": raw_body_length,
        "publish_text_length": publish_text_length,
        "components": {
            "body": raw_body_length,
            "separators": 2 if tags_appended else 0,
            "tags": len(tags_text) if tags_appended else 0,
        },
        "body_required": bool(raw_body),
        "title_length": title_length,
        "first_comment_length": first_comment_length,
        "effective_max": effective_max,
        "dialogue": normalized_dialogue,
        "dialogue_digest": dialogue_digest_value,
        "valid": not blocking_violations,
        "advisory_count": len(violations) - len(blocking_violations),
        "violations": violations,
    }


def blocking_violations(
    violations: Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    """Only error/critical violations block; warnings are advisory."""

    return [
        violation
        for violation in violations
        if violation.get("severity", "error") in {"error", "critical"}
    ]


def validate_platform_versions(
    platform_versions: Mapping[str, Any],
    target_platforms: Sequence[str] | None = None,
    platform_plan: Mapping[str, Any] | None = None,
    identities: Mapping[str, Mapping[str, Any] | None] | None = None,
    profile_id: str = "general",
) -> list[dict[str, Any]]:
    """返回目标平台的扁平结构化违规清单，不记录或输出正文内容。

    `identities` 按平台给出 `{brand_name, primary_keyword}`；某平台缺失即该平台
    跳过品牌锚点校验（微头条与长文是独立选题，关键词不同，故必须按平台分别给）。
    """

    if not isinstance(platform_versions, Mapping):
        raise ValueError("platform_versions 必须是对象")
    if target_platforms is None:
        plan_targets = (
            platform_plan.get("target_platforms")
            if isinstance(platform_plan, Mapping)
            else None
        )
        targets = (
            list(plan_targets)
            if isinstance(plan_targets, list)
            else list(platform_versions)
        )
    else:
        if isinstance(target_platforms, (str, bytes)):
            raise ValueError("target_platforms 必须是平台数组")
        targets = list(target_platforms)

    violations: list[dict[str, Any]] = []
    for value in targets:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("target_platforms 包含无效平台")
        platform = value.strip()
        version = platform_versions.get(platform)
        normalized_version = version if isinstance(version, Mapping) else {}
        report = analyze_platform_version(
            platform,
            normalized_version,
            platform_plan,
            identity=(
                identities.get(platform) if isinstance(identities, Mapping) else None
            ),
            profile_id=profile_id,
        )
        violations.extend(report["violations"])
    return violations


def _required_report_text(report: Mapping[str, Any], field: str) -> str:
    value = report.get(field)
    if not isinstance(value, str):
        raise ValueError(f"report.{field} 必须是字符串")
    return value


def platform_content_hash(report: Mapping[str, Any]) -> str:
    """计算包含首评的完整平台内容摘要，不用于填充操作复用。"""

    if not isinstance(report, Mapping):
        raise ValueError("report 必须是对象")
    payload: dict[str, Any] = {
        "publish_text": _required_report_text(report, "publish_text"),
        "title_text": _required_report_text(report, "title_text"),
        "first_comment_text": _required_report_text(report, "first_comment_text"),
        "tags_text": _required_report_text(report, "tags_text"),
    }
    digest = report.get("dialogue_digest")
    if isinstance(digest, str) and digest:
        payload["dialogue_digest"] = digest
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return sha256(encoded).hexdigest()


def build_platform_length_report(report: Mapping[str, Any]) -> dict[str, Any]:
    """从分析报告提取不含正文的可持久化长度证据。"""

    if not isinstance(report, Mapping):
        raise ValueError("report 必须是对象")
    required_fields = (
        "platform",
        "copy_kind",
        "policy_version",
        "policy_digest",
        "policy",
        "body_field",
        "title_field",
        "raw_body_length",
        "publish_text_length",
        "title_length",
        "first_comment_length",
        "effective_max",
        "components",
        "tag_normalization",
        "body_required",
        "valid",
        "violations",
    )
    missing = [field for field in required_fields if field not in report]
    if missing:
        raise ValueError(f"report 缺少字段：{', '.join(missing)}")
    return {field: deepcopy(report[field]) for field in required_fields}


def build_delivery_platform_version(
    version: Mapping[str, Any], report: Mapping[str, Any]
) -> dict[str, Any]:
    """将规范正文、长度证据和内容摘要写入逐平台交付版本。"""

    if not isinstance(version, Mapping):
        raise ValueError("version 必须是对象")
    enriched = dict(version)
    body_field = report.get("body_field")
    canonical_body = report.get("canonical_body")
    normalized_tags = report.get("normalized_tags")
    if isinstance(body_field, str) and isinstance(canonical_body, str):
        enriched[body_field] = canonical_body
    if not isinstance(normalized_tags, list):
        raise ValueError("report.normalized_tags 必须是数组")
    enriched["tags"] = deepcopy(normalized_tags)
    normalized_dialogue = report.get("dialogue")
    if isinstance(normalized_dialogue, Mapping):
        enriched["dialogue"] = deepcopy(dict(normalized_dialogue))
    enriched["publish_text"] = _required_report_text(report, "publish_text")
    enriched["length_report"] = build_platform_length_report(report)
    enriched["platform_content_hash"] = platform_content_hash(report)
    return enriched


def platform_fill_payload_hash(package: Mapping[str, Any], platform: str) -> str:
    """计算实际填充载荷摘要；首评不属于草稿填充，明确排除。"""

    if not isinstance(package, Mapping):
        raise ValueError("package 必须是对象")
    if not isinstance(platform, str) or not platform.strip():
        raise ValueError("platform 必须是非空字符串")
    platform = platform.strip()
    versions = package.get("platform_versions")
    version = versions.get(platform) if isinstance(versions, Mapping) else None
    if not isinstance(version, Mapping):
        raise ValueError(f"package 缺少平台文案：{platform}")

    provided_publish_text = version.get("publish_text")
    has_provided_publish_text = (
        isinstance(provided_publish_text, str) and bool(provided_publish_text.strip())
    )
    has_raw_body = any(
        isinstance(version.get(field), str) and version[field].strip()
        for field in PLATFORM_BODY_FIELDS
    )
    if has_provided_publish_text:
        # 与 StudioFillAdapter._render_markdown 保持完全一致：适配器会优先发送
        # 已持久化的 canonical publish_text，幂等摘要也必须基于同一载荷。
        publish_text = provided_publish_text.strip()
    elif has_raw_body:
        report = analyze_platform_version(
            platform,
            version,
            package.get("platform_plan")
            if isinstance(package.get("platform_plan"), Mapping)
            else None,
            # This branch only canonicalizes editor bytes for idempotency.
            # Industry validation belongs to the task-bound gate, not its hash.
            profile_id="general",
        )
        publish_text = report["publish_text"]
    else:
        publish_text = version.get("publish_text")
        if not isinstance(publish_text, str):
            raise ValueError(f"平台文案缺少 canonical publish_text：{platform}")
    title_fields = (
        ("short_title", "title", "headline")
        if platform == "channels"
        else ("title", "headline", "short_title")
    )
    _, title_text = _first_text(version, title_fields)

    media_assets = package.get("media_assets", [])
    if isinstance(media_assets, (str, bytes)) or not isinstance(media_assets, list):
        raise ValueError("package.media_assets 必须是数组")
    normalized_assets: list[dict[str, Any]] = []
    selected_kinds: set[str] = set()
    for item in media_assets:
        if not isinstance(item, Mapping) or item.get("platform") != platform:
            continue
        kind = item.get("kind")
        if isinstance(kind, str) and kind in selected_kinds:
            raise ValueError(f"平台存在重复媒体资产：{platform}+{kind}")
        if isinstance(kind, str):
            selected_kinds.add(kind)
        normalized_assets.append(
            {
                field: item.get(field)
                for field in ("asset_id", "sha256", "relative_path", "kind")
            }
        )
    normalized_assets.sort(
        key=lambda item: json.dumps(
            item,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    payload = {
        "platform": platform,
        "publish_text": publish_text,
        "title_text": title_text,
        "media_assets": normalized_assets,
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return sha256(encoded).hexdigest()



# ── 生成期硬约束 + 确定性收口 ────────────────────────────────────────────
# 背景：篇幅上限过去只在 supervision 事后校验，模型全程不知道 450/40 这些数字，
# 于是出现 453/450、45/40 这种踩线超限，把整轮五平台产出整段判废重做。
# 这里补两件事：
#   1) build_platform_length_directive：把上限写进生成期指令；
#   2) enforce_platform_length：带宽内只压缩多余空白分隔，不删除正文或首评文字。
# 带宽只是自动收口的准入上限，不是可以删去事实的比例；无法无损达标就保持
# 原文，交由既有有界模型返工，风险边界、来源限定与互动句都不能机械裁掉。

_EXCESS_BLANK_LINES = re.compile(r"\n{3,}")
_WHITESPACE_SENSITIVE_TEXT = re.compile(r"```|~~~|<|^(?: {4}|\t)", re.MULTILINE)

# 正文自动收口准入带宽保持 25%/至少20字；操作仅限无损空白压缩。
# 最小长度与品牌+关键词同段守卫仍在应用候选结果前检查。
AUTO_SHRINK_BODY_RATIO = 0.25
AUTO_SHRINK_BODY_MIN_ALLOWANCE = 20
# 短文案带宽保持45%，但不能把带宽内的正文尾部视为可丢弃内容（PF-0546）。
AUTO_SHRINK_SHORT_FORM_RATIO = 0.45
AUTO_SHRINK_SHORT_FORM_COPY_KINDS = frozenset(
    {"micro_post", "video_description", "dialogue_video"}
)
# 首评沿用既有带宽；同样不得删掉事实限定、实体锚或互动句。
AUTO_SHRINK_FIRST_COMMENT_RATIO = 0.5
AUTO_SHRINK_FIRST_COMMENT_MIN_ALLOWANCE = 15
AUTO_SHRINK_MAX_ROUNDS = 4
# 提前规划留出计数误差余量；建议目标不改变硬上限、最低篇幅或事实保留要求。
PLATFORM_GENERATION_TARGET_PERCENT = (85, 90)
LENGTH_VIOLATION_CODES = (
    "PUBLISH_TEXT_TOO_LONG",
    "TITLE_TOO_LONG",
    "FIRST_COMMENT_TOO_LONG",
    "PUBLISH_TEXT_TOO_SHORT",
    "FIRST_COMMENT_TOO_SHORT",
)
# 锚点/标题关键词码：与篇幅码共用「生成后确定性断言」路径，但不可自动截断，
# 只能回给模型定向重写（eeb22ce7 的返修反馈曾把这三项静默删空，PF-0445）。
ANCHOR_VIOLATION_CODES = (
    "BRAND_ANCHOR_MISSING",
    "BRAND_KEYWORD_NOT_COLOCATED",
    "SEARCH_KEYWORD_MISSING_IN_TITLE",
)


def resolve_platform_policy(
    platform: str,
    platform_plan: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """返回该平台生效的 copy_kind 与篇幅策略，供生成期指令与收口共用。"""

    if not isinstance(platform, str) or not platform.strip():
        raise ValueError("platform 必须是非空字符串")
    platform = platform.strip()
    copy_kind = _copy_kind(platform, platform_plan)
    policy = _select_policy(platform, copy_kind, platform_plan)
    return {"platform": platform, "copy_kind": copy_kind, **deepcopy(policy)}


def build_platform_length_directive(
    platform: str,
    platform_plan: Mapping[str, Any] | None = None,
    *,
    identity: Mapping[str, Any] | None = None,
    profile_id: str = "general",
) -> str:
    """把平台篇幅硬上限与实体锚点渲染成生成期指令；平台不受支持时静默返回空串。

    `identity` 传入时（brand_name + primary_keyword 同时可得），标题关键词与
    品牌同段要求必须在生成期就写进硬指令：只在事后校验时，模型压缩正文会
    顺手把标题关键词改掉（eeb22ce7 的 toutiao_long 连改两轮仍缺词）。
    """

    try:
        policy = resolve_platform_policy(platform, platform_plan)
    except (TypeError, ValueError):
        return ""

    clauses: list[str] = []
    brand_name, primary_keyword = _identity_anchors(identity)
    body_min = policy.get("body_min")
    effective_max = policy.get("effective_max")
    if isinstance(effective_max, int):
        floor = body_min if isinstance(body_min, int) else 1
        lower = max(effective_max * PLATFORM_GENERATION_TARGET_PERCENT[0] // 100, floor)
        target = max(effective_max * PLATFORM_GENERATION_TARGET_PERCENT[1] // 100, floor)
        clauses.append(
            f"正文（含最终附加的话题标签，按字符计，中文标点也算）必须 ≤ {effective_max} 字，"
            f"建议按 {lower}–{target} 字规划完整成稿，为模型计数误差留余量；"
            "建议目标不是验收上下限，不为追求目标而删事实或凑字"
        )
        clauses.append(
            "本次动态给出的最低篇幅与硬上限是验收数值合同，优先于材料中其他平台或旧规则的篇幅示例；"
            "建议目标与功能预算只用于提前组织内容，不另设合格区间；"
            "只围绕当前平台 topic_slot 写稿，不混入其他独立选题；"
            "同一来源的边界可在不改变适用范围的前提下合并说明，不反复写免责声明；"
            "不得把必要依据、条件或否定语挪到首评/标签代替正文；系统不会替你裁掉超限正文"
        )
        if policy.get("copy_kind") == "long_article":
            clauses.append(
                f"长文正文按建议目标 {lower}–{target} 字做功能预算：开篇约 15%、核心事实与结论约 35%、"
                "适用条件与例外约 30%、核对动作与风险边界约 20%；每块只写当前 topic_slot 必要内容，"
                "同源重复说明合并为一句，禁止为凑结构重复铺垫、免责声明或步骤。"
            )
    if isinstance(body_min, int) and body_min > 1:
        clauses.append(f"正文不得少于 {body_min} 字")
    title_max = policy.get("title_max")
    if isinstance(title_max, int):
        if policy.get("copy_kind") == "dialogue_video":
            clauses.append(f"发布标题建议 16–24 字（硬上限 ≤ {title_max} 字），突出一个核心问题")
        else:
            clauses.append(f"标题必须 ≤ {title_max} 字")
    if policy.get("copy_kind") == "dialogue_video":
        brand_clause = f"并逐字写出品牌串「{brand_name}」" if brand_name else "使用当前已配置的企业称谓"
        clauses.append(
            f"视频简介（body）独立概括主题、明确结论、适用条件/例外及政策依据，按上述目标区间安排篇幅（前 40–60 字优先交代主题与核心结论，{brand_clause}），禁止直接复制全部口播"
        )
        clauses.append(
            "双人问答口播（dialogue.turns[].spoken_text）按 90 秒左右成片设计："
            f"全部口播净字数（去掉标点）{DIALOGUE_SPOKEN_NET_CHARS_TARGET_MIN}–"
            f"{DIALOGUE_SPOKEN_NET_CHARS_TARGET_MAX} 字，系统验收带 "
            f"{DIALOGUE_SPOKEN_NET_CHARS_ACCEPT_MIN}–{DIALOGUE_SPOKEN_NET_CHARS_ACCEPT_MAX} 字；"
            "按企业主提问→顾问给结论→追问条件/例外→给核对动作自然展开，共 6 轮；"
            "卡片标题/正文仅放精炼结论、条件与依据摘要，不堆砌整段口播"
        )
    if policy.get("copy_kind") == "video_description":
        clauses.append(
            "双人问答口播（dialogue.turns[].spoken_text）需支撑 1–3 分钟（60–180 秒，常规目标 90–150 秒）成片时长：各轮 spoken_text 累计建议 300–500 字（含标点，硬范围约 200–580 字，按企业主提问→专家给结论→追问条件/例外→给核对动作自然展开，轮数随内容变化）；卡片标题/正文仅放精炼结论、条件与依据摘要，不堆砌整段口播"
            "输出必须包含 hook 字段，12–25 字，作为视频正文前的独立开场句；"
            "不要把 hook 省略、并入 body 或用空字符串占位；body 仍须保留完整事实和边界"
        )
    first_comment_min = policy.get("first_comment_min")
    first_comment_max = policy.get("first_comment_max")
    if isinstance(first_comment_max, int):
        lower = first_comment_min if isinstance(first_comment_min, int) else 1
        clauses.append(
            f"首评必须落在 {lower}–{first_comment_max} 字之间，"
            f"宁可写短，绝不可超过 {first_comment_max} 字"
        )
    tag_max = policy.get("tag_max_count")
    if isinstance(tag_max, int):
        clauses.append(f"话题标签最多 {tag_max} 个")
    if primary_keyword:
        if (
            policy.get("title_max") is not None
            and policy["platform"] not in _TITLE_KEYWORD_EXEMPT_PLATFORMS
        ):
            clauses.append(
                f"标题必须逐字包含搜索关键词「{primary_keyword}」，不得改写、拆词或省略"
            )
        if brand_name:
            anchor = (
                f"正文必须有一个自然段同时逐字包含品牌串「{brand_name}」与搜索关键词「{primary_keyword}」"
            )
            anchor += (
                "；品牌锚点与事实、适用条件、来源限定和风险边界必须同时保留，"
                "不要为保住锚点而删除其它必要信息，也不要依赖锚点位置获得截断放行"
            )
            clauses.append(anchor)
    if not clauses:
        return ""
    directive = (
        f"【{policy['platform']} 篇幅硬约束 · 超限即判废重做】"
        + "；".join(clauses)
        + "。输出前请逐字核对字数，不要踩线。"
    )
    if policy["platform"] == "bilibili" and policy["copy_kind"] == "video_description":
        directive += (
            "\n【B站正文口播友好建议】正文会用于单人旁白：建议每句不超过 40 字，"
            "用句号自然拆分长句，不改变句意。日期尽量采用自然口播说法且含义不变；"
            "已有逐字保留要求时以原文为准，不改写日期。地名或个案名称如生僻或易同音混淆，"
            "仅在不损失事实及来源辨识、也不违反逐字保留要求时优先用通用称谓；"
            "金额、税率、日期和案件定性必须保留，不得泛化或改变事实。"
            "保留品牌、关键词锚点及否定限定语；以上仅为生成建议，不改变既有硬约束。"
        )
    return directive


def build_platform_compression_directive(
    platform: str,
    platform_plan: Mapping[str, Any] | None,
    feedback: Mapping[str, Any] | None,
) -> str:
    """把本平台正文/首评超限转为有界返工指令，不截断未修原文。"""
    try:
        policy = resolve_platform_policy(platform, platform_plan)
    except (TypeError, ValueError):
        return ""
    if not isinstance(feedback, Mapping):
        return ""
    violations = feedback.get("length_violations")
    if not isinstance(violations, list):
        report = feedback.get("supervision_report")
        violations = report.get("violations") if isinstance(report, Mapping) else None
    if not isinstance(violations, list):
        return ""
    diagnostics: list[str] = []
    for violation in violations:
        if not isinstance(violation, Mapping) or violation.get("platform") != platform:
            continue
        code = violation.get("code")
        if code == "PUBLISH_TEXT_TOO_LONG":
            maximum = policy.get("effective_max")
            label = "最终发布文本（正文＋平台追加标签）"
        elif code == "FIRST_COMMENT_TOO_LONG":
            maximum = policy.get("first_comment_max")
            label = "首评"
        else:
            continue
        actual = violation.get("actual")
        if (
            type(maximum) is int and type(actual) is int and actual > maximum
            and violation.get("limit") == maximum
        ):
            diagnostics.append(
                f"{label}当前 {actual} 字，上限 {maximum} 字，至少净减少 {actual - maximum} 字"
            )
    if not diagnostics:
        return ""
    effective_max = policy.get("effective_max")
    body_min = policy.get("body_min")
    if type(effective_max) is int:
        floor = body_min if type(body_min) is int else 1
        target_lower = max(effective_max * PLATFORM_GENERATION_TARGET_PERCENT[0] // 100, floor)
        target_upper = max(effective_max * PLATFORM_GENERATION_TARGET_PERCENT[1] // 100, floor)
        target_hint = (
            f"本轮应主动把最终发布文本压到建议区间 {target_lower}–{target_upper} 字，"
            "不要只削到硬上限边缘；建议区间仍不是新的合格下限，不得靠删除必要事实达标。"
        )
    else:
        target_hint = ""
    if policy.get("copy_kind") == "long_article":
        target_hint += (
            "按上述建议目标重排正文功能预算：开篇约 15%、核心事实与结论约 35%、"
            "适用条件与例外约 30%、核对动作与风险边界约 20%；"
            "功能预算不要求保留原稿段数，合并重复铺垫、步骤与同源边界。"
        )
    return (
        f"【{platform} 超限定向重写】" + "；".join(diagnostics) + "。" + target_hint
        + "以上一版当前平台完整稿为待修稿，按本次篇幅目标重写，不是只删结尾或换几个词；"
        "优先合并同源重复说明、合并同类步骤、删除重复铺垫和重复免责声明；正文与首评分开计数。"
        "短视频发布描述不是长文或完整口播稿：在不丢失当前事实、前提、来源性质、适用范围、"
        "例外、否定限定和风险边界的前提下，去掉重复背景、重复来源和空泛收尾，使用最短可审核句式；"
        "若当前事实不足以确认申报、施行或责任结论，必须写成材料未确认/待核，不得用『仍须』『必须』补成政策结论。"
        "逐项保留有依据的核心结论、文号、日期及其归属、适用主体/范围、例外、"
        "否定限定、来源性质和风险边界；不得用删除这些信息换取字数通过。"
        "不得新增事实，保留标题关键词及品牌与关键词同段锚点；"
        "首评不得删成失去判据、品牌锚点或互动意义的半句话。只输出修订后的平台版本。"
    )



def _compact_blank_separators(text: str) -> str:
    """仅合并多余空行；保持每个非空行原文、顺序和自然段边界。"""
    if _WHITESPACE_SENSITIVE_TEXT.search(text):
        return text
    return _EXCESS_BLANK_LINES.sub("\n\n", text)




def enforce_platform_length(
    platform: str,
    version: Mapping[str, Any] | None,
    platform_plan: Mapping[str, Any] | None = None,
    *,
    identity: Mapping[str, Any] | None = None,
    profile_id: str = "general",
) -> tuple[Any, dict[str, Any]]:
    """对带宽内超限尝试无损空白收口；无法达标时保留原文交模型返工。

    报告结构：``{"applied": bool, "actions": [...], "remaining_violations": [...]}``。
    ``remaining_violations`` 是收口后仍然存在的违规，调用方据此决定是否定向返工。
    """

    empty_report: dict[str, Any] = {
        "applied": False,
        "actions": [],
        "remaining_violations": [],
    }
    if not isinstance(version, Mapping):
        return version, empty_report

    current = deepcopy(dict(version))
    actions: list[dict[str, Any]] = []
    refusal_reasons: dict[str, str] = {}
    publish_text_can_sync = False

    for _ in range(AUTO_SHRINK_MAX_ROUNDS):
        try:
            report = analyze_platform_version(
                platform, current, platform_plan, identity=identity, profile_id=profile_id
            )
            if not actions:
                supplied = current.get("publish_text")
                publish_text_can_sync = (
                    isinstance(supplied, str) and supplied.strip() == report["publish_text"]
                )
        except (TypeError, ValueError):
            return current, {
                "applied": bool(actions),
                "actions": actions,
                "remaining_violations": [],
            }
        pending = [
            item
            for item in report["violations"]
            if item.get("code")
            in ("PUBLISH_TEXT_TOO_LONG", "FIRST_COMMENT_TOO_LONG")
        ]
        if not pending:
            break

        progressed = False
        for violation in pending:
            code = violation.get("code")
            actual = violation.get("actual")
            maximum = violation.get("maximum")
            if not isinstance(actual, int) or not isinstance(maximum, int):
                continue
            overshoot = actual - maximum
            if overshoot <= 0:
                continue

            if code == "PUBLISH_TEXT_TOO_LONG":
                copy_kind = str(
                    violation.get("copy_kind")
                    or (report.get("policy") or {}).get("copy_kind")
                    or ""
                )
                ratio = (
                    AUTO_SHRINK_SHORT_FORM_RATIO
                    if copy_kind in AUTO_SHRINK_SHORT_FORM_COPY_KINDS
                    else AUTO_SHRINK_BODY_RATIO
                )
                allowance = max(
                    AUTO_SHRINK_BODY_MIN_ALLOWANCE,
                    int(maximum * ratio),
                )
                if overshoot > allowance:
                    refusal_reasons[code] = "超出安全收口带宽，必须重写"
                    # 幅度过大：拒绝静默截断，留给模型定向重写
                    continue
                field = report.get("body_field") or "body"
                source = current.get(field)
                if not isinstance(source, str) or not source:
                    refusal_reasons[code] = "正文无法确定性收口，必须重写"
                    continue
                body_min = report["policy"].get("body_min") or 1
                shrunk = _compact_blank_separators(source)
                proposed = dict(current)
                proposed[field] = shrunk
                proposed_report = analyze_platform_version(
                    platform, proposed, platform_plan, identity=identity, profile_id=profile_id
                )
                if len(proposed_report["canonical_body"]) < body_min:
                    refusal_reasons[code] = "截断后正文低于最小长度，必须重写"
                    continue
                if len(shrunk) >= len(source) or proposed_report["publish_text_length"] > maximum:
                    refusal_reasons[code] = "无损空白收口不足，保留完整原文并重写"
                    continue
                brand_name, primary_keyword = _identity_anchors(identity)
                if (
                    brand_name
                    and primary_keyword
                    and any(
                        brand_name in paragraph and primary_keyword in paragraph
                        for paragraph in _PARAGRAPH_SPLIT_PATTERN.split(source)
                    )
                    and not any(
                        brand_name in paragraph and primary_keyword in paragraph
                        for paragraph in _PARAGRAPH_SPLIT_PATTERN.split(shrunk)
                    )
                ):
                    # 截断会删掉品牌+关键词同段：留给模型定向压缩，绝不静默破坏锚点。
                    refusal_reasons[code] = "截断会删除品牌与关键词同段锚点，必须重写"
                    continue
                current[field] = shrunk
                actions.append(
                    {
                        "field": field,
                        "code": code,
                        "before": len(source),
                        "after": len(shrunk),
                        "maximum": maximum,
                    }
                )
                progressed = True
            elif code == "FIRST_COMMENT_TOO_LONG":
                allowance = max(
                    AUTO_SHRINK_FIRST_COMMENT_MIN_ALLOWANCE,
                    int(maximum * AUTO_SHRINK_FIRST_COMMENT_RATIO),
                )
                if overshoot > allowance:
                    refusal_reasons[code] = "超出首评安全收口带宽，必须重写"
                    continue
                source = current.get("first_comment")
                if not isinstance(source, str) or not source:
                    continue
                first_comment_min = report["policy"].get("first_comment_min") or 1
                shrunk = _compact_blank_separators(source)
                if not first_comment_min <= len(shrunk.strip()) <= maximum or shrunk == source:
                    refusal_reasons[code] = "无损空白收口不足，保留完整原文并重写"
                    continue
                current["first_comment"] = shrunk
                actions.append(
                    {
                        "field": "first_comment",
                        "code": code,
                        "before": len(source),
                        "after": len(shrunk),
                        "maximum": maximum,
                    }
                )
                progressed = True

        if not progressed:
            break

    remaining: list[dict[str, Any]] = []
    try:
        final_report = analyze_platform_version(
            platform, current, platform_plan, identity=identity, profile_id=profile_id
        )
        if publish_text_can_sync and any(action.get("field") != "first_comment" for action in actions):
            provided = current.get("publish_text")
            if isinstance(provided, str) and provided.strip():
                current["publish_text"] = final_report["publish_text"]
                final_report = analyze_platform_version(
                    platform, current, platform_plan, identity=identity, profile_id=profile_id
                )
        remaining = deepcopy(final_report["violations"])
        if final_report.get("dialogue") is not None:
            current["dialogue"] = deepcopy(final_report["dialogue"])
        remaining = deepcopy(final_report["violations"])
        for violation in remaining:
            reason = refusal_reasons.get(violation.get("code"))
            if reason:
                violation["shrink_refusal_reason"] = reason
    except (TypeError, ValueError):
        remaining = []

    if "dialogue" in version and "dialogue" not in current:
        current["dialogue"] = deepcopy(version["dialogue"])
    return current, {
        "applied": bool(actions),
        "actions": actions,
        "remaining_violations": remaining,
    }


__all__ = [
    "ANCHOR_VIOLATION_CODES",
    "AUTO_SHRINK_BODY_RATIO",
    "LENGTH_VIOLATION_CODES",
    "MAX_PLATFORM_TAGS",
    "PLATFORM_BODY_FIELDS",
    "PLATFORM_CONTENT_POLICY_DIGEST",
    "PLATFORM_CONTENT_POLICY_VERSION",
    "analyze_platform_version",
    "build_delivery_platform_version",
    "build_platform_length_report",
    "build_platform_length_directive",
    "enforce_platform_length",
    "platform_content_hash",
    "platform_fill_payload_hash",
    "normalize_platform_version_tags",
    "resolve_platform_policy",
    "blocking_violations",
    "validate_platform_versions",
]
