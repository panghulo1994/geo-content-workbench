from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from typing import Any
from tax_agents.profile_copy import NEUTRAL_TOPIC_ANGLES, load_profile



TOPIC_GROUP_SIZE = 6
TOTAL_TOPIC_SEEDS = TOPIC_GROUP_SIZE * 2
# 标题里的主题片段与引导片段各自的长度上限。
# 超出后按断句/括号边界收口，避免出现「（津税三稽罚〔2」这类截断残片。
TOPIC_TEXT_LIMIT = 42
TOPIC_LEAD_LIMIT = 36
# 引导片段的兜底措辞必须是名词短语：模板会把它嵌进「先把{lead}的政策边界讲清楚」，
# 动词短语会拼出「先把先梳理…的政策边界讲清楚」这种病句。
DEFAULT_TOPIC_LEAD = "适用条件与留痕要求"
DERIVED_LEAD_MARKER = "；补充关注"
_SENTENCE_BOUNDARIES = "，。；：、？！；：？！…—"
# ASCII 句点与逗号不作断句：22.85 万元、9,000 这类数字会被劈成半截。
_TOKEN_CHARS = frozenset("0123456789.,%/-abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ")
_BRACKET_PAIRS = {
    "（": "）",
    "(": ")",
    "〔": "〕",
    "[": "]",
    "【": "】",
    "《": "》",
    "「": "」",
    "\u201c": "\u201d",
}
_TRIM_CHARS = (
    _SENTENCE_BOUNDARIES
    + "".join(_BRACKET_PAIRS)
    + "".join(_BRACKET_PAIRS.values())
    + " /-·"
)
DERIVED_TOPIC_ANGLES = NEUTRAL_TOPIC_ANGLES
LONG_FORM_CONTENT_PLANS = (
    (
        "政策解读",
        "{topic}适用于谁？先把{lead}的政策边界讲清楚",
        "从适用对象、时间范围和例外情形三个层次核对{lead}。",
    ),
    (
        "执行清单",
        "{topic}落地前准备什么？围绕{lead}列一份执行清单",
        "把{lead}拆成办理步骤、责任人和复核节点。",
    ),
    (
        "风险案例",
        "{topic}最容易踩什么坑？从{lead}拆解风险场景",
        "用典型业务场景说明{lead}可能触发的风险和纠偏动作。",
    ),
    (
        "资料留痕",
        "{topic}怎么留证据？围绕{lead}建立资料链",
        "围绕{lead}整理原始凭证、台账、审批和留存期限。",
    ),
    (
        "主体差异",
        "{topic}不同主体怎么处理？重点核对{lead}",
        "比较不同企业、人员或业务模式下{lead}的口径差异。",
    ),
    (
        "时间节点",
        "{topic}何时申报、何时留痕？拆解{lead}的时间线",
        "按发生、申报、复核和留档节点梳理{lead}。",
    ),
)
MICRO_HEADLINE_CONTENT_PLANS = (
    (
        "期限提醒",
        "{topic}别错过：先核对{lead}的时间节点",
        "只提醒与{lead}直接相关的期限和下一步动作。",
    ),
    (
        "数字门槛",
        "{topic}先看这个门槛：{lead}",
        "聚焦{lead}中的金额、比例、次数或适用门槛，并标为待核验。",
    ),
    (
        "常见误区",
        "{topic}别想当然：{lead}还要回查",
        "指出围绕{lead}最容易出现的一个误判。",
    ),
    (
        "马上行动",
        "{topic}今天先做一件事：核对{lead}",
        "把{lead}改写成读者今天就能执行的一步检查。",
    ),
    (
        "场景问答",
        "遇到{topic}怎么办？先确认{lead}",
        "用一个具体问答讲清{lead}需要补充的事实。",
    ),
    (
        "风险红旗",
        "{topic}出现这个信号要警惕：{lead}",
        "围绕{lead}提炼一个需要立即复核的风险信号。",
    ),
)


def _text(value: Any) -> str:
    if isinstance(value, str):
        return " ".join(value.split()).strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return ""


def _first_text(values: Any) -> str:
    if isinstance(values, Sequence) and not isinstance(values, (str, bytes)):
        for value in values:
            text = _text(value)
            if text:
                return text
    return _text(values)


def _texts(values: Any) -> list[str]:
    if isinstance(values, Sequence) and not isinstance(values, (str, bytes)):
        return [text for text in (_text(value) for value in values) if text]
    text = _text(values)
    return [text] if text else []


def _compact(value: str) -> str:
    return "".join(character for character in value if character.isalnum()).casefold()


def _cut_before_unclosed_bracket(text: str) -> str:
    """截断处若把括号劈开，就退到该括号之前。"""
    stack: list[tuple[str, int]] = []
    for index, character in enumerate(text):
        if character in _BRACKET_PAIRS:
            stack.append((character, index))
        elif stack and character == _BRACKET_PAIRS[stack[-1][0]]:
            stack.pop()
    return text[: stack[0][1]] if stack else text


def _condense(value: Any, limit: int) -> str:
    """按断句与括号边界把长文本收口到 limit 以内，不留半截词。"""
    text = _text(value)
    if len(text) <= limit:
        return text.strip(_TRIM_CHARS) or text
    cut = text[:limit]
    if text[limit] in _TOKEN_CHARS and cut[-1] in _TOKEN_CHARS:
        while cut and cut[-1] in _TOKEN_CHARS:
            cut = cut[:-1]
    cut = _cut_before_unclosed_bracket(cut)
    boundary = max(
        (cut.rfind(character) for character in _SENTENCE_BOUNDARIES), default=-1
    )
    if boundary >= limit // 3:
        cut = cut[:boundary]
    return cut.strip(_TRIM_CHARS) or text[:limit].strip(_TRIM_CHARS) or text[:limit]


def _segments(text: str) -> list[str]:
    segments: list[str] = []
    current: list[str] = []
    for character in text:
        if character in _SENTENCE_BOUNDARIES:
            segments.append("".join(current))
            current = []
        else:
            current.append(character)
    segments.append("".join(current))
    return [
        stripped for stripped in (segment.strip(_TRIM_CHARS) for segment in segments)
        if stripped
    ]


def _is_redundant_lead(lead: str, topic: str) -> bool:
    """引导片段与主题重复时判 True —— 否则标题会把同一句话说两遍。"""
    left = _compact(lead)
    right = _compact(topic)
    if not left:
        return True
    if not right:
        return False
    if left in right or right in left:
        return True
    head = left[:8]
    return len(head) >= 6 and head in right


def _trailing_lead(text: str, topic: str) -> str:
    """整条线索被当作主题时，从尾部挑一个与主题不重复的断句当引导片段。"""
    for segment in reversed(_segments(text)):
        if len(segment) >= 6 and not _is_redundant_lead(segment, topic):
            return _condense(segment, TOPIC_LEAD_LIMIT)
    return ""


def _document_name(summary: Mapping[str, Any]) -> str:
    document = summary.get("document")
    if isinstance(document, Mapping):
        return (
            _text(document.get("filename"))
            or _text(document.get("name"))
            or _text(document.get("theme"))
        )
    return _text(document) or _text(summary.get("filename"))


def _reference_document_summary(task_brief: Any) -> Mapping[str, Any] | None:
    if not isinstance(task_brief, Mapping):
        return None
    fallback: Mapping[str, Any] | None = None
    for key in ("reference_document_summary", "reference_document"):
        summary = task_brief.get(key)
        if not isinstance(summary, Mapping):
            continue
        fallback = fallback or summary
        if (
            _document_name(summary)
            or summary.get("available_fact_leads")
            or summary.get("key_issues")
            or _text(summary.get("theme"))
        ):
            return summary
    return fallback


def has_reference_document(task_brief: Any) -> bool:
    summary = _reference_document_summary(task_brief)
    return isinstance(summary, Mapping) and bool(_document_name(summary))


def has_topic_candidates(topic_brief: Any) -> bool:
    if not isinstance(topic_brief, Mapping):
        return False
    for key in (
        "topic_candidates",
        "long_form_candidates",
        "long_form_topic_candidates",
        "longform_topic_candidates",
        "longform_candidates",
        "long_article_candidates",
        "micro_headline_candidates",
        "micro_post_topic_candidates",
        "microheadline_topic_candidates",
        "microheadline_candidates",
        "microblog_candidates",
    ):
        candidates = topic_brief.get(key)
        if isinstance(candidates, list) and any(
            isinstance(candidate, Mapping) and _text(candidate.get("id"))
            for candidate in candidates
        ):
            return True
    return False


def _topic_seeds(summary: Mapping[str, Any]) -> list[dict[str, Any]]:
    seeds: list[dict[str, Any]] = []
    seen_topics: set[str] = set()

    def append_seed(
        *,
        topic: Any,
        lead: Any,
        sources: Any,
        source_topic: Any = None,
        audience: Any = None,
    ) -> None:
        topic_text = _text(topic)
        if not topic_text or topic_text in seen_topics:
            return
        seen_topics.add(topic_text)
        seeds.append(
            {
                "topic": topic_text,
                "source_topic": _text(source_topic) or topic_text,
                "lead": _text(lead) or DEFAULT_TOPIC_LEAD,
                "sources": _texts(sources),
                "audience": _text(audience),
            }
        )

    fact_leads = summary.get("available_fact_leads")
    if isinstance(fact_leads, list):
        for item in fact_leads:
            if not isinstance(item, Mapping):
                continue
            topic = _text(item.get("topic"))
            if not topic:
                continue
            lead = (
                _first_text(item.get("leads"))
                or _first_text(item.get("summary"))
                or _first_text(item.get("lead"))
            )
            raw_sources = item.get("sources")
            if not raw_sources:
                raw_sources = item.get("source_refs", [])
            audience = (
                _first_text(item.get("potential_audiences"))
                or _first_text(item.get("target_audiences"))
                or _text(item.get("target_audience"))
                or _text(item.get("audience"))
            )
            append_seed(
                topic=_condense(topic, TOPIC_TEXT_LIMIT),
                source_topic=topic,
                lead=lead,
                sources=raw_sources,
                audience=audience,
            )

    issues = summary.get("key_issues")
    if isinstance(issues, list):
        for issue in issues:
            issue_text = _text(issue)
            if issue_text:
                issue_topic = _condense(issue_text, TOPIC_TEXT_LIMIT)
                append_seed(
                    topic=issue_topic,
                    source_topic=issue_text,
                    lead=_trailing_lead(issue_text, issue_topic),
                    sources=[],
                )

    if not seeds:
        theme = _text(summary.get("theme"))
        if theme:
            theme_topic = _condense(theme, TOPIC_TEXT_LIMIT)
            append_seed(
                topic=theme_topic,
                source_topic=theme,
                lead=_trailing_lead(theme, theme_topic),
                sources=[],
            )
    if not seeds:
        return []

    # 文档线索不足十二条时，从已有线索派生不同角度；保留原始主题用于来源追溯。
    original = list(seeds)
    derived_index = 0
    while len(seeds) < TOTAL_TOPIC_SEEDS:
        base = original[derived_index % len(original)]
        angles = tuple(load_profile().get("topic_angles") or DERIVED_TOPIC_ANGLES)
        suffix = angles[derived_index % len(angles)]
        append_seed(
            topic=f"{base['topic']}·{suffix}",
            source_topic=base["source_topic"],
            lead=f"{base['lead']}{DERIVED_LEAD_MARKER}{suffix}",
            sources=base["sources"],
            audience=base.get("audience"),
        )
        derived_index += 1
    return seeds[:TOTAL_TOPIC_SEEDS]


def _audience_match_tokens(value: str) -> set[str]:
    compact = "".join(character.casefold() for character in value if character.isalnum())
    return {compact[index : index + 2] for index in range(max(0, len(compact) - 1))}


def _audience_for_seed(
    seed: Mapping[str, Any], audiences: Sequence[str], *, index: int
) -> str:
    explicit = _text(seed.get("audience"))
    if explicit:
        return explicit
    if not audiences:
        return "目标读者"
    topic_tokens = _audience_match_tokens(
        _text(seed.get("source_topic")) or _text(seed.get("topic"))
    )
    scores = [len(topic_tokens & _audience_match_tokens(audience)) for audience in audiences]
    best_score = max(scores, default=0)
    if best_score > 0:
        return audiences[scores.index(best_score)]
    return audiences[index % len(audiences)]


def _candidate(
    seed: Mapping[str, Any],
    *,
    index: int,
    group: str,
    audience: str,
) -> dict[str, Any]:
    topic = _text(seed.get("topic"))
    lead = _condense(seed.get("lead"), TOPIC_LEAD_LIMIT)
    if _is_redundant_lead(lead, topic):
        lead = DEFAULT_TOPIC_LEAD
    # 派生候选的角度已经写进主题里，标题不再重复一遍（角度描述里保留）。
    title_lead = lead
    base_lead, marker, suffix_lead = lead.partition(DERIVED_LEAD_MARKER)
    if marker and _compact(suffix_lead) and _compact(suffix_lead) in _compact(topic):
        title_lead = base_lead or lead
    if group == "long_form":
        content_role, title_template, angle_template = LONG_FORM_CONTENT_PLANS[
            (index - 1) % len(LONG_FORM_CONTENT_PLANS)
        ]
        title = title_template.format(topic=topic, lead=title_lead)
        angle = angle_template.format(topic=topic, lead=lead)
        reader_value = f"帮助{audience}从{content_role}角度形成可核验的长文框架。"
        candidate_id = f"L{index}"
    else:
        content_role, title_template, angle_template = MICRO_HEADLINE_CONTENT_PLANS[
            (index - 1) % len(MICRO_HEADLINE_CONTENT_PLANS)
        ]
        title = title_template.format(topic=topic, lead=title_lead)
        angle = angle_template.format(topic=topic, lead=lead)
        reader_value = f"给{audience}一个围绕{content_role}、可以马上执行的提醒。"
        candidate_id = f"M{index}"
    return {
        "id": candidate_id,
        "title": title,
        "topic": topic,
        "research_direction": title,
        "entry_angle": angle,
        "content_role": content_role,
        "reader_value": reader_value,
        "fact_boundary": "仅依据上传文档形成候选线索，所有政策结论仍需事实核查和人工确认。",
        "source_topics": [_text(seed.get("source_topic")) or topic],
        "source_refs": list(seed.get("sources", [])),
        "candidate_source": "reference_document_summary",
        "needs_fact_check": True,
    }


def ensure_document_topic_outputs(
    artifacts: Any,
    task_brief: Any,
) -> dict[str, Any]:
    """模型没有给出候选时，使用已解析的上传文档摘要兜底生成可审核选题。"""
    if not isinstance(artifacts, dict) or not isinstance(task_brief, Mapping):
        return artifacts
    wrapped = isinstance(artifacts.get("artifacts"), dict)
    output_artifacts = artifacts["artifacts"] if wrapped else artifacts
    topic_brief = output_artifacts.get("topic_brief")
    summary = _reference_document_summary(task_brief)
    if has_topic_candidates(topic_brief) or not isinstance(summary, Mapping):
        return artifacts
    document = _document_name(summary)
    if not document:
        return artifacts
    seeds = _topic_seeds(summary)
    if not seeds:
        return artifacts

    audiences = _texts(summary.get("potential_audiences")) or _texts(
        summary.get("target_readers")
    )
    long_form_seeds = seeds[:TOPIC_GROUP_SIZE]
    micro_headline_seeds = seeds[TOPIC_GROUP_SIZE:TOTAL_TOPIC_SEEDS]
    result = deepcopy(artifacts)
    output_artifacts = result["artifacts"] if wrapped else result
    normalized_brief = deepcopy(topic_brief) if isinstance(topic_brief, dict) else {}
    normalized_brief["model_status"] = normalized_brief.get("status") or "unknown"
    for field in (
        "request_interpretation",
        "missing_information",
        "recommended_topic_split",
    ):
        normalized_brief.pop(field, None)
    normalized_brief["status"] = "ready"
    normalized_brief["generation_mode"] = "document_summary_fallback"
    normalized_brief["generation_notice"] = (
        "模型未能从简短任务说明确定专题，系统已依据上传 MD 的已解析摘要生成候选；"
        "系统会自动选择默认选题，并在最终总审前保留事实核查与风险边界。"
    )
    normalized_brief["long_form_candidates"] = [
        _candidate(
            seed,
            index=index,
            group="long_form",
            audience=_audience_for_seed(seed, audiences, index=index - 1),
        )
        for index, seed in enumerate(long_form_seeds, start=1)
    ]
    normalized_brief["micro_headline_candidates"] = [
        _candidate(
            seed,
            index=index,
            group="micro_headline",
            audience=_audience_for_seed(
                seed,
                audiences,
                index=TOPIC_GROUP_SIZE + index - 1,
            ),
        )
        for index, seed in enumerate(micro_headline_seeds, start=1)
    ]
    normalized_brief["next_route"] = "候选已生成，系统将自动选择默认选题并继续事实核查。"
    output_artifacts["topic_brief"] = normalized_brief

    existing_sources = output_artifacts.get("source_candidates")
    if not isinstance(existing_sources, list) or not existing_sources:
        source_candidates: list[dict[str, Any]] = []
        seen: set[str] = set()
        for seed in seeds:
            for source in seed.get("sources", []):
                if source in seen:
                    continue
                seen.add(source)
                source_candidates.append(
                    {
                        "source_ref": source,
                        "source_status": "document_lead_only",
                        "verification_required": True,
                        "document": document,
                    }
                )
        output_artifacts["source_candidates"] = source_candidates
    return result


__all__ = [
    "ensure_document_topic_outputs",
    "has_reference_document",
    "has_topic_candidates",
]
