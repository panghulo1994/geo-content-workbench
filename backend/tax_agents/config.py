from __future__ import annotations

import json
from pathlib import Path
from typing import Any


EXPECTED_AGENT_IDS = frozenset(
    {
        "orchestrator",
        "topic_knowledge",
        "fact_checker",
        "draft_writer",
        "platform_editor",
        "media_producer",
        "quality_reviewer",
        "publishing_operator",
        "data_analyst",
    }
)

EXPECTED_STAGE_ORDER = (
    "intake",
    "topic_research",
    "topic_gate",
    "fact_check",
    "fact_gate",
    "outline",
    "outline_gate",
    "draft",
    "draft_gate",
    "platform_adaptation",
    "copy_review",
    "media_production",
    "media_review",
    "prefill_gate",
    "safe_fill",
    "fill_verify",
    "manual_publish_gate",
    "first_comment_gate",
    "first_comment_fill",
    "first_comment_publish_gate",
    "data_review",
    "complete",
)
LEGACY_COMMUNITY_STAGE_ORDER = (
    "intake", "topic_research", "topic_gate", "fact_check", "fact_gate",
    "outline", "outline_gate", "draft", "draft_gate", "platform_adaptation",
    "copy_review", "media_production", "media_review", "prefill_gate",
    "manual_handoff", "manual_publish_gate", "self_review_gate", "data_review", "complete",
)
COMMUNITY_STAGE_ORDER = tuple(
    stage for stage in LEGACY_COMMUNITY_STAGE_ORDER
    if stage not in {"media_production", "media_review"}
)
COMMUNITY_AGENT_IDS = EXPECTED_AGENT_IDS - {"media_producer"}
EXPECTED_STAGE_IDS = frozenset(EXPECTED_STAGE_ORDER)
EXPRESS_STAGE_ORDER = EXPECTED_STAGE_ORDER
SUPPORTED_WORKFLOW_MODES = {
    "standard": EXPECTED_STAGE_ORDER,
    "express": EXPRESS_STAGE_ORDER,
    "custom": EXPECTED_STAGE_ORDER,
    "community": COMMUNITY_STAGE_ORDER,
}
SUPPORTED_WORKFLOW_MODE_IDS = frozenset(SUPPORTED_WORKFLOW_MODES)
EXPRESS_REQUIRED_MANUAL_GATES = frozenset({"manual_publish_gate"})
EXPRESS_AUTO_SKIP_GATES = frozenset(
    {
        "topic_gate",
        "fact_gate",
        "outline_gate",
        "draft_gate",
        "prefill_gate",
        "first_comment_gate",
        "first_comment_publish_gate",
    }
)


def skip_gates_for_mode(
    workflow_mode: str, skip_gates: list[str] | tuple[str, ...] | None = None
) -> frozenset[str]:
    """Return gates this mode may auto-approve. Never includes manual_publish_gate."""
    if workflow_mode == "express":
        return EXPRESS_AUTO_SKIP_GATES
    if workflow_mode == "community":
        return frozenset()
    if workflow_mode != "custom":
        return frozenset()
    requested = []
    for gate in skip_gates or ():
        if not isinstance(gate, str) or not gate.strip():
            raise ValueError("skip_gates 必须是门禁 id 字符串列表")
        requested.append(gate.strip())
    illegal = [
        gate
        for gate in requested
        if gate == "manual_publish_gate" or gate not in EXPRESS_AUTO_SKIP_GATES
    ]
    if illegal:
        raise ValueError(f"自定义模式不能跳过：{illegal}")
    return frozenset(requested)


# 自评/首评节点补齐前的历史阶段表，仅用于旧任务快照回放。
LEGACY_STAGE_ORDER_WITHOUT_FIRST_COMMENT = (
    "intake",
    "topic_research",
    "topic_gate",
    "fact_check",
    "fact_gate",
    "outline",
    "outline_gate",
    "draft",
    "draft_gate",
    "platform_adaptation",
    "copy_review",
    "media_production",
    "media_review",
    "prefill_gate",
    "safe_fill",
    "fill_verify",
    "manual_publish_gate",
    "data_review",
    "complete",
)
# 首评发布确认门禁补齐前的历史阶段表。
LEGACY_STAGE_ORDER_WITHOUT_PUBLISH_GATE = (
    "intake",
    "topic_research",
    "topic_gate",
    "fact_check",
    "fact_gate",
    "outline",
    "outline_gate",
    "draft",
    "draft_gate",
    "platform_adaptation",
    "copy_review",
    "media_production",
    "media_review",
    "prefill_gate",
    "safe_fill",
    "fill_verify",
    "manual_publish_gate",
    "first_comment_gate",
    "first_comment_fill",
    "data_review",
    "complete",
)
LEGACY_STAGE_ORDERS = frozenset(
    {
        LEGACY_STAGE_ORDER_WITHOUT_FIRST_COMMENT,
        LEGACY_STAGE_ORDER_WITHOUT_PUBLISH_GATE,
    }
)

REQUIRED_MANUAL_GATES = frozenset(
    {
        "prefill_gate",
        "manual_publish_gate",
        "first_comment_gate",
        "first_comment_publish_gate",
    }
)
COMMUNITY_REQUIRED_MANUAL_GATES = frozenset(
    {"prefill_gate", "manual_publish_gate", "self_review_gate"}
)
COMMUNITY_AGENT_OVERRIDES = frozenset({"publishing_operator", "data_analyst"})
COMMUNITY_EXCLUDED_ACTIONS = frozenset({"prepare_media_plan", "prepare_asset_brief", "review_media"})
COMMUNITY_FORBIDDEN_ARTIFACTS = frozenset(
    {
        "filled_draft", "fill_verification", "first_comment_package",
        "first_comment_receipt", "first_comment_publish_receipt",
    }
)
LEGACY_MANUAL_GATES = frozenset(
    {
        "topic_gate",
        "fact_gate",
        "outline_gate",
        "draft_gate",
        "prefill_gate",
        "manual_publish_gate",
    }
)

REQUIRED_AGENT_FIELDS = frozenset(
    {
        "id",
        "name",
        "mission",
        "responsibilities",
        "forbidden",
        "workflow_sections",
        "tools",
        "input_schema",
        "output_schema",
        "model_policy",
        "failure_route",
    }
)

AGENT_PACKAGE_FIELDS = frozenset({"version", "stages"})
REQUIRED_STAGE_PROFILE_FIELDS = frozenset(
    {
        "stage_id",
        "version",
        "instructions",
        "tools",
        "input_schema",
        "output_schema",
        "model_policy",
    }
)

REQUIRED_STAGE_FIELDS = frozenset(
    {
        "id",
        "name",
        "owner",
        "kind",
        "requires",
        "produces",
        "on_success",
        "on_failure",
        "max_attempts",
    }
)

PUBLISHING_OPERATOR_ACTIONS = frozenset(
    {"preflight", "probe", "fill", "verify", "mark_status", "comment_draft"}
)

BANNED_ACTION_TOKENS = (
    "publish",
    "submit",
    "send",
    "post",
    "release",
    "dispatch",
    "upload",
    "push",
    "share",
    "deliver",
    "transmit",
    "发布",
    "提交",
    "发送",
    "投稿",
    "推送",
    "外发",
    "上线",
    "发表",
)
ALLOWED_STAGE_KINDS = frozenset({"agent", "gate", "tool", "terminal"})
ALLOWED_JSON_SCHEMA_TYPES = frozenset(
    {"object", "array", "string", "number", "integer", "boolean", "null"}
)


def _error(message: str) -> ValueError:
    return ValueError(f"配置错误：{message}")


def _read_json(path: Path) -> Any:
    if not path.is_file():
        raise _error(f"缺少配置文件：{path}")

    try:
        with path.open("r", encoding="utf-8") as file:
            return json.load(
                file,
                object_pairs_hook=_reject_duplicate_keys,
                parse_constant=_reject_nonfinite_number,
            )
    except json.JSONDecodeError as exc:
        raise _error(f"JSON 格式无效：{path}（第 {exc.lineno} 行）") from exc
    except UnicodeError as exc:
        raise _error(f"配置文件不是有效的 UTF-8 文本：{path}") from exc
    except OSError as exc:
        raise _error(f"无法读取配置文件：{path}（{exc}）") from exc


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _error(f"JSON 包含重复键：{key}")
        result[key] = value
    return result


def _reject_nonfinite_number(value: str) -> None:
    raise _error(f"JSON 不允许非有限数值：{value}")


def _config_directory(base_dir: Path | None) -> Path:
    project_root = (
        Path(base_dir).expanduser().resolve()
        if base_dir is not None
        else Path(__file__).resolve().parents[1]
    )
    config_dir = project_root if project_root.name == "config" else project_root / "config"
    if not config_dir.is_dir():
        raise _error(f"未找到配置目录：{config_dir}")
    return config_dir


def _aggregate_stage_schema(
    profiles: list[dict[str, Any]], schema_name: str, agent_id: str
) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    common_required: set[str] | None = None
    for profile in profiles:
        schema = profile.get(schema_name)
        if not isinstance(schema, dict):
            raise _error(
                f"岗位 {agent_id} 阶段 {profile.get('stage_id')} 缺少 {schema_name}"
            )
        stage_properties = schema.get("properties")
        stage_required = schema.get("required")
        if not isinstance(stage_properties, dict) or not isinstance(stage_required, list):
            raise _error(
                f"岗位 {agent_id} 阶段 {profile.get('stage_id')}.{schema_name} 结构无效"
            )
        for artifact_type, definition in stage_properties.items():
            if artifact_type in properties and properties[artifact_type] != definition:
                raise _error(
                    f"岗位 {agent_id} 的 artifact {artifact_type} 在不同阶段 schema 不一致"
                )
            properties[artifact_type] = definition
        required_set = set(stage_required)
        common_required = (
            required_set
            if common_required is None
            else common_required & required_set
        )
    return {
        "type": "object",
        "required": sorted(common_required or set()),
        "properties": properties,
    }


def _load_agent_package(package_dir: Path) -> dict[str, Any]:
    card_path = package_dir / "agent.json"
    card = _read_json(card_path)
    if not isinstance(card, dict):
        raise _error(f"岗位卡必须是对象：{card_path}")
    agent_id = card.get("id", package_dir.name)
    if not isinstance(agent_id, str) or not agent_id.strip():
        raise _error(f"岗位卡 id 必须是非空字符串：{card_path}")
    if agent_id != package_dir.name:
        raise _error(f"岗位 {agent_id} 的目录名必须与 id 一致")
    reserved = {"stages", "input_schema", "output_schema"} & set(card)
    if reserved:
        raise _error(
            f"岗位 {agent_id}.agent.json 不得声明由系统汇总的字段：{sorted(reserved)}"
        )

    stages_dir = package_dir / "stages"
    if not stages_dir.is_dir():
        raise _error(f"岗位 {agent_id} 缺少 stages 目录")
    profile_paths = sorted(stages_dir.glob("*.json"))
    if not profile_paths:
        raise _error(f"岗位 {agent_id} 的 stages 目录为空")

    profiles: dict[str, dict[str, Any]] = {}
    for profile_path in profile_paths:
        profile = _read_json(profile_path)
        if not isinstance(profile, dict):
            raise _error(f"阶段配置必须是对象：{profile_path}")
        stage_id = profile.get("stage_id", profile_path.stem)
        if not isinstance(stage_id, str) or not stage_id.strip():
            raise _error(f"阶段配置 stage_id 必须是非空字符串：{profile_path}")
        if stage_id != profile_path.stem:
            raise _error(f"阶段 {stage_id} 的文件名必须与 stage_id 一致")
        if stage_id in profiles:
            raise _error(f"岗位 {agent_id} 的阶段配置重复：{stage_id}")
        profiles[stage_id] = profile

    compiled = dict(card)
    compiled["stages"] = profiles
    profile_list = list(profiles.values())
    compiled["input_schema"] = _aggregate_stage_schema(
        profile_list, "input_schema", agent_id
    )
    compiled["output_schema"] = _aggregate_stage_schema(
        profile_list, "output_schema", agent_id
    )
    return compiled


def _load_agents(agents_dir: Path, *, skip: frozenset[str] = frozenset()) -> dict[str, Any]:
    package_dirs = sorted(path for path in agents_dir.iterdir() if path.is_dir())
    legacy_files = sorted(agents_dir.glob("*.json"))
    if package_dirs and legacy_files:
        raise _error("岗位配置不得同时使用目录式智能体包和平铺 JSON")
    if not package_dirs and not legacy_files:
        raise _error(f"岗位配置目录为空：{agents_dir}")

    agents: dict[str, Any] = {}
    if package_dirs:
        cards = [_load_agent_package(path) for path in package_dirs if path.name not in skip]
    else:
        cards = []
        for path in legacy_files:
            card = _read_json(path)
            if not isinstance(card, dict):
                raise _error(f"岗位卡必须是对象：{path}")
            cards.append(card)

    for card in cards:
        agent_id = card.get("id")
        if not isinstance(agent_id, str) or not agent_id.strip():
            raise _error("岗位卡 id 必须是非空字符串")
        if agent_id in skip:
            continue
        if agent_id in agents:
            raise _error(f"岗位 id 重复：{agent_id}")
        agents[agent_id] = card
    return agents


def _community_tools(tools: Any) -> dict:
    if not isinstance(tools, dict):
        return tools
    catalog = []
    for tool in tools.get("catalog", []):
        if not isinstance(tool, dict):
            catalog.append(tool)
            continue
        actions = [
            action
            for action in tool.get("actions", [])
            if action not in PUBLISHING_OPERATOR_ACTIONS | COMMUNITY_EXCLUDED_ACTIONS
        ]
        if actions:
            catalog.append({**tool, "actions": actions})
    catalog.append({"id": "manual_handoff", "actions": ["manual_handoff"]})
    descriptions = {
        key: value
        for key, value in tools.get("descriptions", {}).items()
        if key != "comment_draft"
    }
    return {
        **tools,
        "catalog": catalog,
        "whitelist": [
            action
            for action in tools.get("whitelist", [])
            if action not in PUBLISHING_OPERATOR_ACTIONS | COMMUNITY_EXCLUDED_ACTIONS
        ] + ["manual_handoff"],
        "descriptions": descriptions,
    }


def load_project_config(
    base_dir: Path | None = None, *, workflow_variant: str = "standard"
) -> dict:
    if workflow_variant not in {"standard", "community"}:
        raise _error(f"不支持的 workflow_variant：{workflow_variant!r}")
    config_dir = _config_directory(base_dir)
    agents_dir = config_dir / "agents"
    if not agents_dir.is_dir():
        raise _error(f"未找到岗位配置目录：{agents_dir}")

    workflow_dir = config_dir / "workflow"
    if workflow_variant == "community":
        workflow_dir = workflow_dir / "community"
        override_dir = workflow_dir / "agents"
        if not override_dir.is_dir():
            raise _error(f"未找到社区岗位覆盖目录：{override_dir}")
        overrides = _load_agents(override_dir)
        if set(overrides) != COMMUNITY_AGENT_OVERRIDES:
            missing = sorted(COMMUNITY_AGENT_OVERRIDES - set(overrides))
            extra = sorted(set(overrides) - COMMUNITY_AGENT_OVERRIDES)
            raise _error(f"社区岗位覆盖不完整；缺少 {missing}，多出 {extra}")
        agents = _load_agents(agents_dir, skip=COMMUNITY_AGENT_OVERRIDES | {"media_producer"})
        quality = agents.get("quality_reviewer")
        if quality is not None:
            copy_profile = quality["stages"]["copy_review"]
            agents["quality_reviewer"] = {
                **quality,
                "mission": "核对文案的事实、表达、一致性和交付风险。",
                "responsibilities": ["检查事实、引用和表达一致性", "给出可定位的退回原因"],
                "tools": list(copy_profile["tools"]),
                "model_policy": {**quality["model_policy"], "strategy": "copy_review"},
                "stages": {"copy_review": copy_profile},
                "input_schema": copy_profile["input_schema"],
                "output_schema": copy_profile["output_schema"],
            }
        agents.update(overrides)
    else:
        agents = _load_agents(agents_dir)

    stages_document = _read_json(workflow_dir / "stages.json")
    gates_document = _read_json(workflow_dir / "gates.json")
    if not isinstance(stages_document, dict):
        raise _error("stages.json 顶层必须是对象")
    if not isinstance(gates_document, dict):
        raise _error("gates.json 顶层必须是对象")

    config = {
        "agents": agents,
        "workflow": {
            "stage_order": stages_document.get("stage_order"),
            "initial_inputs": stages_document.get("initial_inputs"),
            "artifact_catalog": stages_document.get("artifact_catalog"),
            "stages": stages_document.get("stages"),
            "gates": gates_document.get("gates"),
            "section_map": _read_json(workflow_dir / "section_map.json"),
        },
        "tools": _read_json(config_dir / "tools.json"),
        "policies": _read_json(config_dir / "policies.json"),
    }
    if workflow_variant == "community":
        config["workflow_variant"] = "community"
        config["tools"] = _community_tools(config["tools"])
    validate_project_config(config, workflow_variant=workflow_variant)
    return config


def _require_nonempty_text(value: Any, location: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise _error(f"{location} 必须是非空字符串")


def _require_string_list(value: Any, location: str, *, allow_empty: bool) -> None:
    if not isinstance(value, list) or (not allow_empty and not value):
        suffix = "数组" if allow_empty else "非空数组"
        raise _error(f"{location} 必须是{suffix}")
    if any(not isinstance(item, str) or not item.strip() for item in value):
        raise _error(f"{location} 只能包含非空字符串")


def _contains_dangerous_token(action: str) -> bool:
    lowered = action.casefold()
    return any(token in lowered for token in BANNED_ACTION_TOKENS)


def _validate_agents(agents: Any, expected_ids: frozenset[str]) -> dict[str, dict]:
    if not isinstance(agents, dict):
        raise _error("agents 必须是对象")
    if set(agents) != expected_ids:
        missing = sorted(expected_ids - set(agents))
        extra = sorted(set(agents) - expected_ids)
        raise _error(f"岗位与工作流不一致；缺少 {missing}，多出 {extra}")

    for agent_id, card in agents.items():
        if not isinstance(card, dict):
            raise _error(f"岗位 {agent_id} 的岗位卡必须是对象")
        missing_fields = REQUIRED_AGENT_FIELDS - set(card)
        if missing_fields:
            raise _error(f"岗位 {agent_id} 缺少字段：{sorted(missing_fields)}")
        if card["id"] != agent_id:
            raise _error(f"岗位 {agent_id} 的 id 与配置键不一致")
        _require_nonempty_text(card["name"], f"岗位 {agent_id}.name")
        _require_nonempty_text(card["mission"], f"岗位 {agent_id}.mission")
        _require_nonempty_text(card["failure_route"], f"岗位 {agent_id}.failure_route")
        _require_string_list(
            card["responsibilities"], f"岗位 {agent_id}.responsibilities", allow_empty=False
        )
        _require_string_list(card["forbidden"], f"岗位 {agent_id}.forbidden", allow_empty=False)
        _require_string_list(
            card["workflow_sections"], f"岗位 {agent_id}.workflow_sections", allow_empty=False
        )
        _require_string_list(card["tools"], f"岗位 {agent_id}.tools", allow_empty=True)
        if len(card["tools"]) != len(set(card["tools"])):
            raise _error(f"岗位 {agent_id}.tools 不得包含重复项")
        for field in ("input_schema", "output_schema", "model_policy"):
            if not isinstance(card[field], dict):
                raise _error(f"岗位 {agent_id}.{field} 必须是对象")
        if card["model_policy"].get("live_tools") is not False:
            raise _error(f"岗位 {agent_id}.model_policy 不得启用 live_tools")
        package_fields = AGENT_PACKAGE_FIELDS & set(card)
        if package_fields and package_fields != AGENT_PACKAGE_FIELDS:
            missing = sorted(AGENT_PACKAGE_FIELDS - package_fields)
            raise _error(f"岗位 {agent_id} 的智能体包字段不完整；缺少 {missing}")
        if package_fields:
            _require_nonempty_text(card["version"], f"岗位 {agent_id}.version")
            if not isinstance(card["stages"], dict) or not card["stages"]:
                raise _error(f"岗位 {agent_id}.stages 必须是非空对象")
    return agents


def _validate_stages(
    workflow: dict,
    agents: dict[str, dict],
    *,
    allow_legacy_stage_orders: bool = False,
    workflow_variant: str = "standard",
) -> tuple[list[dict], set[str]]:
    stages = workflow.get("stages")
    stage_order = workflow.get("stage_order")
    _require_string_list(stage_order, "workflow.stage_order", allow_empty=False)
    ordered = tuple(stage_order)
    supported_orders = (
        {COMMUNITY_STAGE_ORDER}
        if workflow_variant == "community"
        else {
            stage_order
            for mode, stage_order in SUPPORTED_WORKFLOW_MODES.items()
            if mode != "community"
        }
    )
    allow_legacy = (
        workflow_variant == "standard"
        and allow_legacy_stage_orders
        and ordered in LEGACY_STAGE_ORDERS
    ) or (
        workflow_variant == "community"
        and allow_legacy_stage_orders
        and ordered == LEGACY_COMMUNITY_STAGE_ORDER
    )
    if ordered not in supported_orders and not allow_legacy:
        if workflow_variant == "community":
            raise _error("community workflow.stage_order 不符合社区工作流顺序")
        raise _error(
            f"workflow.stage_order 必须属于 {sorted(SUPPORTED_WORKFLOW_MODES)}"
        )
    if not isinstance(stages, list) or not stages:
        raise _error("workflow.stages 必须是非空数组")
    if any(not isinstance(stage, dict) for stage in stages):
        raise _error("每个工作流阶段都必须是对象")

    stage_ids = [stage.get("id") for stage in stages]
    if any(not isinstance(stage_id, str) or not stage_id for stage_id in stage_ids):
        raise _error("每个工作流阶段都必须有非空 id")
    if len(stage_ids) != len(set(stage_ids)):
        raise _error("工作流阶段 id 不得重复")
    expected_ids = set(ordered)
    if set(stage_ids) != expected_ids:
        missing = sorted(expected_ids - set(stage_ids))
        extra = sorted(set(stage_ids) - expected_ids)
        raise _error(f"工作流阶段不完整；缺少 {missing}，多出 {extra}")
    if stage_ids != stage_order:
        raise _error("stages 必须按 stage_order 的固定顺序配置")

    stage_id_set = set(stage_ids)
    valid_owners = set(agents) | {"human", "system"}
    for index, stage in enumerate(stages):
        stage_id = stage["id"]
        missing_fields = REQUIRED_STAGE_FIELDS - set(stage)
        if missing_fields:
            raise _error(f"阶段 {stage_id} 缺少字段：{sorted(missing_fields)}")
        _require_nonempty_text(stage["name"], f"阶段 {stage_id}.name")
        _require_nonempty_text(stage["owner"], f"阶段 {stage_id}.owner")
        if stage["owner"] not in valid_owners:
            raise _error(f"阶段 {stage_id} 引用了未知 owner：{stage['owner']}")
        _require_nonempty_text(stage["kind"], f"阶段 {stage_id}.kind")
        if stage["kind"] not in ALLOWED_STAGE_KINDS:
            raise _error(f"阶段 {stage_id}.kind 无效：{stage['kind']}")
        _require_string_list(stage["requires"], f"阶段 {stage_id}.requires", allow_empty=True)
        _require_string_list(stage["produces"], f"阶段 {stage_id}.produces", allow_empty=True)
        for transition_name in ("on_success", "on_failure"):
            target = stage[transition_name]
            if target is not None:
                _require_nonempty_text(target, f"阶段 {stage_id}.{transition_name}")
                if target not in stage_id_set:
                    raise _error(f"阶段 {stage_id}.{transition_name} 指向未知阶段：{target}")
        expected_success = stage_order[index + 1] if index + 1 < len(stage_order) else None
        if stage["on_success"] != expected_success:
            raise _error(
                f"阶段 {stage_id}.on_success 必须指向固定下一阶段：{expected_success}"
            )
        attempts = stage["max_attempts"]
        if isinstance(attempts, bool) or not isinstance(attempts, int) or not 1 <= attempts <= 2:
            raise _error(f"阶段 {stage_id}.max_attempts 必须是 1 或 2")
        if stage["kind"] == "gate" and stage["owner"] != "human":
            raise _error(f"人工门禁阶段 {stage_id} 的 owner 必须是 human")
        if stage["kind"] == "agent" and stage["owner"] not in agents:
            raise _error(f"智能体阶段 {stage_id} 必须由有效岗位负责")
        if stage["kind"] == "terminal":
            if stage["owner"] != "system":
                raise _error(f"终止阶段 {stage_id} 的 owner 必须是 system")
            if stage["on_success"] is not None or stage["on_failure"] is not None:
                raise _error(f"终止阶段 {stage_id} 不得配置后续跳转")
    return stages, stage_id_set


def _validate_artifacts(workflow: dict, stages: list[dict]) -> None:
    initial_inputs = workflow.get("initial_inputs")
    artifact_catalog = workflow.get("artifact_catalog")
    _require_string_list(initial_inputs, "workflow.initial_inputs", allow_empty=False)
    _require_string_list(artifact_catalog, "workflow.artifact_catalog", allow_empty=False)
    if len(initial_inputs) != len(set(initial_inputs)):
        raise _error("初始输入不得重复")
    if len(artifact_catalog) != len(set(artifact_catalog)):
        raise _error("artifact 目录不得重复")

    available = set(initial_inputs)
    produced: set[str] = set()
    for stage in stages:
        stage_id = stage["id"]
        requires = stage["requires"]
        outputs = stage["produces"]
        if len(requires) != len(set(requires)):
            raise _error(f"阶段 {stage_id}.requires 不得重复")
        if len(outputs) != len(set(outputs)):
            raise _error(f"阶段 {stage_id}.produces 不得重复")

        unavailable = set(requires) - available
        if unavailable:
            raise _error(
                f"阶段 {stage_id} 引用了未知或尚未产生的 artifact：{sorted(unavailable)}"
            )
        duplicate_outputs = set(outputs) & available
        if duplicate_outputs:
            raise _error(f"artifact 必须只有一个生产阶段：{sorted(duplicate_outputs)}")
        produced.update(outputs)
        available.update(outputs)

    catalog_set = set(artifact_catalog)
    expected_catalog = set(initial_inputs) | produced
    if catalog_set != expected_catalog:
        missing = sorted(expected_catalog - catalog_set)
        extra = sorted(catalog_set - expected_catalog)
        raise _error(f"artifact 目录与工作流不一致；缺少 {missing}，多出 {extra}")


def _validate_failure_routes(agents: dict[str, dict], stage_ids: set[str]) -> None:
    valid_routes = stage_ids | {"blocked"}
    for agent_id, card in agents.items():
        failure_route = card["failure_route"]
        if failure_route not in valid_routes:
            raise _error(f"岗位 {agent_id}.failure_route 指向非法路由：{failure_route}")


def _schema_type_set(schema: dict, location: str) -> set[str]:
    declared_type = schema.get("type")
    if isinstance(declared_type, str):
        declared_types = [declared_type]
    elif isinstance(declared_type, list) and declared_type:
        declared_types = declared_type
    else:
        raise _error(f"{location}.type 必须是合法类型字符串或非空字符串数组")
    if any(
        not isinstance(item, str) or item not in ALLOWED_JSON_SCHEMA_TYPES
        for item in declared_types
    ):
        raise _error(f"{location}.type 包含未知 JSON Schema 类型：{declared_type!r}")
    if len(declared_types) != len(set(declared_types)):
        raise _error(f"{location}.type 数组不得包含重复项")
    return set(declared_types)


def _validate_schema_subset(schema: Any, location: str) -> None:
    if not isinstance(schema, dict) or not schema:
        raise _error(f"{location} 必须是非空 schema 对象")
    declared_types = _schema_type_set(schema, location)

    properties: dict = {}
    if "properties" in schema:
        if "object" not in declared_types:
            raise _error(f"{location} 只有 object 类型可以声明 properties")
        properties = schema["properties"]
        if not isinstance(properties, dict):
            raise _error(f"{location}.properties 必须是对象")
        for name, definition in properties.items():
            if not isinstance(name, str) or not name.strip():
                raise _error(f"{location}.properties 包含非法字段名")
            _validate_schema_subset(definition, f"{location}.properties.{name}")

    if "required" in schema:
        if "object" not in declared_types:
            raise _error(f"{location} 只有 object 类型可以声明 required")
        required = schema["required"]
        _require_string_list(required, f"{location}.required", allow_empty=True)
        if len(required) != len(set(required)):
            raise _error(f"{location}.required 不得包含重复项")
        unknown_required = set(required) - set(properties)
        if unknown_required:
            raise _error(f"{location}.required 引用了未知字段：{sorted(unknown_required)}")

    if "items" in schema:
        if "array" not in declared_types:
            raise _error(f"{location} 只有 array 类型可以声明 items")
        _validate_schema_subset(schema["items"], f"{location}.items")


def _schema_properties(card: dict, agent_id: str, schema_name: str) -> set[str]:
    schema = card[schema_name]
    location = f"岗位 {agent_id}.{schema_name}"
    _validate_schema_subset(schema, location)
    if schema.get("type") != "object":
        raise _error(f"{location}.type 必须是 object")
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        raise _error(f"{location}.properties 必须是对象")
    return set(properties)


def _stage_schema_contract(
    schema: Any, location: str
) -> tuple[set[str], set[str]]:
    _validate_schema_subset(schema, location)
    if schema.get("type") != "object":
        raise _error(f"{location}.type 必须是 object")
    properties = schema.get("properties")
    required = schema.get("required")
    if not isinstance(properties, dict) or not isinstance(required, list):
        raise _error(f"{location} 必须声明 properties 和 required")
    return set(properties), set(required)


def _validate_agent_artifact_schemas(stages: list[dict], agents: dict[str, dict]) -> None:
    for agent_id, card in agents.items():
        owned_stages = [stage for stage in stages if stage["owner"] == agent_id]
        expected_inputs = {item for stage in owned_stages for item in stage["requires"]}
        expected_outputs = {item for stage in owned_stages for item in stage["produces"]}
        schema_inputs = _schema_properties(card, agent_id, "input_schema")
        schema_outputs = _schema_properties(card, agent_id, "output_schema")
        if schema_inputs != expected_inputs:
            missing = sorted(expected_inputs - schema_inputs)
            extra = sorted(schema_inputs - expected_inputs)
            raise _error(f"岗位 {agent_id} 输入 artifact 不一致；缺少 {missing}，多出 {extra}")
        if schema_outputs != expected_outputs:
            missing = sorted(expected_outputs - schema_outputs)
            extra = sorted(schema_outputs - expected_outputs)
            raise _error(f"岗位 {agent_id} 输出 artifact 不一致；缺少 {missing}，多出 {extra}")

        profiles = card.get("stages")
        if profiles is None:
            continue
        expected_stage_ids = {stage["id"] for stage in owned_stages}
        if set(profiles) != expected_stage_ids:
            missing = sorted(expected_stage_ids - set(profiles))
            extra = sorted(set(profiles) - expected_stage_ids)
            raise _error(
                f"岗位 {agent_id} 阶段配置不完整；缺少 {missing}，多出 {extra}"
            )

        used_tools: set[str] = set()
        agent_tools = set(card["tools"])
        for stage in owned_stages:
            stage_id = stage["id"]
            profile = profiles[stage_id]
            if not isinstance(profile, dict):
                raise _error(f"岗位 {agent_id} 阶段 {stage_id} 配置必须是对象")
            if set(profile) != REQUIRED_STAGE_PROFILE_FIELDS:
                missing = sorted(REQUIRED_STAGE_PROFILE_FIELDS - set(profile))
                extra = sorted(set(profile) - REQUIRED_STAGE_PROFILE_FIELDS)
                raise _error(
                    f"岗位 {agent_id} 阶段 {stage_id} 字段不完整；缺少 {missing}，多出 {extra}"
                )
            if profile["stage_id"] != stage_id:
                raise _error(f"岗位 {agent_id} 阶段 {stage_id}.stage_id 不一致")
            _require_nonempty_text(
                profile["version"], f"岗位 {agent_id} 阶段 {stage_id}.version"
            )
            _require_string_list(
                profile["instructions"],
                f"岗位 {agent_id} 阶段 {stage_id}.instructions",
                allow_empty=False,
            )
            _require_string_list(
                profile["tools"],
                f"岗位 {agent_id} 阶段 {stage_id}.tools",
                allow_empty=True,
            )
            if len(profile["tools"]) != len(set(profile["tools"])):
                raise _error(f"岗位 {agent_id} 阶段 {stage_id}.tools 不得重复")
            unknown_tools = set(profile["tools"]) - agent_tools
            if unknown_tools:
                raise _error(
                    f"岗位 {agent_id} 阶段 {stage_id} 使用岗位权限外工具：{sorted(unknown_tools)}"
                )
            used_tools.update(profile["tools"])

            input_properties, input_required = _stage_schema_contract(
                profile["input_schema"],
                f"岗位 {agent_id} 阶段 {stage_id}.input_schema",
            )
            expected_inputs = set(stage["requires"])
            if input_properties != expected_inputs or input_required != expected_inputs:
                raise _error(f"岗位 {agent_id} 阶段 {stage_id} 输入 schema 与阶段契约不一致")
            output_properties, output_required = _stage_schema_contract(
                profile["output_schema"],
                f"岗位 {agent_id} 阶段 {stage_id}.output_schema",
            )
            expected_stage_outputs = set(stage["produces"])
            if (
                output_properties != expected_stage_outputs
                or output_required != expected_stage_outputs
            ):
                raise _error(f"岗位 {agent_id} 阶段 {stage_id} 输出 schema 与阶段契约不一致")
            model_policy = profile["model_policy"]
            if not isinstance(model_policy, dict):
                raise _error(f"岗位 {agent_id} 阶段 {stage_id}.model_policy 必须是对象")
            if model_policy.get("live_tools") is not False:
                raise _error(
                    f"岗位 {agent_id} 阶段 {stage_id}.model_policy 不得启用 live_tools"
                )

        if used_tools != agent_tools:
            missing_tools = sorted(agent_tools - used_tools)
            raise _error(f"岗位 {agent_id} 存在未分配到阶段的工具：{missing_tools}")


def _validate_gates(
    workflow: dict,
    stages: list[dict],
    stage_ids: set[str],
    *,
    allow_legacy_manual_gates: bool,
    workflow_variant: str = "standard",
) -> None:
    gates = workflow.get("gates")
    if not isinstance(gates, list):
        raise _error("workflow.gates 必须是数组")
    if any(not isinstance(gate, dict) for gate in gates):
        raise _error("每个人工门禁都必须是对象")

    stage_by_id = {stage["id"]: stage for stage in stages}
    gate_by_stage: dict[str, dict] = {}
    gate_ids: set[str] = set()
    for gate in gates:
        gate_id = gate.get("id")
        _require_nonempty_text(gate_id, "人工门禁 id")
        if gate_id in gate_ids:
            raise _error(f"人工门禁 id 重复：{gate_id}")
        gate_ids.add(gate_id)
        stage_id = gate.get("stage_id")
        _require_nonempty_text(stage_id, "人工门禁 stage_id")
        if stage_id in gate_by_stage:
            raise _error(f"人工门禁重复配置：{stage_id}")
        if stage_id not in stage_ids:
            raise _error(f"人工门禁引用未知阶段：{stage_id}")
        if stage_by_id[stage_id]["kind"] != "gate":
            raise _error(f"人工门禁 {stage_id} 对应的阶段 kind 必须是 gate")
        if gate.get("reviewer") != "human":
            raise _error(f"人工门禁 {stage_id}.reviewer 必须是 human")
        if gate.get("auto_approve") is not False:
            raise _error(f"人工门禁 {stage_id} 不允许自动审批")
        if gate.get("manual_action_required") is not True:
            raise _error(f"人工门禁 {stage_id} 必须要求人工操作")
        if "operator_delegable" in gate:
            if type(gate["operator_delegable"]) is not bool:
                raise _error(f"人工门禁 {stage_id}.operator_delegable 必须是布尔值")
            if gate["operator_delegable"] is True and stage_id != "prefill_gate":
                raise _error(
                    f"人工门禁 {stage_id} 不允许委派给运营 Agent；只有填充前门禁可委派"
                )
        decision_options = gate.get("decision_options")
        _require_string_list(
            decision_options, f"人工门禁 {stage_id}.decision_options", allow_empty=False
        )
        if len(decision_options) != len(set(decision_options)):
            raise _error(f"人工门禁 {stage_id}.decision_options 不得重复")
        gate_by_stage[stage_id] = gate

    configured_stages = set(gate_by_stage)
    if workflow_variant == "community":
        if configured_stages != COMMUNITY_REQUIRED_MANUAL_GATES:
            missing = sorted(COMMUNITY_REQUIRED_MANUAL_GATES - configured_stages)
            extra = sorted(configured_stages - COMMUNITY_REQUIRED_MANUAL_GATES)
            raise _error(f"社区工作流人工门禁不完整；缺少 {missing}，多出 {extra}")
        return
    if configured_stages == REQUIRED_MANUAL_GATES:
        return
    if configured_stages == EXPRESS_REQUIRED_MANUAL_GATES:
        return
    if allow_legacy_manual_gates and configured_stages in {
        LEGACY_MANUAL_GATES,
        LEGACY_MANUAL_GATES | {"first_comment_gate"},
        LEGACY_MANUAL_GATES | {"first_comment_gate", "first_comment_publish_gate"},
        frozenset(
            {
                "manual_publish_gate",
                "first_comment_gate",
                "first_comment_publish_gate",
            }
        ),
        frozenset({"manual_publish_gate"}),
    }:
        return
    missing = sorted(REQUIRED_MANUAL_GATES - configured_stages)
    extra = sorted(configured_stages - REQUIRED_MANUAL_GATES)
    raise _error(f"人工门禁配置不完整；缺少 {missing}，多出 {extra}")


def _validate_tools(
    tools: Any, agents: dict[str, dict], *, workflow_variant: str = "standard"
) -> None:
    if not isinstance(tools, dict):
        raise _error("tools 必须是对象")
    whitelist = tools.get("whitelist")
    _require_string_list(whitelist, "tools.whitelist", allow_empty=False)
    if len(whitelist) != len(set(whitelist)):
        raise _error("工具白名单不得包含重复项")

    catalog = tools.get("catalog")
    if not isinstance(catalog, list) or not catalog:
        raise _error("工具目录 catalog 必须是非空数组")
    if any(not isinstance(tool, dict) for tool in catalog):
        raise _error("工具目录的每一项都必须是对象")

    tool_ids: list[str] = []
    catalog_actions: list[str] = []
    for tool in catalog:
        tool_id = tool.get("id")
        _require_nonempty_text(tool_id, "工具目录 id")
        actions = tool.get("actions")
        _require_string_list(actions, f"工具 {tool_id}.actions", allow_empty=False)
        tool_ids.append(tool_id)
        catalog_actions.extend(actions)
    if len(tool_ids) != len(set(tool_ids)):
        raise _error("工具目录 id 不得重复")
    if len(catalog_actions) != len(set(catalog_actions)):
        raise _error("工具目录 action 不得重复")
    if set(catalog_actions) != set(whitelist):
        raise _error("工具目录 action 必须与白名单一致")

    for value in [*tool_ids, *catalog_actions, *whitelist]:
        if _contains_dangerous_token(value):
            raise _error(f"工具或动作包含外部发布风险：{value}")

    whitelist_set = set(whitelist)
    for agent_id, card in agents.items():
        for action in card["tools"]:
            if action not in whitelist_set:
                raise _error(f"岗位 {agent_id} 使用了白名单外工具：{action}")
            if _contains_dangerous_token(action):
                raise _error(f"岗位 {agent_id} 使用了危险动作：{action}")

    publishing_actions = set(agents["publishing_operator"]["tools"])
    if workflow_variant == "community":
        if publishing_actions != {"manual_handoff"}:
            raise _error("社区发布操作岗只能配置 manual_handoff 工具")
        if whitelist_set & PUBLISHING_OPERATOR_ACTIONS:
            raise _error("社区工具白名单不得包含平台预填或评论动作")
    elif publishing_actions != PUBLISHING_OPERATOR_ACTIONS:
        raise _error("发布操作岗只能使用安全预填动作集合")
    descriptions = tools.get("descriptions")
    if not isinstance(descriptions, dict):
        raise _error("tools.descriptions 必须是对象")
    comment_description = descriptions.get("comment_draft")
    if workflow_variant != "community" and (
        not isinstance(comment_description, str) or "只填不发" not in comment_description
    ):
        raise _error("comment_draft 必须明确标注只填不发")


def _validate_community_workflow(workflow: dict, agents: dict[str, dict], *, legacy: bool) -> None:
    stage_by_id = {stage["id"]: stage for stage in workflow["stages"]}
    handoff = stage_by_id["manual_handoff"]
    expected_handoff = {
        "owner": "publishing_operator",
        "kind": "tool",
        "requires": ["approved_delivery_package"],
        "produces": ["manual_handoff_package"],
    }
    for field, expected in expected_handoff.items():
        if handoff.get(field) != expected:
            raise _error(f"社区阶段 manual_handoff.{field} 必须为 {expected!r}")

    publish_gate = stage_by_id["manual_publish_gate"]
    if publish_gate.get("owner") != "human" or publish_gate.get("kind") != "gate":
        raise _error("社区阶段 manual_publish_gate 必须是人工门禁")
    if set(publish_gate.get("requires", [])) != {
        "approved_delivery_package", "manual_handoff_package"
    }:
        raise _error("社区 manual_publish_gate 必须要求批准交付包和人工交付包")
    if publish_gate.get("produces") != ["manual_publish_confirmation"]:
        raise _error("社区 manual_publish_gate 必须生成 manual_publish_confirmation")
    if publish_gate.get("on_success") != "self_review_gate":
        raise _error("社区 manual_publish_gate 成功后必须进入 self_review_gate")

    self_review = stage_by_id["self_review_gate"]
    if self_review.get("owner") != "human" or self_review.get("kind") != "gate":
        raise _error("社区阶段 self_review_gate 必须是人工门禁")
    if set(self_review.get("requires", [])) != {
        "manual_publish_confirmation", "approved_delivery_package", "manual_handoff_package"
    }:
        raise _error("社区 self_review_gate 必须绑定发布确认、批准交付包和人工交付包")
    if self_review.get("produces") != ["self_review_confirmation"]:
        raise _error("社区 self_review_gate 必须生成 self_review_confirmation")
    if self_review.get("on_success") != "data_review":
        raise _error("社区 self_review_gate 成功后必须进入 data_review")

    data_review = stage_by_id["data_review"]
    if data_review.get("owner") != "data_analyst" or data_review.get("kind") != "agent":
        raise _error("社区 data_review 必须由 data_analyst 执行")
    if data_review.get("requires") != [
        "manual_publish_confirmation", "self_review_confirmation", "platform_metrics"
    ]:
        raise _error("社区 data_review 必须要求发布确认、自评记录和平台指标")

    present_artifacts = set(workflow.get("initial_inputs", [])) | set(
        workflow.get("artifact_catalog", [])
    )
    for stage in workflow["stages"]:
        present_artifacts.update(stage.get("requires", []))
        present_artifacts.update(stage.get("produces", []))
    forbidden_artifacts = present_artifacts & COMMUNITY_FORBIDDEN_ARTIFACTS
    if not legacy:
        forbidden_artifacts |= present_artifacts & {"media_package", "reviewed_media_package"}
    if forbidden_artifacts:
        raise _error(f"社区工作流包含已移除 artifacts：{sorted(forbidden_artifacts)}")
    forbidden_stages = {
        "safe_fill", "fill_verify", "first_comment_gate", "first_comment_fill",
        "first_comment_publish_gate",
    }
    if forbidden_stages & set(stage_by_id):
        raise _error("社区工作流不得包含预填、填充校验或首评阶段")

    handoff_profile = agents["publishing_operator"]["stages"]["manual_handoff"]
    if handoff_profile.get("tools") != ["manual_handoff"]:
        raise _error("社区 manual_handoff 阶段只能使用 manual_handoff 工具")
    if agents["publishing_operator"].get("tools") != ["manual_handoff"]:
        raise _error("社区发布岗位包只能声明 manual_handoff 工具")
    instructions = "\n".join(handoff_profile["instructions"]).casefold()
    required_phrases = (
        "do not log in",
        "do not write a platform draft",
        "do not enter or send comments",
        "final publication",
        "copyable delivery instructions",
    )
    missing_phrases = [phrase for phrase in required_phrases if phrase not in instructions]
    if missing_phrases:
        raise _error(f"社区 manual_handoff 指令缺少人工交付边界：{missing_phrases}")

    prefill_gate = next(
        gate for gate in workflow["gates"] if gate["stage_id"] == "prefill_gate"
    )
    if prefill_gate.get("operator_delegable") is True:
        raise _error("社区 prefill_gate 不得委派给发布操作岗")

    data_profile = agents["data_analyst"]["stages"]["data_review"]
    data_profile_text = json.dumps(data_profile, ensure_ascii=False).casefold()
    if any(token in data_profile_text for token in COMMUNITY_FORBIDDEN_ARTIFACTS):
        raise _error("社区 data_analyst profile 不得引用预填或首评 artifacts")


def _validate_section_map(workflow: dict, agents: dict[str, dict]) -> None:
    section_map = workflow.get("section_map")
    if not isinstance(section_map, dict):
        raise _error("workflow.section_map 必须是对象")
    public_contract = section_map.get("public_contract")
    agent_sections = section_map.get("agents")
    if not isinstance(public_contract, dict):
        raise _error("section_map 缺少公共契约")
    if public_contract.get("section_id") != "public_contract":
        raise _error("公共契约必须使用稳定标识 public_contract")
    _require_nonempty_text(public_contract.get("title"), "公共契约标题")
    if not isinstance(agent_sections, dict) or set(agent_sections) != set(agents):
        raise _error("section_map 必须覆盖工作流的全部岗位")

    known_section_ids = {"public_contract"}
    forbidden_location_keys = {"line", "line_number", "start_line", "end_line"}
    for agent_id, section in agent_sections.items():
        if not isinstance(section, dict):
            raise _error(f"岗位 {agent_id} 的章节映射必须是对象")
        if forbidden_location_keys & set(section):
            raise _error(f"岗位 {agent_id} 的章节映射不得使用行号")
        expected_section_id = f"agent.{agent_id}"
        if section.get("section_id") != expected_section_id:
            raise _error(f"岗位 {agent_id} 必须映射到稳定标识 {expected_section_id}")
        _require_nonempty_text(section.get("title"), f"岗位 {agent_id} 的章节标题")
        known_section_ids.add(expected_section_id)

    for agent_id, card in agents.items():
        section_ids = set(card["workflow_sections"])
        unknown = section_ids - known_section_ids
        if unknown:
            raise _error(f"岗位 {agent_id} 引用了未知章节标识：{sorted(unknown)}")
        if f"agent.{agent_id}" not in section_ids:
            raise _error(f"岗位 {agent_id} 未引用自己的稳定章节标识")


def _validate_policies(policies: Any) -> None:
    if not isinstance(policies, dict):
        raise _error("policies 必须是对象")
    expected_values = {
        "same_issue_max_attempts": 2,
        "default_change_scope": "current_task",
        "formal_workflow_auto_writeback": False,
        "live_tools": False,
        "manual_publish_only": True,
    }
    for key, expected in expected_values.items():
        if policies.get(key) != expected or type(policies.get(key)) is not type(expected):
            raise _error(f"安全策略 {key} 必须固定为 {expected!r}")


def _validate_project_config(
    config: dict,
    *,
    workflow_variant: str | None = None,
    allow_legacy_manual_gates: bool = False,
    allow_legacy_stage_orders: bool = False,
) -> None:
    if not isinstance(config, dict):
        raise _error("项目配置必须是对象")
    workflow = config.get("workflow")
    if not isinstance(workflow, dict):
        raise _error("workflow 必须是对象")
    if workflow_variant is None:
        workflow_variant = config.get("workflow_variant")
        if workflow_variant is None:
            order = workflow.get("stage_order")
            workflow_variant = (
                "community"
                if isinstance(order, list) and tuple(order) in {COMMUNITY_STAGE_ORDER, LEGACY_COMMUNITY_STAGE_ORDER}
                else "standard"
            )
    if workflow_variant not in {"standard", "community"}:
        raise _error(f"不支持的 workflow_variant：{workflow_variant!r}")
    legacy_community = (
        workflow_variant == "community"
        and allow_legacy_stage_orders
        and workflow.get("stage_order") == list(LEGACY_COMMUNITY_STAGE_ORDER)
    )
    expected_ids = (
        COMMUNITY_AGENT_IDS if workflow_variant == "community" and not legacy_community
        else EXPECTED_AGENT_IDS
    )
    agents = _validate_agents(config.get("agents"), expected_ids)
    stages, stage_ids = _validate_stages(
        workflow,
        agents,
        allow_legacy_stage_orders=allow_legacy_stage_orders,
        workflow_variant=workflow_variant,
    )
    _validate_artifacts(workflow, stages)
    _validate_failure_routes(agents, stage_ids)
    # 历史快照可能缺少新岗位阶段配置，仅在加载当前正式配置时强校验 agent 包契约。
    if not allow_legacy_stage_orders:
        _validate_agent_artifact_schemas(stages, agents)
    _validate_gates(
        workflow,
        stages,
        stage_ids,
        allow_legacy_manual_gates=allow_legacy_manual_gates,
        workflow_variant=workflow_variant,
    )
    _validate_tools(config.get("tools"), agents, workflow_variant=workflow_variant)
    if workflow_variant == "community":
        _validate_community_workflow(workflow, agents, legacy=legacy_community)
    if not allow_legacy_stage_orders:
        _validate_section_map(workflow, agents)
    _validate_policies(config.get("policies"))


def validate_project_config(
    config: dict,
    *,
    workflow_variant: str | None = None,
    allow_legacy_manual_gates: bool = False,
    allow_legacy_stage_orders: bool | None = None,
) -> None:
    try:
        _validate_project_config(
            config,
            workflow_variant=workflow_variant,
            allow_legacy_manual_gates=allow_legacy_manual_gates,
            allow_legacy_stage_orders=(
                allow_legacy_manual_gates
                if allow_legacy_stage_orders is None
                else allow_legacy_stage_orders
            ),
        )
    except ValueError:
        raise
    except (AttributeError, KeyError, TypeError) as exc:
        raise _error("字段结构或类型无效，请检查配置内容") from exc
