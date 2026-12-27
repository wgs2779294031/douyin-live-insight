"""Durable segment allocation and writer-published closure facts.

The counter is never removed by audio cleanup. A missing closure is unconfirmed,
not a claim that a file has stopped growing. No function here deletes audio.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat

from file_lock import file_lock
from scripts import record_io
from scripts.record_io import signature as _signature

INDEX = ".segment-index.json"
CLOSED = ".segments"
DAY_FOLDER = re.compile(r"audio_(.+)_([0-9]{4}-[0-9]{2}-[0-9]{2})\Z")
SEGMENT_FILE = re.compile(r"seg_([0-9]{4,})\.flv\Z")
_NAME = re.compile(r"seg_([0-9]+)\.flv\Z")
_HEX = re.compile(r"[0-9a-f]{64}\Z")
_MAX_NUMBER = 2 ** 53 - 1
_MAX_JSON = 4 * 1024 * 1024


class SegmentError(record_io.RecordError):
    pass


_require = SegmentError.require


def _linked(path):
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def _no_links(path):
    for current in (path, *path.parents):
        _require(not _linked(current), "linked_path")


def _regular(path):
    _no_links(path)
    current = path.stat(follow_symlinks=False)
    _require(stat.S_ISREG(current.st_mode) and current.st_nlink == 1, "invalid_file")
    return current


def data_scope(data):
    root = Path(data).absolute()
    _no_links(root)
    current = root.stat(follow_symlinks=False)
    _require(stat.S_ISDIR(current.st_mode), "invalid_data")
    _require(current.st_dev >= 0 and current.st_ino > 0, "data_identity_unavailable")
    return {"path": os.path.normcase(str(root.resolve(strict=True))),
            "dev": current.st_dev, "ino": current.st_ino}


def safe_folder(data, folder):
    root = Path(data).absolute()
    data_scope(root)
    candidate = Path(folder).absolute()
    _no_links(candidate)
    _require(candidate.parent.resolve(strict=True) == root.resolve(strict=True), "outside_data")
    _require(candidate.is_dir(), "invalid_folder")
    return candidate


def fingerprint(path):
    before, digest = record_io.file_digest(Path(path), _regular, SegmentError("source_changed"), 1024 * 1024)
    return {"size": before.st_size, "mtime_ns": before.st_mtime_ns,
            "sha256": digest, "dev": before.st_dev, "ino": before.st_ino}


def read_json(path):
    raw = record_io.read_bytes(Path(path), _regular, _MAX_JSON, SegmentError("state_changed"),
                               oversized=SegmentError("state_too_large"))
    try:
        value = record_io.decode(raw.decode("utf-8"), SegmentError("invalid_json"))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise SegmentError("invalid_json") from error
    _require(isinstance(value, dict), "invalid_state")
    return value


def _check_target(path):
    if path.exists() or path.is_symlink():
        _regular(path)


def atomic_json(path, value):
    path = Path(path)
    _no_links(path.parent)
    _check_target(path)
    raw = record_io.json_bytes(value) + b"\n"
    _require(len(raw) <= _MAX_JSON, "state_too_large")
    record_io.publish(path, raw, _check_target)
    _require(read_json(path) == value, "commit_unverified")


def _number(name):
    match = _NAME.fullmatch(name)
    number = int(match[1]) if match else 0
    _require(1 <= number <= _MAX_NUMBER and name == "seg_%04d.flv" % number, "invalid_segment_name")
    return number


def _source_id(scope, relative, number):
    raw = json.dumps([scope, relative, number], ensure_ascii=False, sort_keys=True,
                     separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _same_scope(value, expected):
    return (isinstance(value, dict) and set(value) == {"path", "dev", "ino"}
            and isinstance(value["path"], str) and type(value["dev"]) is int
            and type(value["ino"]) is int and value == expected)


def _safe_lock(path):
    _no_links(path)
    if path.exists():
        _regular(path)


def _closure_path(folder, name):
    return folder / CLOSED / (Path(name).stem + ".json")


def verify_closed(data, folder, name, require_source=True):
    folder = safe_folder(data, folder)
    number = _number(name)
    record = read_json(_closure_path(folder, name))
    scope = data_scope(data)
    relative = folder.name + "/" + name
    if (not record_io.has_schema(record, "closed")
            or not _same_scope(record.get("scope"), scope) or record.get("relative") != relative
            or type(record.get("number")) is not int or record["number"] != number or record.get("file") != name
            or record.get("source_id") != _source_id(scope, relative, number)
            or type(record.get("size")) is not int or record["size"] < 0
            or type(record.get("mtime_ns")) is not int or record["mtime_ns"] < 0
            or type(record.get("dev")) is not int or record["dev"] < 0
            or type(record.get("ino")) is not int or record["ino"] <= 0
            or not isinstance(record.get("sha256"), str) or not _HEX.fullmatch(record["sha256"])
            or record.get("time_source") != "writer_wall_clock"
            or not isinstance(record.get("details"), dict)):
        raise SegmentError("invalid_closure")
    for key in ("start_ts", "end_ts"):
        _require(type(record.get(key)) in (int, float) and math.isfinite(record[key]), "invalid_closure")
    if require_source:
        current = fingerprint(folder / name)
        if any(current[key] != record[key] for key in current):
            raise SegmentError("source_changed")
    return record


def _last_reserved(data, folder):
    path = folder / INDEX
    try:
        state = read_json(path)
    except FileNotFoundError:
        return 0
    if (not record_io.has_schema(state, "segment_counter")
            or not _same_scope(state.get("scope"), data_scope(data)) or state.get("folder") != folder.name
            or type(state.get("last")) is not int or not 0 <= state["last"] <= _MAX_NUMBER):
        raise SegmentError("invalid_counter")
    return state["last"]


def _closed_names(folder):
    closed = folder / CLOSED
    if closed.exists() or closed.is_symlink():
        _no_links(closed)
        _require(closed.is_dir(), "invalid_closure_directory")
        for path in closed.glob("*.json"):
            yield path.stem + ".flv"


def reserve_segment(data, folder):
    folder = safe_folder(data, folder)
    index_path = folder / INDEX
    _safe_lock(index_path.with_name(index_path.name + ".lock"))
    with file_lock(index_path):
        maximum = _last_reserved(data, folder)
        for path in folder.glob("seg_*.flv"):
            _regular(path)
            maximum = max(maximum, _number(path.name))
        for name in _closed_names(folder):
            record = verify_closed(data, folder, name, require_source=False)
            maximum = max(maximum, record["number"])
        for filename in ("meta.json", ".transcribed.json"):
            try:
                old = read_json(folder / filename)
            except FileNotFoundError:
                continue
            if filename == "meta.json":
                segments = old.get("segments", [])
                sessions = old.get("sessions", [])
                if (not isinstance(segments, list) or not isinstance(sessions, list)
                        or any(not isinstance(row, dict) or "file" not in row for row in segments)
                        or any(not isinstance(row, dict) for row in sessions)):
                    raise SegmentError("invalid_legacy_meta")
                names = [row["file"] for row in segments]
            else:
                _require(all(isinstance(row, dict) for row in old.values()), "invalid_legacy_progress")
                names = old
            for name in names:
                _require(isinstance(name, str), "invalid_segment_name")
                maximum = max(maximum, _number(name))
        _require(maximum < _MAX_NUMBER, "counter_exhausted")
        number = maximum + 1
        atomic_json(index_path, {"schema": 1, "kind": "segment_counter", "scope": data_scope(data),
                                 "folder": folder.name, "last": number})
    return number, folder / ("seg_%04d.flv" % number)


def publish_closed(data, folder, path, index, start_ts, end_ts, **details):
    folder = safe_folder(data, folder)
    path = Path(path).absolute()
    _require(type(index) is int and 1 <= index <= _MAX_NUMBER, "invalid_segment_path")
    if path.parent != folder or path.name != "seg_%04d.flv" % index or _number(path.name) != index:
        raise SegmentError("invalid_segment_path")
    _require(index <= _last_reserved(data, folder), "unreserved_segment")
    for value in (start_ts, end_ts):
        _require(type(value) in (int, float) and math.isfinite(value), "invalid_source_time")
    scope = data_scope(data)
    relative = folder.name + "/" + path.name
    record = {"schema": 1, "kind": "closed", "scope": scope,
              "source_id": _source_id(scope, relative, index), "relative": relative,
              "number": index, "file": path.name, **fingerprint(path),
              "start_ts": start_ts, "end_ts": end_ts,
              "time_source": "writer_wall_clock", "details": details}
    directory = folder / CLOSED
    directory.mkdir(exist_ok=True)
    _no_links(directory)
    destination = _closure_path(folder, path.name)
    _safe_lock(destination.with_name(destination.name + ".lock"))
    with file_lock(destination):
        if destination.exists():
            _require(verify_closed(data, folder, path.name) == record, "closure_conflict")
        else:
            atomic_json(destination, record)
        _require(verify_closed(data, folder, path.name) == record, "commit_unverified")
    return record


def discover(data, folder):
    folder = safe_folder(data, folder)
    names = {path.name for path in folder.glob("seg_*.flv")}
    names.update(_closed_names(folder))
    results = []
    for name in sorted(names):
        try:
            record = verify_closed(data, folder, name)
        except (OSError, ValueError) as error:
            reason = getattr(error, "reason", "source_unconfirmed")
            results.append({"name": name, "state": "source_unconfirmed", "reason": reason})
        else:
            results.append({"name": name, "state": "closed", "reason": "closed", "closed": record})
    def order(row):
        try:
            number = _number(row["name"])
        except SegmentError:
            number = _MAX_NUMBER + 1
        return number, row["name"]
    return sorted(results, key=order)
