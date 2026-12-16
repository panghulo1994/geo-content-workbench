"""Add-only, byte-preserving GEO evidence archive (stdlib only).

Examples (use an interpreter with access to both drives):
  python runtime/geo_evidence_archive.py --archive-root E:/geo-archive archive --source-root E:/responses
  python runtime/geo_evidence_archive.py --archive-root E:/geo-archive verify
  python runtime/geo_evidence_archive.py --archive-root E:/geo-archive status --list-refs
  python runtime/geo_evidence_archive.py --archive-root E:/geo-archive restore --ref-id 1 --destination E:/restore-new

No operation deletes or edits source files, changes cloud assets, or parses their
business meaning. Archive roots must be private to this tool; filesystem checks
reject links/reparse points but are not a sandbox against a malicious concurrent
administrator swapping directories. Interrupted writes can leave harmless .tmp
files/unreferenced objects; rerunning verifies/reuses complete objects.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import gzip
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import stat
import sys
import tempfile
import zlib
from datetime import datetime, timezone

CHUNK = 1024 * 1024
MAX_RESPONSE_BYTES = 32 * 1024 * 1024


class ArchiveError(RuntimeError):
    pass


def _safe_path(path):
    """Check every existing lexical component before resolving any links."""
    path = Path(os.path.abspath(os.fspath(path)))
    for component in [*reversed(path.parents), path]:
        try:
            info = component.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ArchiveError(f"link/reparse path rejected: {component}")
    return path


def _relative(name):
    parts = PurePosixPath(name).parts
    if (not parts or name != "/".join(parts) or PurePosixPath(name).is_absolute()
            or any(p in {"", ".", ".."} or "\\" in p or ":" in p
                   or p.rstrip(" .") != p or any(ord(c) < 32 or c in '<>"|?*' for c in p)
                   or re.fullmatch(r"(?i:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", p)
                   for p in parts)):
        raise ArchiveError(f"unsafe relative path: {name}")
    return parts


def _signature(info):
    # On Windows CPython 3.14 path.stat and os.fstat disagree about ctime
    # (creation vs change time); compare stable identity/size/mtime instead.
    base = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    return base if os.name == "nt" else base + (info.st_ctime_ns,)


def _sync_directory(path):
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


class EvidenceArchive:
    def __init__(self, root, *, create=True):
        self.root = _safe_path(root)
        self._verified_objects = {}
        if not create and not _safe_path(self.root / "index.sqlite3").is_file():
            raise ArchiveError("archive index does not exist")
        self.root.mkdir(parents=True, exist_ok=True)
        _safe_path(self.root)
        # Keep one writer/verifier/restorer per archive to protect filesystem/DB
        # consistency; OS locks release on process death (no stale lock guessing).
        lock_path = _safe_path(self.root / ".archive.lock")
        self.lock = lock_path.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt
                if self.lock.seek(0, 2) == 0:
                    self.lock.write(b"\0")
                    self.lock.flush()
                self.lock.seek(0)
                msvcrt.locking(self.lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.lock.close()
            raise ArchiveError("archive is busy; retry after the current command") from exc
        self.db = None
        try:
            for name in ("objects", "tmp"):
                _safe_path(self.root / name).mkdir(exist_ok=True)
            db_path = _safe_path(self.root / "index.sqlite3")
            for suffix in ("-journal", "-wal", "-shm"):
                _safe_path(str(db_path) + suffix)
            self.db = sqlite3.connect(db_path)
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS objects (
                    sha256 TEXT PRIMARY KEY, raw_size INTEGER NOT NULL,
                    compressed_size INTEGER NOT NULL, created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS file_refs (
                    id INTEGER PRIMARY KEY, source_root TEXT NOT NULL,
                    relative_path TEXT NOT NULL, sha256 TEXT NOT NULL REFERENCES objects(sha256),
                    source_size INTEGER NOT NULL, source_mtime_ns INTEGER NOT NULL,
                    first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
                    UNIQUE(source_root, relative_path, sha256));
                CREATE TABLE IF NOT EXISTS failures (
                    id INTEGER PRIMARY KEY, source_root TEXT NOT NULL,
                    relative_path TEXT NOT NULL, error TEXT NOT NULL, occurred_at TEXT NOT NULL);
            """)
        except BaseException:
            try:
                if self.db is not None:
                    self.db.close()
            finally:
                self.lock.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.db.close()
        self.lock.close()

    def _object_path(self, sha):
        if not re.fullmatch("[a-f0-9]{64}", sha):
            raise ArchiveError("invalid object digest in index")
        return _safe_path(self.root / "objects" / sha[:2] / (sha + ".gz"))

    def _verify_object(self, sha, size, *, allow_cached=False):
        path = self._object_path(sha)
        digest = hashlib.sha256()
        actual = 0
        try:
            before = path.stat()
            if allow_cached and self._verified_objects.get(sha) == (_signature(before), size):
                return path
            with path.open("rb") as raw:
                with gzip.GzipFile(fileobj=raw, mode="rb") as stream:
                    while block := stream.read(CHUNK):
                        actual += len(block)
                        if actual > size:
                            raise ArchiveError("uncompressed size exceeds index")
                        digest.update(block)
            _safe_path(path)
            if _signature(before) != _signature(path.stat()):
                raise ArchiveError("object changed during verification")
            if actual != size or digest.hexdigest() != sha:
                raise ArchiveError("SHA256/size mismatch")
            self._verified_objects[sha] = (_signature(before), size)
        except (OSError, EOFError, zlib.error, ArchiveError) as exc:
            raise ArchiveError(f"object integrity failed ({sha}): {exc}") from exc
        return path

    def _failure(self, root, relative, exc):
        self.db.execute("INSERT INTO failures(source_root,relative_path,error,occurred_at) VALUES(?,?,?,?)",
                        (str(root), relative, str(exc)[:2000], datetime.now(timezone.utc).isoformat()))
        self.db.commit()

    def _response_identity(self, source_root, filename):
        root = _safe_path(source_root)
        if root == self.root or root in self.root.parents or self.root in root.parents:
            raise ArchiveError("source and archive roots overlap")
        if not isinstance(filename, str) or not re.fullmatch(r"geo_[a-f0-9]{32}\.bin", filename):
            raise ArchiveError("invalid response filename")
        _safe_path(root / filename)
        return root

    def store_response(self, source_root, filename, body):
        """Persist bytes directly into CAS; never create a raw source file."""
        root = self._response_identity(source_root, filename)
        if not isinstance(body, bytes) or len(body) > MAX_RESPONSE_BYTES:
            raise ArchiveError("response bytes invalid or exceed size limit")
        sha, size = hashlib.sha256(body).hexdigest(), len(body)
        previous = self.db.execute(
            "SELECT sha256,source_size FROM file_refs WHERE source_root=? AND relative_path=?",
            (str(root), filename)).fetchall()
        if any(row["sha256"] != sha or row["source_size"] != size for row in previous):
            raise ArchiveError("response reference already identifies different bytes")
        indexed = self.db.execute("SELECT raw_size FROM objects WHERE sha256=?", (sha,)).fetchone()
        if indexed is not None and indexed["raw_size"] != size:
            raise ArchiveError("object index size conflict")
        obj = self._object_path(sha)
        if not obj.exists():
            fd, temp_name = tempfile.mkstemp(prefix="object-", suffix=".tmp", dir=_safe_path(self.root / "tmp"))
            temp = Path(temp_name)
            try:
                with os.fdopen(fd, "wb") as raw:
                    with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=6) as zipped:
                        for offset in range(0, size, CHUNK):
                            zipped.write(body[offset:offset + CHUNK])
                    raw.flush()
                    os.fsync(raw.fileno())
                obj.parent.mkdir(exist_ok=True)
                _safe_path(obj.parent)
                try:
                    os.link(temp, obj)
                    _sync_directory(obj.parent)
                except FileExistsError:
                    pass
            finally:
                temp.unlink(missing_ok=True)
        self._verify_object(sha, size, allow_cached=True)
        now = datetime.now(timezone.utc).isoformat()
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO objects VALUES(?,?,?,?)", (sha, size, obj.stat().st_size, now))
            self.db.execute("""INSERT INTO file_refs(source_root,relative_path,sha256,source_size,
                source_mtime_ns,first_seen,last_seen) VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(source_root,relative_path,sha256) DO UPDATE SET last_seen=excluded.last_seen""",
                            (str(root), filename, sha, size, 0, now, now))

    @contextmanager
    def materialize_response(self, source_root, filename, sha256, size):
        """Yield a verified private temporary upload path and remove it on exit."""
        root = self._response_identity(source_root, filename)
        if (not isinstance(sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", sha256)
                or type(size) is not int or not 0 <= size <= MAX_RESPONSE_BYTES):
            raise ArchiveError("invalid response digest/size")
        row = self.db.execute("""SELECT r.source_size,o.raw_size FROM file_refs r
            JOIN objects o USING(sha256) WHERE r.source_root=? AND r.relative_path=?
            AND r.sha256=? AND r.source_size=?""", (str(root), filename, sha256, size)).fetchone()
        if row is None or row["raw_size"] != size:
            raise ArchiveError("exact response reference missing or size mismatch")
        obj = self._object_path(sha256)
        # Clean only the exact paths allocated here, never source/unrelated tmp.
        directory = Path(tempfile.mkdtemp(prefix="response-", dir=_safe_path(self.root / "tmp")))
        target = directory / filename
        try:
            digest, actual = hashlib.sha256(), 0
            try:
                before = obj.stat()
                with target.open("xb") as output, gzip.open(_safe_path(obj), "rb") as source:
                    while block := source.read(CHUNK):
                        actual += len(block)
                        if actual > size:
                            raise ArchiveError("uncompressed size exceeds reference")
                        digest.update(block)
                        output.write(block)
                    output.flush()
                    os.fsync(output.fileno())
                if (actual != size or digest.hexdigest() != sha256
                        or _signature(before) != _signature(_safe_path(obj).stat())):
                    raise ArchiveError("SHA256/size mismatch or object changed")
            except (OSError, EOFError, zlib.error, ArchiveError) as exc:
                raise ArchiveError(f"response integrity failed: {exc}") from exc
            yield target
        finally:
            _safe_path(target).unlink(missing_ok=True)
            _safe_path(directory).rmdir()

    def _archive_file(self, root, path):
        path = _safe_path(path)
        relative = path.relative_to(root).as_posix()
        _relative(relative)
        before = path.stat()
        if not stat.S_ISREG(before.st_mode):
            raise ArchiveError("source is not a regular file")
        # Hash first: duplicate files never create/compress/fsync a throwaway
        # object. Source identity is checked independently on each read pass.
        digest = hashlib.sha256()
        size = 0
        with path.open("rb") as source:
            if _signature(before) != _signature(os.fstat(source.fileno())):
                raise ArchiveError("source changed before hash read")
            while block := source.read(CHUNK):
                digest.update(block)
                size += len(block)
            if _signature(before) != _signature(os.fstat(source.fileno())):
                raise ArchiveError("source changed during hash read")
        if _signature(before) != _signature(_safe_path(path).stat()) or size != before.st_size:
            raise ArchiveError("source changed during hash read")
        sha = digest.hexdigest()
        obj = self._object_path(sha)
        if not obj.exists():
            fd, temp_name = tempfile.mkstemp(prefix="object-", suffix=".tmp", dir=_safe_path(self.root / "tmp"))
            temp = Path(temp_name)
            try:
                second_digest = hashlib.sha256()
                second_size = 0
                with os.fdopen(fd, "wb") as raw, _safe_path(path).open("rb") as source:
                    if _signature(before) != _signature(os.fstat(source.fileno())):
                        raise ArchiveError("source changed between hash and compression")
                    with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=6) as zipped:
                        while block := source.read(CHUNK):
                            zipped.write(block)
                            second_digest.update(block)
                            second_size += len(block)
                    raw.flush()
                    os.fsync(raw.fileno())
                    if _signature(before) != _signature(os.fstat(source.fileno())):
                        raise ArchiveError("source changed during compression")
                if (second_size != size or second_digest.hexdigest() != sha
                        or _signature(before) != _signature(_safe_path(path).stat())):
                    raise ArchiveError("source changed between hash and compression")
                obj.parent.mkdir(exist_ok=True)
                _safe_path(obj.parent)
                # Exclusive atomic publication, never replace an existing object.
                try:
                    os.link(temp, obj)
                    _sync_directory(obj.parent)
                except FileExistsError:
                    pass
            finally:
                temp.unlink(missing_ok=True)
        # Cache is scoped to one archive() call and bound to persisted object
        # identity. A new command or changed object always gets full decompression.
        self._verify_object(sha, size, allow_cached=True)
        if _signature(before) != _signature(_safe_path(path).stat()):
            raise ArchiveError("source changed before indexing")
        now = datetime.now(timezone.utc).isoformat()
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO objects VALUES(?,?,?,?)", (sha, size, obj.stat().st_size, now))
            previous = self.db.execute("SELECT id FROM file_refs WHERE source_root=? AND relative_path=? AND sha256=?",
                                       (str(root), relative, sha)).fetchone()
            self.db.execute("""INSERT INTO file_refs(source_root,relative_path,sha256,source_size,
                source_mtime_ns,first_seen,last_seen) VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(source_root,relative_path,sha256) DO UPDATE SET last_seen=excluded.last_seen""",
                            (str(root), relative, sha, size, before.st_mtime_ns, now, now))
        return bool(previous)

    def archive(self, source_root):
        self._verified_objects.clear()
        root = _safe_path(source_root)
        if not root.is_dir():
            raise ArchiveError("source root must be an existing directory")
        if root == self.root or root in self.root.parents or self.root in root.parents:
            raise ArchiveError("source and archive roots overlap")
        result = {"archived": 0, "reused": 0, "failed": 0}
        def failure(path, exc):
            result["failed"] += 1
            self._failure(root, os.path.relpath(path, root), exc)
        def walk_error(exc):
            failure(exc.filename or root, exc)
        for directory, dirs, files in os.walk(root, followlinks=False, onerror=walk_error):
            for name in sorted(dirs.copy()):
                try:
                    _safe_path(Path(directory) / name)
                except (ArchiveError, OSError) as exc:
                    dirs.remove(name)
                    failure(Path(directory) / name, exc)
            dirs.sort()
            for name in sorted(files):
                path = Path(directory) / name
                try:
                    reused = self._archive_file(root, path)
                    result["reused" if reused else "archived"] += 1
                except (ArchiveError, OSError, sqlite3.Error) as exc:
                    self.db.rollback()
                    failure(path, exc)
        return result

    def verify(self):
        result = {"verified": 0, "failed": 0, "errors": []}
        if self.db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ArchiveError("index integrity check failed")
        if self.db.execute("PRAGMA foreign_key_check").fetchone():
            raise ArchiveError("index reference integrity check failed")
        for row in self.db.execute("SELECT id,relative_path,source_size,raw_size FROM file_refs JOIN objects USING(sha256)"):
            try:
                _relative(row["relative_path"])
                if row["source_size"] != row["raw_size"]:
                    raise ArchiveError(f"reference size mismatch: {row['id']}")
            except ArchiveError as exc:
                result["failed"] += 1
                result["errors"].append(str(exc))
        for row in self.db.execute("SELECT * FROM objects ORDER BY sha256"):
            try:
                self._verify_object(row["sha256"], row["raw_size"])
                result["verified"] += 1
            except (ArchiveError, OSError) as exc:
                result["failed"] += 1
                result["errors"].append(str(exc))
        return result

    def status(self, list_refs=False):
        result = {"archive_root": str(self.root)}
        for table, label in (("objects", "objects"), ("file_refs", "references"), ("failures", "failures")):
            result[label] = self.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for column in ("raw_size", "compressed_size"):
            result[column] = self.db.execute(f"SELECT COALESCE(SUM({column}),0) FROM objects").fetchone()[0]
        result["referenced_raw_size"] = self.db.execute("SELECT COALESCE(SUM(source_size),0) FROM file_refs").fetchone()[0]
        result["failure_count_is_historical"] = True
        if list_refs:
            result["file_refs"] = [dict(row) for row in self.db.execute("SELECT * FROM file_refs ORDER BY id")]
        return result

    def restore(self, ref_ids, destination):
        destination = _safe_path(destination)
        if destination.exists():
            raise ArchiveError("restore destination must not exist; choose a new directory")
        if self.root in destination.parents or destination in self.root.parents:
            raise ArchiveError("restore destination and archive roots overlap")
        if not ref_ids:
            raise ArchiveError("at least one explicit reference id is required")
        selected = []
        names = set()
        for ref_id in dict.fromkeys(ref_ids):
            row = self.db.execute("SELECT r.*,o.raw_size FROM file_refs r JOIN objects o USING(sha256) WHERE r.id=?", (ref_id,)).fetchone()
            if row is None:
                raise ArchiveError(f"unknown reference id: {ref_id}")
            if row["source_size"] != row["raw_size"]:
                raise ArchiveError(f"reference size mismatch: {ref_id}")
            parts = _relative(row["relative_path"])
            normalized = os.path.normcase(os.path.join(*parts))
            if (normalized in names or any(normalized.startswith(name + os.sep)
                                          or name.startswith(normalized + os.sep) for name in names)):
                raise ArchiveError("restore filename collision; restore versions into separate directories")
            names.add(normalized)
            obj = self._verify_object(row["sha256"], row["raw_size"])
            selected.append((row, parts, obj))
        destination.parent.mkdir(parents=True, exist_ok=True)
        _safe_path(destination.parent)
        destination.mkdir()  # Exclusive: a competing creator is never overwritten.
        for row, parts, obj in selected:
            target = _safe_path(destination.joinpath(*parts))
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, temp_name = tempfile.mkstemp(prefix="restore-", suffix=".tmp", dir=_safe_path(target.parent))
            temp = Path(temp_name)
            try:
                digest = hashlib.sha256()
                size = 0
                with os.fdopen(fd, "wb") as output, gzip.open(_safe_path(obj), "rb") as source:
                    while block := source.read(CHUNK):
                        size += len(block)
                        if size > row["raw_size"]:
                            raise ArchiveError("restore integrity failed: oversized object")
                        digest.update(block)
                        output.write(block)
                    output.flush()
                    os.fsync(output.fileno())
                if size != row["raw_size"] or digest.hexdigest() != row["sha256"]:
                    raise ArchiveError("restore integrity failed")
                _safe_path(target)
                os.link(temp, target)  # No replace, even if a file appeared mid-run.
                _sync_directory(target.parent)
                # Verify actual persisted target bytes, not just the decompressor.
                check = hashlib.sha256()
                with target.open("rb") as restored:
                    while block := restored.read(CHUNK):
                        check.update(block)
                if check.hexdigest() != row["sha256"] or target.stat().st_size != row["raw_size"]:
                    raise ArchiveError("restored file integrity failed")
            finally:
                temp.unlink(missing_ok=True)
        return {"restored": len(selected), "destination": str(destination)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--archive-root", required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("archive").add_argument("--source-root", required=True)
    sub.add_parser("verify")
    sub.add_parser("status").add_argument("--list-refs", action="store_true")
    restore = sub.add_parser("restore")
    restore.add_argument("--ref-id", type=int, action="append", required=True)
    restore.add_argument("--destination", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "archive":
            source_root = _safe_path(args.source_root)
            archive_root = _safe_path(args.archive_root)
            if (source_root == archive_root or source_root in archive_root.parents
                    or archive_root in source_root.parents):
                raise ArchiveError("source and archive roots overlap")
        with EvidenceArchive(args.archive_root, create=args.command == "archive") as archive:
            if args.command == "archive":
                result = archive.archive(args.source_root)
            elif args.command == "restore":
                result = archive.restore(args.ref_id, args.destination)
            elif args.command == "verify":
                result = archive.verify()
            else:
                result = archive.status(args.list_refs)
        print(json.dumps(result, ensure_ascii=True))
        return 1 if result.get("failed") else 0
    except (ArchiveError, OSError, sqlite3.Error) as exc:
        print(json.dumps({"failed": 1, "error": str(exc)}, ensure_ascii=True))
        return 1


if __name__ == "__main__":
    sys.exit(main())
