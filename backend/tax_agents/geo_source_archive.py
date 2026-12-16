"""Local all-platform source library. Explicit roots only; no collectors or cloud writes.

Objects are immutable and globally deduplicated, source identity is project-scoped,
and observations retain separate provenance. Readers never create a missing archive.
Filesystem checks are not a sandbox against a privileged concurrent path swap.
"""
from __future__ import annotations

from contextlib import contextmanager
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import zlib
from urllib.parse import urlsplit, urlunsplit

from .geo_response_archive import _safe_path, _sync_directory, ArchiveError

MAX_OBJECT_BYTES = 32 * 1024 * 1024
MAX_READ_BYTES = 1024 * 1024
MAX_SOURCE_TITLE_CHARS = 4096


class SourceArchiveError(ArchiveError):
    pass


def _json(value):
    try:
        result = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise SourceArchiveError('invalid JSON metadata') from exc
    if len(result.encode('utf-8')) > 65536:
        raise SourceArchiveError('metadata too large')
    return result


def _digest(*parts):
    return hashlib.sha256(_json(parts).encode('utf-8')).hexdigest()


def _text(value, name, maximum=4096):
    if not isinstance(value, str) or not value or len(value) > maximum or any(ord(c) < 32 for c in value):
        raise SourceArchiveError('invalid ' + name)
    return value


def _id(value):
    if not isinstance(value, str) or not re.fullmatch('[a-f0-9]{64}', value):
        raise SourceArchiveError('invalid identifier')
    return value


class SourceArchive:
    def __init__(self, root, *, create=True, max_object_bytes=MAX_OBJECT_BYTES):
        self.root = _safe_path(root)
        self.writable = create
        self._batch = False
        if type(max_object_bytes) is not int or not 0 < max_object_bytes <= MAX_OBJECT_BYTES:
            raise SourceArchiveError('invalid object bound')
        self.max_object_bytes = max_object_bytes
        path = _safe_path(self.root / 'source-index.sqlite3')
        if not create and not path.is_file():
            raise SourceArchiveError('source archive does not exist')
        if create:
            self.root.mkdir(parents=True, exist_ok=True)
            for name in ('objects', 'tmp'):
                _safe_path(self.root / name).mkdir(exist_ok=True)
        for suffix in ('-wal', '-shm', '-journal'):
            _safe_path(str(path) + suffix)
        self.db = sqlite3.connect(path if create else path.as_uri() + '?mode=ro', uri=not create)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA foreign_keys=ON')
        if create:
            self.db.execute('PRAGMA synchronous=FULL')
            self.db.executescript('''
                CREATE TABLE IF NOT EXISTS sources(source_id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
                  platform TEXT NOT NULL, external_id TEXT, title TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS urls(source_id TEXT NOT NULL REFERENCES sources, url TEXT NOT NULL,
                  PRIMARY KEY(source_id,url));
                CREATE TABLE IF NOT EXISTS objects(sha256 TEXT PRIMARY KEY, raw_size INTEGER NOT NULL,
                  stored_size INTEGER NOT NULL, encoding TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS versions(version_id TEXT PRIMARY KEY, source_id TEXT NOT NULL REFERENCES sources,
                  sha256 TEXT NOT NULL REFERENCES objects, kind TEXT NOT NULL, media_type TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS observations(observation_id TEXT PRIMARY KEY,
                  source_id TEXT NOT NULL REFERENCES sources, version_id TEXT REFERENCES versions, metadata TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS sources_project ON sources(project_id,source_id);
                CREATE INDEX IF NOT EXISTS versions_source ON versions(source_id,version_id);
                CREATE INDEX IF NOT EXISTS observations_source ON observations(source_id);
            ''')

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.db.close()

    def _write(self):
        if not self.writable:
            raise SourceArchiveError('archive is read only')

    @contextmanager
    def batch(self):
        """Atomic index publication; immutable object orphans are safe to reuse."""
        self._write()
        if self._batch:
            raise SourceArchiveError('nested archive batch is not supported')
        self.db.execute('BEGIN IMMEDIATE')
        self._batch = True
        try:
            yield self
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        finally:
            self._batch = False

    @contextmanager
    def _transaction(self):
        if self._batch:
            yield
        else:
            with self.db:
                self.db.execute('BEGIN IMMEDIATE')
                yield

    def _source(self, source_id):
        row = self.db.execute('SELECT * FROM sources WHERE source_id=?', (_id(source_id),)).fetchone()
        if row is None:
            raise SourceArchiveError('source not found')
        return dict(row)

    def record_source(self, platform, url, external_id=None, title='', project_id='default'):
        self._write()
        platform = _text(platform, 'platform', 128).strip().lower()
        project_id = _text(str(project_id), 'project', 128)
        _text(url, 'URL', 16384)
        try:
            parsed = urlsplit(url)
            if parsed.scheme.lower() not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
                raise ValueError()
            parsed.port
            url = urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), parsed.path or '/', parsed.query, ''))
        except ValueError as exc:
            raise SourceArchiveError('invalid source URL') from exc
        if external_id is not None:
            _text(external_id, 'external id', 1024)
        if not isinstance(title, str) or len(title) > MAX_SOURCE_TITLE_CHARS:
            raise SourceArchiveError('invalid title')
        sid = _digest(project_id, platform, 'external' if external_id else 'url', external_id or url)
        with self._transaction():
            self.db.execute('INSERT OR IGNORE INTO sources VALUES(?,?,?,?,?)', (sid, project_id, platform, external_id, title))
            self.db.execute('UPDATE sources SET title=? WHERE source_id=?', (title, sid))
            self.db.execute('INSERT OR IGNORE INTO urls VALUES(?,?)', (sid, url))
        return sid

    def _path(self, sha, encoding):
        if encoding not in ('gzip', 'identity'):
            raise SourceArchiveError('invalid object encoding')
        return _safe_path(self.root / 'objects' / _id(sha)[:2] / (sha + ('.gz' if encoding == 'gzip' else '.bin')))

    def record_unresolved(self, platform, external_id, title='', project_id='default'):
        """Keep a malformed historical source without inventing a fetchable URL."""
        self._write()
        platform = _text(platform, 'platform', 128).strip().lower()
        project_id = _text(str(project_id), 'project', 128)
        _text(external_id, 'external id', 1024)
        if not isinstance(title, str) or len(title) > MAX_SOURCE_TITLE_CHARS:
            raise SourceArchiveError('invalid title')
        sid = _digest(project_id, platform, 'unresolved', external_id)
        with self._transaction():
            self.db.execute('INSERT OR IGNORE INTO sources VALUES(?,?,?,?,?)', (sid, project_id, platform, external_id, title))
        return sid

    def _read(self, row):
        size = row['raw_size']
        if type(size) is not int or not 0 <= size <= self.max_object_bytes:
            raise SourceArchiveError('object size exceeds bound')
        path = self._path(row['sha256'], row['encoding'])
        try:
            if path.stat().st_size != row['stored_size'] or row['stored_size'] > self.max_object_bytes:
                raise SourceArchiveError('stored size mismatch')
            opener = gzip.open if row['encoding'] == 'gzip' else open
            with opener(path, 'rb') as stream:
                data = stream.read(size + 1)
            if len(data) != size or hashlib.sha256(data).hexdigest() != row['sha256']:
                raise SourceArchiveError('object integrity mismatch')
            return data
        except (OSError, EOFError, zlib.error) as exc:
            raise SourceArchiveError('object unreadable') from exc

    def put_content(self, source_id, content, kind='body', media_type='text/plain'):
        self._write()
        self._source(source_id)
        _text(kind, 'kind', 128)
        _text(media_type, 'media type', 256)
        if not isinstance(content, bytes) or len(content) > self.max_object_bytes:
            raise SourceArchiveError('content exceeds bound or is not bytes')
        sha = hashlib.sha256(content).hexdigest()
        packed = gzip.compress(content, compresslevel=6, mtime=0)
        encoding = 'gzip' if len(packed) < len(content) else 'identity'
        payload = packed if encoding == 'gzip' else content
        row = {'sha256': sha, 'raw_size': len(content), 'stored_size': len(payload), 'encoding': encoding}
        existing = self.db.execute('SELECT * FROM objects WHERE sha256=?', (sha,)).fetchone()
        if existing is not None:
            row = dict(existing)
            self._read(row)
        else:
            path = self._path(sha, encoding)
            path.parent.mkdir(exist_ok=True)
            _safe_path(path.parent)
            fd, name = tempfile.mkstemp(dir=_safe_path(self.root / 'tmp'))
            try:
                with os.fdopen(fd, 'wb') as output:
                    output.write(payload)
                    output.flush()
                    os.fsync(output.fileno())
                try:
                    os.link(name, path)
                    _sync_directory(path.parent)
                except FileExistsError:
                    pass
                self._read(row)
            finally:
                Path(name).unlink(missing_ok=True)
        vid = _digest(source_id, sha, kind, media_type)
        with self._transaction():
            self.db.execute('INSERT OR IGNORE INTO objects VALUES(?,?,?,?)', (sha, row['raw_size'], row['stored_size'], row['encoding']))
            self.db.execute('INSERT OR IGNORE INTO versions VALUES(?,?,?,?,?)', (vid, source_id, sha, kind, media_type))
        return {'source_id': source_id, 'version_id': vid, 'kind': kind, 'media_type': media_type, **row}

    def observe(self, source_id, observation_id, metadata, version_id=None):
        self._write()
        self._source(source_id)
        _text(observation_id, 'observation id', 2048)
        if version_id is not None:
            self._version(source_id, version_id)
        serialized = _json(metadata)
        # Prefix by source so source-local upstream IDs remain safe across projects.
        key = _digest(source_id, observation_id)
        with self._transaction():
            old = self.db.execute('SELECT source_id,version_id,metadata FROM observations WHERE observation_id=?', (key,)).fetchone()
            if old and tuple(old) != (source_id, version_id, serialized):
                raise SourceArchiveError('observation identity conflict')
            self.db.execute('INSERT OR IGNORE INTO observations VALUES(?,?,?,?)', (key, source_id, version_id, serialized))
        return key

    def _version(self, source_id, version_id):
        self._source(source_id)
        row = self.db.execute('SELECT v.*,o.raw_size,o.stored_size,o.encoding FROM versions v JOIN objects o USING(sha256) WHERE v.source_id=? AND v.version_id=?', (source_id, _id(version_id))).fetchone()
        if row is None:
            raise SourceArchiveError('version not found for source')
        return dict(row)

    def describe(self, source_id, versions_after='', limit=20):
        result = self._source(source_id)
        if versions_after:
            _id(versions_after)
        if type(limit) is not int or not 1 <= limit <= 20:
            raise SourceArchiveError('invalid manifest limit')
        urls = self.db.execute('SELECT url FROM urls WHERE source_id=? ORDER BY url LIMIT 1', (source_id,)).fetchall()
        url_count = self.db.execute('SELECT count(*) FROM urls WHERE source_id=?', (source_id,)).fetchone()[0]
        rows = self.db.execute('SELECT v.*,o.raw_size,o.stored_size,o.encoding FROM versions v JOIN objects o USING(sha256) WHERE source_id=? AND version_id>? ORDER BY version_id LIMIT ?', (source_id, versions_after, limit+1)).fetchall()
        result['title_truncated'] = len(result['title']) > 512
        result['title'] = result['title'][:512]
        result.update(urls=[r[0][:2048] for r in urls], url_count=url_count,
                      urls_truncated=url_count>1 or any(len(r[0])>2048 for r in urls),
                      versions=[dict(r) for r in rows[:limit]], versions_truncated=len(rows)>limit,
                      next_version_after=rows[limit-1]['version_id'] if len(rows)>limit else None,
                      observation_count=self.db.execute('SELECT count(*) FROM observations WHERE source_id=?', (source_id,)).fetchone()[0])
        return result

    def read_content(self, source_id, version_id, offset=0, limit=65536):
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 0 < limit <= MAX_READ_BYTES:
            raise SourceArchiveError('invalid slice bounds')
        row = self._version(source_id, version_id)
        content = self._read(row)
        end = min(offset + limit, len(content))
        return {'data': content[offset:end], 'sha256': row['sha256'], 'total_size': len(content),
                'offset': offset, 'next_offset': end if end < len(content) else None}

    def list_sources(self, project_id, after='', limit=20):
        if after:
            _id(after)
        if type(limit) is not int or not 1 <= limit <= 20:
            raise SourceArchiveError('invalid list limit')
        rows = self.db.execute('SELECT * FROM sources WHERE project_id=? AND source_id>? ORDER BY source_id LIMIT ?', (str(project_id), after, limit+1)).fetchall()
        items = []
        for row in rows[:limit]:
            item = dict(row)
            item['title_truncated'] = len(item['title']) > 256
            item['title'] = item['title'][:256]
            item.pop('external_id')
            items.append(item)
        return {'items': items, 'next_after': rows[limit-1]['source_id'] if len(rows)>limit else None}

    def manifest(self, project_id, source_id):
        if self._source(source_id)['project_id'] != str(project_id):
            raise SourceArchiveError('source not found in project')
        return self.describe(source_id)

    def stats(self):
        return {name: self.db.execute('SELECT count(*) FROM ' + name).fetchone()[0]
                for name in ('sources', 'objects', 'versions', 'observations')}
