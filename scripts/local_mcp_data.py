"""Read-only MCP domain adapter; no SDK, publisher, lifecycle or file writes."""
import json

from scripts import material_common as common
from scripts.local_context import CONTEXT_PATHS, load_customer_context
from scripts.local_materials import CORRUPT_ERRORS, REFRESH_ERRORS, MaterialStore, is_ready, read_status
from scripts.material_query import _filters, _limit

MAX_PAYLOAD_BYTES = 2 * 1024 * 1024
_MESSAGES = {
    "invalid_context": "需要明确且通过核验的本地客户context。",
    "invalid_arguments": "只读工具参数无效。",
    "invalid_filter": "材料筛选条件无效。", "invalid_limit": "每页条数须为1至200的整数。",
    "invalid_cursor": "材料续页位置无效，请从头读取。", "cursor_expired": "材料版本已变化，请从头读取。",
    "material_changed": "材料已变化，请从头读取。", "material_version_changed": "材料版本已变化，请从头读取。",
    "material_scope_changed": "材料目录身份已变化，当前不可读取。",
    "materials_not_ready": "尚未建立资料；请先在本地复盘页明确更新，MCP不会代为整理。",
    "materials_corrupt": "材料凭据或内容未通过核验。", "materials_unavailable": "材料暂不可读取。",
    "runtime_unavailable": "当前应用或运行回执不可核定，不表示积压为零。",
    "result_too_large": "结果超过MCP输出上限，请降低limit或缩小筛选范围；没有返回截断页。",
    "result_encoding_failed": "结果未能安全序列化，没有返回部分内容。",
}
_DIRECT = {"invalid_filter", "invalid_limit", "invalid_cursor", "cursor_expired", "material_changed",
           "material_version_changed", "material_scope_changed"}
_REFRESH_CODES = REFRESH_ERRORS | {"material_refresh_unconfirmed"}


def error_result(code):
    code = code if code in _MESSAGES else "materials_unavailable"
    return {"ok": False, "code": code, "error": _MESSAGES[code], "data": None, "content_is_untrusted": True}


def _failure(error):
    reason = getattr(error, "reason", None)
    if isinstance(reason, str):
        if reason in _DIRECT:
            return reason
        if reason in CORRUPT_ERRORS:
            return "materials_corrupt"
    return "materials_unavailable"


def bounded_result(value):
    """Measure compact UTF-8 payload without allocating a second large JSON.

    The SDK entry separately measures actual ToolResult and final wire frames.
    Large pages fail as a whole; neither rows nor cursors are silently dropped.
    """
    size = 0
    try:
        encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        for part in encoder.iterencode(value):
            size += len(part.encode("utf-8"))
            if size > MAX_PAYLOAD_BYTES:
                return error_result("result_too_large")
    except (ValueError, TypeError, UnicodeError, OverflowError, RecursionError):
        return error_result("result_encoding_failed")
    return value


def _success(data):
    return bounded_result({"ok": True, "code": None, "error": None, "data": data, "content_is_untrusted": True})


def _refresh_status(diagnostic):
    refresh = {key: diagnostic.get(key) for key in ("state", "version", "updated_at", "last_success_at", "snapshot_stale")}
    error = diagnostic.get("error")
    refresh["error"] = error if error in _REFRESH_CODES else "material_refresh_unconfirmed"
    return refresh


class ReadService:
    def __init__(self, context, *, bridge_factory=None):
        self.context = dict(context)
        self.store = MaterialStore(context)
        if bridge_factory is None:
            from scripts.local_mcp_bridge import RuntimeBridge
            bridge_factory = RuntimeBridge
        self.bridge = bridge_factory(context)

    @classmethod
    def from_context_file(cls, path):
        """Validate an explicit immutable startup input; never activate roles."""
        try:
            source = common.local_path(path)
            # Keep this configured startup file stable while the existing
            # validator rereads it. No original DATA/profile contents are read.
            with common.open_file(source.parent, source.name) as stream:
                raw = stream.read(65537)
                if len(raw) > 65536:
                    raise ValueError
                value = common.decode(raw)
                if not isinstance(value, dict):
                    raise ValueError
                for key in CONTEXT_PATHS:
                    common.local_path(value.get(key, ""))
                context = load_customer_context(source)
            return cls(context)
        except Exception:
            raise common.MaterialError("invalid_context") from None

    def _read(self, operation, cursor, limit, **filters):
        try:
            _filters(**filters)
            _limit(limit)
            if not is_ready(self.store):
                return error_result("materials_not_ready")
            return _success(operation(**filters, cursor=cursor, limit=limit))
        except Exception as error:
            return error_result(_failure(error))

    def groups(self, *, view="canonical", room=None, date=None, platform=None, cursor=None, limit=50):
        return self._read(self.store.list_groups, cursor, limit, view=view, room=room, date=date, platform=platform)

    def query(self, *, view="canonical", room=None, date=None, platform=None, stream=None,
              time_from=None, time_until=None, cursor=None, limit=50):
        return self._read(self.store.query, cursor, limit, view=view, room=room, date=date, platform=platform,
                          stream=stream, time_from=time_from, time_until=time_until)

    def status(self, *, request_id=None, service_id=None):
        if not common.valid_lookup(request_id, service_id):
            return error_result("invalid_arguments")
        # No material read lease spans the runtime HTTP work. These are two
        # observations; neither current version nor timestamps settle a UUID.
        material = read_status(self.store, _refresh_status, _failure)
        try:
            remote = self.bridge.status(request_id=request_id, service_id=service_id)
            runtime, http = remote["runtime"], remote["http"]
        except Exception:
            runtime = {"state": "unknown", "verified": False, "code": "runtime_unavailable", "observed_at": None}
            http = None
        return _success({"schema": 1, "material": material, "runtime": runtime, "http": http,
                         "operation_inference": "only_explicit_http_receipt"})

    def health(self):
        try:
            return _success(self.bridge.health())
        except Exception:
            return error_result("runtime_unavailable")
