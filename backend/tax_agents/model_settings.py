from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from threading import Lock, RLock
import time
from typing import Any

from tax_agents.model_gateway import ModelGatewaySettings
from tax_agents.model_routing import ModelProfile, ModelRegistry, load_model_registry


SCHEMA_VERSION = 1
STATE_FIELDS = frozenset(
    {
        "schema_version",
        "revision",
        "updated_at",
        "registry",
        "verifications",
        "history",
    }
)
CONNECTION_FIELDS = (
    "base_url",
    "credential_ref",
    "model",
    "timeout_seconds",
    "max_retries",
)
VERIFICATION_FIELDS = frozenset({"fingerprint", "verified_at"})
REPLACE_AUDIT_FIELDS = frozenset(
    {
        "action",
        "revision",
        "actor",
        "changed_at",
        "added_profile_ids",
        "removed_profile_ids",
        "changed_profile_ids",
        "assignment_changed",
    }
)
VERIFY_AUDIT_FIELDS = frozenset(
    {"action", "revision", "actor", "changed_at", "profile_id"}
)
SHA256_PATTERN = re.compile(r"[0-9a-f]{64}\Z")
SENSITIVE_ACTOR_VALUE_PATTERN = re.compile(
    r"(?i)((?<![A-Za-z0-9])(?:[A-Za-z0-9]+[_-])*"
    r"(?:api[_ -]?key|access[_ -]?token|token|password|secret(?:[_ -]?key)?)"
    r"\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)
AUTHORIZATION_PATTERN = re.compile(r"(?i)\b(Bearer|Basic)\s+[^\s,;]+")
_PATH_LOCKS_GUARD = Lock()
_PATH_LOCKS: dict[Path, _InterProcessRLock] = {}


def _error(message: str) -> ValueError:
    return ValueError(f"模型设置错误：{message}")


class ModelSettingsRevisionConflict(ValueError):
    pass


def _require_text(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _error(f"{field_name} 必须是非空字符串")
    return value.strip()


def _require_revision(value: Any) -> int:
    if type(value) is not int or value < 1:
        raise _error("expected_revision 必须是正整数")
    return value


def _sanitize_actor(value: Any, credentials: Mapping[str, str]) -> str:
    actor = _require_text(value, "actor")
    literal_secrets: set[str] = set()
    for credential in credentials.values():
        if not isinstance(credential, str) or not credential.strip():
            continue
        literal_secrets.add(credential)
        literal_secrets.add(credential.strip())
    for secret in sorted(literal_secrets, key=len, reverse=True):
        actor = actor.replace(secret, "[REDACTED]")
    actor = SENSITIVE_ACTOR_VALUE_PATTERN.sub(r"\1[REDACTED]", actor)
    return AUTHORIZATION_PATTERN.sub(r"\1 [REDACTED]", actor)


class _InterProcessRLock:
    def __init__(self, settings_path: Path) -> None:
        self._settings_path = settings_path
        self._lock_path = settings_path.with_name(f".{settings_path.name}.lock")
        self._thread_lock = RLock()
        self._depth = 0
        self._descriptor: int | None = None
        self._pid = os.getpid()

    def _ensure_process(self) -> None:
        current_pid = os.getpid()
        if self._pid == current_pid:
            return
        descriptor = self._descriptor
        self._thread_lock = RLock()
        self._depth = 0
        self._descriptor = None
        self._pid = current_pid
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass

    def __enter__(self) -> _InterProcessRLock:
        self._ensure_process()
        self._thread_lock.acquire()
        try:
            if self._depth == 0:
                self._descriptor = self._acquire_process_lock()
            self._depth += 1
            return self
        except BaseException:
            self._thread_lock.release()
            raise

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        release_error: BaseException | None = None
        try:
            self._depth -= 1
            if self._depth == 0:
                descriptor = self._descriptor
                self._descriptor = None
                if descriptor is not None:
                    try:
                        self._release_process_lock(descriptor)
                    except BaseException as exc:
                        release_error = exc
        finally:
            self._thread_lock.release()
        if release_error is not None:
            raise release_error

    def _acquire_process_lock(self) -> int:
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
        descriptor = os.open(self._lock_path, flags, 0o600)
        try:
            if os.fstat(descriptor).st_size == 0:
                os.write(descriptor, b"\0")
                os.fsync(descriptor)
            os.lseek(descriptor, 0, os.SEEK_SET)
            if os.name == "nt":
                import msvcrt

                retry_errors = {
                    errno.EACCES,
                    errno.EAGAIN,
                    getattr(errno, "EDEADLK", errno.EACCES),
                }
                while True:
                    try:
                        msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                        break
                    except OSError as exc:
                        if exc.errno not in retry_errors:
                            raise
                        time.sleep(0.01)
            else:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_EX)
            return descriptor
        except BaseException:
            os.close(descriptor)
            raise

    @staticmethod
    def _release_process_lock(descriptor: int) -> None:
        try:
            os.lseek(descriptor, 0, os.SEEK_SET)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def _path_lock(path: Path) -> _InterProcessRLock:
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(path)
        if lock is None:
            lock = _InterProcessRLock(path)
            _PATH_LOCKS[path] = lock
        return lock


def _utc_timestamp(clock: Callable[[], datetime]) -> str:
    instant = clock()
    if not isinstance(instant, datetime):
        raise _error("clock 必须返回 datetime")
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise _error("clock 必须返回带时区的 datetime")
    return instant.astimezone(UTC).isoformat(timespec="microseconds").replace(
        "+00:00", "Z"
    )


def _validate_timestamp(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise _error(f"{field_name} 必须是 UTC ISO Z 时间")
    try:
        instant = datetime.fromisoformat(f"{value[:-1]}+00:00")
    except ValueError as exc:
        raise _error(f"{field_name} 必须是 UTC ISO Z 时间") from exc
    if instant.utcoffset() is None or instant.utcoffset().total_seconds() != 0:
        raise _error(f"{field_name} 必须是 UTC ISO Z 时间")
    return value


def _strict_json_load(text: str) -> Any:
    def reject_constant(value: str) -> None:
        raise _error(f"JSON 不允许非有限数值：{value}")

    def reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise _error(f"JSON 对象包含重复字段：{key}")
            result[key] = value
        return result

    try:
        return json.loads(
            text,
            parse_constant=reject_constant,
            object_pairs_hook=reject_duplicate_keys,
        )
    except json.JSONDecodeError as exc:
        raise _error("模型设置文件不是有效 JSON") from exc


def _validate_id_list(value: Any, field_name: str) -> None:
    if not isinstance(value, list):
        raise _error(f"{field_name} 必须是数组")
    if any(not isinstance(item, str) or not item.strip() for item in value):
        raise _error(f"{field_name} 只能包含非空字符串")
    if value != sorted(set(value)):
        raise _error(f"{field_name} 必须去重并按字典序排列")


def _validate_history(
    history: Any,
    *,
    revision: int,
    updated_at: str,
) -> None:
    if not isinstance(history, list) or len(history) > 100:
        raise _error("history 必须是最多 100 项的数组")
    if len(history) != min(revision - 1, 100):
        raise _error("history 与 revision 不一致")
    expected_revisions = list(range(revision - len(history) + 1, revision + 1))
    for index, (entry, expected_revision) in enumerate(
        zip(history, expected_revisions, strict=True)
    ):
        if not isinstance(entry, dict):
            raise _error(f"history[{index}] 必须是对象")
        action = entry.get("action")
        expected_fields = (
            REPLACE_AUDIT_FIELDS
            if action == "replace_registry"
            else VERIFY_AUDIT_FIELDS
            if action == "mark_verified"
            else None
        )
        if expected_fields is None or set(entry) != expected_fields:
            raise _error(f"history[{index}] 审计字段无效")
        if type(entry["revision"]) is not int or entry["revision"] != expected_revision:
            raise _error(f"history[{index}].revision 与文件 revision 不一致")
        actor = entry["actor"]
        if not isinstance(actor, str) or not actor.strip() or actor != actor.strip():
            raise _error(f"history[{index}].actor 必须是非空字符串")
        _validate_timestamp(entry["changed_at"], f"history[{index}].changed_at")
        if action == "replace_registry":
            for field_name in (
                "added_profile_ids",
                "removed_profile_ids",
                "changed_profile_ids",
            ):
                _validate_id_list(entry[field_name], f"history[{index}].{field_name}")
            if type(entry["assignment_changed"]) is not bool:
                raise _error(f"history[{index}].assignment_changed 必须是布尔值")
        else:
            profile_id = entry["profile_id"]
            if (
                not isinstance(profile_id, str)
                or not profile_id.strip()
                or profile_id != profile_id.strip()
            ):
                raise _error(f"history[{index}].profile_id 必须是非空字符串")
    if history and history[-1]["changed_at"] != updated_at:
        raise _error("updated_at 与最近审计时间不一致")


def _validate_verifications(
    verifications: Any,
    *,
    registry: ModelRegistry,
) -> None:
    if not isinstance(verifications, dict):
        raise _error("verifications 必须是对象")
    for profile_id, record in verifications.items():
        if profile_id not in registry.profiles_by_id:
            raise _error(f"verifications 引用了不存在的 profile：{profile_id}")
        if not isinstance(record, dict) or set(record) != VERIFICATION_FIELDS:
            raise _error(f"verifications.{profile_id} 字段无效")
        fingerprint = record["fingerprint"]
        if not isinstance(fingerprint, str) or SHA256_PATTERN.fullmatch(fingerprint) is None:
            raise _error(f"verifications.{profile_id}.fingerprint 必须是 SHA-256")
        _validate_timestamp(
            record["verified_at"],
            f"verifications.{profile_id}.verified_at",
        )


def _validate_history_redaction(
    history: list[dict[str, Any]],
    credentials: Mapping[str, str],
) -> None:
    for index, entry in enumerate(history):
        actor = entry["actor"]
        if _sanitize_actor(actor, credentials) != actor:
            raise _error(f"history[{index}].actor 包含未脱敏敏感值")


def _atomic_write_json(path: Path, document: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(
        document,
        ensure_ascii=False,
        sort_keys=True,
        indent=2,
        allow_nan=False,
    ) + "\n"
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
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


def _connection_fingerprint(profile: ModelProfile) -> str:
    profile_document = profile.to_document()
    payload = {field: profile_document[field] for field in CONNECTION_FIELDS}
    serialized = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _assigned_profile_ids(registry: ModelRegistry) -> set[str]:
    assignments = registry.assignments
    return {
        assignments.global_default,
        *assignments.agents.values(),
        *assignments.stages.values(),
    }


def _is_verified_state(
    state: Mapping[str, Any],
    registry: ModelRegistry,
    profile_id: str,
    credentials: Mapping[str, str],
) -> bool:
    profile = registry.profiles_by_id.get(profile_id)
    credential = None if profile is None else credentials.get(profile.credential_ref)
    record = state["verifications"].get(profile_id)
    return (
        profile is not None
        and isinstance(credential, str)
        and bool(credential.strip())
        and isinstance(record, dict)
        and record.get("fingerprint") == _connection_fingerprint(profile)
    )


def _build_public_view(
    state: Mapping[str, Any],
    registry: ModelRegistry,
    credentials: Mapping[str, str],
) -> dict[str, Any]:
    view = registry.public_view(credentials)
    for profile in view["profiles"]:
        profile["connection_status"] = (
            "verified"
            if _is_verified_state(state, registry, profile["id"], credentials)
            else "unverified"
        )
    return {
        "revision": state["revision"],
        "updated_at": state["updated_at"],
        "profiles": view["profiles"],
        "assignments": view["assignments"],
        "history": json.loads(
            json.dumps(state["history"], ensure_ascii=False, allow_nan=False)
        ),
    }


def _load_state(path: Path) -> tuple[dict[str, Any], ModelRegistry]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise _error("模型设置文件不是有效 JSON") from exc
    document = _strict_json_load(text)
    if not isinstance(document, dict) or set(document) != STATE_FIELDS:
        raise _error("模型设置文件顶层字段不完整")
    if type(document["schema_version"]) is not int or document["schema_version"] != SCHEMA_VERSION:
        raise _error("不支持的模型设置 schema_version")
    revision = document["revision"]
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
        raise _error("revision 必须是正整数")
    updated_at = _validate_timestamp(document["updated_at"], "updated_at")
    registry = load_model_registry(document["registry"])
    _validate_verifications(document["verifications"], registry=registry)
    _validate_history(
        document["history"],
        revision=revision,
        updated_at=updated_at,
    )
    return document, registry


def build_default_model_registry(
    settings: ModelGatewaySettings,
    *,
    credential_ref: str,
    name: str = "默认模型",
    provider: str = "openai_compatible",
) -> ModelRegistry:
    if not isinstance(settings, ModelGatewaySettings):
        raise _error("settings 必须是 ModelGatewaySettings")
    return load_model_registry(
        {
            "profiles": [
                {
                    "id": "default",
                    "name": name,
                    "provider": provider,
                    "base_url": settings.base_url,
                    "credential_ref": credential_ref,
                    "model": settings.model,
                    "timeout_seconds": settings.timeout_seconds,
                    "max_retries": settings.max_retries,
                    "enabled": True,
                }
            ],
            "assignments": {
                "global_default": "default",
                "agents": {},
                "stages": {},
            },
        }
    )


class ModelSettingsStore:
    def __init__(
        self,
        path: Path | str,
        *,
        default_registry: ModelRegistry | Mapping[str, Any],
        credentials: Mapping[str, str] | Callable[[], Mapping[str, str]],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        default_verified: bool = False,
    ) -> None:
        if not callable(clock):
            raise _error("clock 必须可调用")
        if not isinstance(credentials, Mapping) and not callable(credentials):
            raise _error("credentials 必须是映射或可调用对象")
        if type(default_verified) is not bool:
            raise _error("default_verified 必须是布尔值")
        self.path = Path(path).expanduser().resolve(strict=False)
        self._credentials = credentials
        self._clock = clock
        self._lock = _path_lock(self.path)
        with self._lock:
            if self.path.exists():
                state, registry = _load_state(self.path)
                credentials_snapshot = self._credential_values()
                _validate_history_redaction(
                    state["history"],
                    credentials_snapshot,
                )
                self._state = state
                self._registry = registry
                return
            if isinstance(default_registry, ModelRegistry):
                registry = load_model_registry(default_registry.to_document())
            else:
                registry = load_model_registry(default_registry)
            timestamp = _utc_timestamp(self._clock)
            verifications = (
                {
                    profile.id: {
                        "fingerprint": _connection_fingerprint(profile),
                        "verified_at": timestamp,
                    }
                    for profile in registry.profiles
                    if profile.enabled
                }
                if default_verified
                else {}
            )
            state = {
                "schema_version": SCHEMA_VERSION,
                "revision": 1,
                "updated_at": timestamp,
                "registry": registry.to_document(),
                "verifications": verifications,
                "history": [],
            }
            _atomic_write_json(self.path, state)
            self._state = state
            self._registry = registry

    def _refresh(self, credentials: Mapping[str, str]) -> None:
        state, registry = _load_state(self.path)
        _validate_history_redaction(state["history"], credentials)
        self._state = state
        self._registry = registry

    def _credential_values(self) -> Mapping[str, str]:
        values = self._credentials() if callable(self._credentials) else self._credentials
        if not isinstance(values, Mapping):
            raise _error("credentials 可调用对象必须返回映射")
        return dict(values)

    def transaction_lock(self) -> _InterProcessRLock:
        return self._lock

    def public_view(self) -> dict[str, Any]:
        with self._lock:
            credentials = self._credential_values()
            self._refresh(credentials)
            return _build_public_view(self._state, self._registry, credentials)

    def registry_snapshot(
        self,
        *,
        required_verified_profile_id: str | None = None,
        require_assigned_profiles_verified: bool = False,
    ) -> tuple[int, ModelRegistry]:
        if type(require_assigned_profiles_verified) is not bool:
            raise _error("require_assigned_profiles_verified 必须是布尔值")
        required_profile_id = (
            None
            if required_verified_profile_id is None
            else _require_text(
                required_verified_profile_id,
                "required_verified_profile_id",
            )
        )
        with self._lock:
            credentials = self._credential_values()
            self._refresh(credentials)
            required_profile_ids = set()
            if require_assigned_profiles_verified:
                required_profile_ids.update(_assigned_profile_ids(self._registry))
            if required_profile_id is not None:
                required_profile_ids.add(required_profile_id)
            for profile_id in sorted(required_profile_ids):
                profile = self._registry.profiles_by_id.get(profile_id)
                if profile is None:
                    raise _error(f"profile 不存在：{profile_id}")
                if not profile.enabled:
                    raise _error(f"profile 已禁用：{profile_id}")
                if not self._is_verified(profile_id, credentials):
                    raise _error(f"profile 未验证：{profile_id}")
            registry = load_model_registry(self._registry.to_document())
            return self._state["revision"], registry

    def _is_verified(
        self,
        profile_id: str,
        credentials: Mapping[str, str],
    ) -> bool:
        return _is_verified_state(
            self._state,
            self._registry,
            profile_id,
            credentials,
        )

    def is_verified(self, profile_id: str) -> bool:
        with self._lock:
            credentials = self._credential_values()
            self._refresh(credentials)
            return self._is_verified(profile_id, credentials)

    def mark_verified(
        self,
        profile_id: str,
        expected_revision: int,
        actor: str,
    ) -> dict[str, Any]:
        normalized_profile_id = _require_text(profile_id, "profile_id")
        normalized_revision = _require_revision(expected_revision)
        normalized_actor_input = _require_text(actor, "actor")
        with self._lock:
            credentials = self._credential_values()
            self._refresh(credentials)
            current_revision = self._state["revision"]
            if current_revision != normalized_revision:
                raise ModelSettingsRevisionConflict(
                    f"模型设置修订冲突：期望 {normalized_revision}，"
                    f"当前 {current_revision}"
                )
            profile = self._registry.profiles_by_id.get(normalized_profile_id)
            if profile is None:
                raise _error(f"profile 不存在：{normalized_profile_id}")
            if not profile.enabled:
                raise _error(f"profile 已禁用：{normalized_profile_id}")
            credential = credentials.get(profile.credential_ref)
            if not isinstance(credential, str) or not credential.strip():
                raise _error(f"profile 凭据未配置：{normalized_profile_id}")
            normalized_actor = _sanitize_actor(normalized_actor_input, credentials)
            timestamp = _utc_timestamp(self._clock)
            next_revision = current_revision + 1
            state = json.loads(json.dumps(self._state, ensure_ascii=False))
            state["revision"] = next_revision
            state["updated_at"] = timestamp
            state["verifications"][normalized_profile_id] = {
                "fingerprint": _connection_fingerprint(profile),
                "verified_at": timestamp,
            }
            state["history"].append(
                {
                    "action": "mark_verified",
                    "revision": next_revision,
                    "actor": normalized_actor,
                    "changed_at": timestamp,
                    "profile_id": normalized_profile_id,
                }
            )
            state["history"] = state["history"][-100:]
            result = _build_public_view(state, self._registry, credentials)
            _atomic_write_json(self.path, state)
            self._state = state
            return result

    def replace_registry(
        self,
        document: Any,
        expected_revision: int,
        actor: str,
    ) -> dict[str, Any]:
        normalized_revision = _require_revision(expected_revision)
        normalized_actor_input = _require_text(actor, "actor")
        with self._lock:
            credentials = self._credential_values()
            self._refresh(credentials)
            current_revision = self._state["revision"]
            if current_revision != normalized_revision:
                raise ModelSettingsRevisionConflict(
                    f"模型设置修订冲突：期望 {normalized_revision}，"
                    f"当前 {current_revision}"
                )
            registry = load_model_registry(document)
            current_profiles = self._registry.profiles_by_id
            next_profiles = registry.profiles_by_id
            current_ids = set(current_profiles)
            next_ids = set(next_profiles)
            retained_verifications: dict[str, Any] = {}
            for profile_id in current_ids & next_ids:
                if not self._is_verified(profile_id, credentials):
                    continue
                if _connection_fingerprint(
                    current_profiles[profile_id]
                ) == _connection_fingerprint(next_profiles[profile_id]):
                    retained_verifications[profile_id] = json.loads(
                        json.dumps(
                            self._state["verifications"][profile_id],
                            ensure_ascii=False,
                        )
                    )
            unverified_assignments = sorted(
                _assigned_profile_ids(registry) - set(retained_verifications)
            )
            if unverified_assignments:
                raise _error(
                    "assignments 只能引用已验证 profile："
                    + ", ".join(unverified_assignments)
                )
            normalized_actor = _sanitize_actor(normalized_actor_input, credentials)
            timestamp = _utc_timestamp(self._clock)
            next_revision = current_revision + 1
            changed_ids = sorted(
                profile_id
                for profile_id in current_ids & next_ids
                if current_profiles[profile_id].to_document()
                != next_profiles[profile_id].to_document()
            )
            history = json.loads(
                json.dumps(self._state["history"], ensure_ascii=False)
            )
            history.append(
                {
                    "action": "replace_registry",
                    "revision": next_revision,
                    "actor": normalized_actor,
                    "changed_at": timestamp,
                    "added_profile_ids": sorted(next_ids - current_ids),
                    "removed_profile_ids": sorted(current_ids - next_ids),
                    "changed_profile_ids": changed_ids,
                    "assignment_changed": (
                        self._registry.assignments.to_document()
                        != registry.assignments.to_document()
                    ),
                }
            )
            state = {
                "schema_version": SCHEMA_VERSION,
                "revision": next_revision,
                "updated_at": timestamp,
                "registry": registry.to_document(),
                "verifications": retained_verifications,
                "history": history[-100:],
            }
            result = _build_public_view(state, registry, credentials)
            _atomic_write_json(self.path, state)
            self._state = state
            self._registry = registry
            return result


__all__ = [
    "ModelSettingsRevisionConflict",
    "ModelSettingsStore",
    "build_default_model_registry",
]
