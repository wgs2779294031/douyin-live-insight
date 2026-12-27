"""Bounded, read-only queries over one pinned customer material snapshot.

Order is manifest file order, then byte order within each JSONL file.  It is
not a global time sort.  Only consumed 64 KiB chunks are rehashed; raw DATA is
not revisited.  Store owns snapshot/path/scope checks and publication.
"""
import base64
import copy
from datetime import date as _date, datetime, timedelta
import hashlib
import hmac
import io
import re

from scripts import material_common as common
from scripts.local_data.build_index import STREAMS
from scripts.local_data.export_records import NUMERIC, TEXT
from scripts.record_io import valid_hex as _is_digest


CHUNK_BYTES = common.CHUNK_BYTES
MAX_DATA_BYTES = 1024 * 1024
MAX_SCAN_LINES = 1000
MAX_SCAN_FILES = 64
MAX_LINE_BYTES = common.MAX_LINE_BYTES
MAX_MANIFEST_BYTES = common.MAX_MANIFEST_BYTES
MAX_CURSOR_BYTES = 2048
FRESHNESS = common.FRESHNESS
_IDENTITY = {"dev", "ino", "size", "mtime_ns", "nlink"}
_GROUP_SOURCE_KEYS = {"version", "generated_at", "verified_at", "data_refs", "time_basis", "tag_is_speaker"}
_CANONICAL_KEYS = {"stream", "platform", "tag", "ts", "time", "text", "dur", "seg", "off", "view", "redaction", "source"}
# Keep the exporter's scalar fields and explicitly allow its derived fields.
_SHARED_KEYS = {"stream", "platform", "tag", "ts", "type", "room_id", "seg", "state",
                "method", "sides", "products", "listed_rank_entries"}
for fields in (*NUMERIC.values(), *TEXT.values()):
    _SHARED_KEYS.update(fields.split())


class MaterialQueryError(common.RecordError):
    pass


def _require(condition, reason="material_corrupt"):
    MaterialQueryError.require(condition, reason)


def _checked_fields(value, validators, *, schema_order=False):
    """Keep only known metadata. Missing and null fields remain distinct."""
    _require(isinstance(value, dict))
    result = {}
    for key in (validators if schema_order else value):
        if key in validators and key in value:
            item = value[key]
            _require(item is None or validators[key](item))
            result[key] = copy.deepcopy(item)
    return result


def _group_source(value):
    return {key: item for key, item in _checked_fields(value, _SOURCE_FIELDS).items() if key in _GROUP_SOURCE_KEYS}


def _completeness(value):
    _require(isinstance(value, dict))
    result = {}
    if "counts" in value:
        result["counts"] = _checked_fields(value["counts"], _COUNT_FIELDS)
    for key in ("state", "coverage", "raw_freshness"):
        if key in value:
            _require(_text(value[key], 64))
            result[key] = value[key]
    if "segments" in value:
        _require(isinstance(value["segments"], list))
        result["segments"] = [_checked_fields(segment, _SEGMENT_FIELDS) for segment in value["segments"]]
    result.update(_checked_fields(value, _FACT_FIELDS, schema_order=True))
    return result


def _redaction(view, value):
    _require(isinstance(value, dict))
    expected = common.REDACTION[view]
    for key, item in expected.items():
        _require(value.get(key) is item if isinstance(item, bool) else value.get(key) == item)
    return dict(expected)


def _decode(raw):
    try:
        return common.decode(raw)
    except (ValueError, UnicodeError, RecursionError):
        raise MaterialQueryError("material_corrupt")


def _integer(value, minimum=0, maximum=2**63 - 1):
    return type(value) is int and minimum <= value <= maximum


def _text(value, limit=128):
    return (isinstance(value, str) and 0 < len(value) <= limit
            and not any(ord(char) < 32 or ord(char) == 127 for char in value))


def _day(value):
    try:
        return isinstance(value, str) and _date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _window(group):
    try:
        start, end = (datetime.fromisoformat(group[key]) for key in ("from", "until_exclusive"))
        return (start.utcoffset() == end.utcoffset() == timedelta(hours=8)
                and start.date().isoformat() == group["date"] and start < end)
    except (KeyError, TypeError, ValueError):
        return False


def _relative(value):
    # Common checks the physical components again when opening.  Never accept
    # Windows aliases/ADS even when this module is exercised on another OS.
    return (isinstance(value, str) and 0 < len(value) <= 1024
            and not any(char in value for char in "\\:\x00")
            and all(part and part not in {".", ".."}
                    and part == part.rstrip(" .") for part in value.split("/")))


def _matches(pattern):
    regex = re.compile(pattern)
    return lambda value: isinstance(value, str) and regex.fullmatch(value)


def _boolean(value):
    return type(value) is bool


_is_token = _matches(r"[A-Za-z0-9_-]{1,128}")


def _nonnegative(value):
    return common.finite(value) and value >= 0


_COUNT_FIELDS = dict.fromkeys(sorted((*common.COUNTS, "raw_records", "redaction_replacements")), _integer)
_FACT_FIELDS = dict.fromkeys(("inputs_nonatomic", "capture_complete", "legacy_speech_unverified"), _boolean) | _COUNT_FIELDS
_SEGMENT_FIELDS = {
    **dict.fromkeys(("segment", "source_id", "generation", "result_sha256", "state", "reason",
                     "outcome", "audio_state", "cleanup_state"), lambda value: _text(value, 240)),
    **dict.fromkeys(("current_result", "projection_ready", "history_usable", "source_present"), _boolean),
    "result_ref": _relative, "closed_ref": _relative, "rows": _integer, "canonical_records": _integer,
}
_SOURCE_FIELDS = {
    **dict.fromkeys(("generated_at", "verified_at", "off"), _nonnegative),
    "result_ref": _relative, "data_refs": lambda refs: isinstance(refs, list) and all(map(_relative, refs)),
    "version": _is_token, "source_id": _is_digest, "result_sha256": _is_digest,
    "generation": _matches(r"[0-9a-f]{32}"), "json_pointer": _matches(r"/rows/(?:0|[1-9][0-9]{0,12})"),
    "cleanup_state": common.safe_token, "tag_is_speaker": lambda value: value is False,
    "time_basis": lambda value: value == "view_dependent_unverified" or value in common.TIME_BASIS.values(),
    "audio_state": lambda value: value in ("cleaned", "present", "missing_unconfirmed", "unconfirmed"),
    "original_line": lambda value: False,  # Only unknown/null is supported; never infer raw line numbers.
}


def valid_window(start, end):
    return (all(t is None or common.finite(t) for t in (start, end))
            and (start is None or end is None or start < end))


def _filters(view, room, date, platform, stream=None, time_from=None, time_until=None):
    _require(isinstance(view, str) and view in common.VIEW_FORMATS, "invalid_filter")
    _require(room is None or _text(room), "invalid_filter")
    _require(date is None or _day(date), "invalid_filter")
    _require(platform is None or isinstance(platform, str) and platform in {"douyin", "bilibili"}, "invalid_filter")
    if isinstance(stream, str):
        stream = [stream]
    if stream is not None:
        _require(isinstance(stream, (list, tuple)) and 1 <= len(stream) <= 6
                 and all(isinstance(item, str) and item in STREAMS for item in stream), "invalid_filter")
        stream = sorted(set(stream))
    _require(valid_window(time_from, time_until), "invalid_filter")
    return {"view": view, "room": room, "date": date, "platform": platform,
            "stream": stream, "time_from": time_from, "time_until": time_until}


def _limit(value):
    _require(_integer(value, 1, 200), "invalid_limit")
    return value


def _manifest(snapshot):
    """Validate and return the original manifest for local storage callers."""
    return _checked_views(snapshot)[0]


def _checked_views(snapshot):
    """Keep the source unchanged and build separately filtered groups and files."""
    value = snapshot.manifest
    try:
        size = len(common.json_bytes(value))
    except (TypeError, ValueError, RecursionError):
        raise MaterialQueryError("material_corrupt")
    _require(size <= MAX_MANIFEST_BYTES, "manifest_capacity")
    _require(common.has_schema(value) and _is_token(value.get("version")))
    _require(isinstance(value.get("files"), list) and isinstance(value.get("groups"), list))
    _require(isinstance(value.get("data_scope"), dict) and isinstance(value.get("discovery"), dict))
    for field in ("generated_at", "verified_at"):
        _require(_nonnegative(value.get(field)))
    _require(isinstance(snapshot.cursor_key, bytes) and len(snapshot.cursor_key) == 32)
    # Produce a separate, allowlisted projection once per manifest. A query
    # can return many rows from a single group without revalidating its facts.
    groups = {}
    for group in value["groups"]:
        _require(isinstance(group, dict) and _text(group.get("id")) and group["id"] not in groups)
        _require(_text(group.get("tag")) and _day(group.get("date")) and group.get("platform") in ("douyin", "bilibili"))
        _require(_window(group) and group.get("window_is_session") is False)
        _require(isinstance(group.get("views"), dict) and group["views"].keys() == common.VIEW_FORMATS.keys())
        public = {key: group[key] for key in
                  ("id", "platform", "tag", "date", "from", "until_exclusive", "window_is_session")}
        public["source"] = _group_source(group.get("source"))
        public["completeness"] = _completeness(group.get("completeness"))
        public["views"] = {}
        for view, info in group["views"].items():
            _require(isinstance(info, dict) and _boolean(info.get("available"))
                     and _integer(info.get("records")) and _text(info.get("status"), 64))
            public["views"][view] = {"available": info["available"], "records": info["records"],
                "status": info["status"], "redaction": _redaction(view, info.get("redaction"))}
        groups[group["id"]] = public
    files, seen = [], set()
    required = {"path", "view", "tag", "date", "platform", "group_id", "format",
                "bytes", "sha256", "identity", "chunks"}
    for entry in value["files"]:
        _require(isinstance(entry, dict) and required <= entry.keys())
        identity = entry["identity"]
        _require(_relative(entry["path"]) and entry["path"].casefold() not in seen)
        _require(entry["view"] in ("canonical", "shared") and _text(entry["group_id"]))
        _require(entry["format"] == common.VIEW_FORMATS[entry["view"]])
        _require(_integer(entry["bytes"]) and _is_digest(entry["sha256"]))
        _require(isinstance(identity, dict) and set(identity) == _IDENTITY)
        # Windows uses an unsigned 64-bit volume ID and up to 128 bits for the file ID.
        _require(_integer(identity["dev"], maximum=2**64 - 1) and _integer(identity["ino"], maximum=2**128 - 1))
        _require(all(_integer(identity[field]) for field in ("size", "mtime_ns", "nlink")))
        _require(identity["size"] == entry["bytes"] and identity["nlink"] == 1)
        _require(isinstance(entry["chunks"], list)
                 and len(entry["chunks"]) == (entry["bytes"] + CHUNK_BYTES - 1) // CHUNK_BYTES
                 and all(map(_is_digest, entry["chunks"])))
        _require("records" not in entry or _integer(entry["records"]))
        group = groups.get(entry["group_id"])
        _require(group is not None and all(group[key] == entry[key] for key in common.GROUP_KEYS))
        entry = entry.copy()
        entry["source"] = group["source"] | _group_source(entry.get("source", {}))
        entry["completeness"] = _completeness(entry["completeness"]) if "completeness" in entry else group["completeness"]
        if "redaction" in entry:
            _redaction(entry["view"], entry["redaction"])
        files.append(entry)
        seen.add(entry["path"].casefold())
    return value, groups, files


def _filter_digest(filters):
    return hashlib.sha256(common.json_bytes(filters)).hexdigest()


def _encode_cursor(snapshot, kind, filters, position):
    value = {"schema": 1, "kind": kind, "version": snapshot.manifest["version"],
             "filters": _filter_digest(filters), "position": position}
    raw = common.json_bytes(value)
    encoded = base64.urlsafe_b64encode(raw).rstrip(b"=")
    mac = hmac.new(snapshot.cursor_key, raw, hashlib.sha256).hexdigest().encode("ascii")
    return (encoded + b"." + mac).decode("ascii")


def cursor_shape(token):
    return (isinstance(token, str) and len(token) <= MAX_CURSOR_BYTES
            and re.fullmatch(r"[A-Za-z0-9_-]+\.[0-9a-f]{64}", token) is not None)


def _cursor(snapshot, token, kind, filters):
    initial = {"file": 0, "offset": 0} if kind == "query" else {"index": 0}
    if token is None:
        return initial
    try:
        _require(cursor_shape(token), "invalid_cursor")
        encoded, mac = token.encode("ascii").split(b".")
        raw = base64.urlsafe_b64decode(encoded + b"=" * (-len(encoded) % 4))
        _require(base64.urlsafe_b64encode(raw).rstrip(b"=") == encoded, "invalid_cursor")
        expected = hmac.new(snapshot.cursor_key, raw, hashlib.sha256).hexdigest().encode("ascii")
        _require(hmac.compare_digest(mac, expected), "invalid_cursor")
        value = common.decode(raw)
        _require(common.has_schema(value, kind) and set(value) == {"schema", "kind", "version", "filters", "position"}
                 and value["filters"] == _filter_digest(filters), "invalid_cursor")
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise MaterialQueryError("invalid_cursor")
    _require(value["version"] == snapshot.manifest["version"], "cursor_expired")
    position = value["position"]
    _require(isinstance(position, dict) and position.keys() == initial.keys()
             and all(map(_integer, position.values())), "invalid_cursor")
    return position


def _matches_group(entry, filters):
    return all(filters[key] is None or filters[key] == entry[field]
               for key, field in (("room", "tag"), ("date", "date"), ("platform", "platform")))


class _Budget:
    def __init__(self):
        self.bytes = self.lines = self.files = 0

    def room_for_line(self):
        # A boundary check plus a maximum-size line spans at most three chunks.
        return self.lines < MAX_SCAN_LINES and self.bytes <= MAX_DATA_BYTES - 3 * CHUNK_BYTES


def _verified_lines(stream, entry, offset, budget):
    """Start with the byte before the cursor. Keep just one verified block and a partial line."""
    first = max(0, offset - 1) // CHUNK_BYTES
    stream.seek(first * CHUNK_BYTES)
    pending = b""
    for index in range(first, len(entry["chunks"])):
        length = min(CHUNK_BYTES, entry["bytes"] - index * CHUNK_BYTES)
        _require(budget.bytes + length <= MAX_DATA_BYTES, "query_budget")
        block = stream.read(length)
        budget.bytes += len(block)
        _require(len(block) == length and hashlib.sha256(block).hexdigest() == entry["chunks"][index],
                 "material_changed")
        if index == first and offset:
            within = offset - first * CHUNK_BYTES
            _require(block[within - 1] == 10, "invalid_cursor")
            block = block[within:]
        for part in io.BytesIO(block):
            pending += part
            _require(len(pending) <= MAX_LINE_BYTES, "material_line_too_large")
            if pending.endswith(b"\n"):
                budget.lines += 1
                yield pending
                pending = b""
                if not budget.room_for_line():
                    return
    _require(not pending)  # Published JSONL always terminates with LF.


def _row(raw, entry):
    value = _decode(raw)
    _require(isinstance(value, dict) and value.get("tag") == entry["tag"] and value.get("platform") == entry["platform"])
    if value.get("stream") == "export_info" and entry["view"] == "shared":
        _require(common.has_schema(value) and value.get("window_is_session") is False)
        return None
    canonical = entry["view"] == "canonical"
    _require(value.keys() <= (_CANONICAL_KEYS if canonical else _SHARED_KEYS))
    _require(value.get("stream") in STREAMS and common.finite(value.get("ts")))
    if canonical:
        _require(value["stream"] == "speech" and value.get("view") == "canonical")
        source = _checked_fields(value.get("source"), _SOURCE_FIELDS)
        _require(all(source.get(k) is not None for k in ("result_ref", "source_id", "generation", "result_sha256", "json_pointer")))
        _redaction("canonical", value.get("redaction"))
        value["source"] = source
    return value


def _project(raw, entry, filters, version, at):
    """Check the full record before filtering, including its manifest boundary."""
    value = _row(raw, entry)
    if value is None:
        _require(at + len(raw) == entry["bytes"])
        return None
    view = entry["view"]
    start, end, streams = filters["time_from"], filters["time_until"], filters["stream"]
    if (streams is not None and value["stream"] not in streams
            or start is not None and value["ts"] < start or end is not None and value["ts"] >= end):
        return None
    source = copy.deepcopy(entry["source"] | value.get("source", {}))
    source.update(time_basis=common.TIME_BASIS[view],
                  material={"version": version, "path": entry["path"], "sha256": entry["sha256"], "byte_offset": at},
                  freshness=FRESHNESS)
    value.update(source=source, view=view, completeness=copy.deepcopy(entry["completeness"]),
                 redaction=dict(common.REDACTION[view]), window_is_session=False, tag_is_speaker=False)
    return value


def _response(snapshot, items, cursor, budget, limited):
    # This is deliberately last: a switch/GC/change discards the entire page.
    snapshot.finish()
    refresh = {key: copy.deepcopy(snapshot.status[key]) for key in (*common.REFRESH_FIELDS, "snapshot_stale")
               if key in snapshot.status}
    return {"version": snapshot.manifest["version"], "items": items, "refresh": refresh,
            "next_cursor": cursor, "scan": {"bytes": budget.bytes, "lines": budget.lines,
                                               "files": budget.files, "limited": limited,
                                               "complete": cursor is None},
            "source_freshness": FRESHNESS, "window_is_session": False,
            "tag_is_speaker": False, "speaker_separation": False,
            "order": "manifest_file_then_line", "content_verification": "consumed_chunk_sha256"}


def query(snapshot, *, view="canonical", room=None, date=None, platform=None,
          stream=None, time_from=None, time_until=None, cursor=None, limit=50):
    """Return one bounded page; an empty limited page may have next_cursor."""
    filters = _filters(view, room, date, platform, stream, time_from, time_until)
    return _page(snapshot, "query", filters, cursor, limit)


def list_groups(snapshot, *, view="canonical", room=None, date=None, platform=None,
                cursor=None, limit=50):
    """List bounded manifest groups without opening any payload file."""
    return _page(snapshot, "groups", _filters(view, room, date, platform), cursor, limit)


def _page(snapshot, kind, filters, cursor, limit):
    """Both scans advance the cursor only past consumed records, even for empty pages."""
    limit = _limit(limit)
    manifest, groups, files = _checked_views(snapshot)
    position = _cursor(snapshot, cursor, kind, filters)
    listing = kind == "groups"
    view = filters["view"]
    entries = list(groups.values()) if listing else files
    index = position["index" if listing else "file"]
    offset = position.get("offset", 0)
    _require(index < len(entries) or index == len(entries) and not offset, "invalid_cursor")
    items, budget = [], _Budget()
    while index < len(entries) and len(items) < limit:
        entry = entries[index]
        if listing:
            if budget.lines >= MAX_SCAN_LINES:
                break
            budget.lines += 1
            if _matches_group(entry, filters):
                entry.update(view=view, view_info=entry.pop("views")[view],
                             source_freshness=FRESHNESS, tag_is_speaker=False)
                items.append(entry)
        else:
            matches = entry["view"] == view and _matches_group(entry, filters)
            _require(offset <= entry["bytes"] and (not offset or matches), "invalid_cursor")
            if matches and offset < entry["bytes"]:
                if budget.files >= MAX_SCAN_FILES or not budget.room_for_line():
                    break
                budget.files += 1
                with common.open_file(snapshot.root, entry["path"], expected=entry["identity"]) as handle:
                    for raw in _verified_lines(handle, entry, offset, budget):
                        item = _project(raw, entry, filters, manifest["version"], offset)
                        offset += len(raw)
                        if item is not None:
                            items.append(item)
                            if len(items) == limit:
                                break
                if offset < entry["bytes"]:  # Page full or scan budget reached within this file.
                    break
        index, offset = index + 1, 0
    position = {"index": index} if listing else {"file": index, "offset": offset}
    following = _encode_cursor(snapshot, kind, filters, position) if index < len(entries) else None
    return _response(snapshot, items, following, budget, following is not None and len(items) < limit)
