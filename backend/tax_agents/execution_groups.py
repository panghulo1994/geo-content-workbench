"""Resolve an execution group to one device per role.

The default group is the current single machine. A missing group id means that
machine. A new group never falls back to another group's device.

Supports SQLite backing store with atomic pairing codes and legacy JSON import.
"""

from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
from typing import Any
import uuid

DEFAULT_GROUP = "laoyan"

ROLE_ACTIONS: dict[str, frozenset[str]] = {
    "browser": frozenset({
        "preflight", "probe", "fill_draft", "verify_draft", "ensure_browser",
        "probe_comment", "ensure_comment_page", "fill_comment_draft",
        "verify_comment", "harvest_url", "acquire_browser", "heartbeat_browser",
        "release_browser",
    }),
    "media": frozenset({"media_render_cover", "media_render_video"}),
    "data": frozenset({"data_request", "operator_support"}),
    "geo": frozenset({"geo_request"}),
}

ROLE_BY_ACTION: dict[str, str] = {
    action: role for role, actions in ROLE_ACTIONS.items() for action in actions
}


class ExecutionGroupError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def normalize_group_id(group_id: str | None) -> str:
    if group_id is None or group_id == "":
        return DEFAULT_GROUP
    if (not isinstance(group_id, str) or group_id != group_id.strip()
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}", group_id) is None):
        raise ExecutionGroupError("EXECUTION_GROUP_REQUIRED", "执行组标识无效")
    return group_id


def assert_group_unchanged(current: str | None, proposed: str | None) -> None:
    """A saved group cannot move. Empty and the default name are the same group."""
    if proposed is None:
        return
    current_norm = normalize_group_id(current)
    proposed_norm = normalize_group_id(proposed)
    if current is not None and current_norm != proposed_norm:
        raise ExecutionGroupError(
            "EXECUTION_GROUP_IMMUTABLE",
            "任务的执行组在创建后不能修改",
        )


def resolve_device(
    group_id: str | None,
    action: str,
    devices_by_group: Mapping[str, Mapping[str, str]],
    *,
    enabled: Mapping[str, bool] | None = None,
    online: Mapping[str, bool] | None = None,
) -> str:
    group = normalize_group_id(group_id)
    role = ROLE_BY_ACTION.get(action)
    if role is None:
        raise ExecutionGroupError("EXECUTION_GROUP_REQUIRED", f"动作没有执行角色：{action}")
    group_devices = devices_by_group.get(group)
    if group_devices is None or role not in group_devices:
        raise ExecutionGroupError("EXECUTION_GROUP_OFFLINE", "执行组没有这个角色的设备")
    device_id = group_devices[role]
    if enabled is not None and not enabled.get(device_id, False):
        raise ExecutionGroupError("EXECUTION_GROUP_OFFLINE", "执行节点离线或已吊销")
    if online is not None and not online.get(device_id, False):
        raise ExecutionGroupError("EXECUTION_GROUP_OFFLINE", "执行节点离线或已吊销")
    return device_id


def group_by_device(
    devices_by_group: Mapping[str, Mapping[str, str]],
) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for group, roles in devices_by_group.items():
        for role, device_id in roles.items():
            if device_id in mapping and mapping[device_id] != group:
                raise ExecutionGroupError("EXECUTION_GROUP_REQUIRED", "设备不能跨执行组复用")
            mapping[device_id] = group
    return mapping


def target_for_dispatch(
    default_device_id: str,
    action: str,
    execution_group: str | None,
    devices_by_group: Mapping[str, Mapping[str, str]] | None,
    *,
    enabled: Mapping[str, bool] | None = None,
    online: Mapping[str, bool] | None = None,
) -> str:
    """Keep the process-bound device unless the caller names another group."""
    if execution_group is None:
        return default_device_id
    if devices_by_group is None:
        raise ExecutionGroupError("EXECUTION_GROUP_OFFLINE", "执行组目录未配置")
    return resolve_device(
        execution_group,
        action,
        devices_by_group,
        enabled=enabled or {},
        online=online or {},
    )


def task_id_from_payload(payload: Mapping[str, Any] | None) -> str | None:
    if not isinstance(payload, Mapping):
        return None
    task_id = payload.get("task_id")
    if isinstance(task_id, str) and task_id:
        return task_id
    params = payload.get("params")
    if isinstance(params, Mapping):
        nested = params.get("task_id")
        if isinstance(nested, str) and nested:
            return nested
    return None


def catalog_from_records(
    records: Iterable[tuple[str, str, Iterable[str], bool]],
) -> tuple[dict[str, dict[str, str]], dict[str, bool]]:
    devices_by_group: dict[str, dict[str, str]] = {}
    enabled: dict[str, bool] = {}
    slots: dict[str, dict[str, list[tuple[str, bool]]]] = {}

    for device_id, group, actions, is_enabled in records:
        roles = {ROLE_BY_ACTION[action] for action in actions if action in ROLE_BY_ACTION}
        if len(roles) != 1:
            raise ExecutionGroupError("EXECUTION_GROUP_REQUIRED", "设备必须只属于一个角色")
        role = next(iter(roles))
        group_id = normalize_group_id(group)
        enabled[device_id] = bool(is_enabled)
        slots.setdefault(group_id, {}).setdefault(role, []).append((device_id, bool(is_enabled)))

    for group_id, role_map in slots.items():
        grp_slot = devices_by_group.setdefault(group_id, {})
        for role, dev_list in role_map.items():
            active = [dev_id for dev_id, en in dev_list if en]
            if len(active) > 1:
                raise ExecutionGroupError("EXECUTION_GROUP_REQUIRED", "执行组的角色存在多个活跃设备冲突")
            elif len(active) == 1:
                grp_slot[role] = active[0]
            elif dev_list:
                # No active device; pick latest recorded revoked device so role does not appear unpaired
                grp_slot[role] = dev_list[-1][0]

    return devices_by_group, enabled

def dispatch_target(
    owner: Any,
    default_device_id: str,
    action: str,
    execution_group: str | None,
    payload: Mapping[str, Any] | None = None,
) -> str:
    group = execution_group
    if group is None and payload is not None:
        task_id = task_id_from_payload(payload)
        resolver = getattr(owner, "_group_for_task", None)
        if task_id and callable(resolver):
            group = resolver(task_id)
    online = getattr(owner, "_device_online", {}) or {}
    provider = getattr(owner, "_device_online_provider", None)
    if callable(provider):
        online = provider() or {}
    return target_for_dispatch(
        default_device_id,
        action,
        group,
        getattr(owner, "_execution_groups", None),
        enabled=getattr(owner, "_device_enabled", {}) or {},
        online=online,
    )


def bind_execution_routing(
    targets: Iterable[Any],
    *,
    devices_by_group: Mapping[str, Mapping[str, str]],
    enabled: Mapping[str, bool],
    online_provider,
    group_for_task,
) -> None:
    for target in targets:
        if target is None:
            continue
        target._execution_groups = devices_by_group
        target._device_enabled = enabled
        target._device_online_provider = online_provider
        target._group_for_task = group_for_task

def role_status(
    devices_by_group: Mapping[str, Mapping[str, str]],
    enabled: Mapping[str, bool],
    online: Mapping[str, bool],
    *,
    group: str | None,
    browser_status: Mapping[str, Any] | None = None,
    geo_status: Mapping[str, Any] | None = None,
    worker_status: Mapping[str, Any] | None = None,
    active_leases_by_device: Mapping[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    group_devices = devices_by_group.get(normalize_group_id(group), {})
    result: dict[str, dict[str, Any]] = {}
    leases = active_leases_by_device or {}

    for role in ("browser", "geo", "media", "data"):
        device_id = group_devices.get(role)
        login_kind = {"browser": "publish", "geo": "geo-model"}.get(role)
        if not device_id:
            result[role] = {"state": "unpaired", "device_id": None, "login_kind": None}
            continue
        if not enabled.get(device_id, False):
            result[role] = {"state": "revoked", "device_id": device_id, "login_kind": None}
            continue
        if not online.get(device_id, False):
            result[role] = {"state": "offline", "device_id": device_id, "login_kind": login_kind}
            continue

        # Priority: executing lease is highest priority if device is online and enabled
        if leases.get(device_id):
            state = "executing"
        else:
            state = "idle"
            if role == "browser":
                b_info = (browser_status or {}).get("browser") or browser_status or {}
                platforms = b_info.get("platforms") or {}
                if any(isinstance(item, Mapping) and item.get("state") == "login_required" for item in platforms.values()):
                    state = "login_required"
                elif b_info.get("status") not in {"online", "ready", None} and b_info.get("state") == "login_required":
                    state = "login_required"
                elif b_info.get("status") == "offline" or b_info.get("state") == "offline":
                    state = "offline"
            elif role == "geo" and isinstance(geo_status, Mapping) and geo_status.get("login_required") is True:
                state = "login_required"
        res_item: dict[str, Any] = {"state": state, "device_id": device_id, "login_kind": login_kind}
        if role == "browser" and browser_status and "last_seen" in browser_status:
            res_item["last_seen"] = browser_status["last_seen"]
        result[role] = res_item

    return result


@dataclass(frozen=True)
class DeviceRecord:
    device_id: str
    execution_group: str
    role: str
    token_sha256: str
    allowed_actions: frozenset[str]
    enabled: bool
    created_at: float
    updated_at: float


class ExecutionGroupStore:
    """Durable SQLite storage for execution groups, devices, and pairing codes.

    Ensures atomic pairing code consumption and dynamic authorization.
    Supports importing legacy JSON configs when starting up.
    """

    def __init__(self, db_path: str | Path | None = None) -> None:
        if db_path is not None:
            self._db_path = str(Path(db_path).resolve())
            self._retained_conn = None
        else:
            # For in-memory database, use a unique URI per instance so stores do not leak state to each other
            mem_id = uuid.uuid4().hex
            self._db_path = f"file:mem_{mem_id}?mode=memory&cache=shared"
            self._retained_conn = sqlite3.connect(self._db_path, uri=True, check_same_thread=False)
            self._retained_conn.execute("PRAGMA foreign_keys = ON")
        self._lock = threading.Lock()
        self._init_db()

    @contextmanager
    def _connection(self):
        conn = sqlite3.connect(self._db_path, timeout=15.0, uri=True, check_same_thread=False)
        conn.execute("PRAGMA foreign_keys = ON")
        if not self._db_path.startswith("file:"):
            conn.execute("PRAGMA journal_mode = WAL")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    def _init_db(self) -> None:
        with self._connection() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS execution_groups (
                    execution_group TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS execution_devices (
                    device_id TEXT PRIMARY KEY,
                    execution_group TEXT NOT NULL,
                    role TEXT NOT NULL,
                    token_sha256 TEXT NOT NULL,
                    allowed_actions_json TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    FOREIGN KEY(execution_group) REFERENCES execution_groups(execution_group) ON DELETE CASCADE
                )
            """)
            conn.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_group_role_enabled
                ON execution_devices(execution_group, role) WHERE enabled = 1
            """)
            conn.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_device_token_sha256
                ON execution_devices(token_sha256)
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS pairing_codes (
                    code_hash TEXT PRIMARY KEY,
                    execution_group TEXT NOT NULL,
                    role TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    used INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                )
            """)

    def import_legacy_json(self, path: Path | None) -> None:
        """Import legacy JSON devices.json into SQLite if not already present.

        Validates strictly before transaction and fails closed.
        """
        if path is None:
            return
        p = Path(path)
        if not p.is_file():
            return
        with p.open("rb") as f:
            raw = f.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ExecutionGroupError("INVALID_REGISTRY", "注册表文件超出大小限制")
        try:
            doc = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise ExecutionGroupError("INVALID_REGISTRY", "注册表 JSON 格式无效") from exc
        devices = doc.get("devices")
        if not isinstance(devices, list) or len(devices) > 256:
            raise ExecutionGroupError("INVALID_REGISTRY", "设备注册表文档无效")

        parsed_records = []
        for item in devices:
            if not isinstance(item, dict):
                raise ExecutionGroupError("INVALID_REGISTRY", "设备记录格式无效")
            dev_id = item.get("device_id")
            token_sha = item.get("token_sha256")
            if not isinstance(dev_id, str) or not isinstance(token_sha, str) or len(token_sha) != 64:
                raise ExecutionGroupError("INVALID_REGISTRY", "设备凭据无效")
            if not re.fullmatch(r"^[0-9a-fA-F]{64}$", token_sha):
                raise ExecutionGroupError("INVALID_REGISTRY", "Token SHA256 格式无效")
            group = normalize_group_id(item.get("execution_group"))
            actions = item.get("allowed_actions", [])
            if not isinstance(actions, list):
                raise ExecutionGroupError("INVALID_REGISTRY", "设备动作列表无效")
            roles = {ROLE_BY_ACTION[a] for a in actions if a in ROLE_BY_ACTION}
            role = next(iter(roles)) if len(roles) == 1 else "browser"
            enabled = 1 if item.get("enabled", True) else 0
            parsed_records.append((dev_id, group, role, token_sha.lower(), actions, enabled))

        now = time.time()
        with self._lock, self._connection() as conn:
            for dev_id, group, role, token_sha, actions, enabled in parsed_records:
                conn.execute("""
                    INSERT OR IGNORE INTO execution_groups (execution_group, name, enabled, created_at, updated_at)
                    VALUES (?, ?, 1, ?, ?)
                """, (group, group, now, now))
                conn.execute("""
                    INSERT OR IGNORE INTO execution_devices
                    (device_id, execution_group, role, token_sha256, allowed_actions_json, enabled, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    dev_id, group, role, token_sha,
                    json.dumps(sorted(actions)), enabled, now, now
                ))

    def create_pairing_code(
        self,
        execution_group: str,
        role: str,
        *,
        name: str | None = None,
        ttl_seconds: float = 600.0,
    ) -> tuple[str, float]:
        """Generate a high-entropy 10-minute pairing code.

        Returns (raw_code, expires_at). The raw code is only returned once; store code_hash only.
        """
        group = normalize_group_id(execution_group)
        if role not in ROLE_ACTIONS:
            raise ExecutionGroupError("INVALID_ROLE", f"无效角色：{role}")

        raw_code = secrets.token_hex(32)
        code_hash = hashlib.sha256(raw_code.encode("utf-8")).hexdigest()
        now = time.time()
        expires_at = now + ttl_seconds

        with self._lock, self._connection() as conn:
            # Check if there is already an active enabled device for this role in this group
            existing = conn.execute("""
                SELECT device_id FROM execution_devices
                WHERE execution_group = ? AND role = ? AND enabled = 1
            """, (group, role)).fetchone()
            if existing is not None:
                raise ExecutionGroupError(
                    "ROLE_ALREADY_PAIRED",
                    f"执行组 {group} 的角色 {role} 已绑定设备 {existing[0]}，需先显式吊销",
                )

            conn.execute("""
                INSERT INTO execution_groups (execution_group, name, enabled, created_at, updated_at)
                VALUES (?, ?, 1, ?, ?)
                ON CONFLICT(execution_group) DO UPDATE SET
                    name = COALESCE(?, execution_groups.name),
                    updated_at = ?
            """, (group, name or group, now, now, name, now))

            conn.execute("""
                INSERT INTO pairing_codes (code_hash, execution_group, role, expires_at, used, created_at)
                VALUES (?, ?, ?, ?, 0, ?)
            """, (code_hash, group, role, expires_at, now))

        return raw_code, expires_at

    def consume_pairing_code(
        self,
        raw_code: str,
        token_sha256: str,
        *,
        role: str | None = None,
        device_id: str | None = None,
    ) -> tuple[str, str, str, frozenset[str]]:
        """Atomically consume pairing code and register the device for the group & role.

        Deactivates any prior active device for the same group + role slot.
        Returns (device_id, execution_group, role, allowed_actions).
        """
        if not isinstance(raw_code, str) or not re.fullmatch(r"^[0-9a-fA-F]{64}$", raw_code):
            raise ExecutionGroupError("INVALID_PAIRING_CODE", "配对码无效")
        if not isinstance(token_sha256, str) or not re.fullmatch(r"^[0-9a-fA-F]{64}$", token_sha256):
            raise ExecutionGroupError("INVALID_TOKEN", "设备 Token SHA256 无效")

        code_hash = hashlib.sha256(raw_code.encode("utf-8")).hexdigest()
        token_sha = token_sha256.lower()
        now = time.time()

        with self._lock, self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("""
                SELECT execution_group, role, expires_at, used
                FROM pairing_codes
                WHERE code_hash = ?
            """, (code_hash,)).fetchone()
            if row is None or row[3] == 1:
                raise ExecutionGroupError("PAIRING_CODE_EXPIRED_OR_USED", "配对码已使用或不存在")
            if row[2] <= now:
                raise ExecutionGroupError("PAIRING_CODE_EXPIRED", "配对码已过期")

            group, code_role = row[0], row[1]
            if role is not None and role != code_role:
                raise ExecutionGroupError("PAIRING_ROLE_MISMATCH", f"配对码角色为 {code_role}，与请求角色 {role} 不匹配")
            role = code_role
            grp_row = conn.execute(
                "SELECT enabled FROM execution_groups WHERE execution_group = ?",
                (group,),
            ).fetchone()
            if grp_row is not None and grp_row[0] == 0:
                raise ExecutionGroupError("EXECUTION_GROUP_DISABLED", f"执行组 {group} 已禁用")
            # Check if role is already paired
            existing = conn.execute("""
                SELECT device_id FROM execution_devices
                WHERE execution_group = ? AND role = ? AND enabled = 1
            """, (group, role)).fetchone()
            if existing is not None:
                raise ExecutionGroupError(
                    "ROLE_ALREADY_PAIRED",
                    f"执行组 {group} 的角色 {role} 已存在活跃设备 {existing[0]}，需先显式吊销",
                )

            # Atomically mark code used
            conn.execute(
                "UPDATE pairing_codes SET used = 1 WHERE code_hash = ?",
                (code_hash,),
            )

            if not device_id:
                device_id = f"{group}-{role}-{secrets.token_hex(4)}"

            actions = ROLE_ACTIONS[role]
            actions_json = json.dumps(sorted(actions))

            try:
                conn.execute("""
                    INSERT INTO execution_devices
                    (device_id, execution_group, role, token_sha256, allowed_actions_json, enabled, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                    ON CONFLICT(device_id) DO UPDATE SET
                        execution_group = excluded.execution_group,
                        role = excluded.role,
                        token_sha256 = excluded.token_sha256,
                        allowed_actions_json = excluded.allowed_actions_json,
                        enabled = 1,
                        updated_at = excluded.updated_at
                """, (device_id, group, role, token_sha, actions_json, now, now))
            except sqlite3.IntegrityError as exc:
                raise ExecutionGroupError("ROLE_ALREADY_PAIRED", "设备凭据冲突或角色已绑定") from exc

            return device_id, group, role, actions

    def revoke_role(self, execution_group: str, role: str) -> str | None:
        """Revoke any active device for this group and role.

        Returns the revoked device_id, or None if none was active.
        """
        group = normalize_group_id(execution_group)
        now = time.time()
        with self._lock, self._connection() as conn:
            row = conn.execute("""
                SELECT device_id FROM execution_devices
                WHERE execution_group = ? AND role = ? AND enabled = 1
            """, (group, role)).fetchone()
            if row is None:
                return None
            dev_id = row[0]
            conn.execute("""
                UPDATE execution_devices
                SET enabled = 0, updated_at = ?
                WHERE device_id = ?
            """, (now, dev_id))
            return dev_id

    def list_groups(self) -> list[dict[str, Any]]:
        with self._connection() as conn:
            rows = conn.execute("""
                SELECT execution_group, name, enabled
                FROM execution_groups
                ORDER BY created_at ASC
            """).fetchall()
            return [
                {
                    "execution_group": row[0],
                    "name": row[1],
                    "enabled": bool(row[2]),
                }
                for row in rows
            ]

    def list_device_records(self) -> list[tuple[str, str, frozenset[str], bool]]:
        with self._connection() as conn:
            rows = conn.execute("""
                SELECT device_id, execution_group, allowed_actions_json, enabled
                FROM execution_devices
            """).fetchall()
            records = []
            for row in rows:
                actions = frozenset(json.loads(row[2]))
                records.append((row[0], row[1], actions, bool(row[3])))
            return records

    def get_device(self, device_id: str) -> DeviceRecord | None:
        with self._connection() as conn:
            row = conn.execute("""
                SELECT device_id, execution_group, role, token_sha256, allowed_actions_json, enabled, created_at, updated_at
                FROM execution_devices
                WHERE device_id = ?
            """, (device_id,)).fetchone()
            if row is None:
                return None
            return DeviceRecord(
                device_id=row[0],
                execution_group=row[1],
                role=row[2],
                token_sha256=row[3],
                allowed_actions=frozenset(json.loads(row[4])),
                enabled=bool(row[5]),
                created_at=row[6],
                updated_at=row[7],
            )

    def get_group_devices(self) -> dict[str, dict[str, str]]:
        """Return {group: {role: device_id}} mapping active device, or latest revoked if none active."""
        with self._connection() as conn:
            rows = conn.execute("""
                SELECT execution_group, role, device_id, enabled
                FROM execution_devices
                ORDER BY created_at ASC
            """).fetchall()
            slots: dict[str, dict[str, list[tuple[str, bool]]]] = {}
            for group, role, dev_id, en in rows:
                slots.setdefault(group, {}).setdefault(role, []).append((dev_id, bool(en)))
            res: dict[str, dict[str, str]] = {}
            for group, role_map in slots.items():
                grp_dict = res.setdefault(group, {})
                for role, dev_list in role_map.items():
                    active = [d for d, en in dev_list if en]
                    if active:
                        grp_dict[role] = active[-1]
                    elif dev_list:
                        grp_dict[role] = dev_list[-1][0]
            return res
    def get_device_by_token_hash(self, token_sha256: str) -> DeviceRecord | None:
        with self._connection() as conn:
            row = conn.execute("""
                SELECT device_id, execution_group, role, token_sha256, allowed_actions_json, enabled, created_at, updated_at
                FROM execution_devices
                WHERE token_sha256 = ?
            """, (token_sha256,)).fetchone()
            if row is None:
                return None
            return DeviceRecord(
                device_id=row[0],
                execution_group=row[1],
                role=row[2],
                token_sha256=row[3],
                allowed_actions=frozenset(json.loads(row[4])),
                enabled=bool(row[5]),
                created_at=row[6],
                updated_at=row[7],
            )
