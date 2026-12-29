"""Synthetic customer roster only. The fake manager has no spawn or browser API."""
import concurrent.futures
import json
from pathlib import Path
import sys
import threading
import time

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT)]
import local_agent_roster as api

UID = "MS4wLjABAAAA" + "x" * 40
OTHER = "MS4wLjABAAAA" + "y" * 40


class FakeManager:
    stopping = intent_error = False

    def __init__(self):
        self.lock = threading.RLock()
        self.roles, self.launch_failures = {}, {}
        self.suppressed = set()
        self.calls = []
        self.results = {}

    def instance_status(self, kind, tag):
        role = self.roles.get(f"{kind}:{tag}", {})
        state = role.get("state", "stopped")
        return dict(state=state, running=state == "running", pid=12345)

    def _apply(self, start, kind, tag):
        key = f"{kind}:{tag}"
        self.calls.append((start, kind, tag))
        if start:
            self.suppressed.discard(key)
        else:
            self.suppressed.add(key)
        state = self.results.get(kind, "running" if start else "stopped")
        self.roles[key] = dict(state=state, worker=dict(pid=12345, created=time.time() - 120))
        return dict(ok=state in ("starting", "running", "stopped"), state=state,
                    pid=12345, error="synthetic private diagnostic")

    def start_role(self, kind, entry):
        assert entry["enabled"] and entry[kind] and not entry["llm"]
        return self._apply(True, kind, entry["tag"])

    def stop_role(self, kind, tag):
        return self._apply(False, kind, tag)


@pytest.fixture
def service(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(api.anchor_manager, "DATA", data)
    context = {"data": str(data), "roster": str(tmp_path / "anchors.json")}
    api.anchor_roster.save({"anchors": []}, context["roster"])
    return api.AgentRoster(context, FakeManager())


def add(service, **fields):
    return service.post(dict(action="add", profile=UID, **fields))[1]["data"]["anchor"]


def change(service, anchor, mode):
    return service.post(dict(action="set", tag=anchor["tag"], anchor_id=anchor["anchor_id"], mode=mode))


def page(service, **fields):
    return service.post(dict(action="list", **fields))[1]["data"]


def test_add_is_offline_paused_stable_and_deduplicated_under_contention(service):
    url = f"https://www.douyin.com/user/{UID}?from=synthetic"
    requests = [dict(action="add", profile=value) for value in (url, UID) * 4]
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        replies = list(pool.map(service.post, requests))
    assert sorted(body["code"] for _, body in replies) == ["anchor_added"] + ["anchor_exists"] * 7
    item, = page(service)["items"]
    assert item["mode"] == "paused" and item["watch"] and not any(item[k] for k in ("record", "enabled", "llm"))
    assert all(body["data"]["anchor"]["anchor_id"] == item["anchor_id"] for _, body in replies)
    assert UID not in json.dumps(replies) and not service.manager.calls
    change(service, item, "watch_record")
    before, calls = service.path.read_bytes(), list(service.manager.calls)
    assert add(service, tag="other", name="other")["mode"] == "watch_record"
    assert service.path.read_bytes() == before and service.manager.calls == calls


@pytest.mark.parametrize("bad", [
    {"action": "delete"}, {"action": "list", "limit": True}, {"action": "list", "offset": -1},
    {"action": "list", "limit": 41}, {"action": "add", "profile": "https://v.douyin.com/short/"},
    {"action": "add", "profile": UID, "llm": True}, {"action": "add", "profile": UID, "tag": "../bad"},
    {"action": "add", "profile": UID, "tag": "one two"}, {"action": "add", "profile": UID, "name": UID},
    {"action": "add", "profile": UID, "name": "a\nb"}, {"action": "add", "profile": UID, "tag": "CoM1"},
    {"action": "add", "profile": UID, "tag": "NUL"}, {"action": "add", "profile": UID, "tag": "con"},
    {"action": "add", "profile": UID, "name": None}, {"action": "set", "mode": "paused", "tag": "a"},
])
def test_reject_unscoped_or_invalid_requests(service, bad):
    before = service.path.read_bytes()
    assert service.post(bad)[0] == 400
    assert service.path.read_bytes() == before and not service.manager.calls


@pytest.mark.parametrize("name", [
    "watch_Example.jsonl", "stream_example.state.json", "audio_EXAMPLE_2026-01-01",
    "danmu_douyin_Example_2026-01-01.jsonl", "speech_example_2026-01-01.jsonl", "room_meta_douyin_example.json",
])
def test_existing_data_is_never_adopted(service, name):
    (service.data / name).mkdir()
    assert service.post(dict(action="add", profile=UID, tag="example"))[1]["code"] == "tag_history_conflict"
    assert not page(service)["items"]


def test_stale_identity_and_colliding_collector_labels(service):
    item = add(service, tag="张_三")
    assert service.post(dict(action="add", profile=OTHER, tag="张_三"))[1]["code"] == "tag_conflict"
    api.anchor_roster.update(lambda r: r["anchors"][0].update(sec_uid=OTHER), service.path)
    assert change(service, item, "paused")[1]["code"] == "anchor_changed"
    api.anchor_roster.update(lambda r: r["anchors"][0].update(tag="张 三"), service.path)
    assert service.post(dict(action="add", profile=UID, tag="张_三"))[1]["code"] == "tag_conflict"
    assert not service.manager.calls


@pytest.mark.parametrize("bad", [None, b'{', b'{"anchors":[null]}', b'{"anchors":[{}]}',
                                 b'{"anchors":[{"tag":"private"}],"anchors":[]}'])
def test_missing_or_broken_roster_never_reseeded(service, bad):
    if bad is None:
        service.path.unlink()
    else:
        service.path.write_bytes(bad)
    assert service.post(dict(action="add", profile=UID))[1]["code"] == "roster_unavailable"
    assert (service.path.read_bytes() if service.path.exists() else None) == bad
    assert not service.manager.calls


def test_exact_modes_and_persisted_suppression_are_independent(service):
    item = add(service, tag="A")
    service.manager.suppressed.update(("watch:A", "record:A", "watch:unrelated"))
    assert change(service, item, "record")[0] == 400
    assert change(service, item, "watch_record")[0] == 200
    assert service.manager.suppressed == {"watch:unrelated"}
    assert change(service, item, "watch")[0] == 200
    watched, = page(service)["items"]
    assert watched["mode"] == "watch" and not watched["record"]
    assert watched["roles"]["record"]["suppressed"] and watched["roles"]["watch"]["running"]
    for _ in range(2):
        assert change(service, item, "paused")[0] == 200
    assert service.manager.suppressed == {"watch:A", "record:A", "watch:unrelated"}
    assert not api.anchor_roster.load(service.path)["anchors"][0]["enabled"]
    service.manager.intent_error = True
    assert change(service, item, "watch")[1]["code"] == "role_intent_unavailable"
    service.manager.stopping = True
    assert change(service, item, "watch")[1]["code"] == "application_stopping"


@pytest.mark.parametrize("scope", ["roster", "entry"])
def test_unknown_customer_fields_survive_without_lossy_rewrite(service, scope):
    item = add(service, tag="A")
    raw = json.loads(service.path.read_bytes())
    target = raw if scope == "roster" else raw["anchors"][0]
    target["extra"] = {"private": True}
    service.path.write_text(json.dumps(raw), encoding="utf-8")
    assert page(service)["items"][0]["tag"] == "A"
    assert change(service, item, "watch")[1]["code"] == "roster_unavailable"
    assert json.loads(service.path.read_bytes()) == raw and not service.manager.calls


def test_refuse_a_write_that_would_make_roster_unreadable(service, monkeypatch):
    before = service.path.read_bytes()
    monkeypatch.setattr(api, "_MAX_DOCUMENT", len(before) + 1)
    assert service.post(dict(action="add", profile=UID))[1]["code"] == "roster_unavailable"
    assert service.path.read_bytes() == before


@pytest.mark.parametrize("gate,flag,reason", [
    ("{}", True, "llm_permission_present"),
    ('{"enabled":false,"tags_on":["example"]}', False, "llm_permission_present"),
    ('{"tags_on":"example"}', False, "llm_state_unavailable"),
    ("{", False, "llm_state_unavailable"),
])
def test_paid_grants_block_start_but_never_pause_or_get_rewritten(service, gate, flag, reason):
    item = add(service, tag="Example")
    api.anchor_roster.update(lambda r: r["anchors"][0].update(enabled=True, llm=flag), service.path)
    path = service.data / api.GATE_FILENAME
    path.write_text(gate, encoding="utf-8")
    assert change(service, item, "watch_record")[1]["code"] == reason
    assert not service.manager.calls
    assert change(service, item, "paused")[0] == 200
    row = api.anchor_roster.load(service.path)["anchors"][0]
    assert row["llm"] == flag and not row["enabled"]
    assert path.read_text(encoding="utf-8") == gate


@pytest.mark.parametrize("gate,flag", [('{"tags_on":["Test"]}', False), ("{}", True), ("{", False)])
def test_stop_recording_retains_only_verified_existing_watch(service, gate, flag):
    item = add(service, tag="Test")
    assert change(service, item, "watch_record")[0] == 200
    watcher = service.manager.roles["watch:Test"]
    watcher["sec_uid"] = UID
    api.anchor_roster.update(lambda r: r["anchors"][0].update(llm=flag), service.path)
    path = service.data / api.GATE_FILENAME
    path.write_text(gate, encoding="utf-8")
    service.manager.calls.clear()
    for _ in range(2):
        status, result = change(service, item, "watch")
        assert status == 200 and result["data"]["results"] == {"watch": "running", "record": "stopped"}
        assert service.manager.roles["watch:Test"] is watcher
    assert service.manager.calls == [(False, "record", "Test")] * 2
    assert service.manager.suppressed == {"record:Test"}
    assert path.read_text(encoding="utf-8") == gate
    assert change(service, item, "watch_record")[0] == 409
    assert not api.anchor_roster.load(service.path)["anchors"][0]["record"]


@pytest.mark.parametrize("case", ["suppressed", "stopped", "unverified"])
def test_existing_paid_watch_is_never_resumed_by_stop_shortcut(service, case):
    item = add(service, tag="Test")
    assert change(service, item, "watch_record")[0] == 200
    watcher = service.manager.roles["watch:Test"]
    if case != "unverified":
        watcher["sec_uid"] = UID
    if case == "suppressed":
        service.manager.suppressed.add("watch:Test")
    if case == "stopped":
        watcher["state"] = "stopped"
    (service.data / api.GATE_FILENAME).write_text('{"tags_on":["Test"]}', encoding="utf-8")
    service.manager.calls.clear()
    assert change(service, item, "watch")[1]["code"] == "llm_permission_present"
    assert not service.manager.calls
    assert change(service, item, "paused")[0] == 200


def test_old_llm_grant_or_role_cannot_follow_reused_tag(service):
    (service.data / api.GATE_FILENAME).write_text('{"tags_off":["Example"]}', encoding="utf-8")
    service.manager.suppressed.add("watch:Another")
    for tag in ("example", "Another"):
        assert service.post(dict(action="add", profile=UID, tag=tag))[1]["code"] == "tag_history_conflict"


def test_in_flight_and_failed_role_changes_do_not_claim_success(service):
    item = add(service, tag="A")
    service.manager.results["watch"] = "starting"
    assert change(service, item, "watch")[0] == 202
    service.manager.results["record"] = "dependency_missing"
    http, result = change(service, item, "watch_record")
    assert http == 409 and not result["ok"] and result["code"] == "role_change_incomplete"
    assert result["data"]["anchor"]["mode"] == "watch_record"
    assert result["data"]["results"]["record"] == "dependency_missing"
    assert "private" not in json.dumps(result) and "pid" not in json.dumps(result)
    service.manager.results = {"watch": "stopping"}
    assert change(service, item, "paused")[0] == 202


def test_pagination_preserves_legacy_mode_and_limits_output(service):
    rows = [dict(tag="名" * 38 + str(i), name="🌠" * 200, sec_uid=UID + str(i), note="private",
                 watch=False, record=True) for i in range(41)]
    api.anchor_roster.save({"anchors": rows}, service.path)
    data = page(service, limit=40)
    assert data["total"] == 41 and data["next_offset"] == 40 and len(data["items"]) == 40
    assert page(service, offset=40)["items"][0]["mode"] == "record"
    assert len(json.dumps(data)) < 65536 and "private" not in json.dumps(data) and UID not in json.dumps(data)


def test_only_fresh_matching_evidence_confirms_live_and_audio(service, monkeypatch):
    item = add(service, tag="A")
    change(service, item, "watch_record")
    assert page(service)["items"][0]["is_live"] is None
    now = time.time()
    created = service.manager.roles["record:A"]["worker"]["created"]
    monkeypatch.setattr(api.anchor_manager, "process_create_time", lambda pid: created)
    watch = service.data / "watch_A.jsonl"
    row = dict(ts=now - 2, live_status=1, web_rid="test", room_id_str="session", is_live=True)
    watch.write_text(json.dumps(row) + "\n", encoding="utf-8")
    progress = dict(schema=1, pid=12345, process_created_at=created, updated_at=now,
                    web_rid="test", session_id="session", last_valid_audio_at=now - 1, valid_audio_packets=2)
    target = service.data / "stream_A.progress.json"
    target.write_text(json.dumps(progress), encoding="utf-8")
    current, = page(service)["items"]
    assert current["is_live"] is True and current["record_state"] == "recent_audio"
    assert "12345" not in json.dumps(current) and "session" not in json.dumps(current)
    target.write_text(json.dumps(dict(progress, session_id="different")), encoding="utf-8")
    assert page(service)["items"][0]["record_state"] == "unknown"
    watch.write_text(json.dumps(dict(row, ts=now - 5000)) + "\n", encoding="utf-8")
    assert page(service)["items"][0]["is_live"] is None


def test_same_label_changed_on_board_cannot_transfer_active_evidence(service):
    item = add(service, tag="A")
    change(service, item, "watch_record")
    for role in service.manager.roles.values():
        role["sec_uid"] = UID
    api.anchor_roster.update(lambda r: r["anchors"][0].update(sec_uid=OTHER), service.path)
    replacement, = page(service)["items"]
    assert replacement["anchor_id"] != item["anchor_id"]
    assert not replacement["roles"]["watch"]["running"]
    assert replacement["roles"]["watch"]["state"] == "identity_unverified"
    assert change(service, replacement, "watch")[1]["code"] == "anchor_changed"
    assert change(service, replacement, "paused")[0] == 200


def test_malformed_name_cannot_be_stringified_into_output(service):
    row = {"tag": "A", "sec_uid": UID, "name": {"private": "secret"}}
    service.path.write_text(json.dumps({"anchors": [row]}), encoding="utf8")
    status, result = service.post({"action": "list"})
    assert status == 503 and "secret" not in repr(result)


def test_start_guard_respects_suppression_and_rejects_duplicates(service):
    item = add(service, tag="A")
    change(service, item, "watch")
    roster = api.anchor_roster.load(service.path)
    roster["anchors"][0]["llm"] = True
    assert api.start_block_reason(service.context, roster, set()) == "llm_permission_present"
    assert not api.start_block_reason(service.context, roster, {"watch:A"})
    roster["anchors"].append(dict(roster["anchors"][0], tag="B"))
    assert api.start_block_reason(service.context, roster, set()) == "anchor_ambiguous"


@pytest.mark.parametrize("detail,probe,live", [
    ({"error": "blocked"}, "auth_hint", None),
    ({"error": "timeout"}, "channel_hint", None),
    ({"is_live": False, "live_status": 0}, "offline", False),
    ({"is_live": True, "live_status": 1, "web_rid": "demo"}, "live", True),
])
def test_probe_distinguishes_anomaly_from_actual_offline(service, detail, probe, live):
    item = add(service, tag="A")
    change(service, item, "watch")
    watch = service.data / "watch_A.jsonl"
    watch.write_text(json.dumps(dict(ts=time.time() - 1, **detail)) + "\n", encoding="utf8")
    row, = page(service)["items"]
    assert row["probe_state"] == probe and row["is_live"] is live
    assert row["record_state"] == "unknown" and row["record_age_sec"] is None
    assert (row["last_confirmed_probe_at"] is not None) == (live is not None)
    assert row["last_audio_at"] is None


@pytest.mark.parametrize("gap", ["", "damaged\n", "{}\n"])
def test_last_good_probe_never_crosses_an_invalid_record_or_replaces_a_warning(service, gap):
    item = add(service, tag="A")
    change(service, item, "watch")
    now = time.time()
    watch = service.data / "watch_A.jsonl"
    first = json.dumps(dict(ts=now - 2, is_live=False, live_status=0))
    last = json.dumps(dict(ts=now - 1, error="blocked"))
    watch.write_text(first + "\n" + gap + last + "\n", encoding="utf8")
    row, = page(service)["items"]
    assert row["last_confirmed_probe_at"] == (None if gap else now - 2)
    assert row["probe_state"] == "auth_hint" and row["is_live"] is None
