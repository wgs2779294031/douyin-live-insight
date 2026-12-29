"""Opt-in management for one installed application, never a generic HTTP or shell tool."""
import hashlib
import json
import os
from pathlib import Path
import re
import time
import uuid

from scripts import local_mcp_bridge as wire
from scripts import douyin_share_profile as share
from scripts.local_agent_diagnostics import diagnose
from scripts.local_mcp_data import ReadService, bounded_result

_MANAGE = "/api/agent/anchors"
_REFRESH = "/api/materials/refresh"
_ACTIVE = {"waiting", "running", "degraded"}
_ERRORS = {
    "invalid_request": "参数无效。请先查看工具说明。",
    **share.MESSAGES,
    "invalid_tag": "标签不能用作本地资料标识。可省略，让应用自动生成。",
    "invalid_name": "显示名无效。可省略，或提供不超过 48 字的简称。",
    "tag_conflict": "标签已属于另一位主播。请列出名册核实，不会覆盖。",
    "tag_history_conflict": "这个标签可能关联旧资料或授权。请改用全新标签。",
    "anchor_not_found": "未找到该主播。请重新列出名册。",
    "anchor_changed": "标签对应的主播已经变化。请重新核实身份。",
    "anchor_ambiguous": "名册有重复身份或标签，需人工核对。",
    "roster_unavailable": "名册不可安全读取或写入。请检查应用和名册状态，不要覆盖。",
    "role_intent_unavailable": "之前的停用记录无法确认。请在本机检查。",
    "role_change_incomplete": "模式可能已保存，部分角色尚未按要求运行。请用 anchors_list 复核。",
    "llm_permission_present": "可能恢复已有的付费分析，本次未执行。若要停录，请本人到看板确认并停止录音。",
    "llm_state_unavailable": "无法核实已有分析授权，本次未执行。若要停录，请本人到看板确认并停止录音。",
    "application_stopping": "应用正在收尾。请稍后查 application_status。",
    "application_unavailable": "未确认本机应用在线。先查 application_status，只在用户要求时启动。",
    "application_unknown": "无法核实本机实例，不能推断应用已停止或继续操作。",
    "runtime_changed": "应用实例已经变化。请重新核实运行状态，不要向新实例重放旧指令。",
    "start_unconfirmed": "启动结果待确认，请稍后查看 application_status，避免重复启动。",
    "stop_unconfirmed": "尚未确认正常退出，请稍后查看 application_status，不要强行结束进程。",
    "operation_unconfirmed": "未能核实操作回执。请先查询实际状态，不要直接重试。",
    "materials_busy": "已有资料整理任务，请先查看 materials_status。",
    "refresh_unconfirmed": "资料更新结果未确认，请用返回的 request_id 和 service_id 查 materials_status。",
    "refresh_failed": "本次未发布新资料。请根据回执排查，旧快照不代表本次成功。",
}


def _result(code, data=None):
    error = _ERRORS.get(code)
    return bounded_result({"ok": error is None, "code": code, "error": error,
                           "data": data, "content_is_untrusted": True})


def operations(strict):
    from typing import Annotated, Literal
    from pydantic import Field

    class Stop(strict):
        run_id: Annotated[str, Field(pattern=r"^[0-9a-f]{24}$")]

    class ListAnchors(strict):
        offset: Annotated[int, Field(ge=0, le=1000000)] = 0
        limit: Annotated[int, Field(ge=1, le=40)] = 20

    class Add(strict):
        profile: Annotated[str, Field(min_length=1, max_length=4096)]
        tag: Annotated[str, Field(min_length=1, max_length=40)] | None = None
        name: Annotated[str, Field(min_length=1, max_length=48)] | None = None

    class SetMode(strict):
        tag: Annotated[str, Field(min_length=1, max_length=40)]
        anchor_id: Annotated[str, Field(pattern=r"^[0-9a-f]{24}$")]
        mode: Literal["paused", "watch", "watch_record"]

    return {
        "application_status": (strict, "app_status", "查看整套应用的运行状态。正常停止前获取当前 run_id。不会启动应用或检查登录。"),
        "application_diagnose": (ListAnchors, "diagnostics", "只读排查应用、每位主播当前状态、北京时间今天的有限开播/录音分片/转写证据、全局转写积压和资料更新时间。按 anchors.next_offset 翻页。today 没有证据不代表漏录，无法证明整场完整、登录失效或某人的转写积压。不会启动或修复应用。"),
        "application_start": (strict, "app_start", "仅应用户明确要求启动整套应用。可能恢复已有监测和录音、转写积压、清理已转写原片并发送已配置的通知。不要因查询或入册而自动启动。"),
        "application_stop": (Stop, "app_stop", "仅应用户明确要求正常停止整套应用。传 application_status 刚返回的 run_id。收尾期间需复查，单个主播暂停请用 anchor_set_mode。"),
        "anchors_list": (ListAnchors, "anchors", "分页查主播、模式、角色、近期直播和录音证据。next_offset 为空时结束。is_live 为空表示未知。状态不证明登录成功或转写完整。"),
        "anchor_add": (Add, "add", "仅按用户明确要求，登记一个抖音个人主页。长链接或完整 sec_uid 本地解析。分享文本含单个 HTTPS v.douyin.com 短链接时，会向抖音请求一次跳转，不携带登录凭据。仅接受唯一的官方个人主页。tag 和 name 可省略。新主播默认暂停，已有主播保留设置。"),
        "anchor_set_mode": (SetMode, "set_mode", "只对已确认的一个主播设置模式。用列表或登记结果中的 tag 和 anchor_id。paused 暂停，watch 只监测，watch_record 监测并录音、本机自动转写。启用会访问平台，需用户明确要求。已录片段可能继续转写。之后查 anchors_list。"),
        "materials_refresh": (strict, "refresh", "更新本机可查询的资料索引，不调用分析模型。未确认时用回执中的 request_id 和 service_id 复查 materials_status，勿重发。"),
    }


def _receipt(action, status, raw):
    """Return only the dedicated roster contract, never a board error or debug body."""
    from scripts.local_agent_roster import _valid_name, _STATES
    states = _STATES | {"unknown"}
    def count(value):
        return type(value) is int and value >= 0

    response = wire._decode(raw)
    code, data = response.get("code"), response.get("data")
    valid = {"add": {"anchor_added", "anchor_exists"}, "set": {"mode_pending", "mode_set"},
             "list": {"anchors_listed"}}
    success = status in (200, 202)
    wire._require(response.get("ok") is success and isinstance(data, dict))
    if not success and code in _ERRORS and code != "role_change_incomplete":
        return _result(code)
    wire._require((success and code in valid[action]) or
                  (status == 409 and action == "set" and code == "role_change_incomplete"))
    if action == "list":
        wire._require(set(data) == {"items", "total", "offset", "limit", "next_offset", "intent_error"}
                      and isinstance(data["items"], list) and type(data["intent_error"]) is bool
                      and count(data["total"]) and count(data["offset"]) and count(data["limit"])
                      and len(data["items"]) <= data["limit"] <= 40
                      and (data["next_offset"] is None or count(data["next_offset"])))
        items = data["items"]
    else:
        wire._require(set(data) == ({"anchor"} if action == "add" else {"anchor", "results"}))
        items = [data["anchor"]]
        if action == "set":
            wire._require(set(data["results"]) == {"watch", "record"}
                          and all(state in states for state in data["results"].values()))
    fields = {"tag", "name", "anchor_id", "mode", "enabled", "watch", "record", "llm", "roles"}
    if action == "list":
        fields.update(("identity_conflict", "is_live", "watch_age_sec", "probe_state", "record_state", "record_age_sec",
                       "last_confirmed_probe_at", "last_audio_at"))
    for item in items:
        wire._require(set(item) == fields and set(item["roles"]) == {"watch", "record"}
                      and _valid_name(item["tag"]) and len(item["tag"]) <= 40
                      and _valid_name(item["name"]) and len(item["name"]) <= 48
                      and re.fullmatch(r"[a-f0-9]{24}", item["anchor_id"])
                      and item["mode"] in ("watch", "record", "watch_record", "paused")
                      and all(type(item[k]) is bool for k in ("enabled", "watch", "record", "llm")))
        for role in item["roles"].values():
            wire._require(set(role) == {"state", "running", "suppressed"} and role["state"] in states
                          and type(role["running"]) is bool and type(role["suppressed"]) is bool)
        if action == "list":
            wire._require(type(item["identity_conflict"]) is bool
                          and (item["is_live"] is None or type(item["is_live"]) is bool)
                          and item["probe_state"] in ("unknown", "stale", "auth_hint", "channel_hint", "live", "offline")
                          and item["record_state"] in ("unknown", "recent_audio")
                          and all(item[k] is None or wire._number(item[k]) is not None
                                  for k in ("last_confirmed_probe_at", "last_audio_at"))
                          and all(item[k] is None or count(item[k]) for k in ("watch_age_sec", "record_age_sec")))
    return _result(code, data)


class AgentBridge(wire.RuntimeBridge):
    """Use only authenticated, instance-pinned loopback requests. Never replay a write."""
    _token = None

    def _bootstrap(self, deadline, generation):
        self._token = super()._bootstrap(deadline, generation).get("write_token")

    def submit(self, action, **params):
        lookup = None
        sent = False
        try:
            wire._require(self._valid)
            deadline = wire._Deadline(self._clock)
            generation = self._attest(deadline)
            if action == "add":
                # Resolve before taking any roster lock. Never forward share
                # text to the board. Recheck the same instance after network I/O.
                from scripts.local_agent_roster import _valid_name, anchor_roster
                if "tag" in params and not anchor_roster.valid_new_tag(params["tag"]):
                    return _result("invalid_tag")
                if "name" in params and (not _valid_name(params["name"]) or len(params["name"]) > 48):
                    return _result("invalid_name")
                try:
                    params["profile"] = share.resolve_anchor_uid(params.get("profile"))
                except share.ShareProfileError as exc:
                    return _result(exc.code)
                deadline = wire._Deadline(self._clock)
                self._verify(deadline, generation)
            if self._cookie_generation != generation or not self._cookie:
                self._bootstrap(deadline, generation)
            if action == "refresh":
                path = _REFRESH
                info = wire._material_http(self._read_target(deadline, generation, "/api/materials/status"))
                if info["stopping"]:
                    return _result("application_stopping")
                if info["active_id"]:
                    return _result("materials_busy", {"service_id": info["service_id"], "request_id": info["active_id"]})
                body = {"request_id": str(uuid.uuid4())}
                lookup = dict(body, service_id=info["service_id"])
            else:
                wire._require(action in ("add", "set", "list"))
                path, body = _MANAGE, dict(params, action=action)
            encoded = json.dumps(body, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
            wire._require(isinstance(self._token, str) and len(encoded) <= 16384)
            current = self._verify(deadline, generation)
            if current.get("stopping") or current["state"] == "stopping":
                return _result("application_stopping")
            sent = True
            status, raw, _ = self._exchange(deadline, "POST", path, True, encoded, self._token)
            self._verify(deadline, generation)
            if status in (401, 403):
                self._cookie = self._token = None
                return _result("application_unavailable")
            if action != "refresh":
                return _receipt(action, status, raw)
            if status == 409 and wire._decode(raw).get("code") == "materials_busy":
                return _result("materials_busy")
            wire._require(status == 200)
            info = wire._material_http(wire._decode(raw))
            op = info["operation"]
            wire._require(info["lookup"] == "found" and op is not None and
                          all(op[key] == value for key, value in lookup.items()))
            outcome = {"published": "materials_published", "running": "materials_updating",
                       "unconfirmed": "refresh_unconfirmed"}.get(op["state"], "refresh_failed")
            return _result(outcome, dict(lookup, operation=op))
        except Exception:
            self._cookie = self._cookie_generation = self._token = None
            if not sent or action == "list":
                return _result("application_unavailable")
            return _result("refresh_unconfirmed" if lookup else "operation_unconfirmed", lookup)


def _run_id(value):
    raw = json.dumps([value["instance_id"], value["owner"], value["launch_nonce"]], sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def _describe(value):
    state = value.get("state")
    live = value.get("process_state") == "alive"
    if state in _ACTIVE and live and value.get("board_ready") is True:
        return _result("application_online", {"state": state, "board_ready": True, "run_id": _run_id(value)})
    if state in ("starting", "stopping") and live:
        return _result("application_pending", {"state": state, "board_ready": False})
    if state == "stopped" and value.get("ok") is True:
        return _result("application_stopped", {"state": "stopped", "board_ready": False})
    if state == "exited" and value.get("process_state") == "dead":
        return _result("application_exited", {"state": "exited", "board_ready": False})
    return _result("application_unknown")


def _start_signal(layout, context_path, handle):
    """Validate the native-only entry. No tool parameter is used as a path or handle."""
    if (os.name != "nt" or not layout or Path(context_path) != layout["context_file"]
            or not re.fullmatch(r"[1-9][0-9]{0,17}", handle)):
        raise ValueError("invalid_management_entry")
    import ctypes
    from ctypes import wintypes
    event = int(handle)
    if not os.get_handle_inheritable(event):
        raise ValueError("invalid_management_entry")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.ResetEvent.argtypes = [wintypes.HANDLE]
    kernel.ResetEvent.restype = wintypes.BOOL
    if not kernel.ResetEvent(event):
        raise ValueError("invalid_management_entry")
    kernel.SetEvent.argtypes = [wintypes.HANDLE]
    kernel.SetEvent.restype = wintypes.BOOL
    def signal():
        if not kernel.SetEvent(event):
            raise OSError("application_start_unavailable")
    return signal


class ManagementService(ReadService):
    def __init__(self, context, *, signal, app, bridge_factory=AgentBridge):
        super().__init__(context, bridge_factory=bridge_factory)
        self._signal, self._app = signal, app

    @classmethod
    def installed(cls, path, layout, handle):
        from scripts.local_context import load_customer_context
        from scripts.local_materials import read_context
        signal = _start_signal(layout, path, handle)
        context = read_context(path, load_customer_context)
        import local_app
        return cls(context, signal=signal, app=local_app)

    def _read(self, operation, cursor, limit, **filters):
        result = super()._read(operation, cursor, limit, **filters)
        if result["code"] == "materials_not_ready":
            result["error"] = "尚未建立复盘资料。用户要求更新时，可在应用运行时调用 materials_refresh。"
        return result

    def anchors(self, **params):
        return self.bridge.submit("list", **params)

    def diagnostics(self, *, offset=0, limit=20):
        before = self.app_status()
        online = before["code"] == "application_online"
        roster = self.anchors(offset=offset, limit=limit) if online else None
        materials = self.status()
        health = self.health() if online else None
        report = diagnose(before, roster, health, materials, time.time(), data=self.context["data"])
        # Do not combine observations from different application lifetimes.
        after = self.app_status()
        if (before["code"] != after["code"] or
                (online and before["data"]["run_id"] != after["data"]["run_id"])):
            return _result("runtime_changed")
        return _result("diagnosis_ready", report)

    def add(self, **params):
        return self.bridge.submit("add", **params)

    def set_mode(self, **params):
        return self.bridge.submit("set", **params)

    def refresh(self):
        return self.bridge.submit("refresh")

    def app_status(self):
        try:
            return _describe(self._app.status(self.context))
        except Exception:
            return _result("application_unknown")

    def app_start(self):
        previous = self.app_status()
        if previous["code"] not in ("application_stopped", "application_exited"):
            if previous["data"] and previous["data"]["state"] == "stopping":
                return _result("application_stopping")
            return previous
        try:
            from scripts.local_agent_roster import start_block_reason
            _, roster = self._app.check_configuration(self.context)
            reason = start_block_reason(self.context, roster, self._app.load_suppressed(self.context))
            if reason:
                return _result(reason)
        except Exception:
            return _result("roster_unavailable")
        try:
            self._signal()
            deadline = time.monotonic() + 16
            while time.monotonic() < deadline:
                result = self.app_status()
                if result["code"] == "application_online":
                    return result
                time.sleep(.15)
        except Exception:
            pass
        return _result("start_unconfirmed")

    def app_stop(self, run_id):
        try:
            current = self._app.status(self.context)
            report = _describe(current)
            if report["code"] != "application_online":
                if report["data"] and report["data"]["state"] == "starting":
                    return _result("stop_unconfirmed")
                return report
            if report["data"]["run_id"] != run_id:
                return _result("runtime_changed")
            expected = current["owner"], current["launch_nonce"]
            result = self._app.control(self.context, "stop", expected_run=expected)
            if result.get("state") == "runtime_changed" or (result.get("owner"), result.get("launch_nonce")) != expected:
                return _result("runtime_changed")
            if result.get("state") in ("stopped", "stopping"):
                return _describe(result)
        except Exception:
            pass
        return _result("stop_unconfirmed")
