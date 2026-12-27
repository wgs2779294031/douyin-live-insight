"""Local material bounds and guarded files; no jobs, network or audio processing."""
from contextlib import contextmanager, ExitStack
import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import stat

from scripts import audio_cleanup, audio_segments as audio, record_io
from scripts.record_io import RecordError, finite, has_schema, json_bytes

TERMINAL_LIMIT = 32
REFRESH_FIELDS = ("state", "version", "updated_at", "last_success_at", "error")
GROUP_KEYS = ("tag", "date", "platform")
CHUNK_BYTES = 65536
MAX_LINE_BYTES = 131072
MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
VERSION = re.compile(r"v_[0-9a-f]{32}\Z")
FRESHNESS = "snapshot_at_build_raw_not_rechecked"
REDACTION = {
    "canonical": {"policy": "none", "applied": False},
    "shared": {"policy": "legacy_url_email_phone", "actual_replacements": None, "original_row": None},
}
TIME_BASIS = {"canonical": "writer_wall_clock_plus_offset", "shared": "stored_record_timestamp_unverified"}
VIEW_FORMATS = {"canonical": "canonical_records", "shared": "shared_projection"}
COUNTS = ("canonical_records", "segment_associations", "current_success", "no_speech", "audio_cleaned",
          "projection_pending", "incomplete", "failed", "legacy_unknown", "bad_intent", "blocked", "shared_records")


class MaterialError(RecordError):
    pass


_require = MaterialError.require


def timestamp(value):
    return value if finite(value) and value > 0 else None


def version(value):
    return value if isinstance(value, str) and VERSION.fullmatch(value) else None


def safe_token(value, fallback=""):
    return value if isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", value) else fallback


def valid_uuid(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value) is not None


def retention(limit=TERMINAL_LIMIT):
    return {"scope": "http_instance", "terminal_limit": limit, "persistent": False, "ttl_seconds": None}


def refresh_view(value, state, error):
    """Expose only public timestamps and version. Each transport controls its own code allowlist."""
    return {"state": state, "version": version(value.get("version")),
            "updated_at": timestamp(value.get("updated_at")), "last_success_at": timestamp(value.get("last_success_at")),
            "error": error, "snapshot_stale": value.get("snapshot_stale") is not False}


def valid_lookup(request_id, service_id):
    return (request_id is None and service_id is None) or (valid_uuid(request_id) and valid_uuid(service_id))


def encode(value):
    return json_bytes(value) + b"\n"


def seal(value):
    return record_io.sealed(value, encode)


def checked(value):
    _require(record_io.checksum_matches(value, encode), "material_record_invalid")
    return value


def group_id(platform, tag, day):
    return hashlib.sha256(encode([platform, tag, day])).hexdigest()[:24]


def relative(name):
    if (not isinstance(name, str) or not name or len(name) > 240 or "\\" in name or ":" in name
            or any(ord(char) < 32 for char in name)):
        raise MaterialError("material_path_invalid")
    path = PurePosixPath(name)
    if path.is_absolute() or path.as_posix() != name or any(part in ("", ".", "..") or part != part.rstrip(" .") for part in path.parts):
        raise MaterialError("material_path_invalid")
    return path


def local_path(path):
    value, path = str(path), Path(path)
    _require(path.is_absolute() and not value.startswith(("\\\\", "//")), "local_path_required")
    try:
        audio._no_links(path)
    except (OSError, ValueError):
        raise MaterialError("material_path_unconfirmed") from None
    return path.absolute()


def regular_file(info):
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not getattr(info, "st_file_attributes", 0) & 0x400


def identity(path):
    info = os.fstat(path) if isinstance(path, int) else audio._regular(local_path(path))
    _require(regular_file(info), "material_file_unconfirmed")
    return {"dev": info.st_dev, "ino": info.st_ino, "size": info.st_size,
            "mtime_ns": info.st_mtime_ns, "nlink": info.st_nlink}


class _DirectoryGuard(audio_cleanup._Guard):
    def __init__(self, path):
        super().__init__(path, directory=True)

    def __enter__(self):
        audio._no_links(self.path)
        before = audio.data_scope(self.path)
        # Include FILE_LIST_DIRECTORY. Attribute-only access would not hold
        # the namespace lease required while reading a material snapshot.
        return self._open_checked((before["dev"], before["ino"]), 0x81, MaterialError("material_path_unconfirmed"))


@contextmanager
def guard_directory(path):
    path = local_path(path)
    _require(os.name == "nt", "material_platform_unsupported")
    try:
        with _DirectoryGuard(path) as guard:
            yield guard
            guard.verify()
    except (OSError, audio_cleanup.CleanupError, audio.SegmentError):
        raise MaterialError("material_path_unconfirmed") from None


@contextmanager
def directory_chain(base, child):
    base, child = local_path(base), local_path(child)
    try:
        parts = child.relative_to(base).parts
    except ValueError:
        raise MaterialError("material_path_invalid") from None
    with ExitStack() as stack:
        stack.enter_context(guard_directory(base))
        for part in parts:
            base = base / part
            stack.enter_context(guard_directory(base))
        yield


@contextmanager
def open_file(base, name, expected=None):
    path = Path(base).joinpath(*relative(name).parts)
    try:
        with directory_chain(base, path.parent), audio_cleanup._Guard(path) as guard:
            before = identity(guard.fd)
            _require(expected is None or before == expected, "material_changed")
            with os.fdopen(os.dup(guard.fd), "rb") as stream:
                yield stream
            _require(identity(guard.fd) == before, "material_changed")
            guard.verify()
    except (OSError, audio_cleanup.CleanupError, audio.SegmentError):
        raise MaterialError("material_unavailable") from None


def decode(raw):
    try:
        return record_io.decode(raw.decode("utf-8"), MaterialError("material_record_invalid"))
    except (UnicodeError, ValueError) as error:
        raise MaterialError("material_record_invalid") from error


def decode_object(raw, invalid):
    """Map malformed material rows and bridge responses to their own public errors."""
    try:
        value = decode(raw)
    except (ValueError, RecursionError):
        raise invalid from None
    if not isinstance(value, dict):
        raise invalid
    return value


def read_json(path, limit=MAX_MANIFEST_BYTES, expected_sha=None):
    path = Path(path)
    with open_file(path.parent, path.name) as stream:
        raw = stream.read(limit + 1)
    return json_object(raw, limit, expected_sha)


def json_object(raw, limit, expected_sha=None):
    _require(len(raw) <= limit, "material_capacity")
    _require(expected_sha is None or hashlib.sha256(raw).hexdigest() == expected_sha, "material_checksum_mismatch")
    value = decode(raw)
    _require(isinstance(value, dict), "material_record_invalid")
    return value


def write_json(path, value, limit=MAX_MANIFEST_BYTES):
    raw = encode(value)
    _require(len(raw) <= limit, "material_capacity")
    # Caller pins the owned parent and serializes publication.
    audio.atomic_json(path, value)
    return hashlib.sha256(raw).hexdigest()


def describe_file(base, name):
    digest, chunks, length = hashlib.sha256(), [], 0
    tail = 0
    with open_file(base, name) as stream:
        before = identity(stream.fileno())
        _require(before["size"] <= MAX_FILE_BYTES, "material_capacity")
        while raw := stream.read(CHUNK_BYTES):
            length += len(raw)
            digest.update(raw)
            chunks.append(hashlib.sha256(raw).hexdigest())
            for part in raw.splitlines(keepends=True):
                tail += len(part)
                _require(tail <= MAX_LINE_BYTES, "material_line_too_large")
                if part.endswith(b"\n"):
                    tail = 0
        _require(not tail, "material_truncated_line")
    return {"path": str(relative(name)), "bytes": length, "sha256": digest.hexdigest(),
            "identity": before, "chunks": chunks}


def delete_owned_file(base, name, expected_sha):
    """Only the Store's validated owner/layout GC calls this, never DATA."""
    path = Path(base).joinpath(*relative(name).parts)
    may_mark = False
    with directory_chain(base, path.parent), audio_cleanup._Guard(path, delete=True) as guard:
        before = identity(guard.fd)
        _require(before["size"] <= 512 * 1024 * 1024, "material_capacity")
        digest = record_io.exact_digest(lambda n: os.read(guard.fd, n), before["size"],
                                        MaterialError("material_changed"), CHUNK_BYTES)
        _require(identity(guard.fd) == before and digest == expected_sha, "material_changed")
        try:
            # TRUE may take effect and then raise before returning. Retain
            # cancellation responsibility until postmark identity is checked.
            may_mark = True
            audio_cleanup._disposition_flag(guard, True)
            current = os.fstat(guard.fd)
            if current.st_nlink or record_io.signature(current) != (
                    before["dev"], before["ino"], before["size"], before["mtime_ns"]):
                raise MaterialError("material_changed")
            may_mark = False  # Closing the exact held file completes this GC.
        finally:
            if may_mark:
                try:
                    audio_cleanup._disposition_flag(guard, False)
                except BaseException as error:
                    # The caller retains its physical GC receipt; do not claim
                    # that a failed/unknown cancellation preserved this leaf.
                    raise MaterialError("material_gc_cancel_unconfirmed") from error


def delete_empty_directory(base, name, expected_scope, *, owner_sha=None):
    """Remove the exact owned directory; optional final owner leaf goes last.

    Acquiring DELETE before removing its marker refuses pinned query readers.
    This function does not follow paths out of the supplied owned namespace.
    """
    path = Path(base).joinpath(*relative(name).parts)
    with directory_chain(base, path):
        before = audio.data_scope(path)
        _require((before["dev"], before["ino"]) == (expected_scope["dev"], expected_scope["ino"]), "material_changed")
        with os.scandir(path) as entries:
            names = sorted(entry.name for entry in entries)
        _require(names == ([".owner.json"] if owner_sha is not None else []), "material_unknown_artifact")
    # Listing while holding a share-zero directory DELETE handle conflicts
    # with Windows enumeration. Reopen the same identity exclusively only
    # after this guarded listing; SetDisposition still refuses nonempty dirs.
    with directory_chain(base, path.parent), audio_cleanup._Guard(path, directory=True, delete=True) as guard:
        info = os.fstat(guard.fd)
        _require((info.st_dev, info.st_ino) == (expected_scope["dev"], expected_scope["ino"]), "material_changed")
        if owner_sha is not None:
            # The parent directory's DELETE handle is already pinned. Opening
            # another parent read guard would conflict with our own handle.
            with audio_cleanup._Guard(path / ".owner.json", delete=True) as owner:
                before = identity(owner.fd)
                _require(before["size"] <= 65536, "material_owner_unconfirmed")
                raw = os.read(owner.fd, 65537)
                if hashlib.sha256(raw).hexdigest() != owner_sha or identity(owner.fd) != before:
                    raise MaterialError("material_owner_unconfirmed")
                audio_cleanup._disposition_flag(owner, True)
        audio_cleanup._disposition_flag(guard, True)
