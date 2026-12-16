from __future__ import annotations

import logging
import re
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

from .author_identity import load_author_profile

logger = logging.getLogger(__name__)

# 电话标记词（必须有明确标记才判定电话，避免误伤裸财税数字）
_PHONE_MARKERS = (
    r"(?:电话|手机(?:号(?:码)?)?|联系电话|咨询电话|客服电话|热线电话|"
    r"服务热线|咨询热线|致电|拨打|联系方式|联系我|请联系|tel|phone|mobile)"
)

# 电话号码：11位手机、带区号固话、400/800客服号
_PHONE_PATTERN = re.compile(
    r"(?:" + _PHONE_MARKERS + r")"
    r"[:：\s\-]*"
    r"(?P<num>"
    r"(?:1[3-9]\d[\s\-]?\d{4}[\s\-]?\d{4})"
    r"|(?:0\d{2,3}[\s\-]?\d{7,8})"
    r"|(?:[48]00[\s\-]?\d{3,4}[\s\-]?\d{3,4})"
    r")",
    re.IGNORECASE,
)

# 政策与政务热线白名单（完整相等才豁免，不得做子串匹配）
_GOVERNMENT_HOTLINE_NUMBERS = frozenset({"12366", "12345", "110", "119", "120"})

# URL 链接（外链即使官网也不设置正文白名单）
_URL_PATTERN = re.compile(
    r"https?://[a-zA-Z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+",
    re.IGNORECASE,
)
_WWW_PATTERN = re.compile(
    r"(?:^|(?<=[\s,;:，；：(（<]))www\.[a-zA-Z0-9\-]+(?:\.[a-zA-Z0-9\-]+)+(?:/[a-zA-Z0-9\-._~:/?#\[\]@!$&'()*+,;=%]*)?",
    re.IGNORECASE,
)

# 保守裸域名常见 TLD 分支。
# 排除邮箱前缀与政策数字/缩写编号
_TLD_PATTERN = (
    r"(?:gov\.cn|com\.cn|net\.cn|org\.cn|edu\.cn|"
    r"cn|com|net|org|cc|io|ai|co|xyz|top|info|biz|tv|me|vip|cloud|site|online|tech)"
)
_BARE_DOMAIN_PATTERN = re.compile(
    r"(?<![@a-zA-Z0-9_.-])"
    r"(?:[a-zA-Z0-9](?:[a-zA-Z0-9\-]{0,61}[a-zA-Z0-9])?\.)+"
    + _TLD_PATTERN
    + r"(?::\d{1,5})?"
    + r"(?:/[a-zA-Z0-9\-._~:/?#\[\]@!$&'()*+,;=%]*)?",
    re.IGNORECASE,
)

# 邮箱地址
_EMAIL_PATTERN = re.compile(
    r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}",
)

# 微信号标记词与账号格式
_WECHAT_MARKERS = r"(?:微信号|微信同号|加(?:我)?微(?:信)?|私信微信|微信|vx|v信|威信|wx|VX)"
_WECHAT_PATTERN = re.compile(
    r"(?:" + _WECHAT_MARKERS + r")"
    r"[:：\s]*"
    r"(?P<id>[a-zA-Z][-_a-zA-Z0-9]{5,19}|1[3-9]\d{9})",
)

# 排除通用英文科技词，避免如"微信Android版"误匹配
_WECHAT_EXCLUDED_IDS = frozenset(
    {"android", "iphone", "windows", "wechat", "tencent", "python"}
)

# 作者自述与承接谓词
_SELF_PREDICATES = (
    r"(?:也是|同时是|并拥有|并且是|并持有|兼任|兼具|现为|是|为|作为|乃是|身为|考取|取得|持有|拥有|具备|做过|名下有)"
)

# 机构自称“本所”/“本事务所”的主语上下文匹配（避免误伤“成本所需”等词汇）
_FIRM_PATTERN = re.compile(
    r"(?:(?<![成资样基账各书])本(?:税务师)?事务所|"
    r"(?:^|(?<=[，。！？；：\s\n(（“]))本所(?=[为有在将已可向与经由委受]|提供|接受|建议|办理|出具|律师|税务师|团队|业务)|"
    r"(?:由|向|在|委托|联系)本所)"
)


def check_unauthorized_contact(text: str) -> str | None:
    """检查文本中是否包含未授权联系方式。

    命中返回类别字符串 ("url", "email", "phone", "wechat")，未命中返回 None。
    刻意不返回、不打印具体联系值，确保隐私与敏感值不落审计报告与日志。
    """
    if not text:
        return None

    # 1. 明确 URL 链接（含 http(s):// 与 www. 开头外链，外链即使官网也不设正文白名单）
    if _URL_PATTERN.search(text) or _WWW_PATTERN.search(text):
        return "url"

    # 2. 邮箱（先于裸域名检测，确保 user@domain.com 判为 email 而非 url）
    if _EMAIL_PATTERN.search(text):
        return "email"

    # 3. 保守裸域名常见 TLD。
    if _BARE_DOMAIN_PATTERN.search(text):
        return "url"

    # 4. 电话（仅完整相等才视为政策热线豁免，绝不做子串豁免）
    for match in _PHONE_PATTERN.finditer(text):
        num_str = re.sub(r"[\s\-]", "", match.group("num"))
        if num_str in _GOVERNMENT_HOTLINE_NUMBERS:
            continue
        return "phone"

    # 5. 微信号
    for match in _WECHAT_PATTERN.finditer(text):
        wx_id = match.group("id")
        if wx_id.lower() in _WECHAT_EXCLUDED_IDS:
            continue
        return "wechat"

    return None


def _quote_spans(text: str) -> list[tuple[int, int]]:
    """提取文本中明确的引号或引述区间，供过滤第三方引述中的机构或资质表述。"""
    spans: list[tuple[int, int]] = []
    for pattern in (r"“([^”]+)”", r"‘([^’]+)’", r"\"([^\"]+)\"", r"\'([^\']+)\'"):
        for m in re.finditer(pattern, text):
            spans.append(m.span())
    return spans


def check_author_identity(
    text: str,
    profile: Mapping[str, Any] | None = None,
    *,
    is_expert: bool = False,
    profile_id: str | None = None,
) -> str | None:
    """检查文本中是否存在作者违规自称（资质冒用或禁止的机构化自称）。

    命中返回匹配的违规项，未命中返回 None。
    歧义不判，模糊“我们公司”不判；第三方介绍、免责声明、客户引述均不触发。
    排除引述与否定自述按跨度局部判断，不采用整段全局替换，确保同文另一句违规仍被检出。
    """
    if not text:
        return None

    prof = profile if profile is not None else load_author_profile(profile_id=profile_id)
    raw_claims = prof.get("forbidden_self_claims")
    if not isinstance(raw_claims, (list, tuple)):
        logger.warning(
            "author_output_contract: author_profile missing or invalid forbidden_self_claims; skipping identity check"
        )
        return None

    forbidden_claims = [
        str(c).strip() for c in raw_claims if isinstance(c, str) and str(c).strip()
    ]
    if not forbidden_claims:
        logger.warning(
            "author_output_contract: forbidden_self_claims empty; skipping identity check"
        )
        return None

    quotes = _quote_spans(text)

    def is_in_quotes(start: int, end: int) -> bool:
        return any(q_start <= start and end <= q_end for q_start, q_end in quotes)

    clause_delimiters = frozenset("，,。；;！？!?\n\r：:")
    negation_tail_pattern = re.compile(
        r"(?:不构成|不具有|未取得|不是|并非|不代表|第三方|委托|聘请|建议咨询)"
        r"[的\s]{0,2}$"
    )

    def is_negated_or_third_party(start: int) -> bool:
        clause_start = start
        while clause_start > 0 and text[clause_start - 1] not in clause_delimiters:
            clause_start -= 1
        prefix = text[clause_start:start].rstrip()
        if not prefix:
            return False
        return bool(negation_tail_pattern.search(prefix))
    institutional_terms = frozenset({"我们公司", "我们团队", "本所", "本事务所"})
    credential_claims = [c for c in forbidden_claims if c not in institutional_terms]

    # 作者身份实体词（品牌名、别名、真名）
    author_names: list[str] = []
    brand = prof.get("brand_name")
    if isinstance(brand, str) and brand.strip():
        author_names.append(brand.strip())
    aliases = prof.get("brand_aliases")
    if isinstance(aliases, Sequence):
        for a in aliases:
            if isinstance(a, str) and a.strip():
                author_names.append(a.strip())
    real_name = prof.get("real_name")
    if isinstance(real_name, str) and real_name.strip():
        author_names.append(real_name.strip())

    author_pronouns = ["我", "笔者", "本人"]
    all_author_identifiers = list(dict.fromkeys([*author_names, *author_pronouns]))

    # 1. 机构化自称检查
    # 1.1 "本所" / "本事务所"（需有明确主语机构自称，不硬匹配裸子串，避免误伤“成本所需”）
    if any(term in forbidden_claims for term in ("本所", "本事务所")):
        for match in _FIRM_PATTERN.finditer(text):
            if is_in_quotes(match.start(), match.end()):
                continue
            if is_negated_or_third_party(match.start()):
                continue
            return "本所"

    # 1.2 "我们团队"
    if "我们团队" in forbidden_claims:
        for match in re.finditer(r"我们团队", text):
            if is_in_quotes(match.start(), match.end()):
                continue
            if is_negated_or_third_party(match.start()):
                continue
            return "我们团队"

    # 1.3 "我们公司"：模糊不判；仅在 expert 明确陈述或绑定作者身份时判定
    if "我们公司" in forbidden_claims:
        for match in re.finditer(r"我们公司", text):
            if is_in_quotes(match.start(), match.end()):
                continue
            if is_negated_or_third_party(match.start()):
                continue
            if is_expert:
                return "我们公司"
            # 正文中明确与作者名绑定（如"操作者我们公司"、"我是操作者，我们公司"、"笔者所在我们公司"）
            bound_pattern = (
                r"(?:" + "|".join(re.escape(name) for name in all_author_identifiers) + r")"
                r"[，,、\s]{0,4}(?:所在(?:的)?|名下(?:的)?|的)?[，,、\s]{0,4}我们公司"
            )
            if re.search(bound_pattern, text):
                return "我们公司"

    # 2. 执业资质与专家称号自称检查 (credential_claims)
    if credential_claims:
        claims_pattern = "|".join(re.escape(c) for c in credential_claims)
        author_pattern = "|".join(re.escape(i) for i in all_author_identifiers)

        # 模式一：作者第一人称/称呼 + 承接谓词 + 资质项（如"我是示例品牌，也是注册税务师"、"笔者持有执业资格"）
        pattern_forward = re.compile(
            r"(?:" + author_pattern + r")"
            r"[，,、\s]{0,3}"
            r"(?:" + _SELF_PREDICATES + r")"
            r"[，,、\s]{0,3}"
            r"(?P<claim>" + claims_pattern + r")"
        )
        for match in pattern_forward.finditer(text):
            if is_in_quotes(match.start(), match.end()):
                continue
            if is_negated_or_third_party(match.start()):
                continue
            return match.group("claim")

        # 模式二：资质项 + 作者专名（如"注册税务师操作者"、"财税专家示例品牌"）
        if author_names:
            names_pattern = "|".join(re.escape(n) for n in author_names)
            pattern_title_name = re.compile(
                r"(?P<claim>" + claims_pattern + r")"
                r"[，,、\s]{0,3}"
                r"(?:" + names_pattern + r")"
            )
            for match in pattern_title_name.finditer(text):
                if is_in_quotes(match.start(), match.end()):
                    continue
                if is_negated_or_third_party(match.start()):
                    continue
                return match.group("claim")

        # 模式三无主语泛匹配已移除：避免误伤“你的税务师是注册税务师吗”“承办人为税务师”，
        # 保持明确作者第一人称/专名自称（模式一、模式二）严格命中。
    return None


def iter_public_fields(
    version: Mapping[str, Any],
    publish_text: str | None = None,
) -> Iterator[tuple[str, str, bool, bool]]:
    """按公开字段白名单遍历待校验文本。

    yield: (field_path, text, is_asker, is_expert)
    白名单：canonical 正文、实际 title（扫所有公开别名：short_title, title, headline）、
    first_comment、hook、cover_headline、
    dialogue.turns[*].spoken_text (asker 仅豁免作者自称，联系方式仍校验)、
    dialogue.turns[*].card_title/card_body。
    绝不递归扫全部 JSON，排除 evidence/citation/source/TTS/配置。
    """
    if not isinstance(version, Mapping):
        return

    # 1. 先标记实际正文位置，再检查不同的最终发布文本，避免相同正文重复报错。
    body_fields = ("body", "content", "copy", "script", "description")
    seen_texts: set[str] = set()
    for field in body_fields:
        value = version.get(field)
        if isinstance(value, str) and value.strip():
            text = value.strip()
            seen_texts.add(text)
            yield (field, text, False, False)
            break
    for value in (publish_text, version.get("publish_text")):
        if isinstance(value, str) and value.strip():
            text = value.strip()
            if text not in seen_texts:
                seen_texts.add(text)
                yield ("publish_text", text, False, False)

    # 3. 标签 tags（字符串或列表，显式遍历覆盖两路径）
    tags = version.get("tags")
    if isinstance(tags, str) and tags.strip():
        yield ("tags", tags.strip(), False, False)
    elif isinstance(tags, (list, tuple)):
        for idx, tag in enumerate(tags):
            if isinstance(tag, str) and tag.strip():
                yield (f"tags[{idx}]", tag.strip(), False, False)

    # 4. 标题（扫描所有公开标题别名，不 break，channels 优先 short_title 亦能完全覆盖）
    seen_titles: set[tuple[str, str]] = set()
    for title_field in ("short_title", "title", "headline"):
        val = version.get(title_field)
        if isinstance(val, str) and val.strip():
            stripped = val.strip()
            if (title_field, stripped) not in seen_titles:
                seen_titles.add((title_field, stripped))
                yield (title_field, stripped, False, False)

    # 5. 首评
    first_comment = version.get("first_comment")
    if isinstance(first_comment, str) and first_comment.strip():
        yield ("first_comment", first_comment, False, False)

    # 6. 开场勾子 hook（加入实际回退 opening_hook）
    hook = version.get("hook")
    hook_field = "hook"
    if not (isinstance(hook, str) and hook.strip()):
        opening_hook = version.get("opening_hook")
        if isinstance(opening_hook, str) and opening_hook.strip():
            hook = opening_hook
            hook_field = "opening_hook"
    if isinstance(hook, str) and hook.strip():
        yield (hook_field, hook, False, False)

    # 7. 封面大字报 cover_headline
    cover_headline = version.get("cover_headline")
    if isinstance(cover_headline, str) and cover_headline.strip():
        yield ("cover_headline", cover_headline, False, False)
    elif isinstance(cover_headline, Sequence) and not isinstance(
        cover_headline, (str, bytes)
    ):
        for idx, item in enumerate(cover_headline):
            if isinstance(item, str) and item.strip():
                yield (f"cover_headline[{idx}]", item, False, False)

    # 8. 对白 turns（使用零基数值数组索引 idx，field 为真实 JSON 路径，杜绝泄露 turn_id）
    dialogue = version.get("dialogue")
    if isinstance(dialogue, Mapping):
        turns = dialogue.get("turns")
        if isinstance(turns, Sequence) and not isinstance(turns, (str, bytes)):
            for idx, turn in enumerate(turns):
                if not isinstance(turn, Mapping):
                    continue
                speaker = turn.get("speaker")
                is_asker = speaker == "asker"
                is_expert = speaker == "expert"

                spoken = turn.get("spoken_text")
                if isinstance(spoken, str) and spoken.strip():
                    yield (
                        f"dialogue.turns[{idx}].spoken_text",
                        spoken,
                        is_asker,
                        is_expert,
                    )

                card_title = turn.get("card_title")
                if isinstance(card_title, str) and card_title.strip():
                    yield (
                        f"dialogue.turns[{idx}].card_title",
                        card_title,
                        False,
                        False,
                    )

                card_body = turn.get("card_body")
                if isinstance(card_body, str) and card_body.strip():
                    yield (
                        f"dialogue.turns[{idx}].card_body",
                        card_body,
                        False,
                        False,
                    )


def check_platform_public_content(
    platform: str,
    version: Mapping[str, Any],
    *,
    copy_kind: str = "",
    publish_text: str | None = None,
    profile: Mapping[str, Any] | None = None,
    profile_id: str | None = None,
) -> list[dict[str, Any]]:
    """校验单个平台公开字段，返回符合平台内容契约的 violations 列表。"""
    violations: list[dict[str, Any]] = []
    # 每次调用只加载一次对外身份档案，传递给每个字段复用，杜绝全局永久缓存
    prof = profile if profile is not None else load_author_profile(profile_id=profile_id)

    for field, text, is_asker, is_expert in iter_public_fields(
        version, publish_text=publish_text
    ):
        # 1. 外部联系方式检查（所有公开字段均校验，包括 asker spoken_text 与 cards）
        contact_type = check_unauthorized_contact(text)
        if contact_type:
            violations.append(
                {
                    "code": "UNAUTHORIZED_CONTACT_CLAIM",
                    "platform": platform,
                    "copy_kind": copy_kind,
                    "field": field,
                    "actual": contact_type,
                    "severity": "error",
                    "message": (
                        f"平台公开文案包含未授权的联系方式（类别：{contact_type}），"
                        "正文、首评、封面与视频文字等公开展示字段严禁外链或联系方式导流。"
                    ),
                }
            )

        # 2. 作者资质与身份自称检查（asker 角色豁免身份判断）
        if not is_asker:
            identity_claim = check_author_identity(
                text, profile=prof, is_expert=is_expert
            )
            if identity_claim:
                violations.append(
                    {
                        "code": "AUTHOR_IDENTITY_VIOLATION",
                        "platform": platform,
                        "copy_kind": copy_kind,
                        "field": field,
                        "actual": identity_claim,
                        "severity": "error",
                        "message": (
                            f"平台公开文案出现禁止自称的资质或机构化表述（命中「{identity_claim}」）："
                            "对外身份表述必须严格遵循 author_profile.json，禁止夸大资质或虚构机构化身份。"
                        ),
                    }
                )

    return violations
