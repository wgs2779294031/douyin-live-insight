"""Durable, single-resource leases for the existing portrait backfill command.

No scheduler: reading a record never starts work. Unknown runs are reused until
an explicit new force request is accepted. Locks cover only local state I/O.
"""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy as _clone
from datetime import date as Date
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time
import unicodedata
import uuid

from file_lock import atomic_bytes, file_lock
from llm_client import (PROVIDER_REQUIRED, _token_count, application_control, canonical_llm_source,
                        customer_block_reason, provider_settings, valid_epoch as _valid_epoch)
from scripts.process_info import process_identity, process_parent_pid, windows_identity
from scripts.record_io import finite, identity_valid

SCHEMA = 1
_UNCHANGED = object()
_MAX_MANIFEST_BYTES = 8 * 1024 * 1024
LAUNCH_ENV = "DOUYIN_BACKFILL_LAUNCH_TOKEN"
DEFAULT_PARAMETERS = {"every": 120, "min_danmaku": 1, "max_calls": 40}
ACTIVE = {"starting", "running"}
TERMINAL = {"succeeded", "partial", "failed", "blocked", "interrupted", "unknown"}
_TASK = re.compile(r"^bf_([0-9a-f]{64})_([0-9a-f]{32})$")
_REQUEST = re.compile(r"^[A-Za-z0-9_-]{8,128}$")


class TaskError(RuntimeError):
    def __init__(self, code="task_state_unavailable", message="任务状态不可确认，已阻止继续执行。"):
        self.code = code
        super().__init__(message)


class StateWriteError(TaskError):
    pass


class TaskNotFound(TaskError):
    def __init__(self):
        super().__init__("task_not_found", "没有找到对应任务。")


def _same_identity(left, right):
    return (isinstance(left, dict) and isinstance(right, dict)
            and left.get("state") == right.get("state") == "alive"
            and left.get("pid") == right.get("pid")
            and type(left.get("created")) in (int, float)
            and type(right.get("created")) in (int, float)
            and left["created"] == right["created"])


def _valid_identity(value):
    return value is None or identity_valid(value)


def valid_day(value):
    try:
        return isinstance(value, str) and Date.fromisoformat(value).isoformat() == value
    except (TypeError, ValueError):
        return False


def read_manifest(path, *, usage=False):
    """Share only the envelope. A usage read cannot reconcile or update a lease."""
    if path.is_symlink() or path.stat().st_size > _MAX_MANIFEST_BYTES:
        raise ValueError
    with path.open("rb") as stream:
        raw = stream.read(_MAX_MANIFEST_BYTES + 1)
    if len(raw) > _MAX_MANIFEST_BYTES:
        raise ValueError
    value = json.loads(raw.decode("utf-8-sig") if usage else raw)
    runs = value["runs"]
    if not isinstance(runs, list) or any(not isinstance(row, dict)
                                         or not isinstance(row.get("task_id"), str) for row in runs):
        raise ValueError
    return value


def _parameters(value):
    if value is None:
        value = {}
    limits = {"every": (1, 86400), "min_danmaku": (0, 100000), "max_calls": (1, 10000)}
    if isinstance(value, dict) and value.keys() <= limits.keys():
        result = dict(DEFAULT_PARAMETERS, **value)
        if all(type(result[k]) is int and low <= result[k] <= high for k, (low, high) in limits.items()):
            return result
    raise TaskError("invalid_parameters", "画像参数无效。")


class TaskStore:
    def __init__(self, config_path, data_dir, *, python_exe=None, spawn=None,
                 identity_reader=None, parent_reader=None, now=None):
        self.config_path = canonical_llm_source(str(config_path))
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.directory = self.data_dir / "backfill_tasks"
        self.python_exe = str(python_exe or sys.executable)
        self._spawn_override = spawn
        self._identity_reader = identity_reader or process_identity
        self._parent_reader = parent_reader or process_parent_pid
        self._now = now or time.time

    def _identity(self, pid):
        try:
            value = self._identity_reader(pid)
            if (isinstance(value, dict) and value.get("state") in ("alive", "dead", "unknown")
                    and (value["state"] != "alive" or finite(value.get("created")))):
                return dict(value, pid=pid)
        except Exception:
            pass
        return {"state": "unknown", "pid": pid, "created": None}

    def _self(self):
        identity = self._identity(os.getpid())
        if identity["state"] != "alive":
            raise TaskError("identity_unavailable", "无法确认当前执行进程身份。")
        return identity

    def _candidate_belongs(self, candidate, launch):
        def current():
            return all(_same_identity(self._identity(row["pid"]), row) for row in (candidate, launch))

        if not candidate or not current():
            return False
        if candidate["pid"] == launch["pid"]:
            return _same_identity(candidate, launch)
        if candidate["created"] < launch["created"]:
            return False
        try:
            parent = self._parent_reader(candidate["pid"])
        except Exception:
            return False
        return parent == launch["pid"] and current()  # No PID reuse during parent lookup.

    def _spawn_identity(self, process):
        """Bind the original Popen process once; never adopt a recycled PID."""
        poll = getattr(process, "poll", None)
        if callable(poll) and poll() is not None:
            return {"state": "dead", "pid": process.pid, "created": None}
        handle = getattr(process, "_handle", None)
        if os.name == "nt" and handle is not None:
            return windows_identity(process.pid, handle)
        return self._identity(process.pid)

    def _resource(self, tag, date):
        tag = tag.strip() if isinstance(tag, str) else ""
        if not 1 <= len(tag) <= 100 or tag.endswith(".") or re.search(r'[\x00-\x1f<>:"/\\|?*]', tag):
            raise TaskError("invalid_tag", "主播标识无效。")
        tag = unicodedata.normalize("NFC", tag)
        if re.fullmatch(r"CON|PRN|AUX|NUL|(?:COM|LPT)[1-9]", tag.split(".")[0].upper()):
            raise TaskError("invalid_tag", "主播标识无效。")
        if not valid_day(date):
            raise TaskError("invalid_date", "日期必须是有效的YYYY-MM-DD。")
        key = {"data_root": os.path.normcase(str(self.data_dir)), "tag_key": tag.casefold(),
               "data_date": date}
        digest = hashlib.sha256(json.dumps(key, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        return tag, date, digest, key

    def _path(self, task_id):
        match = _TASK.fullmatch(task_id) if isinstance(task_id, str) else None
        if match is None:
            raise TaskError("invalid_task_id", "任务标识无效。")
        return self.directory / (match.group(1) + ".json")

    def _read(self, path):
        try:
            try:
                value = read_manifest(path)
            except FileNotFoundError:
                return None
            resource = value.get("resource")
            if (value.get("schema") != SCHEMA or value.get("kind") != "portrait_backfill"
                    or not isinstance(resource, dict) or resource.get("digest") != path.stem
                    or resource.get("data_root") != os.path.normcase(str(self.data_dir))
                    or not isinstance(value.get("requests"), dict)):
                raise ValueError
            ids = set()
            for run in value["runs"]:
                task_id, lease = run["task_id"], run["lease"]
                if (self._path(task_id) != path or task_id in ids
                        or run.get("status") not in ACTIVE | TERMINAL
                        or not isinstance(lease, dict)
                        or not isinstance(run["counts"], dict)
                        or any(_token_count(item) is None for item in run["counts"].values())
                        or not _valid_epoch(run.get("control_epoch"))
                        or any(type(run[key]) is not bool for key in ("may_have_sent", "dispatch_settled"))
                        or _token_count(run["dispatch_count"]) is None
                        or not _valid_identity(run.get("owner"))
                        or any(type(lease.get(flag)) is not bool for flag in ("ack", "revoked", "released"))
                        or not isinstance(lease.get("token"), str) or not 32 <= len(lease["token"]) <= 128
                        or not finite(lease.get("deadline"))
                        or any(not _valid_identity(lease.get(key)) for key in ("launcher", "candidate", "expected"))
                        or not isinstance(run.get("tag"), str)
                        or self._resource(run["tag"], run.get("data_date"))[2] != path.stem
                        or run.get("input") is not None and not isinstance(run["input"], dict)
                        or run.get("output") is not None and not isinstance(run["output"], (dict, str))
                        or run.get("credential_fingerprint") is not None and not re.fullmatch(r"[0-9a-f]{64}", run["credential_fingerprint"])
                        or _parameters(run.get("parameters")) != run.get("parameters")):
                    raise ValueError
                ids.add(task_id)
            if any(not _REQUEST.fullmatch(key) or value not in ids for key, value in value["requests"].items()):
                raise ValueError
            return value
        except Exception:
            raise TaskError() from None

    def _write(self, path, value):
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            if self.directory.resolve() != self.directory or path.is_symlink():
                raise OSError
            content = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")
            if len(content) > _MAX_MANIFEST_BYTES:
                raise ValueError
            atomic_bytes(path, content, directory=self.directory)
            if path.read_bytes() != content:
                raise OSError
            if os.name != "nt":
                directory_fd = os.open(self.directory, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        except Exception:
            raise StateWriteError() from None

    @contextmanager
    def _locked(self, path):
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            with file_lock(path):
                yield self._read(path)
        except TaskError:
            raise
        except Exception:
            raise TaskError() from None

    def _credentials(self):
        try:
            from llm_service import load_llm_config
            cfg = load_llm_config(self.config_path)
            rows = {name: provider_settings(row) for name, row in cfg.providers.items() if isinstance(row, dict)}
            if not any(all(row[key] for key in PROVIDER_REQUIRED) for row in rows.values()):
                return None
            return hashlib.sha256(json.dumps({"providers": rows, "active": cfg.active_provider,
                                            "timeout_seconds": cfg.timeout_seconds,
                                            "probe_timeout_seconds": cfg.probe_timeout_seconds},
                                            sort_keys=True).encode()).hexdigest()
        except Exception:
            return None

    def _owner_state(self, run):
        lease = run["lease"]
        if lease.get("released") or lease.get("revoked") and not lease.get("ack"):
            return "dead"
        owner = run.get("owner") or lease.get("candidate") or lease.get("launcher")
        if not isinstance(owner, dict) or type(owner.get("pid")) is not int:
            return "unknown"
        actual = self._identity(owner["pid"])
        if actual["state"] == "alive" and not _same_identity(actual, owner):
            return "dead"  # This PID belongs to a different process.
        return actual["state"]

    def _reconcile(self, manifest):
        changed = False
        for run in manifest["runs"]:
            retry = run["status"] == "unknown" and run.get("reason") == "owner_identity_unknown"
            if run["status"] not in ACTIVE and not retry:
                continue
            lease, state = run["lease"], self._owner_state(run)
            if not lease["ack"]:
                if state != "dead" and self._now() <= lease["deadline"]:
                    continue
                lease.update(revoked=True, released=True)
                run.update(status="unknown", reason="startup_ack_timeout", finished_at=self._now())
            elif state == "unknown":
                # Keep a transient lookup failure open for an in-flight result.
                if retry and run.get("finished_at") is None:
                    continue
                run.update(status="unknown", reason="owner_identity_unknown", finished_at=None)
            elif state == "dead":
                settled = run["dispatch_settled"]
                run.update(status="interrupted" if settled else "unknown",
                           reason="owner_exited" if settled else "owner_exited_unknown", finished_at=self._now())
            else:
                continue
            changed = True
        return changed

    def _public(self, run, tag=None):
        state = self._owner_state(run)
        counts = dict.fromkeys(("windows_total", "ok", "fail", "skipped", "unknown"), 0)
        counts.update(run["counts"])
        counts.update(windows=counts.get("windows_seen", counts.get("windows", 0)),
                      generate_calls=counts.get("calls", 0))
        raw_input, raw_output = run.get("input"), run.get("output")
        processed = _clone(run.get("processed")) if isinstance(run.get("processed"), dict) else {}
        for name in ("current_window_ts", "processed_ts_end"):
            if name in run:
                processed[name] = _clone(run[name])
        input_ref = None if raw_input is None else {
            "event_count": raw_input.get("records", raw_input.get("event_count", 0)),
            "invalid_count": raw_input.get("invalid_records", raw_input.get("invalid_count", 0)),
            "start_ts": raw_input.get("ts_min", raw_input.get("start_ts")),
            "end_ts": raw_input.get("ts_max", raw_input.get("end_ts")),
            "captured_at": raw_input.get("captured_at"), "sha256": raw_input.get("sha256"),
            "bytes": raw_input.get("bytes"), "ref": raw_input.get("input_ref", raw_input.get("ref"))}
        if isinstance(raw_output, str):
            raw_output = {"path": raw_output}
        output_ref = None if raw_output is None else {
            "ref": raw_output.get("path", raw_output.get("ref")), "task_id": run["task_id"],
            "rows": raw_output.get("rows", 0), "byte_start": raw_output.get("byte_start"),
            "byte_end": raw_output.get("byte_end"), "append": True}
        return {"task_id": run["task_id"], "type": "portrait_backfill", "tag": tag or run["tag"],
                "room_tag": tag or run["tag"], "purpose": "review",
                "data_date": run["data_date"], "state": run["status"], "status": run["status"],
                "parameters": _clone(run["parameters"]), "counts": counts,
                "input": input_ref, "output": output_ref,
                "submitted_at": run.get("submitted_at"), "started_at": run.get("started_at"),
                "finished_at": run.get("finished_at"), "reason": run.get("reason", ""),
                "processed": processed, "may_have_sent": bool(run.get("may_have_sent")),
                "current_window_ts": run.get("current_window_ts"),
                "processed_ts_end": run.get("processed_ts_end"),
                "dispatch_count": run.get("dispatch_count", 0),
                "can_redo": run["status"] not in ACTIVE and state == "dead",
                "owner_active": True if state == "alive" else False if state == "dead" else None}

    def _response(self, run, *, created=False, started=False, tag=None):
        public = self._public(run, tag)
        return {"ok": True, "created": created, "started": started, "reused": not created,
                "task_id": run["task_id"], "task": public, "status": public,
                "hint": "任务已登记；请按任务标识读取状态。" if created else "已复用已有任务，没有新增模型执行。"}

    def _legacy(self, tag, date):
        output = self.data_dir / f"portrait_{tag}_{date}.jsonl"
        try:
            nonempty = output.is_file() and output.stat().st_size > 0
            pid_path = self.data_dir / f"backfill_{tag}_{date}.pid"
            log_path = self.data_dir / f"backfill_{tag}_{date}.log"
            old_owner, old_log = pid_path.exists(), log_path.exists()
            owner_uncertain = old_owner
            if old_owner:
                try:
                    raw = pid_path.read_bytes()
                    text = raw.decode("utf-8-sig").strip()
                    if len(raw) <= 64 and re.fullmatch(r"[0-9]{1,10}", text):
                        owner_uncertain = self._identity(int(text))["state"] != "dead"
                except (OSError, ValueError, UnicodeError):
                    pass
        except OSError:
            raise TaskError() from None
        if nonempty or old_owner or old_log:
            return dict(self._not_requested(tag, date), type="portrait_backfill",
                        state="legacy_unverified", status="legacy_unverified", reason="legacy_unverified",
                        output={"path": output.name} if nonempty else None,
                        can_redo=not owner_uncertain, owner_active=None if owner_uncertain else False)

    def _reserve(self, tag, date, force, parameters, request_id, inline):
        tag, date, digest, resource = self._resource(tag, date)
        parameters = _parameters(parameters)
        if type(force) is not bool:
            raise TaskError("invalid_force", "重做开关必须是布尔值。")
        if request_id is None and not force:
            request_id = uuid.uuid4().hex
        if not isinstance(request_id, str) or not _REQUEST.fullmatch(request_id):
            raise TaskError("invalid_request_id", "请提供有效的唯一提交标识。")
        path = self.directory / (digest + ".json")
        identity = self._self()
        with self._locked(path) as manifest:
            if manifest is None:
                legacy = self._legacy(tag, date)
                if legacy and (not force or legacy["owner_active"] is None):
                    return {"ok": True, "created": False, "started": False, "reused": True,
                            "task_id": None, "task": legacy, "status": legacy,
                            "hint": "仅有历史记录，完整性未确认；没有执行模型。"}, None
                manifest = {"schema": SCHEMA, "kind": "portrait_backfill",
                            "resource": dict(resource, digest=digest), "runs": [], "requests": {}}
            self._reconcile(manifest)
            mapped = manifest["requests"].get(request_id)
            if mapped:
                run = self._find_run(manifest, mapped)
            else:
                runs = manifest["runs"]
                run = next((row for row in reversed(runs)
                            if row["status"] in ACTIVE or self._owner_state(row) != "dead"),
                           runs[-1] if runs and not force else None)
            if run is not None:
                manifest["requests"][request_id] = run["task_id"]
                self._write(path, manifest)
                return self._response(run, tag=tag), None
            control = application_control(self.config_path, str(self.data_dir), purpose="review")
            fingerprint = self._credentials()
            reason = control["reason"] if not control["allowed"] else "" if fingerprint else "no_credentials"
            token, now = secrets.token_urlsafe(32), self._now()
            owner = identity if inline else None
            run = {"task_id": f"bf_{digest}_{uuid.uuid4().hex}", "tag": tag, "data_date": date,
                   "parameters": parameters, "status": "blocked" if reason else "running" if inline else "starting",
                   "reason": reason, "submitted_at": now, "started_at": now if inline and not reason else None,
                   "finished_at": now if reason else None, "config_path": self.config_path,
                   "control_epoch": list(control["epoch"]), "credential_fingerprint": fingerprint,
                   "counts": {"ok": 0, "fail": 0, "skipped": 0, "windows": 0, "calls": 0},
                   "input": None, "output": None, "processed": 0, "may_have_sent": False,
                   "dispatch_count": 0, "dispatch_settled": True,
                   "owner": owner,
                   "lease": {"token": token, "launcher": identity, "candidate": owner, "expected": owner, "ack": inline,
                             "revoked": bool(reason), "released": bool(reason), "deadline": now + 10}}
            manifest["runs"].append(run)
            manifest["requests"][request_id] = run["task_id"]
            self._write(path, manifest)
            return self._response(run, created=True, started=inline and not reason), (TaskRun(self, run, token) if not reason else None)

    def reserve_inline(self, tag, date, force=False, parameters=None, request_id=None):
        if request_id is None:
            request_id = uuid.uuid4().hex  # A new explicit CLI invocation is a new intent.
        return self._reserve(tag, date, force, parameters, request_id, True)

    @staticmethod
    def _find_run(manifest, task_id):
        for row in manifest["runs"] if manifest is not None else ():
            if row["task_id"] == task_id:
                return row
        raise TaskNotFound()

    @staticmethod
    def _not_requested(tag, date):
        return {"task_id": None, "tag": tag, "data_date": date, "state": "not_requested",
                "status": "not_requested", "counts": {}, "input": None, "output": None,
                "can_redo": False, "owner_active": False}

    def status(self, task_id=None, tag=None, date=None, request_id=None):
        selected_tag = None
        if tag is not None or date is not None:
            selected_tag, date, digest, _ = self._resource(tag, date)
            path = self.directory / (digest + ".json")
            if task_id and self._path(task_id) != path:
                raise TaskNotFound()
        elif task_id:
            path = self._path(task_id)
        else:
            raise TaskError("invalid_resource", "请提供主播与日期或任务标识。")
        if request_id is not None and (not isinstance(request_id, str) or not _REQUEST.fullmatch(request_id)):
            raise TaskError("invalid_request_id", "提交标识无效。")
        with self._locked(path) as manifest:
            if manifest is None:
                if task_id:
                    raise TaskNotFound()
                return self._legacy(selected_tag, date) or self._not_requested(selected_tag, date)
            if self._reconcile(manifest):
                self._write(path, manifest)
            wanted = task_id or manifest["requests"].get(request_id)
            if wanted:
                run = self._find_run(manifest, wanted)
            elif request_id:
                return self._not_requested(selected_tag or manifest["runs"][-1]["tag"],
                                           manifest["resource"]["data_date"])
            elif manifest["runs"]:
                run = manifest["runs"][-1]
            else:
                raise TaskNotFound()
            return self._public(run, selected_tag)

    def _update(self, task_id, change):
        path = self._path(task_id)
        with self._locked(path) as manifest:
            run = self._find_run(manifest, task_id)
            # Only an explicit read-only outcome can skip durable publication.
            # A callback returning None (including dict.update) always commits.
            if change(run) is not _UNCHANGED:
                self._write(path, manifest)
            return _clone(run)

    def _starting_lease(self, run, token, *, claiming=False):
        lease = run["lease"]
        if (lease["token"] != token or lease["revoked"] or claiming and lease["released"]
                or run["status"] != "starting" or self._now() > lease["deadline"]):
            raise TaskError("task_blocked", "启动租约已失效，未执行模型。" if claiming else "启动交接已失效。")
        return lease

    def claim(self, task_id, launch_token=None, timeout=10):
        token = launch_token or os.environ.get(LAUNCH_ENV, "")
        if not isinstance(token, str) or not token:
            raise TaskError("invalid_launch_token", "执行租约无效。")
        identity = self._self()
        until = time.monotonic() + max(0, min(float(timeout), 10))
        def candidate(run):
            lease = self._starting_lease(run, token, claiming=True)
            if lease.get("candidate") and not _same_identity(lease["candidate"], identity):
                raise TaskError("task_owned", "任务已由另一执行器持有。")
            if lease.get("candidate") == identity and not lease["ack"]:
                return _UNCHANGED  # Polling still checks the token, deadline and identity.
            lease["candidate"] = identity
            if lease["ack"]:
                if not _same_identity(lease.get("expected"), identity):
                    raise TaskError("task_owned", "子进程身份未确认。")
                run.update(owner=identity, status="running", started_at=self._now())

        while True:
            run = self._update(task_id, candidate)
            if run["status"] == "running":
                result = TaskRun(self, run, token)
                if not result.guard():
                    result.finish("blocked", result.stop_reason, dispatch_settled=True)
                    raise TaskError("task_blocked", "任务许可已变化，未执行模型。")
                return result
            if time.monotonic() >= until:
                self._abort_start(task_id, token, "startup_ack_timeout")
                raise TaskError("task_blocked", "父子进程交接未确认，未执行模型。")
            time.sleep(.02)

    def _abort_start(self, task_id, token, reason):
        def abort(run):
            if run["lease"].get("token") == token and run["status"] == "starting":
                run["lease"].update(revoked=True, released=True)
                run.update(status="unknown", reason=reason, finished_at=self._now())
        return self._update(task_id, abort)

    def submit(self, tag, date, force=False, request_id=None, parameters=None):
        response, pending = self._reserve(tag, date, force, parameters, request_id, False)
        if pending is None:
            return response
        task_id, token = pending.task_id, pending._token
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1", **{LAUNCH_ENV: token})
        command = [self.python_exe, str(Path(__file__).resolve().parent / "portrait_backfill.py"),
                   "--task-id", task_id,
                   "--config", self.config_path, "--data-dir", str(self.data_dir)]
        try:
            if self._spawn_override is not None:
                process = self._spawn_override(command, env=env)
            else:
                with open(self.directory / (task_id + ".log"), "ab") as log:
                    process = subprocess.Popen(command, env=env, cwd=str(Path(__file__).resolve().parent.parent),
                        stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            child = self._spawn_identity(process)
            if child["state"] != "alive":
                raise TaskError("task_blocked", "执行进程身份不可确认。")
            until = time.monotonic() + 10
            def acknowledge(run):
                nonlocal acked
                lease = self._starting_lease(run, token)
                candidate = lease.get("candidate")
                acked = self._candidate_belongs(candidate, child)
                if not acked and lease.get("spawn_process") == child:
                    return _UNCHANGED
                lease["spawn_process"] = child
                if acked:
                    lease.update(expected=candidate, ack=True)
                    run["owner"] = candidate

            while time.monotonic() < until:
                acked = False
                run = self._update(task_id, acknowledge)
                if acked:
                    return self._response(run, created=True, started=True, tag=tag)
                time.sleep(.02)
            run = self._abort_start(task_id, token, "startup_ack_timeout")
        except Exception:
            try:
                run = self._abort_start(task_id, token, "startup_unknown")
            except TaskError:
                raise StateWriteError() from None
        return self._response(run, created=True, tag=tag)


class TaskRun:
    def __init__(self, store, record, token):
        self.store, self.task_id, self._token = store, record["task_id"], token
        self._record = _clone(record)
        self.stop_reason = ""

    @property
    def record(self):
        return _clone(self._record)

    @property
    def last_block_reason(self):
        return self.stop_reason

    def public(self):
        return self.store.status(task_id=self.task_id)

    def _owned(self, run):
        lease = run["lease"]
        if (lease.get("token") != self._token or not lease.get("ack")
                or lease.get("revoked") or not _same_identity(run.get("owner"), self.store._self())):
            raise TaskError("task_owned", "任务执行身份已失效。")

    def _permission(self, run):
        self._owned(run)
        blocked = customer_block_reason(self.store.config_path, self.store.data_dir)
        if blocked:
            return blocked
        if run["status"] != "running" or run["lease"].get("released"):
            return "task_blocked"
        control = application_control(self.store.config_path, str(self.store.data_dir), purpose="review")
        if not control["allowed"]:
            return control["reason"]
        if list(control["epoch"]) != run["control_epoch"]:
            return "control_changed"
        if self.store._credentials() != run["credential_fingerprint"]:
            return "credentials_changed"
        return ""

    def _check(self, *, mark=False):
        if self.stop_reason:
            return False

        def check(run):
            reason = self._permission(run)
            if reason or self.stop_reason:
                self.stop_reason = self.stop_reason or reason
                if mark or run["status"] not in ACTIVE:
                    return _UNCHANGED
                run.update(status="blocked", reason=self.stop_reason)
            elif mark:
                run.update(may_have_sent=True, dispatch_settled=False,
                           dispatch_count=run["dispatch_count"] + 1, last_dispatch_at=self.store._now())
            else:
                return _UNCHANGED

        try:
            current = self.store._update(self.task_id, check)
            if not (mark and self.stop_reason):
                self._record = current
            return not self.stop_reason
        except TaskError as error:
            self.stop_reason = error.code
            return False

    def guard(self):
        return self._check()

    def before_send(self, provider="", model=""):
        # Recheck ownership under the same lock that makes dispatch durable.
        return self.guard() and self._check(mark=True)

    def _fields(self, run, counts=None, input_snapshot=None, output_ref=None,
                dispatch_settled=None, processed=None, **values):
        if counts is not None:
            if not isinstance(counts, dict) or any(_token_count(value) is None for value in counts.values()):
                raise TaskError("invalid_progress", "任务计数无效。")
            run["counts"].update(counts)
        for key, value in (("input", input_snapshot), ("output", output_ref), ("processed", processed)):
            if value is not None:
                run[key] = _clone(value)
        for name in ("current_window_ts", "processed_ts_end"):
            if name in values:
                run[name] = _clone(values[name])
        if dispatch_settled is not None:
            if type(dispatch_settled) is not bool:
                raise TaskError("invalid_progress", "任务进度无效。")
            run["dispatch_settled"] = dispatch_settled

    def progress(self, **values):
        return self._save_progress(values)

    def finish(self, state=None, reason="", **values):
        aliases = {"done": "succeeded", "success": "succeeded", "paused": "blocked"}
        state = aliases.get(state, state)
        if state not in TERMINAL:
            raise TaskError("invalid_state", "任务终态无效。")
        if reason and not re.fullmatch(r"[a-z_]{1,64}", reason):
            raise TaskError("invalid_reason", "任务结束原因无效。")
        return self._save_progress(values, state, reason)

    def _save_progress(self, values, state=None, reason=""):
        def save(run):
            self._owned(run)  # Finishing does not require current model permission.
            finished = run.get("finished_at") is not None
            if state is None and (finished or run["lease"].get("released")):
                raise TaskError("task_finished", "任务已经结束，不能改写历史进度。")
            if finished:
                return _UNCHANGED
            self._fields(run, **values)
            if state is not None:
                chosen = "unknown" if self.stop_reason == "task_state_unavailable" else state
                run.update(status=chosen, reason=reason or self.stop_reason or "completed",
                           finished_at=self.store._now())
                if chosen != "unknown" and run.get("dispatch_settled"):
                    run["lease"]["released"] = True

        try:
            self._record = self.store._update(self.task_id, save)
            return self.record if state is None else self.store._public(self._record)
        except TaskError as error:
            self.stop_reason = self.stop_reason or error.code
            raise


BackfillTasks = TaskStore
