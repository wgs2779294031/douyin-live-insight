"""Explicit customer-local material publication and read-only query facade."""
from contextlib import closing, contextmanager, ExitStack, suppress
from functools import partialmethod
import hashlib
import os
from pathlib import Path
import re
import secrets
import stat
import time
from types import SimpleNamespace

from scripts import audio_cleanup, audio_segments as audio, record_io
from scripts import material_common as common
from scripts.local_context import CONTEXT_PATHS, valid_instance

MaterialError = common.MaterialError
_require = MaterialError.require
_VERSION = common.VERSION
_HEX = re.compile(r"[0-9a-f]{64}\Z")
MAX_TREE_ENTRIES = 16384
MAX_GC_BYTES = 2 * 1024 * 1024 * 1024
REFRESH_ERRORS = {"", "material_build_failed", "material_gc_blocked", "material_publish_unconfirmed",
    "material_capacity", "material_scope_changed", "material_path_unconfirmed", "material_changed",
    "material_file_unconfirmed", "material_unavailable", "material_line_too_large", "material_truncated_line",
    "material_record_invalid", "material_checksum_mismatch", "shared_projection_failed", "evidence_unconfirmed", "material_gc_pending"}


CORRUPT_ERRORS = {"material_record_invalid", "material_checksum_mismatch", "material_pointer_invalid",
    "material_version_invalid", "material_owner_unconfirmed", "material_file_unconfirmed",
    "material_line_too_large", "material_truncated_line", "material_corrupt"}


# Shared public vocabulary. HTTP extends these codes with transport-only errors.
READ_MESSAGES = {
    "invalid_filter": "材料筛选条件无效。", "invalid_limit": "每页条数须为1至200的整数。",
    "invalid_cursor": "材料续页位置无效，请从头读取。", "cursor_expired": "材料版本已变化，请从头读取。",
    "material_changed": "材料已变化，请从头读取。", "material_version_changed": "材料版本已变化，请从头读取。",
    "materials_corrupt": "材料凭据或内容未通过核验。",
}
READ_ERRORS = {
    **dict.fromkeys(("invalid_filter", "invalid_limit", "invalid_cursor"), 400),
    **dict.fromkeys(("cursor_expired", "material_changed", "material_version_changed", "material_scope_changed"), 409),
}


def read_failure(error, *, http=False):
    reason = getattr(error, "reason", None)
    if isinstance(reason, str):
        if reason in READ_ERRORS:
            return READ_ERRORS[reason], reason
        if http and reason in ("data_scope_changed", "materials_not_ready"):
            return (409 if reason == "data_scope_changed" else 404), reason
        if reason in CORRUPT_ERRORS or http and reason == "manifest_capacity":
            return 503, "materials_corrupt"
    return 503, "materials_unavailable"


def _read_checked(path, limit=common.MAX_MANIFEST_BYTES, *, expected_sha=None):
    return common.checked(common.read_json(path, limit, expected_sha=expected_sha))


def _bounded_hash(base, name, limit):
    with common.open_file(base, name) as stream:
        size = common.identity(stream.fileno())["size"]
        _require(size <= limit, "material_capacity")
        digest = hashlib.file_digest(stream, "sha256")
    return digest.hexdigest(), size


def is_ready(store, *, check_scope=False):
    _require(store is not None, "materials_unavailable")
    try:
        info = store.root.lstat()
    except FileNotFoundError:
        store._scope()  # Stat-only DATA binding; no discovery or initialization.
        return False
    _require(stat.S_ISDIR(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 0x400, "material_owner_unconfirmed")
    # Only a checked owner plus absent current counts as not_ready. These
    # create=False/private reads do not create owner, lock, or work dirs.
    with common.guard_directory(store.root):
        if check_scope:
            store._scope()
        try:
            (store.root / "owner.json").lstat()
        except FileNotFoundError:
            raise MaterialError("material_owner_unconfirmed") from None
        owner = store._owner(create=False)
        return store._pointer(owner, missing=True) is not None


def read_status(store, format_refresh, failure_code, *, check_scope=False):
    """Read and finish one snapshot, applying the caller's public error policy."""
    try:
        if is_ready(store, check_scope=check_scope):
            with store.snapshot() as snapshot:
                manifest = snapshot.manifest
                version = common.version(manifest.get("version"))
                _require(version is not None, "material_record_invalid")
                refresh = format_refresh(snapshot.status)
                result = {"state": "ready", "code": None, "version": version,
                          "generated_at": common.timestamp(manifest.get("generated_at")),
                          "verified_at": common.timestamp(manifest.get("verified_at")),
                          "refresh": refresh, "source_freshness": common.FRESHNESS}
                snapshot.finish()
                return result
        code = "materials_not_ready"
    except Exception as error:
        code = failure_code(error)
    state = {"materials_corrupt": "corrupt", "materials_not_ready": "not_ready"}.get(code, "unavailable")
    return {"version": None, "generated_at": None, "verified_at": None, "refresh": None, "state": state, "code": code}


class MaterialStore:
    def __init__(self, context, *, derived_root=None, wall_time=time.time):
        if (not common.has_schema(context) or not valid_instance(context.get("instance_id"))
                or not isinstance(context.get("data"), str) or not isinstance(context.get("root"), str)
                or Path(context.get("root", "")) != Path(__file__).resolve().parents[1]):
            raise MaterialError("customer_context_required")
        self.context, self.instance_id, self.wall = dict(context), context["instance_id"], wall_time
        self.data = common.local_path(context.get("data", ""))
        _require(self.data.parent != self.data, "data_volume_root")
        suffix = hashlib.sha256(self.instance_id.encode()).hexdigest()[:12]
        default = self.data.with_name(self.data.name[:80] + ".materials-" + suffix)
        _require(derived_root is None or isinstance(derived_root, (str, os.PathLike)), "local_path_required")
        self.root = common.local_path(default if derived_root is None else derived_root)
        self._disjoint(self.data)
        _require(self.root.parent == self.data.parent, "material_sibling_required")
        for key in ("profile", "config", "roster"):
            if context.get(key):
                _require(isinstance(context[key], (str, os.PathLike)), "local_path_required")
                self._disjoint(common.local_path(context[key]))
        self.scope = audio.data_scope(self.data)
        self.parent_scope = audio.data_scope(self.data.parent)

    def _disjoint(self, path):
        _require(not self.root.is_relative_to(path) and not path.is_relative_to(self.root), "material_path_overlap")

    def _scope(self):
        _require(audio.data_scope(self.data) == self.scope and audio.data_scope(self.data.parent) == self.parent_scope,
                 "material_scope_changed")

    def _owner(self, *, create=False):
        self._scope()
        if not self.root.exists():
            _require(create, "materials_not_ready")
            self.root.mkdir()
            owner = common.seal({"schema": 1, "kind": "local_materials_owner", "instance_id": self.instance_id,
                "owner_id": secrets.token_hex(16), "cursor_key": secrets.token_hex(32),
                "data_scope": self.scope, "derived_scope": audio.data_scope(self.root)})
            with common.guard_directory(self.root):
                common.write_json(self.root / "owner.json", owner)
                (self.root / "versions").mkdir()
        with common.guard_directory(self.root):
            owner = _read_checked(self.root / "owner.json", 65536)
            if (not common.has_schema(owner, "local_materials_owner")
                    or owner.get("instance_id") != self.instance_id or owner.get("data_scope") != self.scope
                    or owner.get("derived_scope") != audio.data_scope(self.root)
                    or not re.fullmatch(r"[0-9a-f]{32}", str(owner.get("owner_id", "")))
                    or not _HEX.fullmatch(str(owner.get("cursor_key", "")))):
                raise MaterialError("material_owner_unconfirmed")
            if create:
                for name in ("versions", "gc"):
                    path = self.root / name
                    if not path.exists():
                        path.mkdir()
        return owner

    def _pointer(self, owner, *, missing=False):
        path = self.root / "current.json"
        if missing and not path.exists():
            return None
        value = _read_checked(path, 65536)
        if (not self._bound_to_owner(value, "material_current", owner)
                or not _VERSION.fullmatch(str(value.get("version", "")))
                or not _HEX.fullmatch(str(value.get("manifest_sha256", "")))
                or value.get("previous") is not None and not _VERSION.fullmatch(str(value["previous"]))
                or common.timestamp(value.get("generated_at")) is None):
            raise MaterialError("material_pointer_invalid")
        return value

    def _version_owner(self, owner, version):
        _require(_VERSION.fullmatch(version), "material_version_invalid")
        path = self.root / "versions" / version
        value = _read_checked(path / ".owner.json", 65536)
        self._check_version_owner(owner, version, value, audio.data_scope(path))
        return value

    def _sealed_marker(self, owner, pointer):
        marker = self._version_owner(owner, pointer["version"])
        _require(marker.get("phase") == "sealed" and marker.get("manifest_sha256") == pointer["manifest_sha256"],
                 "material_owner_unconfirmed")
        return marker

    def _bound_to_owner(self, value, kind, owner):
        return (common.has_schema(value, kind) and value.get("owner_id") == owner["owner_id"]
                and value.get("data_scope") == self.scope)

    def _check_version_owner(self, owner, version, value, scope):
        common.checked(value)
        if (not self._bound_to_owner(value, "material_version", owner)
                or value.get("version") != version or value.get("version_scope") != scope
                or value.get("layout") != "material-v1" or value.get("phase") not in {"building", "sealed"}
                or value.get("phase") == "sealed" and not _HEX.fullmatch(str(value.get("manifest_sha256", "")))):
            raise MaterialError("material_owner_unconfirmed")

    def _receipt(self, owner, version, scope=None):
        value = _read_checked(self.root / "gc" / (version + ".json"))
        if (not self._bound_to_owner(value, "material_gc", owner)
                or value.get("version") != version or scope is not None and value.get("version_scope") != scope
                or not isinstance(value.get("files"), dict) or not isinstance(value.get("directories"), dict)
                or len(value["files"]) + len(value["directories"]) > MAX_TREE_ENTRIES):
            raise MaterialError("material_owner_unconfirmed")
        self._check_version_owner(owner, version, value.get("version_owner"), value.get("version_scope"))
        for name, digest in value["files"].items():
            if not self._layout(common.relative(name).as_posix(), False) or not _HEX.fullmatch(str(digest)):
                raise MaterialError("material_owner_unconfirmed")
        for name, identity in value["directories"].items():
            if (not self._layout(common.relative(name).as_posix(), True) or not isinstance(identity, dict)
                    or set(identity) != {"dev", "ino"} or any(type(item) is not int for item in identity.values())):
                raise MaterialError("material_owner_unconfirmed")
        return value

    @staticmethod
    def _layout(name, directory):
        if directory:
            return bool(re.fullmatch(r"(?:canonical|exports|exports/数据|exports/数据/[0-9]{4}-[0-9]{2}-[0-9]{2}|exports/\.nas-export-[a-z0-9_]+)", name))
        return (name in {".owner.json", "manifest.json", "catalog.jsonl"}
                or bool(re.fullmatch(r"canonical/[0-9a-f]{24}\.jsonl", name))
                or bool(re.fullmatch(r"exports/数据/[0-9]{4}-[0-9]{2}-[0-9]{2}/(?:douyin|bilibili)_[^/]+\.jsonl", name))
                or bool(re.fullmatch(r"exports/\.nas-export-[a-z0-9_]+/records\.jsonl", name))
                or bool(re.fullmatch(r"(?:tmp[a-z0-9_]{8}|(?:manifest|catalog|\.owner)\.json\.[a-z0-9_]+\.tmp)", name)))

    def _prune(self, owner, version):
        path = self.root / "versions" / version
        with common.directory_chain(self.root, path), ExitStack() as leases:
            receipt_path = self.root / "gc" / (version + ".json")
            receipt = self._receipt(owner, version, audio.data_scope(path)) if receipt_path.exists() else None
            marker = self._version_owner(owner, version) if receipt is None else receipt["version_owner"]
            expected = allowed_dirs = None
            if receipt is not None:
                expected, allowed_dirs = receipt["files"], set(receipt["directories"])
            elif marker.get("phase") == "sealed":
                manifest = _read_checked(path / "manifest.json", expected_sha=marker["manifest_sha256"])
                expected = {entry["path"]: entry["sha256"] for entry in manifest["files"]}
                if manifest.get("catalog") is not None:
                    expected["catalog.jsonl"] = manifest["catalog"]["sha256"]
                expected.update({"manifest.json": marker["manifest_sha256"],
                                 ".owner.json": hashlib.sha256(common.encode(marker)).hexdigest()})
                allowed_dirs = {"canonical", "exports", "exports/数据"}
                for name in expected:
                    allowed_dirs.update(item.as_posix() for item in common.relative(name).parents if item.as_posix() != ".")
            directories, files, pending = {}, [], [path]
            inspected = 0
            while pending:
                parent = pending.pop()
                with common.directory_chain(path, parent), os.scandir(parent) as entries:
                    for entry in entries:
                        inspected += 1
                        _require(inspected <= MAX_TREE_ENTRIES, "material_capacity")
                        leaf = parent / entry.name
                        common.local_path(leaf)
                        info = leaf.lstat()
                        is_dir = stat.S_ISDIR(info.st_mode)
                        name = leaf.relative_to(path).as_posix()
                        allowed = allowed_dirs if is_dir else expected
                        if (not self._layout(name, is_dir) or getattr(info, "st_file_attributes", 0) & 0x400
                                or allowed is not None and name not in allowed):
                            raise MaterialError("material_unknown_artifact")
                        if is_dir:
                            lease = leases.enter_context(common.guard_directory(leaf))
                            held = os.fstat(lease.fd)
                            _require((held.st_dev, held.st_ino) == (info.st_dev, info.st_ino), "material_changed")
                            physical = {"dev": info.st_dev, "ino": info.st_ino}
                            _require(receipt is None or receipt["directories"][name] == physical, "material_changed")
                            directories[name] = physical
                            pending.append(leaf)
                        else:
                            common.identity(leaf)
                            files.append(name)
            # A bounded per-version physical GC receipt survives removal of
            # the in-directory marker. It is not ASR success evidence.
            hashes, hashed_bytes = {}, 0
            for name in files:
                hashes[name], size = _bounded_hash(path, name, min(common.MAX_FILE_BYTES, MAX_GC_BYTES - hashed_bytes))
                hashed_bytes += size
                _require(expected is None or hashes[name] == expected[name], "material_changed")
            if receipt is None:
                receipt = common.seal({"schema": 1, "kind": "material_gc", "version": version,
                    "owner_id": owner["owner_id"], "data_scope": self.scope, "version_scope": audio.data_scope(path),
                    "version_owner": marker, "files": hashes, "directories": directories})
                common.write_json(receipt_path, receipt)
            # Validate the complete layout before any deletion. Owner is last.
            for name in sorted(set(files) - {".owner.json"}):
                common.delete_owned_file(path, name, hashes[name])
            leases.close()
            for name in sorted(directories, key=lambda name: name.count("/"), reverse=True):
                common.delete_empty_directory(path, name, directories[name])
            scope = audio.data_scope(path)
        common.delete_empty_directory(self.root / "versions", version, scope, owner_sha=hashes.get(".owner.json"))
        common.delete_owned_file(self.root / "gc", receipt_path.name, hashlib.sha256(common.encode(receipt)).hexdigest())

    def _gc_receipts(self, owner, kept):
        with common.guard_directory(self.root / "gc"), os.scandir(self.root / "gc") as entries:
            names = [entry.name for entry in entries]
        _require(len(names) <= 3, "material_capacity")
        for name in names:
            _require(re.fullmatch(r"v_[0-9a-f]{32}\.json", name), "material_unknown_artifact")
            version = name[:-5]
            _require(version not in kept, "material_owner_unconfirmed")
            if not (self.root / "versions" / version).exists():
                receipt = self._receipt(owner, version)
                common.delete_owned_file(self.root / "gc", name, hashlib.sha256(common.encode(receipt)).hexdigest())

    def _diagnostic(self, state, version, error="", *, last_success_at=None):
        error = error if isinstance(error, str) and error in REFRESH_ERRORS else "material_build_failed"
        value = common.seal({"schema": 1, "kind": "material_refresh", "data_scope": self.scope,
            "state": state, "version": version, "updated_at": self.wall(), "last_success_at": last_success_at, "error": error})
        common.write_json(self.root / "refresh.json", value, 65536)
        return value

    def _metadata_temps(self):
        # Permanent lock sidecars and unknown user files are never removed.
        with os.scandir(self.root) as entries:
            for inspected, entry in enumerate(entries, 1):
                _require(inspected <= 128, "material_capacity")
                if re.fullmatch(r"(?:owner|current|refresh)\.json\.[a-z0-9_]{8}\.tmp", entry.name):
                    digest, _ = _bounded_hash(self.root, entry.name, 65536)
                    common.delete_owned_file(self.root, entry.name, digest)

    def _validate_built(self, owner, version, path, manifest):
        from scripts.material_query import _manifest
        _manifest(SimpleNamespace(manifest=manifest, cursor_key=bytes.fromhex(owner["cursor_key"])))
        for entry in manifest["files"]:
            relative = common.relative(entry["path"]).as_posix()
            if not self._layout(relative, False) or common.identity(path / relative) != entry["identity"]:
                raise MaterialError("material_changed")
        catalog = manifest.get("catalog")
        if catalog is not None and (catalog.get("path") != "catalog.jsonl"
                or common.identity(path / "catalog.jsonl") != catalog.get("identity")):
            raise MaterialError("material_changed")

    def _acquire_refresh(self):
        # A permanent, never-replaced resource. Exact Windows handle opening
        # refuses reparse points and pins this inode across processes. No mark
        # or deletion is performed on the lock file.
        path = self.root / ".refresh.lock"
        with suppress(FileExistsError), path.open("xb") as stream:
            stream.write(b"0")
            stream.flush()
            os.fsync(stream.fileno())
        guard = audio_cleanup._Guard(path, delete=True)
        try:
            guard.__enter__()
        except OSError as error:
            if getattr(error, "winerror", None) in (32, 33):
                return None
            raise MaterialError("material_lock_unconfirmed") from None
        try:
            _require(common.identity(guard.fd)["size"] == 1 and os.read(guard.fd, 2) == b"0", "material_lock_unconfirmed")
            return guard
        except BaseException:
            guard.close()
            raise

    def refresh(self, *, builder=None):
        if builder is None:
            from scripts.material_facts import build_materials as builder
        with common.guard_directory(self.data.parent), common.guard_directory(self.data):
            owner = self._owner(create=True)
            with common.guard_directory(self.root), common.guard_directory(self.root / "versions"), common.guard_directory(self.root / "gc"):
                lock = self._acquire_refresh()
                if lock is None:
                    return {"state": "busy", "version": None, "error": "material_busy"}
                with closing(lock):
                    return self._refresh_locked(owner, builder)

    def _refresh_locked(self, owner, builder):
        self._scope()
        pointer = self._pointer(owner, missing=True) or {}
        previous = pointer.get("version")
        kept = {item for item in (previous, pointer.get("previous")) if item}
        if previous:
            path = self.root / "versions" / previous
            with common.directory_chain(self.root, path):
                self._sealed_marker(owner, pointer)
                _read_checked(path / "manifest.json", expected_sha=pointer["manifest_sha256"])
        try:
            self._metadata_temps()
            self._gc_receipts(owner, kept)
            versions = sorted(item.name for item in (self.root / "versions").iterdir())
            _require(len(versions) <= 3, "material_capacity")
            for version in versions:
                if version not in kept:
                    self._prune(owner, version)
        except (OSError, ValueError):
            self._diagnostic("failed", previous, "material_gc_blocked")
            return {"state": "failed", "version": previous, "error": "material_gc_blocked"}

        generated = self.wall()
        version = "v_" + secrets.token_hex(16)
        path = self.root / "versions" / version
        path.mkdir()
        marker = common.seal({"schema": 1, "kind": "material_version", "version": version,
            "owner_id": owner["owner_id"], "data_scope": self.scope,
            "version_scope": audio.data_scope(path), "layout": "material-v1", "phase": "building"})
        with common.guard_directory(path):
            common.write_json(path / ".owner.json", marker, 65536)
            last_success = pointer.get("generated_at")
            self._diagnostic("building", previous, last_success_at=last_success)
            try:
                built = builder(self.data, path, material_version=version, generated_at=generated, expected_scope=self.scope)
                self._scope()
                manifest = common.seal(dict(built, schema=1, kind="local_materials", version=version,
                    data_scope=self.scope, generated_at=generated, verified_at=generated,
                    raw_freshness=common.FRESHNESS))
                self._validate_built(owner, version, path, manifest)
                digest = common.write_json(path / "manifest.json", manifest)
                marker = common.seal(dict(record_io.payload(marker), phase="sealed", manifest_sha256=digest))
                common.write_json(path / ".owner.json", marker, 65536)
                current = common.seal({"schema": 1, "kind": "material_current", "owner_id": owner["owner_id"],
                    "data_scope": self.scope, "version": version, "previous": previous,
                    "manifest_sha256": digest, "generated_at": generated})
                if not self._commit_pointer(owner, current):
                    return {"state": "unconfirmed", "version": None, "error": "material_publish_unconfirmed"}
            except Exception as error:
                reason = error.reason if isinstance(error, MaterialError) else "material_build_failed"
                with suppress(OSError, ValueError):
                    self._diagnostic("failed", previous, reason, last_success_at=last_success)
                return {"state": "failed", "version": previous, "error": reason}
            finally:
                self._scope()
        warning = ""
        for retired in kept - {previous}:
            try:
                self._prune(owner, retired)
            except (OSError, ValueError):
                warning = "material_gc_pending"
        try:
            self._diagnostic("success", version, warning, last_success_at=generated)
        except (OSError, ValueError):
            warning = "material_diagnostic_unavailable"
        return {"state": "published", "version": version, "previous": previous, "error": "", "warning": warning}

    def _commit_pointer(self, owner, current):
        """A write error can occur after replace. Distinguish mismatch from unreadable state."""
        try:
            common.write_json(self.root / "current.json", current, 65536)
        except (OSError, ValueError):
            try:
                observed = self._pointer(owner)
            except (OSError, ValueError):
                return False
            _require(observed == current, "material_publish_unconfirmed")
        return True

    @contextmanager
    def snapshot(self):
        with common.guard_directory(self.data.parent), ExitStack() as stack:
            self._scope()
            stack.enter_context(common.guard_directory(self.root))
            owner_identity = common.identity(self.root / "owner.json")
            owner = self._owner()
            _require(common.identity(self.root / "owner.json") == owner_identity, "material_changed")
            pointer = self._pointer(owner)
            path = self.root / "versions" / pointer["version"]
            stack.enter_context(common.directory_chain(self.root, path))
            marker = self._sealed_marker(owner, pointer)
            manifest_identity = common.identity(path / "manifest.json")
            manifest = _read_checked(path / "manifest.json", expected_sha=pointer["manifest_sha256"])
            if (manifest.get("version") != pointer["version"] or manifest.get("data_scope") != self.scope
                    or not common.has_schema(manifest, "local_materials")):
                raise MaterialError("material_record_invalid")
            status = {"state": "unconfirmed", "version": pointer["version"], "updated_at": None,
                      "last_success_at": pointer.get("generated_at"), "error": "material_refresh_unconfirmed", "snapshot_stale": True}
            with suppress(OSError, ValueError):
                diagnostic = _read_checked(self.root / "refresh.json", 65536)
                if (common.has_schema(diagnostic, "material_refresh") and diagnostic.get("data_scope") == self.scope
                        and diagnostic.get("version") == pointer["version"] and diagnostic.get("state") in {"success", "failed"}
                        and common.timestamp(diagnostic.get("updated_at")) is not None
                        and (diagnostic.get("last_success_at") is None or common.timestamp(diagnostic["last_success_at"]) is not None)
                        and isinstance(diagnostic.get("error"), str) and diagnostic["error"] in REFRESH_ERRORS):
                    status.update({key: diagnostic.get(key) for key in common.REFRESH_FIELDS})
                    status["snapshot_stale"] = diagnostic["state"] != "success"
            def finish():
                self._scope()
                _require(common.identity(self.root / "owner.json") == owner_identity, "material_changed")
                latest = self._pointer(owner)
                if latest["version"] != pointer["version"] or latest["manifest_sha256"] != pointer["manifest_sha256"]:
                    raise MaterialError("material_version_changed")
                if self._version_owner(owner, pointer["version"]) != marker or common.identity(path / "manifest.json") != manifest_identity:
                    raise MaterialError("material_changed")
            yield SimpleNamespace(root=path, manifest=manifest, status=status, cursor_key=bytes.fromhex(owner["cursor_key"]), finish=finish)

    def _read(self, action, **filters):
        from scripts import material_query
        with self.snapshot() as snapshot:
            return getattr(material_query, action)(snapshot, **filters)

    query = partialmethod(_read, "query")
    list_groups = partialmethod(_read, "list_groups")


def read_context(path, load):
    """Reject remote paths before resolving them. Pin the file while the loader rereads it."""
    source = common.local_path(path)
    with common.open_file(source.parent, source.name) as stream:
        value = common.json_object(stream.read(65537), 65536)
        for key in CONTEXT_PATHS:
            common.local_path(value.get(key, ""))
        try:
            return load(source)
        except OSError:
            # Loader failures belong to the CLI/MCP startup policy, not the material file guard.
            raise ValueError("customer_context_unavailable") from None


def main(argv=None):
    import argparse
    import json
    from scripts.local_context import load_customer_context
    from scripts.material_query import MaterialQueryError, STREAMS
    parser = argparse.ArgumentParser(description="Explicit local customer materials; reading never refreshes.")
    parser.add_argument("--context", default=os.environ.get("DY_CUSTOMER_CONTEXT"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("refresh", help="Explicitly build and publish local materials")
    for name in ("list", "query"):
        command = commands.add_parser(name)
        command.add_argument("--view", choices=("canonical", "shared"), default="canonical")
        command.add_argument("--room")
        command.add_argument("--date")
        command.add_argument("--platform", choices=("douyin", "bilibili"))
        command.add_argument("--limit", type=int, default=50)
        command.add_argument("--cursor")
        if name == "query":
            command.add_argument("--stream", action="append", choices=STREAMS)
            command.add_argument("--from", dest="time_from", type=float)
            command.add_argument("--until", dest="time_until", type=float)
    options = vars(parser.parse_args(argv))
    source, command = options.pop("context"), options.pop("command")
    try:
        _require(source, "customer_context_required")
        store = MaterialStore(read_context(source, load_customer_context))
        result = store.refresh() if command == "refresh" else getattr(store, "list_groups" if command == "list" else "query")(**options)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return 1 if command == "refresh" and result["state"] != "published" else 0
    except (MaterialError, MaterialQueryError) as error:
        print(json.dumps({"error": error.reason}, ensure_ascii=False))
        return 1
    except (OSError, ValueError, TypeError):
        print(json.dumps({"error": "customer_materials_unavailable"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
