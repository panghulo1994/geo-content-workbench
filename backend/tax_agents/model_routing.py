from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import json
import math
import re
from types import MappingProxyType
from typing import Any, Literal

from tax_agents.model_config import (
    ModelConfigValidationError,
    normalize_max_retries,
    normalize_model_base_url,
    normalize_timeout_seconds,
)


DOCUMENT_FIELDS = frozenset({"profiles", "assignments"})
MODEL_PROFILE_FIELDS = frozenset(
    {
        "id",
        "name",
        "provider",
        "base_url",
        "credential_ref",
        "model",
        "timeout_seconds",
        "max_retries",
        "enabled",
    }
)
MODEL_ROUTE_FIELDS = frozenset(
    {
        "profile_id",
        "profile_name",
        "provider",
        "base_url",
        "credential_ref",
        "model",
        "timeout_seconds",
        "max_retries",
        "assignment_source",
    }
)
ASSIGNMENT_FIELDS = frozenset({"global_default", "agents", "stages"})
CREDENTIAL_REF_PATTERN = re.compile(r"[A-Z][A-Z0-9_]*\Z")
ASSIGNMENT_SOURCES = frozenset({"stage", "agent", "global"})


def _error(message: str) -> ValueError:
    return ValueError(f"模型路由配置错误：{message}")


def _require_text(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _error(f"{field_name} 必须是非空字符串")
    return value.strip()


def _validate_json_value(value: Any, path: str) -> None:
    if value is None or type(value) in {bool, int, str}:
        return
    if type(value) is float:
        if not math.isfinite(value):
            raise _error(f"{path} 不允许非有限数值")
        return
    if type(value) is list:
        for index, item in enumerate(value):
            _validate_json_value(item, f"{path}[{index}]")
        return
    if type(value) is dict:
        for key, item in value.items():
            if not isinstance(key, str):
                raise _error(f"{path} 的 JSON 对象键必须是字符串")
            _validate_json_value(item, f"{path}.{key}")
        return
    raise _error(f"{path} 必须是严格有效的 JSON 值")


def _strict_json_clone(value: Any) -> Any:
    try:
        _validate_json_value(value, "document")
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        return json.loads(encoded)
    except RecursionError as exc:
        raise _error("document 必须是严格有效的 JSON") from exc
    except (TypeError, ValueError) as exc:
        if isinstance(exc, ValueError) and str(exc).startswith("模型路由配置错误："):
            raise
        raise _error("document 必须是严格有效的 JSON") from exc


def _require_exact_object(
    value: Any,
    *,
    field_name: str,
    fields: frozenset[str],
) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _error(f"{field_name} 必须是对象")
    if set(value) != fields:
        missing = sorted(fields - set(value))
        extra = sorted(set(value) - fields)
        raise _error(f"{field_name} 字段不完整；缺少 {missing}，多出 {extra}")
    return value


def _normalize_assignment_map(value: Any, field_name: str) -> Mapping[str, str]:
    if not isinstance(value, Mapping):
        raise _error(f"assignments.{field_name} 必须是对象")
    normalized: dict[str, str] = {}
    for raw_key, raw_profile_id in value.items():
        key = _require_text(raw_key, f"assignments.{field_name} 的键")
        profile_id = _require_text(
            raw_profile_id,
            f"assignments.{field_name}.{key}",
        )
        if key in normalized:
            raise _error(f"assignments.{field_name} 包含重复键：{key}")
        normalized[key] = profile_id
    return MappingProxyType(normalized)


@dataclass(frozen=True, slots=True)
class ModelProfile:
    id: str
    name: str
    provider: str
    base_url: str
    credential_ref: str
    model: str
    timeout_seconds: float
    max_retries: int
    enabled: bool

    def __post_init__(self) -> None:
        profile_id = _require_text(self.id, "profile.id")
        name = _require_text(self.name, "profile.name")
        provider = _require_text(self.provider, "profile.provider")
        try:
            base_url = normalize_model_base_url(
                self.base_url,
                field_name="profile.base_url",
            )
        except ModelConfigValidationError as exc:
            raise _error(str(exc)) from exc
        credential_ref = _require_text(
            self.credential_ref,
            "profile.credential_ref",
        )
        if CREDENTIAL_REF_PATTERN.fullmatch(credential_ref) is None:
            raise _error("profile.credential_ref 必须是大写环境变量名")
        model = _require_text(self.model, "profile.model")
        try:
            timeout_seconds = normalize_timeout_seconds(
                self.timeout_seconds,
                field_name="profile.timeout_seconds",
            )
            max_retries = normalize_max_retries(
                self.max_retries,
                field_name="profile.max_retries",
            )
        except ModelConfigValidationError as exc:
            raise _error(str(exc)) from exc
        if type(self.enabled) is not bool:
            raise _error("profile.enabled 必须是布尔值")
        object.__setattr__(self, "id", profile_id)
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "provider", provider)
        object.__setattr__(self, "base_url", base_url)
        object.__setattr__(self, "credential_ref", credential_ref)
        object.__setattr__(self, "model", model)
        object.__setattr__(self, "timeout_seconds", timeout_seconds)
        object.__setattr__(self, "max_retries", max_retries)

    def to_document(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "provider": self.provider,
            "base_url": self.base_url,
            "credential_ref": self.credential_ref,
            "model": self.model,
            "timeout_seconds": self.timeout_seconds,
            "max_retries": self.max_retries,
            "enabled": self.enabled,
        }


@dataclass(frozen=True, slots=True)
class ModelAssignments:
    global_default: str
    agents: Mapping[str, str]
    stages: Mapping[str, str]

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "global_default",
            _require_text(self.global_default, "assignments.global_default"),
        )
        object.__setattr__(
            self,
            "agents",
            _normalize_assignment_map(self.agents, "agents"),
        )
        object.__setattr__(
            self,
            "stages",
            _normalize_assignment_map(self.stages, "stages"),
        )

    def to_document(self) -> dict[str, Any]:
        return {
            "global_default": self.global_default,
            "agents": dict(self.agents),
            "stages": dict(self.stages),
        }


@dataclass(frozen=True, slots=True)
class ModelRoute:
    profile_id: str
    profile_name: str
    provider: str
    base_url: str
    credential_ref: str
    model: str
    timeout_seconds: float
    max_retries: int
    assignment_source: Literal["stage", "agent", "global"]

    def __post_init__(self) -> None:
        if self.assignment_source not in ASSIGNMENT_SOURCES:
            raise _error("assignment_source 必须是 stage、agent 或 global")
        profile = ModelProfile(
            id=self.profile_id,
            name=self.profile_name,
            provider=self.provider,
            base_url=self.base_url,
            credential_ref=self.credential_ref,
            model=self.model,
            timeout_seconds=self.timeout_seconds,
            max_retries=self.max_retries,
            enabled=True,
        )
        object.__setattr__(self, "profile_id", profile.id)
        object.__setattr__(self, "profile_name", profile.name)
        object.__setattr__(self, "provider", profile.provider)
        object.__setattr__(self, "base_url", profile.base_url)
        object.__setattr__(self, "credential_ref", profile.credential_ref)
        object.__setattr__(self, "model", profile.model)
        object.__setattr__(self, "timeout_seconds", profile.timeout_seconds)
        object.__setattr__(self, "max_retries", profile.max_retries)

    def to_document(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "profile_name": self.profile_name,
            "provider": self.provider,
            "base_url": self.base_url,
            "credential_ref": self.credential_ref,
            "model": self.model,
            "timeout_seconds": self.timeout_seconds,
            "max_retries": self.max_retries,
            "assignment_source": self.assignment_source,
        }


def _model_profile_from_document(value: Any, *, field_name: str) -> ModelProfile:
    profile_object = _require_exact_object(
        value,
        field_name=field_name,
        fields=MODEL_PROFILE_FIELDS,
    )
    return ModelProfile(
        id=profile_object["id"],
        name=profile_object["name"],
        provider=profile_object["provider"],
        base_url=profile_object["base_url"],
        credential_ref=profile_object["credential_ref"],
        model=profile_object["model"],
        timeout_seconds=profile_object["timeout_seconds"],
        max_retries=profile_object["max_retries"],
        enabled=profile_object["enabled"],
    )


def load_model_profile(document: Any) -> ModelProfile:
    normalized = _strict_json_clone(document)
    return _model_profile_from_document(normalized, field_name="profile")


def load_model_route(document: Any) -> ModelRoute:
    normalized = _strict_json_clone(document)
    route_object = _require_exact_object(
        normalized,
        field_name="route",
        fields=MODEL_ROUTE_FIELDS,
    )
    return ModelRoute(**route_object)


@dataclass(frozen=True, slots=True)
class ModelRegistry:
    profiles: tuple[ModelProfile, ...]
    assignments: ModelAssignments
    profiles_by_id: Mapping[str, ModelProfile] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        profiles = tuple(self.profiles)
        profiles_by_id: dict[str, ModelProfile] = {}
        for profile in profiles:
            if not isinstance(profile, ModelProfile):
                raise _error("profiles 每一项都必须是 ModelProfile")
            if profile.id in profiles_by_id:
                raise _error(f"profile id 重复：{profile.id}")
            profiles_by_id[profile.id] = profile
        if not isinstance(self.assignments, ModelAssignments):
            raise _error("assignments 必须是 ModelAssignments")
        references = [
            ("assignments.global_default", self.assignments.global_default),
            *(
                (f"assignments.agents.{agent_id}", profile_id)
                for agent_id, profile_id in self.assignments.agents.items()
            ),
            *(
                (f"assignments.stages.{stage_id}", profile_id)
                for stage_id, profile_id in self.assignments.stages.items()
            ),
        ]
        for field_name, profile_id in references:
            profile = profiles_by_id.get(profile_id)
            if profile is None:
                raise _error(f"{field_name} 引用了不存在的 profile：{profile_id}")
            if not profile.enabled:
                raise _error(f"{field_name} 不得引用已禁用的 profile：{profile_id}")
        object.__setattr__(self, "profiles", profiles)
        object.__setattr__(
            self,
            "profiles_by_id",
            MappingProxyType(profiles_by_id),
        )

    def resolve(self, *, stage_id: str, agent_id: str) -> ModelRoute:
        normalized_stage_id = _require_text(stage_id, "stage_id")
        normalized_agent_id = _require_text(agent_id, "agent_id")
        if normalized_stage_id in self.assignments.stages:
            profile_id = self.assignments.stages[normalized_stage_id]
            source: Literal["stage", "agent", "global"] = "stage"
        elif normalized_agent_id in self.assignments.agents:
            profile_id = self.assignments.agents[normalized_agent_id]
            source = "agent"
        else:
            profile_id = self.assignments.global_default
            source = "global"
        profile = self.profiles_by_id[profile_id]
        return ModelRoute(
            profile_id=profile.id,
            profile_name=profile.name,
            provider=profile.provider,
            base_url=profile.base_url,
            credential_ref=profile.credential_ref,
            model=profile.model,
            timeout_seconds=profile.timeout_seconds,
            max_retries=profile.max_retries,
            assignment_source=source,
        )

    def effective_by_stage(self, workflow: Any) -> Mapping[str, ModelRoute]:
        stage_order = getattr(workflow, "stage_order", None)
        stages_by_id = getattr(workflow, "stages_by_id", None)
        if isinstance(stage_order, (str, bytes)) or not isinstance(
            stage_order, (list, tuple)
        ):
            raise _error("workflow.stage_order 必须是阶段数组")
        if not isinstance(stages_by_id, Mapping):
            raise _error("workflow.stages_by_id 必须是阶段映射")
        effective: dict[str, ModelRoute] = {}
        for raw_stage_id in stage_order:
            stage_id = _require_text(raw_stage_id, "workflow.stage_order 中的项")
            if stage_id not in stages_by_id:
                raise _error(f"workflow.stages_by_id 缺少阶段：{stage_id}")
            stage = stages_by_id[stage_id]
            if getattr(stage, "kind", None) != "agent":
                continue
            effective[stage_id] = self.resolve(
                stage_id=stage_id,
                agent_id=getattr(stage, "owner", None),
            )
        return MappingProxyType(effective)

    def to_document(self) -> dict[str, Any]:
        return {
            "profiles": [profile.to_document() for profile in self.profiles],
            "assignments": self.assignments.to_document(),
        }

    def public_view(self, credentials: Mapping[str, str]) -> dict[str, Any]:
        if not isinstance(credentials, Mapping):
            raise _error("credentials 必须是字符串映射")
        profiles: list[dict[str, Any]] = []
        for profile in self.profiles:
            credential = credentials.get(profile.credential_ref)
            profiles.append(
                {
                    "id": profile.id,
                    "name": profile.name,
                    "provider": profile.provider,
                    "base_url": profile.base_url,
                    "model": profile.model,
                    "timeout_seconds": profile.timeout_seconds,
                    "max_retries": profile.max_retries,
                    "enabled": profile.enabled,
                    "persisted": True,
                    "credential_configured": isinstance(credential, str)
                    and bool(credential.strip()),
                }
            )
        return {
            "profiles": profiles,
            "assignments": self.assignments.to_document(),
        }


def load_model_registry(document: Any) -> ModelRegistry:
    normalized = _strict_json_clone(document)
    document_object = _require_exact_object(
        normalized,
        field_name="document",
        fields=DOCUMENT_FIELDS,
    )
    profile_documents = document_object["profiles"]
    if not isinstance(profile_documents, list):
        raise _error("profiles 必须是数组")
    profiles: list[ModelProfile] = []
    for index, profile_document in enumerate(profile_documents):
        profiles.append(
            _model_profile_from_document(
                profile_document,
                field_name=f"profiles[{index}]",
            )
        )
    assignment_object = _require_exact_object(
        document_object["assignments"],
        field_name="assignments",
        fields=ASSIGNMENT_FIELDS,
    )
    assignments = ModelAssignments(
        global_default=assignment_object["global_default"],
        agents=assignment_object["agents"],
        stages=assignment_object["stages"],
    )
    return ModelRegistry(profiles=tuple(profiles), assignments=assignments)


__all__ = [
    "MODEL_PROFILE_FIELDS",
    "MODEL_ROUTE_FIELDS",
    "ModelAssignments",
    "ModelProfile",
    "ModelRegistry",
    "ModelRoute",
    "load_model_profile",
    "load_model_registry",
    "load_model_route",
]
