"""Shared encoding and durable file operations for local ASR facts.

Callers own the file policy (including link checks), transaction locks and
read-back verification. Only the byte format and handle checks are common.
"""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import tempfile


class RecordError(ValueError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


def sealed(value):
    return dict(value, checksum=hashlib.sha256(json_bytes(value)).hexdigest())


def decode(raw, invalid):
    def reject(_constant):
        raise invalid

    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise invalid
        return obj

    return json.loads(raw, object_pairs_hook=unique, parse_constant=reject)


def signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


@contextmanager
def _stable_reader(path, before, regular, changed):
    expected = signature(before)
    with path.open("rb") as stream:
        if signature(os.fstat(stream.fileno())) != expected:
            raise changed
        yield stream
        if signature(os.fstat(stream.fileno())) != expected:
            raise changed
    if signature(regular(path)) != expected:
        raise changed


def read_bytes(path, regular, limit, changed, *, oversized=None, overflow=None):
    before = regular(path)
    if oversized is not None and before.st_size > limit:
        raise oversized
    with _stable_reader(path, before, regular, changed) as stream:
        raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise overflow or changed
    return raw


def file_digest(path, regular, changed, chunk_size):
    before = regular(path)
    digest = hashlib.sha256()
    with _stable_reader(path, before, regular, changed) as stream:
        remaining = before.st_size
        while remaining:
            chunk = stream.read(min(chunk_size, remaining))
            if not chunk:
                raise changed
            digest.update(chunk)
            remaining -= len(chunk)
        if stream.read(1):
            raise changed
    return before, digest.hexdigest()


def publish(path, raw, check_target):
    fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        check_target(path)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
