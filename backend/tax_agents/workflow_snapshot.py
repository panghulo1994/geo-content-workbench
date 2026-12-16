from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any

from tax_agents.config import COMMUNITY_AGENT_IDS, EXPECTED_AGENT_IDS


SNAPSHOT_SCHEMA_VERSION = 1

AGENT_ORDER = (
    "orchestrator",
    "topic_knowledge",
    "fact_checker",
    "draft_writer",
    "platform_editor",
    "media_producer",
    "quality_reviewer",
    "publishing_operator",
    "data_analyst",
)

def neutralize_workflow_text(text: str) -> str:
    return text

DOWNSTREAM_MATRIX = {
    "orchestrator": AGENT_ORDER[1:],
    "topic_knowledge": (
        "fact_checker",
        "draft_writer",
        "platform_editor",
        "media_producer",
        "quality_reviewer",
        "publishing_operator",
        "data_analyst",
    ),
    "fact_checker": (
        "draft_writer",
        "platform_editor",
        "media_producer",
        "quality_reviewer",
        "publishing_operator",
        "data_analyst",
    ),
    "draft_writer": (
        "platform_editor",
        "media_producer",
        "quality_reviewer",
        "publishing_operator",
        "data_analyst",
    ),
    "platform_editor": (
        "media_producer",
        "quality_reviewer",
        "publishing_operator",
        "data_analyst",
    ),
    "media_producer": (
        "quality_reviewer",
        "publishing_operator",
        "data_analyst",
    ),
    "quality_reviewer": (
        "publishing_operator",
        "data_analyst",
    ),
    "publishing_operator": ("data_analyst",),
    "data_analyst": (),
}

_VERSION_PATTERN = re.compile(
    r"^[ ]{0,3}>[ \t]*版本[：:][ \t]*(v[0-9]+(?:\.[0-9]+)*)\b"
)
_HEADING_PATTERN = re.compile(r"^[ ]{0,3}(#{1,6})[ \t]+(.+?)[ \t]*$")
_FENCE_PATTERN = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})")
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")


def _error(message: str) -> ValueError:
    return ValueError(f"工作流快照错误：{message}")


def _normalize_heading(title: str) -> str:
    title = re.sub(r"[ \t]+#+[ \t]*$", "", title.strip())
    return re.sub(r"\s+", " ", title)


def parse_workflow_document(text: str) -> dict:
    if not isinstance(text, str) or not text.strip():
        raise _error("正式工作流必须是非空文本")

    headings: list[tuple[str, int, int]] = []
    seen_headings: set[str] = set()
    versions: list[str] = []
    active_fences: list[tuple[str, int]] = []
    offset = 0

    for line_with_ending in text.splitlines(keepends=True):
        line = line_with_ending.rstrip("\r\n")
        fence_match = _FENCE_PATTERN.match(line)
        if active_fences:
            if fence_match is not None:
                fence = fence_match.group(1)
                marker, minimum_length = active_fences[-1]
                remainder = line[fence_match.end() :].strip()
                if (
                    fence[0] == marker
                    and len(fence) >= minimum_length
                    and remainder
                ):
                    indentation = len(line) - len(line.lstrip(" "))
                    if indentation:
                        active_fences.append((fence[0], len(fence)))
                elif fence[0] == marker and len(fence) >= minimum_length:
                    active_fences.pop()
            offset += len(line_with_ending)
            continue

        if fence_match is not None:
            fence = fence_match.group(1)
            active_fences.append((fence[0], len(fence)))
            offset += len(line_with_ending)
            continue

        version_match = _VERSION_PATTERN.match(line)
        if version_match is not None:
            versions.append(version_match.group(1))

        heading_match = _HEADING_PATTERN.match(line)
        if heading_match is not None:
            title = _normalize_heading(heading_match.group(2))
            if not title:
                raise _error("Markdown 标题不能为空")
            if title in seen_headings:
                raise _error(f"发现重复标题：{title}")
            seen_headings.add(title)
            headings.append((title, len(heading_match.group(1)), offset))

        offset += len(line_with_ending)

    if len(versions) != 1:
        if not versions:
            raise _error("未找到形如 `> 版本：vX` 的唯一版本声明")
        raise _error(f"版本声明必须唯一，实际找到 {len(versions)} 处")
    if not headings:
        raise _error("正式工作流没有 Markdown 标题")

    sections: dict[str, dict[str, Any]] = {}
    for index, (title, level, start) in enumerate(headings):
        end = len(text)
        for _, next_level, next_start in headings[index + 1 :]:
            if next_level <= level:
                end = next_start
                break
        section_text = text[start:end].rstrip()
        sections[title] = {
            "title": title,
            "level": level,
            "text": section_text,
        }

    return {
        "version": versions[0],
        "sections": sections,
        "section_order": [title for title, _, _ in headings],
    }


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_json(value: Any) -> str:
    return _sha256_text(_canonical_json(value))


def _require_nonempty_text(value: Any, location: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _error(f"{location} 必须是非空字符串")
    return value.strip()


def _selectors_from_entry(entry: Any, location: str) -> list[str | dict[str, str]]:
    if not isinstance(entry, dict):
        raise _error(f"{location} 必须是对象")
    selectors = entry.get("source_headings")
    if not isinstance(selectors, list) or not selectors:
        raise _error(f"{location}.source_headings 必须是非空数组")

    validated: list[str | dict[str, str]] = []
    for index, selector in enumerate(selectors):
        selector_location = f"{location}.source_headings[{index}]"
        if isinstance(selector, str):
            validated.append(_require_nonempty_text(selector, selector_location))
            continue
        if not isinstance(selector, dict):
            raise _error(f"{selector_location} 必须是标题字符串或显式选择器")
        if set(selector) != {"match", "value"}:
            raise _error(f"{selector_location} 只能包含 match 和 value")
        match = selector.get("match")
        if match not in {"exact", "contains"}:
            raise _error(f"{selector_location}.match 只能是 exact 或 contains")
        value = _require_nonempty_text(selector.get("value"), f"{selector_location}.value")
        validated.append({"match": match, "value": value})
    return validated


def _validate_section_map(
    section_map: Any,
) -> tuple[list[str | dict[str, str]], dict[str, list[str | dict[str, str]]]]:
    if not isinstance(section_map, dict):
        raise _error("section_map 必须是对象")
    public_selectors = _selectors_from_entry(
        section_map.get("public_contract"), "section_map.public_contract"
    )
    agents = section_map.get("agents")
    if not isinstance(agents, dict) or not agents:
        raise _error("section_map.agents 必须是非空对象")
    agent_ids = set(agents)
    if agent_ids not in (EXPECTED_AGENT_IDS, COMMUNITY_AGENT_IDS):
        raise _error("section_map.agents 必须准确覆盖标准或社区岗位")

    agent_selectors = {
        agent_id: _selectors_from_entry(entry, f"section_map.agents.{agent_id}")
        for agent_id, entry in agents.items()
    }
    return public_selectors, agent_selectors


def _resolve_selectors(
    selectors: list[str | dict[str, str]],
    headings: list[str],
    location: str,
) -> list[str]:
    resolved: list[str] = []
    for selector in selectors:
        if isinstance(selector, str):
            match_kind = "exact"
            value = _normalize_heading(selector)
        else:
            match_kind = selector["match"]
            value = _normalize_heading(selector["value"])

        if match_kind == "exact":
            matches = [heading for heading in headings if heading == value]
        else:
            matches = [heading for heading in headings if value in heading]

        if not matches:
            raise _error(f"{location} 引用的标题不存在：{value}")
        if len(matches) > 1:
            raise _error(f"{location} 的标题选择器存在歧义：{value} -> {matches}")
        if matches[0] in resolved:
            raise _error(f"{location} 重复引用标题：{matches[0]}")
        resolved.append(matches[0])
    return resolved


def _resolve_section_map(
    section_map: dict, headings: list[str]
) -> tuple[list[str], dict[str, list[str]]]:
    public_selectors, agent_selectors = _validate_section_map(section_map)
    public_headings = _resolve_selectors(
        public_selectors, headings, "section_map.public_contract"
    )
    agent_headings = {
        agent_id: _resolve_selectors(
            selectors, headings, f"section_map.agents.{agent_id}"
        )
        for agent_id, selectors in agent_selectors.items()
    }
    return public_headings, agent_headings


def _pack_digest_payload(pack: dict) -> dict:
    return {
        "public_headings": pack["public_headings"],
        "agent_headings": pack["agent_headings"],
        "section_headings": pack["section_headings"],
        "sections": pack["sections"],
        "content": pack["content"],
    }


def _snapshot_digest_payload(snapshot: dict) -> dict:
    return {
        "schema_version": snapshot["schema_version"],
        "version": snapshot["version"],
        "source_sha256": snapshot["source_sha256"],
        "section_hashes": snapshot["section_hashes"],
        "agent_rule_packs": snapshot["agent_rule_packs"],
    }


def _build_snapshot(source_path: Path, source_bytes: bytes, section_map: dict) -> dict:
    try:
        text = source_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise _error(f"正式工作流不是有效的 UTF-8 文本：{source_path}") from exc

    text = neutralize_workflow_text(text.replace("\r\n", "\n").replace("\r", "\n"))
    parsed = parse_workflow_document(text)
    section_order = parsed["section_order"]
    sections = parsed["sections"]
    public_headings, agent_headings = _resolve_section_map(section_map, section_order)

    mapped_heading_set = {
        *public_headings,
        *(heading for headings in agent_headings.values() for heading in headings),
    }
    section_hashes = {
        heading: _sha256_text(sections[heading]["text"])
        for heading in section_order
        if heading in mapped_heading_set
    }
    agent_rule_packs: dict[str, dict] = {}
    for agent_id in AGENT_ORDER:
        if agent_id not in agent_headings:
            continue
        own_headings = agent_headings[agent_id]
        combined_headings = list(dict.fromkeys([*public_headings, *own_headings]))
        sliced_sections = {
            heading: sections[heading]["text"] for heading in combined_headings
        }
        pack = {
            "public_headings": list(public_headings),
            "agent_headings": list(own_headings),
            "section_headings": combined_headings,
            "sections": sliced_sections,
            "content": "\n\n".join(sliced_sections.values()),
        }
        pack["digest"] = _sha256_json(_pack_digest_payload(pack))
        agent_rule_packs[agent_id] = pack

    snapshot = {
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "source_path": str(source_path),
        "version": parsed["version"],
        "source_sha256": _sha256_text(text),
        "section_hashes": section_hashes,
        "agent_rule_packs": agent_rule_packs,
        "source": "current",
    }
    snapshot["digest"] = _sha256_json(_snapshot_digest_payload(snapshot))
    return snapshot


def _atomic_write_json(path: Path, document: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(
        document,
        ensure_ascii=False,
        sort_keys=True,
        indent=2,
        allow_nan=False,
    ) + "\n"
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as file:
            file.write(serialized)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary_path, path)
    except Exception:
        try:
            os.close(descriptor)
        except OSError:
            pass
        temporary_path.unlink(missing_ok=True)
        raise


def _persist_snapshot(
    snapshot: dict,
    last_known_good_path: Path | None,
    history_dir: Path | None,
) -> None:
    try:
        if history_dir is not None:
            history_path = Path(history_dir) / f"{snapshot['digest']}.json"
            _atomic_write_json(history_path, snapshot)
        if last_known_good_path is not None:
            _atomic_write_json(Path(last_known_good_path), snapshot)
    except OSError as exc:
        raise _error(f"无法原子写入稳定快照：{exc}") from exc


def _paths_alias(left: Path, right: Path) -> bool:
    resolved_left = Path(left).expanduser().resolve(strict=False)
    resolved_right = Path(right).expanduser().resolve(strict=False)
    if resolved_left == resolved_right:
        return True
    try:
        return os.path.samefile(resolved_left, resolved_right)
    except OSError:
        return False


def _validate_last_known_good_path(
    source_path: Path, last_known_good_path: Path | None
) -> None:
    if last_known_good_path is not None and _paths_alias(
        source_path, Path(last_known_good_path)
    ):
        raise _error("last-known-good 路径不得与正式工作流源文件指向同一文件")


def _validate_output_paths(
    source_path: Path,
    snapshot: dict,
    last_known_good_path: Path | None,
    history_dir: Path | None,
) -> None:
    _validate_last_known_good_path(source_path, last_known_good_path)
    if history_dir is None:
        return
    history_path = Path(history_dir) / f"{snapshot['digest']}.json"
    if _paths_alias(source_path, history_path):
        raise _error("历史快照目标不得与正式工作流源文件指向同一文件")


def compile_workflow_snapshot(
    source_path: Path,
    section_map: dict,
    *,
    last_known_good_path: Path | None = None,
    history_dir: Path | None = None,
) -> dict:
    resolved_source_path = Path(source_path).expanduser().resolve()
    try:
        source_bytes = resolved_source_path.read_bytes()
    except OSError as exc:
        raise _error(f"无法只读读取正式工作流：{resolved_source_path}（{exc}）") from exc

    snapshot = _build_snapshot(resolved_source_path, source_bytes, section_map)
    _validate_snapshot(snapshot)
    _validate_output_paths(
        resolved_source_path,
        snapshot,
        last_known_good_path,
        history_dir,
    )
    _persist_snapshot(snapshot, last_known_good_path, history_dir)
    return snapshot


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _error(f"JSON 包含重复键：{key}")
        result[key] = value
    return result


def _reject_nonfinite_number(value: str) -> None:
    raise _error(f"JSON 不允许非有限数值：{value}")


def _validate_sha256(value: Any, location: str) -> None:
    if not isinstance(value, str) or _SHA256_PATTERN.fullmatch(value) is None:
        raise _error(f"{location} 必须是 64 位小写 SHA-256")


def _validate_string_list(value: Any, location: str, *, allow_empty: bool) -> None:
    if not isinstance(value, list) or (not allow_empty and not value):
        raise _error(f"{location} 必须是{'数组' if allow_empty else '非空数组'}")
    if any(not isinstance(item, str) or not item.strip() for item in value):
        raise _error(f"{location} 只能包含非空字符串")
    if len(value) != len(set(value)):
        raise _error(f"{location} 不得包含重复项")


def _validate_snapshot(snapshot: Any) -> None:
    if not isinstance(snapshot, dict):
        raise _error("快照顶层必须是对象")
    required_fields = {
        "schema_version",
        "source_path",
        "version",
        "source_sha256",
        "section_hashes",
        "agent_rule_packs",
        "digest",
        "source",
    }
    allowed_fields = required_fields | {"warning"}
    if set(snapshot) != required_fields and not (
        set(snapshot) == allowed_fields and "warning" in snapshot
    ):
        missing = sorted(required_fields - set(snapshot))
        extra = sorted(set(snapshot) - allowed_fields)
        raise _error(f"快照字段不完整；缺少 {missing}，多出 {extra}")
    if type(snapshot["schema_version"]) is not int or snapshot["schema_version"] != 1:
        raise _error("不支持的快照结构版本")
    _require_nonempty_text(snapshot["source_path"], "source_path")
    version = _require_nonempty_text(snapshot["version"], "version")
    if re.fullmatch(r"v[0-9]+(?:\.[0-9]+)*", version) is None:
        raise _error("version 格式无效")
    _validate_sha256(snapshot["source_sha256"], "source_sha256")
    _validate_sha256(snapshot["digest"], "digest")
    if snapshot["source"] not in {"current", "last_known_good"}:
        raise _error("source 只能是 current 或 last_known_good")
    if "warning" in snapshot:
        _require_nonempty_text(snapshot["warning"], "warning")

    section_hashes = snapshot["section_hashes"]
    if not isinstance(section_hashes, dict) or not section_hashes:
        raise _error("section_hashes 必须是非空对象")
    for heading, digest in section_hashes.items():
        _require_nonempty_text(heading, "section_hashes 标题")
        _validate_sha256(digest, f"section_hashes.{heading}")

    packs = snapshot["agent_rule_packs"]
    if not isinstance(packs, dict) or not packs:
        raise _error("agent_rule_packs 必须是非空对象")
    pack_ids = set(packs)
    if pack_ids not in (EXPECTED_AGENT_IDS, COMMUNITY_AGENT_IDS):
        raise _error("agent_rule_packs 必须准确覆盖标准或社区岗位")
    pack_fields = {
        "public_headings",
        "agent_headings",
        "section_headings",
        "sections",
        "content",
        "digest",
    }
    referenced_headings: set[str] = set()
    for agent_id, pack in packs.items():
        if not isinstance(pack, dict) or set(pack) != pack_fields:
            raise _error(f"岗位 {agent_id} 的规则包结构无效")
        _validate_string_list(
            pack["public_headings"], f"{agent_id}.public_headings", allow_empty=False
        )
        _validate_string_list(
            pack["agent_headings"], f"{agent_id}.agent_headings", allow_empty=False
        )
        _validate_string_list(
            pack["section_headings"], f"{agent_id}.section_headings", allow_empty=False
        )
        expected_headings = list(
            dict.fromkeys([*pack["public_headings"], *pack["agent_headings"]])
        )
        if pack["section_headings"] != expected_headings:
            raise _error(f"岗位 {agent_id} 的章节顺序与公共/岗位规则不一致")
        referenced_headings.update(pack["section_headings"])
        sections = pack["sections"]
        if not isinstance(sections, dict) or set(sections) != set(pack["section_headings"]):
            raise _error(f"岗位 {agent_id} 的规则切片与标题列表不一致")
        for heading, section_text in sections.items():
            _require_nonempty_text(section_text, f"{agent_id}.sections.{heading}")
            if section_hashes.get(heading) != _sha256_text(section_text):
                raise _error(f"岗位 {agent_id} 的章节摘要不匹配：{heading}")
        expected_content = "\n\n".join(
            sections[heading] for heading in pack["section_headings"]
        )
        if pack["content"] != expected_content:
            raise _error(f"岗位 {agent_id} 的规则包正文不匹配")
        _validate_sha256(pack["digest"], f"{agent_id}.digest")
        if pack["digest"] != _sha256_json(_pack_digest_payload(pack)):
            raise _error(f"岗位 {agent_id} 的规则包摘要不匹配")

    section_heading_set = set(section_hashes)
    if section_heading_set != referenced_headings:
        missing = sorted(referenced_headings - section_heading_set)
        extra = sorted(section_heading_set - referenced_headings)
        raise _error(
            f"section_hashes 必须与全部规则包引用章节完全一致；缺少 {missing}，多出 {extra}"
        )

    expected_digest = _sha256_json(_snapshot_digest_payload(snapshot))
    if snapshot["digest"] != expected_digest:
        raise _error("快照摘要不匹配，文件可能已损坏或被篡改")


def load_workflow_snapshot(path: Path) -> dict:
    snapshot_path = Path(path).expanduser().resolve()
    try:
        text = snapshot_path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise _error(f"无法读取快照：{snapshot_path}（{exc}）") from exc
    except UnicodeError as exc:
        raise _error(f"快照不是有效的 UTF-8 文本：{snapshot_path}") from exc

    try:
        snapshot = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_nonfinite_number,
        )
    except json.JSONDecodeError as exc:
        raise _error(f"快照 JSON 无效：{snapshot_path}（第 {exc.lineno} 行）") from exc
    _validate_snapshot(snapshot)
    return snapshot


def validate_workflow_snapshot(snapshot: dict) -> None:
    _validate_snapshot(deepcopy(snapshot))


def _load_last_known_good(path: Path | None) -> tuple[dict | None, str | None]:
    if path is None:
        return None, "未配置 last-known-good 路径"
    try:
        return load_workflow_snapshot(path), None
    except ValueError as exc:
        return None, str(exc)


def _fallback_snapshot(snapshot: dict, warning: str) -> dict:
    fallback = deepcopy(snapshot)
    fallback["source"] = "last_known_good"
    fallback["warning"] = warning
    _validate_snapshot(fallback)
    return fallback


def resolve_workflow_snapshot(
    source_path: Path,
    section_map: dict,
    last_known_good_path: Path | None,
    history_dir: Path | None,
) -> dict:
    resolved_source_path = Path(source_path).expanduser().resolve(strict=False)
    _validate_section_map(section_map)
    _validate_last_known_good_path(resolved_source_path, last_known_good_path)
    stable_snapshot, stable_error = _load_last_known_good(last_known_good_path)
    try:
        current = compile_workflow_snapshot(resolved_source_path, section_map)
    except ValueError as current_error:
        if stable_snapshot is not None:
            _validate_output_paths(
                resolved_source_path,
                stable_snapshot,
                last_known_good_path,
                history_dir,
            )
            return _fallback_snapshot(
                stable_snapshot,
                f"当前正式工作流编译失败，已回退 last-known-good：{current_error}",
            )
        raise _error(
            "无法启用正式工作流："
            f"当前源编译失败（{current_error}）；没有合法 last-known-good（{stable_error}）"
        ) from current_error

    _validate_output_paths(
        resolved_source_path,
        current,
        last_known_good_path,
        history_dir,
    )

    if (
        stable_snapshot is not None
        and current["version"] == stable_snapshot["version"]
        and current["source_sha256"] != stable_snapshot["source_sha256"]
    ):
        return _fallback_snapshot(
            stable_snapshot,
            "检测到正式工作流内容变化但版本未提升，拒绝启用当前内容，"
            "已回退 last-known-good。",
        )

    _persist_snapshot(current, last_known_good_path, history_dir)
    return current


def compare_workflow_snapshots(old: dict, new: dict, section_map: dict) -> dict:
    _validate_snapshot(old)
    _validate_snapshot(new)
    all_headings = sorted(set(old["section_hashes"]) | set(new["section_hashes"]))
    changed_sections = [
        heading
        for heading in all_headings
        if old["section_hashes"].get(heading) != new["section_hashes"].get(heading)
    ]
    public_headings, agent_headings = _resolve_section_map(section_map, all_headings)
    changed_set = set(changed_sections)
    public_changed = bool(changed_set & set(public_headings))

    directly_affected = {
        agent_id
        for agent_id, headings in agent_headings.items()
        if public_changed or bool(changed_set & set(headings))
    }
    affected_agents = [
        agent_id for agent_id in AGENT_ORDER if agent_id in directly_affected
    ]

    downstream_agents: list[str] = []
    for agent_id in affected_agents:
        for downstream_agent in DOWNSTREAM_MATRIX[agent_id]:
            if downstream_agent in agent_headings and downstream_agent not in downstream_agents:
                downstream_agents.append(downstream_agent)

    return {
        "old_digest": old["digest"],
        "new_digest": new["digest"],
        "changed_sections": changed_sections,
        "affected_agents": affected_agents,
        "downstream_agents": downstream_agents,
    }
