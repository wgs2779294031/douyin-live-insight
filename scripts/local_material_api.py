"""Customer HTTP material adapter: bounded reads and synchronous single flight.

The caller's existing mutation/inflight guard owns the whole POST.  This module
does not create execution threads, initialize storage on GET, or persist HTTP
request receipts.  MaterialStore remains the only publisher/CLI lock owner.
"""
from collections import OrderedDict
import copy
import re
import threading
import time
from urllib.parse import parse_qsl
import uuid

from scripts import material_common as common
from scripts.local_materials import CORRUPT_ERRORS, REFRESH_ERRORS, MaterialStore, is_ready, read_status
from scripts.material_query import MaterialQueryError, _filters as validate_filters, _limit


ROUTES = {"/api/materials/status", "/api/materials/groups", "/api/materials/query", "/api/materials/refresh"}
MAX_BODY_BYTES = 512
MAX_QUERY_BYTES = 8192
TERMINAL_LIMIT = 32
_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?\Z")
_SAFE_CODES = (REFRESH_ERRORS - {""}) | {
    "material_build_invalid", "material_busy", "material_diagnostic_unavailable",
    "discovery_capacity", "data_scope_changed", "source_changed_during_build", "source_identity_mismatch",
    "source_line_too_large", "source_record_invalid", "source_time_unconfirmed", "material_refresh_unconfirmed",
    "material_owner_unconfirmed", "material_pointer_invalid", "material_version_invalid", "material_lock_unconfirmed",
    "material_gc_cancel_unconfirmed", "material_unknown_artifact", "materials_unavailable",
}
_CORRUPT = CORRUPT_ERRORS | {"manifest_capacity"}
_CHANGED = {"material_changed", "material_version_changed", "material_scope_changed", "data_scope_changed"}


class MaterialAPIError(ValueError):
    def __init__(self, status, code):
        self.status, self.code = status, code
        super().__init__(code)


def error_body(code):
    messages = {
        "invalid_parameters": "材料请求参数无效。", "invalid_filter": "材料筛选条件无效。",
        "invalid_limit": "每页条数须为1至200的整数。", "invalid_cursor": "材料续页位置无效，请从头读取。",
        "invalid_refresh_request": "更新资料请求须仅包含有效请求UUID。",
        "cursor_expired": "材料版本已变化，请从头读取。", "material_changed": "材料已变化，请从头读取。",
        "material_version_changed": "材料版本已变化，请从头读取。",
        "material_scope_changed": "材料目录身份已变化，暂不可读取。", "data_scope_changed": "材料目录身份已变化，暂不可读取。",
        "materials_not_ready": "尚未建立可读取的材料，请手动更新资料。",
        "materials_unavailable": "本实例材料暂不可用。", "materials_corrupt": "材料凭据或内容未通过核验。",
        "materials_busy": "已有资料更新正在进行；本次新请求未登记或执行。",
        "materials_stopping": "应用正在停止，请只读查询已接纳更新的结果。",
        "material_method_not_allowed": "不支持此材料操作。", "material_route_not_found": "材料接口不存在。",
    }
    return {"ok": False, "code": code, "error": messages.get(code, "本实例材料暂不可用。")}


def _code(value, fallback):
    return value if isinstance(value, str) and value in _SAFE_CODES else fallback


def _query(raw, allowed, *, streams=False):
    try:
        if (not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_QUERY_BYTES
                or re.search(r"%(?![0-9a-fA-F]{2})", raw)):
            raise ValueError
        pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True, max_num_fields=16,
                          encoding="utf-8", errors="strict")
        values = {}
        for key, value in pairs:
            if key not in allowed or not value:
                raise ValueError
            if key == "stream" and streams:
                values.setdefault(key, []).append(value)
                if len(values[key]) > 6:
                    raise ValueError
            elif key in values:
                raise ValueError
            else:
                values[key] = value
        return values
    except (ValueError, UnicodeError):
        raise MaterialAPIError(400, "invalid_parameters") from None


def _filters(route, raw):
    allowed = {"view", "room", "date", "platform", "cursor", "limit"}
    if route == "/api/materials/query":
        allowed.update(("stream", "time_from", "time_until"))
    values = _query(raw, allowed, streams=route.endswith("/query"))
    try:
        validate_filters(values.get("view", "canonical"), values.get("room"), values.get("date"),
                         values.get("platform"), values.get("stream"))
        if "limit" in values:
            if not re.fullmatch(r"[1-9][0-9]{0,2}", values["limit"]):
                raise MaterialAPIError(400, "invalid_limit")
            values["limit"] = _limit(int(values["limit"]))
    except MaterialQueryError as error:
        raise MaterialAPIError(400, error.reason) from None
    if "cursor" in values and (len(values["cursor"]) > 2048 or not values["cursor"].isascii()
                               or not re.fullmatch(r"[A-Za-z0-9_-]+\.[0-9a-f]{64}", values["cursor"])):
        raise MaterialAPIError(400, "invalid_cursor")
    for key in ("time_from", "time_until"):
        if key in values:
            value = values[key]
            if len(value) > 64 or not _NUMBER.fullmatch(value):
                raise MaterialAPIError(400, "invalid_filter")
            number = float(value)
            if not common.finite(number):
                raise MaterialAPIError(400, "invalid_filter")
            values[key] = number
    if "time_from" in values and "time_until" in values and values["time_from"] >= values["time_until"]:
        raise MaterialAPIError(400, "invalid_filter")
    return values


def _request_id(raw):
    try:
        if not isinstance(raw, bytes) or len(raw) > MAX_BODY_BYTES:
            raise ValueError
        value = common.decode(raw)
        if not isinstance(value, dict) or set(value) != {"request_id"} or not common.valid_uuid(value["request_id"]):
            raise ValueError
        return value["request_id"]
    except (ValueError, UnicodeError, RecursionError):
        raise MaterialAPIError(400, "invalid_refresh_request") from None


class MaterialAPI:
    def __init__(self, context, *, stopping=lambda: False, store_factory=None, wall_time=time.time):
        self.service_id = str(uuid.uuid4())
        self._lock, self._active, self._terminal = threading.Lock(), None, OrderedDict()
        self._stopping, self._wall = stopping, wall_time
        try:
            self.store = (store_factory or MaterialStore)(context)
        except Exception:
            self.store = None  # Materials fail locally; the rest of Board stays usable.

    def _now(self):
        try:
            return common.timestamp(self._wall())
        except Exception:
            return None

    @staticmethod
    def _failure(error):
        if isinstance(error, MaterialAPIError):
            return error.status, error.code
        reason = getattr(error, "reason", None)
        if not isinstance(reason, str):
            return 503, "materials_unavailable"
        if reason in {"invalid_filter", "invalid_limit", "invalid_cursor"}:
            return 400, reason
        if reason == "cursor_expired" or reason in _CHANGED:
            return 409, reason
        if reason in _CORRUPT:
            return 503, "materials_corrupt"
        if reason == "materials_not_ready":
            return 404, "materials_not_ready"
        return 503, "materials_unavailable"

    @staticmethod
    def _refresh_status(diagnostic):
        state, error = diagnostic.get("state"), diagnostic.get("error")
        return {"state": state if state in {"success", "failed", "unconfirmed"} else "unconfirmed",
                "version": common.version(diagnostic.get("version")),
                "updated_at": common.timestamp(diagnostic.get("updated_at")),
                "last_success_at": common.timestamp(diagnostic.get("last_success_at")),
                "error": _code(error, "material_refresh_unconfirmed") if error else None,
                "snapshot_stale": diagnostic.get("snapshot_stale") is not False}

    def _receipt(self, request_id=None, service_id=None):
        with self._lock:
            active_id = self._active["request_id"] if self._active else None
            if service_id is not None and service_id != self.service_id:
                return active_id, None, "service_changed"
            if request_id is None:
                result = self._active or (next(reversed(self._terminal.values())) if self._terminal else None)
                return active_id, copy.deepcopy(result), "latest"
            result = self._active if active_id == request_id else self._terminal.get(request_id)
            return active_id, copy.deepcopy(result), "found" if result else "unknown"

    def status(self, request_id=None, service_id=None):
        active, receipt, lookup = self._receipt(request_id, service_id)
        return {"ok": True, "service_id": self.service_id, "active_id": active, "operation": receipt, "lookup": lookup,
                "retention": {"scope": "http_instance", "terminal_limit": TERMINAL_LIMIT, "persistent": False, "ttl_seconds": None},
                "material": read_status(self.store, self._refresh_status, lambda exc: self._failure(exc)[1], check_scope=True),
                "stopping": bool(self._stopping())}

    def get(self, route, raw_query):
        try:
            if route == "/api/materials/status":
                values = _query(raw_query, {"request_id", "service_id"})
                if not common.valid_lookup(values.get("request_id"), values.get("service_id")):
                    raise MaterialAPIError(400, "invalid_parameters")
                return 200, self.status(**values)
            filters = _filters(route, raw_query)
            if not is_ready(self.store, check_scope=True):
                raise MaterialAPIError(404, "materials_not_ready")
            method = self.store.list_groups if route == "/api/materials/groups" else self.store.query
            return 200, method(**filters)
        except Exception as error:
            status, code = self._failure(error)
            return status, error_body(code)

    def _outcome(self, value):
        if not isinstance(value, dict) or value.get("state") not in {"published", "failed", "unconfirmed", "busy"}:
            value = {"state": "unconfirmed"}
        state = value["state"]
        version = common.version(value.get("version"))
        if state == "published" and version is None:
            state = "unconfirmed"
        if state in {"unconfirmed", "busy"}:
            version = None
        code = None if state == "published" else _code(value.get("error"),
                   "material_busy" if state == "busy" else "material_publish_unconfirmed" if state == "unconfirmed" else "material_build_failed")
        return {"state": state, "version": version, "previous": common.version(value.get("previous")), "code": code,
                "warning": _code(value.get("warning"), None), "finished_at": self._now()}

    def post(self, raw_query, raw_body):
        try:
            _query(raw_query, set())
            request_id = _request_id(raw_body)
        except MaterialAPIError as error:
            return error.status, error_body(error.code)
        outcome = {"state": "unconfirmed", "version": None, "previous": None,
                   "code": "material_publish_unconfirmed", "warning": None, "finished_at": None}
        started_at = self._now()
        with self._lock:
            active_id = self._active["request_id"] if self._active else None
            known = active_id == request_id or request_id in self._terminal
            if active_id is not None and not known:
                body = dict(error_body("materials_busy"), service_id=self.service_id, active_id=active_id,
                            request_registered=False)
                return 409, body
            if not known:
                self._active = {"service_id": self.service_id, "request_id": request_id, "state": "running",
                                "version": None, "previous": None, "code": None, "warning": None,
                                "started_at": started_at, "finished_at": None}
        if known:
            return 200, self.status(request_id, self.service_id)
        try:
            value = (self.store.refresh() if self.store is not None else
                     {"state": "failed", "error": "materials_unavailable"})
            outcome = self._outcome(value)
        except BaseException as error:
            # The store stack has unwound before the finally records terminal
            # state. A response/connection failure never owns the work lifetime.
            if not isinstance(error, Exception):
                raise
        finally:
            with self._lock:
                terminal = dict(self._active, **outcome)
                self._terminal[request_id] = terminal
                while len(self._terminal) > TERMINAL_LIMIT:
                    self._terminal.popitem(last=False)
                self._active = None
        return 200, self.status(request_id, self.service_id)
