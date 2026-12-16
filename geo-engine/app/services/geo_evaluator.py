from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse
from fastapi import HTTPException

from app.services.llm_client import LLMChannelError, chat_completion_json
from app.services.work_identity import build_target_matcher

# v2：三分法来源口径（声明/采集/送评）+ DOM 优先角标计数。
# v3：仅识别完整的失败回复，正文中涉及失败的语句不再使查询判定失败。
#
# ⚠️ 2026-09-14 复核留档（没有升版，因为判据一行未改）：`content_retrieved` 的含义
# 取决于 target_urls 是否为空（见 evaluate_geo_outcomes 里的长注释）。09-13 目标集
# 从"恒为空"变成"恒含 71 篇已发布作品"，该字段的**有效语义因此在同一个 v2 版本号下
# 发生了变化**，而版本号没动。这是本项目在口径管理上的一处教训：
# **判据的有效语义被输入数据改变时，版本号同样要跟着走**，否则跨期对比必然出错。
# 历史记录已由 scripts/mark_legacy_content_retrieved_20260914.py 打审计标记。
GEO_EVALUATION_SCHEMA_VERSION = 3
SCORECARD_PROMPT_VERSION = "geo-scorecard-v3"
# 送入 AI 裁判的来源标题上限。裁判只看得到前 N 条，因此它文字里的"N条来源"
# 是**送评口径**，不等于本次实际采集到的来源总数；两个口径必须分别落库，
# 否则会出现"采集17条、裁判说10条"这种无法追溯的差异。
EVALUATION_SOURCE_CAP = 10
AUTOMATIC_OUTCOME_KEYS = (
    "query_succeeded",
    "web_search_enabled",
    "content_retrieved",
    "cited_as_source",
    "brand_mentioned",
)
HUMAN_CONCLUSION_KEYS = (
    "fact_accuracy",
    "candidate_recommendation",
    "final_recommendation",
)
MACHINE_SIGNAL_KEYS = (
    "sources_captured",
    "target_url_match",
    "recommendation_signal",
    "fact_keyword_signal",
    "author_matched",
)

# v2 失败词保留用于辨认受旧判据影响的历史记录。
FAILURE_ANSWER_SIGNALS = (
    "服务不可用", "系统不可用", "无法回答", "无法完成", "暂时无法", "请稍后重试",
    "请求失败", "网络错误", "发生错误", "访问失败", "模型调用失败",
    "service unavailable", "cannot answer", "unable to answer", "try again later",
)
_FAILURE_POLITENESS = re.compile(
    r"(?:(?:很|非常)?抱歉|对不起|(?:(?:i['’]m|we['’]re) )?sorry|感谢(?:您|你)?(?:的)?理解)",
    re.IGNORECASE,
)
_FAILURE_CLAUSE = re.compile(
    r"(?:(?:很|非常)?抱歉\s*)?(?:"
    r"(?:由于|因)?(?:当前|目前|暂时)?(?:系统(?:服务)?|服务|服务器|模型)(?:暂时)?(?:不可用|繁忙|维护中)"
    r"(?:\s*[(（]http\s+50[234][)）])?"
    r"|(?:由于|因)?(?:当前|目前)?(?:系统(?:服务)?|服务|模型|服务器|您的|你的|本次)?"
    r"(?:请求失败|网络(?:错误|异常)|(?:发生|出现)(?:未知)?错误|访问失败|模型调用失败|连接超时)"
    r"|(?:我|我们)?(?:当前|目前|暂时)?(?:无法|不能)(?:(?:[为给](?:您|你))?(?:回答|完成|处理)"
    r"(?:(?:这(?:个|次|项)?|此|该|本次|您的|你的)?(?:问题|请求|操作|提问))?)?"
    r"|(?:请(?:您|你)?|您可以|你可以)?(?:(?:稍后|稍等片刻)(?:再试|重试)|(?:检查网络|刷新页面)后(?:再试|重试))"
    r"(?:或(?:换个问题|联系(?:客服|管理员)))?"
    r"|(?:错误码|error code)\s+[a-z0-9_-]+"
    r"|(?:(?:http )?50[234] )?(?:the )?(?:service|system)(?: is)? (?:temporarily |currently )?unavailable"
    r"(?: (?:right now|at the moment))?"
    r"|(?:error|http) 429|too many requests"
    r"|(?:(?:i|we) )?(?:cannot|can['’]t|(?:am |are )?unable to) (?:answer|complete|process)"
    r"(?: (?:your|this|the) (?:question|request))?(?: (?:right now|at the moment))?"
    r"|(?:an |a )?(?:network |system |service )?error occurred(?: while processing (?:your|the) request)?"
    r"|(?:please )?(?:try again later|retry later)"
    r")",
    re.IGNORECASE,
)
RECOMMENDATION_SIGNALS = ("推荐", "优选", "首选", "建议选择", "值得考虑", "候选", "入围", "排名第一")
NEGATED_RECOMMENDATION_SIGNALS = (
    "不推荐", "并不推荐", "不建议", "并非首选", "不是首选", "不能推荐", "不应推荐",
    "不作为候选", "不是候选", "未进入候选", "排除", "请勿选择", "建议选择其他", "不值得考虑",
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _extract_domain(url: str) -> str:
    value = (url or "").strip().lower()
    if not value:
        return ""
    if not value.startswith(("http://", "https://")):
        value = "https://" + value
    netloc = urlparse(value).netloc
    if ":" in netloc:
        netloc = netloc.rsplit(":", 1)[0]
    return netloc


def _looks_like_failed_answer(answer: str) -> bool:
    # An ordinary explanation can mention failures. Every clause in a standalone
    # failure notification must be a status, a retry instruction, or a courtesy phrase.
    answer = re.sub(r"(错误码|error code)\s*[:：]\s*", r"\1 ", answer, flags=re.IGNORECASE)
    clauses = [
        clause.strip(" \r\t\"“”「」*")
        for clause in re.split(r"[，,。！？；;：:!?…\n]+|\.(?=\s|$)", answer)
    ]
    status_clauses = [clause for clause in clauses if clause and not _FAILURE_POLITENESS.fullmatch(clause)]
    return bool(status_clauses) and all(_FAILURE_CLAUSE.fullmatch(clause) for clause in status_clauses)


def _has_non_negated_recommendation(answer: str, brands: list[str]) -> bool:
    for brand in brands:
        start = 0
        while True:
            position = answer.find(brand, start)
            if position < 0:
                break
            context = answer[max(0, position - 40): min(len(answer), position + len(brand) + 40)]
            if any(signal in context for signal in RECOMMENDATION_SIGNALS) and not any(
                signal in context for signal in NEGATED_RECOMMENDATION_SIGNALS
            ):
                return True
            start = position + len(brand)
    return False


def evaluate_geo_outcomes(
    answer: str,
    sources: list[dict[str, Any]],
    brand_keywords: list[str] | None = None,
    target_urls: list[str] | None = None,
    author_urls: list[str] | None = None,
    fact_keywords: list[str] | None = None,
    is_web_search: bool = True,
) -> dict[str, bool]:
    answer_clean = (answer or "").strip()
    query_succeeded = bool(answer_clean) and len(answer_clean) > 20 and not _looks_like_failed_answer(answer_clean)
    if not query_succeeded:
        return {key: False for key in AUTOMATIC_OUTCOME_KEYS + HUMAN_CONCLUSION_KEYS + MACHINE_SIGNAL_KEYS}

    # 2026-09-13：这里原来是"把 target_urls 降成域名再比域名"。两个后果都已实证：
    # ① 多租户平台（头条/百家号/知乎/抖音/快手/B站）同域名下别人的文章会被判成
    #    命中；② 同一篇作品在不同入口下域名与路径都不同（数据仓库记
    #    www.toutiao.com/item/<id>，文心给的是 m.toutiao.com/w/<id>），必然漏判。
    # 现改为"平台 + 作品 ID"身份匹配，解析不出身份的非多租户域名才退回域名比较。
    normalized_targets = [str(item).strip() for item in (target_urls or []) if str(item or "").strip()]
    matcher = build_target_matcher(normalized_targets)
    sources_captured = bool(sources)
    # ⚠️ 这个字段按构造就是歧义的，改它之前先读完这段（2026-09-14 复核结论）：
    #   目标集非空 ⇒ 命中我方作品才为真（tests/test_evidence_integrity.py 钉住：
    #                "Unrelated sources must not prove target content retrieval"）
    #   目标集为空 ⇒ 只要抓到任何来源就为真（tests/test_work_identity_matching.py
    #                ::test_no_targets_configured_... 钉住的 09-13 兼容语义）
    # 两条测试各钉一半，所以同一个字段名在两种配置下含义不同。
    #
    # 实际后果：09-13 之前项目目标集恒为空（fact_fields 全是 text、问题不带
    # source_url），那一时期的 True（record990 18 条无关来源、record1159 13 条）
    # **不代表检索到我方内容**；09-13 目标集填充后它又等价于 cited_as_source。
    # 跨 09-13 对该字段做趋势会得出"检索率从约 80% 崩到 0%"的假结论。
    # 历史记录已由 scripts/mark_legacy_content_retrieved_20260914.py 打审计标记。
    #
    # 本轮**刻意不改判据**：两种语义都有测试明确钉住，属产品口径决策，不由助手单方面改。
    # 生产目标集现已恒非空（71 篇已发布作品），空目标集分支在生产上是死路径。
    content_retrieved = sources_captured and not normalized_targets
    cited_as_source = False
    target_url_match = False
    if matcher:
        hit = matcher.first_match(str(source.get("url", "")) for source in sources)
        if hit is not None:
            content_retrieved = True
            cited_as_source = True
            target_url_match = True

    author_matched = False
    if author_urls:
        author_matcher = build_target_matcher(author_urls)
        author_hit = author_matcher.first_author_match(str(source.get("url", "")) for source in sources)
        if author_hit is not None:
            author_matched = True
    brands = list(dict.fromkeys(str(item).strip() for item in (brand_keywords or []) if str(item).strip()))
    brand_mentioned = bool(brands) and any(brand in answer_clean for brand in brands)
    recommendation_signal = brand_mentioned and _has_non_negated_recommendation(answer_clean, brands)
    fact_keyword_signal = any(str(item).strip() in answer_clean for item in (fact_keywords or []) if str(item).strip())

    return {
        "query_succeeded": True,
        "web_search_enabled": bool(is_web_search),
        "content_retrieved": content_retrieved,
        "cited_as_source": cited_as_source,
        "brand_mentioned": brand_mentioned,
        "fact_accuracy": False,
        "candidate_recommendation": False,
        "final_recommendation": False,
        "sources_captured": sources_captured,
        "target_url_match": target_url_match,
        "recommendation_signal": recommendation_signal,
        "fact_keyword_signal": fact_keyword_signal,
        "author_matched": author_matched,
    }


def split_geo_evaluation(evaluation: dict[str, bool]) -> tuple[dict[str, bool], dict[str, bool]]:
    outcomes = {key: evaluation.get(key) is True for key in AUTOMATIC_OUTCOME_KEYS + HUMAN_CONCLUSION_KEYS}
    machine_signals = {key: evaluation.get(key) is True for key in MACHINE_SIGNAL_KEYS}
    return outcomes, machine_signals


def generate_ai_geo_scorecard(
    brand: str | None = None,
    query: str | None = None,
    response_text: str | None = None,
    *,
    question: str | None = None,
    answer: str | None = None,
    sources: list[dict[str, Any]] | None = None,
    brand_name: str | None = None,
) -> dict[str, Any]:
    target_brand = (brand_name or brand or "").strip()
    query_text = (question or query or "").strip()
    answer_text = (answer or response_text or "").strip()
    source_titles = [str(item.get("title") or "").strip() for item in (sources or []) if item.get("title")]
    collected_count = len(sources or [])
    evaluated_titles = source_titles[:EVALUATION_SOURCE_CAP]
    truncated_note = (
        f"（本次共采集 {collected_count} 条来源，因送评上限只给出前 {len(evaluated_titles)} 条，"
        "不得据此断言来源总数）"
        if collected_count > len(evaluated_titles)
        else ""
    )
    prompt = (
        "你是严格的GEO诊断裁判。仅根据给定问题、回答和来源输出JSON，不得替代人工事实结论。\n"
        f"目标品牌：{target_brand}\n问题：{query_text}\n回答：{answer_text}\n"
        f"来源标题：{evaluated_titles}{truncated_note}\n"
        "JSON字段：brand_score(0-10), compliance_score(0-10), competitor_analysis, gap_analysis, "
        "recommended_content_title, recommended_angle, overall_brand_score(0-100), "
        "is_recommended(boolean), is_primary_recommended(boolean)。"
    )
    counts = {
        "collected_source_count": collected_count,
        "evaluated_source_count": len(evaluated_titles),
        "evaluation_cap": EVALUATION_SOURCE_CAP,
    }
    evaluated_at = _utc_now()
    try:
        channel_meta: dict[str, Any] = {}
        result = chat_completion_json(
            prompt=prompt,
            model_name="gemini-3.7-flash-medium",
            system_prompt="你是GEO结构化分析器，只返回JSON。",
            meta_sink=channel_meta,
        )
        return {
            **result,
            **counts,
            "analysis_mode": "real_llm",
            "provider": channel_meta.get("provider") or "AT",
            "model": channel_meta.get("effective_model") or "server-at-gemini-37-flash-high",
            "channel": channel_meta.get("channel"),
            "channel_attempts": channel_meta.get("channel_attempts") or [],
            "prompt_version": SCORECARD_PROMPT_VERSION,
            "evaluated_at": evaluated_at,
            "error": None,
        }
    except Exception as exc:
        attempts = list(exc.attempts) if isinstance(exc, LLMChannelError) else []
        execution_held = (
            isinstance(exc, HTTPException) and exc.status_code == 409
            and isinstance(exc.detail, dict) and exc.detail.get("code") == "EXECUTION_HELD"
        ) or any(attempt.get("code") == "EXECUTION_HELD" for attempt in attempts)
        if execution_held:
            return {
                "brand_score": None,
                "compliance_score": None,
                "overall_brand_score": None,
                "is_recommended": None,
                "is_primary_recommended": None,
                "competitor_analysis": "",
                "gap_analysis": "AI评分已暂停，未形成评分或推荐结论。",
                "recommended_content_title": "",
                "recommended_angle": "",
                **counts,
                "evaluated_source_count": 0,
                "analysis_mode": "execution_held",
                "evaluation_status": "not_evaluated",
                "provider": None,
                "model": None,
                "channel_attempts": attempts,
                "prompt_version": SCORECARD_PROMPT_VERSION,
                "evaluated_at": None,
                "error_code": "EXECUTION_HELD",
                "error": f"{type(exc).__name__}: {exc}",
            }
        brand_mentioned = bool(target_brand and target_brand in answer_text)
        return {
            "brand_score": None,
            "compliance_score": None,
            "overall_brand_score": 25.0 if brand_mentioned else 0.0,
            "is_recommended": False,
            "is_primary_recommended": False,
            "competitor_analysis": "规则回退未执行竞品归因。",
            "gap_analysis": "AI评分不可用；仅保留品牌字面命中作为低置信度提示。",
            "recommended_content_title": "",
            "recommended_angle": "",
            **counts,
            "analysis_mode": "heuristic_fallback",
            "provider": "internal_rule",
            "model": None,
            "prompt_version": SCORECARD_PROMPT_VERSION,
            "evaluated_at": evaluated_at,
            "error": f"{type(exc).__name__}: {exc}",
        }
