"""Additive, bounded gzip CAS for explicitly selected GEO evidence.

No method deletes a raw blob. Asset IDs, grants and raw hashes remain in the
original manifest. All compression mappings share that same manifest database.
Storage roots must be private to the service, as required by AssetStore.
"""
from contextlib import contextmanager
import gzip
import hashlib
import os
import re
import stat
import tempfile
import zlib

from .outbound_assets import (
    AssetError, CHUNK_BYTES, _digest, _open_file, _root, _spec, _within,
)

MAX_GEO_BYTES = 32 * 1024 * 1024


class ReservedStream:
    """A seekable reader whose disk reservation lives until consumer close."""
    def __init__(self, stream, store, reservation):
        self.stream, self.store, self.reservation = stream, store, reservation

    def __getattr__(self, name):
        return getattr(self.stream, name)

    def __enter__(self):
        return self

    def __iter__(self):
        return self

    def __next__(self):
        return next(self.stream)

    def __exit__(self, *args):
        self.close()

    def close(self):
        try:
            self.stream.close()
        finally:
            if self.stream.closed and self.reservation is not None:
                self.store._release_writer(self.reservation)
                self.reservation = None


def eligible(row):
    return (row["kind"] == "evidence" and row["device_id"].endswith("-geo")
            and re.fullmatch(r"geo_[a-f0-9]{32}\.bin", row["filename"]) is not None
            and 0 <= row["size"] <= MAX_GEO_BYTES)


def signature(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def sync_directory(path):
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


class GeoAssetCompression:
    def __init__(self, store):
        self.store = store
        self.root = _root(store.root / "geo-compressed")
        self.objects = _root(self.root / "objects")
        self.temporary = _root(self.root / "tmp")
        self.locks = _root(self.root / "locks")
        with store._connect() as con:
            con.execute("""CREATE TABLE IF NOT EXISTS geo_compressed_assets(
                asset_id TEXT PRIMARY KEY REFERENCES assets(asset_id),
                sha256 TEXT NOT NULL, raw_size INTEGER NOT NULL,
                compressed_size INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")

    def object_path(self, row):
        _spec(row["sha256"], row["size"], min(self.store.max_file_bytes, MAX_GEO_BYTES))
        return _within(self.root, self.objects / row["sha256"][:2] / (row["sha256"] + ".gz"))

    @contextmanager
    def object_lock(self, row):
        path = _within(self.root, self.locks / (row["sha256"] + ".lock"))
        with path.open("a+b") as lock:
            if lock.seek(0, 2) == 0:
                lock.write(b"0")
                lock.flush()
            lock.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise AssetError("ASSET_CONFLICT", status_code=409) from exc
            yield

    def mapped(self, row):
        with self.store._connect() as con:
            mapping = con.execute("SELECT * FROM geo_compressed_assets WHERE asset_id=?",
                                  (row["asset_id"],)).fetchone()
        if mapping is None:
            return False
        if (mapping["sha256"], mapping["raw_size"]) != (row["sha256"], row["size"]):
            raise AssetError("ASSET_CONTENT_MISMATCH", status_code=422)
        return True

    def verified_stream(self, row, *, require_mapping=True):
        if require_mapping and not self.mapped(row):
            raise AssetError("ASSET_FILE_UNAVAILABLE", status_code=404)
        path = self.object_path(row)
        # TemporaryFile is unlinked immediately on POSIX and delete-on-close on
        # Windows. It is seekable for Range consumers, and never a permanent raw
        # cache. Verify all uncompressed bytes before exposing even one byte.
        reservation = self.store._admit_writer(row)
        output = None
        try:
            output = tempfile.TemporaryFile(mode="w+b", dir=self.temporary)
            with _open_file(self.root, path) as raw:
                before = signature(os.fstat(raw.fileno()))
                h, size = hashlib.sha256(), 0
                with gzip.GzipFile(fileobj=raw, mode="rb") as zipped:
                    while block := zipped.read(CHUNK_BYTES):
                        size += len(block)
                        if size > row["size"]:
                            raise AssetError("ASSET_CONTENT_MISMATCH", status_code=422)
                        h.update(block)
                        output.write(block)
                if (size, h.hexdigest()) != (row["size"], row["sha256"]):
                    raise AssetError("ASSET_CONTENT_MISMATCH", status_code=422)
                if signature(os.fstat(raw.fileno())) != before:
                    raise AssetError("ASSET_CONTENT_MISMATCH", status_code=422)
            output.seek(0)
            return ReservedStream(output, self.store, reservation)
        except (OSError, EOFError, zlib.error) as exc:
            if output is not None:
                ReservedStream(output, self.store, reservation).close()
            else:
                self.store._release_writer(reservation)
            raise AssetError("ASSET_CONTENT_MISMATCH", status_code=422) from exc
        except BaseException:
            if output is not None:
                ReservedStream(output, self.store, reservation).close()
            else:
                self.store._release_writer(reservation)
            raise

    def publish(self, row, temporary):
        destination = self.object_path(row)
        destination.parent.mkdir(exist_ok=True)
        _within(self.root, destination)
        try:
            os.link(temporary, destination)
            sync_directory(destination.parent)
        except FileExistsError:
            pass
        # Existing content is never replaced, even when it is corrupt.
        with self.verified_stream(row, require_mapping=False):
            pass
        with self.store._connect() as con:
            current = con.execute("SELECT * FROM assets WHERE asset_id=?", (row["asset_id"],)).fetchone()
            if current is None or any(current[k] != row[k] for k in
                    ("device_id", "dispatch_id", "sha256", "size", "filename", "kind")):
                raise AssetError("ASSET_CONFLICT", status_code=409)
            mapping = con.execute("SELECT * FROM geo_compressed_assets WHERE asset_id=?",
                                  (row["asset_id"],)).fetchone()
            if mapping is not None and (mapping["sha256"], mapping["raw_size"]) != (row["sha256"], row["size"]):
                raise AssetError("ASSET_CONFLICT", status_code=409)
            con.execute("""INSERT OR IGNORE INTO geo_compressed_assets
                (asset_id,sha256,raw_size,compressed_size) VALUES(?,?,?,?)""",
                        (row["asset_id"], row["sha256"], row["size"], destination.stat().st_size))

    def writer(self, row):
        return CompressedWriter(self, row)

    def prepare(self, row):
        if not eligible(row) or row["state"] != "complete":
            raise AssetError("ASSET_UPLOAD_FORBIDDEN", status_code=403)
        with self.store._connect() as con:
            writers = con.execute("""SELECT COUNT(*) FROM asset_writers w JOIN assets a USING(asset_id)
                WHERE a.sha256=?""", (row["sha256"],)).fetchone()[0]
        if writers:
            raise AssetError("ASSET_CONFLICT", status_code=409)
        original = _within(self.store._blobs, self.store._blobs / row["asset_id"])
        if original.exists():
            with _open_file(self.store._blobs, original) as source, self.writer(row) as writer:
                before = signature(os.fstat(source.fileno()))
                while block := source.read(CHUNK_BYTES):
                    writer.write(block)
                if signature(os.fstat(source.fileno())) != before:
                    raise AssetError("ASSET_CONTENT_MISMATCH", status_code=422)
                writer.finish()
        else:
            with self.verified_stream(row):
                pass
        with self.store._connect() as con:
            references = [dict(item) for item in con.execute(
                "SELECT asset_id,device_id,dispatch_id,kind,state,sha256,size,filename FROM assets WHERE sha256=?",
                (row["sha256"],))]
        raw_paths = []
        for ref in references:
            path = _within(self.store._blobs, self.store._blobs / ref["asset_id"])
            if path.exists():
                info = path.stat()
                if not stat.S_ISREG(info.st_mode):
                    raise AssetError("ASSET_NOT_REGULAR_FILE")
                raw_paths.append({"asset_id": ref["asset_id"], "path": str(path), "device": info.st_dev,
                                  "inode": info.st_ino, "size": info.st_size, "nlink": info.st_nlink,
                                  "mtime_ns": info.st_mtime_ns})
        return {"asset_id": row["asset_id"], "raw_sha256": row["sha256"], "raw_size": row["size"],
                "compressed_size": self.object_path(row).stat().st_size, "references": references,
                "raw_paths": raw_paths, "deleted": 0,
                "warning": "Preparation does not authorize retirement or prove external hardlink coverage."}

    def materialize_path(self, row):
        """Explicit legacy Path fallback: recreates a verified raw blob on disk."""
        destination = _within(self.store._blobs, self.store._blobs / row["asset_id"])
        with self.object_lock(row):
            if destination.exists():
                with _open_file(self.store._blobs, destination) as stream:
                    if _digest(stream, maximum=row["size"]) != (row["sha256"], row["size"]):
                        raise AssetError("ASSET_CONTENT_MISMATCH", status_code=422)
                return destination
            from .outbound_assets import _VerifiedWriter
            # Writer ledger blocks compliant maintenance; raw publication uses
            # no-overwrite hardlink plus exact digest verification on collision.
            writer_id = self.store._admit_writer(row)
            try:
                with self.verified_stream(row) as source, _VerifiedWriter(
                        self.store._blobs, destination, sha256=row["sha256"], size=row["size"],
                        maximum=min(MAX_GEO_BYTES, self.store.max_file_bytes), lock=self.store._lock,
                        complete=lambda: destination) as writer:
                    while block := source.read(CHUNK_BYTES):
                        writer.write(block)
                    return writer.finish()
            finally:
                self.store._release_writer(writer_id)


class CompressedWriter:
    def __init__(self, archive, row):
        self.archive, self.row = archive, row
        self.finished, self.received = False, 0
        self.hasher = hashlib.sha256()
        # gzip can be slightly larger than its input. Bound the temporary
        # compression budget conservatively; publish verification additionally
        # reserves one raw-size reader until it closes.
        self.writer_id = archive.store._admit_writer({**row, "size": row["size"] + 1024 * 1024})
        self.raw = self.zipped = None
        self.path = None
        try:
            fd, name = tempfile.mkstemp(prefix="upload-", suffix=".gz.part", dir=archive.temporary)
            from pathlib import Path
            self.path = Path(name)
            self.raw = os.fdopen(fd, "wb")
            self.zipped = gzip.GzipFile(filename="", fileobj=self.raw, mode="wb", mtime=0, compresslevel=6)
        except BaseException:
            self.__exit__()
            raise

    def __enter__(self):
        return self

    def write(self, chunk):
        if self.finished or not isinstance(chunk, bytes):
            raise AssetError("ASSET_STREAM_INVALID")
        self.received += len(chunk)
        if self.received > self.row["size"] or self.received > MAX_GEO_BYTES:
            raise AssetError("ASSET_TOO_LARGE", status_code=413)
        self.hasher.update(chunk)
        self.zipped.write(chunk)

    def finish(self):
        if self.finished:
            raise AssetError("ASSET_STREAM_FINISHED")
        if (self.received, self.hasher.hexdigest()) != (self.row["size"], self.row["sha256"]):
            raise AssetError("ASSET_CONTENT_MISMATCH", status_code=422)
        self.zipped.close()
        self.raw.flush()
        os.fsync(self.raw.fileno())
        self.raw.close()
        with self.archive.object_lock(self.row):
            original = _within(self.archive.store._blobs, self.archive.store._blobs / self.row["asset_id"])
            if original.exists():
                with _open_file(self.archive.store._blobs, original) as source:
                    if _digest(source, maximum=self.row["size"]) != (self.row["sha256"], self.row["size"]):
                        raise AssetError("ASSET_CONTENT_MISMATCH", status_code=422)
            self.archive.publish(self.row, self.path)
            result = self.archive.store._complete(self.row)
        self.finished = True
        return result

    def __exit__(self, *args):
        try:
            try:
                if self.zipped is not None:
                    self.zipped.close()
            finally:
                try:
                    if self.raw is not None:
                        self.raw.close()
                finally:
                    if self.path is not None:
                        self.path.unlink(missing_ok=True)
        finally:
            if self.writer_id is not None:
                self.archive.store._release_writer(self.writer_id)
                self.writer_id = None
