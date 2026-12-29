"""Generated data, a private loopback server and fake role starts only."""
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import socket
import sys
import time
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT)]
import anchor_manager
import anchor_roster
import local_app as app
from scripts import local_mcp_bridge as wire, local_mcp_manage as manage


def _port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _forbidden(*args, **kwargs):
    raise AssertionError("test must not launch an application, browser, collector or model")


@pytest.fixture
def context(tmp_path):
    data = tmp_path / "test data"
    data.mkdir()
    config = tmp_path / "config.json"
    config.write_text('{"llm":{"enabled":false,"providers":{}},"rooms":[]}', encoding="utf8")
    roster = tmp_path / "anchors.json"
    anchor_roster.save({"anchors": []}, roster)
    context = app.context_from_args(SimpleNamespace(root=str(ROOT), data=str(data), config=str(config),
        roster=str(roster), dist=str(ROOT / "web/dist"), python=sys.executable, port=_port(), cdp_port=_port()))
    app.atomic_json(app.runtime_dir(context) / "context.json", context)
    return context


def _record(context, **changes):
    value = dict(context=context, schema=1, instance_id=context["instance_id"], state="waiting",
                 board_ready=True, stopping=False, ok=True, owner=app.process_identity(os.getpid()),
                 updated_at=time.time(), launch_nonce="a" * 48)
    value.update(changes)
    app.atomic_json(app.runtime_dir(context) / "instance.json", value)
    return value


@pytest.fixture
def connected(context, monkeypatch):
    if os.name != "nt":
        pytest.skip("Windows listener ownership is required")
    import assist_board_server as board
    for target, names in [(anchor_manager, ("DATA", "ROOT", "PY", "_CUSTOMER_CONTROLLER")),
                          (anchor_roster, ("ROSTER_PATH",))]:
        for name in names:
            monkeypatch.setattr(target, name, getattr(target, name))
    monkeypatch.setattr(board.Store, "poll_loop", lambda self: None)
    manager = app.RoleManager(context, command_builder=_forbidden, spawn=_forbidden)
    monkeypatch.setattr(manager, "_browser_tick", _forbidden)
    monkeypatch.setattr(manager.asr, "tick", _forbidden)
    calls = []
    def fake_start(kind, entry):
        calls.append((kind, entry["tag"]))
        manager.suppressed.discard(kind + ":" + entry["tag"])
        return {"ok": True, "state": "starting"}
    monkeypatch.setattr(manager, "start_role", fake_start)
    server, thread, broadcaster = app.create_board(context, manager, app.process_identity(os.getpid()))
    try:
        _record(context)
        service = manage.ManagementService(context, signal=_forbidden, app=app)
        yield SimpleNamespace(service=service, manager=manager, server=server, starts=calls)
    finally:
        server.shutdown()
        server.server_close()
        broadcaster.stop()
        thread.join(2)


UID = "MS4wLjABAAAA" + "x" * 46


def test_real_board_registration_and_idempotent_explicit_mode_switch(connected):
    service = connected.service
    assert service.app_status()["code"] == "application_online"
    added = service.add(profile="https://www.douyin.com/user/" + UID + "?from=share", name="合成")
    assert added["code"] == "anchor_added"
    row = added["data"]["anchor"]
    assert row["tag"].startswith("anchor_") and row["mode"] == "paused" and not connected.starts
    assert service.add(profile=UID, tag="other")["code"] == "anchor_exists"
    assert service.anchors()["data"]["total"] == 1
    tag = row["tag"]
    target = dict(tag=tag, anchor_id=row["anchor_id"])
    assert service.set_mode(tag=tag, anchor_id="0"*24, mode="watch")["code"] == "anchor_changed"
    assert service.set_mode(**target, mode="record")["code"] == "invalid_request"
    assert not connected.starts
    result = service.set_mode(**target, mode="watch_record")
    assert result["ok"] and result["code"] == "mode_pending"
    assert connected.starts == [("watch", tag), ("record", tag)]
    assert service.add(profile=UID)["data"]["anchor"]["mode"] == "watch_record"
    listing = service.anchors()
    current = listing["data"]["items"][0]
    assert current["mode"] == "watch_record" and current["is_live"] is None
    assert current["record_state"] == "unknown"
    for secret in (UID, "sec_uid", "write_token", "dy_local_", "launch_nonce", "pid", service.context["data"]):
        assert secret not in repr([added, result, listing])
    assert service.set_mode(**target, mode="watch")["ok"]
    assert connected.manager.suppressed == {"record:" + tag}
    assert service.set_mode(**target, mode="paused")["code"] == "mode_set"
    assert connected.manager.suppressed == {"record:" + tag, "watch:" + tag}
    assert not anchor_roster.load(service.context["roster"])["anchors"][0]["enabled"]


def test_real_board_requires_session_and_write_token(connected):
    service = connected.service
    def post(raw, headers):
        conn = HTTPConnection("127.0.0.1", service.context["port"], timeout=3)
        try:
            conn.request("POST", "/api/agent/anchors", body=raw, headers=headers)
            reply = conn.getresponse()
            assert UID.encode() not in reply.read()
            return reply.status
        finally:
            conn.close()
    raw = json.dumps({"action": "add", "profile": UID}).encode()
    assert post(raw, {}) == 401
    assert service.anchors()["ok"]
    headers = {"Cookie": service.bridge._cookie}
    assert post(raw, headers) == 403
    headers["X-Local-Write-Token"] = service.bridge._token
    assert post(raw, dict(headers, Origin="https://example.invalid")) == 403
    assert post(b'{"action":"list","action":"add"}', headers) == 400
    assert post(b'{"action":"delete"}', headers) == 400
    assert post(b'{"action":"set","llm":true}', headers) == 400
    assert post(b' ' * 16385, headers) == 413
    assert service.anchors()["data"]["total"] == 0 and not connected.starts


def test_real_role_receipts_and_pause_with_offline_toy_workers(connected, tmp_path, monkeypatch):
    """Exercise Windows Jobs and durable suppressions. No platform or ASR executable."""
    service, manager = connected.service, connected.manager
    toy = tmp_path / "owned.py"
    toy.write_text("""
import sys, time
sys.path[:0] = [sys.argv[1], sys.argv[1] + '/scripts']
from local_context import load_customer_context, publish_role_ready, customer_stop_requested
context = load_customer_context()
identity = publish_role_ready(context, sys.argv[2], 'demo')
deadline = time.monotonic() + 18
while time.monotonic() < deadline and not customer_stop_requested(context, identity):
    time.sleep(.03)
""", encoding="utf8")
    starts = []
    def builder(kind, entry):
        assert entry["tag"] == "demo" and kind in ("watch", "record")
        return [sys.executable, "-B", str(toy), str(ROOT), kind]
    def only_toy(command, **options):
        assert command == builder(command[-1], {"tag": "demo"})
        starts.append(command[-1])
        return app.OwnedProcess.start(command, **options)
    monkeypatch.setattr(manager, "command_builder", builder)
    monkeypatch.setattr(manager, "spawn", only_toy)
    monkeypatch.setattr(manager, "start_role", app.RoleManager.start_role.__get__(manager))
    monkeypatch.setattr(manager.asr, "tick", lambda: None)
    monkeypatch.setattr(manager, "_browser_tick", lambda _wanted: None)
    def settle(wanted):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            manager.tick(anchor_roster.load(service.context["roster"]))
            if all(role["state"] == ("running" if role["kind"] in wanted else "stopped")
                   for role in manager.roles.values()):
                return
            time.sleep(.05)
        pytest.fail("toy roles did not settle")
    row = service.add(profile=UID, tag="demo")["data"]["anchor"]
    target = {"tag": row["tag"], "anchor_id": row["anchor_id"]}
    try:
        assert service.set_mode(**target, mode="watch_record")["ok"]
        settle({"watch", "record"})
        assert service.set_mode(**target, mode="watch_record")["code"] == "mode_set"
        assert starts == ["watch", "record"]
        item, = service.anchors()["data"]["items"]
        assert all(role["running"] for role in item["roles"].values())
        assert item["is_live"] is None and item["record_state"] == "unknown"
        anchor_roster.update(lambda r: r["anchors"][0].update(llm=True), service.context["roster"])
        assert service.set_mode(**target, mode="watch")["ok"]
        settle({"watch"})
        assert app.load_suppressed(service.context) == {"record:demo"}
        assert service.set_mode(**target, mode="watch_record")["code"] == "llm_permission_present"
        assert service.set_mode(**target, mode="paused")["ok"]
        settle(set())
        assert app.load_suppressed(service.context) == {"record:demo", "watch:demo"}
        assert service.anchors()["data"]["items"][0]["mode"] == "paused"
        assert starts == ["watch", "record"]
    finally:
        manager.begin_stop()
        settle(set())


def test_real_refresh_receipt_reads_shared_data(connected):
    service = connected.service
    data = Path(service.context["data"])
    (data / "danmu_douyin_generated_2026-01-01.jsonl").write_text(
        json.dumps({"ts": 1767268800.0, "type": "danmaku", "text": "hello https://example.invalid"}) + "\n",
        encoding="utf8")
    receipt = service.refresh()
    assert receipt["code"] == "materials_published", receipt
    pair = {key: receipt["data"][key] for key in ("service_id", "request_id")}
    found = service.status(**pair)["data"]["http"]
    assert found["lookup"] == "found" and found["operation"]["state"] == "published"
    assert found["operation"] == receipt["data"]["operation"]
    assert service.groups(view="shared")["data"]["items"][0]["tag"] == "generated"
    chat = service.query(view="shared", stream="danmu")["data"]["items"]
    assert len(chat) == 1 and "hello" in chat[0]["text"] and "example.invalid" not in repr(chat)
    # Canonical is the unredacted transcript series. Only shared has chat rows.
    assert service.query(view="canonical")["data"]["items"] == []


@pytest.mark.parametrize("action", ["add", "refresh"])
def test_lost_reply_is_not_replayed_and_receipt_is_recoverable(connected, monkeypatch, action):
    service = connected.service
    original = service.bridge._exchange
    submissions = []
    def exchange(deadline, method, path, cookie, body, token=None):
        result = original(deadline, method, path, cookie, body, token)
        if token is not None:
            submissions.append(path)
            raise TimeoutError
        return result
    with monkeypatch.context() as patch:
        patch.setattr(service.bridge, "_exchange", exchange)
        result = service.refresh() if action == "refresh" else service.add(profile=UID)
    assert not result["ok"] and len(submissions) == 1
    if action == "add":
        assert result["code"] == "operation_unconfirmed"
        assert service.anchors()["data"]["total"] == 1
    else:
        assert result["code"] == "refresh_unconfirmed"
        assert service.status(**result["data"])["data"]["http"]["lookup"] == "found"


def test_generation_change_blocks_write_before_send(connected, monkeypatch):
    service = connected.service
    original = service.bridge._bootstrap
    def change(*args):
        original(*args)
        _record(service.context, launch_nonce="d" * 48)
    monkeypatch.setattr(service.bridge, "_bootstrap", change)
    assert not service.add(profile=UID)["ok"]
    assert not anchor_roster.load(service.context["roster"])["anchors"]


def test_offline_management_never_automatically_starts(context):
    service = manage.ManagementService(context, signal=_forbidden, app=app)
    assert service.app_status()["code"] == "application_stopped"
    assert service.app_stop("f" * 24)["code"] == "application_stopped"
    for result in (service.anchors(), service.add(profile=UID), service.refresh()):
        assert not result["ok"] and result["code"] == "application_unavailable"
    assert not anchor_roster.load(context["roster"])["anchors"]


def test_read_bridge_never_permits_a_management_request(context):
    bridge = wire.RuntimeBridge(context)
    for path in ("/api/agent/anchors", "/api/materials/refresh", "/api/anchors", "/api/browser-login"):
        with pytest.raises(ValueError, match="http_unavailable"):
            bridge._request(wire._Deadline(time.monotonic), "POST", path)


def test_stop_refuses_different_or_stale_instance_under_lock(connected):
    service = connected.service
    before = service.app_status()["data"]["run_id"]
    first = _record(service.context)
    _record(service.context, launch_nonce="b" * 48)
    assert service.app_stop(before)["code"] == "runtime_changed"
    expected = first["owner"], first["launch_nonce"]
    assert app.control(service.context, "stop", expected_run=expected)["state"] == "runtime_changed"
    _record(service.context, updated_at=time.time() - 30)
    assert app.control(service.context, "stop", expected_run=expected)["state"] == "runtime_changed"
    assert not (app.runtime_dir(service.context) / "control.json").exists()


@pytest.mark.parametrize("post_state,code", [("waiting", "stop_unconfirmed"), ("stopping", "application_pending"),
                                            ("stopped", "application_stopped")])
def test_stop_requires_actual_drain(context, post_state, code):
    value = _record(context, process_state="alive")
    def control(ctx, action, *, expected_run):
        assert ctx == context and action == "stop" and expected_run == (value["owner"], value["launch_nonce"])
        return dict(value, state=post_state)
    fake = SimpleNamespace(status=lambda _: value, control=control)
    service = manage.ManagementService(context, signal=_forbidden, app=fake)
    assert service.app_stop(service.app_status()["data"]["run_id"])["code"] == code


def test_start_preflight_and_no_second_launch(context):
    work = []
    def status(ctx):
        if not work:
            return {"ok": True, "state": "stopped"}
        return _record(ctx, process_state="alive")
    fake = SimpleNamespace(status=status, check_configuration=app.check_configuration,
                           load_suppressed=app.load_suppressed)
    service = manage.ManagementService(context, signal=lambda: work.append(True), app=fake)
    anchor_roster.save({"anchors": [{"tag": "generated", "sec_uid": UID, "llm": True}]}, context["roster"])
    assert service.app_start()["code"] == "llm_permission_present" and not work
    anchor_roster.save({"anchors": []}, context["roster"])
    assert service.app_start()["code"] == service.app_start()["code"] == "application_online"
    assert work == [True]
