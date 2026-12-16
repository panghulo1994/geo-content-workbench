from __future__ import annotations

from copy import deepcopy
from typing import Any

from tax_agents.workflow_runtime import WorkflowRuntime, build_workflow_runtime


EDITABLE_RULE_FIELDS = frozenset(
    {"agent_id", "mission", "responsibilities", "forbidden", "stage_instructions"}
)


def build_sandbox_runtime(
    base_runtime: WorkflowRuntime,
    rule_override: dict[str, Any],
) -> WorkflowRuntime:
    if not isinstance(base_runtime, WorkflowRuntime):
        raise ValueError("base_runtime 必须是 WorkflowRuntime")
    if not isinstance(rule_override, dict) or set(rule_override) != EDITABLE_RULE_FIELDS:
        raise ValueError("规则草稿字段无效")

    agent_id = rule_override["agent_id"]
    if not isinstance(agent_id, str) or not agent_id.strip():
        raise ValueError("规则草稿 agent_id 必须是非空字符串")
    mission = _require_text(rule_override["mission"], "规则草稿 mission")
    responsibilities = _require_text_list(
        rule_override["responsibilities"], "规则草稿 responsibilities"
    )
    forbidden = _require_text_list(
        rule_override["forbidden"], "规则草稿 forbidden"
    )
    stage_instructions = rule_override["stage_instructions"]
    if not isinstance(stage_instructions, dict) or not stage_instructions:
        raise ValueError("规则草稿 stage_instructions 必须是非空对象")

    snapshot = base_runtime.to_snapshot()
    agents = snapshot["agents"]
    agent = agents.get(agent_id)
    if not isinstance(agent, dict):
        raise ValueError("规则草稿引用未知智能体")
    profiles = agent.get("stages")
    if not isinstance(profiles, dict):
        raise ValueError("智能体阶段规则无效")
    for stage_id, instructions in stage_instructions.items():
        if stage_id not in profiles:
            raise ValueError("规则草稿只能调整该智能体所属阶段")
        profiles[stage_id]["instructions"] = _require_text_list(
            instructions, f"规则草稿 {stage_id}.instructions"
        )
    agent["mission"] = mission
    agent["responsibilities"] = responsibilities
    agent["forbidden"] = forbidden

    workflow = {
        "stage_order": snapshot["stage_order"],
        "initial_inputs": snapshot["initial_inputs"],
        "artifact_catalog": snapshot["artifact_catalog"],
        "stages": snapshot["stages"],
        "gates": [
            {key: value for key, value in gate.items() if key != "gate_type"}
            for gate in snapshot["gates"]
        ],
        "section_map": snapshot["section_map"],
    }
    project_config = {
        "agents": deepcopy(agents),
        "tools": snapshot["tools"],
        "policies": snapshot["policies"],
        "workflow": workflow,
    }
    return build_workflow_runtime(project_config, snapshot["workflow_snapshot"])


def _require_text(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} 必须是非空字符串")
    return value.strip()


def _require_text_list(value: Any, field_name: str) -> list[str]:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{field_name} 必须是非空数组")
    result = [_require_text(item, field_name) for item in value]
    if len(result) != len(set(result)):
        raise ValueError(f"{field_name} 不得重复")
    return result


__all__ = ["EDITABLE_RULE_FIELDS", "build_sandbox_runtime"]
