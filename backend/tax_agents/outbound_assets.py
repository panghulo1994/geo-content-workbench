"""Scoped, streaming asset transfer with immutable manifests and verified caching.

The storage directories must be service-owned, not writable by unrelated users.
No endpoint accepts a source path or a URL. Approval payloads remain byte-for-byte
JSON-equivalent; a separate manifest maps their safe relative paths to blobs.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from contextlib import contextmanager
from copy import deepcopy
import hashlib
import inspect
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import sqlite3
import stat
import threading
from typing import Any, BinaryIO
import uuid

import httpx

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

from tax_agents.filesystem_paths import _filesystem_path

CHUNK_BYTES = 256 * 1024
DEFAULT_MAX_FILE_BYTES = 2 * 1024**3
_ASSET_ID = re.compile(r"asset_[0-9a-f]{32}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_RESERVED = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?\Z", re.I)

# Fixed protocol diagnostics only. Response bodies, arbitrary server messages,
# and unknown codes must never enter device logs or durable delivery metadata.
ASSET_ERROR_CODES = frozenset({
    "ASSET_APPROVED_CONTENT_MISMATCH", "ASSET_BINDING_INVALID", "ASSET_CONFLICT",
    "ASSET_CONTENT_MISMATCH", "ASSET_DISK_RESERVE", "ASSET_DISK_UNAVAILABLE",
    "ASSET_DISPATCH_QUOTA", "ASSET_FILE_UNAVAILABLE", "ASSET_FILENAME_INVALID",
    "ASSET_HASH_INVALID", "ASSET_ID_INVALID", "ASSET_MANIFEST_CONFLICT",
    "ASSET_MANIFEST_INVALID", "ASSET_METADATA_INVALID", "ASSET_METADATA_TOO_LARGE",
    "ASSET_NOT_FOUND", "ASSET_NOT_READY", "ASSET_NOT_REGULAR_FILE",
    "ASSET_PATH_INVALID", "ASSET_PATH_OUTSIDE_ROOT", "ASSET_PATH_SYMLINK",
    "ASSET_REMOTE_DISABLED", "ASSET_RESPONSE_INVALID", "ASSET_RESULT_INVALID",
    "ASSET_SCOPE_INVALID", "ASSET_STORE_QUOTA", "ASSET_STREAM_FINISHED",
    "ASSET_STREAM_INVALID", "ASSET_TOO_LARGE", "ASSET_TRANSFER_FAILED",
    "ASSET_UPLOAD_FORBIDDEN", "REQUEST_TOO_LARGE", "RATE_LIMITED",
})


class AssetError(ValueError):
    def __init__(self, code: str, *, status_code: int = 400) -> None:
        super().__init__(code)
        self.code, self.status_code = code, status_code


def safe_relative_path(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > 1000:
        raise AssetError("ASSET_PATH_INVALID")
    parts = value.split("/")
    if (PurePosixPath(value).is_absolute() or PureWindowsPath(value).drive
            or "\\" in value or any(part in {"", ".", ".."} for part in parts)
            or any(re.search(r'[<>:"|?*\x00-\x1f]', part) or part.endswith((" ", "."))
                   or _RESERVED.fullmatch(part) for part in parts)):
        raise AssetError("ASSET_PATH_INVALID")
    return value


def _no_links(path: Path) -> None:
    # Check each original path component before resolving it, including junctions.
    for current in (*reversed(path.parents), path):
        current = _filesystem_path(current)
        if current.is_symlink() or (hasattr(current, "is_junction") and current.is_junction()):
            raise AssetError("ASSET_PATH_SYMLINK")


def _root(path: Path) -> Path:
    absolute = path.expanduser().absolute()
    _no_links(absolute)
    _filesystem_path(absolute).mkdir(parents=True, exist_ok=True)
    _no_links(absolute)
    return absolute.resolve(strict=True)


def _within(root: Path, path: Path) -> Path:
    absolute = path.absolute()
    if ".." in absolute.parts:
        raise AssetError("ASSET_PATH_INVALID")
    _no_links(absolute)
    resolved = absolute.resolve()
    if not resolved.is_relative_to(root):
        raise AssetError("ASSET_PATH_OUTSIDE_ROOT", status_code=403)
    return resolved


def _open_file(root: Path, path: Path) -> BinaryIO:
    checked = _within(root, path)
    stream = None
    try:
        descriptor = os.open(_filesystem_path(checked), os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
        stream = os.fdopen(descriptor, "rb")
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            stream.close()
            raise AssetError("ASSET_NOT_REGULAR_FILE")
        # Recheck after open as well; configured roots are owned by the service.
        _within(root, path)
        return stream
    except OSError as exc:
        if stream is not None:
            stream.close()
        raise AssetError("ASSET_FILE_UNAVAILABLE", status_code=404) from exc
    except BaseException:
        if stream is not None:
            stream.close()
        raise


def _digest(stream: BinaryIO, *, maximum: int) -> tuple[str, int]:
    hasher, size = hashlib.sha256(), 0
    while chunk := stream.read(CHUNK_BYTES):
        size += len(chunk)
        if size > maximum:
            raise AssetError("ASSET_TOO_LARGE", status_code=413)
        hasher.update(chunk)
    return hasher.hexdigest(), size


def _spec(sha256: Any, size: Any, maximum: int) -> None:
    if not isinstance(sha256, str) or _SHA256.fullmatch(sha256) is None:
        raise AssetError("ASSET_HASH_INVALID")
    if type(size) is not int or size < 0 or size > maximum:
        raise AssetError("ASSET_TOO_LARGE", status_code=413)


def _scope(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > 128 or re.search(r"[\x00-\x1f]", value):
        raise AssetError("ASSET_SCOPE_INVALID")
    return value


class _VerifiedWriter:
    def __init__(self, root: Path, destination: Path, *, sha256: str, size: int,
                 maximum: int, lock: threading.RLock, complete: Callable[[], Any],
                 release: Callable[[], Any] | None = None,
                 sibling: Callable[[], Iterable[Path]] | None = None) -> None:
        _spec(sha256, size, maximum)
        self.root, self.destination = root, _within(root, destination)
        self.sha256, self.size, self.maximum = sha256, size, maximum
        self.lock, self.complete = lock, complete
        self.release = release
        self.sibling = sibling
        _filesystem_path(self.destination.parent).mkdir(parents=True, exist_ok=True)
        _within(root, self.destination)
        self.temporary = self.destination.parent / f".{uuid.uuid4().hex}.part"
        self.stream = _filesystem_path(self.temporary).open("xb")
        self.hasher, self.received, self.finished = hashlib.sha256(), 0, False

    def __enter__(self):
        return self

    def write(self, chunk: bytes) -> None:
        if self.finished or not isinstance(chunk, bytes):
            raise AssetError("ASSET_STREAM_INVALID")
        self.received += len(chunk)
        if self.received > self.size or self.received > self.maximum:
            raise AssetError("ASSET_TOO_LARGE", status_code=413)
        self.hasher.update(chunk)
        self.stream.write(chunk)

    def _publish_sibling(self, *, replace_existing: bool) -> bool:
        """Publish this asset as a link to an identical verified blob.

        Keeps one inode per distinct content instead of a second copy. A
        candidate is pinned through a private hard link and the pinned bytes
        are what get verified and published, so a candidate path swapped after
        selection can never become the published content. ``replace_existing``
        converges an already published path (an interrupted earlier attempt)
        onto the candidate inode; only byte-identical content is ever replaced.
        Any problem (missing, unreadable or mismatching candidate) falls back
        to publishing this writer's own verified bytes, so a racing cleanup
        can never lose the upload. Ordering is only advisory: the instance
        lock serializes writers of this store, not other processes.
        """
        if self.sibling is None:
            return False
        try:
            candidates = list(self.sibling())
        except (AssetError, OSError):
            return False
        for source in candidates:
            pin = self.destination.parent / f".{uuid.uuid4().hex}.sibling"
            try:
                os.link(_filesystem_path(source), _filesystem_path(pin))
            except OSError:
                continue
            try:
                with _open_file(self.root, pin) as linked:
                    if _digest(linked, maximum=self.maximum) != (self.sha256, self.size):
                        continue
                if replace_existing and os.stat(_filesystem_path(pin)).st_ino == os.stat(_filesystem_path(self.destination)).st_ino:
                    return False
                if replace_existing:
                    os.replace(_filesystem_path(pin), _filesystem_path(self.destination))
                else:
                    try:
                        os.link(_filesystem_path(pin), _filesystem_path(self.destination))
                    except FileExistsError:
                        # A racing writer published this path first; finish()
                        # verifies those bytes before completing the row.
                        continue
                return True
            except (AssetError, OSError):
                continue
            finally:
                # The pin is a private transient name; the published path holds
                # its own link to the verified inode.
                _filesystem_path(pin).unlink(missing_ok=True)
        return False

    def finish(self) -> Any:
        if self.finished:
            raise AssetError("ASSET_STREAM_FINISHED")
        if self.received != self.size or self.hasher.hexdigest() != self.sha256:
            raise AssetError("ASSET_CONTENT_MISMATCH", status_code=422)
        self.stream.flush()
        os.fsync(self.stream.fileno())
        self.stream.close()
        with self.lock:
            _within(self.root, self.destination)
            if _filesystem_path(self.destination).exists():
                with _open_file(self.root, self.destination) as existing:
                    if _digest(existing, maximum=self.maximum) != (self.sha256, self.size):
                        raise AssetError("ASSET_CONFLICT", status_code=409)
                # An interrupted earlier attempt may have left this path on its
                # own inode; converge onto a verified sibling so retries never
                # leave duplicate copies of one content. Only byte-identical
                # paths are replaced, so the approved bytes never change.
                self._publish_sibling(replace_existing=True)
            elif not self._publish_sibling(replace_existing=False):
                try:
                    # Atomic, no-overwrite publication on NTFS/POSIX. A racing
                    # writer cannot replace a previously approved relative path.
                    os.link(_filesystem_path(self.temporary), _filesystem_path(self.destination))
                except FileExistsError:
                    with _open_file(self.root, self.destination) as existing:
                        if _digest(existing, maximum=self.maximum) != (self.sha256, self.size):
                            raise AssetError("ASSET_CONFLICT", status_code=409)
            _within(self.root, self.destination)
            _filesystem_path(self.temporary).unlink(missing_ok=True)
            result = self.complete()
            self.finished = True
            return result

    def __exit__(self, *_):
        self.stream.close()
        _filesystem_path(self.temporary).unlink(missing_ok=True)
        if self.release is not None:
            self.release()
            self.release = None


def _publish_link(root: Path, source: Path, destination: Path, *, sha256: str, size: int,
                  maximum: int, lock: threading.RLock) -> bool:
    """Publish ``destination`` as a verified hard link to ``source`` instead of a copy.

    Same no-overwrite publication as ``_VerifiedWriter`` (temporary file, digest check,
    ``os.link``), but the bytes are shared rather than duplicated. Only valid for
    sources that are never rewritten in place: the asset store and the cloud artifact
    root both publish through a temporary file plus a no-overwrite link and only
    digest-check existing paths. Returns False when the filesystem refuses hard links
    (other volume, unsupported) so callers fall back to copying.
    """
    _filesystem_path(destination.parent).mkdir(parents=True, exist_ok=True)
    _within(root, destination)
    temporary = destination.parent / f".{uuid.uuid4().hex}.part"
    options = {"follow_symlinks": False} if os.link in os.supports_follow_symlinks else {}
    try:
        os.link(_filesystem_path(source), _filesystem_path(temporary), **options)
    except (OSError, NotImplementedError):
        return False
    try:
        with _open_file(root, temporary) as linked:
            if _digest(linked, maximum=maximum) != (sha256, size):
                raise AssetError("ASSET_CONTENT_MISMATCH", status_code=422)
        with lock:
            _within(root, destination)
            try:
                os.link(_filesystem_path(temporary), _filesystem_path(destination))
            except FileExistsError:
                with _open_file(root, destination) as existing:
                    if _digest(existing, maximum=maximum) != (sha256, size):
                        raise AssetError("ASSET_CONFLICT", status_code=409)
        return True
    finally:
        _filesystem_path(temporary).unlink(missing_ok=True)


class AssetStore:
    def __init__(self, root: Path, *, allowed_roots: Iterable[Path],
                 max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
                 max_dispatch_bytes: int = 8 * 1024**3, max_dispatch_assets: int = 256,
                 link_roots: Iterable[Path] = (),
                 max_store_bytes: int | None = None, max_store_assets: int | None = None,
                 min_free_bytes: int | None = None, remote_backend: Any = None,
                 remote_cache_bytes: int = 1024**3, archive_backend: Any = None,
                 compressed_geo_devices: Iterable[str] | None = None) -> None:
        if type(max_file_bytes) is not int or max_file_bytes < 1:
            raise ValueError("max_file_bytes must be positive")
        # Limits apply to this manifest database, not a tenant inferred from a
        # device or execution group. Zero preserves the old unlimited behavior.
        self.max_store_bytes = self._limit("max_store_bytes", max_store_bytes)
        self.max_store_assets = self._limit("max_store_assets", max_store_assets)
        self.min_free_bytes = self._limit("min_free_bytes", min_free_bytes)
        self.root = _root(Path(root))
        self.allowed_roots = tuple(_root(Path(path)) for path in allowed_roots)
        # Sources under link roots are never rewritten in place, so registered inputs
        # share their inode instead of being copied; other roots keep snapshot copies.
        self.link_roots = tuple(_root(Path(path)) for path in link_roots)
        if not set(self.link_roots) <= set(self.allowed_roots):
            raise ValueError("link_roots must be a subset of allowed_roots")
        self.max_file_bytes, self.max_dispatch_bytes = max_file_bytes, max_dispatch_bytes
        self.max_dispatch_assets = max_dispatch_assets
        self._blobs = _root(self.root / "blobs")
        self._db = self.root / "manifest.sqlite3"
        self._lock = threading.RLock()
        if compressed_geo_devices is None:
            compressed_geo_devices = json.loads(os.environ.get("TAX_AGENTS_GEO_COMPRESSED_DEVICES", "[]"))
        if isinstance(compressed_geo_devices, (str, bytes, Mapping)) or not isinstance(compressed_geo_devices, Iterable):
            raise ValueError("compressed_geo_devices must be a device ID list")
        self.compressed_geo_devices = frozenset(_scope(value) for value in compressed_geo_devices)
        _within(self.root, self._db)
        with self._connect() as connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS assets (
                asset_id TEXT PRIMARY KEY, device_id TEXT NOT NULL, dispatch_id TEXT NOT NULL,
                binding_key TEXT NOT NULL, sha256 TEXT NOT NULL, size INTEGER NOT NULL,
                filename TEXT NOT NULL, kind TEXT NOT NULL, state TEXT NOT NULL,
                UNIQUE(device_id, dispatch_id, kind, binding_key))""")
            connection.execute("""CREATE TABLE IF NOT EXISTS asset_writers (
                writer_id TEXT PRIMARY KEY, asset_id TEXT NOT NULL,
                size INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        self.remote = None
        self._geo_compression = None
        if remote_backend is not None or archive_backend is not None:
            from .remote_asset_cache import RemoteAssetCache
            self.remote = RemoteAssetCache(self, remote_backend, max_cache_bytes=remote_cache_bytes,
                                           archive_backend=archive_backend)

    @staticmethod
    def _limit(name: str, value: int | None) -> int:
        if value is None:
            raw = os.environ.get("TAX_AGENTS_ASSET_" + name.upper(), "0")
            if not re.fullmatch(r"[0-9]{1,19}", raw):
                raise ValueError(f"{name} must be a nonnegative integer")
            value = int(raw)
        if type(value) is not int or not 0 <= value <= 2**63 - 1:
            raise ValueError(f"{name} must be a nonnegative integer")
        return value

    @contextmanager
    def _connect(self):
        _within(self.root, self._db)
        connection = sqlite3.connect(self._db, timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    @staticmethod
    def _manifest(row: Mapping[str, Any]) -> dict[str, Any]:
        return {key: row[key] for key in ("asset_id", "sha256", "size", "filename", "kind", "state")}

    def _get(self, asset_id: str, *, device_id: str, dispatch_id: str) -> dict[str, Any]:
        if not isinstance(asset_id, str) or _ASSET_ID.fullmatch(asset_id) is None:
            raise AssetError("ASSET_NOT_FOUND", status_code=404)
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM assets WHERE asset_id=? AND device_id=? AND dispatch_id=?",
                                     (asset_id, _scope(device_id), _scope(dispatch_id))).fetchone()
        if row is None:
            raise AssetError("ASSET_NOT_FOUND", status_code=404)
        return dict(row)

    def manifest(self, asset_id: str, *, device_id: str, dispatch_id: str) -> dict[str, Any]:
        return self._manifest(self._get(asset_id, device_id=device_id, dispatch_id=dispatch_id))

    def list_assets(self, *, device_id: str, dispatch_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute("SELECT * FROM assets WHERE device_id=? AND dispatch_id=? ORDER BY rowid",
                                      (_scope(device_id), _scope(dispatch_id))).fetchall()
        return [self._manifest(row) for row in rows]

    def storage_stats(self) -> dict[str, Any]:
        """Report the three storage meters separately; never conflates them.

        ``logical_bytes`` is the reference ledger (what a reference-wise sum
        would charge), ``unique_content_bytes`` is what the store quota meters,
        and ``physical_bytes`` sums one size per distinct blob inode actually
        stored. Allocated filesystem blocks may differ from ``physical_bytes``.
        """
        with self._connect() as connection:
            logical_assets, logical_bytes = connection.execute(
                "SELECT COUNT(*),COALESCE(SUM(size),0) FROM assets").fetchone()
            unique_contents, unique_bytes = connection.execute(
                "SELECT COUNT(*),COALESCE(SUM(b),0) FROM (SELECT MIN(size) b FROM assets GROUP BY sha256)"
            ).fetchone()
        inodes: dict[int, int] = {}
        blob_paths = 0
        for entry in self._blobs.iterdir():
            try:
                info = entry.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            blob_paths += 1
            inodes.setdefault(info.st_ino, info.st_size)
        compressed_inodes = {}
        compressed_objects = 0
        compressed_root = _within(self.root, self.root / "geo-compressed" / "objects")
        if compressed_root.exists():
            for entry in compressed_root.glob("*/*.gz"):
                _within(self.root, entry)
                info = entry.lstat()
                if stat.S_ISREG(info.st_mode):
                    compressed_objects += 1
                    compressed_inodes.setdefault((info.st_dev, info.st_ino), info.st_size)
        compressed_bytes = sum(compressed_inodes.values())
        return {
            "logical_assets": logical_assets, "logical_bytes": logical_bytes,
            "unique_contents": unique_contents, "unique_content_bytes": unique_bytes,
            "blob_paths": blob_paths, "blob_inodes": len(inodes),
            "physical_bytes": sum(inodes.values()) + compressed_bytes,
            "compressed_objects": compressed_objects,
            "compressed_physical_bytes": compressed_bytes,
        }

    def _reserve(self, *, device_id: str, dispatch_id: str, binding_key: str, sha256: str,
                 size: int, filename: str, kind: str) -> dict[str, Any]:
        _scope(device_id), _scope(dispatch_id)
        if not isinstance(binding_key, str) or not binding_key or len(binding_key) > 1000:
            raise AssetError("ASSET_BINDING_INVALID")
        _spec(sha256, size, self.max_file_bytes)
        if "/" in safe_relative_path(filename):
            raise AssetError("ASSET_FILENAME_INVALID")
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT * FROM assets WHERE device_id=? AND dispatch_id=? AND kind=? AND binding_key=?",
                (device_id, dispatch_id, kind, binding_key)).fetchone()
            if existing:
                if (existing["sha256"], existing["size"], existing["filename"]) != (sha256, size, filename):
                    raise AssetError("ASSET_CONFLICT", status_code=409)
                return self._manifest(existing)
            count, total = connection.execute(
                "SELECT COUNT(*),COALESCE(SUM(size),0) FROM assets WHERE device_id=? AND dispatch_id=?",
                (device_id, dispatch_id)).fetchone()
            if count >= self.max_dispatch_assets or total + size > self.max_dispatch_bytes:
                raise AssetError("ASSET_DISPATCH_QUOTA", status_code=413)
            # Store quota meters distinct content, not references: the same bytes
            # re-registered by another dispatch are stored once and cost nothing
            # extra. A digest binds exactly one length, so conflicting metadata is
            # refused here instead of undercounting a later reservation.
            known = connection.execute(
                "SELECT size FROM assets WHERE sha256=? LIMIT 1", (sha256,)).fetchone()
            if known is not None and known["size"] != size:
                raise AssetError("ASSET_CONFLICT", status_code=409)
            if self.max_store_bytes or self.max_store_assets:
                count = connection.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
                used = connection.execute(
                    "SELECT COALESCE(SUM(b),0) FROM (SELECT MIN(size) b FROM assets GROUP BY sha256)"
                ).fetchone()[0]
                additional = 0 if known is not None else size
                if ((self.max_store_assets and count >= self.max_store_assets)
                        or (self.max_store_bytes and used + additional > self.max_store_bytes)):
                    raise AssetError("ASSET_STORE_QUOTA", status_code=413)
            asset_id = f"asset_{uuid.uuid4().hex}"
            connection.execute("INSERT INTO assets VALUES (?,?,?,?,?,?,?,?,?)", (
                asset_id, device_id, dispatch_id, binding_key, sha256, size, filename, kind, "pending"))
            return {"asset_id": asset_id, "sha256": sha256, "size": size, "filename": filename,
                    "kind": kind, "state": "pending"}

    def reserve_evidence(self, *, device_id: str, dispatch_id: str, evidence_id: str,
                         sha256: str, size: int, filename: str) -> dict[str, Any]:
        return self._reserve(device_id=device_id, dispatch_id=dispatch_id, binding_key=_scope(evidence_id),
                             sha256=sha256, size=size, filename=filename, kind="evidence")

    def _complete(self, row: Mapping[str, Any]) -> dict[str, Any]:
        with self._connect() as connection:
            connection.execute("UPDATE assets SET state='complete' WHERE asset_id=?", (row["asset_id"],))
        return {**self._manifest(row), "state": "complete"}

    def _sibling_blobs(self, row: Mapping[str, Any]) -> list[Path]:
        """Existing blobs that claim the same content, trusted rows first.

        Database state is never proof of content: the writer verifies the
        pinned bytes before publishing. Blobs of interrupted uploads stay
        eligible so a retry can never leave two copies of one content, and an
        interrupted row is never completed or made downloadable by being
        reused. Paths sharing one inode are offered once.
        """
        with self._connect() as connection:
            candidates = connection.execute(
                "SELECT asset_id, state FROM assets WHERE sha256=? AND size=? "
                "AND asset_id<>? ORDER BY (state='complete') DESC, rowid",
                (row["sha256"], row["size"], row["asset_id"])).fetchall()
        blobs, seen = [], set()
        for candidate in candidates:
            try:
                path = _within(self._blobs, self._blobs / candidate["asset_id"])
            except AssetError:
                continue
            try:
                info = path.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            if (info.st_dev, info.st_ino) in seen:
                continue
            seen.add((info.st_dev, info.st_ino))
            blobs.append(path)
        return blobs

    def _writer(self, row: Mapping[str, Any]) -> _VerifiedWriter:
        from .geo_asset_compression import eligible
        if row.get("device_id") in self.compressed_geo_devices and eligible(row):
            return self._compression().writer(row)
        writer_id = self._admit_writer(row) if self.min_free_bytes or self.remote is not None else None
        release = (lambda: self._release_writer(writer_id)) if writer_id else None
        try:
            return _VerifiedWriter(self._blobs, self._blobs / row["asset_id"], sha256=row["sha256"],
                               size=row["size"], maximum=self.max_file_bytes, lock=self._lock,
                               complete=lambda: self._complete(row), release=release,
                               sibling=lambda: self._sibling_blobs(row))
        except BaseException:
            if release:
                release()
            raise

    def _admit_writer(self, row: Mapping[str, Any]) -> str:
        # Account for concurrent streams, including repeat uploads to the same
        # asset. Already written bytes are deliberately counted twice: a
        # conservative guard, not a claim of filesystem-wide reservation.
        # Crash-abandoned rows remain fail-closed until an operator verifies
        # there is no live writer; age alone never authorizes reclamation.
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            reserved = connection.execute(
                "SELECT COALESCE(SUM(size),0) FROM asset_writers").fetchone()[0]
            try:
                free = shutil.disk_usage(self._blobs).free
            except OSError as exc:
                raise AssetError("ASSET_DISK_UNAVAILABLE", status_code=503) from exc
            if free < self.min_free_bytes + reserved + row["size"]:
                raise AssetError("ASSET_DISK_RESERVE", status_code=507)
            writer_id = uuid.uuid4().hex
            connection.execute("INSERT INTO asset_writers(writer_id,asset_id,size) VALUES (?,?,?)",
                               (writer_id, row["asset_id"], row["size"]))
            return writer_id

    def _release_writer(self, writer_id: str) -> None:
        with self._connect() as connection:
            connection.execute("DELETE FROM asset_writers WHERE writer_id=?", (writer_id,))

    def begin_upload(self, asset_id: str, *, device_id: str, dispatch_id: str) -> _VerifiedWriter:
        row = self._get(asset_id, device_id=device_id, dispatch_id=dispatch_id)
        if row["kind"] != "evidence":
            raise AssetError("ASSET_UPLOAD_FORBIDDEN", status_code=403)
        return self._writer(row)

    def register_file(self, path: Path, *, device_id: str, dispatch_id: str,
                      binding_key: str | None = None) -> dict[str, Any]:
        path = Path(path).absolute()
        _no_links(path)
        source_root = next((root for root in self.allowed_roots if path.resolve().is_relative_to(root)), None)
        if source_root is None:
            raise AssetError("ASSET_PATH_OUTSIDE_ROOT", status_code=403)
        if not path.exists() and self.remote is not None:
            path = self.resolve_archived_path(path, device_id=device_id, dispatch_id=dispatch_id)
        with _open_file(source_root, path) as source:
            sha256, size = _digest(source, maximum=self.max_file_bytes)
            ticket = self._reserve(device_id=device_id, dispatch_id=dispatch_id,
                binding_key=binding_key or str(path.relative_to(source_root)), sha256=sha256,
                size=size, filename=path.name, kind="input")
            if source_root in self.link_roots and _publish_link(
                    self._blobs, path, self._blobs / ticket["asset_id"], sha256=sha256, size=size,
                    maximum=self.max_file_bytes, lock=self._lock):
                return self._complete(ticket)
            source.seek(0)
            with self._writer(ticket) as upload:
                while chunk := source.read(CHUNK_BYTES):
                    upload.write(chunk)
                return upload.finish()

    def open_download(self, asset_id: str, *, device_id: str, dispatch_id: str) -> BinaryIO:
        row = self._get(asset_id, device_id=device_id, dispatch_id=dispatch_id)
        if row["state"] != "complete":
            raise AssetError("ASSET_NOT_READY", status_code=409)
        raw_path = _within(self._blobs, self._blobs / asset_id)
        if not raw_path.exists() and self._has_compressed(row):
            return self._compression().verified_stream(row)
        stream = _open_file(self._blobs, self.blob_path(asset_id, device_id=device_id, dispatch_id=dispatch_id))
        try:
            if _digest(stream, maximum=self.max_file_bytes) != (row["sha256"], row["size"]):
                raise AssetError("ASSET_CONTENT_MISMATCH", status_code=422)
            stream.seek(0)
            return stream
        except BaseException:
            stream.close()
            raise

    def blob_path(self, asset_id: str, *, device_id: str, dispatch_id: str) -> Path:
        """Location of a complete blob, for same-volume hard-link materialization.

        Same scope and state checks as ``open_download``. Content is verified by the
        consumer: ``AssetCache.materialize`` digests the link before publishing it.
        """
        row = self._get(asset_id, device_id=device_id, dispatch_id=dispatch_id)
        if row["state"] != "complete":
            raise AssetError("ASSET_NOT_READY", status_code=409)
        path = _within(self._blobs, self._blobs / asset_id)
        if not path.exists() and self._has_compressed(row):
            return self._compression().materialize_path(row)
        if not path.exists() and self.remote is not None:
            return self.remote.materialize(row, self._blobs, path)
        return path

    def _compression(self):
        with self._lock:
            if self._geo_compression is None:
                from .geo_asset_compression import GeoAssetCompression
                self._geo_compression = GeoAssetCompression(self)
            return self._geo_compression

    def _has_compressed(self, row):
        # Old stores keep their schema and filesystem untouched until explicit
        # preparation or opt-in upload initializes compression.
        with self._connect() as con:
            exists = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='geo_compressed_assets'").fetchone()
        return bool(exists) and self._compression().mapped(row)

    def prepare_geo_compression(self, asset_id: str, *, device_id: str, dispatch_id: str) -> dict[str, Any]:
        row = self._get(asset_id, device_id=device_id, dispatch_id=dispatch_id)
        return self._compression().prepare(row)

    def resolve_archived_path(self, path: Path, *, device_id: str | None = None,
                              dispatch_id: str | None = None) -> Path:
        """Resolve exact service-owned aliases after caller task authorization.

        Device callers must supply both scope IDs. Privileged control paths use
        the separately persisted exact alias without rewriting approved payloads.
        Unmapped missing files remain missing; no historical bulk restoration.
        """
        if self.remote is None:
            return Path(path)
        return self.remote.resolve(Path(path), device_id=device_id, dispatch_id=dispatch_id)

    def _require_remote(self):
        if self.remote is None:
            raise AssetError("ASSET_REMOTE_DISABLED", status_code=409)
        return self.remote

    def migrate_asset(self, asset_id: str, *, device_id: str, dispatch_id: str,
                      original_paths: Iterable[Path] = ()) -> dict[str, Any]:
        row = self._get(asset_id, device_id=device_id, dispatch_id=dispatch_id)
        return self._require_remote().migrate(row, original_paths)

    def verify_remote(self, asset_id: str, *, device_id: str, dispatch_id: str) -> dict[str, Any]:
        row = self._get(asset_id, device_id=device_id, dispatch_id=dispatch_id)
        return self._require_remote().verify(row)

    def evict_local(self, asset_id: str, *, device_id: str, dispatch_id: str,
                    verification: Mapping[str, Any], original_paths: Iterable[Path] = ()) -> dict[str, Any]:
        row = self._get(asset_id, device_id=device_id, dispatch_id=dispatch_id)
        return self._require_remote().evict(row, verification=verification, original_paths=original_paths)


class AssetCache:
    def __init__(self, root: Path, *, max_file_bytes: int = DEFAULT_MAX_FILE_BYTES) -> None:
        self.root, self.max_file_bytes = _root(Path(root)), max_file_bytes
        self._lock = threading.RLock()

    def materialize(self, manifest: Mapping[str, Any], *, relative_path: str,
                    chunks: Iterable[bytes], link_source: Path | None = None) -> Path:
        _spec(manifest.get("sha256"), manifest.get("size"), self.max_file_bytes)
        if not isinstance(manifest.get("asset_id"), str) or _ASSET_ID.fullmatch(manifest["asset_id"]) is None:
            raise AssetError("ASSET_ID_INVALID")
        path = _within(self.root, self.root / safe_relative_path(relative_path))
        with self._lock:
            if _filesystem_path(path).exists():
                with _open_file(self.root, path) as existing:
                    if _digest(existing, maximum=self.max_file_bytes) != (manifest["sha256"], manifest["size"]):
                        raise AssetError("ASSET_CONFLICT", status_code=409)
                return path
        if link_source is not None and _publish_link(
                self.root, Path(link_source), path, sha256=manifest["sha256"], size=manifest["size"],
                maximum=self.max_file_bytes, lock=self._lock):
            return path
        with _VerifiedWriter(self.root, path, sha256=manifest["sha256"], size=manifest["size"],
                             maximum=self.max_file_bytes, lock=self._lock, complete=lambda: path) as upload:
            for chunk in chunks:
                upload.write(chunk)
            return upload.finish()


def _media_bindings(request: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {relative: binding for relative, (binding, _) in _media_entries(request).items()}


def _media_entries(request: Mapping[str, Any]) -> dict[str, tuple[dict[str, Any], str | None]]:
    """把清单里的素材摊平成 relative_path -> (绑定, 归属平台)。

    归属平台取 ``media_assets`` 条目自带的 ``platform``；没有这个字段就记 None，
    表示归属未知、任何派发都必须传。
    """
    entries: dict[str, tuple[dict[str, Any], str | None]] = {}
    def visit(value: Any, depth: int = 0):
        if depth > 64:
            raise AssetError("ASSET_MANIFEST_INVALID")
        if isinstance(value, Mapping):
            assets = value.get("media_assets")
            if assets is not None:
                if not isinstance(assets, list):
                    raise AssetError("ASSET_MANIFEST_INVALID")
                for item in assets:
                    if not isinstance(item, Mapping) or "relative_path" not in item:
                        raise AssetError("ASSET_MANIFEST_INVALID")
                    relative = safe_relative_path(item["relative_path"])
                    binding = {"relative_path": relative, "business_asset_id": item.get("asset_id"),
                               "sha256": item.get("sha256"), "size": item.get("bytes")}
                    _spec(binding["sha256"], binding["size"], DEFAULT_MAX_FILE_BYTES)
                    platform = item.get("platform")
                    if platform is not None and (not isinstance(platform, str) or not platform.strip()):
                        raise AssetError("ASSET_MANIFEST_INVALID")
                    entry = (binding, platform)
                    if relative in entries and entries[relative] != entry:
                        raise AssetError("ASSET_MANIFEST_CONFLICT")
                    entries[relative] = entry
            for key, child in value.items():
                if key != "media_assets":
                    visit(child, depth + 1)
        elif isinstance(value, list):
            for child in value:
                visit(child, depth + 1)
    visit(request)
    return entries


def dispatch_media_bindings(request: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """本次派发真正需要传输的素材。

    审批包是整任务的，`media_assets` 里放着全部平台的封面与视频；而一次派发只
    面向 ``target_platforms``。以前不做裁剪，排在第一个的平台要替所有平台冷下载
    整包（09-15 公众号：73.5MB / 119 秒，撞死在 120 秒 deadline 上，公众号因此
    没填充）。这里按素材自带的 ``platform`` 裁剪；``target_platforms`` 缺失、
    非法或素材没标平台时一律退回全量，宁可多传也不少传。
    """
    entries = _media_entries(request)
    targets = request.get("target_platforms") if isinstance(request, Mapping) else None
    if (not isinstance(targets, list) or not targets
            or any(not isinstance(name, str) or not name.strip() for name in targets)):
        return {relative: binding for relative, (binding, _) in entries.items()}
    scope = {name for name in targets}
    return {relative: binding for relative, (binding, platform) in entries.items()
            if platform is None or platform in scope}


def prepare_payload_assets(request: Mapping[str, Any], *, store: AssetStore, source_root: Path,
                           device_id: str, dispatch_id: str) -> dict[str, Any]:
    """Build a sidecar; never replace fields in the signed/approved package."""
    root = Path(source_root).absolute()
    assets = []
    for relative, binding in dispatch_media_bindings(request).items():
        path = _within(root.resolve(), root / relative)
        if not path.exists():
            # This helper is the trusted control-side approved-package path,
            # not a device-facing arbitrary file endpoint. Restore the exact
            # alias, then retain the original approved SHA/size checks below.
            path = store.resolve_archived_path(path)
        manifest = store.register_file(path, device_id=device_id,
                                       dispatch_id=dispatch_id, binding_key=relative)
        if (manifest["sha256"], manifest["size"]) != (binding["sha256"], binding["size"]):
            raise AssetError("ASSET_APPROVED_CONTENT_MISMATCH", status_code=422)
        assets.append({**binding, "asset": manifest})
    return {"request": deepcopy(dict(request)), "assets": assets}


def materialize_payload_assets(envelope: Mapping[str, Any], *, cache: AssetCache,
                               download: Callable[[Mapping[str, Any]], Iterable[bytes]]) -> dict[str, Any]:
    request, assets = envelope.get("request"), envelope.get("assets")
    if not isinstance(request, Mapping) or not isinstance(assets, list):
        raise AssetError("ASSET_MANIFEST_INVALID")
    bindings = _media_bindings(request)
    required = set(dispatch_media_bindings(request))
    seen = set()
    for item in assets:
        if not isinstance(item, Mapping):
            raise AssetError("ASSET_MANIFEST_INVALID")
        relative, manifest = item.get("relative_path"), item.get("asset")
        binding = bindings.get(relative)
        if (binding is None or relative in seen or not isinstance(manifest, Mapping)
                or any(item.get(key) != value for key, value in binding.items())
                or (manifest.get("sha256"), manifest.get("size")) != (binding["sha256"], binding["size"])):
            raise AssetError("ASSET_MANIFEST_INVALID")
        cache.materialize(manifest, relative_path=relative, chunks=download(manifest))
        seen.add(relative)
    # 只要求"本次派发需要的素材"全部到齐（每条仍逐字校验绑定与摘要）。不再要求
    # 侧载清单等于整包清单：裁剪后云端只发目标平台那几件，而未裁剪的旧云端会
    # 发全量，两种都得收得下，否则发版切换窗口里的在途派发会被判清单无效。
    if required - seen:
        raise AssetError("ASSET_MANIFEST_INVALID")
    return deepcopy(dict(request))


class AssetTransferClient:
    """Device-side fixed-origin transport. Receipt retries never rerun an action."""
    def __init__(self, cloud_base_url: str, *, device_id: str, api_token: str,
                 client: httpx.Client | None = None,
                 max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
                 allow_loopback_http: bool = False) -> None:
        from .outbound_worker import OutboundPullWorker
        cloud_base_url = OutboundPullWorker._validate_url(cloud_base_url, True, allow_loopback_http)
        if not isinstance(api_token, str) or len(api_token) < 32 or "\n" in api_token or "\r" in api_token:
            raise ValueError("invalid device credential")
        self._base = cloud_base_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {api_token}", "X-Device-ID": _scope(device_id)}
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=httpx.Timeout(30, read=120),
                                              follow_redirects=False, trust_env=False)
        self.max_file_bytes = max_file_bytes

    def _url(self, dispatch_id: str, asset_id: str | None = None) -> str:
        if not isinstance(dispatch_id, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", dispatch_id) is None:
            raise AssetError("ASSET_SCOPE_INVALID")
        base = f"{self._base}/api/assistant/assets/{dispatch_id}"
        if asset_id is not None:
            if not isinstance(asset_id, str) or _ASSET_ID.fullmatch(asset_id) is None:
                raise AssetError("ASSET_ID_INVALID")
            return f"{base}/{asset_id}/content"
        return f"{base}/evidence"

    def upload_archive(self, ticket, chunks, *, sha256, size):
        """Send one leased archive ticket; never create an asset or result body."""
        if (not isinstance(ticket, str) or re.fullmatch(r'[a-f0-9]{64}', ticket) is None
                or not isinstance(sha256, str) or re.fullmatch(r'[a-f0-9]{64}', sha256) is None
                or type(size) is not int or not 0 <= size <= self.max_file_bytes):
            raise AssetError('ARCHIVE_TRANSFER_INVALID')
        response = self._client.put(self._base + '/api/assistant/archive-transfers/' + ticket,
            headers={**self._headers, 'Content-Length': str(size), 'Content-Type': 'application/octet-stream'},
            content=chunks, follow_redirects=False)
        result = self._response(response)
        if (result.get('ticket') != ticket or result.get('verified') is not True
                or (result.get('sha256'), result.get('size')) != (sha256, size)):
            raise AssetError('ARCHIVE_TRANSFER_MISMATCH', status_code=422)
        return result

    @staticmethod
    def _response(response: httpx.Response) -> dict[str, Any]:
        if not 200 <= response.status_code < 300:
            code = "ASSET_TRANSFER_FAILED"
            if len(response.content) <= 4096:
                try:
                    body = response.json()
                except (ValueError, RecursionError):
                    body = None
                if isinstance(body, dict):
                    for field in ("detail", "error"):
                        envelope = body.get(field)
                        candidate = envelope.get("code") if isinstance(envelope, dict) else None
                        if type(candidate) is str and candidate in ASSET_ERROR_CODES:
                            code = candidate
                            break
            raise AssetError(code, status_code=response.status_code)
        if len(response.content) > 4096:
            raise AssetError("ASSET_RESPONSE_INVALID", status_code=502)
        try:
            result = response.json()
        except ValueError as exc:
            raise AssetError("ASSET_RESPONSE_INVALID", status_code=502) from exc
        if not isinstance(result, dict):
            raise AssetError("ASSET_RESPONSE_INVALID", status_code=502)
        return result

    def download(self, dispatch_id: str, manifest: Mapping[str, Any]) -> Iterable[bytes]:
        _spec(manifest.get("sha256"), manifest.get("size"), self.max_file_bytes)
        url = self._url(dispatch_id, manifest.get("asset_id"))
        hasher, size = hashlib.sha256(), 0
        try:
            with self._client.stream("GET", url, headers=self._headers, follow_redirects=False) as response:
                if response.status_code != 200:
                    raise AssetError("ASSET_TRANSFER_FAILED", status_code=502)
                for chunk in response.iter_bytes(CHUNK_BYTES):
                    size += len(chunk)
                    if size > manifest["size"] or size > self.max_file_bytes:
                        raise AssetError("ASSET_TOO_LARGE", status_code=413)
                    hasher.update(chunk)
                    yield chunk
            if size != manifest["size"] or hasher.hexdigest() != manifest["sha256"]:
                raise AssetError("ASSET_CONTENT_MISMATCH", status_code=422)
        except httpx.HTTPError as exc:
            raise AssetError("ASSET_TRANSFER_FAILED", status_code=502) from exc

    def upload_evidence(self, dispatch_id: str, evidence_id: str, path: Path, *,
                        evidence_root: Path) -> dict[str, Any]:
        """Upload only a caller-designated file beneath the configured evidence root.

        evidence_id is stable across receipt retries. A changed hash at the same
        ID is a conflict; an identical body is accepted without replacing data.
        """
        root = Path(evidence_root).absolute()
        _no_links(root)
        source = _within(root.resolve(strict=True), Path(path))
        with _open_file(root.resolve(strict=True), source) as stream:
            sha256, size = _digest(stream, maximum=self.max_file_bytes)
            try:
                ticket = self._response(self._client.post(self._url(dispatch_id), headers=self._headers,
                    json={"evidence_id": _scope(evidence_id), "sha256": sha256,
                          "size": size, "filename": source.name}, follow_redirects=False))
                if (ticket.get("sha256"), ticket.get("size")) != (sha256, size):
                    raise AssetError("ASSET_RESPONSE_INVALID", status_code=502)
                url = self._url(dispatch_id, ticket.get("asset_id"))
                stream.seek(0)
                def chunks():
                    while chunk := stream.read(CHUNK_BYTES):
                        yield chunk
                result = self._response(self._client.put(url,
                    headers={**self._headers, "Content-Type": "application/octet-stream", "Content-Length": str(size)},
                    content=chunks(), follow_redirects=False))
                if (result.get("asset_id"), result.get("sha256"), result.get("size"), result.get("state")) != (
                        ticket["asset_id"], sha256, size, "complete"):
                    raise AssetError("ASSET_RESPONSE_INVALID", status_code=502)
                return result
            except httpx.HTTPError as exc:
                raise AssetError("ASSET_TRANSFER_FAILED", status_code=502) from exc

    def close(self) -> None:
        if self._owns_client:
            self._client.close()


def export_result_evidence(receipt: Mapping[str, Any], *, evidence_root: Path,
                           upload_evidence: Callable[..., Mapping[str, Any]]) -> dict[str, Any]:
    """Convert explicit local evidence fields into receipt-bound asset references.

    Producers must put transferable evidence beneath evidence_root/dispatch_id.
    Inline evidence is unchanged. This helper runs only after the original result
    is journaled; upload failures keep that result available for retry.
    """
    dispatch_id = receipt.get("dispatch_id")
    if not isinstance(dispatch_id, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", dispatch_id) is None:
        raise AssetError("ASSET_SCOPE_INVALID")
    raw = receipt.get("result")
    if not isinstance(raw, Mapping) or "_outbound_evidence" in raw:
        raise AssetError("ASSET_RESULT_INVALID")
    result = deepcopy(dict(raw))
    scoped_root = Path(evidence_root).absolute() / dispatch_id
    _no_links(scoped_root)
    references = []
    path_fields = {"screenshot", "screenshot_path", "evidence_path", "receipt_path"}
    def visit(value, pointer=()):
        if isinstance(value, dict):
            for key, child in list(value.items()):
                position = (*pointer, key)
                if key in path_fields and isinstance(child, str) and child:
                    path = _within(scoped_root.resolve(), Path(child))
                    # Opening locally first proves this is an existing ordinary
                    # file inside this dispatch, before any network callback.
                    with _open_file(scoped_root.resolve(), path):
                        pass
                    evidence_id = "evidence-" + hashlib.sha256(json.dumps(position).encode()).hexdigest()[:40]
                    asset = dict(upload_evidence(dispatch_id, evidence_id, path, evidence_root=scoped_root))
                    _spec(asset.get("sha256"), asset.get("size"), DEFAULT_MAX_FILE_BYTES)
                    if not isinstance(asset.get("asset_id"), str) or _ASSET_ID.fullmatch(asset["asset_id"]) is None:
                        raise AssetError("ASSET_RESPONSE_INVALID")
                    references.append({"field_path": list(position), "asset": asset})
                    value[key] = None
                else:
                    visit(child, position)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                visit(child, (*pointer, index))
    visit(result)
    if references:
        result["_outbound_evidence"] = references
    return result


def create_asset_router(store: AssetStore, *, authorize: Callable[..., Any]) -> APIRouter:
    """authorize(request, dispatch_id) must authenticate and return its device_id.

    The caller must check active device credentials and dispatch target/lease before
    each request. Store-level asset grants provide an additional exact scope check.
    Body-size middleware may exempt only PUT content after device authentication;
    evidence-ticket JSON remains small. The stream is bounded independently here.
    """
    router = APIRouter(prefix="/api/assistant/assets")

    async def device(request, dispatch_id):
        value = authorize(request, dispatch_id)
        return _scope(await value if inspect.isawaitable(value) else value)

    def fail(exc: AssetError):
        raise HTTPException(exc.status_code, detail={"code": exc.code}) from exc

    @router.get("/{dispatch_id}")
    async def listing(dispatch_id: str, request: Request):
        try:
            device_id = await device(request, dispatch_id)
            return {"assets": await run_in_threadpool(store.list_assets, device_id=device_id, dispatch_id=dispatch_id)}
        except AssetError as exc:
            fail(exc)

    @router.post("/{dispatch_id}/evidence")
    async def reserve(dispatch_id: str, request: Request):
        try:
            device_id = await device(request, dispatch_id)
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > 4096:
                    raise AssetError("ASSET_METADATA_TOO_LARGE", status_code=413)
                body.extend(chunk)
            try:
                value = json.loads(body)
            except (ValueError, UnicodeError) as exc:
                raise AssetError("ASSET_METADATA_INVALID") from exc
            if not isinstance(value, dict) or set(value) != {"evidence_id", "sha256", "size", "filename"}:
                raise AssetError("ASSET_METADATA_INVALID")
            return await run_in_threadpool(store.reserve_evidence, device_id=device_id, dispatch_id=dispatch_id, **value)
        except AssetError as exc:
            fail(exc)

    @router.get("/{dispatch_id}/{asset_id}")
    async def manifest(dispatch_id: str, asset_id: str, request: Request):
        try:
            device_id = await device(request, dispatch_id)
            return await run_in_threadpool(store.manifest, asset_id, device_id=device_id, dispatch_id=dispatch_id)
        except AssetError as exc:
            fail(exc)

    @router.get("/{dispatch_id}/{asset_id}/content")
    async def download(dispatch_id: str, asset_id: str, request: Request):
        try:
            device_id = await device(request, dispatch_id)
            meta = await run_in_threadpool(store.manifest, asset_id, device_id=device_id, dispatch_id=dispatch_id)
            stream = await run_in_threadpool(store.open_download, asset_id, device_id=device_id, dispatch_id=dispatch_id)
        except AssetError as exc:
            fail(exc)
        def chunks():
            try:
                while chunk := stream.read(CHUNK_BYTES):
                    yield chunk
            finally:
                stream.close()
        return StreamingResponse(chunks(), media_type="application/octet-stream", headers={
            "Content-Length": str(meta["size"]), "ETag": '"' + meta["sha256"] + '"',
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "Content-Disposition": "attachment"})

    @router.put("/{dispatch_id}/{asset_id}/content")
    async def upload(dispatch_id: str, asset_id: str, request: Request):
        try:
            device_id = await device(request, dispatch_id)
            writer = await run_in_threadpool(store.begin_upload, asset_id, device_id=device_id, dispatch_id=dispatch_id)
            with writer:
                async for chunk in request.stream():
                    await run_in_threadpool(writer.write, chunk)
                return await run_in_threadpool(writer.finish)
        except AssetError as exc:
            fail(exc)

    return router
