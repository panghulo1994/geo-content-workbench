"""Add-only import of a consistent, read-only GEO SQLite view into local CAS.

No platform requests, queue writes, scheduling, or production DB migrations.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import sqlite3
import zlib
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .geo_response_archive import _safe_path, ArchiveError
from .geo_source_archive import MAX_SOURCE_TITLE_CHARS
from .evidence_relocation import resolve_evidence_path

MAX_RAW_BYTES = 32 * 1024 * 1024


def read_raw_archive(path: str, raw_root: Path, *, expected_sha256: str = '',
                     max_bytes: int = MAX_RAW_BYTES) -> bytes:
    if str(path).replace('\\', '/').startswith('//') or str(raw_root).replace('\\', '/').startswith('//'):
        raise ValueError('network/device raw archive paths are forbidden')
    root = Path(os.path.abspath(raw_root))
    candidate = Path(path)
    if '://' in path:
        raise ValueError('raw archive must be a local path')
    candidate = Path(os.path.abspath(candidate if candidate.is_absolute() else root / candidate))
    if not candidate.is_relative_to(root):
        candidate = resolve_evidence_path(path, root)
    try:
        root = _safe_path(root).resolve(strict=True)
        candidate = _safe_path(candidate).resolve()
    except ArchiveError as exc:
        raise ValueError('raw archive link/reparse path rejected') from exc
    if not candidate.is_relative_to(root):
        raise ValueError('raw archive escapes explicit raw root')
    opener = gzip.open if candidate.suffix.lower() == '.gz' else open
    with opener(candidate, 'rb') as stream:
        data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError('raw archive exceeds decoded size limit')
    if expected_sha256 and hashlib.sha256(data).hexdigest() != expected_sha256.lower():
        raise ValueError('raw archive SHA mismatch')
    return data


def _json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def _valid_url(value):
    try:
        parsed = urlsplit(value)
        parsed.port
        return (isinstance(value, str) and 0 < len(value) <= 16384
            and not any(ord(c) < 32 for c in value)
            and parsed.scheme.lower() in ('http', 'https') and bool(parsed.hostname)
            and not parsed.username and not parsed.password)
    except (ValueError, TypeError, AttributeError):
        return False


def _url_key(value):
    if not _valid_url(value):
        return value
    parts = urlsplit(value)
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path or '/', parts.query, ''))


def _source_rows(conn, tables, selected_source_ids=None):
    selected = None if selected_source_ids is None else {str(v) for v in selected_source_ids}
    platforms = {}
    complete_platform_hints = selected is None
    ordinary = None if selected is None else [v for v in selected if not v.startswith('baseline:')]
    sql = 'SELECT * FROM geo_citation_sources'
    if ordinary is not None:
        sql += ' WHERE id IN (' + ','.join('?' for _ in ordinary) + ')'
    for row in conn.execute(sql + ' ORDER BY id', ordinary or []):
        item = dict(row)
        platforms[_url_key(item.get('url', ''))] = item.get('platform_tag') or 'unknown'
        yield item, None
    if 'industry_baseline_snapshots' not in tables:
        return
    baseline_ids = None if selected is None else {v[len('baseline:'):].rsplit(':', 1)[0]
        for v in selected if v.startswith('baseline:')}
    sql = 'SELECT * FROM industry_baseline_snapshots'
    if baseline_ids is not None:
        sql += ' WHERE snapshot_id IN (' + ','.join('?' for _ in baseline_ids) + ')'
    for row in conn.execute(sql + ' ORDER BY snapshot_id', list(baseline_ids or [])):
        saved = dict(row)
        payload = json.loads(saved['snapshot_json'])
        sources = payload.get('sources', [])
        if not isinstance(sources, list):
            raise ValueError('baseline sources must be a list')
        if not sources:
            continue
        window = conn.execute('SELECT project_id FROM industry_baseline_windows WHERE window_id=?',
            (payload.get('window_id'),)).fetchone() if 'industry_baseline_windows' in tables else None
        if not window:
            raise ValueError('baseline project binding missing')
        for index, source in enumerate(sources):
            identity = f'baseline:{saved["snapshot_id"]}:{index}'
            if selected is not None and identity not in selected:
                continue
            if not isinstance(source, dict):
                source = {'unparsed_source': source}
            url = source.get('url') or source.get('source_url') or ''
            if not complete_platform_hints and not source.get('platform_tag'):
                # The seed importer resolves platform-less baseline URLs using
                # the last ordinary occurrence of the canonical URL. Preserve
                # exactly that identity across incremental batch boundaries.
                # This scan contains only URL/tag metadata, never answer/body.
                for hint in conn.execute('SELECT url,platform_tag FROM geo_citation_sources ORDER BY id'):
                    platforms[_url_key(hint['url'] or '')] = hint['platform_tag'] or 'unknown'
                complete_platform_hints = True
            platform = source.get('platform_tag') or platforms.get(_url_key(url)) or 'unknown'
            yield (dict(source, id=identity, project_id=window['project_id'],
                url=url, platform_tag=platform, clean_title=source.get('title') or '',
                baseline_snapshot_id=saved['snapshot_id'], baseline_source_index=index,
                diagnostic_record_id=payload.get('record_id'), job_id=payload.get('job_id')), saved)


def import_geo_sources(db_path: Path, *, namespace: str, raw_root: Path,
                       archive: Any = None, selected_source_ids=None,
                       readonly_connection=None, raw_reader=None) -> dict:
    """Plan unless an explicit archive instance is supplied; repeat imports are idempotent.

    namespace must remain stable for a GEO database across backup paths. Every
    source occurrence is retained separately from deduplicated content objects.
    Project IDs map directly to the single GEO service's project IDs; importing
    multiple unrelated databases requires an explicit project mapping first.
    A read transaction holds the source view consistent without writing to it.
    """
    if not namespace or len(namespace) > 100:
        raise ValueError('a stable database namespace (1..100 chars) is required')
    db_path = Path(db_path).resolve(strict=True)
    root = Path(raw_root).resolve(strict=True)
    report = dict(mode='import' if archive else 'plan', sources=0, snapshots=0,
                  body_unavailable=0, raw_available=0, raw_unavailable=0,
                  answer_records=0, platforms={}, raw_errors=[], ordinary_sources=0,
                  baseline_sources=0, invalid_urls=0, invalid_url_sources=[])
    platforms: Counter = Counter()
    seen_records = set()
    own_connection = readonly_connection is None
    conn = readonly_connection or sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute('PRAGMA query_only=ON')
        if own_connection:
            conn.execute('BEGIN')
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'geo_citation_sources' not in tables:
            raise ValueError('missing geo_citation_sources table')
        for source, baseline in _source_rows(conn, tables, selected_source_ids):
            report['sources'] += 1
            report['baseline_sources' if baseline else 'ordinary_sources'] += 1
            platform = str(source.get('platform_tag') or 'unknown')
            platforms[platform] += 1
            sid = None
            valid_url = _valid_url(source.get('url'))
            if not valid_url:
                report['invalid_urls'] += 1
                if len(report['invalid_url_sources']) < 100:
                    report['invalid_url_sources'].append(source['id'])
            if archive:
                title = source.get('clean_title') or source.get('raw_title') or ''
                # Only the directory label is bounded. The citation observation below
                # stores the original source fields, including both full titles.
                details = dict(title=title[:MAX_SOURCE_TITLE_CHARS] if isinstance(title, str) else title,
                               project_id=str(source.get('project_id', 'default')))
                sid = (archive.record_source(platform, source['url'], **details) if valid_url else
                    archive.record_unresolved(platform, f'{namespace}:source:{source["id"]}', **details))

            def observe(kind: str, identity: Any, metadata: dict, version=None):
                if archive:
                    digest = hashlib.sha256(_json(metadata)).hexdigest()
                    if len(_json(metadata)) > 60000:
                        metadata_version = archive.put_content(sid, _json(metadata),
                            kind='observation_metadata', media_type='application/json')['version_id']
                        metadata = {'kind': kind, 'id': identity, 'sha256': digest,
                                    'metadata_version_id': metadata_version}
                    observation_digest = hashlib.sha256(_json([digest, version])).hexdigest()
                    archive.observe(sid, f'{namespace}:{kind}:{identity}:{observation_digest}', metadata,
                                    version_id=version)

            observe('citation', source['id'], source)
            if baseline and archive:
                version = archive.put_content(sid, _json(baseline), kind='baseline_answer',
                    media_type='application/json')['version_id']
                observe('baseline', baseline['snapshot_id'], {'snapshot_id': baseline['snapshot_id']}, version)
            record_id = source.get('diagnostic_record_id')
            if 'workspace_records' in tables and record_id:
                record = conn.execute('SELECT * FROM workspace_records WHERE id=?', (record_id,)).fetchone()
                if record:
                    metadata = dict(record)
                    if record_id not in seen_records:
                        seen_records.add(record_id)
                        report['answer_records'] += 1
                    version = None
                    if archive:
                        version = archive.put_content(sid, _json(metadata), kind='model_answer',
                            media_type='application/json')['version_id']
                    observe('record', record_id, {'record_id': record_id, 'sha256': hashlib.sha256(_json(metadata)).hexdigest()}, version)
            snapshots = []
            if {'citation_source_article_links', 'citation_article_snapshots'} <= tables:
                snapshots = conn.execute('''SELECT DISTINCT s.* FROM citation_article_snapshots s
                    JOIN citation_source_article_links l ON l.article_id=s.article_id
                    WHERE l.source_type='baseline' AND l.baseline_snapshot_id=? AND l.baseline_source_index=? ORDER BY s.id''',
                    (source['baseline_snapshot_id'], source['baseline_source_index'])).fetchall() if baseline else conn.execute('''SELECT DISTINCT s.* FROM citation_article_snapshots s
                    JOIN citation_source_article_links l ON l.article_id=s.article_id
                    WHERE l.source_type='ordinary' AND l.ordinary_source_id=? ORDER BY s.id''',
                    (source['id'],)).fetchall()
            if not any(s['full_text'] for s in snapshots):
                report['body_unavailable'] += 1
            for snapshot in snapshots:
                metadata = dict(snapshot)
                report['snapshots'] += 1
                full_text = metadata.pop('full_text', None)
                version = None
                if full_text and archive:
                    version = archive.put_content(sid, full_text.encode('utf-8'), kind='body',
                        media_type='text/plain; charset=utf-8')['version_id']
                observe('snapshot', snapshot['id'], metadata, version)
                raw_path = metadata.get('raw_archive_path')
                if not raw_path:
                    continue
                try:
                    raw = (raw_reader or read_raw_archive)(raw_path, root,
                        expected_sha256=metadata.get('raw_html_sha256') or '')
                except (OSError, ValueError, EOFError, zlib.error) as exc:
                    report['raw_unavailable'] += 1
                    if len(report['raw_errors']) < 100:
                        report['raw_errors'].append({'snapshot_id': snapshot['id'], 'reason': str(exc)})
                    continue
                report['raw_available'] += 1
                if archive:
                    media = 'application/json' if metadata.get('raw_format') == 'json' else 'text/html'
                    raw_version = archive.put_content(sid, raw, kind='raw', media_type=media)['version_id']
                    observe('raw', snapshot['id'], {'snapshot_id': snapshot['id'], 'sha256': hashlib.sha256(raw).hexdigest()}, raw_version)
        report['platforms'] = dict(sorted(platforms.items()))
        return report
    finally:
        if own_connection:
            conn.close()
