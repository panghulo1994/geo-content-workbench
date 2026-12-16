"""Pure topic-candidate contract shared by gateway repair and final validation."""
import json
import re
from typing import Any

TOPIC_CANDIDATE_KEYS = {'long_form': ('topic_candidates',
               'long_form_candidates',
               'long_form_topic_candidates',
               'longform_topic_candidates',
               'longform_candidates',
               'long_article_candidates',
               'long_article_topic_candidates'),
 'micro_headline': ('micro_headline_candidates',
                    'micro_article_candidates',
                    'micro_article_topic_candidates',
                    'micro_post_topic_candidates',
                    'microheadline_topic_candidates',
                    'microheadline_candidates',
                    'microblog_candidates',
                    'weitoutiao_candidates',
                    'weitoutiao_topic_candidates',
                    'weituotiao_candidates',
                    'weituotiao_topic_candidates',
                    'micro_headline_topic_candidates',
                    'micro_post_candidates',
                    'short_article_candidates')}


class TopicQualityError(ValueError):
    def __init__(self, message: str, group: str, field: str, indices: list[int]):
        super().__init__(message)
        # Fixed enums and positional indices only; never retain generated text.
        self.diagnostics = {'kind': 'topic_distinctness', 'topic_group': group,
                            'topic_field': field, 'candidate_indices': indices[:2]}


def requires_topic_candidate_quality(schema: Any) -> bool:
    definitions = schema.get('$defs') if isinstance(schema, dict) else None
    candidate = definitions.get('topic_candidate') if isinstance(definitions, dict) else None
    required = candidate.get('required') if isinstance(candidate, dict) else None
    return isinstance(required, list) and 'content_role' in required


def _text_key(value: Any) -> str:
    text = value.strip().casefold() if isinstance(value, str) else ''
    return ''.join(c for c in text if c.isalnum())


def _topic_key(candidate: dict) -> str:
    value = candidate.get('topic')
    if not isinstance(value, str) or not value.strip():
        value = candidate.get('title')
    return _text_key(value)


def _candidate_groups(topic_brief: Any) -> dict[str, list[dict]]:
    if not isinstance(topic_brief, dict):
        return {}
    groups = {}
    for group, aliases in TOPIC_CANDIDATE_KEYS.items():
        for alias in aliases:
            candidates = topic_brief.get(alias)
            if isinstance(candidates, list) and candidates:
                groups[group] = [c for c in candidates if isinstance(c, dict)]
                break
    return groups


def validate_topic_candidate_distinctness(topic_brief: Any) -> None:
    groups = _candidate_groups(topic_brief)
    topics = {}
    for group, candidates in groups.items():
        fields = [
            ('id', [str(c.get('id', '')).strip() for c in candidates], '同组选题存在重复 id'),
            ('topic', [_topic_key(c) for c in candidates], '同组选题存在重复 topic'),
            ('content_role', [_text_key(c.get('content_role')) for c in candidates], '同组选题存在重复内容角色'),
        ]
        for field, values, message in fields:
            seen = {}
            for index, value in enumerate(values):
                if value in seen:
                    raise TopicQualityError(message, group, field, [seen[value], index])
                seen[value] = index
        topics[group] = fields[1][1]
    for long_index, topic in enumerate(topics.get('long_form', [])):
        micro = topics.get('micro_headline', [])
        if topic in micro:
            raise TopicQualityError('长文与微头条存在重复 topic', 'cross_group', 'topic',
                                    [long_index, micro.index(topic)])


class SourceAssociationError(ValueError):
    def __init__(self, index: int, association_index: int, declared_slot: str | None,
                 actual_slot: str | None, slots_by_id: dict[str, tuple[str, int]]):
        super().__init__(f"source_candidates 第 {index + 1} 条关联的候选 id 不存在或与 topic_slot 不符")
        self.diagnostics = {"kind": "topic_source_association", "source_index": index}
        reason = ("没有出现在本轮任一候选组" if actual_slot is None else
                  f"属于 {actual_slot}，与来源填写的 {declared_slot} 不一致")
        self.retry_hint = (f"source_candidates 第 {index + 1} 条 related_candidates 第 {association_index + 1} 项{reason}。"
                           "逐项核对本条来源实际支持的候选。跨两组选题共用同一证据时省略 topic_slot。")
        # Only bounded ID tokens return to the same model call. Never serialize
        # model values in public errors, persisted diagnostics or log records.
        if len(slots_by_id) <= 12 and all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}", i) for i in slots_by_id):
            groups = {slot: [i for i, (group, _) in slots_by_id.items() if group == slot]
                      for slot in TOPIC_CANDIDATE_KEYS}
            self.retry_hint += ("上次输出声明的候选 id 如下，按最终输出中的实际 id 逐字引用："
                                + json.dumps(groups, ensure_ascii=True, separators=(",", ":")) + "。")


def validate_topic_source_associations(artifacts: dict, schema: dict) -> None:
    sources = schema.get("properties", {}).get("source_candidates", {}).get("items", {})
    # Only the new frozen contract requires canonical associations. Old snapshots
    # and already persisted artifacts intentionally keep their original shape.
    if not isinstance(sources, dict) or "related_candidates" not in sources.get("required", ()):
        return
    slots_by_id = {}
    for slot, candidates in _candidate_groups(artifacts.get("topic_brief")).items():
        for index, candidate in enumerate(candidates):
            candidate_id = candidate["id"]
            if candidate_id in slots_by_id:
                raise TopicQualityError(
                    "长文与微头条存在重复 id", "cross_group", "id",
                    [slots_by_id[candidate_id][1], index],
                )
            slots_by_id[candidate_id] = (slot, index)
    for index, source in enumerate(artifacts["source_candidates"]):
        slot = source.get("topic_slot")
        for association_index, candidate_id in enumerate(source["related_candidates"]):
            match = slots_by_id.get(candidate_id)
            if match is None or (slot is not None and match[0] != slot):
                raise SourceAssociationError(index, association_index, slot, match[0] if match else None, slots_by_id)


def topic_error_detail(diagnostics: Any) -> str:
    """Render only typed diagnostics, never model-controlled values."""
    if not isinstance(diagnostics, dict) or diagnostics.get('kind') != 'topic_distinctness':
        return ''
    group, field = diagnostics.get('topic_group'), diagnostics.get('topic_field')
    indices = diagnostics.get('candidate_indices')
    if not isinstance(group, str) or not isinstance(field, str):
        return ''
    if group not in {'long_form', 'micro_headline', 'cross_group'} or field not in {'id', 'topic', 'content_role'}:
        return ''
    if not isinstance(indices, list) or len(indices) != 2 or any(type(i) is not int or not 0 <= i <= 1000000 for i in indices):
        return ''
    if group == 'cross_group':
        where = f'long_form 第 {indices[0]+1} 条与 micro_headline 第 {indices[1]+1} 条'
    else:
        where = f'{group} 组第 {indices[0]+1}、{indices[1]+1} 条'
    action = ('为每条候选分配真正唯一的 id，保留内容。' if field == 'id' else
              '重新规划差异化候选，体现不同问题、场景与行动价值；不要仅换标签、添加编号或标题后缀来伪造差异。')
    return f'选题契约：{where}的 {field} 重复。{action}按原契约重新输出两组完整候选和 source_candidates。'