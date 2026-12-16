from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from types import MappingProxyType
from typing import Any, Mapping

from tax_agents.config import validate_project_config
from tax_agents.model_routing import ModelRegistry, ModelRoute, load_model_route
from tax_agents.workflow_snapshot import validate_workflow_snapshot


RUNTIME_SCHEMA_VERSION = 1
MODEL_ROUTES_SCHEMA_VERSION = 2
RUNTIME_KIND = "workflow_runtime"
EXECUTOR_STAGE_KINDS = frozenset({"agent", "tool"})
STAGE_FIELDS = (
    "id",
    "name",
    "owner",
    "kind",
    "requires",
    "produces",
    "on_success",
    "on_failure",
    "max_attempts",
)
GATE_FIELDS = (
    "id",
    "stage_id",
    "name",
    "category",
    "reviewer",
    "auto_approve",
    "manual_action_required",
    "decision_options",
    "gate_type",
    "operator_delegable",
)
# 旧任务快照不包含该字段；缺省视为不可委派，绝不静默改写历史快照。
OPTIONAL_GATE_FIELDS = frozenset({"operator_delegable"})
RUNTIME_FIELDS = {
    "schema_version",
    "kind",
    "digest",
    "runtime_digest",
    "version",
    "workflow_digest",
    "workflow_snapshot",
    "agents",
    "tools",
    "policies",
    "section_map",
    "stage_order",
    "initial_inputs",
    "artifact_catalog",
    "stages",
    "gates",
}
MODEL_ROUTES_FIELDS = {"effective_by_stage"}
RUNTIME_V2_FIELDS = RUNTIME_FIELDS | {"model_routes"}
SENSITIVE_KEY_FINGERPRINTS = frozenset(
    {
        "apikey",
        "xapikey",
        "apisecret",
        "secret",
        "sharedsecret",
        "signingsecret",
        "token",
        "accesstoken",
        "refreshtoken",
        "idtoken",
        "authtoken",
        "bearertoken",
        "sessiontoken",
        "csrftoken",
        "password",
        "passwd",
        "clientsecret",
        "authorization",
        "proxyauthorization",
        "cookie",
        "setcookie",
        "privatekey",
        "sshprivatekey",
        "signingkey",
    }
)
SENSITIVE_KEY_SUFFIXES = frozenset(
    {
        "apikey",
        "apisecret",
        "token",
        "password",
        "passwd",
        "secret",
        "secretkey",
        "secretaccesskey",
        "authorization",
        "cookie",
        "privatekey",
        "signingkey",
    }
)


def _error(message: str) -> ValueError:
    return ValueError(f"运行契约错误：{message}")


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _sha256_json(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _sensitive_key_fingerprint(key: str) -> str:
    return "".join(character for character in key.casefold() if character.isalnum())


def _is_sensitive_key(key: str) -> bool:
    fingerprint = _sensitive_key_fingerprint(key)
    return fingerprint in SENSITIVE_KEY_FINGERPRINTS or any(
        fingerprint.endswith(suffix) for suffix in SENSITIVE_KEY_SUFFIXES
    )


def _reject_sensitive_keys(value: Any, path: str) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str):
                if _is_sensitive_key(key):
                    raise _error(f"{path}.{key} 是禁止写入运行快照的敏感字段")
                child_path = f"{path}.{key}"
            else:
                child_path = f"{path}[{key!r}]"
            _reject_sensitive_keys(item, child_path)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _reject_sensitive_keys(item, f"{path}[{index}]")


def _json_clone(value: Any, field_name: str) -> Any:
    try:
        return json.loads(_canonical_json(value))
    except (TypeError, ValueError, RecursionError) as exc:
        raise _error(f"{field_name} 必须是严格有效的 JSON") from exc


def _require_text(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _error(f"{field_name} 必须是非空字符串")
    return value.strip()


def _require_sha256(value: Any, field_name: str) -> str:
    text = _require_text(value, field_name)
    if len(text) != 64 or any(character not in "0123456789abcdef" for character in text):
        raise _error(f"{field_name} 必须是 64 位小写 SHA-256")
    return text


def _require_string_list(value: Any, field_name: str, *, allow_empty: bool) -> list[str]:
    if isinstance(value, (str, bytes)) or not isinstance(value, list):
        raise _error(f"{field_name} 必须是字符串数组")
    if not allow_empty and not value:
        raise _error(f"{field_name} 必须是非空字符串数组")
    result = [_require_text(item, f"{field_name} 中的项") for item in value]
    if len(result) != len(set(result)):
        raise _error(f"{field_name} 不得包含重复项")
    return result


def _normalize_stage(stage: Any) -> dict[str, Any]:
    if not isinstance(stage, dict):
        raise _error("stages 每一项都必须是对象")
    if set(stage) != set(STAGE_FIELDS):
        missing = sorted(set(STAGE_FIELDS) - set(stage))
        extra = sorted(set(stage) - set(STAGE_FIELDS))
        raise _error(f"阶段字段不完整；缺少 {missing}，多出 {extra}")
    normalized: dict[str, Any] = {}
    for field_name in STAGE_FIELDS:
        if field_name not in stage:
            raise _error(f"阶段缺少字段：{field_name}")
        value = stage[field_name]
        if field_name in {"id", "name", "owner", "kind"}:
            normalized[field_name] = _require_text(value, f"stage.{field_name}")
        elif field_name in {"requires", "produces"}:
            normalized[field_name] = _require_string_list(
                value, f"stage.{field_name}", allow_empty=True
            )
        elif field_name in {"on_success", "on_failure"}:
            normalized[field_name] = (
                None if value is None else _require_text(value, f"stage.{field_name}")
            )
        else:
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise _error("stage.max_attempts 必须是正整数")
            normalized[field_name] = value
    return normalized


def _normalize_gate(gate: Any) -> dict[str, Any]:
    if not isinstance(gate, dict):
        raise _error("gates 每一项都必须是对象")
    required = set(GATE_FIELDS) - OPTIONAL_GATE_FIELDS
    missing = sorted(required - set(gate))
    extra = sorted(set(gate) - set(GATE_FIELDS))
    if missing or extra:
        raise _error(f"门禁字段不完整；缺少 {missing}，多出 {extra}")
    normalized: dict[str, Any] = {}
    for field_name in GATE_FIELDS:
        if field_name not in gate:
            # 可选字段在旧快照中保持缺失；补写默认值会改变运行契约摘要。
            continue
        value = gate[field_name]
        if field_name in {"id", "stage_id", "name", "category", "reviewer", "gate_type"}:
            normalized[field_name] = _require_text(value, f"gate.{field_name}")
        elif field_name == "decision_options":
            normalized[field_name] = _require_string_list(
                value, "gate.decision_options", allow_empty=False
            )
        else:
            if type(value) is not bool:
                raise _error(f"gate.{field_name} 必须是布尔值")
            normalized[field_name] = value
    return normalized


def _runtime_digest_payload(snapshot: dict[str, Any]) -> dict[str, Any]:
    payload = {
        "schema_version": snapshot["schema_version"],
        "kind": snapshot["kind"],
        "version": snapshot["version"],
        "workflow_digest": snapshot["workflow_digest"],
        "workflow_snapshot": snapshot["workflow_snapshot"],
        "agents": snapshot["agents"],
        "tools": snapshot["tools"],
        "policies": snapshot["policies"],
        "section_map": snapshot["section_map"],
        "stage_order": snapshot["stage_order"],
        "initial_inputs": snapshot["initial_inputs"],
        "artifact_catalog": snapshot["artifact_catalog"],
        "stages": snapshot["stages"],
        "gates": snapshot["gates"],
    }
    if snapshot["schema_version"] == MODEL_ROUTES_SCHEMA_VERSION:
        payload["model_routes"] = snapshot["model_routes"]
    return payload


@dataclass(frozen=True, slots=True)
class StageRuntime:
    id: str
    name: str
    owner: str
    kind: str
    requires: tuple[str, ...]
    produces: tuple[str, ...]
    on_success: str | None
    on_failure: str | None
    max_attempts: int

    @property
    def calls_executor(self) -> bool:
        return self.kind in EXECUTOR_STAGE_KINDS


@dataclass(frozen=True, slots=True)
class GateRuntime:
    id: str
    stage_id: str
    name: str
    category: str
    reviewer: str
    auto_approve: bool
    manual_action_required: bool
    decision_options: tuple[str, ...]
    gate_type: str
    operator_delegable: bool = False


@dataclass(frozen=True, slots=True)
class WorkflowRuntime:
    runtime_digest: str
    workflow_digest: str
    workflow_version: str
    stage_order: tuple[str, ...]
    initial_inputs: tuple[str, ...]
    artifact_catalog: tuple[str, ...]
    stages_by_id: Mapping[str, StageRuntime]
    gates_by_stage: Mapping[str, GateRuntime]
    producer_by_artifact: Mapping[str, str]
    consumers_by_artifact: Mapping[str, tuple[str, ...]]
    executor_stage_ids: tuple[str, ...]
    model_routes_by_stage: Mapping[str, ModelRoute]
    _snapshot_json: str = field(repr=False, compare=False)

    def to_snapshot(self) -> dict[str, Any]:
        return json.loads(self._snapshot_json)


def _derive_runtime(snapshot: dict[str, Any]) -> WorkflowRuntime:
    stage_order = tuple(snapshot["stage_order"])
    initial_inputs = tuple(snapshot["initial_inputs"])
    artifact_catalog = tuple(snapshot["artifact_catalog"])
    stage_objects: dict[str, StageRuntime] = {}
    producer_by_artifact: dict[str, str] = {}
    consumers_by_artifact: dict[str, list[str]] = {
        artifact_type: [] for artifact_type in artifact_catalog
    }
    available_artifacts = set(initial_inputs)

    for stage in snapshot["stages"]:
        stage_id = stage["id"]
        required = tuple(stage["requires"])
        produced = tuple(stage["produces"])
        missing_inputs = set(required) - available_artifacts
        if missing_inputs:
            raise _error(f"阶段 {stage_id} 引用了尚不可用的 artifact：{sorted(missing_inputs)}")
        for artifact_type in required:
            if artifact_type not in consumers_by_artifact:
                raise _error(f"阶段 {stage_id} 引用了目录外 artifact：{artifact_type}")
            consumers_by_artifact[artifact_type].append(stage_id)
        for artifact_type in produced:
            if artifact_type in initial_inputs:
                raise _error(f"初始输入不得被阶段重新生产：{artifact_type}")
            if artifact_type in producer_by_artifact:
                raise _error(f"artifact 存在多个生产阶段：{artifact_type}")
            producer_by_artifact[artifact_type] = stage_id
        available_artifacts.update(produced)
        stage_objects[stage_id] = StageRuntime(
            id=stage_id,
            name=stage["name"],
            owner=stage["owner"],
            kind=stage["kind"],
            requires=required,
            produces=produced,
            on_success=stage["on_success"],
            on_failure=stage["on_failure"],
            max_attempts=stage["max_attempts"],
        )

    if tuple(stage_objects) != stage_order:
        raise _error("stages 顺序必须与 stage_order 一致")
    expected_catalog = set(initial_inputs) | set(producer_by_artifact)
    if set(artifact_catalog) != expected_catalog:
        raise _error("artifact_catalog 必须与初始输入和阶段产出完全一致")

    gate_objects: dict[str, GateRuntime] = {}
    gate_stage_ids = {
        stage_id for stage_id, stage in stage_objects.items() if stage.kind == "gate"
    }
    for gate in snapshot["gates"]:
        stage_id = gate["stage_id"]
        if stage_id not in stage_objects:
            raise _error(f"门禁引用未知阶段：{stage_id}")
        if stage_objects[stage_id].kind != "gate":
            raise _error(f"门禁 {stage_id} 必须绑定 gate 阶段")
        if stage_id in gate_objects:
            raise _error(f"门禁阶段重复：{stage_id}")
        if gate["reviewer"] != "human" or gate["auto_approve"] is not False:
            raise _error(f"门禁 {stage_id} 必须保持人工审批且禁止自动通过")
        if gate["manual_action_required"] is not True:
            raise _error(f"门禁 {stage_id} 必须要求人工操作")
        expected_gate_type = _gate_type_for_stage(stage_id)
        accepted_gate_types = {expected_gate_type}
        # Tasks created before the publish-gate type was corrected keep
        # manual_review in their immutable runtime snapshot.
        if stage_id == "first_comment_publish_gate":
            accepted_gate_types.add("manual_review")
        if gate["gate_type"] not in accepted_gate_types:
            raise _error(f"门禁 {stage_id}.gate_type 必须是 {expected_gate_type}")
        if stage_id in {"manual_publish_gate", "first_comment_publish_gate"} and (
            "confirm_manual_action" not in gate["decision_options"]
            or "approve" in gate["decision_options"]
        ):
            raise _error("手动发布门禁只能通过人工发布确认继续")
        gate_objects[stage_id] = GateRuntime(
            id=gate["id"],
            stage_id=stage_id,
            name=gate["name"],
            category=gate["category"],
            reviewer=gate["reviewer"],
            auto_approve=gate["auto_approve"],
            manual_action_required=gate["manual_action_required"],
            decision_options=tuple(gate["decision_options"]),
            gate_type=gate["gate_type"],
            operator_delegable=bool(gate.get("operator_delegable", False)),
        )
    if set(gate_objects) != gate_stage_ids:
        raise _error("人工门禁必须与 gate 阶段一一对应")

    model_routes = {
        stage_id: ModelRoute(**route_document)
        for stage_id, route_document in snapshot.get("model_routes", {})
        .get("effective_by_stage", {})
        .items()
    }

    return WorkflowRuntime(
        runtime_digest=snapshot["runtime_digest"],
        workflow_digest=snapshot["workflow_digest"],
        workflow_version=snapshot["version"],
        stage_order=stage_order,
        initial_inputs=initial_inputs,
        artifact_catalog=artifact_catalog,
        stages_by_id=MappingProxyType(stage_objects),
        gates_by_stage=MappingProxyType(gate_objects),
        producer_by_artifact=MappingProxyType(producer_by_artifact),
        consumers_by_artifact=MappingProxyType(
            {
                artifact_type: tuple(stage_ids)
                for artifact_type, stage_ids in consumers_by_artifact.items()
            }
        ),
        executor_stage_ids=tuple(
            stage_id
            for stage_id in stage_order
            if stage_objects[stage_id].calls_executor
        ),
        model_routes_by_stage=MappingProxyType(model_routes),
        _snapshot_json=json.dumps(
            snapshot,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ),
    )


def _normalize_model_routes(
    model_routes: Any,
    *,
    agent_stage_ids: tuple[str, ...],
) -> dict[str, Any]:
    if not isinstance(model_routes, dict) or set(model_routes) != MODEL_ROUTES_FIELDS:
        raise _error("model_routes 必须且只能包含 effective_by_stage")
    effective_by_stage = model_routes["effective_by_stage"]
    if not isinstance(effective_by_stage, dict):
        raise _error("model_routes.effective_by_stage 必须是对象")
    expected_stage_ids = set(agent_stage_ids)
    actual_stage_ids = set(effective_by_stage)
    if actual_stage_ids != expected_stage_ids:
        missing = sorted(expected_stage_ids - actual_stage_ids)
        extra = sorted(actual_stage_ids - expected_stage_ids)
        raise _error(
            "model_routes.effective_by_stage 必须恰好覆盖 agent 阶段；"
            f"缺少 {missing}，多出 {extra}"
        )
    normalized: dict[str, dict[str, Any]] = {}
    for stage_id in agent_stage_ids:
        try:
            route = load_model_route(effective_by_stage.get(stage_id))
        except (TypeError, ValueError) as exc:
            raise _error(f"阶段 {stage_id} 的模型路由无效：{exc}") from exc
        normalized[stage_id] = route.to_document()
    return {"effective_by_stage": normalized}


def _validate_runtime_snapshot(snapshot: Any) -> dict[str, Any]:
    if not isinstance(snapshot, dict):
        raise _error("运行契约快照必须是对象")
    _reject_sensitive_keys(snapshot, "runtime_snapshot")
    schema_version = snapshot.get("schema_version")
    if schema_version not in {RUNTIME_SCHEMA_VERSION, MODEL_ROUTES_SCHEMA_VERSION}:
        raise _error("不支持的运行契约结构版本")
    expected_fields = (
        RUNTIME_FIELDS
        if schema_version == RUNTIME_SCHEMA_VERSION
        else RUNTIME_V2_FIELDS
    )
    if set(snapshot) != expected_fields:
        missing = sorted(expected_fields - set(snapshot))
        extra = sorted(set(snapshot) - expected_fields)
        raise _error(f"运行契约字段不完整；缺少 {missing}，多出 {extra}")
    normalized = _json_clone(snapshot, "runtime_snapshot")
    if normalized["kind"] != RUNTIME_KIND:
        raise _error("运行契约 kind 无效")
    digest = _require_sha256(normalized["digest"], "digest")
    runtime_digest = _require_sha256(normalized["runtime_digest"], "runtime_digest")
    if digest != runtime_digest:
        raise _error("digest 必须等于 runtime_digest")
    if (
        schema_version == MODEL_ROUTES_SCHEMA_VERSION
        and digest != _sha256_json(_runtime_digest_payload(normalized))
    ):
        raise _error("运行契约摘要不匹配，快照可能已损坏或被篡改")
    normalized["version"] = _require_text(normalized["version"], "version")
    normalized["workflow_digest"] = _require_sha256(
        normalized["workflow_digest"], "workflow_digest"
    )
    workflow_snapshot = normalized["workflow_snapshot"]
    if not isinstance(workflow_snapshot, dict):
        raise _error("workflow_snapshot 必须是对象")
    if workflow_snapshot.get("digest") != normalized["workflow_digest"]:
        raise _error("workflow_snapshot.digest 必须等于 workflow_digest")
    if workflow_snapshot.get("version") != normalized["version"]:
        raise _error("workflow_snapshot.version 必须等于 version")
    try:
        validate_workflow_snapshot(workflow_snapshot)
    except ValueError as exc:
        raise _error(f"workflow_snapshot 无效：{exc}") from exc

    for field_name in ("agents", "tools", "policies", "section_map"):
        if not isinstance(normalized[field_name], dict):
            raise _error(f"{field_name} 必须是对象")
    if set(workflow_snapshot["agent_rule_packs"]) != set(normalized["agents"]):
        raise _error("运行契约岗位与工作流规则包不一致")

    normalized["stage_order"] = _require_string_list(
        normalized["stage_order"], "stage_order", allow_empty=False
    )
    normalized["initial_inputs"] = _require_string_list(
        normalized["initial_inputs"], "initial_inputs", allow_empty=False
    )
    normalized["artifact_catalog"] = _require_string_list(
        normalized["artifact_catalog"], "artifact_catalog", allow_empty=False
    )

    stages = normalized["stages"]
    if not isinstance(stages, list) or not stages:
        raise _error("stages 必须是非空数组")
    normalized["stages"] = [_normalize_stage(stage) for stage in stages]
    if [stage["id"] for stage in normalized["stages"]] != normalized["stage_order"]:
        raise _error("stages 必须按 stage_order 排列")
    if schema_version == MODEL_ROUTES_SCHEMA_VERSION:
        normalized["model_routes"] = _normalize_model_routes(
            normalized["model_routes"],
            agent_stage_ids=tuple(
                stage["id"]
                for stage in normalized["stages"]
                if stage["kind"] == "agent"
            ),
        )

    gates = normalized["gates"]
    if not isinstance(gates, list):
        raise _error("gates 必须是数组")
    normalized["gates"] = [_normalize_gate(gate) for gate in gates]

    if digest != _sha256_json(_runtime_digest_payload(normalized)):
        raise _error("运行契约摘要不匹配，快照可能已损坏或被篡改")
    config_for_validation = {
        "agents": normalized["agents"],
        "workflow": {
            "stage_order": normalized["stage_order"],
            "initial_inputs": normalized["initial_inputs"],
            "artifact_catalog": normalized["artifact_catalog"],
            "stages": normalized["stages"],
            "gates": [
                {key: value for key, value in gate.items() if key != "gate_type"}
                for gate in normalized["gates"]
            ],
            "section_map": normalized["section_map"],
        },
        "tools": normalized["tools"],
        "policies": normalized["policies"],
    }
    validate_project_config(config_for_validation, allow_legacy_manual_gates=True)
    return normalized


def _gate_type_for_stage(stage_id: str) -> str:
    return (
        "manual_publish"
        if stage_id in {"manual_publish_gate", "first_comment_publish_gate"}
        else "manual_review"
    )


def build_workflow_runtime(
    project_config: dict[str, Any],
    workflow_snapshot: dict[str, Any],
) -> WorkflowRuntime:
    _reject_sensitive_keys(project_config, "project_config")
    _reject_sensitive_keys(workflow_snapshot, "workflow_snapshot")
    validate_project_config(project_config)
    workflow_snapshot = _json_clone(workflow_snapshot, "workflow_snapshot")
    try:
        validate_workflow_snapshot(workflow_snapshot)
    except ValueError as exc:
        raise _error(f"workflow_snapshot 无效：{exc}") from exc
    if set(workflow_snapshot["agent_rule_packs"]) != set(project_config["agents"]):
        raise _error("项目配置岗位与工作流规则包不一致")
    workflow_digest = _require_sha256(workflow_snapshot.get("digest"), "workflow_snapshot.digest")
    workflow_version = _require_text(workflow_snapshot.get("version"), "workflow_snapshot.version")
    workflow = project_config["workflow"]
    stages = [_normalize_stage(stage) for stage in workflow["stages"]]
    gates = []
    for gate in workflow["gates"]:
        normalized_gate = dict(gate)
        normalized_gate["gate_type"] = _gate_type_for_stage(
            _require_text(gate.get("stage_id"), "gate.stage_id")
        )
        gates.append(_normalize_gate(normalized_gate))

    snapshot = {
        "schema_version": RUNTIME_SCHEMA_VERSION,
        "kind": RUNTIME_KIND,
        "digest": "",
        "runtime_digest": "",
        "version": workflow_version,
        "workflow_digest": workflow_digest,
        "workflow_snapshot": workflow_snapshot,
        "agents": _json_clone(project_config["agents"], "agents"),
        "tools": _json_clone(project_config["tools"], "tools"),
        "policies": _json_clone(project_config["policies"], "policies"),
        "section_map": _json_clone(workflow["section_map"], "section_map"),
        "stage_order": list(workflow["stage_order"]),
        "initial_inputs": list(workflow["initial_inputs"]),
        "artifact_catalog": list(workflow["artifact_catalog"]),
        "stages": stages,
        "gates": gates,
    }
    runtime_digest = _sha256_json(_runtime_digest_payload(snapshot))
    snapshot["digest"] = runtime_digest
    snapshot["runtime_digest"] = runtime_digest
    return load_workflow_runtime(snapshot)


def load_workflow_runtime(snapshot: dict[str, Any]) -> WorkflowRuntime:
    return _derive_runtime(_validate_runtime_snapshot(snapshot))


def bind_model_routes(
    runtime: WorkflowRuntime,
    registry: ModelRegistry,
) -> WorkflowRuntime:
    if not isinstance(runtime, WorkflowRuntime):
        raise _error("runtime 必须是 WorkflowRuntime")
    if not isinstance(registry, ModelRegistry):
        raise _error("registry 必须是 ModelRegistry")
    agent_stage_ids = {
        stage_id
        for stage_id, stage in runtime.stages_by_id.items()
        if stage.kind == "agent"
    }
    agent_owner_ids = {
        runtime.stages_by_id[stage_id].owner for stage_id in agent_stage_ids
    }
    invalid_agent_overrides = sorted(
        set(registry.assignments.agents) - agent_owner_ids
    )
    if invalid_agent_overrides:
        raise _error(
            "模型 agent override 引用了非 agent 阶段 owner："
            f"{invalid_agent_overrides}"
        )
    invalid_stage_overrides = sorted(
        set(registry.assignments.stages) - agent_stage_ids
    )
    if invalid_stage_overrides:
        raise _error(
            "模型 stage override 引用了非 agent 或未知阶段："
            f"{invalid_stage_overrides}"
        )
    effective_by_stage = registry.effective_by_stage(runtime)
    snapshot = runtime.to_snapshot()
    snapshot["schema_version"] = MODEL_ROUTES_SCHEMA_VERSION
    snapshot["model_routes"] = {
        "effective_by_stage": {
            stage_id: route.to_document()
            for stage_id, route in effective_by_stage.items()
        }
    }
    runtime_digest = _sha256_json(_runtime_digest_payload(snapshot))
    snapshot["digest"] = runtime_digest
    snapshot["runtime_digest"] = runtime_digest
    return load_workflow_runtime(snapshot)


__all__ = [
    "GateRuntime",
    "StageRuntime",
    "WorkflowRuntime",
    "bind_model_routes",
    "build_workflow_runtime",
    "load_workflow_runtime",
]
