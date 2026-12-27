"""Durable per-segment facts and a recoverable compatibility speech projection.

All mutation uses the existing data/.transcribe.run lock. A result is the only
success authority; attempt files only prevent an older generation masquerading
as a pending/failed force attempt. Projection metadata is reconstructible.
"""
from __future__ import annotations

from contextlib import contextmanager, suppress
from datetime import datetime
from functools import wraps
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
import time

from file_lock import FileLock
from scripts import audio_segments as audio, record_io
from scripts.audio_segments import SEGMENT_FILE as _NAME
from scripts.record_io import json_bytes as _bytes, sealed as _seal

_GENERATION = re.compile(r"[0-9a-f]{32}\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_MAX_RESULT_BYTES = 16 * 1024 * 1024


class ResultError(record_io.RecordError):
    pass


_require = ResultError.require


class WriterBusy(RuntimeError):
    pass


@contextmanager
def writer(data):
    """One global writer, including direct calls and projection-only recovery."""
    scope = audio.data_scope(data)
    lock = FileLock(Path(scope["path"]) / ".transcribe.run", timeout=0)
    if not lock.acquire(blocking=False):
        raise WriterBusy("busy")
    try:
        yield
    finally:
        lock.release()


def _locked(function):
    @wraps(function)
    def wrapped(data, *args, **kwargs):
        with writer(data):
            return function(data, *args, **kwargs)
    return wrapped


def _supersedes(value):
    # Old candidate records have no cross-generation authority by default.
    entries = value.get("supersedes", [])
    _require(isinstance(entries, list) and len(entries) <= 3, "predecessors_invalid")
    pairs = set()
    for entry in entries:
        if (not isinstance(entry, dict) or set(entry) != {"generation", "result_sha256"}
                or not isinstance(entry["generation"], str) or not _GENERATION.fullmatch(entry["generation"])
                or not isinstance(entry["result_sha256"], str) or not _DIGEST.fullmatch(entry["result_sha256"])):
            raise ResultError("predecessors_invalid")
        pairs.add((entry["generation"], entry["result_sha256"]))
    _require(len(pairs) == len(entries), "predecessors_invalid")
    return pairs


def _authorization(result, attempt):
    _require(attempt is not None, "attempt_missing")
    if attempt["generation"] != result["generation"] or attempt["state"] != "pending":
        raise ResultError("attempt_" + attempt["state"])
    superseded = _supersedes(result)
    _require(superseded == _supersedes(attempt), "attempt_lineage_mismatch")
    return superseded


def _predecessors(proof, source_id):
    # The receipt and pending intent can refer to different generations of this source.
    return {(row["generation"], row["result_sha256"])
            for coverage in proof if (row := coverage.get(source_id)) is not None}


def _check_lineage(result, digest, attempt, proof, *, require_current):
    source_id = result["source"]["source_id"]
    observed = _predecessors(proof, source_id)
    replacing = observed - {(result["generation"], digest)}
    if require_current or replacing:
        try:
            allowed = _authorization(result, attempt)
        except ResultError as error:
            if replacing and not require_current:
                raise ResultError("result_generation_missing") from error
            raise
        _require(replacing.issubset(allowed), "result_generation_missing")


def _decode(raw):
    return record_io.decode(raw, ResultError("record_invalid"))


def _check_record(value, kind):
    try:
        valid = record_io.has_schema(value, kind) and record_io.checksum_matches(value, _bytes)
    except (ValueError, TypeError):
        valid = False
    if not valid:
        raise ResultError(kind + "_invalid")
    return value


def _regular(path, *, missing=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        if missing:
            return None
        raise
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path.is_symlink()
            or getattr(info, "st_file_attributes", 0) & 0x400):
        raise ResultError("unsafe_path")
    return info


def _read(path, limit=_MAX_RESULT_BYTES):
    return record_io.read_bytes(path, _regular, limit, ResultError("output_changed"),
                                overflow=ResultError("result_too_large"))


def _json(path):
    try:
        return _decode(_read(path))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ResultError("record_invalid") from error


def _atomic(path, value):
    """One self-contained commit, not a separate result/success receipt pair."""
    raw = _bytes(value) + b"\n"
    _require(len(raw) <= _MAX_RESULT_BYTES, "result_too_large")
    _regular(path, missing=True)
    record_io.publish(path, raw, lambda target: _regular(target, missing=True))
    _require(_read(path) == raw, "commit_unverified")


def _paths(data, folder, name=None, *, create=False):
    folder = audio.safe_folder(data, folder)
    result_dir = folder / ".results"
    if result_dir.exists() or result_dir.is_symlink():
        info = result_dir.lstat()
        if (not stat.S_ISDIR(info.st_mode) or result_dir.is_symlink()
                or getattr(info, "st_file_attributes", 0) & 0x400):
            raise ResultError("unsafe_path")
    elif create:
        result_dir.mkdir()
    _require(name is None or (isinstance(name, str) and _NAME.fullmatch(name)), "invalid_segment")
    tag, date = folder.name[len("audio_"):-11], folder.name[-10:]
    datetime.strptime(date, "%Y-%m-%d")
    _require(folder.name.startswith("audio_") and tag, "invalid_folder")
    return folder, result_dir, tag, date


def result_path(data, folder, name):
    return _paths(data, folder, name)[1] / (Path(name).stem + ".json")


def attempt_path(data, folder, name):
    return _paths(data, folder, name)[1] / (Path(name).stem + ".attempt.json")


def projection_paths(data, folder):
    folder, _, tag, date = _paths(data, folder)
    return Path(audio.data_scope(data)["path"]) / f"speech_{tag}_{date}.jsonl", folder / ".speech-projection.json", folder / ".speech-projection.pending.json"


def _finite(value, *, positive=False):
    return record_io.finite(value) and (value > 0 if positive else value >= 0)


def _make_rows(folder, name, closed, raw_rows):
    _, _, tag, _ = _paths(Path(folder).parent, folder, name)
    _require(isinstance(raw_rows, (list, tuple)), "rows_invalid")
    rows = []
    segment = Path(name).stem
    for row in raw_rows:
        _require(isinstance(row, dict) and isinstance(row.get("text"), str) and row["text"].strip(), "rows_invalid")
        start, end = row.get("start"), row.get("end")
        _require(_finite(start) and _finite(end) and end >= start, "rows_invalid")
        absolute = float(closed["start_ts"]) + start
        rows.append({"ts": round(absolute, 3), "time": datetime.fromtimestamp(absolute).strftime("%Y-%m-%d %H:%M:%S"),
                     "text": row["text"], "dur": round(end - start, 2), "tag": tag,
                     "seg": segment, "off": start})
    # Stable sort preserves legitimate repeated utterances and equal offsets.
    rows.sort(key=lambda row: row["off"])
    return rows


def _load_result(data, folder, name):
    path = result_path(data, folder, name)
    raw = _read(path)
    try:
        result = _check_record(_decode(raw), "transcript_result")
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ResultError("result_invalid") from error
    closed = audio.verify_closed(data, folder, name, require_source=False)
    _, _, tag, _ = _paths(data, folder, name)
    rows = result.get("rows")
    if (result.get("source") != closed or not _GENERATION.fullmatch(str(result.get("generation", "")))
            or not isinstance(result.get("model"), str) or not result["model"]
            or not _finite(result.get("audio_seconds"), positive=True)
            or not _finite(result.get("committed_at")) or not isinstance(rows, list)
            or result.get("outcome") != ("speech" if rows else "no_speech")):
        raise ResultError("result_invalid")
    segment, last_offset = path.stem, -1
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {"ts", "time", "text", "dur", "tag", "seg", "off"}
                or not _finite(row.get("off")) or not _finite(row.get("dur")) or not _finite(row.get("ts"))
                or not isinstance(row.get("text"), str) or not row["text"].strip()
                or row["tag"] != tag or row["seg"] != segment or row["off"] < last_offset):
            raise ResultError("result_invalid")
        absolute = float(closed["start_ts"]) + row["off"]
        _require(row["ts"] == round(absolute, 3), "result_invalid")
        try:
            expected = datetime.fromtimestamp(absolute).strftime("%Y-%m-%d %H:%M:%S")
        except OverflowError as error:
            raise ResultError("result_invalid") from error
        _require(row["time"] == expected, "result_invalid")
        last_offset = row["off"]
    _supersedes(result)
    return result, hashlib.sha256(raw).hexdigest()


def _attempt(data, folder, name):
    path = attempt_path(data, folder, name)
    try:
        value = _check_record(_json(path), "transcript_attempt")
    except FileNotFoundError:
        return None
    closed = audio.verify_closed(data, folder, name, require_source=False)
    if (value.get("scope") != audio.data_scope(data) or value.get("source_id") != closed["source_id"]
            or not _GENERATION.fullmatch(str(value.get("generation", "")))
            or value.get("state") not in {"pending", "failed"}):
        raise ResultError("attempt_invalid")
    _supersedes(value)
    return value


def _load_projection(data, folder, path):
    value = _check_record(_json(path), "speech_projection")
    speech, _, _ = projection_paths(data, folder)
    if (value.get("scope") != audio.data_scope(data) or value.get("speech") != speech.name
            or not isinstance(value.get("coverage"), dict) or type(value.get("rows")) is not int or value["rows"] < 0
            or type(value.get("size")) is not int or value["size"] < 0
            or not _DIGEST.fullmatch(str(value.get("sha256", "")))):
        raise ResultError("projection_invalid")
    for source_id, entry in value["coverage"].items():
        if (not _DIGEST.fullmatch(source_id) or not isinstance(entry, dict)
                or not _GENERATION.fullmatch(str(entry.get("generation", "")))
                or not _DIGEST.fullmatch(str(entry.get("result_sha256", "")))):
            raise ResultError("projection_invalid")
    return value


def _file_digest(path):
    before, digest = record_io.file_digest(path, _regular, ResultError("output_changed"), 65536)
    return before.st_size, digest


def _matches_text(speech, proof):
    return _file_digest(speech) == (proof["size"], proof["sha256"])


def _legacy_guard(data, folder):
    folder = audio.safe_folder(data, folder)
    # This implementation never writes the old size/mtime progress format.
    # Its presence cannot be silently reinterpreted as a new durable fact.
    for legacy in (folder / ".transcribed.json", folder / ".transcribed.json.rebuild.pending"):
        _require(not legacy.exists() and not legacy.is_symlink(), "legacy_conflict")


def _projection_owned(data, folder):
    _legacy_guard(data, folder)
    speech, receipt, pending = projection_paths(data, folder)
    proofs = []
    for path in (receipt, pending):
        try:
            proofs.append(_load_projection(data, folder, path))
        except FileNotFoundError:
            continue
    _require(_regular(speech, missing=True) is None or proofs, "legacy_conflict")
    # An unfinished first projection cannot claim arbitrary pre-existing bytes.
    if proofs and not receipt.exists() and speech.exists():
        _require(_matches_text(speech, proofs[0]), "legacy_conflict")
    # Retain both lookup tables. A flattened list costs a full scan per segment.
    return [proof["coverage"] for proof in proofs]


def _current_text_for_result(data, folder, name, result, digest):
    """Current accepted text only; never opens or grants existence of the source."""
    _legacy_guard(data, folder)
    attempt = _attempt(data, folder, name)
    _check_lineage(result, digest, attempt, _projection_owned(data, folder), require_current=True)
    speech, receipt, _ = projection_paths(data, folder)
    try:
        projection = _load_projection(data, folder, receipt)
        entry = projection["coverage"].get(result["source"]["source_id"])
        return (entry == {"generation": result["generation"], "result_sha256": digest}
                and _matches_text(speech, projection))
    except (ValueError, OSError):
        return False


def _current_text(data, folder, name):
    """Metadata-only guard for the cleanup caller holding the exact source handle.

    This returns no source-valid or deletion permission flag. The caller must
    independently verify its held source identity/content and cleanup operation.
    """
    result, digest = _load_result(data, folder, name)
    return result, digest, _current_text_for_result(data, folder, name, result, digest)


def empty_status(name, reason):
    return {"name": name, "result_committed": False, "current_result": False,
            "projection_ready": False, "cleanup_eligible": False, "reusable": False,
            "reason": reason, "generation": None, "source_id": None, "result_sha256": None,
            "audio_cleaned": False, "history_usable": False,
            "cleanup_state": "unconfirmed", "cleanup_reason": ""}


def validate_success(data, folder, name):
    """Read-only facts; eligibility never performs audio deletion."""
    status = empty_status(name, "result_missing")
    try:
        result, digest = _load_result(data, folder, name)
        status.update(result_committed=True, generation=result["generation"],
                      source_id=result["source"]["source_id"], result_sha256=digest)
        projection_ready = _current_text_for_result(data, folder, name, result, digest)
        status["current_result"] = True
        source_valid = True
        source_absent = False
        try:
            audio.verify_closed(data, folder, name)
        except (ValueError, OSError) as error:
            source_valid = False
            status["reason"] = getattr(error, "reason", "source_missing" if isinstance(error, FileNotFoundError) else "source_unconfirmed")
            # Only an absent leaf in the still-valid data/day namespace can be
            # explained by a cleanup intent. Links, access errors and replaced
            # namespaces remain unconfirmed, regardless of a cleanup record.
            checked_folder = audio.safe_folder(data, folder)
            try:
                (checked_folder / name).lstat()
            except FileNotFoundError:
                source_absent = True
        status["reusable"] = source_valid
        status["projection_ready"] = projection_ready
        from scripts import audio_cleanup as cleanup
        try:
            operation = cleanup.read_operation(data, folder, name, result["source"], result["generation"], digest)
            status["cleanup_state"] = operation["state"] if operation is not None else "none"
            if operation is not None:
                if source_absent:
                    status["audio_cleaned"] = True
                elif not source_valid or operation["state"] == "deleted":
                    status["cleanup_state"] = "conflict"
                    status["cleanup_reason"] = "cleanup_source_changed" if not source_valid else "cleanup_source_present"
        except (ValueError, OSError) as error:
            reason = getattr(error, "reason", "cleanup_invalid")
            status["cleanup_state"] = "conflict" if reason in {"cleanup_conflict", "cleanup_binding_conflict"} else "invalid"
            status["cleanup_reason"] = reason
        status["history_usable"] = (source_valid or status["audio_cleaned"]) and projection_ready
        status["cleanup_eligible"] = (source_valid and projection_ready
                                      and status["cleanup_state"] in {"none", "pending"})
        if source_valid:
            status["reason"] = "complete" if status["projection_ready"] else "projection_pending"
        elif status["audio_cleaned"]:
            status["reason"] = "audio_cleaned" if projection_ready else "projection_pending"
    except FileNotFoundError:
        pass
    except (ValueError, OSError) as error:
        status["reason"] = getattr(error, "reason", "result_invalid")
    return status


@_locked
def begin_attempt(data, folder, name):
    closed = audio.verify_closed(data, folder, name)
    proof = _projection_owned(data, folder)
    _paths(data, folder, name, create=True)
    predecessors = _predecessors(proof, closed["source_id"])
    path = result_path(data, folder, name)
    if path.exists():
        previous, digest = _load_result(data, folder, name)  # Never replace corrupt facts silently.
        predecessors.add((previous["generation"], digest))
    _attempt(data, folder, name)
    # Sorting only canonicalizes serialization; it never decides generation age.
    supersedes = [{"generation": generation, "result_sha256": digest}
                  for generation, digest in sorted(predecessors)]
    value = _seal({"schema": 1, "kind": "transcript_attempt", "scope": audio.data_scope(data),
                   "source_id": closed["source_id"], "generation": secrets.token_hex(16),
                   "state": "pending", "started_at": time.time(), "reason": "requested", "supersedes": supersedes})
    _supersedes(value)
    _atomic(attempt_path(data, folder, name), value)
    return value


@_locked
def fail_attempt(data, folder, name, generation, reason="transcription_failed"):
    value = _attempt(data, folder, name)
    _require(value is not None and value["generation"] == generation, "attempt_changed")
    try:
        result, _ = _load_result(data, folder, name)
    except (ValueError, OSError):
        result = None
    if result is not None and result["generation"] == generation:
        return  # A committed self-contained result outranks a late status error.
    failed = dict(record_io.payload(value), state="failed", reason=reason)
    _atomic(attempt_path(data, folder, name), _seal(failed))


@_locked
def commit_result(data, folder, name, closed, generation, raw_rows, audio_seconds, model_name):
    _require(audio.verify_closed(data, folder, name) == closed, "source_changed")
    attempt = _attempt(data, folder, name)
    if attempt is None or attempt["generation"] != generation or attempt["state"] != "pending":
        raise ResultError("attempt_changed")
    # The attempt stays pending after success. A duplicate completion must not rewrite that fact.
    path = result_path(data, folder, name)
    if path.exists() and _load_result(data, folder, name)[0]["generation"] == generation:
        raise ResultError("attempt_changed")
    _require(_finite(audio_seconds, positive=True) and isinstance(model_name, str) and model_name, "decode_unconfirmed")
    rows = _make_rows(folder, name, closed, raw_rows)
    value = _seal({"schema": 1, "kind": "transcript_result", "source": closed,
                   "generation": generation, "model": model_name, "committed_at": time.time(),
                   "audio_seconds": audio_seconds, "outcome": "speech" if rows else "no_speech", "rows": rows,
                   "supersedes": attempt.get("supersedes", [])})
    # The source is checked once more immediately before committing the fact.
    _require(audio.verify_closed(data, folder, name) == closed, "source_changed")
    _atomic(result_path(data, folder, name), value)
    result, _ = _load_result(data, folder, name)
    _require(result == value, "commit_unverified")
    _require(audio.verify_closed(data, folder, name) == closed, "source_changed")
    return result


@_locked
def prepare_segment(data, folder, name, force=False):
    """The scheduling thread holds writer(data) across preparation, inference and finish."""
    status = validate_success(data, folder, name)
    if not force and (status["reusable"] or (status["audio_cleaned"] and status["history_usable"] and status["current_result"])):
        return dict(status, state="reused", completed_now=False, inferred=False)
    try:
        closed = audio.verify_closed(data, folder, name)
    except (ValueError, OSError) as error:
        return dict(status, state="source_unconfirmed", completed_now=False, inferred=False,
                    reason=getattr(error, "reason", "source_unconfirmed"))
    if closed["size"] < 4096:
        return dict(status, state="too_small", completed_now=False, inferred=False, cleanup_eligible=False, reason="too_small")
    attempt = begin_attempt(data, folder, name)
    return {"state": "prepared", "closed": closed, "generation": attempt["generation"]}


@_locked
def finish_segment(data, folder, name, prepared, recognized, model_name):
    generation = prepared["generation"]
    try:
        if isinstance(recognized, Exception):
            raise recognized
        rows, audio_seconds = recognized
        commit_result(data, folder, name, prepared["closed"], generation, rows, audio_seconds, model_name)
    except Exception as error:
        with suppress(ValueError, OSError):  # The pending attempt still blocks any older success.
            fail_attempt(data, folder, name, generation)
        status = validate_success(data, folder, name)
        return dict(status, state="failed", completed_now=False, inferred=True,
                    reason=getattr(error, "reason", "transcription_failed"))
    return dict(validate_success(data, folder, name), state="completed", completed_now=True, inferred=True)


@_locked
def process_segment(data, folder, name, recognize, model_name, force=False):
    prepared = prepare_segment(data, folder, name, force=force)
    if prepared["state"] != "prepared":
        return prepared
    try:
        recognized = recognize(Path(folder) / name)
    except Exception as error:
        recognized = error
    return finish_segment(data, folder, name, prepared, recognized, model_name)


def _result_names(result_dir):
    return (path.stem + ".flv" for path in result_dir.glob("seg_*.json")
            if re.fullmatch(r"seg_[0-9]{4,}\.json", path.name))


@_locked
def rebuild_projection(data, folder):
    folder, result_dir, _, _ = _paths(data, folder)
    previous = _projection_owned(data, folder)
    speech, receipt, pending = projection_paths(data, folder)
    names = sorted(_result_names(result_dir), key=lambda name: int(name[4:-4]))
    if not names:
        return {"projection_ready": False, "reason": "result_missing", "rows": 0}
    fd, name = tempfile.mkstemp(prefix=speech.name + ".", suffix=".tmp", dir=speech.parent)
    temporary = Path(name)
    coverage, digest, size, row_count = {}, hashlib.sha256(), 0, 0
    try:
        with os.fdopen(fd, "wb") as stream:
            for segment in names:
                result, result_digest = _load_result(data, folder, segment)
                source_id = result["source"]["source_id"]
                coverage[source_id] = {"generation": result["generation"], "result_sha256": result_digest}
                attempt = _attempt(data, folder, segment)
                _check_lineage(result, result_digest, attempt, previous, require_current=False)
                for row in result["rows"]:
                    raw = _bytes(row) + b"\n"
                    _require(stream.write(raw) == len(raw), "projection_unverified")
                    digest.update(raw)
                    size += len(raw)
                    row_count += 1
            stream.flush()
            os.fsync(stream.fileno())
        if any(not required.keys() <= coverage.keys() for required in previous):
            # A missing/corrupt fact cannot turn recovery into text deletion.
            raise ResultError("result_missing")
        value = _seal({"schema": 1, "kind": "speech_projection", "scope": audio.data_scope(data),
                       "speech": speech.name, "coverage": coverage, "size": size,
                       "sha256": digest.hexdigest(), "rows": row_count})
        # A crash after the first text replacement may leave only its pending proof.
        # Preserve that proof before a new intent can strand the existing text.
        if previous and _regular(receipt, missing=True) is None and _regular(speech, missing=True):
            prior = _load_projection(data, folder, pending)
            _require(previous == [prior["coverage"]] and _matches_text(speech, prior), "legacy_conflict")
            if prior != value:
                _atomic(receipt, prior)
        # This is projection provenance for recovery, never a segment success.
        _atomic(pending, value)
        _regular(speech, missing=True)
        os.replace(temporary, speech)
        _atomic(receipt, value)
        _require(_matches_text(speech, value), "projection_unverified")
        with suppress(OSError):  # A verified receipt/current output already supersedes intent.
            pending.unlink()
        return {"projection_ready": True, "reason": "complete", "rows": row_count}
    finally:
        temporary.unlink(missing_ok=True)


def directory_status(data, folder):
    """Discover facts without obtaining a writer or loading a model."""
    folder, result_dir, _, _ = _paths(data, folder)
    discovered = {item["name"]: item for item in audio.discover(data, folder)}
    for name in _result_names(result_dir):
        discovered.setdefault(name, {"name": name, "state": "source_unconfirmed", "reason": "source_missing"})
    statuses = []
    def order(item):
        match = _NAME.fullmatch(item)
        return (int(match[1]) if match else float("inf")), item

    for name in sorted(discovered, key=order):
        status = validate_success(data, folder, name)
        if status["current_result"]:
            state = "completed" if status["projection_ready"] else "projection_pending"
        elif status["result_committed"]:
            state = status["reason"]
        else:
            state = discovered[name]["state"]
        statuses.append(dict(discovered[name], **status, state=state))
    return statuses


discover = directory_status
