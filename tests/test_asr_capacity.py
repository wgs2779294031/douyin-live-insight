"""Isolated ASR preferences and deterministic synthetic Windows load samples."""
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT)]
from scripts import asr_capacity as ac


def test_only_this_worker_is_lowered_and_unavailable_priority_api_is_safe(monkeypatch):
    changes = []
    kernel = SimpleNamespace(GetCurrentProcess=lambda: 108, SetPriorityClass=lambda h, c: changes.append((h.value, c)))
    monkeypatch.setattr(ac, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(ac.ctypes, "windll", SimpleNamespace(kernel32=kernel), raising=False)
    ac.prefer_recording()
    assert changes == [(108, 0x4000)]
    del kernel.SetPriorityClass
    ac.prefer_recording()
    assert len(changes) == 1


def test_limit_round_trip_and_invalid_values(tmp_path, monkeypatch):
    monkeypatch.setattr(ac, "_sample", lambda: ac._Sample(40, 100, 16 * ac.GIB, 10 * ac.GIB))
    context = {"data": str(tmp_path)}
    assert ac.read_limit(context) == 0
    assert not list(tmp_path.iterdir())
    for value in ac.LIMITS:
        ac.write_limit(context, value)
        assert ac.read_limit(context) == value
    for bad in (True, False, "2", 2.0, None, -1, 5, 9, [], {}):
        with pytest.raises(ValueError):
            ac.write_limit(context, bad)
    assert ac.read_limit(context) == 8
    path = tmp_path / ".local_app/asr-capacity.json"
    for bad in ('{"limit":true}', '{"limit":1,"limit":2}', '{"other":1}', '[]', 'x' * 129):
        path.write_text(bad, encoding="utf-8")
        with pytest.raises(ValueError):
            ac.read_limit(context)
        assert ac.Capacity(context).capacity == 1


def test_interrupted_write_preserves_old_limit(tmp_path, monkeypatch):
    context = {"data": str(tmp_path)}
    ac.write_limit(context, 1)

    def interrupted(*args):
        raise PermissionError("simulated failure before replace")

    with monkeypatch.context() as guard:
        guard.setattr(ac.os, "replace", interrupted)
        with pytest.raises(PermissionError):
            ac.write_limit(context, 4)
    assert ac.read_limit(context) == 1
    assert not list(tmp_path.rglob("*.tmp"))


def test_limit_write_rejects_linked_file(tmp_path):
    context = {"data": str(tmp_path)}
    ac.write_limit(context, 1)
    path = tmp_path / ".local_app/asr-capacity.json"
    alias = tmp_path / "unrelated.json"
    alias.hardlink_to(path)
    with pytest.raises(ValueError):
        ac.write_limit(context, 3)
    with pytest.raises(ValueError):
        ac.read_limit(context)
    assert alias.read_bytes() == b'{"limit":1}\n'


def test_windows_counters_include_idle_in_kernel(monkeypatch):
    def memory(ptr):
        assert ptr._obj.length == 64
        ptr._obj.total, ptr._obj.available = 16 * ac.GIB, 9 * ac.GIB
        return 1

    def times(idle, kernel, user):
        idle._obj.value, kernel._obj.value, user._obj.value = 55, 65, 35
        return 1

    api = SimpleNamespace(GlobalMemoryStatusEx=memory, GetSystemTimes=times)
    monkeypatch.setattr(ac, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(ac.ctypes, "windll", SimpleNamespace(kernel32=api), raising=False)
    assert ac._sample() == (55, 100, 16 * ac.GIB, 9 * ac.GIB)
    api.GetSystemTimes = lambda *_: 0
    assert ac._sample() is None


@pytest.fixture
def host(tmp_path, monkeypatch):
    state = SimpleNamespace(context={"data": str(tmp_path)}, now=0, cores=12, total=15, available=10,
                            idle=0, ticks=0, missing=False)

    def sample():
        if not state.missing:
            return ac._Sample(state.idle, state.ticks, state.total * ac.GIB, state.available * ac.GIB)

    def tick(capacity, *, idle=60, backlog=True):
        state.now += ac.SAMPLE_INTERVAL
        state.ticks += 100
        state.idle += idle
        return capacity.refresh(backlog=backlog)

    state.tick = tick
    state.start = lambda: ac.Capacity(state.context, monotonic=lambda: state.now)
    monkeypatch.setattr(ac, "_sample", sample)
    monkeypatch.setattr(ac.os, "process_cpu_count", lambda: state.cores, raising=False)
    return state


@pytest.mark.parametrize("cores,total,configured,workers,threads", [
    (12, 15, 0, 2, 3), (12, 15, 8, 3, 2), (12, 15, 2, 2, 3), (12, 15, 1, 1, 4),
    (8, 15, 0, 2, 2), (18, 24, 0, 3, 3), (24, 32, 0, 4, 3),
    (4, 15, 8, 1, 2), (12, 8, 0, 1, 4), (None, 15, 0, 1, 1), (64, 64, 0, 8, 4),
])
def test_hardware_and_manual_limits(host, cores, total, configured, workers, threads):
    host.cores, host.total, host.available = cores, total, total - 3
    ac.write_limit(host.context, configured)
    cap = host.start()
    assert cap.configured == configured
    assert cap.model_options(ac.GIB // 2) == {"num_workers": workers, "cpu_threads": threads}
    assert cap.capacity == workers and cap.limit == 1


def test_rechecks_free_memory_at_load_and_allows_for_model_size(host):
    ac.write_limit(host.context, 3)
    cap = host.start()
    assert cap.capacity == 3
    host.available = 6
    assert cap.model_options(ac.GIB // 2)["num_workers"] == 2
    host.available = 10
    assert host.start().model_options(ac.GIB * 2)["num_workers"] == 1
    waiting = host.start()
    host.missing = True
    assert host.start().capacity == 1
    assert waiting.model_options(100)["num_workers"] == 1
    assert host.tick(cap) == 1 and cap.capacity == 2


def test_latest_preference_replaces_startup_ceiling_before_first_load(host):
    ac.write_limit(host.context, 1)
    cap = host.start()
    assert cap.limit == cap.capacity == 1
    ac.write_limit(host.context, 0)
    assert host.tick(cap, backlog=False) == 1 and cap.capacity == 2
    ac.write_limit(host.context, 3)
    assert cap.model_options(100) == {"num_workers": 3, "cpu_threads": 2}
    assert cap.configured == 3


def test_preload_change_during_cpu_pressure_and_failed_load_stay_serial(host):
    ac.write_limit(host.context, 1)
    cap = host.start()
    ac.write_limit(host.context, 0)
    assert host.tick(cap, idle=5) == 1 and cap.reason == "cpu_pressure"
    assert cap.model_options(100)["num_workers"] == 2 and cap.limit == 1
    assert host.tick(cap, idle=5) == 1 and cap.reason == "cpu_pressure"
    cap.load_failed()
    ac.write_limit(host.context, 8)
    for _ in range(8):
        assert host.tick(cap) == 1
    assert cap.capacity == 1 and cap.configured == 8
    assert cap.model_options(100) == {"num_workers": 1, "cpu_threads": 4}


def test_backlog_hysteresis_and_pressure_recovery(host):
    ac.write_limit(host.context, 3)
    cap = host.start()
    assert cap.model_options(100)["num_workers"] == 3
    assert cap.refresh(True) == 1
    assert host.tick(cap, backlog=False) == 1 and cap.reason == "idle"
    assert host.tick(cap) == 2
    assert all(cap.refresh(True) == 2 for _ in range(20))
    assert host.tick(cap) == host.tick(cap) == 2
    assert host.tick(cap, backlog=False) == 2
    assert [host.tick(cap) for _ in range(3)] == [2, 2, 3]
    assert host.tick(cap, idle=25) == 3
    assert host.tick(cap, idle=15) == 1 and cap.reason == "cpu_pressure"
    assert [host.tick(cap) for _ in range(3)] == [1, 1, 2]
    host.available = 1
    assert host.tick(cap) == 1 and cap.reason == "memory_pressure"
    host.available, host.missing = 10, True
    assert host.tick(cap) == 1 and cap.reason == "unknown"
    host.missing = False
    assert host.tick(cap) == 1 and cap.reason == "warming_up"
    assert host.tick(cap, idle=101) == 1 and cap.reason == "unknown"


def test_live_manual_change_cannot_raise_model_ceiling(host):
    ac.write_limit(host.context, 2)
    cap = host.start()
    assert cap.model_options(100)["num_workers"] == 2
    assert host.tick(cap) == 2
    ac.write_limit(host.context, 1)
    assert host.tick(cap) == 1 and cap.configured == 1
    ac.write_limit(host.context, 8)
    for _ in range(8):
        host.tick(cap)
    assert cap.configured == 8 and cap.limit == cap.capacity == 2
    assert host.start().capacity == 3


def test_return_to_auto_reduces_limit_on_a_larger_loaded_model(host):
    ac.write_limit(host.context, 3)
    cap = host.start()
    assert cap.model_options(100)["num_workers"] == 3
    for _ in range(4):
        host.tick(cap)
    assert cap.limit == 3
    ac.write_limit(host.context, 0)
    assert host.tick(cap) == 2 and cap.capacity == 3
