"""Narrow, authenticated in-app roster operations. No browser or platform lookup."""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from contextlib import contextmanager, nullcontext
from pathlib import Path
import re
import time

import anchor_manager
import anchor_roster
from anchor_roster import label_key as _label
from file_lock import file_lock
from llm_client import GATE_FILENAME, pause_generation
from scripts.local_context import role_receipt_path, validate_role_tag
from scripts.record_io import decode, observed_by, valid_hex
from scripts.watch_records import classify_env_failure, committed_rows, is_confirmed_offline

_KINDS = ("watch", "record")
_MAX_DOCUMENT = 1024 * 1024
_FIELDS = {"list": {"action", "offset", "limit"}, "add": {"action", "profile", "tag", "name"},
           "set": {"action", "tag", "anchor_id", "mode"}}
_STATES = {"running", "starting", "stopping", "draining", "stopped", "not_owned", "failed",
           "identity_unknown", "identity_unverified", "disabled", "disabled_by_user",
           "role_intent_unavailable", "dependency_missing", "restart_limited"}
_ERRORS = (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError)


def _reply(status, code, **data):
    return status, {"ok": 200 <= status < 300, "code": code, "data": data}


def _uid(entry):
    return anchor_roster.parse_anchor_uid(entry["sec_uid"])


def anchor_id(entry):
    return hashlib.sha256((entry["tag"] + "\0" + _uid(entry)).encode()).hexdigest()[:24]


def _document(path):
    if path.is_symlink() or path.stat().st_nlink != 1:
        raise ValueError
    with path.open("rb") as handle:
        raw = handle.read(_MAX_DOCUMENT + 1)
    if len(raw) > _MAX_DOCUMENT:
        raise ValueError
    doc = decode(raw, ValueError())
    if not isinstance(doc, dict):
        raise ValueError
    return doc


def llm_block_reason(context, entries, *, adding=False):
    """Check potential grants, even when the global switch is currently off.

    Source-bound automatic analysis needs explicit tags_on at runtime. The
    collector uses the sanitized filename label, which can differ from the UI.
    Never edit a grant, start under a stale grant, or assume an unreadable gate
    is empty. Callers supply the roles they would actually enable.
    """
    try:
        labels = set()
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("tag"), str):
                return "llm_state_unavailable"
            if entry.get("llm"):
                return "llm_permission_present"
            label = _label(entry["tag"])
            if not label:  # The runtime would derive an unknown label from a live room.
                return "llm_state_unavailable"
            labels.add(label)
        if not labels:
            return ""
        path = Path(context["data"]) / GATE_FILENAME
        with file_lock(path):
            try:
                gate = _document(path)
            except FileNotFoundError:
                return ""
        granted = gate.get("tags_on", [])
        disabled = gate.get("tags_off", [])
        if (not all(isinstance(group, list) and all(isinstance(tag, str) for tag in group)
                    for group in (granted, disabled))
                or type(gate.get("enabled", False)) is not bool
                or any(pause_generation(gate, field) is None for field in
                       ("pause_generation", "tag_pause_generation", "purpose_pause_generation"))):
            return "llm_state_unavailable"
        if labels.intersection(map(_label, granted)):
            return "llm_permission_present"
        if adding and labels.intersection(map(_label, disabled + list(gate.get("tag_pause_generation", {})))):
            return "tag_history_conflict"
        return ""
    except _ERRORS:
        return "llm_state_unavailable"


def _ambiguous_tags(rows):
    labels = Counter(_label(row["tag"]) for row in rows)
    accounts = Counter(_uid(row) for row in rows)
    return {r["tag"] for r in rows if labels[_label(r["tag"])] > 1 or accounts[_uid(r)] > 1}


def start_block_reason(context, roster, suppressed):
    """Apply the same identity and cost checks to automatically restored roles."""
    rows = roster["anchors"]
    ambiguous = _ambiguous_tags(rows)
    watching = []
    for row in rows:
        wanted = {kind for kind in _KINDS if row["enabled"] and row[kind]
                  and kind + ":" + row["tag"] not in suppressed}
        if not wanted:
            continue
        if row["tag"] in ambiguous:
            return "anchor_ambiguous"
        if "watch" in wanted:
            watching.append(row)
    return llm_block_reason(context, watching)


def _has_history(data, tag):
    # Do not read recordings, logs or profiles. Check only known file names
    # plus the role key inside hash-named local supervisor receipts.
    label = _label(tag)
    dated = re.compile(r"(?:audio|speech|portrait|session|backfill|(?:danmu|stats|events)_douyin)_(.+)_\d{4}-\d{2}-\d{2}(?:\..*)?")
    plain = re.compile(r"(?:watch|watchdog|stream|transcribe|llm_worker|room_meta_douyin)_(.+?)\..+")
    legacy = re.compile(r"(?:watch|watchdog|stream|transcribe|llm_worker|room_meta_douyin)_(.+?)"
                        r"\.(?:(?:state|config|stop|progress)\.)?(?:log|pid|jsonl?)(?:\..*)?")
    for path in data.iterdir():
        name = path.name.casefold()
        match = dated.fullmatch(name) or legacy.fullmatch(name) or plain.fullmatch(name)
        if match and _label(match[1]) == label:
            return True
    cap = data / "_cap"
    if cap.is_symlink():
        raise ValueError
    try:
        for path in cap.iterdir():
            name = path.name.casefold()
            if name.startswith("cap_") and name.endswith(".json") and _label(name[4:-5]) == label:
                return True
    except FileNotFoundError:
        pass
    for kind in _KINDS:
        receipt = role_receipt_path({"data": data}, kind, tag)
        if receipt.exists() or (receipt.parent.parent / "stops" / receipt.name).exists():
            return True
    roles = data / ".local_app" / "roles"
    if roles.parent.is_symlink() or roles.is_symlink():
        raise ValueError
    if roles.is_dir():
        for path in roles.iterdir():
            if path.suffix != ".json" or not valid_hex(path.stem, 64):
                continue
            # The file name alone distinguishes case and legacy aliases.
            role = _document(path).get("role")
            if not isinstance(role, str):
                continue
            kind, _, owner = role.partition(":")
            if (kind in _KINDS and owner and _label(owner) == label
                    and path.name == role_receipt_path({"data": data}, kind, owner).name):
                return True
    return False


@contextmanager
def registration_guard(data, tag, manager):
    """Both add routes hold the roster lock. Check old grants, then lock roles through save."""
    data = Path(data)
    # Only inspect previous grants here. A new explicit board choice is saved separately.
    reason = llm_block_reason({"data": data}, [{"tag": tag}], adding=True)
    if not reason:
        try:
            if _has_history(data, tag):
                reason = "tag_history_conflict"
        except _ERRORS:
            reason = "roster_unavailable"
    if reason:
        yield reason
        return
    with manager.lock if manager is not None else nullcontext():
        if manager is not None:
            if manager.stopping:
                reason = "application_stopping"
            elif manager.intent_error:
                reason = "role_intent_unavailable"
            elif any(_label(key.partition(":")[2]) == _label(tag)
                     for group in (manager.suppressed, manager.roles, manager.launch_failures)
                     for key in group):
                reason = "tag_history_conflict"
        yield reason


def _valid_name(value):
    return (isinstance(value, str) and value.strip() and value.isprintable()
            and anchor_roster.SEC_UID_PREFIX not in value and not any(c in value for c in "/\\"))


def _state(status):
    value = status.get("state")
    return value if value in _STATES else "unknown"


def _observe(data, item, workers):
    """Use a bounded committed probe and this worker's flushed audio receipt."""
    item.update(is_live=None, watch_age_sec=None, probe_state="unknown", record_state="unknown",
                record_age_sec=None, last_confirmed_probe_at=None, last_audio_at=None)
    tag, now = item["tag"], time.time()
    path = data / f"watch_{tag}.jsonl"
    try:
        if item["identity_conflict"] or not item["roles"]["watch"]["running"] or path.is_symlink():
            return
        history = committed_rows(path, 16384, barriers=True)
        row = next(history, None)
        stamp = row and row.get("ts")
        if not observed_by(stamp, now) or stamp < workers["watch"]["created"]:
            return
        item["watch_age_sec"] = int(now - stamp)
        # Only search this worker's bounded, contiguous history. An older
        # success explains a gap but never replaces a later failed probe.
        candidate, ceiling = row, stamp
        while candidate:
            ts = candidate.get("ts")
            if not observed_by(ts, ceiling) or ts < workers["watch"]["created"]:
                break
            if not classify_env_failure(candidate) and (is_confirmed_offline(candidate)
                    or (candidate.get("is_live") is True and candidate.get("web_rid"))):
                item["last_confirmed_probe_at"] = ts
                break
            candidate, ceiling = next(history, None), ts
        if now - stamp > anchor_manager.WATCH_STALE_SEC:
            item["probe_state"] = "stale"
            return
        issue = classify_env_failure(row)
        if issue:
            # One observation is a hint only, never proof that login expired.
            item["probe_state"] = "auth_hint" if issue == "auth" else "channel_hint"
            return
        if is_confirmed_offline(row):
            # One probe doesn't prove that the recorder has finished draining.
            item.update(is_live=False, probe_state="offline")
            return
        if row.get("is_live") is not True or not row.get("web_rid"):
            return
        item.update(is_live=True, probe_state="live")
        if (not item["roles"]["record"]["running"] or not anchor_manager._session_id(row)
                or data != Path(anchor_manager.DATA)
                or (data / f"stream_{tag}.progress.json").is_symlink()):
            return
        progress = anchor_manager._record_audio_progress(tag, workers["record"], row, now)
        last = progress and progress.get("last_audio")
        if (observed_by(last, now) and not progress["invalid_audio"]
                and abs(progress["created"] - workers["record"]["created"]) <= .001
                and now - last <= anchor_manager.RECORD_STALE_SEC):
            item.update(record_state="recent_audio", record_age_sec=int(now - last), last_audio_at=last)
    except _ERRORS:
        pass  # Missing, malformed or stale evidence never implies a successful recording.


class AgentRoster:
    def __init__(self, context, manager):
        self.context, self.manager = context, manager
        self.path, self.data = Path(context["roster"]), Path(context["data"])

    def _load(self, *, writing):
        # Reject duplicate JSON keys and malformed entries before the legacy
        # loader can normalize/coerce them. Never seed a missing customer file.
        raw = _document(self.path)
        if not isinstance(raw.get("anchors"), list) or any(
                not isinstance(row, dict) or not isinstance(row.get("tag"), str)
                or not isinstance(row.get("sec_uid"), str) for row in raw["anchors"]):
            raise ValueError
        roster = anchor_roster.load(self.path)
        if writing and (raw.keys() - roster.keys() or roster["version"] != 1):
            raise ValueError  # A newer format must not be downgraded by the legacy saver.
        for source, entry in zip(raw["anchors"], roster["anchors"], strict=True):
            tag = validate_role_tag(entry["tag"])
            if (anchor_roster.validate(dict(entry, sec_uid=_uid(entry))) or not _valid_name(tag)
                    or source["tag"] != tag or not isinstance(source.get("name", ""), str)):
                raise ValueError
            if writing and (source.keys() - entry.keys() or any(
                    field in source and not isinstance(source[field], str) for field in ("name", "note", "added_at"))):
                raise ValueError
        return roster

    def _save(self, roster):
        # The shared saver writes a pretty-printed document and a recovery copy.
        # Never follow a redirected backup or grow past the reader's own limit.
        backup = self.path.with_name(self.path.name + ".bak")
        if backup.is_symlink() or (backup.exists() and backup.stat().st_nlink != 1):
            raise ValueError
        snapshot = dict(roster, updated_at="2000-01-01T00:00:00")
        if len(json.dumps(snapshot, ensure_ascii=False, indent=2).encode()) + 1 > _MAX_DOCUMENT:
            raise ValueError
        anchor_roster.save(roster, self.path)

    def post(self, body: dict) -> tuple[int, dict]:
        action = body.get("action") if isinstance(body, dict) else None
        if not isinstance(action, str) or action not in _FIELDS or body.keys() - _FIELDS[action]:
            return _reply(400, "invalid_request")
        try:
            with anchor_roster.transaction(self.path):
                roster = self._load(writing=action != "list")
                if action == "add":
                    return self._add(roster, body)
                if action == "set":
                    return self._set(roster, body)
                offset, limit = body.get("offset", 0), body.get("limit", 20)
                if type(offset) is not int or type(limit) is not int or offset < 0 or not 1 <= limit <= 40:
                    return _reply(400, "invalid_request")
                total = len(roster["anchors"])
                page = roster["anchors"][offset:offset + limit]
                ambiguous = _ambiguous_tags(roster["anchors"])
                with self.manager.lock:
                    observations = []
                    for entry in page:
                        workers = {}
                        item = self._item(entry, workers)
                        item["identity_conflict"] = (entry["tag"] in ambiguous or any(
                            r["state"] == "identity_unverified" for r in item["roles"].values()))
                        observations.append((item, workers))
                    intent_error = self.manager.intent_error
            # Probe and progress reads must not delay a cooperative stop.
            for item, workers in observations:
                _observe(self.data, item, workers)
            return _reply(200, "anchors_listed", items=[item for item, _ in observations],
                          total=total, offset=offset, limit=limit, intent_error=intent_error,
                          next_offset=offset + limit if offset + limit < total else None)
        except _ERRORS:
            return _reply(503, "roster_unavailable")

    def _other_identity(self, key, entry):
        role = self.manager.roles.get(key)
        return (role and role.get("state") != "stopped" and "sec_uid" in role
                and anchor_roster.stored_uid(role) != _uid(entry))

    def _item(self, entry, workers=None):
        tag = entry["tag"]
        item = {field: entry[field] for field in ("tag", "enabled", "llm", *_KINDS)}
        item.update(anchor_id=anchor_id(entry), name=entry["name"][:48] if _valid_name(entry["name"]) else tag,
                    mode="_".join(kind for kind in _KINDS if entry[kind]) if entry["enabled"] else "paused",
                    roles={})
        for kind in _KINDS:
            key = f"{kind}:{tag}"
            status = self.manager.instance_status(kind, tag)
            state, running = _state(status), status["running"]
            if self._other_identity(key, entry):
                state, running = "identity_unverified", False
            if key in self.manager.launch_failures:
                state = "restart_limited" if self.manager.launch_failures[key]["failures"] >= 3 else "failed"
            if state == "running" and not running:
                state = "identity_unknown"
            item["roles"][kind] = {"state": state, "running": running, "suppressed": key in self.manager.suppressed}
            if running and workers is not None:
                workers[kind] = dict(self.manager.roles[key]["worker"])
        return item

    def _add(self, roster, body):
        profile = body.get("profile")
        if not isinstance(profile, str) or len(profile) > 4096:
            return _reply(400, "invalid_profile")
        try:
            uid = anchor_roster.parse_anchor_uid(profile)
        except ValueError:
            return _reply(400, "invalid_profile")
        tag = body.get("tag", "anchor_" + hashlib.sha256(uid.encode()).hexdigest()[:16])
        if not anchor_roster.valid_new_tag(tag):
            return _reply(400, "invalid_tag")
        name = body.get("name", tag)
        if not _valid_name(name) or len(name) > 48:
            return _reply(400, "invalid_name")
        try:
            entry, created = anchor_roster.register(roster, dict(
                tag=tag, name=name, sec_uid=uid, enabled=False, watch=True, record=False, llm=False))
        except anchor_roster.IdentityConflict as exc:
            return _reply(409, exc.code)
        if not created:
            with self.manager.lock:
                return _reply(200, "anchor_exists", anchor=self._item(entry))
        with registration_guard(self.data, tag, self.manager) as reason:
            if reason:
                return _reply(503 if reason.endswith(("_unavailable", "_stopping")) else 409, reason)
            self._save(roster)
            return _reply(200, "anchor_added", anchor=self._item(entry))

    def _set(self, roster, body):
        tag, target, mode = body.get("tag"), body.get("anchor_id"), body.get("mode")
        if (not isinstance(tag, str) or not valid_hex(target, 24)
                or mode not in ("paused", "watch", "watch_record")):
            return _reply(400, "invalid_request")
        entry = anchor_roster.find(roster, tag)
        if not entry:
            return _reply(404, "anchor_not_found")
        if anchor_id(entry) != target:
            return _reply(409, "anchor_changed")
        enabled = mode != "paused"
        reason = ""
        if enabled:
            if any(other is not entry and (_label(other["tag"]) == _label(tag)
                    or _uid(other) == _uid(entry)) for other in roster["anchors"]):
                return _reply(409, "anchor_ambiguous")
            reason = llm_block_reason(self.context, [entry])
        with self.manager.lock:
            if self.manager.stopping:
                return _reply(503, "application_stopping")
            if enabled and self.manager.intent_error:
                return _reply(503, "role_intent_unavailable")
            if enabled and any(self._other_identity(kind + ":" + tag, entry) for kind in _KINDS):
                return _reply(409, "anchor_changed")
            # Stopping just the recorder must not restart a watcher or restore
            # its paid permissions. Only retain a verified, already active watch.
            watch_key = "watch:" + tag
            keep_watch = (mode == "watch" and entry["enabled"] and entry["watch"]
                          and watch_key not in self.manager.suppressed
                          and anchor_roster.stored_uid(self.manager.roles.get(watch_key, {})) == _uid(entry)
                          and self.manager.instance_status("watch", tag)["running"])
            if reason and not keep_watch:
                return _reply(409, reason)
            settings = {"enabled": enabled}
            if enabled:
                settings.update(watch=True, record=mode == "watch_record")
            if any(entry[key] != value for key, value in settings.items()):
                entry.update(settings)
                self._save(roster)
            results = {}
            failed = pending = False
            for kind in _KINDS:
                if kind == "watch" and keep_watch:
                    results[kind] = "running"
                    continue
                start = enabled and entry[kind]
                try:
                    result = (self.manager.start_role(kind, dict(entry, sec_uid=_uid(entry))) if start else
                              self.manager.stop_role(kind, tag))
                    state = _state(result)
                    if (not start and state == "stopping") or (start and state == "starting" and result["ok"]):
                        pending = True
                    elif not result["ok"] or state not in (("running",) if start else ("stopped", "not_owned")):
                        failed = True
                except _ERRORS:
                    state, failed = "unknown", True
                results[kind] = state
            item = self._item(entry)
            if failed or any(results[kind] == "running" and not item["roles"][kind]["running"]
                             for kind in _KINDS):
                return _reply(409, "role_change_incomplete", anchor=item, results=results)
            return _reply(202 if pending else 200, "mode_pending" if pending else "mode_set",
                          anchor=item, results=results)
