from __future__ import annotations

from copy import deepcopy
import re
from collections.abc import Mapping, Sequence
from typing import Any

from tax_agents.platform_content_contract import (
    PLATFORM_BODY_FIELDS,
    OBSERVATION_ONLY_CODES,
    analyze_platform_version,
    platform_content_hash,
    validate_platform_versions,
)
from tax_agents.dialogue_contract import (
    DIALOGUE_SPOKEN_NET_CHARS_ACCEPT_MAX,
    DIALOGUE_SPOKEN_NET_CHARS_ACCEPT_MIN,
    DIALOGUE_SPOKEN_NET_CHARS_TARGET_MAX,
    DIALOGUE_SPOKEN_NET_CHARS_TARGET_MIN,
    dialogue_spoken_net_chars,
    estimate_dialogue_duration_seconds,
    normalize_dialogue,
)
from tax_agents.brand_anchor import resolve_platform_identity
from tax_agents.topic_fallback import has_topic_candidates
from tax_agents import content_quality_checker
from tax_agents.author_output_contract import check_platform_public_content
_BLOCKED_OUTPUT_STATUSES = {
    "failed",
    "blocked",
    "needs_human_confirmation",
}
_HUMAN_INPUT_OUTPUT_STATUSES = {
    "needs_input",
    "waiting_input",
}
_ADVISORY_STATUS_ARTIFACTS = {"task_brief"}
_ALLOW_EMPTY_SEQUENCE_ARTIFACTS = {"source_candidates", "high_risk_flags"}
_QUALITY_REVIEW_STAGES = {"copy_review", "media_review"}
_AUTO_APPROVAL_STAGES = {
    "topic_gate",
    "fact_gate",
    "outline_gate",
    "draft_gate",
    "prefill_gate",
}
_MODEL_ROUTE_FIELDS = ("next_stage", "route", "on_success")
_CONTENT_VIOLATION_CODES = {
    "ARITHMETIC_MISMATCH",
    "NUMERIC_VALUE_MISMATCH",
    "NUMERIC_UNIT_MISMATCH",
    "AUTHOR_IDENTITY_VIOLATION",
    "UNAUTHORIZED_CONTACT_CLAIM",
}
# 事实条目视为「已核实」的状态集合；grounding 判据与首评限定检查共用同一套口径。
_VERIFIED_FACT_STATUSES = {"现行有效", "部分废止", "全文失效"}
_UNVERIFIED_FACT_SOURCES = {"", "无", "未核实", "待核实"}
_PROVIDED_MATERIAL_SOURCE_KINDS = {"case_news", "qa", "data"}


def _fact_entry_is_verified(entry: Any) -> bool:
    """输入材料已载明的案件/问答/数据事实，不要求二次抓取原文。

    `validity_status` 描述的是政策有效性，新闻通报与公开答复本来就没有
    文号/条号；用 `verification_basis=provided_material` + `source_kind`
    表示“输入材料已载明”，避免把这类事实逼成编造条款或逐句免责。
    """
    if not isinstance(entry, Mapping):
        return False
    if (
        entry.get("verification_basis") == "provided_material"
        and entry.get("source_kind") in _PROVIDED_MATERIAL_SOURCE_KINDS
    ):
        return True
    return (
        entry.get("validity_status") in _VERIFIED_FACT_STATUSES
        and str(entry.get("source", "")).strip() not in _UNVERIFIED_FACT_SOURCES
    )
# 平台适配合同要求首评（自评）三槽位的平台；wechat/channels/xiaohongshu 无首评位。
_FIRST_COMMENT_PLATFORMS = (
    "toutiao_long",
    "toutiao_micro",
    "douyin",
    "kuaishou",
    "bilibili",
    "baijiahao",
    "zhihu",
)
# 首评自带的归因式不确定性限定；必须与该断言同句才算数（正文里的限定不能覆盖首评）。
# 免责声明类措辞（「不构成投资建议」「仅供参考」）刻意不进这张表：它描述的是这段内容
# 不构成什么，不是对事实来源的归因限定，因此不能豁免同句（也含逗号并接）的确定结论。
_FIRST_COMMENT_QUALIFIERS = (
    "待核验",
    "未核实",
    "未取得",
    "未获",
    "尚未",
    "无法核实",
    "暂未",
    "方向",
    "线索",
    "以主管税务机关",
    "以税务机关口径",
)
# 确定化措辞：未核实口径一旦用这些词写成结论，就不再是「方向性线索」。
_FIRST_COMMENT_CERTAIN_CLAIMS = (
    "只能",
    "必须",
    "一律",
    "不得",
    "无需",
    "无时限",
    "无办结时限",
    "没有时限",
    "没有期限",
    "不设时限",
    "不设期限",
    "承诺",
)
# 词表兜不住的同义确定结论（「三个工作日内办结」这类），用模式补齐。
_FIRST_COMMENT_CERTAIN_PATTERNS = (
    r"(?:\d+|[一二三四五六七八九十两])个?\s*工作日(?:内|之内|以内)",
    r"(?:保证|必定|一定能|肯定能|包(?:办|过))(?:会)?[^。！？；\n]{0,10}(?:办结|完成|通过|处理)",
)
# 紧邻确定化措辞的否定/劝阻语：该措辞是在提醒「不要这样承诺」，不是断言本身。
_FIRST_COMMENT_NEGATIONS = ("请勿", "切勿", "不要", "不应", "禁止", "避免", "不得")
# 限定必须与断言同句才算数：按句切分后再判断，避免整条首评被一处无关限定豁免。
_FIRST_COMMENT_SENTENCE_DELIMITERS = "。！？；!?;\n"
_FIRST_COMMENT_NEGATION_WINDOW = 4
# 狭窄的事实缺失断言：未取得期限依据，不等于规则确定没有期限。
# 不沿用首评的「同句待核验」豁免；它不能改变「没有」的断言语义。
_POLICY_ABSENCE_PATTERN = re.compile(
    r"(?:无|没有|不设|不设置|不存在)(?:任何|明确的?|固定的?|法定的?|具体的?)?"
    r"(?P<subject>(?:处理|办理|办结)?(?:时限|期限)|(?:处理|办理)?结果保证)"
)
_VISIBLE_POLICY_FIELDS = tuple(dict.fromkeys((*PLATFORM_BODY_FIELDS, "body_markdown", "title", "short_title", "hook", "cover_headline", "first_comment")))
_COPY_REVIEW_DECISION_FIELDS = (
    "status",
    "overall_status",
    "review_status",
    "review_result",
    "result",
    "verdict",
    "overall_verdict",
    "overall_decision",
    "decision",
    "decisions",
    "review_decision",
    "disposition",
    "conclusion",
    "overall_conclusion",
    "final_conclusion",
    "overall_result",
    "overall_assessment",
)
_COPY_REVIEW_BLOCKING_MARKERS = (
    "needs_revision",
    "need_revision",
    "return_for_revision",
    "returned_for_revision",
    "pending_correction",
    "pending_revision",
    "rework",
    "reject",
    "blocked",
    "failed",
    "需修正",
    "需修改",
    "待修正",
    "待修改",
    "退回",
    "不通过",
    "修正后复核",
    "修改后再审",
    "不能按通过处理",
)
_COPY_REVIEW_PASS_MARKERS = (
    "status=passed",
    '"status":"passed"',
    "无blocking",
    "无blocker",
    "可放行",
    "判定为通过",
    "审核通过",
    "质检通过",
    "可进入人工总审",
    "可进入下一环节",
    "无需修正",
    "无需修改",
)
_COPY_REVIEW_NEGATED_REVISION_MARKERS = (
    "无需修正",
    "无需修改",
    "无须修正",
    "无须修改",
    "不需修正",
    "不需修改",
    "不需要修正",
    "不需要修改",
    "无需退回",
    "无须退回",
    "不需退回",
    "不需要退回",
    "未触发不通过",
    "未发现不通过",
    "不存在不通过",
    "没有不通过",
    "无不通过",
)
_COPY_REVIEW_NEGATED_OR_CONDITIONAL_PASS_MARKERS = (
    "不可放行",
    "不能放行",
    "暂不可放行",
    "暂不能放行",
    "未审核通过",
    "未质检通过",
    "无法判定为通过",
    "未判定为通过",
    "后方可放行",
    "后可放行",
    "方可放行",
    "后放行",
    "不建议放行",
    "暂缓放行",
    "禁止放行",
    "不得放行",
)
_COPY_REVIEW_PASS_STATUSES = {
    "pass",
    "passed",
    "approved",
    "approve",
    "pass_with_notes",
    "conditional_pass",
    "conditionally_pass",
    "conditional_delivery",
}
_COPY_REVIEW_BLOCKING_LEVELS = {
    "blocking",
    "blocker",
    "critical",
    "high",
    "高",
    "高风险",
    "严重",
    "致命",
}
_COPY_REVIEW_ADVISORY_LEVELS = {
    "advisory",
    "info",
    "low",
    "medium",
    "suggestion",
    "建议",
    "提示",
    "低",
    "中",
    "一般",
}


def _decision_text_contains_marker(text: str, marker: str) -> bool:
    """英文状态词按标识符边界匹配，避免 rework_feedback 被当成 rework。"""

    if marker.isascii() and re.fullmatch(r"[a-z0-9_]+", marker):
        return (
            re.search(
                rf"(?<![a-z0-9_]){re.escape(marker)}(?![a-z0-9_])",
                text,
            )
            is not None
        )
    return marker in text


_DRAFT_SLOTS = ("long_form", "micro_headline")


def _review_content(value: Any) -> Any:
    if isinstance(value, Mapping) and "content" in value and (
        isinstance(value.get("artifact_id"), str) or len(value) == 1
    ):
        return value["content"]
    return value


def reviewed_copy_scope(store: Any, reviewed: Any, platform_copy: Any) -> Mapping[str, Any] | None:
    """Recover a review's server-created repair scope from its immutable parents."""
    if not isinstance(reviewed, Mapping) or reviewed.get("producer_stage") != "copy_review":
        return None
    parents = reviewed.get("parent_ids")
    if (not isinstance(parents, list) or not isinstance(platform_copy, Mapping)
        or platform_copy.get("artifact_id") not in parents):
        return None
    matches = []
    for parent_id in parents:
        try:
            parent = store.get_artifact(parent_id)
        except (KeyError, ValueError, TypeError):
            return None
        if (parent.get("task_id") == reviewed.get("task_id")
            and parent.get("artifact_type") == "human_rework_feedback"
            and parent.get("producer_stage") == "control_rework"
            and parent.get("producer_agent") == "human"):
            feedback = parent.get("content")
            if (isinstance(feedback, Mapping)
                and feedback.get("scope") == "platform_copy_repair"
                and feedback.get("source") == "scoped_platform_repair"
                and isinstance(feedback.get("repair_platforms"), list)
                and feedback["repair_platforms"]):
                matches.append(feedback)
    return matches[0] if len(matches) == 1 else None


def _draft_has_body(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    return isinstance(value, Mapping) and any(
        isinstance(value.get(field), str) and value[field].strip()
        for field in ("body", "body_markdown")
    )


def normalize_draft_content(content: Any) -> Any:
    """Project one known legacy wrapper; never mutate or recursively flatten evidence."""
    if not isinstance(content, Mapping):
        return content
    draft = deepcopy(dict(content))
    wrapped = draft.get("draft_copy")
    if isinstance(wrapped, Mapping):
        for slot in _DRAFT_SLOTS:
            value = wrapped.get(slot)
            if not _draft_has_body(value):
                continue
            if slot in draft and draft[slot] != value:
                raise ValueError("draft_slot_conflict:" + slot)
            aliases = ("body_markdown", "body") if slot == "long_form" else ("micro_headline_markdown",)
            bodies = (value,) if isinstance(value, str) else tuple(value.get(field) for field in ("body", "body_markdown"))
            if any(isinstance(draft.get(field), str) and draft[field].strip()
                   and draft[field] not in bodies for field in aliases):
                raise ValueError("draft_slot_conflict:" + slot)
            draft[slot] = deepcopy(value)
    for slot, aliases in (("long_form", ("body_markdown", "body")),
                          ("micro_headline", ("micro_headline_markdown",))):
        if slot not in draft:
            for field in aliases:
                if isinstance(draft.get(field), str) and draft[field].strip():
                    draft[slot] = {"body_markdown": draft[field]}
                    break
    return draft


def expected_draft_slots(inputs: Mapping[str, Any]) -> tuple[str, ...]:
    """Only explicit topic/plan slots are required; old unscoped tasks stay unscoped."""
    expected = set()
    topic = _review_content(inputs.get("approved_topic", inputs.get("_enrichment_approved_topic")))
    selections = topic.get("selected_topics") if isinstance(topic, Mapping) else None
    if isinstance(selections, Mapping):
        expected.update(slot for slot in _DRAFT_SLOTS if selections.get(slot))
    plan = _review_content(inputs.get("platform_plan", inputs.get("_enrichment_platform_plan")))
    plans = plan.get("platforms") if isinstance(plan, Mapping) else None
    if isinstance(plans, Mapping):
        expected.update(spec.get("topic_slot") for spec in plans.values()
                        if isinstance(spec, Mapping) and spec.get("topic_slot") in _DRAFT_SLOTS)
    return tuple(slot for slot in _DRAFT_SLOTS if slot in expected)


def draft_review_slots(inputs: Mapping[str, Any]) -> tuple[str, ...]:
    """Return only slots with recognizable actual draft body content."""
    draft = normalize_draft_content(_review_content(inputs.get("approved_draft", inputs.get("_enrichment_approved_draft"))))
    if not isinstance(draft, Mapping):
        return ()
    slots = [slot for slot in _DRAFT_SLOTS if _draft_has_body(draft.get(slot))]
    if _draft_has_body(draft) and "long_form" not in slots:
        slots.insert(0, "long_form")
    return tuple(slots)


def _copy_review_coverage_errors(inputs: Mapping[str, Any], content: Mapping[str, Any]) -> list[tuple[str, str | None, str]]:
    copy = _review_content(inputs.get("platform_copy"))
    versions = copy.get("platform_versions", {}) if isinstance(copy, Mapping) else {}
    versions = versions if isinstance(versions, Mapping) else {}
    scope = _review_content(inputs.get("_enrichment_review_scope", inputs.get("scoped_rework_feedback")))
    scoped = (isinstance(scope, Mapping) and scope.get("scope") == "platform_copy_repair"
              and scope.get("source") == "scoped_platform_repair")
    if scoped:
        platforms = scope.get("repair_platforms")
        surfaces = list(platforms) if isinstance(platforms, (list, tuple)) else []
        if not surfaces:
            return [("platform_copy", None, "repair_scope_missing")]
    else:
        surfaces = ["draft", *versions]
    rows = content.get("grounding_reviews")
    by_surface: dict[str, list] = {}
    errors = []
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, Mapping) and isinstance(row.get("surface"), str):
                by_surface.setdefault(row["surface"], []).append(row)
            else:
                errors.append(("unknown", None, "unexpected_review_surface"))
    for surface in by_surface.keys() - set(surfaces):
        errors.append((surface, None, "unexpected_review_surface"))
    if not scoped:
        actual = set(draft_review_slots(inputs))
        expected = set(expected_draft_slots(inputs))
        if not actual:
            errors.append(("draft", None, "draft_content_missing"))
        for slot in sorted(expected - actual):
            errors.append(("draft", slot, "draft_slot_content_missing"))
    for surface in surfaces:
        matches = by_surface.get(surface, [])
        if len(matches) != 1:
            errors.append((surface, None, "review_row_missing"))
            continue
        if surface == "draft":
            slots = matches[0].get("slot_reviews")
            if any(field in matches[0] for field in (
                "policy_status", "policy_fact_indices", "narrative_status", "narrative_evidence_quotes"
            )):
                errors.append((surface, None, "draft_aggregate_review_not_allowed"))
            if isinstance(slots, Mapping) and set(slots) - set(draft_review_slots(inputs)):
                errors.append((surface, None, "unexpected_slot_review"))
            for slot in draft_review_slots(inputs):
                if not isinstance(slots, Mapping) or not isinstance(slots.get(slot), Mapping):
                    errors.append((surface, slot, "slot_review_missing"))
                else:
                    item = slots[slot]
                    if (any(field not in item for field in ("policy_status", "narrative_status"))
                        or not isinstance(item.get("policy_fact_indices"), list)
                        or not isinstance(item.get("narrative_evidence_quotes"), list)):
                        errors.append((surface, slot, "slot_review_incomplete"))
        elif surface not in versions:
            errors.append((surface, None, "platform_content_missing"))
        elif any(field not in matches[0] for field in ("policy_status", "narrative_status")):
            errors.append((surface, None, "review_row_incomplete"))
    return errors


class StageSupervisor:
    """对阶段产物做确定性验收，不参与工作流路由。"""

    def __init__(self, max_auto_reworks: int = 2) -> None:
        if (
            isinstance(max_auto_reworks, bool)
            or not isinstance(max_auto_reworks, int)
            or max_auto_reworks <= 0
        ):
            raise ValueError("max_auto_reworks 必须是正整数")
        self.max_auto_reworks = max_auto_reworks

    def evaluate(
        self,
        task: dict[str, Any],
        stage: Any,
        inputs: Mapping[str, Any],
        outputs: Mapping[str, Any],
    ) -> dict[str, Any]:
        """返回可审计的阶段验收结果，绝不从模型产物读取路由。"""
        if not isinstance(task, Mapping):
            raise ValueError("task 必须是对象")
        if not isinstance(inputs, Mapping):
            raise ValueError("inputs 必须是对象")
        if not isinstance(outputs, Mapping):
            raise ValueError("outputs 必须是对象")

        stage_id = self._stage_id(stage)
        produces = self._stage_produces(stage)
        checks: list[dict[str, Any]] = []
        draft_gap_message: str | None = None
        blocked_artifacts: list[str] = []
        quality_review_artifacts: list[str] = []
        human_input_artifacts: list[str] = []
        missing_outputs: list[str] = []

        for artifact_type, artifact in outputs.items():
            content = self._artifact_content(artifact)
            topic_candidates_ready = (
                stage_id == "topic_research"
                and artifact_type == "topic_brief"
                and has_topic_candidates(content)
            )
            ignored_fields = self._ignored_route_fields(artifact, content)
            if ignored_fields:
                checks.append(
                    {
                        "code": "MODEL_ROUTE_IGNORED",
                        "artifact_type": str(artifact_type),
                        "fields": ignored_fields,
                        "message": "已忽略模型产物中的路由字段，流程仅由工作流引擎决定。",
                    }
                )
            if not isinstance(content, Mapping):
                continue
            status = self._normalize_status(content.get("status"))
            if self.quality_review_requires_rework(stage_id, content, status):
                quality_review_artifacts.append(str(artifact_type))
                checks.append(
                    {
                        "code": "QUALITY_REVIEW_FAILED",
                        "artifact_type": str(artifact_type),
                        "status": status or "legacy_rework_verdict",
                        "message": "独立质检未通过，需回到对应生成阶段重做。",
                    }
                )
                continue
            if (
                artifact_type not in _ADVISORY_STATUS_ARTIFACTS
                and status in _BLOCKED_OUTPUT_STATUSES
            ):
                if stage_id in _QUALITY_REVIEW_STAGES and self._stage_failure(stage):
                    quality_review_artifacts.append(str(artifact_type))
                    checks.append(
                        {
                            "code": "QUALITY_REVIEW_FAILED",
                            "artifact_type": str(artifact_type),
                            "status": status,
                            "message": "独立质检未通过，需回到对应生成阶段重做。",
                        }
                    )
                elif stage_id in _AUTO_APPROVAL_STAGES and self._stage_failure(
                    stage
                ):
                    quality_review_artifacts.append(str(artifact_type))
                    checks.append(
                        {
                            "code": "AUTO_APPROVAL_BLOCKED",
                            "artifact_type": str(artifact_type),
                            "status": status,
                            "message": "自动检查未通过，系统将回到对应生成阶段重做。",
                        }
                    )
                else:
                    blocked_artifacts.append(str(artifact_type))
                    checks.append(
                        {
                            "code": "OUTPUT_DECLARED_BLOCKED",
                            "artifact_type": str(artifact_type),
                            "status": status,
                            "message": "产物声明当前无法继续执行。",
                        }
                    )
                    if stage_id == "draft" and artifact_type == "draft_copy":
                        gap_explanation = self._draft_gap_explanation(content)
                        if gap_explanation is not None:
                            draft_gap_message, gap_checks = gap_explanation
                            checks.extend(gap_checks)
            elif (
                artifact_type not in _ADVISORY_STATUS_ARTIFACTS
                and status in _HUMAN_INPUT_OUTPUT_STATUSES
            ):
                if topic_candidates_ready:
                    checks.append(
                        {
                            "code": "TOPIC_CANDIDATES_READY",
                            "artifact_type": str(artifact_type),
                            "status": status,
                            "message": "选题候选已完整生成，补充项仅作后续执行提示。",
                        }
                    )
                else:
                    human_input_artifacts.append(str(artifact_type))
                    checks.append(
                        {
                            "code": "OUTPUT_REQUIRES_HUMAN_INPUT",
                            "artifact_type": str(artifact_type),
                            "status": status,
                            "message": "产物正在等待人工补充或确认。",
                        }
                    )
            if (
                artifact_type not in _ADVISORY_STATUS_ARTIFACTS
                and not topic_candidates_ready
                and any(
                    self._has_meaningful_value(content.get(field))
                    for field in (
                        "missing_information",
                        "request_interpretation",
                        "recommended_topic_split",
                    )
                )
            ):
                human_input_artifacts.append(str(artifact_type))
                checks.append(
                    {
                        "code": "OUTPUT_REQUIRES_HUMAN_INPUT",
                        "artifact_type": str(artifact_type),
                        "message": "产物要求人工确认或补充信息。",
                    }
                )

        for artifact_type in produces:
            content = self._artifact_content(outputs.get(artifact_type))
            if self._is_missing_required_output(artifact_type, content):
                missing_outputs.append(artifact_type)
                checks.append(
                    {
                        "code": "REQUIRED_OUTPUT_MISSING",
                        "artifact_type": artifact_type,
                        "message": "必需产物缺失或内容为空。",
                    }
                )

        platform_copy_incomplete = self._check_platform_copy(
            task=task,
            produces=produces,
            outputs=outputs,
            checks=checks,
        )
        platform_copy_violations = self._check_platform_copy_contract(
            task=task,
            produces=produces,
            inputs=inputs,
            outputs=outputs,
            checks=checks,
            content_only=stage_id == "copy_review",
        )
        grounding_failure = self._check_copy_grounding(stage_id, inputs, outputs, checks)
        if grounding_failure is not None:
            return self._result(
                outcome="auto_rework", stage_id=stage_id,
                reason_code="COPY_GROUNDING_REVIEW_FAILED",
                message="初稿或最终平台稿的事实/经历依据检查未通过，需定向修复。",
                checks=checks, rework_stage=grounding_failure,
            )

        if blocked_artifacts:
            return self._result(
                outcome="blocked",
                stage_id=stage_id,
                reason_code="OUTPUT_DECLARED_BLOCKED",
                message=draft_gap_message or "阶段产物已声明失败、阻塞或等待输入，不能继续推进。",
                checks=checks,
            )
        if human_input_artifacts:
            return self._result(
                outcome="needs_human",
                stage_id=stage_id,
                reason_code="OUTPUT_REQUIRES_HUMAN_INPUT",
                message="阶段产物需要人工确认或补充信息。",
                checks=checks,
            )
        if quality_review_artifacts:
            return self._result(
                outcome="auto_rework",
                stage_id=stage_id,
                reason_code=(
                    "QUALITY_REVIEW_FAILED"
                    if stage_id in _QUALITY_REVIEW_STAGES
                    else "AUTO_APPROVAL_BLOCKED"
                ),
                message=(
                    "独立质检未通过，系统将回到对应生成阶段定向重做。"
                    if stage_id in _QUALITY_REVIEW_STAGES
                    else "自动检查未通过，系统将回到对应生成阶段定向重做。"
                ),
                checks=checks,
                rework_stage=self._stage_failure(stage),
            )
        if missing_outputs:
            return self._result(
                outcome="auto_rework",
                stage_id=stage_id,
                reason_code="REQUIRED_OUTPUT_MISSING",
                message="阶段必需产物不完整，需定向重做。",
                checks=checks,
            )
        if platform_copy_incomplete:
            return self._result(
                outcome="auto_rework",
                stage_id=stage_id,
                reason_code="PLATFORM_COPY_INCOMPLETE",
                message="目标平台文案不完整，需定向重做。",
                checks=checks,
            )
        if platform_copy_violations:
            invalid_platforms = list(
                dict.fromkeys(
                    str(violation["platform"])
                    for violation in platform_copy_violations
                    if isinstance(violation.get("platform"), str)
                )
            )
            # 对白结构错误拆出独立 reason_code：2026-10-13 84d7a29e 的三次返修
            # 全是 DIALOGUE_INVALID，却记在 PLATFORM_COPY_LENGTH_INVALID 名下，
            # 把排查引向"文案超长"。除对白外的违规仍用原码，错误指纹随之区分。
            violation_codes = {
                violation.get("code")
                for violation in platform_copy_violations
                if isinstance(violation.get("code"), str)
            }
            dialogue_only = bool(violation_codes) and violation_codes <= {
                "DIALOGUE_MISSING",
                "DIALOGUE_INVALID",
                "DIALOGUE_DURATION_TARGET_MISSED",
            }
            content_only = bool(violation_codes & _CONTENT_VIOLATION_CODES)
            rework_target = (
                "platform_adaptation"
                if stage_id == "copy_review"
                and (violation_codes & {"AUTHOR_IDENTITY_VIOLATION", "UNAUTHORIZED_CONTACT_CLAIM"})
                else None
            )
            result = self._result(
                outcome="auto_rework",
                stage_id=stage_id,
                reason_code=(
                    "PLATFORM_DIALOGUE_INVALID"
                    if dialogue_only
                    else (
                        "PLATFORM_COPY_CONTENT_INVALID"
                        if content_only
                        else "PLATFORM_COPY_LENGTH_INVALID"
                    )
                ),
                message=(
                    "抖音双人对白结构不合法，需定向修正对白后重做。"
                    if dialogue_only
                    else (
                        "平台文案存在税率/金额/定性不一致、作者身份违规或未经授权的联系方式，需定向修正后重做。"
                        if content_only
                        else "目标平台文案不符合内容契约，需定向修正后重做。"
                    )
                ),
                checks=checks,
                rework_stage=rework_target,
            )
            result["invalid_platforms"] = invalid_platforms
            result["violations"] = platform_copy_violations
            return result
        checks.append(
            {
                "code": "QUALITY_CHECK_PASSED",
                "message": "阶段产物通过确定性完整性检查。",
            }
        )
        return self._result(
            outcome="pass",
            stage_id=stage_id,
            reason_code="QUALITY_CHECK_PASSED",
            message="阶段产物通过验收，可由工作流引擎继续推进。",
            checks=checks,
        )

    @staticmethod
    def _draft_gap_explanation(content: Mapping[str, Any]) -> tuple[str, list[dict[str, Any]]] | None:
        """Project only the explicit gap contract, never draft internals or routing."""
        if (content.get("status") != "blocked"
                or content.get("reason_code") != "CONTENT_EVIDENCE_INSUFFICIENT"
                or set(content) - {"status", "reason_code", "missing_evidence", "_draft_rework_constraints"}):
            return None
        missing = content.get("missing_evidence")
        if not isinstance(missing, list) or not missing:
            return None
        labels = {"long_form": "长文", "micro_headline": "微头条"}
        for item in missing:
            if (not isinstance(item, Mapping)
                    or set(item) != {"topic_slot", "question", "needed_source"}
                    or not isinstance(item.get("topic_slot"), str)
                    or item["topic_slot"] not in labels
                    or any(not isinstance(item.get(key), str) or not item[key].strip()
                           for key in ("question", "needed_source"))):
                return None

        def excerpt(text: str, limit: int) -> str:
            normalized = " ".join(text.split())
            return normalized if len(normalized) <= limit else normalized[:limit] + "…"

        checks = []
        for item in missing[:8]:
            slot = item["topic_slot"]
            checks.append({
                "code": "CONTENT_EVIDENCE_INSUFFICIENT",
                "artifact_type": "draft_copy",
                "topic_slot": slot,
                "message": (f"{labels[slot]}待核问题：{excerpt(item['question'], 400)}；"
                            f"所缺材料：{excerpt(item['needed_source'], 500)}"),
            })
        message = f"初稿缺少回答核心问题的依据，共 {len(missing)} 项，已暂停生成。请先补齐所列材料，再重新生成初稿。"
        if len(missing) > 8:
            message += " 此处显示前 8 项，完整清单见初稿产物。"
        return message, checks

    def _check_copy_grounding(self, stage_id, inputs, outputs, checks):
        if stage_id != "copy_review":
            return None
        # 不依赖质检模型的首评限定检查先跑：质检模型对同型缺陷会逐轮抽样，
        # 确定性检查一次就能把同类平台全部点出来。
        qualifier_failure = self._check_first_comment_qualifier(inputs, checks)
        absence_failure = self._check_policy_absence_claims(inputs, checks)
        facts = self._artifact_content(inputs.get("approved_fact_pack"))
        if isinstance(facts, Mapping) and isinstance(facts.get("artifacts"), Mapping):
            facts = facts["artifacts"]
        entries = facts.get("fact_pack") if isinstance(facts, Mapping) else None
        review = self._artifact_content(outputs.get("reviewed_copy"))
        rows = review.get("grounding_reviews") if isinstance(review, Mapping) else None
        coverage_errors = _copy_review_coverage_errors(inputs, review if isinstance(review, Mapping) else {})
        for surface, slot, reason in coverage_errors:
            checks.append({"code": "COPY_GROUNDING_COVERAGE_MISSING", "surface": surface,
                           "platform": surface, "topic_slot": slot, "evidence_reason": reason,
                           "message": "初稿或逐槽质检覆盖不完整，需要重新核查。"})
        copy = self._artifact_content(inputs.get("platform_copy"))
        versions = copy.get("platform_versions", {}) if isinstance(copy, Mapping) else {}
        versions = versions if isinstance(versions, Mapping) else {}
        surfaces = ["draft", *versions]
        scoped = self._artifact_content(inputs.get("scoped_rework_feedback"))
        if isinstance(scoped, Mapping) and scoped.get("source") == "scoped_platform_repair":
            platforms = scoped.get("repair_platforms")
            surfaces = list(platforms) if isinstance(platforms, (list, tuple)) else []
        by_surface = {}
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, Mapping) and isinstance(row.get("surface"), str):
                    by_surface.setdefault(row["surface"], []).append(row)
        coverage_stage = None
        if coverage_errors:
            if any(
                surface == "draft"
                and reason == "draft_slot_content_missing"
                for surface, _slot, reason in coverage_errors
            ):
                coverage_stage = "draft"
            elif any(
                surface == "platform_copy"
                or surface in versions
                or reason == "platform_content_missing"
                for surface, _slot, reason in coverage_errors
            ):
                coverage_stage = "platform_adaptation"
            else:
                coverage_stage = "copy_review"
        failure_stage = coverage_stage
        for surface in surfaces:
            matches = by_surface.get(surface, [])
            if len(matches) != 1:
                continue
            row = matches[0]
            if surface == "draft":
                slot_reviews = row.get("slot_reviews")
                if not isinstance(slot_reviews, Mapping):
                    continue
                reviews = [(slot, slot_reviews.get(slot)) for slot in draft_review_slots(inputs)]
            else:
                reviews = [(None, row)]
            for slot, item in reviews:
                if not isinstance(item, Mapping):
                    continue
                valid = (item.get("policy_status") in {"grounded", "no_policy_claims"}
                         and item.get("narrative_status") in {"supported", "no_personal_story"})
                evidence_reason = self._grounding_evidence_error(item, surface, entries, inputs, slot) if valid else None
                if valid and evidence_reason is None:
                    continue
                unsupported = "unsupported" in (item.get("policy_status"), item.get("narrative_status"))
                unsupported = unsupported or evidence_reason in {
                    "fact_reference_unverified", "narrative_quote_not_in_material",
                    "policy_provided_material_not_allowed",
                }
                target = ("draft" if surface == "draft" else "platform_adaptation") if unsupported else "copy_review"
                if failure_stage != "draft":
                    failure_stage = "draft" if target == "draft" else failure_stage or target
                checks.append({"code": "COPY_GROUNDING_UNSUPPORTED" if unsupported else "COPY_GROUNDING_COVERAGE_MISSING",
                               "surface": surface, "platform": surface, "topic_slot": slot,
                               "policy_status": item.get("policy_status"),
                               "narrative_status": item.get("narrative_status"),
                               "evidence_reason": evidence_reason,
                               "message": (
                                   "政策类事实不能用上传材料充当官方原文：该条 policy 条目标了"
                                   " provided_material 且未核实，必须改为 external_official 或按"
                                   "未核实处理（补限定或删掉确定结论）。"
                                   if evidence_reason == "policy_provided_material_not_allowed"
                                   else "逐项核查未核实的定性政策结论与无材料亲历叙事；passed不能覆盖缺项或无依据判定。"
                               )})
        if absence_failure == "draft":
            failure_stage = "draft"
        elif failure_stage != "draft":
            failure_stage = absence_failure or qualifier_failure or failure_stage
        return failure_stage

    @classmethod
    def _policy_absence_assertions(cls, text):
        """仅返回直接的期限/结果保证缺失断言，排除证据缺口、否定提醒和提问。"""
        for match in _POLICY_ABSENCE_PATTERN.finditer(text):
            start, end = cls._first_comment_sentence_bounds(text, match.start())
            before, after = text[start:match.start()], text[match.end():end]
            # 「没有时限的依据」陈述的是证据缺口；「不设时限预期」是行为提醒。
            if re.match(r"(?:(?:与|和|或|及|、)(?:处理时限|结果保证|时限|期限))*的?(?:依据|原文|证据|表述|预期|承诺)", after):
                continue
            # 只豁免对断言本身的否定，不能把「不能因为没有时限就不跟进」
            # 这种否定后果、仍预设没有时限的句子当成否定断言。
            if re.search(r"(?:不要|不得|不能|不应|请勿|禁止|避免|切勿)[^，,：:]{0,12}(?:认定|断言|声称|宣称|推定|写成|说成|说|写)(?:为|是)?[“\"'「『]*$", before):
                continue
            if (re.search(r"(?:不要|不得|不能|不应|请勿|禁止|避免|切勿)(?:把|将)[“\"'「『]*$", before)
                and re.match(r"[”\"'」』]*(?:写成|说成)", after)):
                continue
            if re.search(r"(?:并不|并非|不是|不代表|不等于)(?:意味着|说明|证明)?[“\"'「『]*$", before):
                continue
            if re.match(r"[”\"'」』]*(?:的)?(?:说法|表述|结论)?(?:并)?(?:不成立|不准确|错误|不能成立)", after):
                continue
            if re.search(r"(?:尚未|暂未|未|无法|不能)(?:核实|确认|确定|证实)(?:是否|有无)?[“\"'「『]*$", before):
                continue
            if re.match(r"[”\"'」』]*的?(?:说法|表述|结论)(?:尚未|暂未|未|无法|不能)(?:证实|核实|确认|确定)", after):
                continue
            question = end < len(text) and text[end] in "？?"
            if question and (re.search(r"(?:假设|假如|如果)[^。！？?]*$", before)
                             or re.search(r"(?:是否|是不是|会不会|难道)[^，,：:]{0,6}$", before)):
                continue
            subject = match.group("subject")
            category = "result_guarantee" if "结果保证" in subject else "time_limit"
            # 支持还需绑定同一事项；一条「归档查询无时限」不能支持「异议申诉无时限」。
            # 未显式出现事项时，不凭槽位替它补上其他事实中的主语。
            matter = re.split(r"[，,：:]", before)[-1].strip(" \t\r\n“”\"'「」『』")
            yield match.group(0), category, matter

    @staticmethod
    def _visible_policy_texts(content, prefix=""):
        if not isinstance(content, Mapping):
            return
        for field in _VISIBLE_POLICY_FIELDS:
            value = content.get(field)
            location = f"{prefix}.{field}" if prefix else field
            if isinstance(value, str):
                yield location, value
            elif isinstance(value, list):
                for index, line in enumerate(value):
                    if isinstance(line, str):
                        yield f"{location}[{index}]", line
        dialogue = content.get("dialogue")
        turns = dialogue.get("turns") if isinstance(dialogue, Mapping) else None
        if isinstance(turns, list):
            for index, turn in enumerate(turns):
                if isinstance(turn, Mapping):
                    for field in ("spoken_text", "card_title", "card_body"):
                        value = turn.get(field)
                        if isinstance(value, str):
                            yield f"{prefix + '.' if prefix else ''}dialogue.turns[{index}].{field}", value

    def _check_policy_absence_claims(self, inputs, checks):
        facts = self._artifact_content(inputs.get("approved_fact_pack"))
        if isinstance(facts, Mapping) and isinstance(facts.get("artifacts"), Mapping):
            facts = facts["artifacts"]
        entries = facts.get("fact_pack", []) if isinstance(facts, Mapping) else []
        if not isinstance(entries, list):
            entries = []
        # 支持必须是同槽、同类断言的已核实内容，不能用任意已核实条目作通行证。
        supported = set()
        for entry in entries:
            if (not isinstance(entry, Mapping)
                or entry.get("validity_status") not in (_VERIFIED_FACT_STATUSES - {"全文失效"})
                or str(entry.get("source", "")).strip() in _UNVERIFIED_FACT_SOURCES):
                continue
            # claim 是待核查命题，conclusion 才是核查结论；有结论时不能拿
            # 被结论否定的原命题或引用中的反例当支持。
            conclusion = entry.get("conclusion")
            fields = ("conclusion",) if isinstance(conclusion, str) and conclusion.strip() else ("claim", "source_quote", "original_text", "quantitative_threshold")
            for field in fields:
                value = entry.get(field)
                if isinstance(value, str):
                    supported.update((entry.get("topic_slot", "long_form"), category, matter)
                                     for _, category, matter in self._policy_absence_assertions(value)
                                     if matter)
        copy = self._artifact_content(inputs.get("platform_copy"))
        versions = copy.get("platform_versions", {}) if isinstance(copy, Mapping) else {}
        if not isinstance(versions, Mapping):
            versions = {}
        plan = self._artifact_content(inputs.get("platform_plan"))
        plans = plan.get("platforms", {}) if isinstance(plan, Mapping) else {}
        if not isinstance(plans, Mapping):
            plans = {}
        scoped = self._artifact_content(inputs.get("scoped_rework_feedback"))
        repair = None
        if isinstance(scoped, Mapping) and scoped.get("source") == "scoped_platform_repair":
            repair = scoped.get("repair_platforms", [])
        texts = []
        if repair is None:
            draft = normalize_draft_content(self._artifact_content(inputs.get("approved_draft")))
            texts.extend(("draft", "long_form", location, text)
                         for location, text in self._visible_policy_texts(draft, "approved_draft"))
            if isinstance(draft, Mapping):
                for slot in ("long_form", "micro_headline"):
                    texts.extend(("draft", slot, location, text)
                                 for location, text in self._visible_policy_texts(draft.get(slot), f"approved_draft.{slot}"))
        for platform, version in versions.items():
            if repair is not None and platform not in repair:
                continue
            spec = plans.get(platform, {})
            slot = spec.get("topic_slot", "micro_headline" if platform == "toutiao_micro" else "long_form") if isinstance(spec, Mapping) else "long_form"
            texts.extend((platform, slot, location, text)
                         for location, text in self._visible_policy_texts(version))
        failure = None
        for surface, slot, location, text in texts:
            for claim, category, matter in self._policy_absence_assertions(text):
                if (slot, category, matter) in supported:
                    continue
                failure = "draft" if surface == "draft" else failure or "platform_adaptation"
                label = "处理时限" if category == "time_limit" else "结果保证"
                checks.append({
                    "code": "COPY_GROUNDING_UNSUPPORTED", "evidence_reason": "unsupported_policy_absence",
                    "surface": surface, "platform": surface, "topic_slot": slot,
                    "location": location, "claim": claim,
                    "issue": f"『{claim}』断言规则确定不存在{label}；本选题槽没有支持该断言的已核实事实，待核验归因与advisory/no_policy_claims自评不能使其获准。",
                    "suggestion": f"将此处『{claim}』改为『当前材料未给出{label}的依据，仍待核验』，或删除该确定结论；同步检查同槽初稿、正文、标题、封面、首评与对白展示字段，不改动其他独立选题。",
                    "message": "未取得依据不等于规则确定不存在；须修正具体断言后重新质检。",
                })
        return failure

    @staticmethod
    def _first_comment_certain_spans(comment: str) -> list[tuple[str, int]]:
        """返回首评里所有确定化措辞及其位置（词表 + 模式），用于按句绑定限定。"""

        spans: list[tuple[str, int]] = []
        for marker in _FIRST_COMMENT_CERTAIN_CLAIMS:
            start = comment.find(marker)
            while start != -1:
                spans.append((marker, start))
                start = comment.find(marker, start + len(marker))
        for pattern in _FIRST_COMMENT_CERTAIN_PATTERNS:
            for match in re.finditer(pattern, comment):
                spans.append((match.group(0), match.start()))
        return sorted(spans, key=lambda item: item[1])

    @staticmethod
    def _first_comment_sentence_bounds(comment: str, index: int) -> tuple[int, int]:
        start = 0
        for position in range(index - 1, -1, -1):
            if comment[position] in _FIRST_COMMENT_SENTENCE_DELIMITERS:
                start = position + 1
                break
        end = len(comment)
        for position in range(index, len(comment)):
            if comment[position] in _FIRST_COMMENT_SENTENCE_DELIMITERS:
                end = position
                break
        return start, end

    def _unqualified_first_comment_claims(self, comment: str) -> list[str]:
        """挑出「没有同句限定、也不是否定/劝阻」的确定化措辞。

        限定必须绑定到它所在的那一句：真实首评几乎都带 CTA，「你更关心哪个方向？」
        这类引导语里的裸词「方向」不能豁免前一句的确定结论；反之「请勿承诺申诉结果」
        是合规提醒，不该按断言语义命中。
        """

        unqualified: list[str] = []
        for marker, index in self._first_comment_certain_spans(comment):
            sentence_start, sentence_end = self._first_comment_sentence_bounds(
                comment, index
            )
            negation_window = comment[
                max(sentence_start, index - _FIRST_COMMENT_NEGATION_WINDOW):index
            ]
            if any(token in negation_window for token in _FIRST_COMMENT_NEGATIONS):
                continue
            sentence = comment[sentence_start:sentence_end]
            if any(qualifier in sentence for qualifier in _FIRST_COMMENT_QUALIFIERS):
                continue
            unqualified.append(marker)
        return unqualified

    def _check_first_comment_qualifier(self, inputs, checks):
        """首评把未核实口径写成确定结论 → 确定性回平台适配。

        与 _grounding_evidence_error 共用「已核实事实」判据：该 topic_slot 没有任何
        已核实条目时，首评里出现确定化措辞、且它所在的那一句不带同句限定，即视为
        未核实事实被改写成确定结论。质检模型的同型判定会逐轮抽样（2026-10-18
        bd69d32a 三轮各抓一个平台），这里不经过模型，一次遍历全部平台。
        """
        copy = self._artifact_content(inputs.get("platform_copy"))
        versions = copy.get("platform_versions") if isinstance(copy, Mapping) else None
        if not isinstance(versions, Mapping):
            return None
        facts = self._artifact_content(inputs.get("approved_fact_pack"))
        if isinstance(facts, Mapping) and isinstance(facts.get("artifacts"), Mapping):
            facts = facts["artifacts"]
        entries = facts.get("fact_pack") if isinstance(facts, Mapping) else None
        # 事实包为空（或缺失）恰恰是「没有任何已核实条目」的最强情形，必须继续检查，
        # 不能提前返回把整段首评放过去。
        if not isinstance(entries, list):
            entries = []
        plan = self._artifact_content(inputs.get("platform_plan"))
        plans = plan.get("platforms") if isinstance(plan, Mapping) else None
        # 人工局部返工把未点名的平台冻结为 preserve_platforms：此时不能要求它们改稿，
        # 否则与 canonical hash 核验冲突（SCOPED_REWORK_PRESERVED_CONTENT_CHANGED）。
        scoped = self._artifact_content(inputs.get("scoped_rework_feedback"))
        scoped_platforms = None
        if isinstance(scoped, Mapping) and scoped.get("source") == "scoped_platform_repair":
            repair_platforms = scoped.get("repair_platforms")
            if isinstance(repair_platforms, list):
                scoped_platforms = {
                    platform for platform in repair_platforms if isinstance(platform, str)
                }
        failed = False
        for platform in _FIRST_COMMENT_PLATFORMS:
            if scoped_platforms is not None and platform not in scoped_platforms:
                continue
            version = versions.get(platform)
            comment = version.get("first_comment") if isinstance(version, Mapping) else None
            if not isinstance(comment, str) or not comment.strip():
                continue
            slot = "micro_headline" if platform == "toutiao_micro" else "long_form"
            if isinstance(plans, Mapping):
                spec = plans.get(platform)
                if isinstance(spec, Mapping):
                    declared = spec.get("topic_slot")
                    if isinstance(declared, str) and declared.strip():
                        slot = declared.strip()
            verified = any(
                isinstance(entry, Mapping)
                and entry.get("topic_slot", "long_form") == slot
                and entry.get("source_kind", "policy") == "policy"
                and _fact_entry_is_verified(entry)
                for entry in entries
            )
            if verified:
                continue
            certain = self._unqualified_first_comment_claims(comment)
            if not certain:
                continue
            failed = True
            checks.append(
                {
                    "code": "COPY_FIRST_COMMENT_QUALIFIER_MISSING",
                    "surface": platform,
                    "platform": platform,
                    "topic_slot": slot,
                    "certain_claims": sorted(set(certain)),
                    "first_comment": comment,
                    "message": "首评把未核实口径写成确定结论：必须给该句补『据…公开问答方向（原文未取得、待核验）』式限定或删掉该结论；其他句子的限定或无关 CTA/免责声明不能覆盖它，正文里的限定也不能覆盖独立展示的首评。",
                }
            )
        return "platform_adaptation" if failed else None

    def _grounding_evidence_error(self, row, surface, entries, inputs, slot=None):
        if row.get("policy_status") == "grounded":
            indices = row.get("policy_fact_indices")
            if not isinstance(indices, list) or not indices:
                return "fact_reference_missing"
            if slot is None:
                plan = self._artifact_content(inputs.get("platform_plan"))
                plans = plan.get("platforms", {}) if isinstance(plan, Mapping) else {}
                spec = plans.get(surface, {}) if isinstance(plans, Mapping) else {}
                slot = spec.get("topic_slot", "micro_headline" if surface == "toutiao_micro" else "long_form") if isinstance(spec, Mapping) else ("micro_headline" if surface == "toutiao_micro" else "long_form")
            for index in indices:
                fact = entries[index] if (isinstance(entries, list) and type(index) is int and 0 <= index < len(entries)) else None
                if (not isinstance(fact, Mapping)
                    or fact.get("topic_slot", "long_form") != slot):
                    return "fact_reference_unverified"
                if _fact_entry_is_verified(fact):
                    continue
                if (
                    fact.get("source_kind") == "policy"
                    and fact.get("verification_basis") == "provided_material"
                ):
                    # V-083 口径：provided_material 只对 case_news/qa/data 生效；
                    # policy 用上传材料充原文属于口径错误，单独报出来便于定位。
                    return "policy_provided_material_not_allowed"
                return "fact_reference_unverified"
        if row.get("narrative_status") == "supported":
            quotes = row.get("narrative_evidence_quotes")
            if not isinstance(quotes, list) or not quotes:
                return "narrative_quote_missing"
            material = inputs.get("_enrichment_narrative_evidence", {})
            def material_text(value):
                if isinstance(value, str):
                    return value
                if isinstance(value, Mapping):
                    return "\n".join(material_text(value.get(key)) for key in ("body", "text", "content", "raw_text"))
                return ""
            for item in quotes:
                if not isinstance(item, Mapping) or item.get("source") not in {"user_request", "reference_document"}:
                    return "narrative_quote_not_in_material"
                quote = item.get("quote")
                source = material.get(item["source"]) if isinstance(material, Mapping) else None
                if not isinstance(quote, str) or not quote.strip() or quote not in material_text(source):
                    return "narrative_quote_not_in_material"
        return None

    def _result(
        self,
        *,
        outcome: str,
        stage_id: str,
        reason_code: str,
        message: str,
        checks: list[dict[str, Any]],
        rework_stage: str | None = None,
    ) -> dict[str, Any]:
        result = {
            "outcome": outcome,
            "stage_id": stage_id,
            "reason_code": reason_code,
            "message": message,
            "retry_limit": self.max_auto_reworks,
            "checks": checks,
        }
        if rework_stage is not None:
            result["rework_stage"] = rework_stage
        return result

    @staticmethod
    def _stage_id(stage: Any) -> str:
        stage_id = getattr(stage, "id", None)
        if not isinstance(stage_id, str) or not stage_id.strip():
            raise ValueError("stage 必须提供非空 id")
        return stage_id

    @staticmethod
    def _stage_produces(stage: Any) -> tuple[str, ...]:
        produces = getattr(stage, "produces", ())
        if not isinstance(produces, (list, tuple)):
            raise ValueError("stage.produces 必须是列表或元组")
        if any(not isinstance(item, str) or not item.strip() for item in produces):
            raise ValueError("stage.produces 只能包含非空字符串")
        return tuple(produces)

    @staticmethod
    def _stage_failure(stage: Any) -> str | None:
        on_failure = getattr(stage, "on_failure", None)
        if not isinstance(on_failure, str) or not on_failure.strip():
            return None
        return on_failure.strip()

    @staticmethod
    def _artifact_content(artifact: Any) -> Any:
        if (
            isinstance(artifact, Mapping)
            and isinstance(artifact.get("artifact_id"), str)
            and artifact["artifact_id"].strip()
            and "content" in artifact
        ):
            return artifact["content"]
        return artifact

    @staticmethod
    def _normalize_status(value: Any) -> str | None:
        if not isinstance(value, str):
            return None
        return value.strip().lower().replace("-", "_").replace(" ", "_")

    @staticmethod
    def copy_review_coverage_missing(inputs: Mapping[str, Any], content: Mapping[str, Any]) -> bool:
        """Check input-aware surface and draft slot coverage, not evidence validity."""
        return bool(_copy_review_coverage_errors(inputs, content))

    @staticmethod
    def quality_review_requires_rework(
        stage_id: str,
        content: Mapping[str, Any],
        status: str | None = None,
    ) -> bool:
        if stage_id not in _QUALITY_REVIEW_STAGES:
            return False

        if stage_id == "copy_review":
            rows = content.get("grounding_reviews")
            if isinstance(rows, list):
                for row in rows:
                    if not isinstance(row, Mapping):
                        return True
                    if "unsupported" in (row.get("policy_status"), row.get("narrative_status")):
                        return True
                    slots = row.get("slot_reviews")
                    if row.get("surface") == "draft" and (
                        not isinstance(slots, Mapping) or not slots
                    ):
                        return True
                    items = slots.values() if isinstance(slots, Mapping) else ()
                    if row.get("surface") != "draft":
                        items = (row,)
                    for item in items:
                        if (not isinstance(item, Mapping)
                            or item.get("policy_status") not in {"grounded", "no_policy_claims"}
                            or item.get("narrative_status") not in {"supported", "no_personal_story"}):
                            return True
            if status is None:
                status = StageSupervisor._normalize_status(content.get("status"))
            if status in _BLOCKED_OUTPUT_STATUSES | {"needs_revision"}:
                return True

            if StageSupervisor._copy_review_has_structured_blocker(content):
                return True

            blocked_issues = content.get("blocked_issues")
            if blocked_issues is not None:
                if not isinstance(blocked_issues, (list, tuple)):
                    return True
                for item in blocked_issues:
                    if not isinstance(item, Mapping):
                        return True
                    severity = StageSupervisor._quality_level(item.get("severity"))
                    # 旧格式把阻断项直接放进 blocked_issues，尚未携带 severity。
                    if severity is None or severity in _COPY_REVIEW_BLOCKING_LEVELS:
                        return True
                    if severity not in _COPY_REVIEW_ADVISORY_LEVELS:
                        return True

            issues = content.get("issues")
            if isinstance(issues, (list, tuple)):
                for item in issues:
                    if not isinstance(item, Mapping):
                        continue
                    level = next(
                        (
                            StageSupervisor._quality_level(item.get(field))
                            for field in ("severity", "risk_level", "level")
                            if item.get(field) is not None
                        ),
                        None,
                    )
                    if level in _COPY_REVIEW_BLOCKING_LEVELS:
                        return True

            decision_texts = StageSupervisor._copy_review_decision_texts(content)
            if any(
                marker in text
                for text in decision_texts
                for marker in _COPY_REVIEW_NEGATED_OR_CONDITIONAL_PASS_MARKERS
            ):
                return True
            blocking_decision_texts = decision_texts
            for phrase in _COPY_REVIEW_NEGATED_REVISION_MARKERS:
                blocking_decision_texts = [
                    text.replace(phrase, "") for text in blocking_decision_texts
                ]
            if any(
                _decision_text_contains_marker(text, marker)
                for text in blocking_decision_texts
                for marker in _COPY_REVIEW_BLOCKING_MARKERS
            ):
                return True
            if status in _COPY_REVIEW_PASS_STATUSES:
                return False
            if any(text in _COPY_REVIEW_PASS_STATUSES for text in decision_texts):
                return False
            if any(
                marker in text
                for text in decision_texts
                for marker in _COPY_REVIEW_PASS_MARKERS
            ):
                return False
            if any(
                marker in text
                for text in decision_texts
                for marker in _COPY_REVIEW_NEGATED_REVISION_MARKERS
            ):
                return False
            # 无法识别的历史质检契约必须保守退回，不能静默当成通过。
            return True

        # --- 其他质检阶段（media_review 等）保持原逻辑 ---
        if status is None:
            status = StageSupervisor._normalize_status(content.get("status"))
        if status in _BLOCKED_OUTPUT_STATUSES | {"needs_revision"}:
            return True
        return False

    @staticmethod
    def _quality_level(value: Any) -> str | None:
        if not isinstance(value, str) or not value.strip():
            return None
        return value.strip().casefold().replace("-", "_").replace(" ", "")

    @staticmethod
    def _copy_review_decision_texts(content: Mapping[str, Any]) -> list[str]:
        texts: list[str] = []

        def collect(value: Any, depth: int = 0) -> None:
            if isinstance(value, str) and value.strip():
                normalized = value.strip().casefold().replace("-", "_")
                texts.append(normalized)
                compact = normalized.replace(" ", "")
                if compact != normalized:
                    texts.append(compact)
                return
            if depth >= 3:
                return
            if isinstance(value, Mapping):
                for nested in value.values():
                    collect(nested, depth + 1)
            elif isinstance(value, (list, tuple)):
                for nested in value:
                    collect(nested, depth + 1)

        for field in _COPY_REVIEW_DECISION_FIELDS:
            if field in content:
                collect(content[field])
        return texts

    @staticmethod
    def _copy_review_has_structured_blocker(content: Mapping[str, Any]) -> bool:
        count_fields = {
            "blocking_issues_count",
            "blocking_count",
            "critical_issues_count",
        }
        gate_fields = {"pass_gate", "gate_passed"}
        revision_fields = {"revision_required", "rework_required"}

        def parse_count(value: Any) -> float | None:
            if isinstance(value, bool):
                return None
            if isinstance(value, (int, float)):
                return float(value)
            if isinstance(value, str):
                match = re.fullmatch(
                    r"\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*(?:项|个|条)?\s*",
                    value,
                )
                return None if match is None else float(match.group(1))
            return None

        def is_explicit_true(value: Any) -> bool:
            if value is True:
                return True
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return value == 1
            if isinstance(value, str):
                return value.strip().casefold() in {
                    "true",
                    "yes",
                    "1",
                    "passed",
                    "pass",
                    "是",
                    "通过",
                }
            return False

        def requires_revision(value: Any) -> bool:
            if value is None:
                return True
            if isinstance(value, bool):
                return value
            if isinstance(value, (int, float)):
                return value != 0
            if isinstance(value, str):
                normalized = value.strip().casefold()
                return normalized not in {
                    "false",
                    "no",
                    "none",
                    "0",
                    "否",
                    "无需",
                    "不需要",
                    "无需修正",
                    "无需修改",
                    "无须修正",
                    "无须修改",
                    "不需修正",
                    "不需修改",
                    "不需要修正",
                    "不需要修改",
                }
            if isinstance(value, (list, tuple, set, Mapping)):
                return bool(value)
            return True

        def walk(
            value: Any,
            depth: int = 0,
            suppress_legacy_risk: bool = False,
        ) -> bool:
            if depth > 4:
                return False
            if isinstance(value, (list, tuple, set)):
                return any(
                    walk(item, depth + 1, suppress_legacy_risk) for item in value
                )
            if not isinstance(value, Mapping):
                return False
            mapping = value
            severity_value = next(
                (
                    item_value
                    for item_field, item_value in mapping.items()
                    if str(item_field).strip().casefold().replace("-", "_")
                    == "severity"
                ),
                None,
            )
            canonical_severity = StageSupervisor._quality_level(severity_value)
            if canonical_severity in _COPY_REVIEW_BLOCKING_LEVELS:
                return True
            severity_is_advisory = canonical_severity in _COPY_REVIEW_ADVISORY_LEVELS
            suppress_legacy_risk = suppress_legacy_risk or severity_is_advisory
            for raw_field, value in mapping.items():
                field = str(raw_field).strip().casefold().replace("-", "_")
                if field == "severity":
                    if canonical_severity is None or not (
                        severity_is_advisory
                        or canonical_severity in _COPY_REVIEW_BLOCKING_LEVELS
                    ):
                        return True
                    continue
                if suppress_legacy_risk and field in {"risk", "risk_level", "level"}:
                    continue
                if field in {"severity", "risk", "risk_level", "level", "status"}:
                    level = StageSupervisor._quality_level(value)
                    if level in _COPY_REVIEW_BLOCKING_LEVELS | {
                        "blocked",
                        "failed",
                        "needs_revision",
                        "reject",
                        "rejected",
                        "return_for_revision",
                        "rework",
                    }:
                        return True
                if field in count_fields:
                    count = parse_count(value)
                    if count is None or count != 0:
                        return True
                if field == "blocking_issues":
                    count = parse_count(value)
                    if count is not None and count > 0:
                        return True
                    if isinstance(value, (list, tuple, set, Mapping)) and value:
                        return True
                    if isinstance(value, str) and value.strip().casefold() not in {
                        "",
                        "0",
                        "none",
                        "no",
                        "false",
                        "0.0",
                        "无",
                        "无阻断",
                        "无blocking",
                        "无blocker",
                    }:
                        return True
                if field in gate_fields and not is_explicit_true(value):
                    return True
                if field in revision_fields and requires_revision(value):
                    return True
                if isinstance(value, (Mapping, list, tuple, set)) and walk(
                    value, depth + 1, suppress_legacy_risk
                ):
                    return True
            return False

        return walk(content)

    @staticmethod
    def _has_meaningful_value(value: Any) -> bool:
        if isinstance(value, str):
            return bool(value.strip())
        if isinstance(value, (list, tuple, set, Mapping)):
            return bool(value)
        return value is not None and bool(value)

    @staticmethod
    def _is_missing_required_output(artifact_type: str, content: Any) -> bool:
        if content is None:
            return True
        if artifact_type in _ALLOW_EMPTY_SEQUENCE_ARTIFACTS and isinstance(
            content, (list, tuple)
        ):
            return False
        if isinstance(content, str):
            return not content.strip()
        if isinstance(content, Mapping):
            return not content
        return False

    @staticmethod
    def _ignored_route_fields(artifact: Any, content: Any) -> list[str]:
        fields: set[str] = set()
        for candidate in (artifact, content):
            if not isinstance(candidate, Mapping):
                continue
            fields.update(
                field
                for field in _MODEL_ROUTE_FIELDS
                if field in candidate
            )
        return [field for field in _MODEL_ROUTE_FIELDS if field in fields]

    def _check_platform_copy(
        self,
        *,
        task: Mapping[str, Any],
        produces: tuple[str, ...],
        outputs: Mapping[str, Any],
        checks: list[dict[str, Any]],
    ) -> bool:
        target_platforms = task.get("target_platforms")
        if not isinstance(target_platforms, list) or not target_platforms:
            return False
        if "platform_copy" not in produces and "platform_copy" not in outputs:
            return False

        content = self._artifact_content(outputs.get("platform_copy"))
        versions = content.get("platform_versions") if isinstance(content, Mapping) else None
        incomplete_platforms: list[str] = []
        for platform in target_platforms:
            platform_name = str(platform)
            version = versions.get(platform_name) if isinstance(versions, Mapping) else None
            if not isinstance(version, Mapping) or not any(
                isinstance(version.get(field), str) and version[field].strip()
                for field in PLATFORM_BODY_FIELDS
            ):
                incomplete_platforms.append(platform_name)
        if not incomplete_platforms:
            return False
        checks.append(
            {
                "code": "PLATFORM_COPY_INCOMPLETE",
                "platforms": incomplete_platforms,
                "message": "部分目标平台缺少可用文案。",
            }
        )
        return True

    def _check_platform_copy_contract(
        self,
        *,
        task: Mapping[str, Any],
        produces: tuple[str, ...],
        inputs: Mapping[str, Any],
        outputs: Mapping[str, Any],
        checks: list[dict[str, Any]],
        content_only: bool = False,
    ) -> list[dict[str, Any]]:
        target_platforms = task.get("target_platforms")
        if not isinstance(target_platforms, list) or not target_platforms:
            return []
        if content_only:
            if "platform_copy" not in inputs:
                return []
            content = self._artifact_content(inputs.get("platform_copy"))
        else:
            if "platform_copy" not in produces and "platform_copy" not in outputs:
                return []
            content = self._artifact_content(outputs.get("platform_copy"))
        versions = content.get("platform_versions") if isinstance(content, Mapping) else None
        if not isinstance(versions, Mapping):
            return []

        plan_candidate = self._artifact_content(inputs.get("platform_plan"))
        platform_plan = (
            plan_candidate
            if isinstance(plan_candidate, Mapping)
            else task.get("platform_plan")
            if isinstance(task.get("platform_plan"), Mapping)
            else None
        )
        validation_platforms = target_platforms
        scoped_feedback = self._artifact_content(
            inputs.get("scoped_rework_feedback")
        )
        scoped_hash_violations: list[dict[str, Any]] = []
        if (
            isinstance(scoped_feedback, Mapping)
            and scoped_feedback.get("scope") == "platform_copy_repair"
            and scoped_feedback.get("source") == "scoped_platform_repair"
        ):
            repair_platforms = scoped_feedback.get("repair_platforms")
            preserve_platforms = scoped_feedback.get("preserve_platforms")
            original_hashes = scoped_feedback.get("original_platform_content_hashes")
            if (
                isinstance(repair_platforms, list)
                and repair_platforms
                and isinstance(preserve_platforms, list)
                and isinstance(original_hashes, Mapping)
            ):
                validation_platforms = [
                    platform
                    for platform in repair_platforms
                    if isinstance(platform, str) and platform in target_platforms
                ]
                for platform in preserve_platforms:
                    if not isinstance(platform, str) or platform not in target_platforms:
                        continue
                    version = versions.get(platform)
                    expected_hash = original_hashes.get(platform)
                    report: Mapping[str, Any] | None = None
                    try:
                        report = analyze_platform_version(
                            platform,
                            version if isinstance(version, Mapping) else {},
                            platform_plan,
                            profile_id=task.get("profile_id") or "general",
                        )
                        actual_hash = platform_content_hash(report)
                    except (TypeError, ValueError):
                        actual_hash = None
                    if (
                        not isinstance(expected_hash, str)
                        or not expected_hash
                        or actual_hash != expected_hash
                    ):
                        scoped_hash_violations.append(
                            {
                                "code": "SCOPED_REWORK_PRESERVED_CONTENT_CHANGED",
                                "platform": platform,
                                "copy_kind": (
                                    report.get("copy_kind")
                                    if isinstance(report, Mapping)
                                    else "unknown"
                                ),
                                "field": "platform_content_hash",
                                "actual": actual_hash,
                                "limit": expected_hash,
                                "message": "局部返工中被保留的平台文案发生变化。",
                            }
                        )
        approved_topic = self._artifact_content(inputs.get("approved_topic"))
        approved_fact_pack = inputs.get("approved_fact_pack")
        if approved_fact_pack is None:
            # platform_adaptation 的可选输入名是 approved_fact_pack_context；
            # 事实包也可能随稿以 approved_draft.approved_fact_context 携带。
            approved_fact_pack = inputs.get("approved_fact_pack_context")
        if approved_fact_pack is None:
            draft_content = self._artifact_content(inputs.get("approved_draft"))
            nested = (
                draft_content.get("approved_fact_context")
                if isinstance(draft_content, Mapping)
                else None
            )
            if isinstance(nested, Mapping):
                approved_fact_pack = {"content": dict(nested)}
        identities: dict[str, Any] = {}
        for platform in validation_platforms:
            ident = resolve_platform_identity(
                approved_topic,
                platform=platform,
                approved_fact_pack=approved_fact_pack,
            )
            if ident is not None:
                identities[platform] = ident
        # 显式豁免必须在验收报告里可见：默认关闭，只有开关打开且关键词含
        # fact_pack 判为未核实的定量表述时才会出现这条记录。
        for platform, ident in identities.items():
            exemption = (
                ident.get("keyword_anchor_exemption")
                if isinstance(ident, Mapping)
                else None
            )
            if not isinstance(exemption, Mapping):
                continue
            checks.append(
                {
                    "code": "KEYWORD_ANCHOR_EXEMPTED",
                    "platform": platform,
                    "keyword": exemption.get("keyword"),
                    "matched_quantities": list(
                        exemption.get("matched_quantities") or []
                    ),
                    "fact_claim": exemption.get("fact_claim"),
                    "message": (
                        "主关键词含 fact_pack 判为未核实的定量表述，已显式豁免"
                        "关键词锚点校验；品牌锚点、篇幅与内容校验仍然生效。"
                    ),
                }
            )

        if content_only:
            # copy_review 只复核税率/金额/定性/标签/对外身份/联系方式红线，不重复跑篇幅与标题契约；
            # 那些在 platform_adaptation 已校验，重复跑会把短测试稿误判成长度违规。
            # 显式覆盖真实 version.publish_text 与 raw body 别名，不能只用 publish_text 覆盖 body 造成 raw body 漏检，
            # 并显式覆盖 tags（字符串/列表）的两路径检查。
            violations = []
            for platform in validation_platforms:
                version = versions.get(platform)
                if not isinstance(version, Mapping):
                    continue

                checked_texts: list[tuple[str, str]] = []
                pub_text = version.get("publish_text")
                if isinstance(pub_text, str) and pub_text.strip():
                    checked_texts.append(("publish_text", pub_text.strip()))

                body_fields = PLATFORM_BODY_FIELDS
                for bf in body_fields:
                    raw_val = version.get(bf)
                    if isinstance(raw_val, str) and raw_val.strip():
                        if not (pub_text and raw_val.strip() == pub_text.strip()):
                            checked_texts.append((bf, raw_val.strip()))
                        break

                tags_val = version.get("tags")
                if isinstance(tags_val, str) and tags_val.strip():
                    checked_texts.append(("tags", tags_val.strip()))
                elif isinstance(tags_val, (list, tuple)):
                    for idx, t in enumerate(tags_val):
                        if isinstance(t, str) and t.strip():
                            checked_texts.append((f"tags[{idx}]", t.strip()))

                for field_name, text_val in checked_texts:
                    for issue in content_quality_checker.check_platform_text(text_val, profile_id=task.get("profile_id", "general")):
                        violations.append(
                            {**issue, "platform": platform, "field": field_name}
                        )
                    for issue in (
                        *content_quality_checker.check_banned_words(text_val),
                    ):
                        violations.append(
                            {**issue, "platform": platform, "field": field_name}
                        )
                copy_kind = ""
                if isinstance(platform_plan, Mapping):
                    platforms_cfg = platform_plan.get("platforms")
                    if isinstance(platforms_cfg, Mapping):
                        spec = platforms_cfg.get(platform)
                        if isinstance(spec, Mapping) and isinstance(spec.get("copy_kind"), str):
                            copy_kind = spec["copy_kind"]
                for issue in check_platform_public_content(
                    platform,
                    version,
                    copy_kind=copy_kind,
                    profile_id=task.get("profile_id", "general"),
                ):
                    violations.append(issue)
        else:
            violations = scoped_hash_violations or validate_platform_versions(
                versions,
                target_platforms=validation_platforms,
                platform_plan=platform_plan,
                identities=identities,
                profile_id=task.get("profile_id", "general"),
            )
        checkpoint = content.get("checkpoint") if isinstance(content, Mapping) else None
        failed = checkpoint.get("failed_violations") if isinstance(checkpoint, Mapping) else None
        if not content_only and isinstance(failed, Mapping):
            for violation in violations:
                entries = failed.get(violation.get("platform"), [])
                for entry in entries if isinstance(entries, list) else []:
                    if (isinstance(entry, Mapping)
                            and entry.get("code") == violation.get("code")
                            and entry.get("field") == violation.get("field")
                            and entry.get("actual") == violation.get("actual")
                            and entry.get("shrink_refusal_reason")):
                        violation["shrink_refusal_reason"] = entry["shrink_refusal_reason"]
                        break
        observations = checkpoint.get("observations") if isinstance(checkpoint, Mapping) else None
        if not content_only and isinstance(observations, Mapping):
            seen = {(item.get("platform"), item.get("code"), item.get("field"))
                    for item in violations}
            for platform in validation_platforms:
                entries = observations.get(platform, [])
                for item in entries if isinstance(entries, list) else []:
                    if not isinstance(item, Mapping):
                        continue
                    key = (item.get("platform"), item.get("code"), item.get("field"))
                    if key not in seen and (
                        item.get("code") in OBSERVATION_ONLY_CODES
                        or (item.get("code") == "FIRST_COMMENT_MISSING"
                            and platform not in {"baijiahao", "zhihu"})
                    ):
                        violations.append({**item, "severity": "warning"})
                        seen.add(key)
        all_violations = list(violations)
        all_violations.extend(
            self._check_platform_numeric_grounding(
                inputs,
                versions,
                validation_platforms,
            )
        )
        if not content_only and not scoped_hash_violations:
            all_violations.extend(
                self._check_dialogue_spoken_budget(
                    versions,
                    validation_platforms,
                    platform_plan,
                )
            )
        checks.extend(all_violations)
        return [
            violation
            for violation in all_violations
            if violation.get("severity", "error") in {"error", "critical"}
        ]

    @staticmethod
    def _check_dialogue_spoken_budget(
        versions: Mapping[str, Any],
        platforms: Sequence[str],
        platform_plan: Mapping[str, Any] | None,
    ) -> list[dict[str, Any]]:
        """新生成的抖音对白必须支撑约 90 秒成片（2026-10-21，PF-0448）。

        只在本轮重新生成/返修 platform_copy 时执行；prefill/safe_fill 对已批准
        产物的复核不再跑这条，存量短对白不因新阈值回溯退审。
        """

        if not isinstance(platform_plan, Mapping):
            return []
        plan_platforms = platform_plan.get("platforms")
        if not isinstance(plan_platforms, Mapping):
            return []
        violations: list[dict[str, Any]] = []
        for platform in platforms:
            policy = plan_platforms.get(platform)
            if not isinstance(policy, Mapping) or policy.get("copy_kind") != "dialogue_video":
                continue
            version = versions.get(platform)
            dialogue = version.get("dialogue") if isinstance(version, Mapping) else None
            try:
                # 结构/版本错误已由 DIALOGUE_INVALID 报出，这里不重复报。
                normalized = normalize_dialogue(dialogue)
            except ValueError:
                continue
            net_chars = dialogue_spoken_net_chars(normalized)
            if (
                DIALOGUE_SPOKEN_NET_CHARS_ACCEPT_MIN
                <= net_chars
                <= DIALOGUE_SPOKEN_NET_CHARS_ACCEPT_MAX
            ):
                continue
            estimated = estimate_dialogue_duration_seconds(net_chars)
            violations.append(
                {
                    "code": "DIALOGUE_DURATION_TARGET_MISSED",
                    "platform": platform,
                    "copy_kind": "dialogue_video",
                    "field": "dialogue",
                    "actual": net_chars,
                    "minimum": DIALOGUE_SPOKEN_NET_CHARS_ACCEPT_MIN,
                    "maximum": DIALOGUE_SPOKEN_NET_CHARS_ACCEPT_MAX,
                    "limit": (
                        DIALOGUE_SPOKEN_NET_CHARS_ACCEPT_MIN
                        if net_chars < DIALOGUE_SPOKEN_NET_CHARS_ACCEPT_MIN
                        else DIALOGUE_SPOKEN_NET_CHARS_ACCEPT_MAX
                    ),
                    "message": (
                        f"抖音对白口播净字数 {net_chars}，按实测语速约 {estimated} 秒；"
                        f"需按 90 秒成片写 {DIALOGUE_SPOKEN_NET_CHARS_TARGET_MIN}–"
                        f"{DIALOGUE_SPOKEN_NET_CHARS_TARGET_MAX} 净字"
                        f"（验收带 {DIALOGUE_SPOKEN_NET_CHARS_ACCEPT_MIN}–"
                        f"{DIALOGUE_SPOKEN_NET_CHARS_ACCEPT_MAX}）。"
                    ),
                }
            )
        return violations

    def _check_platform_numeric_grounding(
        self,
        inputs: Mapping[str, Any],
        versions: Mapping[str, Any],
        platforms: Sequence[str],
    ) -> list[dict[str, Any]]:
        """Compare platform copy amounts/qualifiers with the approved fact pack.

        The uploaded daily report is the baseline; `fact_check` copies its
        amounts into `quantitative_threshold` / `conclusion` / `limitations`.
        A missing baseline only downgrades the result to advisory, never blocks.
        """

        facts = self._artifact_content(inputs.get("approved_fact_pack"))
        if isinstance(facts, Mapping) and isinstance(facts.get("artifacts"), Mapping):
            facts = facts["artifacts"]
        entries = facts.get("fact_pack") if isinstance(facts, Mapping) else None
        if not isinstance(entries, list):
            entries = []
        baseline_values: list[str] = []
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            if entry.get("verification_basis") == "unverified":
                continue
            for field in (
                "quantitative_threshold",
                "claim",
                "conclusion",
                "limitations",
                "source",
            ):
                value = entry.get(field)
                if isinstance(value, str) and value.strip():
                    baseline_values.append(value)
        if not baseline_values:
            return []
        violations: list[dict[str, Any]] = []
        for platform in platforms:
            version = versions.get(platform)
            if not isinstance(version, Mapping):
                continue
            body_field = None
            body = None
            for field in PLATFORM_BODY_FIELDS:
                val = version.get(field)
                if isinstance(val, str) and val.strip():
                    body_field = field
                    body = val.strip()
                    break
            if not body or not body_field:
                continue
            for issue in content_quality_checker.check_numeric_consistency(body, baseline_values):
                violations.append({**issue, "platform": platform, "field": issue.get("field", body_field)})
        return violations
