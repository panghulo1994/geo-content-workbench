"""Exact, byte-pinned local evidence moves; never rewrite historical records."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re


def _no_links(path: Path) -> Path:
    for item in (path, *path.parents):
        try:
            info = item.lstat()
        except FileNotFoundError:
            continue
        if item.is_symlink() or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise ValueError('evidence link/reparse path rejected')
    return path


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate evidence mapping key')
        result[key] = value
    return result


def resolve_evidence_path(path: str, root: Path) -> Path:
    """Outside-root paths require an exact local manifest entry and file SHA."""
    if any(str(p).replace('\\', '/').startswith('//') or '://' in str(p) for p in (path, root)):
        raise ValueError('network/device evidence paths are forbidden')
    root = _no_links(Path(os.path.abspath(root)))
    raw = Path(path)
    candidate = Path(os.path.abspath(raw if raw.is_absolute() else root / raw))
    if candidate.is_relative_to(root):
        return _no_links(candidate)
    manifest = _no_links(root / 'evidence-relocations.json')
    if not manifest.is_file():
        raise ValueError('evidence escapes explicit root')
    with manifest.open('rb') as stream:
        encoded = stream.read(4 * 1024 * 1024 + 1)
    if len(encoded) > 4 * 1024 * 1024:
        raise ValueError('evidence manifest too large')
    document = json.loads(encoded, object_pairs_hook=_unique)
    if document.get('schema') != 1 or not isinstance(document.get('entries'), dict):
        raise ValueError('invalid evidence manifest')
    entry = document['entries'].get(str(path))
    if not isinstance(entry, dict):
        raise ValueError('unmapped evidence path')
    relative = entry.get('path', '')
    digest = entry.get('sha256', '')
    if (not isinstance(relative, str) or not relative or '\\' in relative or ':' in relative
            or relative.startswith('/') or any(p in ('', '.', '..') for p in relative.split('/'))
            or not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest)):
        raise ValueError('invalid evidence mapping target')
    candidate = _no_links(root.joinpath(*PurePosixPath(relative).parts))
    if not candidate.resolve().is_relative_to(root.resolve()):
        raise ValueError('mapped evidence escapes explicit root')
    with candidate.open('rb') as stream:
        if hashlib.file_digest(stream, 'sha256').hexdigest() != digest:
            raise ValueError('relocated evidence SHA mismatch')
    return candidate
