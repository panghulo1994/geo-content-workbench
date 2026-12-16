"""Public API, loaded on demand so execution runners can bind paths first."""
from importlib import import_module

_EXPORT_MODULES = {
    "StateStore": "state_store", "ControlService": "control_service",
    "ModelGatewayRouter": "model_gateway", "ModelGatewaySettings": "model_gateway",
    "UnifiedModelGateway": "model_gateway", "create_app": "api",
    "build_workflow_runtime": "workflow_runtime", "build_safe_fill_executors": "safe_fill",
    "load_project_config": "config", "load_model_gateway_settings": "model_gateway",
    "load_workflow_runtime": "workflow_runtime", "validate_project_config": "config",
}


def __getattr__(name):
    module_name = _EXPORT_MODULES.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module("." + module_name, __name__), name)
    globals()[name] = value
    return value

__all__ = [
    "StateStore",
    "ControlService",
    "ModelGatewayRouter",
    "ModelGatewaySettings",
    "UnifiedModelGateway",
    "create_app",
    "build_workflow_runtime",
    "build_safe_fill_executors",
    "load_project_config",
    "load_model_gateway_settings",
    "load_workflow_runtime",
    "validate_project_config",
]
