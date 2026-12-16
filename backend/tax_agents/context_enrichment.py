"""创作流程上下文增强服务 — 在阶段执行前注入知识库和数据系统的参考资料。

设计原则：
1. 直接调用本地函数（不走 HTTP 自调自），零网络开销
2. 所有检索失败静默降级（返回空），不阻断创作流程
3. 结果裁剪控制 prompt 膨胀（KB ≤ 5 条 x 800 字，爆款 ≤ 10 条摘要）
4. 返回标准 dict，由 orchestrator 直接注入到 inputs 中
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

# ── 共享路径配置（只读检索不触发知识库目录初始化） ──────────

from .data_paths import (
    DAILY_DIR as _DAILY_DIR,
    resolve_chroma_dir,
    resolve_docs_dir,
)

_TZ = timezone(timedelta(hours=8))

# 标题特征证据的回溯窗口。窗口内每个平台×形态×特征两侧各需 ≥5 篇才会出证据。
_TITLE_EVIDENCE_DAYS = 90

# ── 对外身份唯一数据源 ──────────────────────────────────────
# 身份表述（品牌名、从业年限、资质、服务范围）必须来自配置文件，
# 不得由模型自行发明：历史上同一个人的文案出现过「10 年」与「15 年」
# 两个版本，根因就是缺少单一数据源。读取实现收在 author_identity，
# 评论作者识别（analytics / operations）读的是同一份配置、同一个函数。
from .author_identity import AUTHOR_PROFILE_PATH as _AUTHOR_PROFILE_PATH  # noqa: F401
from .author_identity import load_author_profile
from .data_paths import normalize_profile_id
from .author_identity import load_author_voice

from pathlib import Path


def _task_profile_id(task: dict | None) -> str:
    """Use the task's explicit profile; an absent profile always means general."""
    value = task.get("profile_id") if isinstance(task, dict) else None
    if not isinstance(value, str) or not value.strip():
        value = "general"
    try:
        return normalize_profile_id(value)
    except ValueError:
        logger.warning("context_enrichment: invalid profile_id; using general")
        return "general"


def _author_identity_block(profile_id: str | None = None) -> dict[str, Any]:
    """把身份档案整理成注入给模型的约束块。支持 profile_id 驱动；无配置或缺失时返回空字典。"""
    profile = load_author_profile(profile_id=profile_id)
    if not profile:
        return {}

    disclosable = bool(profile.get("legal_entity_disclosable"))
    return {
        "source": "author_profile",
        "description": (
            "作者对外身份的唯一数据源。涉及自我介绍、署名、从业年限、资质、"
            "服务范围或联系方式时，只能逐字使用本块提供的表述；本块没有给出的"
            "身份信息一律不得出现，也不得改写或估算。"
        ),
        "brand_name": profile.get("brand_name"),
        "brand_aliases": profile.get("brand_aliases", []),
        "topic_domain": profile.get("topic_domain") or profile.get("display_name"),
        "entity_anchor_template": profile.get("entity_anchor_template"),
        "job_title": profile.get("job_title"),
        "years_experience_statement": profile.get("years_experience_statement"),
        "service_scope": profile.get("service_scope", []),
        "service_target": profile.get("service_target"),
        "personal_credentials": profile.get("personal_credentials", []),
        "credential_note": profile.get("credential_note"),
        "legal_entity_disclosable": disclosable,
        "legal_entity_name": profile.get("legal_entity_name") if disclosable else None,
        "forbidden_self_claims": profile.get("forbidden_self_claims", []),
        "allowed_self_statements": profile.get("allowed_self_statements", []),
        "disclaimer": profile.get("disclaimer"),
        "hard_rules": [
            "禁止声称或暗示作者本人持有任何未经核准的执业资质；personal_credentials 为空即表示无个人资质。",
            "forbidden_self_claims 中的词，一个都不得出现在指向作者本人的表述里。",
            "legal_entity_disclosable 为 false 时，不得出现未公开的机构名称、执业证、团队资质及机构化人称（我们公司/我们团队/本所）。",
            "从业年限只能使用 years_experience_statement 的原文，不得改写、取整或估算。",
            "身份信息缺失时如实省略，不得用通用说法填补。",
            "entity_anchor_template 是实体锚点的推荐句式：把 {primary_keyword} 换成"
            "approved_topic 的主关键词、{brand_name} 换成品牌名，整句写进正文的某个"
            "自然段，即可满足「品牌串与主关键词同自然段共现」的硬校验；句式可微调"
            "措辞，但两个占位符对应的原文必须逐字保留且仍在同一自然段内。",
        ],
    }


def _author_voice_block(profile_id: str | None = None) -> dict[str, Any]:
    """把表达层整理成注入给模型的写法偏好块；不含任何身份信息。"""
    voice = load_author_voice(profile_id=profile_id)
    if not voice:
        return {}
    return {
        "source": "author_voice",
        "description": (
            "账号级写法偏好：主读者、口吻、人设话术。只约束怎么说，不提供也不改变"
            "任何身份、资质、年限表述；身份信息只能来自 _enrichment_author_identity。"
        ),
        **{key: value for key, value in voice.items() if not key.startswith("_")},
    }


# ═══════════════════════════════════════════════════════════
# 公共 API — 由 Orchestrator._collect_inputs() 调用
# ═══════════════════════════════════════════════════════════

def enrich_for_stage(
    stage_id: str,
    inputs: dict[str, Any],
    task: dict[str, Any],
    *,
    recent_growth_provider=None,
) -> dict[str, Any]:
    """根据阶段 ID 决定需要什么外部数据，返回额外 inputs dict。

    返回值直接合并到 orchestrator 传给 executor 的 inputs 中。
    key 使用 ``_enrichment_`` 前缀，避免与 stage.requires 中的 artifact 冲突。
    """
    extra: dict[str, Any] = {}

    try:
        if stage_id == "topic_research":
            extra = _enrich_topic_research(inputs, task, recent_growth_provider=recent_growth_provider)
        elif stage_id == "fact_check":
            extra = _enrich_fact_check(inputs, task)
        elif stage_id == "draft":
            extra = _enrich_draft(inputs, task)
        elif stage_id == "platform_adaptation":
            extra = _enrich_platform_adaptation(inputs, task)
        elif stage_id == "data_review":
            extra = _enrich_data_review(inputs, task)
    except Exception:
        logger.exception("context_enrichment: stage=%s 增强失败，静默降级", stage_id)

    # 身份约束对写稿与平台适配都必须生效，且不能因为检索失败而丢失
    if stage_id in {"draft", "platform_adaptation"}:
        pid = _task_profile_id(task)
        identity = _author_identity_block(profile_id=pid)
        if identity:
            extra["_enrichment_author_identity"] = identity
        voice = _author_voice_block(profile_id=pid)
        if voice:
            extra["_enrichment_author_voice"] = voice

    if extra:
        logger.info(
            "context_enrichment: stage=%s 注入 %d 个额外 inputs: %s",
            stage_id, len(extra), list(extra.keys()),
        )
    return extra

# ═══════════════════════════════════════════════════════════
# 各阶段的增强逻辑
# ═══════════════════════════════════════════════════════════

def _enrich_topic_research(inputs: dict, task: dict, *, recent_growth_provider=None) -> dict:
    """选题研究阶段：注入知识库检索结果 + 自有高表现内容。"""
    extra: dict[str, Any] = {}

    # 1. 从 task_brief 中提取用户请求作为检索 query
    query = _extract_query_from_brief(inputs)
    if query:
        profile_id = _task_profile_id(task)
        kb_results = _kb_retrieve(query, limit=5, profile_id=profile_id)
        if kb_results:
            extra["_enrichment_kb_reference"] = {
                "source": "knowledge_base",
                "description": "知识库中与用户请求相关的资料，供选题参考",
                "query": query,
                "results": kb_results,
            }

    profile_id = _task_profile_id(task)
    trending = (
        recent_growth_provider(days=30, limit=10, tax_only=False, profile_id=profile_id)
        if recent_growth_provider is not None
        else _trending_topics(days=30, limit=10, profile_id=profile_id)
    )
    if trending:
        extra["_enrichment_trending_topics"] = {
            "source": "data_system",
            "description": "自有账号近期高阅读量内容，供风格和角度参考",
            "results": trending,
        }
    if query:
        from tax_agents.topic_novelty import novelty_matches

        history = [
            str(item.get("title") or item.get("topic") or "")
            for item in (trending or [])
            if isinstance(item, dict)
        ]
        matches = novelty_matches(query, history)
        extra["_enrichment_topic_novelty"] = {
            "source": "topic_novelty",
            "description": "同画像历史选题相似命中（仅提示，不自动否决）",
            "matches": matches,
        }

    return extra

def _enrich_fact_check(inputs: dict, task: dict) -> dict:
    """Inject profile-scoped knowledge and user-selected source material for review.

    Original links are fetched only when the active profile explicitly configures
    authority domains. Missing configuration leaves source cards available as
    references but does not trigger external retrieval.
    """
    extra: dict[str, Any] = {}
    pid = _task_profile_id(task)
    topic_source_context = _fact_card_context(inputs)
    extra["_enrichment_topic_source_cards"] = topic_source_context

    # 从 approved_topic 中提取标题和关键断言作为检索 query
    query = _extract_query_from_topic(inputs)
    kb_results = _kb_retrieve(query, limit=5, profile_id=pid) if query else []
    if kb_results:
        extra["_enrichment_kb_fact_reference"] = {
            "source": "knowledge_base",
            "description": "知识库中与选题相关的材料，供事实核查交叉验证",
            "query": query,
            "results": kb_results,
        }

    try:
        documents = _official_clauses(
            kb_results=kb_results, inputs=inputs, query=query,
            topic_source_context=topic_source_context, profile_id=pid,
        )
    except Exception:
        # A source-read failure only drops this enrichment; keep knowledge results.
        logger.exception("context_enrichment: source retrieval failed; degrading only this section")
        documents = []
    if documents:
        extra["_enrichment_official_clauses"] = {
            "source": "configured_source_library",
            "description": (
                "按来源解析的原文片段，仅作为核查材料。来源内容不能自动证明其权威性、"
                "适用范围或当前有效性；需要引用时保留原文和来源信息，不得补造缺失内容。"
            ),
            "documents": documents,
        }

    return extra


# 无选题关联旧路径的阶段上限；已选路径按每槽分配同样额度，最多两个槽。
_MAX_OFFICIAL_DOCUMENTS = 3


def _fetch_configured_source(url: str, custom_hosts: tuple[str, ...] | list[str]) -> dict | None:
    """Fetch one allowlisted source without following redirects outside its host."""
    from .policy_documents import (
        _FETCH_TIMEOUT_SECONDS,
        _MAX_BYTES,
        _USER_AGENT,
        is_official_url,
        parse_policy_document,
    )

    if not is_official_url(url, custom_hosts=custom_hosts):
        return None
    try:
        import httpx

        response = httpx.get(
            url,
            timeout=_FETCH_TIMEOUT_SECONDS,
            follow_redirects=False,
            headers={"User-Agent": _USER_AGENT},
        )
        if response.status_code != 200 or len(response.content) > _MAX_BYTES:
            return None
        document = parse_policy_document(response.text, url=url)
        if not (document.get("clauses") or document.get("full_text")):
            return None
        document["fetched_at"] = datetime.now(timezone.utc).isoformat()
        return document
    except Exception as exc:
        logger.warning("context_enrichment: configured source read failed (%s)", exc)
        return None


def _source_candidate_items(inputs: dict | None) -> list:
    """Accept the raw historical list and the runtime artifact wrapper."""
    candidates = (inputs or {}).get("source_candidates")
    if isinstance(candidates, dict):
        candidates = candidates.get("content")
    return candidates if isinstance(candidates, list) else []


def _fact_card_context(inputs: dict | None) -> dict:
    from .topic_source_cards import build_fact_topic_source_context
    inputs = inputs or {}
    approved = inputs.get("approved_topic")
    if isinstance(approved, dict):
        approved = approved.get("content", approved)
    # Rebuild from upstream artifacts, not model-provided enrichment fields.
    return build_fact_topic_source_context(inputs, approved)


def _official_clauses(
    kb_results: list[dict] | None = None,
    inputs: dict | None = None,
    query: str = "",
    topic_source_context: dict | None = None,
    profile_id: str | None = None,
) -> list[dict]:
    """Read selected source URLs and profile-scoped knowledge links.

    External retrieval is limited to the active profile's explicit authority domain
    allowlist. No built-in search provider or implicit domain list is used.
    """
    from .policy_documents import (
        official_urls_in_markdown,
        is_official_url,
    )

    from .author_identity import authority_domains
    pid = normalize_profile_id(profile_id or "general")
    hosts = authority_domains(profile_id=pid)
    if not hosts:
        return []
    docs_dir = resolve_docs_dir(pid)

    card_context = topic_source_context if topic_source_context is not None else _fact_card_context(inputs)
    scoped_sources = _selected_official_sources(inputs, card_context, custom_hosts=hosts)
    if scoped_sources:
        selected_documents = _fetch_selected_official_sources(scoped_sources, custom_hosts=hosts)
        if selected_documents:
            return selected_documents

    documents: list[dict] = []
    seen: set[str] = set()
    def _try_fetch(candidate_url: str):
        clean = (candidate_url or "").strip().rstrip(".,;，。；")
        if not clean or clean in seen or len(documents) >= _MAX_OFFICIAL_DOCUMENTS or not is_official_url(clean, custom_hosts=hosts):
            return
        try:
            parsed = urlparse(clean)
            if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password or parsed.port not in {None, 80, 443}:
                return
        except ValueError:
            return
        seen.add(clean)
        doc = _fetch_configured_source(clean, custom_hosts=hosts)
        if doc and (doc.get("clauses") or doc.get("full_text")):
            documents.append(doc)

    # 1. Read selected-card sources first, followed by user-supplied candidates.
    slots = card_context.get("slots") or {}
    for slot in ("long_form", "micro_headline"):
        selected = slots.get(slot) or {}
        card = selected.get("card") or {}
        evidence = card.get("evidence") or {}
        for reference in evidence.get("source_references") or []:
            if not isinstance(reference, dict):
                continue
            for url in reference.get("urls") or []:
                if isinstance(url, str):
                    _try_fetch(url)

    # 2. 再按 source_candidates 顺序补抓；配额已满时直接返回。
    if inputs and isinstance(inputs, dict):
        candidates = _source_candidate_items(inputs)
        if isinstance(candidates, list):
            for item in candidates:
                if len(documents) >= _MAX_OFFICIAL_DOCUMENTS:
                    return documents
                if isinstance(item, dict):
                    # 直接字段优先
                    for key in ("url", "link", "source_url", "source_ref"):
                        val = item.get(key)
                        if isinstance(val, str) and val.startswith("http"):
                            _try_fetch(val)
                    # 遍历字符串字段抽取 markdown 或文本中的 url
                    for val in item.values():
                        if isinstance(val, str) and "http" in val:
                            for u in official_urls_in_markdown(val, custom_hosts=hosts):
                                _try_fetch(u)
                elif isinstance(item, str) and "http" in item:
                    for u in official_urls_in_markdown(item, custom_hosts=hosts):
                        _try_fetch(u)

    # 3. Then read allowlisted links from profile-scoped knowledge documents.
    for entry in (kb_results or []):
        if len(documents) >= _MAX_OFFICIAL_DOCUMENTS:
            return documents
        rel_path = entry.get("source_path") or ""
        if not rel_path:
            continue
        try:
            text = (docs_dir / rel_path).read_text(encoding="utf-8")
        except OSError:
            continue
        for url in official_urls_in_markdown(text, custom_hosts=hosts):
            if len(documents) >= _MAX_OFFICIAL_DOCUMENTS:
                return documents
            _try_fetch(url)

    return documents


def _selected_official_sources(
    inputs: dict | None, card_context: dict, custom_hosts: tuple[str, ...] | list[str] | None = None,
) -> dict[str, dict]:
    """Use selected-source associations only; source links remain unverified leads."""
    from .policy_documents import official_urls_in_markdown

    approved = (inputs or {}).get("approved_topic") or {}
    if isinstance(approved, dict):
        approved = approved.get("content", approved)
    if not isinstance(approved, dict):
        return {}
    selections = approved.get("selected_topics") or {}
    selections = selections if isinstance(selections, dict) else {}
    card_slots = card_context.get("slots") or {}
    plans: dict[str, dict] = {}
    for slot, fallback in (("long_form", "selected_topic"), ("micro_headline", "micro_headline_topic")):
        selection = selections.get(slot) or {}
        selection = selection if isinstance(selection, dict) else {}
        selected = selection.get("selected_topic", selection) or approved.get(fallback) or {}
        if not isinstance(selected, dict):
            selected = {}
        candidate_id = selected.get("id") or selection.get("selected_topic_id")
        card = (card_slots.get(slot) or {}).get("card") or {}
        own_candidates = selected.get("source_candidates") or []
        own_candidates = own_candidates if isinstance(own_candidates, list) else []
        # Without source associations, the caller handles generic candidates
        # and profile-scoped knowledge links.
        if not (candidate_id or card or own_candidates):
            continue
        references = (card.get("evidence") or {}).get("source_references") or []
        candidates = list(own_candidates)
        for item in _source_candidate_items(inputs):
            if not isinstance(item, dict):
                continue
            related = item.get("related_candidates") or []
            explicit_slot = item.get("topic_slot")
            if explicit_slot and explicit_slot != slot:
                continue
            if explicit_slot == slot or (candidate_id and isinstance(related, list) and candidate_id in related):
                candidates.append(item)
        urls: list[str] = []
        for item in [*references, *candidates]:
            if not isinstance(item, dict):
                continue
            for url in item.get("urls") or []:
                if isinstance(url, str) and url not in urls:
                    urls.append(url)
            for value in item.values():
                if isinstance(value, str) and "http" in value:
                    for url in official_urls_in_markdown(value, custom_hosts=custom_hosts):
                        if url not in urls:
                            urls.append(url)
        plans[slot] = {"urls": urls}
    return plans


def _fetch_selected_official_sources(
    plans: dict[str, dict],
    custom_hosts: tuple[str, ...] | list[str] | None = None,
) -> list[dict]:
    """Read selected source URLs within the configured domain allowlist.

    Retrieval associations are traceability metadata, not a validity decision.
    """
    from .policy_documents import (
        is_official_url,
    )

    documents: dict[str, dict] = {}
    attempted: set[str] = set()
    document_limit = _MAX_OFFICIAL_DOCUMENTS * len(plans)

    def slot_document_count(slot: str) -> int:
        return sum(slot in doc["topic_slots"] for doc in documents.values())

    def fetch(url: str, slot: str, origin: str) -> bool:
        clean = url.strip().rstrip(".,;，。；")
        if not is_official_url(clean, custom_hosts=custom_hosts):
            return False
        try:
            parsed = urlparse(clean)
            if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password or parsed.port not in {None, 80, 443}:
                return False
        except ValueError:
            return False
        if clean in documents and slot in documents[clean]["topic_slots"]:
            return True
        if slot_document_count(slot) >= _MAX_OFFICIAL_DOCUMENTS:
            return False
        if clean in documents:
            documents[clean]["topic_slots"].append(slot)
            return True
        if clean in attempted or len(documents) >= document_limit:
            return False
        attempted.add(clean)
        doc = _fetch_configured_source(clean, custom_hosts=custom_hosts or ())
        if not doc or not (doc.get("clauses") or doc.get("full_text")):
            return False
        documents[clean] = {**doc, "topic_slots": [slot], "retrieval_source": origin}
        return True

    pending_urls = {slot: iter(plan["urls"]) for slot, plan in plans.items()}
    # Reserve a first document for each slot before taking any slot's extra URLs.
    for slot, urls in pending_urls.items():
        for url in urls:
            if fetch(url, slot, "selected_source"):
                break

    # Preserve source order when using the remaining per-slot capacity.
    spare_urls = [
        (index * len(plans) + slot_index, slot, url)
        for slot_index, (slot, urls) in enumerate(pending_urls.items())
        for index, url in enumerate(urls)
    ]
    for _, slot, url in sorted(spare_urls):
        if len(documents) >= document_limit:
            break
        fetch(url, slot, "selected_source")
    # Shared references count toward each slot's cap, without a second fetch.
    for slot, plan in plans.items():
        for url in plan["urls"]:
            clean = url.strip().rstrip(".,;，。；")
            if clean in documents:
                fetch(url, slot, "selected_source")
    logger.info(
        "context_enrichment: selected sources documents=%s pending_slots=%s",
        [{"url": url, "topic_slots": doc["topic_slots"], "retrieval_source": doc["retrieval_source"]}
         for url, doc in documents.items()],
        [slot for slot in plans if not slot_document_count(slot)],
    )
    return list(documents.values())


def _enrich_draft(inputs: dict, task: dict) -> dict:
    """Retrieve profile-scoped materials and performance references for drafting."""
    extra: dict[str, Any] = {}

    # 从 approved_topic + task_brief 提取关键词
    query = _extract_query_from_topic(inputs) or _extract_query_from_brief(inputs)
    if query:
        kb_results = _kb_retrieve(query, limit=5, profile_id=_task_profile_id(task))
        if kb_results:
            extra["_enrichment_kb_draft_reference"] = {
                "source": "knowledge_base",
                "description": "知识库中与写作主题相关的材料、案例和数据，供初稿写作参考",
                "query": query,
                "results": kb_results,
            }

    return extra


def _enrich_platform_adaptation(inputs: dict, task: dict) -> dict:
    """平台适配阶段：不做知识库检索；身份与表达约束由 enrich_for_stage 统一注入。

    各平台版本的开头/结尾经常改写自我介绍与署名，是身份表述漂移最高发的地方，
    因此必须和 draft 一样拿到 author_profile 约束。这里只额外注入同平台同形态的
    标题特征观测证据；证据不足（任一侧不足 5 篇、无平台点击率）时不注入。
    """
    evidence = _title_feature_evidence_for_task(task)
    if not evidence:
        return {}
    return {
        "_enrichment_title_feature_evidence": {
            "source": "data_system",
            "description": (
                "本账号自有作品中，标题特征与平台自报点击率的同平台同形态观测对比。"
                "只是弱关联提示：未控制发布龄，不代表因果，不跨平台、不跨形态，不得据此"
                "改写事实或夸大标题。无对应平台的证据时忽略本块。"
            ),
            "results": evidence,
        }
    }


def _title_feature_evidence_for_task(task: dict) -> list[dict]:
    from .work_identity import canonical_platform
    from .content_performance import summarize_snapshots, title_feature_evidence

    targets = {canonical_platform(p) for p in (task.get("target_platforms") or []) if isinstance(p, str) and str(p).strip()}
    targets.discard("")
    if not targets:
        return []
    now = datetime.now(_TZ)
    records: list[dict] = []
    for i in range(_TITLE_EVIDENCE_DAYS + 1):
        daily = _read_daily_json((now - timedelta(days=i)).strftime("%Y-%m-%d"))
        records.extend(
            r for r in daily.get("records", [])
            if isinstance(r, dict) and _is_profile_related(r, _task_profile_id(task))
        )
    summary = summarize_snapshots(records)
    target_works = [
        w for w in summary.get("works", [])
        if canonical_platform(w.get("platform")) in targets
    ]
    return title_feature_evidence(dict(summary, works=target_works))

def _enrich_data_review(inputs: dict, task: dict) -> dict:
    """本任务已确认作品的只读复盘；旧扁平导出不再作为模型正式参考。"""
    records = read_data_review_records(str(task.get("task_id") or "").strip())
    return build_data_review_enrichment(inputs, task, records)


def read_data_review_records(task_id: str) -> list[dict]:
    """固定8日窗口，只读本任务的daily原记录；不采集、不回填、不补零。"""
    if (not isinstance(task_id, str)
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", task_id) is None
            or ".." in task_id):
        return []
    now = datetime.now(_TZ)
    records = []
    for i in range(8):
        daily = _read_daily_json((now - timedelta(days=i)).strftime("%Y-%m-%d"))
        for record in daily.get("records", []):
            if not isinstance(record, dict):
                continue
            meta = record.get("meta") or {}
            if isinstance(meta, dict) and str(meta.get("task_id") or "").strip() == task_id:
                records.append(record)
    return records


def build_data_review_enrichment(inputs: dict, task: dict, records: list[dict]) -> dict:
    """云地共用纯判据：task_id及人工确证作品精确绑定，缺失保持null。"""
    from .content_performance import summarize_snapshots
    from .review_metrics_projection import (
        build_review_metrics_payload, resolve_review_identities, review_metrics_rows,
    )

    task_id = str(task.get("task_id") or "").strip()
    confirmation = inputs.get("manual_publish_confirmation") or {}
    confirmation = confirmation.get("content", confirmation) if isinstance(confirmation, dict) else {}
    confirmed_map, missing_platforms = resolve_review_identities(task, confirmation)
    confirmed_records = [{"meta": {**item, "platform": platform}}
                         for platform, item in confirmed_map.items()]
    confirmed_summary = summarize_snapshots(confirmed_records)
    identities = {tuple(work["identity"]) for work in confirmed_summary["works"]}
    missing_platforms.extend(str(item.get("platform") or "") for item in confirmed_summary["rejected"])
    task_records = [
        record for record in records
        if isinstance(record, dict) and isinstance(record.get("meta"), dict)
        and task_id and str(record["meta"].get("task_id") or "").strip() == task_id
    ]
    task_summary = summarize_snapshots(task_records)
    works = [work for work in task_summary["works"] if tuple(work["identity"]) in identities]
    # Filter raw evidence before the summary, including the prompt cap. This keeps
    # cohort totals and missing values aligned to the same confirmed task scope.
    allowed_records = []
    for record in task_records:
        one = summarize_snapshots([record])
        if one["works"] and tuple(one["works"][0]["identity"]) in identities:
            allowed_records.append(record)
    summary = summarize_snapshots(allowed_records)
    unconfirmed_work_count = len(task_summary["works"]) - len(works)
    projection_task = {**task, "task_id": task_id,
                       "target_platforms": task.get("target_platforms") or list(confirmed_map)}
    projection = build_review_metrics_payload(projection_task, confirmed_map,
        review_metrics_rows({"results": works}), source="review_evidence_summary")
    form_conflicts = [platform for platform, item in projection["platforms"].items()
                      if "content_type_conflict" in (item.get("quality_flags") or [])]
    if form_conflicts:
        rejected_forms = {tuple(work["identity"])
            for platform in form_conflicts
            for work in summarize_snapshots([{"meta": {
                **confirmed_map[platform], "platform": platform}}])["works"]}
        works = [work for work in works if tuple(work["identity"]) not in rejected_forms]
        allowed_records = [record for record in allowed_records
            if all(tuple(work["identity"]) not in rejected_forms
                   for work in summarize_snapshots([record])["works"])]
        summary = summarize_snapshots(allowed_records)
    pending = []
    if form_conflicts:
        pending.append("content_type_conflict")
    if not task_id:
        pending.append("missing_task_identity")
    if not identities or missing_platforms:
        pending.append("missing_confirmed_work_identity")
    if not works:
        pending.append("no_confirmed_task_sample")
    if works and not any(work["reads_increment"] is not None for work in works):
        pending.append("insufficient_comparable_baseline")
    observed_reads = any(work["reads_cumulative"] is not None for work in works)
    if works and not observed_reads:
        pending.append("missing_or_invalid_reads")
    missing_samples = sorted(identities - {tuple(work["identity"]) for work in works})
    if missing_samples:
        pending.append("confirmed_work_without_sample")
    # Keep bounded model input but disclose truncation instead of inventing totals.
    result = works[:_RECENT_METRICS_LIMIT]
    evidence_summary = {
        "input_count": summary["input_count"], "cohort_totals": summary["cohort_totals"],
        "task_rejected_records": task_summary["rejected"][:_RECENT_METRICS_LIMIT],
        "task_rejected_count": len(task_summary["rejected"]),
        "task_unconfirmed_work_count": unconfirmed_work_count,
        "confirmed_work_form_conflicts": form_conflicts,
        "missing_platform_identities": missing_platforms,
        "confirmed_works_without_sample": [list(identity) for identity in missing_samples],
        "result_count": len(works), "returned_count": len(result),
        "truncated": len(result) < len(works),
        "observation_window": projection["summary"]["observation_window"],
    }
    return {"_enrichment_real_metrics": {
        "source": "data_system", "schema_version": 2, "task_id": task_id,
        "scope": "current_task_confirmed_works_only",
        "target_platforms": projection_task["target_platforms"],
        "confirmed_work_identities": confirmed_map,
        "status": "observed_sample" if observed_reads else "pending_verification",
        "description": (
            "正式参考只含本任务task_id且作品身份与人工发布确认精确一致的样本。"
            "reads_cumulative为最近采集累计值，reads_increment仅为同作品相邻有效快照差，"
            "累计值不得跨采集日相加。缺失、负差、身份/形态/发布龄冲突均保留null或标记待核，"
            "不能把发布日冒充采集日、缺失冒充0、自评当外部互动；不跨平台/形态混榜，"
            "未做同发布龄比较，不从累计样本推断全账号增长或标题封面的因果。"
            "metrics完整保留平台真实读数；未提供的曝光、率、收益均为null，不从其他字段推算。"
            "observation_window使用实际采集起止，不是T0或发布龄；publish_time未知时不推测。"
            "历史T0工件仅作溯源，首评回执不是外部互动证据，不推断自然分发或算法因果。"
        ),
        "results": result, "summary": evidence_summary, "pending_reasons": pending,
    }}


# ═══════════════════════════════════════════════════════════
# 内部工具：知识库检索（本地直接调用，不走 HTTP）
# ═══════════════════════════════════════════════════════════

def _kb_retrieve(query: str, limit: int = 5, profile_id: str | None = None) -> list[dict]:
    """向量 + 关键词混合检索，限定当前画像目录。"""
    if not query or not query.strip():
        return []

    entries: list[dict] = []
    chroma_dir = resolve_chroma_dir(profile_id)
    docs_dir = resolve_docs_dir(profile_id)

    try:
        from langchain_community.vectorstores import Chroma
        from tax_agents.knowledge.embeddings import HashEmbeddings

        if chroma_dir.exists():
            embeddings = HashEmbeddings()
            vectorstore = Chroma(
                persist_directory=str(chroma_dir),
                embedding_function=embeddings,
            )
            retriever = vectorstore.as_retriever(search_kwargs={"k": min(limit, 5)})
            docs = retriever.invoke(query)
            seen_sources: set[str] = set()
            for doc in docs:
                source = doc.metadata.get("source", "")
                if source in seen_sources:
                    continue
                seen_sources.add(source)
                rel_path = (
                    os.path.relpath(source, str(docs_dir)).replace("\\", "/")
                    if source else ""
                )
                title = (
                    os.path.splitext(os.path.basename(source))[0]
                    if source else "未知"
                )
                entries.append({
                    "title": title,
                    "source_path": rel_path,
                    "content_snippet": doc.page_content[:800],
                    "relevance_score": 10,
                    "method": "vector",
                })
    except Exception:
        logger.debug("context_enrichment: 向量检索不可用，降级到关键词检索")

    seen_paths = {e["source_path"] for e in entries}
    for item in _local_keyword_search(query, limit=limit, profile_id=profile_id):
        if item["source_path"] not in seen_paths:
            item["method"] = "keyword"
            entries.append(item)
            seen_paths.add(item["source_path"])

    return entries[:limit]


def _local_keyword_search(query: str, limit: int = 5, profile_id: str | None = None) -> list[dict]:
    """本地关键词检索，只走当前画像 docs 目录。"""
    docs_root = resolve_docs_dir(profile_id)
    docs_dir = str(docs_root)
    if not docs_root.exists():
        return []

    terms: list[str] = []
    text = (query or "").lower().strip()
    if len(text) >= 2:
        terms.append(text)
    for term in re.findall(r"[a-zA-Z0-9_./:-]{2,}|[\u4e00-\u9fff]{2,}", query or ""):
        terms.append(term.lower())
    terms = sorted(set(terms), key=len, reverse=True)
    if not terms:
        return []

    results: list[dict] = []
    for root, dirs, files in os.walk(docs_dir):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for fname in files:
            if not fname.endswith(".md"):
                continue
            fpath = os.path.join(root, fname)
            try:
                with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                    content = f.read()
            except Exception:
                continue

            rel_path = os.path.relpath(fpath, docs_dir).replace("\\", "/")
            title = fname.replace(".md", "")
            fm_match = re.match(
                r"^---\s*\n.*?\ntitle:\s*(.+?)\n.*?---", content, re.DOTALL
            )
            if fm_match:
                title = fm_match.group(1).strip().strip('"').strip("'")

            lowered = content.lower()
            title_lower = title.lower()
            score = 0
            for term in terms:
                if term in title_lower:
                    score += 8
                if term in rel_path.lower():
                    score += 6
                count = lowered.count(term)
                if count:
                    score += min(count, 5)

            if score > 0:
                positions = [lowered.find(t) for t in terms if lowered.find(t) >= 0]
                if positions:
                    pos = min(positions)
                    snippet = content[max(0, pos - 200):pos + 500].strip()
                else:
                    snippet = content[:700].strip()

                results.append({
                    "title": title,
                    "source_path": rel_path,
                    "content_snippet": snippet[:800],
                    "relevance_score": score,
                })

    results.sort(key=lambda x: -x["relevance_score"])
    return results[:limit]


# ═══════════════════════════════════════════════════════════
# 内部工具：数据系统（本地直接读 JSON，不走 HTTP）
# ═══════════════════════════════════════════════════════════

def _trending_topics(
    days: int = 30,
    limit: int = 10,
    tax_only: bool | None = None,
    profile_id: str | None = None,
) -> list[dict]:
    """Return profile-owned works with adjacent-snapshot growth evidence.

    ``tax_only`` remains accepted for existing callers; ownership is always
    enforced by ``profile_id``.
    """
    from .content_performance import summarize_snapshots, select_recent_growth

    now = datetime.now(_TZ)
    if days <= 0 or limit <= 0:
        return []
    all_records: list[dict] = []
    # 额外读取一天以取得窗口边界附近的基线，不使用旧文件伪装近期。
    for i in range(days + 1):
        date_str = (now - timedelta(days=i)).strftime("%Y-%m-%d")
        daily = _read_daily_json(date_str)
        for record in daily.get("records", []):
            if isinstance(record, dict) and _is_profile_related(record, profile_id):
                all_records.append(record)
    return select_recent_growth(
        summarize_snapshots(all_records), since=now - timedelta(days=days), until=now, limit=limit,
    )


# 单次取数的条数上限，防止 prompt 膨胀
_RECENT_METRICS_LIMIT = 50


def _recent_metrics(days: int = 7, *, task_id: str | None = None) -> list[dict]:
    """读取最近 N 天的全量发布数据，供数据复盘使用。

    传 task_id 时只保留该任务的记录，且过滤发生在条数上限**之前**。上限是为了
    防止 prompt 膨胀，而数据复盘要的是「这个任务的全部平台」——真实仓里单日就有
    上百条记录，不先过滤的话目标任务的记录会被排在前面的无关记录挤掉。
    """
    now = datetime.now(_TZ)
    all_records: list[dict] = []
    wanted_task_id = str(task_id or "").strip()

    def collect(daily: dict) -> None:
        for record in daily.get("records", []):
            exported = _metric_export_record(record)
            if wanted_task_id and exported["task_id"] != wanted_task_id:
                continue
            all_records.append(exported)

    for i in range(days):
        date = now - timedelta(days=i)
        date_str = date.strftime("%Y-%m-%d")
        collect(_read_daily_json(date_str))

    # 降级：无数据时取最新可用
    if not all_records and _DAILY_DIR.exists():
        available = sorted(
            (f.stem for f in _DAILY_DIR.glob("*.json")
             if re.match(r"\d{4}-\d{2}-\d{2}", f.stem)),
            reverse=True,
        )
        for date_str in available[:days]:
            collect(_read_daily_json(date_str))

    return all_records[:_RECENT_METRICS_LIMIT]


def _metric_export_record(record: dict) -> dict:
    meta = record.get("meta", {}) if isinstance(record, dict) else {}
    metrics = record.get("metrics", {}) if isinstance(record, dict) else {}
    snapshot = record.get("snapshot", {}) if isinstance(record, dict) else {}
    if not isinstance(meta, dict):
        meta = {}
    if not isinstance(metrics, dict):
        metrics = {}
    if not isinstance(snapshot, dict):
        snapshot = {}
    return {
        "title": str(meta.get("title", ""))[:80],
        "platform": meta.get("platform", ""),
        "reads": int(metrics.get("reads") or 0),
        "likes": int(metrics.get("likes") or 0),
        "comments": int(metrics.get("comments") or 0),
        "shares": int(metrics.get("shares") or 0),
        "publish_date": meta.get("publish_date", ""),
        "url": _public_work_url(record),
        "task_id": str(meta.get("task_id") or "").strip(),
        "captured_at": str(
            snapshot.get("recorded_at")
            or meta.get("publish_time")
            or meta.get("publish_date")
            or ""
        ).strip(),
    }


def _public_work_url(record: dict) -> str:
    """只返回公开作品页；创作者后台管理页不得作为作品身份。"""
    meta = record.get("meta", {}) if isinstance(record, dict) else {}
    if not isinstance(meta, dict):
        meta = {}
    platform = str(meta.get("platform") or "").strip()
    platform_extra = record.get("platform_extra", {}) if isinstance(record, dict) else {}
    if not isinstance(platform_extra, dict):
        platform_extra = {}
    extra = platform_extra.get(platform, {})
    if not isinstance(extra, dict):
        extra = {}

    for value in (meta.get("url"), extra.get("url")):
        clean = str(value or "").strip()
        if _is_public_work_url(clean):
            return clean

    bvid = str(extra.get("bvid") or "").strip()
    if platform == "bilibili" and re.fullmatch(r"BV[0-9A-Za-z]{10}", bvid):
        return f"https://www.bilibili.com/video/{bvid}"
    return ""


def _is_public_work_url(value: str) -> bool:
    if not value:
        return False
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    host = parsed.netloc.casefold().split(":", 1)[0]
    path = parsed.path.casefold()
    if host in {
        "creator.douyin.com",
        "mp.toutiao.com",
        "cp.kuaishou.com",
        "member.bilibili.com",
    }:
        return False
    if host == "mp.weixin.qq.com" and not path.startswith("/s/"):
        return False
    if host == "baijiahao.baidu.com" and path.startswith(("/builder/", "/pcui/")):
        return False
    if host == "channels.weixin.qq.com" and path.startswith("/platform/"):
        # /platform/post/detail?feedId=… 是带作品唯一标识的详情页，正是视频号的
        # 作品身份，与数据系统 work_identity.PUBLIC_WORK_URL_RULES["shipinhao"]
        # 同一套规则；/platform/ 下的其余路径（以及缺了 feedId 的详情页）才是后台。
        if path.rstrip("/") != "/platform/post/detail":
            return False
        if "feedid=" not in parsed.query.casefold():
            return False
        return True
    return True


def _read_daily_json(date_str: str) -> dict:
    """读取指定日期的 daily JSON。"""
    path = _DAILY_DIR / f"{date_str}.json"
    if not path.exists():
        return {"records": []}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"records": []}


def _is_profile_related(record: dict, profile_id: str | None = None) -> bool:
    """Require explicit profile ownership for performance records."""
    pid = normalize_profile_id(profile_id)
    meta = record.get("meta", {})
    if not isinstance(meta, dict):
        return False
    recorded_profile = meta.get("profile_id") or record.get("profile_id")
    return recorded_profile == pid


# ═══════════════════════════════════════════════════════════
# 内部工具：从 inputs 中提取检索 query
# ═══════════════════════════════════════════════════════════

def _extract_query_from_brief(inputs: dict) -> str:
    """从 task_brief artifact 中提取用户请求作为检索 query。"""
    brief = inputs.get("task_brief")
    if not brief:
        return ""
    content = brief.get("content", brief) if isinstance(brief, dict) else brief
    if isinstance(content, dict):
        # task_brief 的 content 通常包含 user_request 字段
        user_req = content.get("user_request", "")
        if user_req:
            return str(user_req)[:200]
        # 退而取当前任务简报的 objective，再兼容旧版 topic / title
        for key in ("objective", "topic", "title", "description"):
            val = content.get(key, "")
            if val:
                return str(val)[:200]
    if isinstance(content, str):
        return content[:200]
    return ""


def _extract_query_from_topic(inputs: dict) -> str:
    """从 approved_topic artifact 中提取选题标题作为检索 query。"""
    topic = inputs.get("approved_topic")
    if not topic:
        return ""
    content = topic.get("content", topic) if isinstance(topic, dict) else topic
    if isinstance(content, dict):
        for key in ("title", "topic", "headline", "选题"):
            val = content.get(key, "")
            if val:
                return str(val)[:200]
        # 当前产线是双槽位结构 approved_topic.selected_topics.{long_form,micro_headline}，
        # 旧结构才是扁平的 selected_topic。只认旧结构会让本函数恒返回空串，
        # 进而让整个 fact_check 增强静默失效。
        candidates: list[Any] = [content.get("selected_topic")]
        slots = content.get("selected_topics")
        if isinstance(slots, dict):
            for slot in ("long_form", "micro_headline"):
                entry = slots.get(slot)
                if isinstance(entry, dict):
                    candidates.append(entry.get("selected_topic", entry))
        for selected in candidates:
            if not isinstance(selected, dict):
                continue
            for key in ("title", "topic", "headline"):
                val = selected.get(key, "")
                if val:
                    return str(val)[:200]
    if isinstance(content, str):
        return content[:200]
    return ""
