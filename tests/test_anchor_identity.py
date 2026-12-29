"""Offline board and Agent registration against one synthetic roster. No worker or HTTP server."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import threading
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT)]
import anchor_roster as roster
import assist_board_server as board
from scripts.local_agent_roster import AgentRoster, GATE_FILENAME, anchor_id, start_block_reason
from scripts.local_context import role_receipt_path


UID, OTHER = ("MS4wLjABAAAA" + c * 40 for c in "xy")


@pytest.fixture
def app(tmp_path, monkeypatch):
    path, data = tmp_path / "anchors.json", tmp_path / "data"
    data.mkdir()
    roster.save({"anchors": []}, path)
    manager = SimpleNamespace(lock=threading.RLock(), stopping=False, intent_error=False,
                              roles={}, launch_failures={}, suppressed=set(),
                              instance_status=lambda *args: {"running": False, "state": "stopped"})
    monkeypatch.setattr(board.anchors_mgr, "_CUSTOMER_CONTROLLER", manager)
    handler = board.Handler.__new__(board.Handler)
    handler.roster_path, handler.store = path, SimpleNamespace(data_dir=data)
    handler._auth_user = lambda: "synthetic"
    handler._json = lambda status, body: (status, body)
    agent = AgentRoster({"roster": path, "data": data}, manager)

    def manual(tag, uid, **settings):
        handler._read_json = lambda: dict(tag=tag, sec_uid=uid, **settings)
        return handler._anchor_add()

    def automated(tag, uid, **settings):
        return agent.post(dict(action="add", tag=tag, profile=uid, **settings))

    return SimpleNamespace(path=path, data=data, gate=data / GATE_FILENAME,
                           manager=manager, handler=handler, agent=agent, manual=manual, automated=automated)


def test_low_level_edit_requires_same_account_and_preserves_unspecified_settings():
    doc = {"anchors": []}
    first = roster.upsert(doc, dict(tag="Alpha", sec_uid=UID, record=True, enabled=False,
                                   note="keep", added_at="2001-01-01"))
    for tag, uid in (("Alpha", OTHER), ("alpha", OTHER), ("Beta", UID)):
        with pytest.raises(roster.IdentityConflict):
            roster.upsert(doc, dict(tag=tag, sec_uid=uid))
        assert doc["anchors"] == [first]
    updated = roster.upsert(doc, dict(tag="Alpha", sec_uid=UID + "?from=share", name="Edited"))
    assert updated == dict(first, name="Edited")


def test_duplicate_registration_preserves_paused_mode_and_manual_grants(app):
    status, result = app.manual("Alpha", UID, name="Original", enabled=False, llm=True, record=True)
    assert status == 200 and json.loads(app.gate.read_bytes())["tags_on"] == ["Alpha"]
    before = app.path.read_bytes(), app.gate.read_bytes()
    for tag in ("Alpha", "ALPHA", "Beta"):
        status, repeated = app.manual(tag, UID, name=tag, watch=True, record=False, llm=False)
        assert status == 200 and repeated["code"] == "anchor_exists"
        assert repeated["anchor"] == result["anchor"]
        assert app.automated(tag, UID)[1]["code"] == "anchor_exists"
    assert before == (app.path.read_bytes(), app.gate.read_bytes())


def test_duplicate_board_post_cannot_enable_agent_registration_or_grant_llm(app):
    assert app.automated("Alpha", UID)[1]["code"] == "anchor_added"
    before = app.path.read_bytes()
    status, repeated = app.manual("Alpha", UID, enabled=True, llm=True, record=True)
    assert status == 200 and not repeated["anchor"]["enabled"]
    assert app.path.read_bytes() == before and not app.gate.exists()


@pytest.mark.parametrize("stored", [UID + "?from=share", "https://www.douyin.com/user/" + UID + "?share=1"])
def test_existing_legacy_alias_and_tracking_parameters_match_without_rewrite(app, stored):
    roster.save({"anchors": [dict(tag="张 三", sec_uid=stored)]}, app.path)
    before = app.path.read_bytes()
    assert app.manual("张_三", OTHER)[1]["code"] == "tag_conflict"
    assert app.manual("Other", UID)[1]["code"] == "anchor_exists"
    assert app.automated("张_三", OTHER)[1]["code"] == "tag_conflict"
    result = app.automated("Other", UID)[1]
    assert result["code"] == "anchor_exists"
    assert result["data"]["anchor"]["anchor_id"] == anchor_id({"tag": "张 三", "sec_uid": UID})
    assert app.path.read_bytes() == before and not app.gate.exists()
    assert app.automated("Other", OTHER)[0] == 200
    assert roster.load(app.path)["anchors"][0]["sec_uid"] == stored


def test_legacy_id_is_canonical_for_change_and_automatic_resume(app):
    original = UID + "?from=share"
    roster.save({"anchors": [dict(tag="A", sec_uid=original), dict(tag="B", sec_uid=UID)]}, app.path)
    before = app.path.read_bytes()
    doc = roster.load(app.path)
    assert start_block_reason({"data": app.data}, doc, set()) == "anchor_ambiguous"
    change = dict(action="set", tag="A", anchor_id=anchor_id(doc["anchors"][0]), mode="watch")
    assert app.agent.post(change)[1]["code"] == "anchor_ambiguous"
    assert app.path.read_bytes() == before
    doc["anchors"].pop()
    roster.save(doc, app.path)
    seen = []
    app.manager.start_role = lambda kind, row: seen.append(row["sec_uid"]) or dict(ok=True, state="running")
    app.manager.stop_role = lambda kind, tag: dict(ok=True, state="stopped")
    app.manager.instance_status = lambda kind, tag: dict(
        running=kind == "watch", state="running" if kind == "watch" else "stopped")
    assert app.agent.post(change)[0] == 200
    assert seen == [UID] and roster.load(app.path)["anchors"][0]["sec_uid"] == original


def test_same_display_name_does_not_merge_different_accounts(app):
    assert app.automated("First", UID, name="同名")[0] == 200
    assert app.manual("Second", OTHER, name="同名")[0] == 200
    rows = roster.load(app.path)["anchors"]
    assert [(row["tag"], row["sec_uid"]) for row in rows] == [("First", UID), ("Second", OTHER)]


@pytest.mark.parametrize("tag", ["CON", "Nul", "one two", "_trim", "invalid.", ">", "A" * 41])
def test_board_and_agent_reject_unsafe_new_labels(app, tag):
    before = app.path.read_bytes()
    assert app.manual(tag, UID)[0] == app.automated(tag, UID)[0] == 400
    assert app.path.read_bytes() == before and not app.gate.exists()


@pytest.mark.parametrize("history", [
    "watch_Alpha.Beta.config.json", "stream_alpha_beta.progress.json", "watchdog_ALPHA_BETA.pid",
    "_cap/cap_ALPHA_BETA.json", "audio_Alpha_Beta_2026-01-01", "events_douyin_Alpha_Beta_2026-01-01.jsonl",
    "session_ALPHA_BETA_2026-01-01.json", "backfill_Alpha_Beta_2026-01-01.log", "backfill_Alpha_Beta_2026-01-01.pid",
    "watch_receipt", "record_receipt", "aliased_receipt", "watch_suppressed", "record_failure", "old_role",
])
def test_old_evidence_cannot_be_adopted_by_either_route(app, history):
    tag = "Alpha_Beta"
    if history == "aliased_receipt":
        path = role_receipt_path({"data": app.data}, "watch", "ALPHA beta")
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"schema": 1, "role": "watch:ALPHA beta"}), encoding="utf8")
    elif history.endswith("_receipt"):
        path = role_receipt_path({"data": app.data}, history.split("_")[0], tag)
        path.parent.mkdir(parents=True)
        path.touch()
    elif history == "watch_suppressed":
        app.manager.suppressed.add("watch:alpha beta")
    elif history == "record_failure":
        app.manager.launch_failures["record:ALPHA_BETA"] = {}
    elif history == "old_role":
        app.manager.roles["watch:Alpha_Beta"] = {"state": "stopped"}
    else:
        (app.data / history).mkdir(parents=True)
    before = app.path.read_bytes()
    for add in (app.manual, app.automated):
        status, reply = add(tag, UID)
        assert status == 409 and reply["code"] == "tag_history_conflict"
    assert app.path.read_bytes() == before and not app.gate.exists()


def test_deleting_before_first_run_still_reserves_the_label(app, monkeypatch):
    assert app.automated("Alpha", UID)[0] == app.automated("Keep", OTHER)[0] == 200
    monkeypatch.setattr(board.anchors_mgr, "stop_anchor", lambda *args: {"watch": {"ok": True}})
    assert app.handler._anchor_delete({"tag": "Alpha"})[0] == 200
    before = app.path.read_bytes(), app.gate.read_bytes()
    for add in (app.manual, app.automated):
        assert add("ALPHA", OTHER + "x")[1]["code"] == "tag_history_conflict"
    assert before == (app.path.read_bytes(), app.gate.read_bytes())


@pytest.mark.parametrize("gate", [b'{"tags_on":["alpha"]}', b'{"tag_pause_generation":{"Alpha":1}}', b"{"])
def test_manual_add_never_replaces_stale_grant_or_damaged_gate(app, gate):
    app.gate.write_bytes(gate)
    before = app.path.read_bytes()
    assert app.manual("Alpha", UID, llm=True)[0] in (409, 503)
    assert app.path.read_bytes() == before and app.gate.read_bytes() == gate


def test_board_and_agent_racing_for_one_label_only_register_one_account(app):
    with ThreadPoolExecutor(max_workers=2) as pool:
        manual = pool.submit(app.manual, "Alpha", UID)
        automated = pool.submit(app.automated, "alpha", OTHER)
        replies = [manual.result(timeout=10), automated.result(timeout=10)]
    assert sorted((status, reply["code"]) for status, reply in replies) == [
        (200, "anchor_added"), (409, "tag_conflict")]
    row, = roster.load(app.path)["anchors"]
    assert row["sec_uid"] == (UID if replies[0][0] == 200 else OTHER)
