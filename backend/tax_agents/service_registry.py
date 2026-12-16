from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import re
from typing import Any, Literal


_SERVICE_ID_PATTERN = re.compile(r"[a-z][a-z0-9-]{1,63}\Z")
_ROLE_PATTERN = re.compile(r"[a-z][a-z0-9_]{1,63}\Z")


@dataclass(frozen=True, slots=True)
class ServiceRegistration:
    service_id: str
    role: str
    visibility: Literal["public", "internal"]
    port: int
    status_provider: Callable[[], Mapping[str, Any]] = field(repr=False)

    def __post_init__(self) -> None:
        if _SERVICE_ID_PATTERN.fullmatch(self.service_id) is None:
            raise ValueError("service_id 无效")
        if _ROLE_PATTERN.fullmatch(self.role) is None:
            raise ValueError("role 无效")
        if self.visibility not in {"public", "internal"}:
            raise ValueError("visibility 无效")
        if (
            isinstance(self.port, bool)
            or not isinstance(self.port, int)
            or not 1 <= self.port <= 65535
        ):
            raise ValueError("port 无效")
        if not callable(self.status_provider):
            raise ValueError("status_provider 必须可调用")


class ServiceRegistry:
    def __init__(
        self,
        *,
        control_plane_id: str,
        control_plane_version: str,
        services: Sequence[ServiceRegistration],
    ) -> None:
        if _SERVICE_ID_PATTERN.fullmatch(control_plane_id) is None:
            raise ValueError("control_plane_id 无效")
        if not isinstance(control_plane_version, str) or not control_plane_version:
            raise ValueError("control_plane_version 无效")
        selected = tuple(services)
        if any(not isinstance(item, ServiceRegistration) for item in selected):
            raise ValueError("services 只能包含 ServiceRegistration")
        identifiers = [item.service_id for item in selected]
        if len(identifiers) != len(set(identifiers)):
            raise ValueError("service_id 不能重复")
        self._control_plane_id = control_plane_id
        self._control_plane_version = control_plane_version
        self._services = selected

    @staticmethod
    def _service_view(registration: ServiceRegistration) -> dict[str, Any]:
        base = {
            "service_id": registration.service_id,
            "role": registration.role,
            "visibility": registration.visibility,
            "port": registration.port,
        }
        try:
            raw = registration.status_provider()
        except Exception:
            return {
                **base,
                "status": "offline",
                "error_code": "STATUS_CHECK_FAILED",
            }
        if not isinstance(raw, Mapping):
            return {
                **base,
                "status": "offline",
                "error_code": "STATUS_RESPONSE_INVALID",
            }
        raw_status = raw.get("service", raw.get("status"))
        selected_status = (
            raw_status
            if raw_status in {"online", "degraded", "offline"}
            else "offline"
        )
        view: dict[str, Any] = {**base, "status": selected_status}
        if isinstance(raw.get("identity_verified"), bool):
            view["identity_verified"] = raw["identity_verified"]
        contract_version = raw.get("contract_version")
        if (
            isinstance(contract_version, str)
            and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", contract_version)
            is not None
        ):
            view["contract_version"] = contract_version
        error_code = raw.get("error_code")
        if isinstance(error_code, str) and error_code:
            view["error_code"] = error_code[:128]
        return view

    def snapshot(self) -> dict[str, Any]:
        services = [self._service_view(item) for item in self._services]
        return {
            "control_plane": {
                "service_id": self._control_plane_id,
                "version": self._control_plane_version,
                "status": "online",
            },
            "overall_status": (
                "online"
                if all(item["status"] == "online" for item in services)
                else "degraded"
            ),
            "services": services,
        }


__all__ = ["ServiceRegistration", "ServiceRegistry"]
