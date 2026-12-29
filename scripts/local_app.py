"""One customer-owned Windows application: Board, existing watch/record and ASR.

CLI callers detach from the application. The supervisor keeps exact process
handles and private Jobs; normal shutdown waits for writers instead of killing
an unverified PID or deleting their durable work.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
from contextlib import closing
from functools import partial
from http.client import HTTPConnection

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from scripts.local_installation import (bootstrap_installed, bootstrap_entry, installed_child_environment,
    validate_installed_context, bind_customer_context, installed_launcher_command, launcher_arguments, _CLI_PATHS)
bootstrap_entry()
from scripts import asr_capacity
from file_lock import FileLock, atomic_stream
from scripts.process_info import process_identity, process_parent_pid
from scripts.record_io import observed_by
from local_autostart import instance_id, manage as autostart_manage
from local_process import OwnedProcess, listener_pid, same_identity


BROWSER_START_TIMEOUT_SECONDS = 60
_ROLE_KINDS = ("watch", "record")


class AppError(ValueError):
    pass


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.is_symlink():
        raise AppError("runtime_path_unavailable")

    def replace(temporary, target):
        with FileLock(target):
            if target.is_symlink():
                raise AppError("runtime_path_unavailable")
            # An outside Windows reader can briefly deny delete sharing.
            deadline = time.monotonic() + 2.0
            while True:
                try:
                    return os.replace(temporary, target)
                except PermissionError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(.02)

    with atomic_stream(path, "w", encoding="utf-8", newline="\n", replace=replace) as handle:
        json.dump(value, handle, ensure_ascii=False, allow_nan=False)


def read_json(path, default=None):
    path = Path(path)
    if not path.exists():
        return default
    try:
        with FileLock(path):
            if path.is_symlink() or path.stat().st_size > 1024 * 1024:
                raise AppError("state_unavailable")
            value = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(value, dict):
            raise ValueError
        return value
    except FileNotFoundError:
        return default
    except (OSError, ValueError):
        raise AppError("state_unavailable") from None


def context_from_args(args):
    installed = bootstrap_installed()
    if installed:
        # Refuse foreign/remote CLI paths before resolve can probe them.
        for name in _CLI_PATHS:
            value = getattr(args, name)
            if value is None:
                continue
            text = str(value)
            candidate = Path(text)
            if (not candidate.is_absolute() or text.startswith(("\\\\", "//")) or "://" in text
                    or ".." in candidate.parts or any(ord(char) < 32 for char in text)
                    or os.path.normcase(os.path.normpath(text)) != os.path.normcase(str(installed[name]))):
                raise AppError("installation_context_mismatch")
    root = Path(args.root).expanduser().resolve()
    if root != ROOT:
        raise AppError("application_root_mismatch")
    context = {"root": str(root)}
    defaults = {"config": root / "config.json", "data": root / "data",
                "roster": root / "anchors.json", "dist": root / "web/dist",
                "python": Path(sys.executable)}
    if installed:
        defaults.update({name: installed[name] for name in defaults})
    for name, default in defaults.items():
        context[name] = str(Path(getattr(args, name) or default).expanduser().resolve())
    for name in ("port", "cdp_port"):
        value = getattr(args, name)
        if value is None and installed:
            value = installed[name]
        if type(value) is not int or not 1 <= value <= 65535:
            raise AppError("invalid_port")
        context[name] = value
    if context["port"] == context["cdp_port"]:
        raise AppError("port_conflict")
    if re.fullmatch(r"watch_.+\.config\.json", Path(context["config"]).name):
        raise AppError("canonical_config_required")
    context.update(schema=1, instance_id=instance_id(context),
                   profile=str(Path(context["data"]) / ".local_app/browser-profile"))
    validate_installed_context(context)
    return context


def runtime_dir(context):
    path = Path(context["data"]) / ".local_app"
    if path.is_symlink():
        raise AppError("runtime_path_unavailable")
    return path


def check_configuration(context):
    if not Path(context["python"]).is_file():
        raise AppError("python_missing")
    if not (Path(context["dist"]) / "index.html").is_file():
        raise AppError("dist_missing")
    if not Path(context["config"]).is_file():
        raise AppError("config_missing")
    config = read_json(context["config"])
    if config is None:
        raise AppError("config_missing")
    if not Path(context["roster"]).is_file():
        raise AppError("roster_missing")
    import anchor_roster
    try:
        with anchor_roster.transaction(context["roster"]):
            roster = anchor_roster.load(context["roster"])
            # Pass only canonical IDs to the supervisor. This is a runtime copy,
            # never used to save edits back to a legacy roster.
            for entry in roster["anchors"]:
                entry["sec_uid"] = anchor_roster.parse_anchor_uid(entry["sec_uid"])
            if any(anchor_roster.validate(entry) for entry in roster["anchors"]):
                raise ValueError
    except (OSError, ValueError, TypeError):
        raise AppError("roster_invalid") from None
    return config, roster


def process_fact(receipt):
    if not isinstance(receipt, dict) or type(receipt.get("pid")) is not int:
        return "unknown"
    actual = process_identity(receipt["pid"])
    if actual["state"] == "dead":
        return "dead"
    if actual["state"] != "alive":
        return "unknown"
    return "alive" if same_identity(receipt, actual) else "reused"


def _verify_board(context, owner):
    port = context["port"]
    endpoint = listener_pid(port)
    if endpoint["state"] != "listening" or endpoint["pids"] != [owner["pid"]]:
        return "board_identity_unavailable"
    # Direct loopback only. HTTPConnection never follows a proxy or a redirect.
    try:
        with closing(HTTPConnection("127.0.0.1", port, timeout=.8)) as conn:
            conn.request("GET", "/api/health")
            with conn.getresponse() as response:
                if 200 <= response.status < 300:
                    health = json.loads(response.read(16384))
                    if health.get("instance_id") == context["instance_id"] and health.get("owner") == owner:
                        return ""
    except Exception:
        pass
    return "board_unavailable"


def status(context, *, probe=True):
    # read_json decodes a private snapshot on every read. It is safe to redact it in place.
    result = read_json(runtime_dir(context) / "instance.json")
    if result is None:
        return {"ok": True, "state": "stopped", "instance_id": context["instance_id"]}
    if result.get("instance_id") != context["instance_id"]:
        return {"ok": False, "state": "instance_conflict"}
    if result.get("context") != context:
        return {"ok": False, "state": "instance_context_conflict"}
    fact = process_fact(result.get("owner"))
    result["process_state"] = fact
    updated = result.get("updated_at")
    stopped = result.get("state") == "stopped"

    def fresh():
        now = time.time()
        return observed_by(updated, now) and now - updated <= 10

    error = ""
    if fact == "alive" and fresh():
        if not (probe and result.get("board_ready")):
            return result
        error = _verify_board(context, result["owner"])
        if fresh():  # A probe can outlast the snapshot, even if the Board answers.
            if error:
                result.update(ok=False, state=error)
            return result
    exited = fact == "dead" or fact == "reused" and stopped
    if exited:
        result.update(ok=stopped, state="stopped" if stopped else "exited")
    else:
        result.update(ok=False, state=error or ("identity_unknown" if fact == "unknown" else "stale_instance"))
    for role in result.get("roles", {}).values():
        role.update(state="stopped" if exited and stopped else "unknown", running=False)
    asr = result.get("asr")
    if isinstance(asr, dict):
        asr.update(state="stopped" if stopped else "snapshot_unconfirmed", verified=False, stale=True)
        if isinstance(asr.get("counts"), dict):
            asr["counts"] = dict.fromkeys(asr["counts"], None)
        asr.pop("parallel", None)
        storage = asr.get("storage")
        if isinstance(storage, dict):
            storage.update(verified=False, stale=True)
            if isinstance(storage.get("disk"), dict):
                storage["disk"].update(verified=False, stale=True, low_space=None)
    return result


def load_suppressed(context):
    intent = read_json(runtime_dir(context) / "role-intents.json", {})
    if not intent:
        return set()
    values = intent.get("suppressed")
    if (intent.get("instance_id") != context["instance_id"] or not isinstance(values, list)
            or any(not isinstance(key, str) or not re.fullmatch(r"(?:watch|record):[^/\\\x00-\x1f]{1,40}", key) for key in values)):
        raise AppError("role_intent_unavailable")
    return set(values)


class RoleManager:
    def __init__(self, context, *, command_builder=None, spawn=OwnedProcess.start, now=time.monotonic):
        self.context = context
        self.directory = runtime_dir(context)
        self.lock = threading.RLock()
        self.spawn = spawn
        self.command_builder = command_builder
        self.now = now
        self.roles, self.manual = {}, []
        self.launch_failures = {}
        self.stopping = False
        self.inflight = 0
        self.browser = None
        self.browser_failures = 0
        self.browser_retry = 0.0
        self.browser_started = 0.0
        self.browser_manual = False
        self.browser_generation = ""
        self.browser_error = ""
        self.last_error = ""
        self.suppressed = set()
        self.intent_error = False
        from local_login import LoginGuide
        self.login = LoginGuide(self)
        from local_asr import AsrLane
        self.asr = AsrLane(self, identity=process_identity)
        try:
            self.suppressed = load_suppressed(context)
        except AppError:
            self.intent_error = True
            self.last_error = "role_intent_unavailable"

    def save_intents(self):
        try:
            atomic_json(self.directory / "role-intents.json", {"schema": 1,
                "instance_id": self.context["instance_id"], "suppressed": sorted(self.suppressed)})
        except (AppError, OSError):
            self.intent_error = True
            raise AppError("role_intent_unavailable") from None

    def child_env(self):
        env = dict(installed_child_environment(self.context), DY_CUSTOMER_CONTEXT=str(self.directory / "context.json"),
                   PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
        for name in ("DY_CUSTOMER_STOP", "DY_CUSTOMER_ROLE_NONCE"):
            env.pop(name, None)
        return env

    def command(self, kind, entry):
        if self.command_builder:
            return self.command_builder(kind, entry)
        script = "run_watchdog.py" if kind == "watch" else "stream_recorder.py"
        command = [self.context["python"], "-B", str(Path(self.context["root"]) / "scripts" / script),
                   "--tag", entry["tag"]]
        if kind == "watch":
            command += ["--sec-uid", entry["sec_uid"], "--start", "--python", self.context["python"]]
            if entry.get("llm"):
                command.append("--llm")
        return command

    def _defer_role(self, role):
        role["failures"] += 1
        role["retry_at"] = self.now() + min(30, 2 ** role["failures"])
        return role

    def start_role(self, kind, entry, *, explicit=True):
        from local_context import role_receipt_path
        key = kind + ":" + entry["tag"]
        with self.lock:
            if self.stopping:
                return {"ok": False, "state": "stopping"}
            if self.intent_error:
                return {"ok": False, "state": "role_intent_unavailable"}
            if kind not in _ROLE_KINDS or not entry.get("enabled") or not entry.get(kind):
                return {"ok": False, "state": "disabled"}
            if explicit and key in self.suppressed:
                self.suppressed.remove(key)
                self.save_intents()
            if key in self.suppressed:
                return {"ok": False, "state": "disabled_by_user"}
            if not self.command_builder and kind == "record" and importlib.util.find_spec("curl_cffi") is None:
                self.last_error = "record_dependency_missing_curl_cffi"
                return {"ok": False, "state": "dependency_missing", "dependency": "curl_cffi"}
            existing = self.roles.get(key)
            if existing:
                count = existing["owned"].active_count()
                if count is None:
                    existing["state"] = "identity_unknown"
                    return {"ok": False, "state": "identity_unknown", "pid": 0}
                if count != 0:
                    return {"ok": existing["state"] not in ("stopping", "draining", "identity_unknown"), "state": existing["state"],
                            "pid": (existing.get("worker") or {}).get("pid", 0)}
            previous = existing or self.launch_failures.get(key)
            failures = previous["failures"] if previous else 0
            if previous and (failures >= 3 or self.now() < previous["retry_at"]):
                return {"ok": False, "state": "restart_limited"}
            if existing and not existing["owned"].close():
                return {"ok": False, "state": "identity_unknown"}
            legacy = Path(self.context["data"]) / (("watchdog_" if kind == "watch" else "stream_") + entry["tag"] + ".pid")
            if legacy.exists():
                try:
                    if legacy.is_symlink() or legacy.stat().st_size > 64:
                        raise ValueError
                    previous = process_identity(int(legacy.read_text(encoding="utf-8").strip()))
                    if previous["state"] != "dead":
                        self.last_error = "existing_role_not_owned"
                        return {"ok": False, "state": "identity_unverified"}
                except (OSError, ValueError, KeyError):
                    self.last_error = "existing_role_identity_unavailable"
                    return {"ok": False, "state": "identity_unverified"}
            nonce = secrets.token_hex(24)
            receipt = role_receipt_path(self.context, kind, entry["tag"])
            stop_path = self.directory / "stops" / receipt.name
            env = self.child_env()
            env.update(DY_CUSTOMER_ROLE_NONCE=nonce, DY_CUSTOMER_STOP=str(stop_path))
            try:
                owned = self.spawn(self.command(kind, entry), env=env, cwd=self.context["root"],
                                   log_path=self.directory / "logs" / (stop_path.stem + ".log"))
            except Exception:
                self.last_error = "role_start_failed"
                self.roles.pop(key, None)  # The previous Job was verified empty and closed.
                self.launch_failures[key] = self._defer_role({"failures": failures})
                return {"ok": False, "state": "failed", "error": self.last_error}
            self.launch_failures.pop(key, None)
            self.roles[key] = {"owned": owned, "kind": kind, "tag": entry["tag"], "nonce": nonce,
                "sec_uid": entry.get("sec_uid"),  # Memory only. Never copied into a status receipt.
                "stop_path": stop_path, "receipt": receipt,
                "worker": None, "state": "starting", "started": self.now(), "failures": failures,
                "retry_at": 0, "stop_requested": False}
            return {"ok": True, "state": "starting", "pid": 0}

    def _write_stop(self, path, identity):
        atomic_json(path, {"schema": 1, "action": "stop", "instance_id": self.context["instance_id"],
                           "pid": identity["pid"], "created": identity["created"]})

    def stop_role(self, kind, tag, *, suppress=True):
        from local_context import validate_role_tag
        if kind not in _ROLE_KINDS:
            return {"ok": False, "state": "invalid_role"}
        validate_role_tag(tag)
        with self.lock:
            key = kind + ":" + tag
            if suppress and not self.intent_error and key not in self.suppressed:
                self.suppressed.add(key)
                self.save_intents()
            role = self.roles.get(key)
            if not role:
                # Historical PID files never grant this supervisor ownership.
                return {"ok": True, "state": "not_owned", "pid": 0}
            role["stop_requested"] = True
            role["state"] = "stopping"
            worker = role.get("worker")
            if worker and same_identity(worker, process_identity(worker["pid"])):
                self._write_stop(role["stop_path"], worker)
            if role["owned"].active_count() == 0 and role["owned"].close():
                role["state"] = "stopped"
                return {"ok": True, "state": "stopped", "pid": 0}
            return {"ok": False, "state": "stopping", "pid": (worker or {}).get("pid", 0)}

    def instance_status(self, kind, tag):
        with self.lock:
            role = self.roles.get(kind + ":" + tag)
            worker = role.get("worker") if role else None
            verified = bool(worker and same_identity(worker, process_identity(worker["pid"])))
            return {"kind": kind, "pid": worker["pid"] if verified else 0,
                    "running": verified and role["state"] == "running", "stale_pid": 0,
                    "state": role["state"] if role else "stopped"}

    def spawn_manual(self, command, *, env):
        with self.lock:
            if self.stopping:
                raise AppError("application_stopping")
            env = dict(env, DY_CUSTOMER_CONTEXT=str(self.directory / "context.json"),
                       DY_CUSTOMER_STOP=str(self.directory / "application-stop.json"))
            owned = self.spawn(command, env=env, cwd=self.context["root"], log_path=self.directory / "manual.log")
            self.manual.append(owned)
            return owned.proc

    def _browser_alive(self):
        browser = self.browser
        return browser.proc.poll() is None and same_identity(browser.identity, process_identity(browser.proc.pid))

    def _browser_failed(self, reason, *, retry=False):
        self.browser_manual = False
        self.browser_error = reason
        if reason != "browser_closed":
            self.last_error = reason
        if retry:
            self.browser_failures += 1
            self.browser_retry = self.now() + min(30, 2 ** self.browser_failures)

    def _browser_tick(self, wanted):
        role_wanted = wanted
        wanted = wanted or self.browser_manual
        if self.command_builder:  # Tests inject toy roles; no browser launch.
            return
        if self.browser:
            count = self.browser.active_count()
            if count == 0 and self.browser.close():
                self.browser = None
                wanted = role_wanted
                self._browser_failed("browser_closed", retry=True)
            elif self._browser_alive():
                endpoint = listener_pid(self.context["cdp_port"])
                if endpoint["state"] == "listening" and endpoint["pids"] == [self.browser.proc.pid]:
                    atomic_json(self.directory / "browser-owner.json", {"schema": 1,
                        "instance_id": self.context["instance_id"], "pid": self.browser.proc.pid,
                        "created": self.browser.identity["created"], "port": self.context["cdp_port"],
                        "profile": self.context["profile"]})
                    self.browser_error = ""
                    if self.last_error.startswith("browser_"):
                        self.last_error = ""
                else:
                    atomic_json(self.directory / "browser-owner.json", {"schema": 1, "verified": False})
                    timed_out = self.now() - self.browser_started > BROWSER_START_TIMEOUT_SECONDS
                    reason = "browser_start_timeout" if timed_out else "browser_waiting_for_owned_port"
                    self.last_error = self.browser_error = reason
                    if timed_out and self.browser.close(force=True):
                        self.browser = None
                        self._browser_failed(reason, retry=True)
                return
            else:
                return  # Unknown descendants cannot authorize a second browser.
        if not wanted or self.stopping or self.browser_failures >= 3 or self.now() < self.browser_retry:
            return
        endpoint = listener_pid(self.context["cdp_port"])
        if endpoint["state"] != "vacant":
            self._browser_failed("browser_port_conflict" if endpoint["state"] == "listening" else "browser_identity_unavailable")
            return
        import run_watchdog
        env = self.child_env()
        env.update(WATCH_BROWSER_PROFILE=self.context["profile"], WATCH_DEBUG_PORT=str(self.context["cdp_port"]),
                   CDP_PORT=str(self.context["cdp_port"]))
        executable = run_watchdog.resolve_chrome(env)
        if not executable:
            self._browser_failed("browser_missing")
            return
        command = [executable, "--remote-debugging-address=127.0.0.1",
            "--remote-debugging-port=" + str(self.context["cdp_port"]),
            "--user-data-dir=" + self.context["profile"], "--no-first-run", "--no-default-browser-check", "about:blank"]
        try:
            self.browser = self.spawn(command, env=env, cwd=self.context["root"], log_path=self.directory / "browser.log")
            self.browser_started = self.now()
            self.browser_generation = secrets.token_hex(24)
            self.browser_error = ""
        except Exception:
            self._browser_failed("browser_start_failed", retry=True)

    def login_owner(self):
        """Current exact owned browser; no HTTP/CDP probe or process adoption."""
        from local_context import browser_owner_valid
        with self.lock:
            browser = self.browser
            if self.stopping or browser is None or not self.browser_generation:
                return None
            if browser.active_count() in (0, None) or not self._browser_alive():
                return None
            endpoint = listener_pid(self.context["cdp_port"])
            if endpoint.get("state") != "listening" or endpoint.get("pids") != [browser.proc.pid]:
                return None
            if not browser_owner_valid(self.context, identity_reader=process_identity, listener_reader=listener_pid):
                return None
            return (self.browser_generation, browser.identity["pid"], browser.identity["created"])

    def login_browser_status(self):
        with self.lock:
            if self.stopping:
                return {"state": "stopping", "reason": "application_stopping"}
            if self.login_owner() is not None:
                return {"state": "ready", "reason": "owned_browser_ready"}
            if self.browser is not None:
                count = self.browser.active_count()
                if count == 0:
                    return {"state": "closed", "reason": "browser_closed"}
                if count is None or not self._browser_alive():
                    return {"state": "identity_unknown", "reason": "browser_identity_unavailable"}
                endpoint = listener_pid(self.context["cdp_port"])
                if endpoint.get("state") == "unknown":
                    return {"state": "identity_unknown", "reason": "browser_identity_unavailable"}
                if endpoint.get("state") == "listening" and endpoint.get("pids") != [self.browser.proc.pid]:
                    return {"state": "conflict", "reason": "browser_port_conflict"}
                return {"state": "starting", "reason": "browser_waiting_for_owned_port"}
            states = {"browser_missing": "missing", "browser_port_conflict": "conflict", "browser_identity_unavailable": "identity_unknown",
                "browser_closed": "closed", "browser_start_failed": "failed", "browser_start_timeout": "failed"}
            if self.browser_error in states:
                return {"state": states[self.browser_error], "reason": self.browser_error}
            if self.browser_failures >= 3:
                return {"state": "failed", "reason": "browser_restart_limited"}
            return {"state": "starting" if self.browser_manual else "not_prepared",
                    "reason": "prepare_requested" if self.browser_manual else "not_prepared"}

    def request_login_browser(self):
        with self.lock:
            if self.stopping:
                return False
            if self.login_owner() is not None:
                return True
            if self.browser is not None:
                count = self.browser.active_count()
                if count == 0 and self.browser.close():
                    self.browser = None
                elif count is None or not self._browser_alive():
                    self.browser_error = "browser_identity_unavailable"
                    return False
            self.browser_manual = True
            self.browser_failures, self.browser_retry = 0, 0.0
            self.browser_error = ""
            if self.last_error.startswith("browser_"):
                self.last_error = ""
            return True

    def _tick_role(self, role):
        owned = role["owned"]
        count = owned.active_count()
        if count == 0:
            if owned.close():
                if not role["stop_requested"] and role["state"] not in ("stopped", "failed"):
                    self._defer_role(role)
                role["state"] = "stopped" if role["stop_requested"] else "failed"
            return
        if count is None:
            role["state"] = "identity_unknown"
            return
        try:
            receipt = read_json(role["receipt"], {})
            valid = (receipt.get("instance_id") == self.context["instance_id"]
                     and receipt.get("role") == role["kind"] + ":" + role["tag"]
                     and receipt.get("nonce") == role["nonce"])
            worker = owned.worker_identity(receipt) if valid else None
        except AppError:
            worker = None
        if worker:
            role["worker"] = worker
            if role["stop_requested"]:
                self.stop_role(role["kind"], role["tag"], suppress=False)
            else:
                role["state"] = "running"
        elif role.get("worker"):
            role["state"] = "stopping" if role["stop_requested"] else "draining"
        elif role["state"] not in ("failed", "stopped") and self.now() - role["started"] > 20:
            # Before an ACK there is no verified worker to ask to stop.
            # The private Job still proves every resource was ours.
            owned.close(force=True)
            role["state"] = "failed"
            self._defer_role(role)

    def tick(self, roster):
        # ASR owns its metadata/Job state independently of the short role lock.
        # It never scans audio or loads a model in this supervisor process.
        self.asr.tick()
        with self.lock:
            desired = {(kind, entry["tag"]): entry for entry in roster["anchors"]
                if entry.get("enabled") for kind in _ROLE_KINDS
                if entry.get(kind) and kind + ":" + entry["tag"] not in self.suppressed and not self.intent_error}
            for role in list(self.roles.values()):
                if self.stopping or (role["kind"], role["tag"]) not in desired:
                    self.stop_role(role["kind"], role["tag"], suppress=False)
                self._tick_role(role)
            self.manual = [owned for owned in self.manual if not (owned.active_count() == 0 and owned.close())]
            self._browser_tick(bool(desired))
            if not self.stopping:
                for (kind, _), entry in desired.items():
                    self.start_role(kind, entry, explicit=False)

    def begin_stop(self):
        with self.lock:
            self.stopping = True
            owner = process_identity(os.getpid())
            if owner["state"] == "alive":
                try:
                    self._write_stop(self.directory / "application-stop.json", owner)
                except (AppError, OSError):
                    self.last_error = "stop_request_unavailable"
            for role in self.roles.values():
                try:
                    self.stop_role(role["kind"], role["tag"], suppress=False)
                except (AppError, OSError):
                    role["state"] = "stopping"
                    self.last_error = "stop_request_unavailable"
        self.asr.begin_stop()

    def recover(self):
        with self.lock:
            if self.stopping:
                return False
            for role in self.roles.values():
                if role["owned"].active_count() == 0:
                    role.update(failures=0, retry_at=0)
            self.browser_failures, self.browser_retry = 0, 0
            self.launch_failures.clear()
            self.last_error = ""
            return True

    def drained(self):
        if not self.asr.drained():
            return False
        with self.lock:
            if self.inflight or self.login.busy or self.manual or any(role["owned"].active_count() != 0 for role in self.roles.values()):
                return False
            if self.browser:
                if not self.browser.close(force=True):
                    return False
                self.browser = None
            return True

    def snapshot(self):
        with self.lock:
            roles = {key: {"state": value["state"], "failures": value["failures"],
                "pid": (value.get("worker") or {}).get("pid", 0), "running": value["state"] == "running",
                "collection_health": "not_confirmed"}
                for key, value in self.roles.items()}
            roles.update({key: {"state": "restart_limited" if value["failures"] >= 3 else "failed",
                "failures": value["failures"], "pid": 0, "running": False, "collection_health": "unknown"}
                for key, value in self.launch_failures.items()})
            return {"roles": roles, "manual_writers": len(self.manual), "inflight_requests": self.inflight,
                    "last_error": self.last_error, "stopping": self.stopping,
                    "suppressed": sorted(self.suppressed), "intent_error": self.intent_error,
                    "asr": self.asr.snapshot()}


def create_board(context, manager, owner):
    import assist_board_server as board
    import anchor_roster
    import anchor_manager
    from http.server import ThreadingHTTPServer
    from backfill_tasks import TaskStore
    from local_access import LocalAccess
    from scripts.local_agent_roster import AgentRoster
    from scripts.material_common import json_object
    from scripts.local_material_api import MaterialAPI, MAX_BODY_BYTES, ROUTES, error_body
    from scripts.notification_settings import NotificationSettingsAPI
    anchor_roster.ROSTER_PATH = Path(context["roster"])
    anchor_manager.DATA, anchor_manager.ROOT = Path(context["data"]), Path(context["root"])
    anchor_manager.PY = Path(context["python"])
    anchor_manager.configure_customer(manager)
    class LocalStore(board.Store):
        _live_roster = board._roster_transaction(board.Store._live_roster)
    store = LocalStore(context["data"], roster_path=context["roster"])
    access = LocalAccess(context["instance_id"] + ":" + str(context["port"]))
    materials = MaterialAPI(context, stopping=lambda: manager.stopping)
    notifications = NotificationSettingsAPI(context["config"], stopping=lambda: manager.stopping)
    agent_roster = AgentRoster(context, manager)
    broadcaster = board.broadcast.Broadcaster(store.snapshot, interval=board.SSE_INTERVAL,
        ping_every=board.PING_EVERY, feed_fn=store.take_new_danmu)

    class Handler(board.Handler):
        config_path = context["config"]
        roster_path = context["roster"]
        dist_dir = context["dist"]
        users_path = str(Path(context["data"]) / "board_users.json")
        html_path = str(Path(context["root"]) / "scripts/assist_board.html")
        started_at = time.time()
        auth_db = None
        throttle = None

        require_dist = True
        response_headers = {"X-Frame-Options": "DENY", "Content-Security-Policy": "frame-ancestors 'none'",
                            "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"}

        def _auth_user(self):
            return "本机用户" if access.authenticated(self) else None

        def _csrf_ok(self):
            return access.source_ok(self) and access.write_allowed(self)

        def _bootstrap(self):
            self._request_body()  # Keep the existing bounded body/transport rules.
            body, cookie = access.bootstrap(self)
            return self._json(200, body, {"Set-Cookie": cookie})

        def _local_request(self):
            if not access.source_ok(self):
                return self._reject_json(403, {"code": "local_origin", "error": "仅允许本机同源访问。"})
            path = self.path.split("?", 1)[0]
            get = self.command == "GET"
            if path == "/legacy" or path.startswith("/legacy/"):
                return self._reject_json(410, {"error": "本地模式请使用新版看板。"})
            if path in ("/api/login", "/api/logout", "/api/passwd"):
                return self._reject_json(404, {"error": "本地模式无需看板账号密码。"})
            if path == "/api/access" and get:
                return self._json(200, {"mode": "local"})
            if path == "/api/local/session" and self.command == "POST":
                return self._mutation(self._bootstrap)
            dispatch = getattr(super(), "do_" + self.command, self._unsupported)
            if get and (path == "/api/health" or not board.api_path(path)):
                return dispatch() if path == "/api/health" or board.static_path(path) else self._serve_index()
            # Even a GET can reconcile a durable task. Never hold the shutdown
            # counter for the long-lived SSE reader.
            mutation = not get or path == "/api/review/backfill"
            if not access.authenticated(self):
                return self._reject_json(401, {"code": "local_session_required", "error": "本地会话已失效，请重新连接。"})
            if mutation and not access.write_allowed(self):
                return self._reject_json(403, {"code": "local_token_required", "error": "操作凭证已失效，请重新连接后再次操作。"})
            if path == "/api/me" and get:
                return self._json(200, {"mode": "local", "user": "本机用户", "role": "local"})
            if path == "/api/agent/anchors":
                if self.command != "POST" or self.path != path:
                    return self._reject_json(405, {"ok": False, "code": "invalid_request"})
                dispatch = self._agent_anchors
            elif path in self._operations:
                handler, rejected = self._operations[path]
                if not get and self.command != "POST":
                    return self._reject_json(405, rejected)
                dispatch = partial(handler, self)
            elif path == "/api/materials" or path.startswith("/api/materials/"):
                if path != "/api/materials/refresh" or self.command != "POST":
                    return self._materials()
                dispatch = self._materials
            return self._mutation(dispatch) if mutation else dispatch()

        def _agent_anchors(self):
            invalid = {"ok": False, "code": "invalid_request", "data": {}}
            def post(raw):
                try:
                    body = json_object(raw, 16384)
                except (ValueError, UnicodeError, RecursionError):
                    return 400, invalid
                return agent_roster.post(body)
            return self._bounded_post(16384, self._request_body, post, invalid)

        def _materials(self):
            path, _, query = self.path.partition("?")
            if path not in ROUTES:
                return self._reject_json(404, error_body("material_route_not_found"))
            if self.command == "GET" and path != "/api/materials/refresh":
                return self._json(*materials.get(path, query))
            if self.command != "POST" or path != "/api/materials/refresh":
                return self._reject_json(405, error_body("material_method_not_allowed"))
            return self._bounded_post(MAX_BODY_BYTES, self._request_body, partial(materials.post, query),
                                      error_body("invalid_refresh_request"))

        def _notifications(self):
            if self.command == "GET":
                return self._json(*notifications.get())
            return self._bounded_post(16384, self._read_json, notifications.post,
                                      {"ok": False, "code": "invalid_request", "delivered": False}, 400)

        def _bounded_post(self, limit, read, post, invalid, transport_error=None):
            try:
                if self._declared_length() > limit:
                    return self._reject_json(413, invalid)
                body = read()
            except board.RequestBodyError as error:
                return self._reject_json(transport_error or error.code, invalid)
            return self._json(*post(body))

        def _status_action(self, service, unavailable, action):
            if service is None:
                return self._reject_json(503, unavailable)
            if self.command == "GET":
                return self._json(200, {"ok": True, "status": service.snapshot()})
            return action(service, self._read_json())

        def _asr_action(self, lane, body):
            if body == {"action": "retry"}:
                return self._json(200, lane.retry())
            if (isinstance(body, dict) and set(body) == {"action", "limit"} and body["action"] == "set_limit"
                    and type(body["limit"]) is int and body["limit"] in asr_capacity.LIMITS):
                try:
                    result = lane.set_limit(body["limit"])
                except (OSError, ValueError):
                    return self._reject_json(503, {"code": "asr_limit_unavailable", "error": "转写并发上限暂时无法保存。"})
                return self._json(200, result)
            return self._reject_json(400, {"code": "invalid_asr_action", "error": "转写操作或并发上限无效。"})

        def _login_action(self, guide, body):
            if (not isinstance(body, dict) or set(body) - {"action", "tag"}
                    or body.get("action") not in ("prepare", "open", "check")
                    or body["action"] != "check" and "tag" in body):
                return self._reject_json(400, {"code": "invalid_login_action", "error": "登录辅助参数无效。"})
            action, entry, tag = body["action"], None, body.get("tag", "")
            if tag != "":
                from local_context import validate_role_tag
                try:
                    validate_role_tag(tag)
                except ValueError:
                    return self._reject_json(400, {"code": "invalid_login_target", "error": "请选择已登记的主播。"})
                try:
                    rows = [row for row in self._roster()["anchors"] if row.get("tag") == tag]
                    uid = anchor_roster.stored_uid(rows[0]) if len(rows) == 1 else None
                    if not uid:
                        return self._reject_json(400, {"code": "invalid_login_target", "error": "所选主播尚无可检查的抖音通道。"})
                    entry = {"tag": tag, "sec_uid": uid}
                except (OSError, ValueError, TypeError, KeyError):
                    return self._reject_json(503, {"code": "roster_unavailable", "error": "主播名册暂不可读，请重新确认。"})
            return self._json(200, guide.request(action, entry))

        _operations = {
            "/api/browser-login": (lambda self: self._status_action(getattr(manager, "login", None),
                {"code": "login_guide_unavailable", "error": "本实例登录辅助尚不可用。"}, self._login_action),
                {"error": "不支持此登录辅助操作。"}),
            "/api/asr": (lambda self: self._status_action(getattr(manager, "asr", None),
                {"code": "asr_unavailable", "error": "本实例转写状态尚不可用。"}, self._asr_action),
                {"error": "不支持此转写操作。"}),
            "/api/notifications/feishu": (_notifications, {"code": "invalid_request", "error": "不支持此通知操作。"}),
        }

        def _health(self):
            return dict(super()._health(), instance_id=context["instance_id"], owner=owner)

        def _backfill_store(self):
            return TaskStore(context["config"], context["data"], python_exe=context["python"], spawn=manager.spawn_manual)

        def _test_provider(self, body):
            return board.board_llm.test_provider_connection(context["config"], context["data"], body,
                application_guard=lambda: not manager.stopping)

        @board._roster_transaction
        def _roster(self):
            return anchor_roster.load(self.roster_path)

        def _mutation(self, callback):
            with manager.lock:
                if manager.stopping:
                    if self.path.partition("?")[0] == "/api/materials/refresh":
                        return self._reject_json(503, error_body("materials_stopping"))
                    return self._reject_json(503, {"error": "应用正在停止，请等待写入任务收尾。"})
                manager.inflight += 1
            try:
                return callback()
            except board.RequestBodyError as error:
                return self._reject_json(error.code, {"error": error.message})
            finally:
                with manager.lock:
                    manager.inflight -= 1

        def _unsupported(self):
            return self._json(405, {"error": "method not allowed"})

        do_GET = do_POST = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _local_request

    Handler.store, Handler.broadcaster = store, broadcaster

    class ExclusiveServer(ThreadingHTTPServer):
        allow_reuse_address = False
        daemon_threads = True
        def server_bind(self):
            if os.name == "nt":
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()

    server = ExclusiveServer(("127.0.0.1", context["port"]), Handler)
    server.materials = materials
    broadcaster.start()
    threading.Thread(target=store.poll_loop, daemon=True, name="local-board-data").start()
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .1}, daemon=True)
    thread.start()
    return server, thread, broadcaster


def supervise(context):
    import anchor_roster
    directory = runtime_dir(context)
    directory.mkdir(parents=True, exist_ok=True)
    if sys.stdout is None:
        sys.stdout = (directory / "app.log").open("a", encoding="utf-8", buffering=1)
    if sys.stderr is None:
        sys.stderr = (directory / "app.log").open("a", encoding="utf-8", buffering=1)
    guard = FileLock(directory / "run")
    if not guard.acquire(blocking=False):
        return 3
    owner = process_identity(os.getpid())
    if owner["state"] != "alive":
        guard.release()
        return 4
    manager = RoleManager(context)
    agent_start = os.environ.pop("DY_LOCAL_AGENT_START", "") == "1"
    server = thread = broadcaster = None
    nonce = os.environ.get("DY_LOCAL_LAUNCH_NONCE", "")
    def close_board():
        nonlocal server
        if server is not None:
            server.shutdown()
            server.server_close()
            server = None
        if broadcaster is not None:
            broadcaster.stop()

    def publish(state=None, error="", error_type="", dependency=""):
        snapshot = manager.snapshot()
        if state is None:
            unhealthy = {"failed", "draining", "restart_limited", "identity_unknown"}
            if snapshot["stopping"]:
                state = "stopping"
            elif (snapshot["intent_error"] or snapshot["last_error"]
                  or any(role["state"] in unhealthy for role in snapshot["roles"].values())):
                state = "degraded"
            else:
                state = "running" if snapshot["roles"] else "waiting"
        atomic_json(directory / "instance.json", dict(snapshot, schema=1, owner=owner,
            instance_id=context["instance_id"], context=context, launch_nonce=nonce, updated_at=time.time(),
            state=state, ok=state in ("waiting", "running", "stopped"), error=error, error_type=error_type,
            dependency=dependency, board_ready=server is not None))
    try:
        atomic_json(directory / "context.json", context)
        bind_customer_context(context, directory / "context.json")
        from scripts.local_context import activate_customer_environment
        activate_customer_environment(context)
        publish("starting")
        _config, roster = check_configuration(context)
        server, thread, broadcaster = create_board(context, manager, owner)
        last_recover = None
        while True:
            request = read_json(directory / "control.json", {})
            if request.get("instance_id") == context["instance_id"] and request.get("owner") == owner:
                if request.get("action") == "stop":
                    manager.begin_stop()
                elif request.get("action") == "recover" and request.get("nonce") != last_recover:
                    manager.recover()
                    last_recover = request.get("nonce")
            # A mode change must not be undone by a previously sampled roster.
            # Writers take the same reentrant lock before manager.lock.
            with anchor_roster.transaction(context["roster"]):
                try:
                    _config, roster = check_configuration(context)
                    manager.last_error = ""
                except AppError as error:
                    manager.last_error = str(error)
                    # Bad/missing state cannot authorize new work; stop current roles.
                    roster = {"anchors": []}
                if agent_start:
                    # The native signal and actual start can be separated by
                    # seconds. Recheck the exact roster about to be resumed.
                    from scripts.local_agent_roster import start_block_reason
                    if manager.last_error or manager.intent_error:
                        raise AppError("role_intent_unavailable")
                    reason = start_block_reason(context, roster, manager.suppressed)
                    if reason:
                        raise AppError(reason)
                    agent_start = False
                manager.tick(roster)
            if manager.stopping and manager.drained():
                close_board()
                thread.join(2)
                publish("stopped")
                return 0
            if not thread.is_alive():
                manager.begin_stop()
                manager.last_error = "board_thread_exited"
            publish()
            time.sleep(.2)
    except (KeyboardInterrupt, Exception) as error:
        manager.begin_stop()
        # Keep this process and all ownership evidence while writers drain.
        while not manager.drained():
            try:
                manager.tick({"anchors": []})
            except (AppError, OSError):
                manager.last_error = "stop_request_unavailable"
            try:
                publish("stopping", "startup_failed" if server is None else "application_error", type(error).__name__)
            except (AppError, OSError):
                pass  # Retain Job handles and writers even when state storage fails.
            time.sleep(.2)
        close_board()
        publish("error", str(error) if isinstance(error, AppError) else "dependency_missing" if isinstance(error, ModuleNotFoundError) else "startup_failed",
                type(error).__name__, (error.name or "") if isinstance(error, ModuleNotFoundError) else "")
        return 1
    finally:
        guard.release()


def start(context, *, wait=15.0):
    directory = runtime_dir(context)
    directory.mkdir(parents=True, exist_ok=True)
    with FileLock(directory / "commands"):
        current = status(context)
        if current["state"] in ("instance_conflict", "instance_context_conflict", "identity_unknown", "board_identity_unavailable", "stale_instance"):
            if current.get("process_state") != "reused":
                return dict(current, ok=False)
            # A different creation identity proves the old supervisor exited.
            # It grants no ownership of the reused PID: only lock/port checks
            # below may admit a newly spawned application.
        if current.get("process_state") == "alive":
            if current["state"] == "stopped":
                return dict(current, ok=False, state="stopping")
            return current
        guard = FileLock(directory / "run")
        if not guard.acquire(blocking=False):
            deadline = time.monotonic() + 2.0
            while current.get("process_state") in ("dead", "reused") and time.monotonic() < deadline:
                time.sleep(.02)
                if guard.acquire(blocking=False):
                    break
            else:
                return {"ok": False, "state": "starting_or_identity_unknown"}
        guard.release()
        check_configuration(context)
        endpoint = listener_pid(context["port"])
        if endpoint["state"] != "vacant":
            return {"ok": False, "state": "port_conflict" if endpoint["state"] == "listening" else "port_state_unavailable"}
        nonce = secrets.token_hex(24)
        command = installed_launcher_command(context)
        if command is None:
            command = [context["python"], "-B", str(ROOT / "scripts/local_app.py"), "run", *launcher_arguments(context)]
        env = dict(installed_child_environment(context), DY_LOCAL_LAUNCH_NONCE=nonce, PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
        with (directory / "app.log").open("ab", buffering=0) as output:
            try:
                proc = subprocess.Popen(command, cwd=context["root"], env=env, stdin=subprocess.DEVNULL,
                    stdout=output, stderr=output, close_fds=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
            except OSError:
                return {"ok": False, "state": "python_unavailable" if command[0] == context["python"] else "launcher_unavailable"}
        launched = process_identity(proc.pid)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            current = status(context)
            owner = current.get("owner", {})
            if (current.get("launch_nonce") == nonce and process_fact(owner) == "alive"
                    and (owner.get("pid") == proc.pid or process_parent_pid(owner.get("pid", 0)) == proc.pid)
                    and launched["state"] == "alive" and owner["created"] >= launched["created"]):
                if current.get("board_ready") or current.get("state") == "error":
                    return current
            if proc.poll() is not None:
                return dict(current, ok=False, state="startup_failed")
            time.sleep(.1)
        return {"ok": False, "state": "startup_timeout", "instance_id": context["instance_id"],
                "note": "后台状态待确认；重新查询，不重复创建实例。"}


def control(context, action, *, wait=5.0, expected_run=None):
    directory = runtime_dir(context)
    with FileLock(directory / "commands"):
        current = status(context)
        if expected_run is not None:
            # Only an explicit cooperative stop can be bound to a previously
            # observed run. Never redirect it to a replacement supervisor.
            if (action != "stop" or (current.get("owner"), current.get("launch_nonce")) != expected_run
                    or current.get("process_state") != "alive" or not current.get("board_ready")
                    or current.get("state") not in ("waiting", "running", "degraded", "stopping")):
                return {"ok": False, "state": "runtime_changed"}
            if current.get("stopping") or current["state"] == "stopping":
                return current
        if current.get("process_state") != "alive" or not same_identity(current.get("owner"), process_identity(current["owner"]["pid"])):
            return current if action == "stop" else start(context, wait=wait)
        if action == "recover" and current.get("stopping"):
            return current
        atomic_json(directory / "control.json", {"schema": 1, "action": action,
            "instance_id": context["instance_id"], "owner": current["owner"], "nonce": secrets.token_hex(16)})
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        current = status(context)
        if action == "recover" or current["state"] in ("stopped", "exited", "error"):
            return current
        time.sleep(.1)
    return status(context)


def main(argv=None):
    installed = bootstrap_installed()
    parser = argparse.ArgumentParser(description="客户本地应用启动/停止/状态/恢复与登录后自启")
    parser.add_argument("action", choices=("start", "stop", "status", "recover", "run", "autostart"))
    parser.add_argument("autostart_action", nargs="?", choices=("plan", "status", "enable", "disable"))
    parser.add_argument("--root", default=str(ROOT))
    for name in _CLI_PATHS[1:]:
        parser.add_argument("--" + name)
    parser.add_argument("--port", type=int, default=installed["port"] if installed else 8765)
    parser.add_argument("--cdp-port", type=int, default=installed["cdp_port"] if installed else 29222)
    parser.add_argument("--open", action="store_true", help="本次成功启动后打开看板；后台恢复不打开")
    args = parser.parse_args(argv)
    try:
        context = context_from_args(args)
        if args.action == "run":
            return supervise(context)
        if args.action == "autostart":
            value = autostart_manage(args.autostart_action or "plan", context)
        elif args.action == "start":
            value = start(context)
        elif args.action == "status":
            value = status(context)
        else:
            value = control(context, args.action)
        if args.action == "start" and args.open and value.get("ok") and value.get("board_ready"):
            import webbrowser
            webbrowser.open("http://127.0.0.1:%s/" % context["port"])
        print(json.dumps(value, ensure_ascii=False))
        return 0 if value.get("ok", value.get("state") == "stopped") else 1
    except (AppError, OSError, ValueError) as error:
        print(json.dumps({"ok": False, "state": str(error) if isinstance(error, AppError) else "application_state_unavailable",
                          "error_type": type(error).__name__}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
