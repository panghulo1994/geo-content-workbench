"""Bounded E-library response reconstruction; complete bytes live in RAM only."""
import base64
import hashlib
import json
import logging
import os
import re
import zlib
import time

from .geo_source_limits import SOURCE_CHUNK_BASE64_BYTES, SOURCE_CHUNK_BYTES

_LOG = logging.getLogger('tax_agents.geo_performance_timing')

MAX_RESPONSE_BYTES = 32 * 1024 * 1024
_SHA = re.compile(r'[a-f0-9]{64}\Z')


def source_consumers_enabled(value=None):
    if value is not None:
        if type(value) is not bool:
            raise ValueError('source reader flag must be boolean')
        return value
    return os.environ.get('TAX_AGENTS_GEO_SOURCE_CONSUMERS_ENABLED',
        os.environ.get('TAX_AGENTS_GEO_SOURCE_POLICY_ENABLED', '')).strip().lower() in {'1', 'true'}


def reference_summary(reference):
    if (not isinstance(reference, dict) or reference.get('schema') != 'geo-source-response-v1'
            or not isinstance(reference.get('sha256'), str) or not _SHA.fullmatch(reference['sha256'])
            or type(reference.get('size')) is not int or not 0 <= reference['size'] <= MAX_RESPONSE_BYTES):
        raise ValueError('Invalid source library reference')
    return {k: reference[k] for k in ('schema', 'sha256', 'size')}


def resolve_source_reference(reference, read_chunk):
    """Reconstruct only in RAM, with bounded gzip inflation and dual SHA checks.

    Old references retain raw chunks. Optional gzip metadata pins the existing
    immutable compressed stream; a caller omitting encoding still reads raw bytes.
    No fallback/retry to the original GET or POST is performed on any failure.
    """
    started = time.monotonic()
    stats = {'chunks': 0, 'wire_bytes': 0, 'raw_bytes': 0}
    success = False
    try:
        result = _resolve_source_reference(reference, read_chunk, stats)
        success = True
        return result
    finally:
        _LOG.info('geo_source_reassembly elapsed_ms=%d chunks=%d wire_bytes=%d raw_bytes=%d success=%s',
                  round((time.monotonic() - started) * 1000), stats['chunks'],
                  stats['wire_bytes'], stats['raw_bytes'], success)


def _resolve_source_reference(reference, read_chunk, stats):
    summary = reference_summary(reference)
    status = reference.get('status_code')
    if type(status) is not int or not 100 <= status <= 599 or 300 <= status < 400:
        raise ValueError('Source library upstream response unavailable')
    size, digest = summary['size'], summary['sha256']
    gzip_keys = {'encoding', 'encoded_sha256', 'encoded_size'}
    compressed = bool(gzip_keys.intersection(reference))
    if compressed:
        if (not gzip_keys.issubset(reference) or reference['encoding'] != 'gzip'
                or not isinstance(reference['encoded_sha256'], str)
                or not _SHA.fullmatch(reference['encoded_sha256'])
                or type(reference['encoded_size']) is not int
                or not 0 < reference['encoded_size'] < size):
            raise ValueError('Invalid compressed source library reference')
        wire_size = reference['encoded_size']
        inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
    else:
        wire_size = size
        inflater = None
    result, wire_offset = bytearray(), 0
    wire_hash = hashlib.sha256()
    while wire_offset < wire_size:
        query = [('size', str(size)), ('offset', str(wire_offset)), ('limit', str(SOURCE_CHUNK_BYTES))]
        if compressed:
            query.append(('encoding', 'gzip'))
        chunk_started = time.monotonic()
        stats['chunks'] += 1
        chunk = None
        try:
            chunk = read_chunk(f'source-library/responses/{digest}/content', query_items=tuple(query))
        finally:
            encoded = chunk.get('data_base64') if isinstance(chunk, dict) else None
            encoded_bytes = len(encoded) if isinstance(encoded, str) else 0
            _LOG.info('geo_source_chunk elapsed_ms=%d chunk=%d encoded_bytes=%d',
                      round((time.monotonic() - chunk_started) * 1000), stats['chunks'], encoded_bytes)
        if (not isinstance(chunk, dict) or chunk.get('sha256') != digest
                or type(chunk.get('size')) is not int or chunk['size'] != size
                or type(chunk.get('offset')) is not int or chunk['offset'] != wire_offset
                or not isinstance(chunk.get('data_base64'), str)):
            raise ValueError('Source library chunk identity mismatch')
        if compressed and (type(chunk.get('encoded_size')) is not int
                           or any(chunk.get(key) != reference[key] for key in gzip_keys)):
            raise ValueError('Compressed source library chunk identity mismatch')
        if not compressed and gzip_keys.intersection(chunk):
            raise ValueError('Unexpected compressed source library chunk')
        if len(chunk['data_base64']) > SOURCE_CHUNK_BASE64_BYTES:
            raise ValueError('Source library encoded chunk exceeds its bound')
        try:
            data = base64.b64decode(chunk['data_base64'], validate=True)
        except (ValueError, TypeError) as exc:
            raise ValueError('Invalid source library chunk encoding') from exc
        if not data or len(data) > SOURCE_CHUNK_BYTES or wire_offset + len(data) > wire_size:
            raise ValueError('Invalid source library chunk size')
        end = wire_offset + len(data)
        next_offset = chunk.get('next_offset')
        if (next_offset is not None and type(next_offset) is not int) or next_offset != (end if end < wire_size else None):
            raise ValueError('Source library chunk made invalid progress')
        wire_hash.update(data)
        if compressed:
            try:
                # +1 detects expansion beyond the declared original size before
                # unbounded output is allocated. Never use an unbounded flush.
                expanded = inflater.decompress(data, size - len(result) + 1)
            except zlib.error as exc:
                raise ValueError('Invalid source library gzip stream') from exc
            if len(result) + len(expanded) > size or inflater.unused_data or inflater.unconsumed_tail:
                raise ValueError('Source library gzip exceeds its bounded stream')
            result.extend(expanded)
            if inflater.eof and end != wire_size:
                raise ValueError('Source library gzip ended before its declared size')
        else:
            result.extend(data)
        stats['wire_bytes'] += len(data)
        stats['raw_bytes'] = len(result)
        wire_offset = end
    if compressed and (not inflater.eof or inflater.unused_data or inflater.unconsumed_tail
                       or wire_hash.hexdigest() != reference['encoded_sha256']):
        raise ValueError('Source library compressed digest or stream mismatch')
    if len(result) != size or hashlib.sha256(result).hexdigest() != digest:
        raise ValueError('Source library response digest mismatch')
    return bytes(result)


def decode_source_reference(reference, read_chunk):
    value = json.loads(resolve_source_reference(reference, read_chunk))
    summary = reference_summary(reference)
    if isinstance(value, dict):
        value['_source_library_reference'] = summary
        if isinstance(value.get('items'), list):
            for item in value['items']:
                if isinstance(item, dict):
                    item['_source_library_reference'] = summary.copy()
    return value


def mark_verified_source_response(response):
    """Internal adapter after strict OutboundGeoClient verification.

    Gateway privacy redaction may change JSON serialization; retain the original
    E-drive response reference, rather than inventing a digest for transformed JSON.

    Some GEO control routes (for example ``projects/<id>/question-clusters``)
    answer with a top-level list. Keep that list contract for their consumers and
    attach the verified reference to every object record instead of wrapping the
    payload, which would silently change what the caller receives.
    """
    try:
        reference = reference_summary(json.loads(response.headers.get('X-Geo-Source-Reference', 'null')))
    except (ValueError, TypeError) as exc:
        raise ValueError('Verified source library reference required') from exc
    value = json.loads(response.body)
    if isinstance(value, list):
        for item in value:
            if not isinstance(item, dict):
                raise ValueError('Source library response list must contain objects')
            item['_source_library_reference'] = reference.copy()
        return value
    if not isinstance(value, dict):
        raise ValueError('Source library response must be an object or list')
    value['_source_library_reference'] = reference
    if isinstance(value.get('items'), list):
        for item in value['items']:
            if isinstance(item, dict):
                item['_source_library_reference'] = reference.copy()
    return value


def adapt_geo_source_reader(reader, *, enabled=None, resolver=None):
    if not source_consumers_enabled(enabled):
        return reader
    active_resolver = resolver if resolver is not None else GeoArchiveIndexResolver()
    def read(path, query_items=()):
        value = reader(path, query_items=query_items)
        if isinstance(value, dict) and set(value) == {'outbound_geo_source_reference'}:
            return decode_source_reference(value['outbound_geo_source_reference'], reader)
        # OutboundGeoClient may already have verified/reconstructed the response.
        if isinstance(value, dict) and '_source_library_reference' in value:
            reference_summary(value['_source_library_reference'])
            return value
        raise ValueError('Source library reference required; legacy fallback disabled')
    return read


class GeoArchiveIndexResolver:
    """透明恢复索引解析器：将已去重的旧 ACK 响应身份路由到保留的真实内容。"""

    def __init__(self, index_path=None) -> None:
        from pathlib import Path
        configured = index_path or os.environ.get("TAX_AGENTS_GEO_ARCHIVE_INDEX")
        self.index_path = (Path(configured) if configured else Path(__file__).resolve().parents[2]
                           / "runtime" / "archives" / "geo-acknowledged-index-v1" / "restore-index.json")
        self._index: dict | None = None
        self._lookup: dict[str, tuple[str, str, int]] = {}

    def _ensure_loaded(self) -> bool:
        if self._index is not None:
            return True
        if not self.index_path.is_file():
            return False
        try:
            doc = json.loads(self.index_path.read_text(encoding="utf-8"))
            if doc.get("schema") not in ("geo-ack-archive-restore-index/v1", "geo-ack-archive-restore-index/v2"):
                return False
            for item in doc.get("items", []):
                retained_path = item["retained_path"]
                sha = item["sha256"]
                size = item["size"]
                entry = (retained_path, sha, size)
                self._lookup[sha] = entry
                for ident in item.get("identities", []):
                    if "filename" in ident:
                        self._lookup[ident["filename"]] = entry
                    if "asset_id" in ident:
                        self._lookup[ident["asset_id"]] = entry
                    if "dispatch_id" in ident:
                        self._lookup[ident["dispatch_id"]] = entry
            self._index = doc
            return True
        except Exception:
            return False

    def resolve(self, key: str):
        """根据 sha256、filename、asset_id 或 dispatch_id 解析保留的真实文件路径与校验值。"""
        from pathlib import Path
        if not self._ensure_loaded():
            return None
        hit = self._lookup.get(key)
        if hit is None:
            return None
        path_str, expected_sha, expected_size = hit
        return Path(path_str), expected_sha, expected_size
