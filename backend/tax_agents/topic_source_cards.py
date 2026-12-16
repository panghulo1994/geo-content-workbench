"""Preserve report topic hypotheses without treating reported verification as fact.

Input is report Markdown, never instructions to execute. Source presence is only a
structural check; downstream fact checking remains authoritative.
"""
from __future__ import annotations

from copy import deepcopy
import re
from typing import Any
from urllib.parse import urlsplit

EDITORIAL_FIELDS = {
    "目标读者": "target_reader",
    "触发场景": "trigger_scenario",
    "具体决策": "decision_action",
    "本轮实质增量": "substantive_increment",
    "与既有内容差异": "difference_from_existing",
    "推荐用途": "recommended_use",
    "推荐理由": "recommendation_reason",
}


def _report_section(text: str, number: str, title: str) -> str:
    """Read a named report section, allowing its old and current headings.

    Match actual level-two headings rather than a substring in a title or in
    the preamble. Decorative emoji are presentation only; the section number
    and semantic title still have to match together.
    """
    heading = re.compile(
        rf"[^\w]*(?:板块\s*)?{re.escape(number)}[\s、：:.．]+{re.escape(title)}\s*#*\s*"
    )
    for section in re.split(r"(?m)^##[ \t]+", text)[1:]:
        lines = section.splitlines()
        if lines and heading.fullmatch(lines[0]):
            return section
    return ""


def extract_topic_source_cards(document: Any) -> list[dict[str, Any]]:
    if not isinstance(document, dict) or not isinstance(document.get("content"), str):
        return []
    # Browser uploads preserve CRLF/CR; normalize a local copy before matching.
    text = document["content"].replace("\r\n", "\n").replace("\r", "\n")
    topics = _report_section(text, "六", "创作素材选题")
    references = _report_section(text, "七", "参考链接")
    sources: dict[int, dict[str, Any]] = {}
    for line in references.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 5 or not cells[0].isdigit():
            continue
        number = int(cells[0])
        links = re.findall(r"\[[^\]]*\]\(([^\s)]+)\)", cells[4])
        urls = []
        for url in links:
            try:
                parsed = urlsplit(url)
                if parsed.scheme in {"http", "https"} and parsed.netloc:
                    urls.append(url)
            except ValueError:
                pass
        sources[number] = {"number": number, "issuer": cells[1], "title": cells[2], "document_number": cells[3], "urls": urls, "source_type": cells[5] if len(cells) > 5 else ""}
    cards: list[dict[str, Any]] = []
    for match in re.finditer(r"(?m)^###[ \t]+选题卡[：:][ \t]*(.*?)[ \t]*$([\s\S]*?)(?=^###[ \t]+|\Z)", topics):
        stable_id, body = match.groups()
        fields = dict(re.findall(r"(?m)^[ \t]*[-*][ \t]+([^：:\n]+)[：:][ \t]*(.*?)[ \t]*$", body))
        raw_refs = fields.get("来源编号", "")
        source_numbers = list(dict.fromkeys(int(n) for n in re.findall(r"\[(\d+)\]", raw_refs)))
        missing = [n for n in source_numbers if n not in sources or not sources[n]["urls"]]
        issues = []
        if not stable_id:
            issues.append("missing_stable_topic_id")
        if not source_numbers:
            issues.append("missing_source_numbers")
        residue = re.sub(r"\[\d+\]|[\s、,，;；和及]", "", raw_refs)
        if residue:
            issues.append("invalid_source_number_format")
        if missing:
            issues.append("missing_or_unusable_source_references")
        card = {
            "stable_topic_id": stable_id,
            "document": document.get("filename", ""),
            "editorial_hypotheses": {target: fields.get(source, "") for source, target in EDITORIAL_FIELDS.items()},
            "evidence": {
                "reported_status": fields.get("证据状态", ""),
                "verification_status": "pending_downstream_check",
                "source_numbers": source_numbers,
                "source_references": [deepcopy(sources[n]) for n in source_numbers if n in sources],
                "missing_source_numbers": missing,
                "applicability_boundary": fields.get("适用边界", ""),
            },
            "validation_issues": issues,
        }
        cards.append(card)
    for card in cards:
        if sum(other["stable_topic_id"] == card["stable_topic_id"] for other in cards) > 1:
            card["validation_issues"].append("duplicate_stable_topic_id")
    return cards


def preserve_intake_topic_cards(artifacts: dict[str, Any], packed_inputs: dict[str, Any]) -> dict[str, Any]:
    cards = extract_topic_source_cards(packed_inputs.get("reference_document"))
    result = deepcopy(artifacts)
    brief = result.get("task_brief")
    if not isinstance(brief, dict):
        return artifacts
    if not cards:
        # A model cannot create report provenance when the report has none.
        brief.pop("topic_source_cards", None)
        summary = brief.get("reference_document_summary")
        if isinstance(summary, dict):
            summary.pop("topic_source_cards", None)
        return result
    brief["topic_source_cards"] = cards
    summary = brief.get("reference_document_summary")
    if not isinstance(summary, dict):
        summary = {"document": packed_inputs["reference_document"].get("filename", "")}
        brief["reference_document_summary"] = summary
    summary["topic_source_cards"] = deepcopy(cards)
    return result


def preserve_research_topic_cards(
    artifacts: dict[str, Any],
    packed_inputs: dict[str, Any],
    candidate_keys: tuple[str, ...],
) -> dict[str, Any]:
    """Only upstream card IDs can establish candidate provenance.

    This checks a structural association, not whether a hypothesis or source is
    verified. Unknown associations are cleared with a visible validation issue;
    historical candidates without card fields remain unchanged.
    """
    result = deepcopy(artifacts)
    topic = result["topic_brief"]
    brief = packed_inputs.get("task_brief")
    cards = brief.get("topic_source_cards") if isinstance(brief, dict) else None
    if isinstance(cards, list) and cards:
        topic["topic_source_cards"] = deepcopy(cards)
    else:
        topic.pop("topic_source_cards", None)
        cards = []
    known_ids = {
        card["stable_topic_id"] for card in cards
        if isinstance(card, dict) and isinstance(card.get("stable_topic_id"), str)
        and card["stable_topic_id"]
    }
    for key in candidate_keys:
        candidates = topic.get(key)
        if not isinstance(candidates, list):
            continue
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            candidate.pop("source_card_validation_issues", None)
            card_id = candidate.get("source_card_id")
            if card_id and card_id not in known_ids:
                candidate["source_card_id"] = ""
                candidate["source_card_validation_issues"] = ["unknown_source_card_id"]
    return result


def build_fact_topic_source_context(inputs: dict[str, Any], approved_topic: Any) -> dict[str, Any]:
    """Bind selected hypotheses to original report cards, never model sources.

    The collector reads only current-task artifacts. Child tasks that copied the
    report can deterministically reparse it if they have no saved parent cards.
    Missing/ambiguous associations remain explicit pending context, not blockers.
    """
    cards: list[dict[str, Any]] = []
    origin = "unavailable"
    for artifact_name in ("task_brief", "topic_brief"):
        artifact = inputs.get(artifact_name)
        content = artifact.get("content") if isinstance(artifact, dict) else None
        if not isinstance(content, dict):
            continue
        candidate_cards = content.get("topic_source_cards")
        if not candidate_cards and artifact_name == "task_brief":
            summary = content.get("reference_document_summary")
            candidate_cards = summary.get("topic_source_cards") if isinstance(summary, dict) else None
        if isinstance(candidate_cards, list) and candidate_cards:
            cards = deepcopy(candidate_cards)
            origin = artifact_name
            break
    if not cards:
        artifact = inputs.get("reference_document")
        document = artifact.get("content") if isinstance(artifact, dict) else None
        cards = extract_topic_source_cards(document)
        if cards:
            origin = "reference_document"
    approved = approved_topic if isinstance(approved_topic, dict) else {}
    selected_topics = approved.get("selected_topics")
    selected_topics = selected_topics if isinstance(selected_topics, dict) else {}
    slots = {}
    for slot, fallback in (("long_form", "selected_topic"), ("micro_headline", "micro_headline_topic")):
        selection = selected_topics.get(slot)
        # Both direct and wrapped slot selections are valid workflow inputs.
        # A present direct slot without an ID stays pending; never borrow an
        # unrelated historical top-level selection to manufacture its binding.
        selected = selection.get("selected_topic", selection) if isinstance(selection, dict) else None
        if not isinstance(selected, dict):
            selected = approved.get(fallback)
        selected = selected if isinstance(selected, dict) else {}
        card_id = selected.get("source_card_id")
        card_id = card_id if isinstance(card_id, str) else ""
        matches = [card for card in cards if isinstance(card, dict) and card.get("stable_topic_id") == card_id] if card_id else []
        pending = []
        if not cards:
            pending.append("no_report_source_cards")
        if not selected:
            pending.append("missing_selected_topic")
        if not card_id:
            pending.append("missing_source_card_id")
        elif not matches:
            pending.append("unknown_source_card_id")
        elif len(matches) != 1:
            pending.append("ambiguous_source_card_id")
        card = deepcopy(matches[0]) if len(matches) == 1 else None
        # Card-level validation issues stay visible on the card itself; the
        # binding's pending_reasons only describe association problems, so a
        # successful binding is not marked pending by its card's own issues.
        slots[slot] = {
            "source_card_id": card_id,
            "card": card,
            "verification_status": "pending_downstream_check",
            "pending_reasons": list(dict.fromkeys(pending)),
        }
    return {
        "schema_version": 1,
        "cards_origin": origin,
        "scope": "current_task_report_and_selected_topics_only",
        "description": "报告原始来源及选题假设；关联成功不等于事实核查通过，报告自述状态不升级。",
        "slots": slots,
    }
