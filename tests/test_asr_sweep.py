"""Synthetic closed bytes and fake recognizers: one lane's discovery and retries."""
import json
import os
from pathlib import Path
import threading
from contextlib import contextmanager

import pytest

from scripts import audio_segments as audio
from scripts import transcript_results as results
from scripts.asr_sweep import SweepEngine


class Clock:
    def __init__(self):
        self.mono, self.wall = 0.0, 1000.0
    def advance(self, seconds=1):
        self.mono += seconds
        self.wall += seconds


def closed(data, tag="A", *, size=5000):
    folder = data / f"audio_{tag}_2000-01-01"
    folder.mkdir(exist_ok=True)
    number, path = audio.reserve_segment(data, folder)
    with path.open("xb") as stream:
        stream.write(b"x" * size)
        stream.flush()
        os.fsync(stream.fileno())
    audio.publish_closed(data, folder, path, number, 100 + number, 160 + number)
    return folder, path.name


def recognized(_path):
    return [{"start": 0, "end": 1, "text": "generated utterance"}], 60


def make(data, clock, **kwargs):
    return SweepEngine(data, recognize=kwargs.pop("recognize", recognized), monotonic=lambda: clock.mono,
                       wall_time=lambda: clock.wall, scan_seconds=100, **kwargs)


def pump(engine, clock, predicate, maximum=100, advance=1):
    for _ in range(maximum):
        engine.step()
        if predicate():
            return
        clock.advance(advance)
    assert predicate(), engine.snapshot()


@pytest.mark.parametrize("mode", ["busy", "idle"])
@pytest.mark.parametrize("write_time, remaining", [(1.5, 0.5), (2, 0), (3, 0)])
def test_wait_includes_time_spent_publishing_status(tmp_path, mode, write_time, remaining):
    clock = Clock()
    engine = make(tmp_path, clock, publish=lambda summary: clock.advance(write_time))
    if mode == "busy":
        engine._busy_until = clock.mono + 2
    else:
        engine._root_done, engine._partial = True, False
        engine._next_scan = clock.mono + 2
    assert engine.step() == remaining


def test_busy_preserves_two_sources_and_no_later_offline_event_is_needed(tmp_path):
    first, second = closed(tmp_path, "A"), closed(tmp_path, "B")
    clock, calls = Clock(), []
    engine = make(tmp_path, clock, recognize=lambda path: (calls.append(path.parent.name) or recognized(path)))
    held, release = threading.Event(), threading.Event()
    def hold():
        with results.writer(tmp_path):
            held.set()
            assert release.wait(10)
    worker = threading.Thread(target=hold)
    worker.start()
    try:
        assert held.wait(2)
        engine.step()
        assert engine.snapshot()["state"] == "busy" and calls == []
        assert not any(folder.joinpath(".results").exists() for folder, _ in (first, second))
    finally:
        release.set()
        worker.join(2)
    assert not worker.is_alive()
    try:
        clock.advance(2)
        pump(engine, clock, lambda: len(calls) == 2)
        assert set(calls) == {first[0].name, second[0].name}
        assert all(results.validate_success(tmp_path, folder, name)["cleanup_eligible"] for folder, name in (first, second))
        engine.close()
        # No roster is an input, and a fresh worker sees completed facts.
        restarted = make(tmp_path, clock, recognize=lambda _: pytest.fail("completed source was inferred twice"))
        pump(restarted, clock, lambda: restarted.snapshot()["scan"]["last_complete_at"] is not None)
        restarted.close()
    finally:
        engine.close()


@pytest.mark.parametrize("cleanup", [False, True], ids=["batch", "cleanup"])
def test_locked_probe_error_escapes_and_releases_writer(tmp_path, monkeypatch, cleanup):
    from concurrent.futures import ThreadPoolExecutor

    folder, name = closed(tmp_path)
    engine = make(tmp_path, Clock(), cleanup_enabled=cleanup)
    entry = {"folder": folder, "name": name}
    failure = RuntimeError("generated probe failure")

    def fail_probe(*_args, **_kwargs):
        raise failure

    def acquire_from_another_thread():
        # A same-thread check could pass even if the reentrant lock leaked.
        with results.writer(tmp_path):
            return True

    monkeypatch.setattr(engine, "_probe", fail_probe)
    try:
        with pytest.raises(RuntimeError) as caught:
            if cleanup:
                engine._cleanup_unit(entry)
            else:
                engine._batch([entry])
        assert caught.value is failure
        assert engine._active == 0 and not engine.path.exists()
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(acquire_from_another_thread).result(timeout=5)
    finally:
        engine.close()


def test_cleanup_rechecks_source_under_writer_after_discovery(tmp_path, monkeypatch):
    from scripts import audio_cleanup

    folder, name = closed(tmp_path)
    assert results.process_segment(tmp_path, folder, name, recognized, "fake")["completed_now"]
    assert results.rebuild_projection(tmp_path, folder)["projection_ready"]
    engine = make(tmp_path, Clock(), cleanup_enabled=True)
    monkeypatch.setattr(audio_cleanup, "cleanup_segment", lambda *_: pytest.fail("stale cleanup decision"))
    try:
        _, entry = engine._probe(folder, name)
        assert engine._cleanup_ready(entry)
        source = folder / name
        source.write_bytes(b"changed after discovery")
        engine._cleanup_unit(entry)
        assert source.read_bytes() == b"changed after discovery"
        assert not engine.path.exists()
    finally:
        engine.close()


def test_projection_only_repairs_without_model_and_keeps_matching_pending(tmp_path):
    folder, name = closed(tmp_path)
    results.process_segment(tmp_path, folder, name, recognized, "old-location")
    original = results.result_path(tmp_path, folder, name).read_bytes()
    intent = results.attempt_path(tmp_path, folder, name).read_bytes()
    clock = Clock()
    engine = make(tmp_path, clock, recognize=lambda _: pytest.fail("projection inferred"),
                  prepare_model=lambda: pytest.fail("projection loaded model"))
    try:
        pump(engine, clock, lambda: results.validate_success(tmp_path, folder, name)["projection_ready"])
        assert results.result_path(tmp_path, folder, name).read_bytes() == original
        assert results.attempt_path(tmp_path, folder, name).read_bytes() == intent
        assert engine.snapshot()["last_completed_at"] is not None
    finally:
        engine.close()


def test_inline_then_standalone_projection_charge_once_per_failure(tmp_path, monkeypatch):
    folder, name = closed(tmp_path)
    clock, calls = Clock(), []
    engine = make(tmp_path, clock, recognize=lambda path: calls.append(path) or recognized(path))
    key = folder.name + "/" + name

    def fail_projection(*_args):
        raise results.ResultError("projection_failed")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(results, "rebuild_projection", fail_projection)
            for attempt in (1, 2):
                engine.step()
                record = audio.read_json(engine.path)["entries"][key]
                assert record["attempts"] == record["lifetime"] == 1
                assert record["projection_attempts"] == attempt
                assert record["wait_seconds"] == engine.delays[attempt - 1]
                assert record["last_error"] == "projection_failed"
                engine.close()
                clock.advance(record["wait_seconds"])
                engine = make(tmp_path, clock, prepare_model=lambda: pytest.fail("repair loaded model"))
        engine.step()
        assert calls == [folder / name]
        assert results.validate_success(tmp_path, folder, name)["projection_ready"]
        assert audio.read_json(engine.path)["entries"] == {}
    finally:
        engine.close()


@pytest.mark.parametrize("cancel", ["busy", "stop"])
def test_cleanup_refund_restores_previous_attempt_and_deadline(tmp_path, monkeypatch, cancel):
    from scripts import audio_cleanup

    folder, name = closed(tmp_path)
    assert results.process_segment(tmp_path, folder, name, recognized, "fake")["completed_now"]
    assert results.rebuild_projection(tmp_path, folder)["projection_ready"]
    clock, calls = Clock(), []
    engine = make(tmp_path, clock, cleanup_enabled=True)

    def cleanup(*_args):
        calls.append(name)
        return {"state": "pending", "reason": "cleanup_unconfirmed"} if len(calls) == 1 else {"state": "busy"}

    monkeypatch.setattr(audio_cleanup, "cleanup_segment", cleanup)
    try:
        engine.step()
        before = audio.read_json(engine.path)["cleanup"]
        deadlines = dict(engine._cleanup_due)
        assert len(before) == len(deadlines) == 1
        clock.advance(engine.delays[0])
        stopped = []
        if cancel == "stop":
            def stop_after_reservation():
                if any(record["attempts"] == 2 for record in engine._cleanup_entries.values()):
                    stopped.append(audio.read_json(engine.path)["cleanup"])
                return bool(stopped)

            engine.should_stop = stop_after_reservation
        _, entry = engine._probe(folder, name, fresh=True)
        engine._cleanup_unit(entry)
        assert len(calls) == (1 if cancel == "stop" else 2)
        if cancel == "stop":
            assert next(iter(stopped[0].values()))["attempts"] == 2
        assert engine._cleanup_entries == audio.read_json(engine.path)["cleanup"] == before
        assert engine._cleanup_due == deadlines
        assert (folder / name).exists()
    finally:
        engine.close()


@pytest.mark.parametrize("during", ["model", "recognition"])
def test_stop_before_attempt_or_after_accepted_unit_has_exact_piece_boundary(tmp_path, during):
    first, second = closed(tmp_path), closed(tmp_path)
    clock, stopped, calls = Clock(), {"value": False}, []
    def prepare():
        if during == "model":
            stopped["value"] = True
    def recognize(path):
        calls.append(path.name)
        stopped["value"] = True
        return recognized(path)
    engine = make(tmp_path, clock, prepare_model=prepare, recognize=recognize,
                  should_stop=lambda: stopped["value"])
    try:
        engine.step()
        assert engine.snapshot()["state"] == "stopping"
        assert not results.attempt_path(tmp_path, *second).exists()
        if during == "model":
            assert calls == [] and not results.attempt_path(tmp_path, *first).exists()
        else:
            assert calls == [first[1]]
            assert results.validate_success(tmp_path, *first)["cleanup_eligible"]
        engine.step()
        assert len(calls) <= 1
    finally:
        engine.close()


def test_bad_evidence_and_legacy_do_not_load_model_or_starve_a_good_source(tmp_path):
    broken = closed(tmp_path, "A")
    # A valid closed source with an unparseable accepted-intent file.
    intent = results.attempt_path(tmp_path, *broken)
    intent.parent.mkdir()
    intent.write_bytes(b'{"generated-truncated":')
    legacy = closed(tmp_path, "B")
    speech = tmp_path / "speech_B_2000-01-01.jsonl"
    speech.write_bytes(b'{"unknown-generated-legacy":true}\n')
    small = closed(tmp_path, "C", size=100)
    good = closed(tmp_path, "D")
    clock, calls, loads = Clock(), [], []
    engine = make(tmp_path, clock, prepare_model=lambda: loads.append(1),
                  recognize=lambda path: (calls.append(path.parent.name) or recognized(path)))
    try:
        pump(engine, clock, lambda: results.validate_success(tmp_path, *good)["cleanup_eligible"])
        assert calls == [good[0].name] and loads == [1]
        pump(engine, clock, lambda: engine.snapshot()["scan"]["last_complete_at"] is not None)
        assert engine.snapshot()["counts"]["blocked"] >= 3
        assert intent.read_bytes() == b'{"generated-truncated":'
        assert speech.read_bytes() == b'{"unknown-generated-legacy":true}\n'
        assert all((folder / name).exists() for folder, name in (broken, legacy, small, good))
    finally:
        engine.close()


def test_snapshot_chooses_earliest_available_retry_across_budgets(tmp_path):
    clock = Clock()
    engine = make(tmp_path, clock)
    try:
        engine._due.update(text=1, later=60, earlier=25, expired=0)
        for key in engine._due:
            engine._cache[key] = {"category": "projection_pending" if key == "text" else "retryable"}
            engine._entries[key] = {"attempts": 1, "projection_attempts": 0}
        engine._entries["text"]["projection_attempts"] = engine.attempt_limit
        engine._model_due = 15
        summary = engine.snapshot()
        assert summary["next_retry_at"] == clock.wall + 15
        assert summary["next_condition"] == "explicit_retry_or_dependency_change"
        engine._model["attempts"] = engine.attempt_limit
        assert engine.snapshot()["next_retry_at"] == clock.wall + 25
        clock.advance(60)
        assert engine.snapshot()["next_retry_at"] is None
    finally:
        engine.close()


def test_finite_retry_survives_restart_and_wall_clock_jumps(tmp_path):
    folder, name = closed(tmp_path)
    clock, calls = Clock(), []
    def fail(path):
        calls.append(path.name)
        raise ValueError("generated decode failure")
    engine = make(tmp_path, clock, recognize=fail)
    pump(engine, clock, lambda: len(calls) == 1)
    engine.close()
    clock.wall = 100  # Rollback: restart wait is bounded by the saved 30s.
    engine = make(tmp_path, clock, recognize=fail)
    try:
        for _ in range(10):
            engine.step()
            clock.wall += 100000
        assert len(calls) == 1
        clock.advance(30)
        pump(engine, clock, lambda: len(calls) == 2)
        engine.close()
        clock.wall += 10 ** 8  # Forward jump permits at most the remaining budget.
        engine = make(tmp_path, clock, recognize=fail)
        pump(engine, clock, lambda: len(calls) == 3)
        for _ in range(50):
            clock.advance(1000)
            engine.step()
        assert len(calls) == 3
        assert engine.snapshot()["next_condition"] == "explicit_retry_or_dependency_change"
        assert (folder / name).exists()
        assert engine.retry()
        pump(engine, clock, lambda: len(calls) == 4)
    finally:
        engine.close()


@pytest.mark.parametrize("schema", [1, 2])
def test_legacy_cooldown_without_error_does_not_block_another_segment(tmp_path, schema):
    from scripts.asr_sweep import _sealed

    clock, calls = Clock(), []
    first = closed(tmp_path, "A")

    def recognize(path):
        calls.append((path.parent, path.name))
        if calls[-1] == first:
            raise ValueError("generated failure")
        return recognized(path)

    engine = make(tmp_path, clock, recognize=recognize)
    try:
        pump(engine, clock, lambda: len(calls) == 1)
    finally:
        engine.close()
    record = audio.read_json(engine.path)
    record.pop("checksum")
    record["schema"] = schema
    if schema == 1:
        record.pop("cleanup")
    for entry in record["entries"].values():
        entry.pop("last_error")
    audio.atomic_json(engine.path, _sealed(record))

    second = closed(tmp_path, "B")
    engine = make(tmp_path, clock, recognize=recognize)
    try:
        pump(engine, clock, lambda: second in calls, maximum=20)
        assert calls == [first, second]
        clock.advance(30)
        pump(engine, clock, lambda: calls.count(first) == 2)
    finally:
        engine.close()


def test_global_model_failure_has_one_budget_and_projection_still_completes(tmp_path):
    sources = [closed(tmp_path, "A"), closed(tmp_path, "B")]
    projected = closed(tmp_path, "C")
    results.process_segment(tmp_path, *projected, recognized, "generated")
    clock, loads = Clock(), []
    def missing():
        loads.append(1)
        raise ValueError("generated missing model private detail")
    engine = make(tmp_path, clock, prepare_model=missing, recognize=lambda _: pytest.fail("no model"))
    try:
        pump(engine, clock, lambda: results.validate_success(tmp_path, *projected)["projection_ready"])
        for _ in range(100):
            clock.advance(30)
            engine.step()
        assert len(loads) == 3
        assert all(not results.attempt_path(tmp_path, *source).exists() for source in sources)
        assert engine.snapshot()["next_condition"] == "explicit_retry_or_dependency_change"
        raw = engine.path.read_text(encoding="utf-8")
        assert "private detail" not in raw
    finally:
        engine.close()


def test_final_model_dependency_failure_blocks_recognition(tmp_path):
    folder, name = closed(tmp_path)
    loads = []

    def dependency_token():
        if loads:
            raise OSError("generated dependency read failure after load")
        return "before"

    engine = make(tmp_path, Clock(), dependency_token=dependency_token, prepare_model=lambda: loads.append(1),
                  recognize=lambda _: pytest.fail("missing final dependency confirmation"))
    try:
        engine.step()
        assert loads == [1] and not engine._model_ready
        assert audio.read_json(engine.path)["model"]["attempts"] == 1
        assert not results.attempt_path(tmp_path, folder, name).exists()
    finally:
        engine.close()


def test_changing_dependency_files_does_not_bypass_existing_global_cooldown(tmp_path):
    closed(tmp_path, "A")
    closed(tmp_path, "B")
    clock, loads, version = Clock(), [], [0]
    def missing():
        loads.append(version[0])
        raise ValueError("generated unavailable model")
    engine = make(tmp_path, clock, prepare_model=missing, dependency_token=lambda: version[0])
    try:
        pump(engine, clock, lambda: len(loads) == 1)
        for _ in range(20):
            version[0] += 1
            clock.advance(.2)
            engine.step()
        assert len(loads) == 1
        clock.advance(30)
        pump(engine, clock, lambda: len(loads) == 2)
        assert all(not (folder / ".results").exists() for folder in tmp_path.glob("audio_*"))
    finally:
        engine.close()


def test_bad_retry_metadata_is_retained_across_restart_and_explicit_retry(tmp_path):
    source = closed(tmp_path)
    path = tmp_path / ".local_app/asr/retry.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(b'{"bad-generated-state":')
    clock = Clock()
    for _ in range(2):
        engine = make(tmp_path, clock, prepare_model=lambda: pytest.fail("bad metadata loaded model"))
        try:
            engine.step()
            assert engine.snapshot()["error"] == "retry_state_unavailable"
            assert not engine.retry()
            assert path.read_bytes() == b'{"bad-generated-state":'
            assert not results.attempt_path(tmp_path, *source).exists()
        finally:
            engine.close()


def test_round_robin_and_bounded_summary_do_not_hide_partial_scan(tmp_path):
    for _ in range(6):
        closed(tmp_path, "A", size=100)
    good = closed(tmp_path, "B")
    clock, calls = Clock(), []
    engine = make(tmp_path, clock, scan_items=1, day_cursors=2, sample_limit=2,
                  recognize=lambda path: (calls.append(path.parent.name) or recognized(path)))
    try:
        pump(engine, clock, lambda: calls, maximum=6)
        assert calls == [good[0].name]
        pump(engine, clock, lambda: engine.snapshot()["scan"]["last_complete_at"] is not None)
        snapshot = engine.snapshot()
        assert snapshot["scan"]["partial"] and snapshot["scan"]["limited"]
        assert snapshot["scan"]["counts_scope"] == "recent_window"
        assert sum(snapshot["counts"].values()) <= 2
    finally:
        engine.close()


def test_one_open_day_cursor_does_not_hold_back_the_next_long_directory(tmp_path):
    for _ in range(20):
        closed(tmp_path, "A", size=100)
    good = closed(tmp_path, "B")
    clock, calls = Clock(), []
    engine = make(tmp_path, clock, scan_items=1, day_cursors=1,
                  recognize=lambda path: (calls.append(path.parent.name) or recognized(path)))
    try:
        pump(engine, clock, lambda: calls, maximum=6)
        assert calls == [good[0].name]
        assert engine.snapshot()["scan"]["partial"]
    finally:
        engine.close()


def test_cursor_replay_exact_budget_boundary_still_reaches_later_sources(tmp_path):
    first, second = closed(tmp_path, "A"), closed(tmp_path, "B")
    for index in range(60):
        (first[0] / ".segments" / f"readme-{index:03d}.txt").write_bytes(b"generated unrelated sidecar")
    clock, calls = Clock(), []
    engine = make(tmp_path, clock, scan_items=1, day_cursors=1,
                  recognize=lambda path: (calls.append(path.parent.name) or recognized(path)))
    try:
        pump(engine, clock, lambda: len(calls) == 2, maximum=30)
        assert set(calls) == {first[0].name, second[0].name}
        assert all(results.validate_success(tmp_path, *source)["cleanup_eligible"] for source in (first, second))
    finally:
        engine.close()


def test_unchanged_completed_source_is_not_rehashed_each_scan(tmp_path, monkeypatch):
    source = closed(tmp_path)
    results.process_segment(tmp_path, *source, recognized, "generated")
    results.rebuild_projection(tmp_path, source[0])
    clock, fingerprints = Clock(), []
    original = audio.fingerprint
    def fingerprint(path):
        fingerprints.append(path)
        return original(path)
    monkeypatch.setattr(audio, "fingerprint", fingerprint)
    engine = make(tmp_path, clock, recognize=lambda _: pytest.fail("completed source rerun"))
    try:
        pump(engine, clock, lambda: engine.snapshot()["scan"]["last_complete_at"] is not None)
        first = len(fingerprints)
        assert first > 0
        for _ in range(20):
            clock.advance(10)
            engine.step()
        assert len(fingerprints) == first
    finally:
        engine.close()


def test_checking_phase_is_published_before_expensive_source_verification(tmp_path, monkeypatch):
    source = closed(tmp_path)
    clock, summaries, seen = Clock(), [], []
    original = audio.verify_closed
    def verify(*args, **kwargs):
        if not seen:
            assert summaries and summaries[-1]["current"]["phase"] == "checking"
            assert summaries[-1]["state"] == "processing"
            seen.append(True)
        return original(*args, **kwargs)
    monkeypatch.setattr(audio, "verify_closed", verify)
    engine = make(tmp_path, clock, publish=summaries.append, should_stop=lambda: False)
    try:
        engine.step()
        assert seen
        assert results.validate_success(tmp_path, *source)["cleanup_eligible"]
    finally:
        engine.close()


def test_retry_storage_failure_stops_before_fake_recognition_and_releases_writer(tmp_path, monkeypatch):
    source = closed(tmp_path)
    clock, calls = Clock(), []
    engine = make(tmp_path, clock, recognize=lambda path: (calls.append(path.name) or recognized(path)))
    original = audio.atomic_json
    def fail_retry(path, value):
        if Path(path) == engine.path:
            raise PermissionError("generated retry-state write failure")
        return original(path, value)
    monkeypatch.setattr(audio, "atomic_json", fail_retry)
    try:
        engine.step()
        assert calls == []
        assert engine.snapshot()["error"] == "retry_state_unavailable"
        with results.writer(tmp_path):
            pass
        assert (source[0] / source[1]).exists()
        assert not list(engine.path.parent.glob("*.tmp"))
    finally:
        engine.close()


def test_replaced_physical_data_scope_stops_before_discovery_or_model(tmp_path):
    data, retained = tmp_path / "data", tmp_path / "retained-data"
    data.mkdir()
    source = closed(data)
    clock = Clock()
    engine = make(data, clock, prepare_model=lambda: pytest.fail("changed scope loaded a model"))
    # Both resolved move targets are explicitly inside this generated test root.
    assert data.resolve().is_relative_to(tmp_path.resolve())
    assert retained.resolve().is_relative_to(tmp_path.resolve())
    data.rename(retained)
    data.mkdir()
    try:
        engine.step()
        assert engine.snapshot()["state"] == "identity_unknown"
        assert engine.snapshot()["error"] == "admission_unavailable"
        assert (retained / source[0].name / source[1]).exists()
        assert not any(data.iterdir())
    finally:
        engine.close()


def test_scope_changed_during_recognition_never_writes_retry_into_new_root(tmp_path, monkeypatch):
    data, retained = tmp_path / "data", tmp_path / "retained-data"
    data.mkdir()
    source = closed(data)
    clock = Clock()
    @contextmanager
    def fault_writer(_data):
        # This filesystem denies renaming a directory while its real writer
        # sidecar is held. Isolate the namespace fault from that OS protection;
        # separate tests above exercise the actual writer and busy contract.
        yield
    monkeypatch.setattr(results, "writer", fault_writer)
    def recognize(path):
        assert path == source[0] / source[1]
        assert data.resolve().is_relative_to(tmp_path.resolve())
        assert retained.resolve().is_relative_to(tmp_path.resolve())
        engine.close()  # Release only this test's directory enumeration handles.
        data.rename(retained)
        data.mkdir()
        return recognized(path)
    engine = make(data, clock, recognize=recognize)
    try:
        engine.step()
        assert engine.snapshot()["state"] == "identity_unknown"
        assert engine.snapshot()["error"] == "admission_unavailable"
        assert (retained / source[0].name / source[1]).exists()
        assert not any(data.iterdir()), "old-scope scheduler wrote to replacement data"
        assert not engine.retry()
        assert not any(data.iterdir())
    finally:
        engine.close()


@pytest.mark.parametrize("after_replace", [False, True])
def test_failed_intent_does_not_occupy_the_only_retry_slot(tmp_path, monkeypatch, after_replace):
    first = closed(tmp_path, "A")
    target = results.attempt_path(tmp_path, *first)
    clock, denied, calls = Clock(), [], []
    replace = os.replace

    def fail_intent(source, destination):
        if Path(destination) == target:
            denied.append(clock.mono)
            if after_replace:
                replace(source, destination)
            raise PermissionError("generated intent write failure")
        return replace(source, destination)

    def recognize(path):
        calls.append((path.parent, path.name))
        return recognized(path)

    engine = make(tmp_path, clock, recognize=recognize, retry_limit=1, scan_interval=1, verify_interval=.5)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(os, "replace", fail_intent)
            pump(engine, clock, lambda: bool(denied))
            second = closed(tmp_path, "B")
            pump(engine, clock, lambda: second in calls, maximum=12)
            for _ in range(5):
                clock.advance()
                engine.step()
            assert calls == [second]
            assert len(denied) == 1
            assert target.exists() is after_replace
            assert audio.read_json(engine.path)["entries"] == {}
            assert engine.snapshot()["next_retry_at"] == 1000 + denied[0] + engine.delays[0]
        clock.advance(engine.delays[0])
        pump(engine, clock, lambda: first in calls)
        assert calls == [second, first]
        assert all(results.validate_success(tmp_path, *source)["cleanup_eligible"] for source in (first, second))
    finally:
        engine.close()

    restarted = make(tmp_path, clock, recognize=recognize, retry_limit=1)
    try:
        pump(restarted, clock, lambda: restarted.snapshot()["scan"]["last_complete_at"] is not None)
        assert calls == [second, first]
    finally:
        restarted.close()


def test_restart_reclaims_only_an_exact_unused_source_reservation(tmp_path):
    clock = Clock()
    engine = make(tmp_path, clock)
    empty = {"attempts": 0, "projection_attempts": 0, "lifetime": 0, "wait_seconds": 0,
             "next_at": 0, "last_error": "", "source_token": "a" * 64}
    retained = {
        "old": {key: value for key, value in empty.items() if key != "last_error"},
        "extended": dict(empty, extension=0),
        "lifetime": dict(empty, lifetime=1),
        "inference": dict(empty, attempts=1, lifetime=1),
        "projection": dict(empty, projection_attempts=1),
        "cooldown": dict(empty, wait_seconds=30, next_at=clock.wall + 30),
        "error": dict(empty, last_error="source_unconfirmed"),
    }
    cleanup = {"source_id": "a" * 64, "generation": "b" * 32, "result_sha256": "c" * 64,
               "attempts": 1, "lifetime": 1, "wait_seconds": 30, "next_at": clock.wall + 30,
               "last_error": "cleanup_unconfirmed"}
    try:
        engine._entries = dict(retained, unused=empty)
        engine._model.update(attempts=1, lifetime=1, last_error="model_unavailable")
        engine._cleanup_entries[engine._cleanup_key(cleanup)] = cleanup
        engine._save_state()
        original = engine.path.read_bytes()
    finally:
        engine.close()

    restarted = make(tmp_path, clock, retry_limit=len(retained) + 1)
    try:
        assert restarted.path.read_bytes() == original
        assert restarted._entries == retained
        assert set(restarted._due) == set(retained)
        assert restarted._due["cooldown"] == clock.mono + 30
        assert restarted._model == engine._model
        assert restarted._cleanup_entries == engine._cleanup_entries
        assert restarted._cleanup_due[engine._cleanup_key(cleanup)] == clock.mono + 30
        source = closed(tmp_path)
        pump(restarted, clock, lambda: results.validate_success(tmp_path, *source)["cleanup_eligible"])
        assert audio.read_json(restarted.path)["entries"] == retained
    finally:
        restarted.close()


def test_failed_preparation_preserves_the_previous_inference_budget(tmp_path, monkeypatch):
    closed(tmp_path)
    clock, calls, denied = Clock(), [], []

    def fail_decode(path):
        calls.append(path)
        raise ValueError("generated decode failure")

    def fail_prepare(*_args):
        denied.append(clock.mono)
        raise PermissionError("generated intent write failure")

    engine = make(tmp_path, clock, recognize=fail_decode, attempt_limit=2)
    try:
        pump(engine, clock, lambda: len(calls) == 1)
        saved = audio.read_json(engine.path)["entries"]
        assert [entry["attempts"] for entry in saved.values()] == [1]
        clock.advance(engine.delays[0])
        with monkeypatch.context() as patch:
            patch.setattr(results, "prepare_segment", fail_prepare)
            pump(engine, clock, lambda: bool(denied))
            assert engine.snapshot()["next_retry_at"] == clock.wall + engine.delays[0]
            clock.advance(10)
            engine.step()
            assert len(denied) == 1
            assert engine._entries == saved
            assert audio.read_json(engine.path)["entries"] == saved
    finally:
        engine.close()

    restarted = make(tmp_path, clock, recognize=fail_decode, attempt_limit=2)
    try:
        pump(restarted, clock, lambda: len(calls) == 2)
        for _ in range(5):
            clock.advance(600)
            restarted.step()
        assert len(calls) == 2
        assert restarted.snapshot()["next_condition"] == "explicit_retry_or_dependency_change"
    finally:
        restarted.close()


def test_oversized_closure_time_blocks_only_the_damaged_segment(tmp_path):
    folder, bad = closed(tmp_path)
    _, good = closed(tmp_path)
    path = folder / audio.CLOSED / (Path(bad).stem + ".json")
    audio.atomic_json(path, dict(audio.read_json(path), start_ts=10 ** 400))
    original = path.read_bytes()
    clock, calls = Clock(), []
    engine = make(tmp_path, clock, recognize=lambda source: calls.append(source.name) or recognized(source))
    try:
        pump(engine, clock, lambda: engine.snapshot()["scan"]["last_complete_at"] is not None)
        assert calls == [good]
        assert results.validate_success(tmp_path, folder, good)["cleanup_eligible"]
        assert engine.snapshot()["counts"]["blocked"] == 1
        assert not results.attempt_path(tmp_path, folder, bad).exists()
        assert path.read_bytes() == original and (folder / bad).exists()
    finally:
        engine.close()


def test_oversized_retry_deadline_blocks_restart_without_resetting_budget(tmp_path):
    source = closed(tmp_path)
    clock = Clock()
    engine = make(tmp_path, clock)
    try:
        engine._model.update(attempts=1, lifetime=1, wait_seconds=30, next_at=10 ** 400)
        engine._save_state()
        original = engine.path.read_bytes()
    finally:
        engine.close()
    restarted = make(tmp_path, clock, prepare_model=lambda: pytest.fail("invalid budget loaded model"))
    try:
        restarted.step()
        assert restarted.snapshot()["error"] == "retry_state_unavailable"
        assert not restarted.retry()
        assert restarted.path.read_bytes() == original
        assert not results.attempt_path(tmp_path, *source).exists()
    finally:
        restarted.close()
