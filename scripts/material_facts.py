"""Explicit local material build; never query, repair, transcribe or clean DATA."""
from collections import OrderedDict
from contextlib import ExitStack, closing, redirect_stdout, suppress
from datetime import date, datetime, time, timedelta
import io
import json
import os
from pathlib import Path
import re

from scripts import audio_cleanup, audio_segments as audio
from scripts.audio_segments import DAY_FOLDER as _DAY
from scripts import material_common as common
from scripts import transcript_results as results
from scripts.local_context import validate_role_tag
from scripts.local_data import build_index, export_records

_require = common.MaterialError.require
MAX_INPUT_FILES = 4096
MAX_DISCOVERY_ENTRIES = 16384
MAX_INPUT_BYTES = 256 * 1024 * 1024
MAX_INPUT_RECORDS = 500000
MAX_GROUPS = 1024
_SEGMENT = re.compile(r"(seg_[0-9]{4,})(?:\.attempt)?\.json\Z")
_DATED = re.compile(r"(stats|danmu|events)_(douyin|bilibili)_(.+)_([0-9]{4}-[0-9]{2}-[0-9]{2})\.jsonl\Z")
_SPEECH = re.compile(r"speech_(.+)_([0-9]{4}-[0-9]{2}-[0-9]{2})\.jsonl\Z")
_SUCCESS = {"current_speech", "current_no_speech", "cleaned_speech", "cleaned_no_speech"}


def _safe_reason(value, fallback="evidence_unconfirmed"):
    return common.safe_token(value, fallback)


def _day(stamp):
    _require(common.finite(stamp), "source_time_unconfirmed")
    try:
        return datetime.fromtimestamp(stamp, export_records.BEIJING).date().isoformat()
    except (ValueError, OverflowError, OSError) as error:
        raise common.MaterialError("source_time_unconfirmed") from error


class _Inputs:
    def __init__(self, data):
        self.data, self.files, self.bytes, self.records = data, {}, 0, 0
        self.appended, self.entries, self.raw_reads = False, 0, set()

    def add(self, path, *, raw=False, sound=False):
        path = Path(path)
        if path in self.files:
            return self.files[path][0]
        try:
            info = common.identity(path)
        except FileNotFoundError:
            return None
        _require(len(self.files) < MAX_INPUT_FILES, "discovery_capacity")
        self.files[path] = (info, raw, sound)
        if not sound:
            self.charge(info["size"])
        return info

    def charge(self, amount):
        self.bytes += amount
        _require(self.bytes <= MAX_INPUT_BYTES, "discovery_capacity")

    def record(self, amount=1):
        self.records += amount
        _require(self.records <= MAX_INPUT_RECORDS, "discovery_capacity")

    def observe(self, before, current, raw=True):
        if current == before:
            return
        # Only growth of the same single-link raw file is recoverable.
        _require(raw and current["size"] > before["size"] and current["nlink"] == 1
                 and all(current[key] == before[key] for key in ("dev", "ino")), "source_changed_during_build")
        self.appended = True

    def finish(self):
        for path, (before, raw, sound) in self.files.items():
            if sound:
                continue  # Audio validity belongs to the checked 7A/8A facts.
            try:
                current = common.identity(path)
            except (ValueError, OSError) as error:
                raise common.MaterialError("source_changed_during_build") from error
            self.observe(before, current, raw)

    def segment_names(self, folder):
        """Count all recognized evidence, even when the audio was already removed."""
        names = set()
        for path in _entries(folder, self):
            if audio.SEGMENT_FILE.fullmatch(path.name):
                self.add(path, sound=True)
                names.add(path.name)
        for dirname in (".segments", ".results", ".cleanup"):
            directory = folder / dirname
            if not directory.exists() and not audio._linked(directory):
                continue
            common.local_path(directory)
            for path in _entries(directory, self):
                if match := _SEGMENT.fullmatch(path.name):
                    self.add(path)
                    names.add(match[1] + ".flv")
        for name in (".speech-projection.json", ".speech-projection.pending.json", ".transcribed.json", ".transcribed.json.rebuild.pending"):
            path = folder / name
            if path.exists():
                self.add(path)
        return sorted(names, key=lambda item: int(item[4:-4]))


def _entries(path, inputs):
    found = []
    with os.scandir(path) as entries:
        for entry in entries:
            inputs.entries += 1
            _require(inputs.entries <= MAX_DISCOVERY_ENTRIES, "discovery_capacity")
            found.append(Path(entry.path))
    return sorted(found, key=lambda item: item.name)


def _raw_rows(path, is_json, inputs):
    before = inputs.add(path, raw=True)
    if before is None:
        return
    if path in inputs.raw_reads:
        inputs.charge(before["size"])
    inputs.raw_reads.add(path)
    with path.open("rb") as stream:
        inputs.observe(before, common.identity(stream.fileno()))
        remaining = before["size"]
        read = stream.read if is_json else stream.readline
        while remaining:
            raw = read(min(remaining, common.MAX_LINE_BYTES + 1))
            _require(raw, "source_changed_during_build")
            remaining -= len(raw)
            _require(len(raw) <= common.MAX_LINE_BYTES and (not is_json or not remaining), "source_line_too_large")
            if not is_json and not raw.endswith(b"\n"):
                _require(not remaining, "source_line_too_large")
                break  # The existing publisher also excludes an unfinished tail.
            if not raw.strip():
                continue
            value = common.decode(raw)
            _require(isinstance(value, dict), "source_record_invalid")
            inputs.record()
            yield value


def _output_identity(stream, path, expected=None):
    common.local_path(path)
    current = common.identity(stream if isinstance(stream, int) else stream.fileno())
    if (expected is not None and (current["dev"], current["ino"]) != (expected["dev"], expected["ino"])):
        raise common.MaterialError("material_changed")
    _require(common.identity(path) == current, "material_changed")
    return current


def _append_existing(path):
    # Python's ordinary append mode sets O_CREAT. A vanished leaf must stay absent.
    return open(path, "ab", opener=lambda name, flags: os.open(name, flags & ~os.O_CREAT))


class _Canonical:
    def __init__(self, root):
        self.root, self.handles = root, OrderedDict()
        self.sizes, self.counts, self.identities = {}, {}, {}

    def ensure(self, group):
        name = "canonical/" + group["id"] + ".jsonl"
        if name not in self.sizes:
            path = self.root / name
            with path.open("xb") as stream:
                self.identities[name] = self._sync(stream, path)
            self.sizes[name], self.counts[name] = 0, 0
        return name

    @staticmethod
    def _sync(stream, path, expected=None):
        before = _output_identity(stream, path, expected) if path is not None else None
        stream.flush()
        os.fsync(stream.fileno())
        if path is not None:
            _output_identity(stream, path, before)
        return before

    def _close_one(self):
        name, stream = self.handles.popitem(last=False)
        path = self.root / name if name in self.counts else None
        try:
            self._sync(stream, path, self.identities.get(name))
        except BaseException:
            # Keep the original flush failure even when close retries the flush.
            with suppress(OSError, ValueError):
                stream.close()
            raise
        stream.close()

    def emit(self, group, row):
        self.write(self.ensure(group), common.encode(row))

    def write(self, name, raw, *, directories=None):
        """Reopen an existing canonical file or lazily create a pinned share."""
        size = self.sizes.get(name, 0) + len(raw)
        _require(len(raw) <= common.MAX_LINE_BYTES and size <= common.MAX_FILE_BYTES, "material_capacity")
        path = self.root / name
        if name not in self.handles:
            if len(self.handles) >= 16:
                self._close_one()
            if directories is not None:
                path.parent.mkdir(exist_ok=True)
                directories.enter_context(common.guard_directory(path.parent))
                self.handles[name] = path.open("xb")
                self.counts[name] = 0  # Keep the path check on close even if the next check fails.
                self.identities[name] = _output_identity(self.handles[name], path)
            else:
                stream = _append_existing(common.local_path(path))
                try:
                    current = _output_identity(stream, path, self.identities[name])
                    _require(current["size"] == self.sizes[name], "material_changed")
                except BaseException:
                    stream.close()
                    raise
                self.handles[name] = stream
        self.handles.move_to_end(name)
        _output_identity(self.handles[name], path, self.identities[name])
        self.handles[name].write(raw)
        self.sizes[name] = size
        self.counts[name] += 1

    def close(self):
        failure = None
        while self.handles:
            try:
                self._close_one()
            except (OSError, ValueError) as error:
                failure = failure or error
        if failure is not None:
            raise failure


def _add_ref(target, data, path):
    ref = path.relative_to(data).as_posix()
    target["source"]["data_refs"].append(ref)
    return ref


def _window(day):
    start = datetime.combine(day, time.min, export_records.BEIJING)
    return start, start + timedelta(days=1)


def _shared_projection(data, root, target, inputs, directories):
    """Original six-stream bytes, through the builder's bounded source reader."""
    tag, platform, day = target["tag"], target["platform"], date.fromisoformat(target["date"])
    if (not re.fullmatch(r"[\w\u3400-\u9fff .()（）·-]{1,95}", tag)
            or tag != tag.strip(" .") or platform not in {"douyin", "bilibili"}):
        return {"status": "unsupported_tag"}
    beginning, finish = _window(day)
    lower, upper = beginning.timestamp(), finish.timestamp()
    counts = dict.fromkeys(export_records.NUMERIC, 0)
    present = dict.fromkeys(counts, False)
    output = _Canonical(root)
    relative = f"exports/数据/{day}/{platform}_{tag}.jsonl"

    def emit(value):
        # Keep legacy field insertion order/encoding; common.encode sorts keys.
        raw = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        output.write(relative, (raw + "\n").encode("utf-8"), directories=directories)

    try:
        for kind, path in export_records.sources(data, tag, platform, day):
            if inputs.add(path, raw=True) is None:
                continue
            _add_ref(target, data, path)
            if kind in {"watch", "room_meta"} or day.isoformat() in path.stem[-10:]:
                present[kind] = True
            for row in _raw_rows(path, kind == "room_meta", inputs):
                stamp = row.get("fetched_at" if kind == "room_meta" else "ts")
                _require(common.finite(stamp), "source_time_unconfirmed")
                if not lower <= stamp < upper:
                    continue
                if row.get("platform", platform) != platform or row.get("tag", tag) != tag:
                    raise common.MaterialError("source_identity_mismatch")
                emit(export_records.project(kind, row, stamp, tag, platform))
                counts[kind] += 1
                present[kind] = True
        if not any(counts.values()):
            return {"status": "empty"}
        emit({"stream": "export_info", "schema": 1, "platform": platform, "tag": tag,
              "from": beginning.isoformat(), "until_exclusive": finish.isoformat(),
              "counts": counts, "source_present": present, "window_is_session": False})
        return {"status": "available", "relative": relative, "records": sum(counts.values()), "identity": output.identities[relative]}
    except common.MaterialError:
        raise
    except (ValueError, OverflowError) as error:
        raise common.MaterialError("shared_projection_failed") from error
    finally:
        output.close()


def _evidence(data, folder, name):
    """Compare two independent reads. Never publish rows from another generation."""
    segment = data, folder, name
    status, result, digest = results._read_transcript(*segment)
    if status["history_usable"]:
        current = results.validate_success(*segment)
        _require(current["history_usable"] and all(current[k] == status[k] for k in
                 ("source_id", "generation", "result_sha256")), "source_changed_during_build")
        return current, result, digest, result["source"], True

    closed = result["source"] if result is not None else None
    if closed is None:
        with suppress(ValueError, OSError):
            closed = audio.verify_closed(*segment, require_source=False)
    # A failed attempt with no result is distinct from never accepted.
    missing = status.get("reason") == "result_missing"
    if missing or result is not None and not status.get("current_result"):
        try:
            intent = results._attempt(*segment)
            if missing and intent is not None:
                status = dict(status, reason="attempt_" + intent["state"])
            elif not missing and intent is None:
                status = dict(status, reason="attempt_missing")
        except (ValueError, OSError) as error:
            status = dict(status, reason=_safe_reason(getattr(error, "reason", None)), material_intent_bad=True)
    return status, result, digest, closed, False


def _segment_state(status, result):
    if status.get("material_intent_bad"):
        return "bad_intent"
    if result is not None and status.get("current_result") and status.get("history_usable"):
        return ("cleaned_" if status.get("audio_cleaned") else "current_") + ("no_speech" if result["outcome"] == "no_speech" else "speech")
    reason = status.get("reason", "")
    if reason == "attempt_pending":
        return "incomplete"
    if reason.startswith("attempt_") or reason in {"result_generation_missing", "predecessors_invalid"}:
        return "failed" if reason == "attempt_failed" else "bad_intent"
    if status.get("current_result") and not status.get("projection_ready"):
        return "projection_pending"
    return {"result_missing": "incomplete", "legacy_conflict": "legacy_unknown"}.get(reason, "blocked")


def _view_file(root, target, view, relative, expected, records):
    item = common.describe_file(root, relative)
    if any(item["identity"][key] != expected[key] for key in ("dev", "ino")):
        raise common.MaterialError("material_changed")
    item.update(records=records, view=view, **{key: target[key] for key in common.GROUP_KEYS},
                group_id=target["id"], format=common.VIEW_FORMATS[view],
                source=dict(target["source"], time_basis=common.TIME_BASIS[view]),
                redaction=dict(common.REDACTION[view]))
    return item


def _discover(inputs, group, unplaced, check_scope):
    """Collect observed dates first so grouping never depends on the current roster."""
    data, days = inputs.data, []
    for entry in _entries(data, inputs):
        check_scope()
        if match := _DAY.fullmatch(entry.name):
            validate_role_tag(match[1])
            date.fromisoformat(match[2])
            audio.safe_folder(data, entry)
            days.append((entry, match[1]))
            continue
        if match := _DATED.fullmatch(entry.name):
            kind, platform, tag, day = match.groups()
            date.fromisoformat(day)
        elif match := _SPEECH.fullmatch(entry.name):
            kind, platform, tag = "speech", "douyin", match[1]
            date.fromisoformat(match[2])
        elif entry.name.startswith("watch_") and entry.name.endswith(".jsonl"):
            kind, platform, tag = "watch", "douyin", entry.name[6:-6]
        elif match := re.fullmatch(r"room_meta_(douyin|bilibili)_(.+)\.json", entry.name):
            kind, platform, tag = "room_meta", match[1], match[2]
        else:
            continue
        validate_role_tag(tag)
        seen = set()
        for row in _raw_rows(entry, kind == "room_meta", inputs):
            _require(row.get("tag", tag) == tag and row.get("platform", platform) == platform, "source_identity_mismatch")
            day = _day(row.get("fetched_at" if kind == "room_meta" else "ts"))
            if day not in seen:
                seen.add(day)
                target = group(platform, tag, day)
                _add_ref(target, data, entry)
                if kind == "speech":
                    target["completeness"]["legacy_speech_unverified"] = True
        if not seen:
            unplaced.append({"source_ref": entry.name, "tag": tag, "reason": "no_committed_timestamped_rows"})
    return days


def _write_segment(inputs, canonical, group, unplaced, source, tag):
    data, folder, name = inputs.data, source.parent, source.name
    result_path = folder / ".results" / (source.stem + ".json")
    closed_path = folder / ".segments" / (source.stem + ".json")
    if result_path.exists() and (info := inputs.add(source, sound=True)) is not None:
        inputs.charge(2 * info["size"])
    status, result, digest, closed, eligible = _evidence(data, folder, name)
    reason = _safe_reason(status.get("reason"))
    if closed is None:
        unplaced.append({"source_ref": folder.name + "/" + name, "tag": tag, "reason": reason})
        return

    # Split midnight segments by each row's timestamp. Keep its original index.
    by_day = {}
    for index, row in enumerate(result["rows"] if eligible else ()):
        inputs.record()
        target = group("douyin", tag, _day(row["ts"]))
        by_day.setdefault(target["date"], (target, []))[1].append((index, row))
    if not by_day:
        target = group("douyin", tag, _day(closed["start_ts"]))
        by_day[target["date"]] = (target, [])
    present = None
    with suppress(OSError):
        present = audio_cleanup._present(source)
    audio_state = "missing_unconfirmed" if present is False else "unconfirmed"
    if status["audio_cleaned"] or status["reusable"]:
        audio_state = "cleaned" if status["audio_cleaned"] else "present"
    identity = {"source_id": closed["source_id"], "generation": status["generation"], "result_sha256": digest}
    for target, rows in by_day.values():
        closed_ref = _add_ref(target, data, closed_path)
        result_ref = _add_ref(target, data, result_path) if result is not None else None
        fact = {"segment": name, "result_ref": result_ref, "closed_ref": closed_ref, **identity,
            "state": _segment_state(status, result), "reason": reason,
            "outcome": result["outcome"] if result is not None else None,
            "rows": len(result["rows"]) if result is not None else None, "canonical_records": len(rows),
            **{key: status.get(key) is True for key in ("current_result", "projection_ready", "history_usable")},
            "audio_state": audio_state, "cleanup_state": status.get("cleanup_state", "unconfirmed"), "source_present": present}
        target["completeness"]["segments"].append(fact)
        if eligible:
            canonical.ensure(target)
            target["views"]["canonical"]["available"] = True
        for index, row in rows:
            source_ref = {"result_ref": result_ref, **identity, "json_pointer": "/rows/" + str(index),
                "off": row["off"], "audio_state": audio_state, "cleanup_state": status.get("cleanup_state"),
                "verified_at": target["source"]["verified_at"], "original_line": None,
                "time_basis": common.TIME_BASIS["canonical"]}
            canonical.emit(target, dict(row, stream="speech", platform="douyin", source=source_ref,
                                        view="canonical", redaction=dict(common.REDACTION["canonical"])))


def _group_files(inputs, canonical, target, directories):
    root, files = canonical.root, []
    view = target["views"]["canonical"]
    if view["available"]:
        relative = "canonical/" + target["id"] + ".jsonl"
        count = canonical.counts[relative]
        files.append(_view_file(root, target, "canonical", relative, canonical.identities[relative], count))
        view.update(records=count, status="available" if count else "no_speech")
    shared = target["views"]["shared"]
    info = _shared_projection(inputs.data, root, target, inputs, directories)
    shared["status"] = info["status"]
    if info["status"] == "available":
        files.append(_view_file(root, target, "shared", info["relative"], info["identity"], info["records"]))
        shared.update(available=True, records=info["records"])
    summary = target["completeness"]
    counts, facts = summary["counts"], summary["segments"]
    counts.update(canonical_records=view["records"], segment_associations=len(facts), shared_records=shared["records"])
    for fact in facts:
        key = "current_success" if fact["state"] in _SUCCESS else fact["state"]
        if key in counts:
            counts[key] += 1
        counts["no_speech"] += fact["outcome"] == "no_speech" and fact["history_usable"]
        counts["audio_cleaned"] += fact["audio_state"] == "cleaned"
    partial = counts["current_success"] != len(facts)
    summary["state"] = "partial" if partial else "current_at_build" if facts else "unknown"
    # Both view descriptors already reference this list. Deduplicate once, in place.
    refs = target["source"]["data_refs"]
    refs[:] = sorted(set(refs))
    for item in files:
        item["completeness"] = dict(summary, segments=[])
    return files


def _catalog(root, count):
    if not count:
        return None
    path = root / "catalog.jsonl"
    with redirect_stdout(io.StringIO()):
        build_index.build(root / "exports", path)
    identity = common.identity(path)
    with _append_existing(path) as stream:
        _Canonical._sync(stream, path, identity)
    catalog = common.describe_file(root, "catalog.jsonl")
    _require(catalog["identity"] == identity, "material_changed")
    return dict(catalog, records=count)


def build_materials(data, version_root, *, material_version, generated_at, expected_scope=None):
    """Build into one new, caller-owned version directory; return manifest parts."""
    data, root = common.local_path(data), common.local_path(version_root)
    scope = audio.data_scope(data)
    _require(expected_scope is None or scope == expected_scope, "data_scope_changed")
    if (data == root or data in root.parents or root in data.parents
            or not isinstance(material_version, str) or not material_version or len(material_version) > 128
            or common.timestamp(generated_at) is None):
        raise common.MaterialError("material_build_invalid")
    _require(root.is_dir(), "material_path_unconfirmed")
    directories = ExitStack()
    groups, inputs, canonical = {}, _Inputs(data), _Canonical(root)
    unplaced, segment_total = [], 0

    def check_scope():
        _require(audio.data_scope(data) == scope, "data_scope_changed")

    def group(platform, tag, day):
        key = (platform, tag, day)
        if key not in groups:
            validate_role_tag(tag)
            _require(len(groups) < MAX_GROUPS, "discovery_capacity")
            midnight, until = _window(date.fromisoformat(day))
            groups[key] = {"id": common.group_id(*key), "platform": platform, "tag": tag, "date": day,
                "from": midnight.isoformat(), "until_exclusive": until.isoformat(),
                "window_is_session": False,
                "source": {"version": material_version, "generated_at": generated_at, "verified_at": generated_at,
                    "data_refs": [], "time_basis": "view_dependent_unverified", "tag_is_speaker": False,
                    "notes": ["date_window_is_not_a_session", "tag_is_not_a_speaker",
                              "canonical_writer_clock_shared_stored_timestamp_both_unverified"]},
                "completeness": {"state": "unknown", "coverage": "observed_material_only",
                    "raw_freshness": common.FRESHNESS, "inputs_nonatomic": True,
                    "capture_complete": None, "legacy_speech_unverified": False, "segments": [],
                    "counts": dict.fromkeys(common.COUNTS, 0) | {"raw_records": None, "redaction_replacements": None}},
                "views": {view: {"available": False, "records": 0, "status": status, "redaction": dict(common.REDACTION[view])}
                          for view, status in (("canonical", "unavailable"), ("shared", "empty"))}}
        return groups[key]

    with directories, closing(canonical):
        try:
            directories.enter_context(common.guard_directory(data))
            directories.enter_context(common.guard_directory(root))
            for directory in (root / "canonical", root / "exports", root / "exports/数据"):
                directory.mkdir(exist_ok=True)
                directories.enter_context(common.guard_directory(directory))
            for folder, tag in _discover(inputs, group, unplaced, check_scope):
                with common.guard_directory(folder):
                    for name in inputs.segment_names(folder):
                        check_scope()
                        segment_total += 1
                        _write_segment(inputs, canonical, group, unplaced, folder / name, tag)
            canonical.close()
            files = []
            ordered = sorted(groups.values(), key=lambda item: (item["date"], item["platform"], item["tag"]))
            for target in ordered:
                check_scope()
                files.extend(_group_files(inputs, canonical, target, directories))
            catalog = _catalog(root, sum(item["view"] == "shared" for item in files))
            inputs.finish()
            check_scope()
            if inputs.appended:
                for item in (*ordered, *files):
                    item["completeness"]["state"] = "partial"
            return {"groups": ordered,
                "files": sorted(files, key=lambda item: (item["view"], item["date"], item["platform"], item["tag"], item["path"])),
                "catalog": catalog,
                "discovery": {"files_checked": len(inputs.files), "directory_entries_checked": inputs.entries, "segments_found": segment_total,
                    "records_examined": inputs.records, "budgeted_input_bytes": inputs.bytes, "inputs_nonatomic": True,
                    "append_observed": inputs.appended, "unplaced_segments": unplaced,
                    "limits": {"files": MAX_INPUT_FILES, "entries": MAX_DISCOVERY_ENTRIES, "bytes": MAX_INPUT_BYTES, "records": MAX_INPUT_RECORDS, "groups": MAX_GROUPS},
                    "no_records_does_not_mean_offline": True}}
        except common.MaterialError:
            raise
        except (OSError, ValueError, TypeError, KeyError) as error:
            raise common.MaterialError("material_build_failed") from error
