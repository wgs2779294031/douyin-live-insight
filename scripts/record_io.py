"""Shared encoding and durable file operations for local ASR and material records.

Callers own the file policy (including link checks), transaction locks and
read-back verification. Only the byte format and handle checks are common.
"""
from contextlib import contextmanager
import hashlib
import json
import math
import os
import re


class RecordError(ValueError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)

    @classmethod
    def require(cls, condition, reason):
        """Check an invariant without losing the caller's record type or failure reason."""
        if not condition:
            raise cls(reason)


_ANY_KIND = object()


def flv_offset(header):
    """Offset of PreviousTagSize0. Both the live stream and the disk probe accept extensions."""
    if len(header) < 9 or header[:4] != b"FLV\x01" or header[4] & ~5:
        raise ValueError("invalid_flv_header")
    offset = int.from_bytes(header[5:9], "big")
    if not 9 <= offset <= 4096:
        raise ValueError("invalid_header_length")
    return offset


def flv_tag(header, limits=None):
    """Inspect an 11-byte prefix. Only the live parser buffers bodies and needs size caps."""
    if len(header) < 11 or header[0] not in (8, 9, 18):
        raise ValueError("invalid_tag_type")
    size = int.from_bytes(header[1:4], "big")
    if limits is not None and not 1 <= size <= limits[header[0]]:
        raise ValueError("invalid_tag_size")
    if header[8:11] != b"\0\0\0":
        raise ValueError("invalid_stream_id")
    return header[0], size, int.from_bytes(header[4:7], "big") | header[7] << 24


def aac_fields(config):
    return config[0] >> 3, ((config[0] & 7) << 1) | (config[1] >> 7), (config[1] >> 3) & 15


def finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def observed_by(value, now):
    """A timestamp from a completed observation, before applying caller-specific freshness limits."""
    return finite(value) and 0 < value <= now


def identity_valid(value):
    """Validate a recorded process claim. The caller still verifies the live owner."""
    return (isinstance(value, dict) and value.get("state") == "alive"
            and type(value.get("pid")) is int and value["pid"] > 0
            and finite(value.get("created")) and value["created"] > 0)


def valid_hex(value, width=64):
    """Record identifiers are lowercase strings of a fixed width, never JSON numbers."""
    return isinstance(value, str) and len(value) == width and re.fullmatch("[0-9a-f]+", value) is not None


def has_schema(value, kind=_ANY_KIND, *, versions=(1,)):
    """Match only integer schema versions. JSON true must never stand in for 1."""
    return (isinstance(value, dict) and type(value.get("schema")) is int
            and value["schema"] in versions and (kind is _ANY_KIND or value.get("kind") == kind))


def payload(value):
    return {key: item for key, item in value.items() if key != "checksum"}


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


def sealed(value, encode=json_bytes):
    return dict(value, checksum=hashlib.sha256(encode(value)).hexdigest())


def checksum_matches(value, encode=json_bytes):
    return isinstance(value, dict) and value.get("checksum") == hashlib.sha256(encode(payload(value))).hexdigest()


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


def exact_digest(read, remaining, changed, chunk_size):
    """Read the advertised length and require EOF. The caller verifies file identity."""
    digest = hashlib.sha256()
    while remaining:
        chunk = read(min(chunk_size, remaining))
        if not chunk:
            raise changed
        digest.update(chunk)
        remaining -= len(chunk)
    if read(1):
        raise changed
    return digest.hexdigest()


def file_digest(path, regular, changed, chunk_size):
    before = regular(path)
    with _stable_reader(path, before, regular, changed) as stream:
        return before, exact_digest(stream.read, before.st_size, changed, chunk_size)


def publish(path, raw, check_target):
    from file_lock import atomic_bytes
    atomic_bytes(path, raw, check_target=check_target, cleanup_error=FileNotFoundError)
