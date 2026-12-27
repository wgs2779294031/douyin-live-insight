"""Bounded ASR status fields. Only the worker scans or samples disk space."""
from __future__ import annotations

import copy
from datetime import datetime
from pathlib import Path
import re
import shutil
import stat
import time

from scripts import audio_segments as audio
from scripts.record_io import finite
from scripts.audio_segments import DAY_FOLDER as _DAY, SEGMENT_FILE as _SEGMENT

LOW_SPACE_BYTES = 1024 ** 3
DISK_INTERVAL = 30.0
MAX_BYTES = 2 ** 53 - 1
MAX_COUNT = 10 ** 9
STORAGE_COUNTS = ("audio_files", "transcription_pending", "cleanup_pending", "cleanup_failed", "cleanup_blocked")
COUNTS = ("audio_bytes", *STORAGE_COUNTS)
STATUS_COUNTS = ("pending", "projection_pending", "retryable", "blocked", "complete")
CLEANUP_STATES = ("deleted", "pending", "kept", "busy")
CLEANUP_REASONS = frozenset({
    "busy", "audio_deleted", "cleanup_platform_unsupported", "cleanup_record_invalid", "cleanup_binding_conflict",
    "cleanup_handle_unconfirmed", "cleanup_accept_unconfirmed", "cleanup_commit_unconfirmed", "cleanup_cancel_unconfirmed",
    "cleanup_delete_unconfirmed", "cleanup_delete_failed", "cleanup_unconfirmed", "cleanup_retry_exhausted", "cleanup_capacity",
})
_REASONS = CLEANUP_REASONS | {"cleanup_retry_state_unavailable", "source_changed", "source_missing", "source_unconfirmed",
    "projection_pending", "projection_invalid", "attempt_missing", "attempt_invalid", "attempt_failed", "result_invalid",
    "result_generation_missing", "legacy_conflict", "linked_path", "invalid_file", "invalid_folder", "invalid_segment_name",
    "outside_data", "admission_unavailable"}


def cleanup_fields(value, reasons):
    raw = value if isinstance(value, dict) else {}
    state, reason = raw.get("state"), raw.get("reason")
    return {"state": state if isinstance(state, str) and state in CLEANUP_STATES else "pending",
            "reason": reason if isinstance(reason, str) and reason in reasons else "cleanup_unconfirmed"}


def _integer(value, maximum):
    return type(value) is int and 0 <= value <= maximum


def unsigned(value, maximum=MAX_BYTES):
    return value if _integer(value, maximum) else None


def disk_sizes(free, total):
    if _integer(free, MAX_BYTES) and _integer(total, MAX_BYTES) and total and free <= total:
        return free, total
    return None, None


def _scan_fields(scan, missing_checked=None):
    checked = unsigned(scan.get("checked"), MAX_COUNT)
    return {"partial": scan.get("partial") is not False, "limited": scan.get("limited") is True,
            "checked": checked if checked is not None else missing_checked}


def recent_window(counts, scan, last_complete_at, *, missing_checked=None):
    """The manager defaults an unknown sample count to zero. The bridge preserves null."""
    fields = _scan_fields(scan, missing_checked)
    fields.update(last_complete_at=last_complete_at, counts_scope="recent_window", sample_limit=256)
    return {"counts": {key: unsigned(counts.get(key), MAX_COUNT) for key in STATUS_COUNTS}, "scan": fields}


def storage_view(raw, scan, disk, stamp):
    """Allowlisted measurements only. Each reader verifies freshness and low space separately."""
    counts = {"audio_bytes": unsigned(raw.get("audio_bytes")),
              **{key: unsigned(raw.get(key), MAX_COUNT) for key in STORAGE_COUNTS}}
    fields = _scan_fields(scan)
    if None in counts.values():
        fields["partial"] = True
    for key in ("started_at", "updated_at", "last_complete_at"):
        fields[key] = stamp(scan.get(key))
    fields.update(approximate=True, counts_scope="scan_round")
    free, total = disk_sizes(disk.get("free_bytes"), disk.get("total_bytes"))
    return {"schema": 1, "verified": False, "stale": True, "snapshot_at": stamp(raw.get("snapshot_at")),
            **counts, "scan": fields,
            "disk": {"free_bytes": free, "total_bytes": total, "threshold_bytes": LOW_SPACE_BYTES,
                     "low_space": None, "sampled_at": stamp(disk.get("sampled_at"))}}


def segment_label(value, *, truncate=False):
    """Local status truncates long segment labels. The read-only bridge omits them."""
    tag, day, name = value.get("tag"), value.get("date"), value.get("segment")
    if not isinstance(tag, str) or len(tag) > 40 or any(c in '/\\:*?"<>|' or ord(c) < 32 for c in tag):
        tag = ""
    if not isinstance(day, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        day = ""
    if not isinstance(name, str) or not re.fullmatch(r"seg_[0-9]{4,}(?:\.flv)?", name) or (len(name) > 64 and not truncate):
        name = ""
    return {"tag": tag, "date": day, "segment": name[:64]}


def _stamp(value):
    return value if finite(value) and value > 0 else None


class StorageSummary:
    """Constant-memory, non-atomic aggregates from one bounded traversal.

    The engine reports each candidate's final observation exactly once. No
    paths, transcript content, success authority or cleanup budget are stored.
    """
    def __init__(self, data, *, scope=None, monotonic=time.monotonic, wall_time=time.time, disk_usage=None):
        self.data = Path(data).absolute()
        self.scope = audio.data_scope(self.data) if scope is None else copy.deepcopy(scope)
        self.now, self.wall = monotonic, wall_time
        self.disk_usage = disk_usage or shutil.disk_usage
        self._next_disk = 0.0
        self._counts = dict.fromkeys(COUNTS, None)
        self._scan = {"partial": True, "limited": False, "checked": 0, "started_at": None,
                      "updated_at": None, "last_complete_at": None, "approximate": True, "counts_scope": "scan_round"}
        self._disk = self._disk_status()
        self._last_cleanup = None

    def _scope_current(self):
        try:
            return audio.data_scope(self.data) == self.scope
        except (ValueError, OSError):
            return False

    def _limited(self):
        self._scan.update(partial=True, limited=True)

    def begin_scan(self):
        self._counts = dict.fromkeys(COUNTS, 0)
        self._scan.update(partial=True, limited=False, checked=0,
                          started_at=_stamp(self.wall()), updated_at=_stamp(self.wall()))
        if not self._scope_current():
            self._limited()

    def _source(self, folder, name):
        """Cheap canonical-leaf metadata only; never open/hash source bytes."""
        try:
            if not self._scope_current():
                raise ValueError("scope changed")
            folder = audio.safe_folder(self.data, folder)
            match, segment = _DAY.fullmatch(folder.name), _SEGMENT.fullmatch(name)
            if not match or not segment or name != "seg_%04d.flv" % audio._number(name):
                raise ValueError("noncanonical source")
            datetime.strptime(match[2], "%Y-%m-%d")
            source = folder / name
            audio._no_links(source)
            try:
                info = source.lstat()
            except FileNotFoundError:
                if not self._scope_current():
                    raise ValueError("scope changed")
                return False, 0
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or getattr(info, "st_file_attributes", 0) & 0x400
                    or not _integer(info.st_size, MAX_BYTES) or not self._scope_current()):
                raise ValueError("unconfirmed source")
            return True, info.st_size
        except (ValueError, OSError):
            return None, 0

    def _add(self, name, amount=1):
        previous = self._counts[name]
        maximum = MAX_BYTES if name == "audio_bytes" else MAX_COUNT
        self._counts[name] = unsigned(previous + amount, maximum) if previous is not None else None
        if self._counts[name] is None:
            self._limited()

    @staticmethod
    def _pending(present, status, attempts, exhausted):
        """Exactly one outstanding category, independent of the total audio counters."""
        if status.get("current_result") is not True or status.get("projection_ready") is not True:
            return "transcription_pending" if present is not False else None
        cleaned = present is False and status.get("audio_cleaned") is True and status.get("history_usable") is True
        if cleaned and status.get("cleanup_state") == "deleted":
            return None
        if status.get("cleanup_schedule_reason") in ("cleanup_capacity", "cleanup_retry_state_unavailable"):
            return "cleanup_blocked"
        if (present is True and status.get("cleanup_eligible") is True
                or cleaned and status.get("cleanup_state") == "pending"):
            return "cleanup_failed" if unsigned(attempts, MAX_COUNT) or exhausted is True else "cleanup_pending"
        return "cleanup_blocked"

    def observe(self, folder, name, status, *, cleanup_attempts=0, cleanup_exhausted=False):
        if self._counts["audio_bytes"] is None and self._scan["started_at"] is None:
            self.begin_scan()
        present, size = self._source(folder, name)
        if present is None or self._scan["checked"] >= MAX_COUNT:
            self._limited()
        self._scan["checked"] = min(MAX_COUNT, self._scan["checked"] + 1)
        if present:
            self._add("audio_bytes", size)
            self._add("audio_files")
        facts = status if isinstance(status, dict) else {}
        if pending := self._pending(present, facts, cleanup_attempts, cleanup_exhausted):
            self._add(pending)
        self._scan["updated_at"] = _stamp(self.wall())

    def finish_scan(self, complete=True, limited=False):
        self._scan["limited"] = self._scan["limited"] or limited is True
        self._scan["partial"] = complete is not True or self._scan["limited"]
        self._scan["updated_at"] = _stamp(self.wall())
        if not self._scan["partial"]:
            self._scan["last_complete_at"] = self._scan["updated_at"]

    def record_cleanup(self, folder, name, outcome):
        match = _DAY.fullmatch(Path(folder).name)
        tag, day = (match[1], match[2]) if match else ("", "")
        label = segment_label({"tag": tag, "date": day, "segment": name if isinstance(name, str) and _SEGMENT.fullmatch(name) else ""})
        self._last_cleanup = {"at": _stamp(self.wall()), **label, **cleanup_fields(outcome, _REASONS)}

    def _disk_status(self, free=None, total=None):
        return {"free_bytes": free, "total_bytes": total, "low_space": None if free is None else free < LOW_SPACE_BYTES,
                "threshold_bytes": LOW_SPACE_BYTES, "sampled_at": None if free is None else _stamp(self.wall()),
                "error": "disk_unconfirmed" if free is None else ""}

    def poll_disk(self):
        """Only the admitted worker calls this; never called by snapshot()."""
        if self.now() < self._next_disk:
            return
        self._next_disk = self.now() + DISK_INTERVAL
        try:
            if not self._scope_current():
                raise ValueError("scope changed")
            usage = self.disk_usage(self.data)
            free, total = disk_sizes(usage.free, usage.total)
            if free is None or not self._scope_current():
                raise ValueError("invalid usage")
            self._disk = self._disk_status(free, total)
        except (OSError, ValueError, AttributeError, TypeError):
            self._disk = self._disk_status()

    def snapshot(self):
        return copy.deepcopy(dict(self._counts, schema=1, snapshot_at=self._scan["updated_at"],
                                  scan=self._scan, disk=self._disk, last_cleanup=self._last_cleanup))
