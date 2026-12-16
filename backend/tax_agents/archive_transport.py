"""Authenticated single-object cache transport. Queues contain identity only.

Uploads use private staging tickets, never AssetStore locks, grants, or new IDs.
The local vault pins one sealed catalog once and checks its file identity per use.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
import asyncio
import functools
import hashlib
import inspect
import json
import math
import os
import re
import secrets
import sqlite3
import stat
import threading
import time

from fastapi import APIRouter, HTTPException, Request

CHUNK = 256 * 1024
_SHA = r'[0-9a-f]{64}'
_UUID = r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
_ASSET = r'asset_[0-9a-f]{32}'
_BUNDLE = r'[A-Za-z0-9_-]{1,64}'
_TICKET = r'[0-9a-f]{64}'
_MAX_SIZE = 2 * 1024**3


class ArchiveError(ValueError):
    def __init__(self, code, http_status=422):
        self.code = code
        self.http_status = self.status_code = http_status
        super().__init__(code)


def _require(condition, code='ARCHIVE_IDENTITY_INVALID', status=422):
    if not condition:
        raise ArchiveError(code, status)


def _identity(sha, size):
    _require(isinstance(sha, str) and re.fullmatch(_SHA, sha) is not None)
    _require(type(size) is int and 0 <= size <= _MAX_SIZE)


def _sig(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_nlink, info.st_mtime_ns, info.st_ctime_ns)


def _safe(value, missing=False):
    raw = os.fspath(value)
    _require(isinstance(raw, str), 'ARCHIVE_PATH_INVALID')
    windows = raw.replace('/', '\\')
    _require(not windows.startswith(('\\\\?\\', '\\\\.\\', '\\??\\')), 'ARCHIVE_PATH_INVALID')
    path = Path(raw)
    parts = path.parts[1:] if path.anchor else path.parts
    _require('..' not in parts and not any(':' in p for p in parts), 'ARCHIVE_PATH_INVALID')
    path = path.absolute()
    for current in [*reversed(path.parents), path]:
        try:
            info = os.stat(current, follow_symlinks=False)
        except FileNotFoundError:
            if missing and current == path:
                return path, None
            raise
        _require(not stat.S_ISLNK(info.st_mode) and not getattr(info, 'st_file_attributes', 0) & 0x400
                 and not getattr(info, 'st_reparse_tag', 0), 'ARCHIVE_PATH_LINK_REFUSED')
        if current != path:
            _require(stat.S_ISDIR(info.st_mode), 'ARCHIVE_PATH_INVALID')
    return path, info


@contextmanager
def _reader(value):
    path, before = _safe(value)
    _require(stat.S_ISREG(before.st_mode), 'ARCHIVE_SOURCE_INVALID')
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0))
    try:
        opened = os.fstat(fd)
        # Windows path ctime can mean creation time; fstat ctime is change time.
        _require(_sig(before)[:6] == _sig(opened)[:6], 'ARCHIVE_SOURCE_CHANGED')
        yield fd, path, before
        ended = os.fstat(fd)
        _, after = _safe(path)
        _require(_sig(opened) == _sig(ended) and _sig(before) == _sig(after), 'ARCHIVE_SOURCE_CHANGED')
    finally:
        os.close(fd)


def _hash_file(value):
    digest = hashlib.sha256()
    with _reader(value) as (fd, path, signature):
        while chunk := os.read(fd, CHUNK):
            digest.update(chunk)
    return digest.hexdigest(), _sig(signature)


def _write(fd, data):
    remaining = memoryview(data)
    while remaining:
        count = os.write(fd, remaining)
        _require(count > 0, 'ARCHIVE_CACHE_WRITE_FAILED', 503)
        remaining = remaining[count:]


def _payload(value):
    fields = {'bundle_id', 'task_id', 'asset_id', 'sha256', 'size', 'ticket', 'dispatch_id', 'version_id'}
    _require(isinstance(value, dict) and set(value) == fields)
    for name, pattern in [('bundle_id', _BUNDLE), ('task_id', _UUID), ('asset_id', _ASSET),
                          ('ticket', _TICKET), ('dispatch_id', r'disp_[0-9a-f]{32}')]:
        _require(isinstance(value[name], str) and re.fullmatch(pattern, value[name]) is not None)
    _identity(value['sha256'], value['size'])
    _require(value['version_id'] is None or isinstance(value['version_id'], str)
             and re.fullmatch(_SHA, value['version_id']) is not None)
    return dict(value)


class ArchiveTransferManager:
    """Owns a bounded private IO pool so archive writes never depend on the
    shared Starlette/anyio default thread pool.

    A cold GET holds the AssetStore lock inside a default-pool worker while it
    waits for its ticket. If the upload PUT also queued on that same pool, the
    pool could saturate and the waiting reader would deadlock against the very
    upload it is waiting for. This manager therefore runs every fd write and
    fsync on its own executor, sized to the number of tickets it can hold.
    """

    def __init__(self, queue, registry=None, *, authorize=None, target_client_id,
                 telemetry_store, bundle_id, timeout_seconds=120, max_active=4,
                 io_workers=None):
        _require(authorize is not None or registry is not None, 'ARCHIVE_AUTH_REQUIRED')
        _require(isinstance(bundle_id, str) and re.fullmatch(_BUNDLE, bundle_id) is not None)
        _require(isinstance(target_client_id, str) and bool(target_client_id))
        _require(type(max_active) is int and max_active > 0)
        _require(type(timeout_seconds) in (int, float) and math.isfinite(timeout_seconds) and 0 < timeout_seconds <= 3600)
        _require(io_workers is None or type(io_workers) is int and io_workers > 0)
        self.queue, self.registry, self.authorize = queue, registry, authorize
        self.target_client_id, self.telemetry_store, self.bundle_id = target_client_id, telemetry_store, bundle_id
        self.timeout_seconds, self.max_active = timeout_seconds, max_active
        self._tickets, self._lock = {}, threading.RLock()
        self._closed = False
        self._state_lock = threading.Lock()
        self._io_workers = io_workers or max(2, max_active + 1)
        self._io_executor = ThreadPoolExecutor(max_workers=self._io_workers,
                                               thread_name_prefix='archive-transfer-io')
        self.router = APIRouter()

        @self.router.put('/api/assistant/archive-transfers/{ticket}')
        async def upload(ticket: str, request: Request):
            try:
                return await self._upload(request, ticket)
            except ArchiveError as exc:
                raise HTTPException(exc.http_status, detail={'code': exc.code}) from exc

    @property
    def io_workers(self):
        return self._io_workers

    def _open(self):
        _require(not self._closed, 'ARCHIVE_TRANSFER_CLOSED', 503)

    async def _run_io(self, func, *args):
        """Run one bounded write/fsync on the manager's own pool."""
        self._open()
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._io_executor, functools.partial(func, *args))

    def close(self):
        """Recycle the private pool and drop pending tickets exactly once."""
        with self._state_lock:
            if self._closed:
                return False
            self._closed = True
            executor, self._io_executor = self._io_executor, None
        with self._lock:
            for context in self._tickets.values():
                context['state'] = 'cancelled'
            self._tickets.clear()
        if executor is not None:
            executor.shutdown(wait=True, cancel_futures=True)
        return True

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()
        return False

    def _ticket(self, ticket, states=('pending', 'uploading', 'complete')):
        with self._lock:
            context = self._tickets.get(ticket)
            _require(context is not None, 'ARCHIVE_TICKET_UNKNOWN', 404)
            _require(context['expires'] > time.monotonic(), 'ARCHIVE_TICKET_EXPIRED', 410)
            _require(context['state'] in states, 'ARCHIVE_TICKET_ALREADY_USED', 409)
        return context

    def _lease(self, context):
        payload = context['payload']
        row = self.queue.get_item(payload['dispatch_id'])
        _require(row is not None and row.get('action') == 'archive_read'
                 and row.get('status') == 'leased' and row.get('lease_owner') == self.target_client_id
                 and row.get('target_client_id') == self.target_client_id
                 and row.get('lease_expire_at', 0) > time.time() and row.get('deadline', 0) > time.time()
                 and row.get('payload') == payload, 'ARCHIVE_LEASE_DENIED', 403)

    async def authorize_upload(self, request, ticket):
        context = self._ticket(ticket, ('pending',))
        if self.authorize is not None:
            device = self.authorize(request, context['payload']['dispatch_id'])
            if inspect.isawaitable(device):
                device = await device
        else:
            record = self.registry.authenticate_request(request)
            _require('archive_read' in record.allowed_actions, 'ARCHIVE_DEVICE_DENIED', 403)
            device = record.device_id
        _require(device == self.target_client_id, 'ARCHIVE_DEVICE_DENIED', 403)
        self._lease(context)
        return context['payload']['size']

    async def _upload(self, request, ticket):
        self._open()
        await self.authorize_upload(request, ticket)
        with self._lock:
            context = self._ticket(ticket, ('pending',))
            context['state'] = 'uploading'
        destination = context['destination']
        part = destination.with_name('.' + destination.name + '.' + ticket + '.archive-part')
        fd, owned = None, None
        try:
            _, existing = _safe(destination, missing=True)
            _require(existing is None, 'ARCHIVE_CACHE_ALREADY_EXISTS', 409)
            _safe(part, missing=True)
            fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0)
                         | getattr(os, 'O_NOFOLLOW', 0), 0o600)
            info = os.fstat(fd); owned = (info.st_dev, info.st_ino)
            digest, count = hashlib.sha256(), 0
            async for chunk in request.stream():
                for offset in range(0, len(chunk), CHUNK):
                    self._ticket(ticket, ('uploading',)); self._lease(context)
                    piece = memoryview(chunk)[offset:offset+CHUNK]
                    count += len(piece)
                    _require(count <= context['payload']['size'], 'ARCHIVE_UPLOAD_TOO_LARGE', 413)
                    digest.update(piece)
                    await self._run_io(_write, fd, piece)
            self._ticket(ticket, ('uploading',)); self._lease(context)
            _require(count == context['payload']['size'] and digest.hexdigest() == context['payload']['sha256'],
                     'ARCHIVE_CONTENT_MISMATCH', 422)
            await self._run_io(os.fsync, fd)
            _require(os.fstat(fd).st_size == count, 'ARCHIVE_CACHE_WRITE_FAILED', 503)
            os.close(fd); fd = None
            _, checked = _safe(part)
            _require((checked.st_dev, checked.st_ino) == owned, 'ARCHIVE_CACHE_IDENTITY_CHANGED', 503)
            # Fsync may outlive a lease/ticket. Recheck immediately before the
            # atomic publication, serialized only by this manager's own lock.
            with self._lock:
                self._ticket(ticket, ('uploading',)); self._lease(context)
                _safe(destination, missing=True)
                try:
                    os.link(part, destination, follow_symlinks=False)
                except FileExistsError as exc:
                    raise ArchiveError('ARCHIVE_CACHE_ALREADY_EXISTS', 409) from exc
                context['owned'] = owned
                os.unlink(part)
                _, final = _safe(destination)
                _require((final.st_dev, final.st_ino) == owned and final.st_nlink == 1,
                         'ARCHIVE_CACHE_IDENTITY_CHANGED', 503)
                context['state'] = 'complete'
            return {k: context['payload'][k] for k in ('ticket', 'sha256', 'size')} | {'verified': True}
        except BaseException:
            context['state'] = 'failed'
            raise
        finally:
            if fd is not None:
                os.close(fd)
            if owned is not None:
                try:
                    _, current = _safe(part)
                    if (current.st_dev, current.st_ino) == owned:
                        os.unlink(part)
                except FileNotFoundError:
                    pass

    def download_verified(self, relative_key, destination, *, sha256, size, version_id=None):
        self._open()
        _identity(sha256, size)
        match = re.fullmatch(f'({_BUNDLE})/({_UUID})/({_ASSET})/({_SHA})', relative_key) if isinstance(relative_key, str) else None
        _require(match is not None and match[1] == self.bundle_id and match[4] == sha256)
        destination, existing = _safe(destination, missing=True)
        _require(existing is None, 'ARCHIVE_CACHE_ALREADY_EXISTS', 409)
        presence = self.telemetry_store.get(self.target_client_id)
        archive = (presence.get('telemetry') or {}).get('archive_status') or {}
        _require(presence.get('online') is True and isinstance(archive, dict)
                 and archive.get('online') is True and archive.get('bundle_id') == self.bundle_id
                 and isinstance(archive.get('manifest_sha256'), str)
                 and re.fullmatch(_SHA, archive['manifest_sha256']) is not None,
                 'ARCHIVE_DEVICE_OFFLINE', 503)
        _require(version_id is None or version_id == archive['manifest_sha256'], 'ARCHIVE_MANIFEST_MISMATCH', 503)
        effective_version = version_id or archive['manifest_sha256']
        if self.registry is not None:
            record = self.registry.get_device(self.target_client_id)
            _require(record is not None and 'archive_read' in record.allowed_actions, 'ARCHIVE_DEVICE_OFFLINE', 503)
        ticket = secrets.token_hex(32)
        context = {'destination': destination, 'state': 'pending', 'owned': None,
                   'expires': time.monotonic() + self.timeout_seconds, 'payload': None}
        with self._lock:
            for old in list(self._tickets):
                if self._tickets[old]['expires'] <= time.monotonic():
                    self._tickets[old]['state'] = 'cancelled'
                    self._tickets.pop(old)
            _require(len(self._tickets) < self.max_active, 'ARCHIVE_TRANSFER_BUSY', 429)
            self._tickets[ticket] = context
        success = False
        try:
            base = {'bundle_id': self.bundle_id, 'task_id': match[2], 'asset_id': match[3], 'sha256': sha256,
                    'size': size, 'ticket': ticket, 'version_id': effective_version}
            def prepare(dispatch_id, payload):
                prepared = _payload(dict(payload, dispatch_id=dispatch_id))
                context['payload'] = prepared
                return prepared
            dispatch = self.queue.enqueue(action='archive_read', payload=base, target_client_id=self.target_client_id,
                timeout_seconds=self.timeout_seconds, prepare_payload=prepare)
            receipt = self.queue.wait_for_completion(dispatch, timeout_seconds=self.timeout_seconds)
            expected = {'ticket': ticket, 'sha256': sha256, 'size': size, 'verified': True}
            _require(isinstance(receipt, dict) and receipt.get('status') == 'succeeded'
                     and receipt.get('result') == {'archive_read': expected}
                     and context['state'] == 'complete', 'ARCHIVE_TRANSFER_FAILED', 503)
            self._ticket(ticket, ('complete',))
            _, actual = _safe(destination)
            _require((actual.st_dev, actual.st_ino) == context['owned'] and actual.st_size == size
                     and actual.st_nlink == 1, 'ARCHIVE_CACHE_IDENTITY_CHANGED', 503)
            success = True
            result = {'verified': True, 'bucket': 'tax-archive', 'region': 'local',
                      'key': relative_key, 'sha256': sha256, 'size': size}
            if version_id is not None:
                result['version_id'] = version_id
            return result
        finally:
            with self._lock:
                if not success:
                    context['state'] = 'cancelled'
                self._tickets.pop(ticket, None)
            if not success and context['owned'] is not None:
                try:
                    _, current = _safe(destination)
                    if (current.st_dev, current.st_ino) == context['owned']:
                        os.unlink(destination)
                except FileNotFoundError:
                    pass


class ArchiveObjectBackend:
    provider = 'archive'
    def __init__(self, manager):
        self.manager = manager
        self.config = SimpleNamespace(bucket='tax-archive', region='local', prefix='')

    def download_verified(self, relative_key, destination, *, sha256, size, version_id=None):
        return self.manager.download_verified(relative_key, destination, sha256=sha256, size=size, version_id=version_id)


class LocalArchiveVault:
    def __init__(self, bundle_root, vault_root=None, expected_manifest_sha256=None):
        self._lock = threading.RLock()
        self._closed = False
        self._connection = None
        try:
            self.root, root_info = _safe(bundle_root)
            _require(stat.S_ISDIR(root_info.st_mode), 'ARCHIVE_BUNDLE_INVALID')
            _identity(expected_manifest_sha256, 0)
            self.manifest_sha256 = expected_manifest_sha256
            self.manifest_path = self.root / 'bundle-manifest.json'
            digest, self._manifest_sig = _hash_file(self.manifest_path)
            _require(digest == expected_manifest_sha256, 'ARCHIVE_MANIFEST_MISMATCH', 503)
            with _reader(self.manifest_path) as (fd, _, _):
                data = bytearray()
                while chunk := os.read(fd, CHUNK):
                    data.extend(chunk)
                    _require(len(data) <= 1024 * 1024, 'ARCHIVE_MANIFEST_INVALID')
            manifest = json.loads(data.decode('utf-8-sig'))
            _require(manifest.get('kind') == 'tax-completed-task-bundle/v1'
                     and manifest.get('state') == 'verified' and manifest.get('catalog_file') == 'catalog.sqlite3',
                     'ARCHIVE_MANIFEST_INVALID')
            self.bundle_id = manifest.get('bundle_id', self.root.name)
            _require(re.fullmatch(_BUNDLE, self.bundle_id) is not None)
            self.catalog = self.root / 'catalog.sqlite3'
            self.vault_root = _safe(vault_root)[0] if vault_root is not None else None
            self._sidecars()
            digest, self._catalog_sig = _hash_file(self.catalog)
            _require(digest == manifest['catalog_sha256'], 'ARCHIVE_CATALOG_MISMATCH', 503)
            with _reader(self.catalog) as (fd, _, _):
                header = os.read(fd, 100)
            _require(header[:16] == b'SQLite format 3\x00' and header[18:20] == b'\x01\x01', 'ARCHIVE_CATALOG_UNSEALED', 503)
            self._connection = sqlite3.connect(self.catalog.as_uri() + '?mode=ro', uri=True, check_same_thread=False)
            self._connection.row_factory = sqlite3.Row
            self._connection.execute('PRAGMA query_only=ON')
            self._connection.execute('PRAGMA trusted_schema=OFF')
            for table, expected in [('tasks', 'task_id'), ('files', 'sha256'), ('assets', 'asset_id')]:
                info = list(self._connection.execute('PRAGMA table_info(' + table + ')'))
                _require([r[1] for r in info if r[5]] == [expected], 'ARCHIVE_CATALOG_INVALID')
            self._guard()
        except BaseException as exc:
            if self._connection is not None:
                self._connection.close()
            if isinstance(exc, ArchiveError):
                raise
            if not isinstance(exc, (OSError, sqlite3.Error, KeyError, TypeError, ValueError)):
                raise
            raise ArchiveError('ARCHIVE_VAULT_UNAVAILABLE', 503) from exc

    def _sidecars(self):
        for suffix in ('-wal', '-shm', '-journal'):
            _, info = _safe(str(self.catalog) + suffix, missing=True)
            _require(info is None, 'ARCHIVE_CATALOG_UNSEALED', 503)

    def _guard(self):
        _require(not self._closed, 'ARCHIVE_VAULT_CLOSED', 503)
        self._sidecars()
        for path, expected in [(self.manifest_path, self._manifest_sig), (self.catalog, self._catalog_sig)]:
            _, info = _safe(path)
            _require(_sig(info) == expected, 'ARCHIVE_METADATA_CHANGED', 503)

    def status(self):
        try:
            with self._lock:
                self._guard()
            return {'online': True, 'archive_status': 'online', 'manifest_sha256': self.manifest_sha256, 'bundle_id': self.bundle_id}
        except (OSError, ArchiveError):
            return {'online': False, 'archive_status': 'offline', 'manifest_sha256': self.manifest_sha256, 'bundle_id': self.bundle_id}

    def close(self):
        with self._lock:
            self._closed = True
            self._connection.close()

    def _source(self, bundle_id, task_id, asset_id, sha256, size, version_id):
        _identity(sha256, size)
        _require(bundle_id == self.bundle_id and (version_id is None or version_id == self.manifest_sha256))
        with self._lock:
            self._guard()
            row = self._connection.execute('SELECT a.task_id,a.sha256,a.size,f.size AS file_size,f.location,f.relative_path '
                'FROM assets a JOIN files f ON f.sha256=a.sha256 JOIN tasks t ON t.task_id=a.task_id WHERE a.asset_id=?', (asset_id,)).fetchone()
            _require(row is not None and row['task_id'] == task_id and row['sha256'] == sha256
                     and row['size'] == size and row['file_size'] == size, 'ARCHIVE_ASSET_IDENTITY_MISMATCH', 404)
        relative = row['relative_path']
        _require(isinstance(relative, str) and bool(relative), 'ARCHIVE_PATH_INVALID')
        parts = PurePosixPath(relative.replace('\\', '/'))
        _require(not parts.is_absolute() and '..' not in parts.parts and not any(':' in p for p in parts.parts), 'ARCHIVE_PATH_INVALID')
        if row['location'] == 'bundle':
            _require(parts.parts == ('file-objects', 'objects', sha256[:2], sha256), 'ARCHIVE_PATH_INVALID')
            source = self.root.joinpath(*parts.parts)
        else:
            _require(row['location'] == 'vault' and self.vault_root is not None, 'ARCHIVE_VAULT_ROOT_REQUIRED', 503)
            source = self.vault_root.joinpath(*parts.parts)
        return _safe(source)[0]

    def stream_asset(self, bundle_id, task_id, asset_id, sha256, size, version_id=None):
        source = self._source(bundle_id, task_id, asset_id, sha256, size, version_id)
        digest, count = hashlib.sha256(), 0
        with _reader(source) as (fd, _, _):
            while chunk := os.read(fd, CHUNK):
                count += len(chunk)
                _require(count <= size, 'ARCHIVE_CONTENT_MISMATCH')
                digest.update(chunk)
                yield chunk
            _require(count == size and digest.hexdigest() == sha256, 'ARCHIVE_CONTENT_MISMATCH')
        with self._lock:
            self._guard()


def build_archive_read_handler(vault, upload):
    def handle(payload):
        selected = _payload(payload)
        complete = False
        def chunks():
            nonlocal complete
            yield from vault.stream_asset(**{k: selected[k] for k in
                ('bundle_id', 'task_id', 'asset_id', 'sha256', 'size', 'version_id')})
            complete = True
        iterator = chunks()
        expected = {k: selected[k] for k in ('ticket', 'sha256', 'size')} | {'verified': True}
        try:
            result = upload(selected['ticket'], iterator, sha256=selected['sha256'], size=selected['size'])
            _require(complete and result == expected, 'ARCHIVE_UPLOAD_RECEIPT_INVALID', 503)
            return {'archive_read': expected}
        except (OSError, sqlite3.Error) as exc:
            raise ArchiveError('ARCHIVE_SOURCE_UNAVAILABLE', 503) from exc
        finally:
            iterator.close()
    return handle
