"""Explicit private-object migration and bounded, verified legacy Path retrieval.

Approval/asset manifests are immutable. These service-owned side tables hold only
remote identities, original path aliases, and cache/verification receipts. Nothing
is uploaded or deleted on startup. Callers authorize the task/dispatch first.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
import time
from typing import Any, Mapping
import uuid

from .outbound_assets import AssetError, _digest, _open_file, _within, _VerifiedWriter, _publish_link


class RemoteAssetCache:
    def __init__(self, store, backend, *, max_cache_bytes: int, archive_backend=None):
        if type(max_cache_bytes) is not int or max_cache_bytes < 1:
            raise ValueError("remote_cache_bytes must be positive")
        self.store, self.backend, self.max_cache_bytes = store, backend, max_cache_bytes
        self.archive_backend = archive_backend
        with store._connect() as con:
            con.execute("""CREATE TABLE IF NOT EXISTS remote_locations (
                asset_id TEXT PRIMARY KEY, identity_json TEXT NOT NULL)""")
            con.execute("""CREATE TABLE IF NOT EXISTS remote_paths (
                original_path TEXT NOT NULL, asset_id TEXT NOT NULL,
                PRIMARY KEY(original_path, asset_id))""")
            con.execute("""CREATE TABLE IF NOT EXISTS remote_cache_entries (
                path TEXT PRIMARY KEY, size INTEGER NOT NULL, state TEXT NOT NULL)""")
            con.execute("""CREATE TABLE IF NOT EXISTS remote_verifications (
                receipt_id TEXT PRIMARY KEY, asset_id TEXT NOT NULL,
                identity_json TEXT NOT NULL, verified_at REAL NOT NULL)""")

    def checked_path(self, path: Path) -> tuple[Path, Path]:
        path = Path(path).absolute()
        # _within checks links before resolving even if the leaf was unloaded.
        for root in self.store.allowed_roots:
            if path.is_relative_to(root):
                return root, _within(root, path)
        raise AssetError("ASSET_PATH_OUTSIDE_ROOT", status_code=403)

    def location(self, row) -> dict:
        with self.store._connect() as con:
            value = con.execute("SELECT identity_json FROM remote_locations WHERE asset_id=?",
                                (row["asset_id"],)).fetchone()
        if value is None:
            raise AssetError("ASSET_FILE_UNAVAILABLE", status_code=404)
        result = json.loads(value[0])
        if (result["sha256"], result["size"]) != (row["sha256"], row["size"]):
            raise AssetError("ASSET_REMOTE_IDENTITY_MISMATCH", status_code=422)
        return result

    def _backend_for(self, location):
        provider = location.get('provider', 'cos')
        backend = self.archive_backend if provider == 'archive' else self.backend if provider == 'cos' else None
        if backend is None:
            raise AssetError('ASSET_REMOTE_UNAVAILABLE', status_code=503)
        return backend

    def _check_backend(self, location):
        config = getattr(self._backend_for(location), "config", None)
        if config is not None:
            if (config.bucket, config.region) != (location["bucket"], location["region"]):
                raise AssetError("ASSET_REMOTE_IDENTITY_MISMATCH", status_code=422)
            prefix = str(config.prefix).strip("/")
            expected = prefix + "/" + location["relative_key"] if prefix else location["relative_key"]
            if expected != location["key"]:
                raise AssetError("ASSET_REMOTE_IDENTITY_MISMATCH", status_code=422)

    def register_archive(self, row, *, bundle_id, task_id, version_id, original_paths=()):
        """Register exact immutable aliases, without uploading, deleting or approving.

        Operator migration separately proves catalog ownership and independent
        recovery. Registration itself grants no eviction; evict requires a new
        authenticated byte verification of the pinned identity.
        """
        if (row.get('state') != 'complete'
                or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', bundle_id)
                or not re.fullmatch(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}', task_id)
                or not re.fullmatch(r'asset_[a-f0-9]{32}', row['asset_id'])
                or not re.fullmatch(r'[a-f0-9]{64}', row['sha256'])
                or not re.fullmatch(r'[a-f0-9]{64}', version_id)
                or type(row['size']) is not int or row['size'] < 0):
            raise AssetError('ASSET_ARCHIVE_IDENTITY_INVALID', status_code=422)
        paths = [self.checked_path(Path(p)) for p in dict.fromkeys(original_paths)]
        key = f"{bundle_id}/{task_id}/{row['asset_id']}/{row['sha256']}"
        identity = dict(provider='archive', bucket='tax-archive', region='local',
                        relative_key=key, key=key, sha256=row['sha256'], size=row['size'],
                        version_id=version_id)
        self._check_backend(identity)
        with self.store._lock, self.store._connect() as con:
            con.execute('BEGIN IMMEDIATE')
            actual = con.execute('SELECT * FROM assets WHERE asset_id=?', (row['asset_id'],)).fetchone()
            if actual is None or any(actual[k] != row[k] for k in ('sha256', 'size', 'state', 'device_id', 'dispatch_id')):
                raise AssetError('ASSET_ARCHIVE_IDENTITY_INVALID', status_code=409)
            old = con.execute('SELECT identity_json FROM remote_locations WHERE asset_id=?', (row['asset_id'],)).fetchone()
            if old and json.loads(old[0]) != identity:
                raise AssetError('ASSET_REMOTE_CONFLICT', status_code=409)
            con.execute('INSERT OR IGNORE INTO remote_locations VALUES (?,?)',
                        (row['asset_id'], json.dumps(identity, sort_keys=True)))
            for _, path in paths:
                conflicts = con.execute('SELECT a.sha256,a.size FROM remote_paths p JOIN assets a ON a.asset_id=p.asset_id WHERE original_path=?',
                                        (str(path),)).fetchall()
                if any((r[0], r[1]) != (row['sha256'], row['size']) for r in conflicts):
                    raise AssetError('ASSET_REMOTE_CONFLICT', status_code=409)
                con.execute('INSERT OR IGNORE INTO remote_paths VALUES (?,?)', (str(path), row['asset_id']))
        return identity

    @staticmethod
    def _check_receipt(receipt: Mapping[str, Any], expected):
        if (not isinstance(receipt, Mapping) or receipt.get("verified") is not True
                or any(receipt.get(k) != expected[k] for k in ("bucket", "region", "key", "sha256", "size"))
                or (expected.get("version_id") and receipt.get("version_id") != expected["version_id"])):
            raise AssetError("ASSET_REMOTE_IDENTITY_MISMATCH", status_code=422)

    def migrate(self, row, original_paths) -> dict:
        if row["state"] != "complete":
            raise AssetError("ASSET_NOT_READY", status_code=409)
        paths = [self.checked_path(Path(p)) for p in dict.fromkeys(original_paths)]
        # Validate every original before a network write or metadata change.
        for root, path in paths:
            with _open_file(root, path) as stream:
                if _digest(stream, maximum=self.store.max_file_bytes) != (row["sha256"], row["size"]):
                    raise AssetError("ASSET_CONTENT_MISMATCH", status_code=422)
        source = self.store._blobs / row["asset_id"]
        with _open_file(self.store._blobs, source) as stream:
            if _digest(stream, maximum=self.store.max_file_bytes) != (row["sha256"], row["size"]):
                raise AssetError("ASSET_CONTENT_MISMATCH", status_code=422)
        try:
            existing = self.location(row)
        except AssetError as exc:
            if exc.code != "ASSET_FILE_UNAVAILABLE":
                raise
            existing = None
        if existing:
            self._check_backend(existing)
            identity = existing
        else:
            device = hashlib.sha256(row["device_id"].encode()).hexdigest()[:24]
            key = f"assets/{device}/{row['sha256']}"
            receipt = self.backend.put_verified(key, source, sha256=row["sha256"], size=row["size"])
            if (not isinstance(receipt, Mapping) or receipt.get("verified") is not True
                    or (receipt.get("sha256"), receipt.get("size")) != (row["sha256"], row["size"])
                    or not all(isinstance(receipt.get(k), str) and receipt[k] for k in ("bucket", "region", "key"))):
                raise AssetError("ASSET_REMOTE_IDENTITY_MISMATCH", status_code=422)
            identity = {k: receipt[k] for k in ("bucket", "region", "key", "sha256", "size")}
            identity.update(provider="cos", relative_key=key, version_id=receipt.get("version_id"))
            self._check_backend(identity)
        encoded = json.dumps(identity, sort_keys=True)
        with self.store._lock, self.store._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            old = con.execute("SELECT identity_json FROM remote_locations WHERE asset_id=?", (row["asset_id"],)).fetchone()
            if old and json.loads(old[0]) != identity:
                raise AssetError("ASSET_REMOTE_CONFLICT", status_code=409)
            con.execute("INSERT OR IGNORE INTO remote_locations VALUES (?,?)", (row["asset_id"], encoded))
            for _, path in paths:
                con.execute("INSERT OR IGNORE INTO remote_paths VALUES (?,?)", (str(path), row["asset_id"]))
        return identity

    def _download(self, row, identity, destination):
        self._check_backend(identity)
        kwargs = dict(sha256=row["sha256"], size=row["size"])
        if identity.get("version_id"):
            kwargs["version_id"] = identity["version_id"]
        try:
            receipt = self._backend_for(identity).download_verified(identity["relative_key"], destination, **kwargs)
            self._check_receipt(receipt, identity)
            with _open_file(destination.parent, destination) as stream:
                if _digest(stream, maximum=self.store.max_file_bytes) != (row["sha256"], row["size"]):
                    raise AssetError("ASSET_CONTENT_MISMATCH", status_code=422)
        except AssetError:
            destination.unlink(missing_ok=True)
            raise
        except (OSError, KeyError) as exc:
            destination.unlink(missing_ok=True)
            raise AssetError("ASSET_REMOTE_UNAVAILABLE", status_code=503) from exc
        except Exception as exc:
            destination.unlink(missing_ok=True)
            if identity.get('provider') == 'archive' and hasattr(exc, 'http_status'):
                raise AssetError(exc.code, status_code=exc.http_status) from exc
            raise

    def verify(self, row):
        identity = self.location(row)
        # A verification GET uses disk reservation but is never a retained cache.
        reservation = self.store._admit_writer(row)
        temporary = self.store._blobs / f".{uuid.uuid4().hex}.remote-verification"
        try:
            self._download(row, identity, temporary)
        finally:
            temporary.unlink(missing_ok=True)
            if reservation:
                self.store._release_writer(reservation)
        receipt = dict(receipt_id=uuid.uuid4().hex, asset_id=row["asset_id"],
                       verified=True, verified_at=time.time(), identity=identity)
        with self.store._connect() as con:
            con.execute("INSERT INTO remote_verifications VALUES (?,?,?,?)", (
                receipt["receipt_id"], row["asset_id"], json.dumps(identity, sort_keys=True), receipt["verified_at"]))
        return receipt

    def resolve(self, path, *, device_id=None, dispatch_id=None):
        root, path = self.checked_path(path)
        if (device_id is None) != (dispatch_id is None):
            raise AssetError("ASSET_SCOPE_INVALID", status_code=403)
        with self.store._connect() as con:
            rows = con.execute("SELECT a.* FROM remote_paths p JOIN assets a ON a.asset_id=p.asset_id WHERE p.original_path=?",
                               (str(path),)).fetchall()
        if device_id is not None:
            rows = [r for r in rows if r["device_id"] == device_id and r["dispatch_id"] == dispatch_id]
        if not rows:
            if device_id is not None:
                raise AssetError("ASSET_NOT_FOUND", status_code=404)
            return path  # Legacy missing unmapped path remains missing.
        row = dict(rows[0])
        if any((r["sha256"], r["size"]) != (row["sha256"], row["size"]) for r in rows):
            raise AssetError("ASSET_REMOTE_CONFLICT", status_code=409)
        return self.materialize(row, root, path)

    def materialize(self, row, root, path):
        identity = self.location(row)
        path = _within(root, path)
        with self.store._lock:
            if path.exists():
                with _open_file(root, path) as stream:
                    if _digest(stream, maximum=self.store.max_file_bytes) != (row["sha256"], row["size"]):
                        raise AssetError("ASSET_CONTENT_MISMATCH", status_code=422)
                return path
            with self.store._connect() as con:
                con.execute("BEGIN IMMEDIATE")
                retained = con.execute("SELECT COALESCE(SUM(size),0) FROM remote_cache_entries").fetchone()[0]
                if retained + row["size"] > self.max_cache_bytes:
                    raise AssetError("ASSET_REMOTE_CACHE_QUOTA", status_code=507)
                try:
                    con.execute("INSERT INTO remote_cache_entries VALUES (?,?,'pending')", (str(path), row["size"]))
                except Exception as exc:
                    raise AssetError("ASSET_REMOTE_CACHE_BUSY", status_code=409) from exc
            reservation = None
            temporary = path.parent / f".{uuid.uuid4().hex}.remote-read"
            try:
                # Download staging and copy fallback can coexist briefly.
                admission = {**row, "size": row["size"] * 2}
                reservation = self.store._admit_writer(admission)
                path.parent.mkdir(parents=True, exist_ok=True)
                _within(root, temporary)
                self._download(row, identity, temporary)
                if not _publish_link(root, temporary, path, sha256=row["sha256"], size=row["size"],
                                     maximum=self.store.max_file_bytes, lock=self.store._lock):
                    with _open_file(root, temporary) as stream, _VerifiedWriter(root, path, sha256=row["sha256"], size=row["size"],
                            maximum=self.store.max_file_bytes, lock=self.store._lock, complete=lambda: path) as writer:
                        while chunk := stream.read(256 * 1024):
                            writer.write(chunk)
                        writer.finish()
                with self.store._connect() as con:
                    con.execute("UPDATE remote_cache_entries SET state='complete' WHERE path=?", (str(path),))
                return path
            except BaseException:
                with self.store._connect() as con:
                    con.execute("DELETE FROM remote_cache_entries WHERE path=? AND state='pending'", (str(path),))
                raise
            finally:
                temporary.unlink(missing_ok=True)
                if reservation:
                    self.store._release_writer(reservation)

    def evict(self, row, *, verification, original_paths):
        identity = self.location(row)
        with self.store._connect() as con:
            stored = con.execute("SELECT * FROM remote_verifications WHERE receipt_id=? AND asset_id=?",
                                 (verification.get("receipt_id"), row["asset_id"])).fetchone()
        if (stored is None or verification.get("verified") is not True
                or verification.get("identity") != identity or json.loads(stored["identity_json"]) != identity
                or verification.get("verified_at") != stored["verified_at"]
                or time.time() - stored["verified_at"] > 3600):
            raise AssetError("ASSET_REMOTE_VERIFICATION_REQUIRED", status_code=409)
        paths = [self.checked_path(Path(p)) for p in dict.fromkeys(original_paths)]
        with self.store._connect() as con:
            known = {p[0] for p in con.execute("SELECT original_path FROM remote_paths WHERE asset_id=?", (row["asset_id"],))}
            writers = con.execute("SELECT COUNT(*) FROM asset_writers WHERE asset_id=?", (row["asset_id"],)).fetchone()[0]
        if writers:
            raise AssetError("ASSET_REMOTE_CACHE_BUSY", status_code=409)
        if any(str(p) not in known for _, p in paths):
            raise AssetError("ASSET_REMOTE_PATH_UNMAPPED", status_code=403)
        paths.append((self.store._blobs, self.store._blobs / row["asset_id"]))
        snapshots = []
        for root, path in paths:
            if path.exists():
                with _open_file(root, path) as stream:
                    if _digest(stream, maximum=self.store.max_file_bytes) != (row["sha256"], row["size"]):
                        raise AssetError("ASSET_CONTENT_MISMATCH", status_code=422)
                snapshots.append((root, path, path.stat()))
        # Recheck remote bytes immediately before unlink; previous pilot receipts
        # alone cannot authorize deleting the only usable local bytes.
        fresh = self.verify(row)
        removed = []
        with self.store._lock, self.store._connect() as con:
            # The short write transaction excludes another process admitting a
            # new writer between the last writer check and the exact unlink.
            con.execute("BEGIN IMMEDIATE")
            if con.execute("SELECT COUNT(*) FROM asset_writers WHERE asset_id=?", (row["asset_id"],)).fetchone()[0]:
                raise AssetError("ASSET_REMOTE_CACHE_BUSY", status_code=409)
            for root, path, before in snapshots:
                current = _within(root, path).stat()
                if (current.st_ino, current.st_dev, current.st_size, current.st_mtime_ns) != (
                        before.st_ino, before.st_dev, before.st_size, before.st_mtime_ns):
                    raise AssetError("ASSET_CONTENT_CHANGED", status_code=409)
            for _, path, before in snapshots:
                path.unlink()
                removed.append(dict(path=str(path), inode=before.st_ino, nlink_before=before.st_nlink, size=before.st_size))
                con.execute("DELETE FROM remote_cache_entries WHERE path=?", (str(path),))
        return dict(asset_id=row["asset_id"], removed=removed, verification=fresh,
                    note="Unlinked exact paths only; physical freed space must be measured separately")
