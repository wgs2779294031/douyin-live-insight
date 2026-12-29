"""Agent diagnostics must separate observed activity, intent, and missing evidence."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT)]
from scripts import audio_segments as audio
from scripts.local_agent_diagnostics import _today, diagnose
from scripts.local_mcp_bridge import _asr

NOW = 1800000000


def response(**data):
    return {"ok": True, "data": data}


def anchor(mode="watch_record", probe="live", *, audio=None, watching=True, recording=True, suppressed=False):
    def role(active):
        return {"state": "running" if active else "stopped", "suppressed": suppressed, "running": active}
    return {"tag": "A", "name": "Demo", "mode": mode, "watch": "watch" in mode,
            "record": "record" in mode, "roles": {"watch": role(watching), "record": role(recording)},
            "is_live": {"live": True, "offline": False}.get(probe), "probe_state": probe,
            "watch_age_sec": 5, "last_confirmed_probe_at": NOW - 12,
            "record_state": "recent_audio" if audio else "unknown", "last_audio_at": audio,
            "record_age_sec": 2 if audio else None, "sec_uid": "private_id"}


def observed(row, *, age=3, verified=True, pending=45.5, blocked=0, busy=False):
    snapshot = response(runtime={"verified": True}, material=dict(state="ready", generated_at=NOW - 100,
        refresh={"snapshot_stale": False}, private="private_note"), http={"active_id": "private_id" if busy else None})
    health = response(runtime={"verified": True}, asr=_asr({"ok": True, "status": {
        "state": "processing", "resource_held": True, "verified": verified, "stale": not verified,
        "no_progress": False, "snapshot_at": NOW - age, "generation": "f" * 24,
        "parallel": {"pending_seconds": pending, "debug": "private_data"}, "last_completed_at": NOW - 20,
        "counts": {"pending": 2, "blocked": blocked}, "scan": {"partial": True, "limited": True}}}, NOW))
    return diagnose(dict(code="application_online", **response(state="running", run_id="private_nonce")),
                    response(items=[row], total=3, limit=1, offset=1, next_offset=2, intent_error=False),
                    health, snapshot, NOW)


@pytest.mark.parametrize("row,expected", [
    (anchor(mode="paused", watching=False, recording=False), "paused"),
    (anchor(mode="paused"), "draining"),
    (anchor(mode="record"), "record_only"),
    (anchor(suppressed=True), "watch_suppressed"),
    (anchor(watching=False), "watch_unconfirmed"),
    (anchor(probe="auth_hint"), "verification_hint"),
    (anchor(probe="channel_hint"), "channel_hint"),
    (anchor(probe="stale"), "probe_stale"),
    (anchor(probe="unknown"), "live_unknown"),
    (anchor(probe="offline"), "waiting"),
    (anchor(mode="watch", recording=False), "watch_only"),
    (anchor(recording=False), "record_unconfirmed"),
    (anchor(), "audio_unconfirmed"),
    (anchor(audio=NOW - 2), "recent_audio"),
])
def test_current_observations_never_promise_full_recording_or_claim_an_account_is_locked(row, expected):
    result = observed(row)
    assert result["anchors"]["items"][0]["state"] == expected
    assert result["anchors"]["items"][0]["last_confirmed_probe_at"] == NOW - 12
    assert result["anchors"]["offset"] == 1 and result["anchors"]["next_offset"] == 2
    assert result["platform_login"] == "not_checked" and "private_" not in repr(result)


@pytest.mark.parametrize("mode", ["paused", "watch"])
@pytest.mark.parametrize("state,expected", [
    ("stopping", "draining"), ("draining", "draining"), ("starting", "draining"),
    ("identity_unverified", "stop_unconfirmed"), ("identity_unknown", "stop_unconfirmed"),
])
def test_false_running_flag_does_not_prove_a_worker_stopped(mode, state, expected):
    row = anchor(mode=mode, watching=mode == "watch", recording=False)
    row["roles"]["record"]["state"] = state
    assert observed(row)["anchors"]["items"][0]["state"] == expected


def test_older_materials_and_pending_transcription_are_global_not_an_anchor_diagnosis():
    report = observed(anchor(), blocked=1)
    assert report["transcription"]["pending_seconds"] == 45.5
    assert report["transcription"]["partial"] and report["transcription"]["scope"] == "recent_window_all_rooms"
    assert report["materials"]["transcription_after_snapshot"] is True
    assert report["materials"]["source_coverage"] == "not_rechecked"
    assert any("落后" in f for f in report["findings"]) and any("重试" in f for f in report["findings"])
    assert "pending_seconds" not in report["anchors"]["items"][0]
    refreshing = observed(anchor(), busy=True)
    assert refreshing["materials"]["refresh_active"] and any("不要重复" in f for f in refreshing["findings"])


@pytest.mark.parametrize("options", [{"age": 16}, {"age": -1}, {"verified": False}])
def test_unknown_backlog_is_not_zero_or_a_claim_that_all_work_is_done(options):
    report = observed(anchor(), **options)
    lane = report["transcription"]
    assert not lane["verified"] and lane["pending_seconds"] is None and "counts" not in lane
    assert report["materials"]["transcription_after_snapshot"] is None


@pytest.mark.parametrize("bad", [True, -1, float("inf"), float("nan"), "10", {}, 2**54])
def test_only_bounded_numeric_estimates_survive(bad):
    assert observed(anchor(), pending=bad)["transcription"]["pending_seconds"] is None


def test_unavailable_reads_cannot_be_mistaken_for_an_empty_roster():
    unavailable = {"ok": False, "error": "untrusted diagnostic"}
    report = diagnose(dict(code="application_online", **response(state="degraded")),
                      unavailable, unavailable, unavailable, NOW)
    assert report["anchors"] == {"state": "unavailable", "items": None}
    assert report["materials"]["state"] == "unknown" and "untrusted" not in repr(report)


def _line(**kw):
    return (json.dumps(kw) + "\n").encode()


def test_today_finds_a_committed_segment_after_shutdown_without_reopening_media(tmp_path, monkeypatch):
    # A recording started before midnight and finished just after Beijing midnight.
    midnight = datetime(2026, 11, 26, tzinfo=timezone(timedelta(hours=8))).timestamp()
    local_day = datetime.fromtimestamp(midnight - 20).date().isoformat()
    folder = tmp_path / f"audio_A_{local_day}"
    folder.mkdir()
    n, path = audio.reserve_segment(tmp_path, folder)
    path.write_bytes(b"private_synthetic_audio" * 2)
    audio.publish_closed(tmp_path, folder, path, n, midnight - 20, midnight + 5, tags=8)
    audio.reserve_segment(tmp_path, folder)  # still open
    monkeypatch.setattr(audio, "fingerprint", lambda *_: pytest.fail("must not hash the media"))
    row = anchor(mode="paused", watching=False, recording=False)
    result = _today(tmp_path, row, midnight + 60)
    assert result["state"] == "segment_closed" and result["last_segment_end_at"] == midnight + 5
    assert result["date"] == "2026-11-26" and not result["read_error"]
    speech = tmp_path / f"speech_A_{local_day}.jsonl"
    speech.write_bytes(_line(tag="A", ts=midnight - 1, text="yesterday") +
                       _line(tag="A", ts=midnight + 1, text="private_speech") +
                       _line(tag="A", ts=midnight + 90, text="future") +
                       _line(tag="B", ts=midnight + 12, text="other") +
                       _line(tag="A", ts=midnight + 22, text="partial").rstrip())
    result = _today(tmp_path, row, midnight + 60)
    assert result["state"] == "speech_observed" and result["last_speech_at"] == midnight + 1
    assert "private" not in repr(result) and str(tmp_path) not in repr(result)
    assert _today(tmp_path, row, midnight + 86401)["state"] == "unknown"


def test_today_cannot_infer_a_missed_recording_or_follow_a_conflicting_tag(tmp_path):
    now = datetime(2026, 11, 26, 5, tzinfo=timezone.utc).timestamp()
    row = anchor(mode="paused", watching=False, recording=False)
    path = tmp_path / "watch_A.jsonl"
    path.write_bytes(_line(ts=now - 50, is_live=True, live_status=1, web_rid="private_id") +
                     _line(ts=now, is_live=False, live_status=0))
    result = _today(tmp_path, row, now)
    assert result["state"] == "live_without_audio_evidence" and result["last_live_at"] == now - 50
    assert result["last_segment_end_at"] is None and "private" not in repr(result)
    conflict = _today(tmp_path, dict(row, identity_conflict=True), now)
    assert conflict["state"] == "identity_conflict" and conflict["last_live_at"] is None
    path.write_bytes(path.read_bytes() + b"not-json\n")
    result = _today(tmp_path, row, now)
    assert result["state"] == "unknown" and result["read_error"]


def test_redirected_evidence_and_forged_counters_are_unavailable(tmp_path):
    path = tmp_path / "watch_A.jsonl"
    path.write_bytes(_line(ts=NOW, is_live=True, live_status=1, web_rid="private_id"))
    (tmp_path / "unrelated").hardlink_to(path)
    folder = tmp_path / ("audio_A_" + datetime.fromtimestamp(NOW).date().isoformat())
    folder.mkdir()
    (folder / audio.INDEX).write_bytes(b'{"last":42}')
    result = _today(tmp_path, anchor(), NOW)
    assert result["read_error"] and result["state"] == "unknown" and result["last_live_at"] is None
