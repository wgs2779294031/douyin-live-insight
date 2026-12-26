"""Synthetic closed recordings. No platform, external programs, models, or network."""
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Thread, get_ident
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT)]
from scripts import asr_worker as worker
from scripts import audio_segments as audio
from scripts import transcript_results as results
from scripts.audio_storage import StorageSummary
from scripts.asr_sweep import SweepEngine


class Budget:
    def __init__(self, capacity=2, limit=None):
        self.capacity, self.limit = capacity, limit or capacity
        self.configured, self.reason = 0, "normal"

    def refresh(self, backlog):
        return self.limit


def recognized(path):
    return [{"start": 0, "end": 1, "text": path.stem}], 60


class ParallelSweep(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        self.clock = 10.0
        self.states = []

    def closed(self, room="A"):
        folder = self.data / f"audio_{room}_2000-01-01"
        folder.mkdir(exist_ok=True)
        number, path = audio.reserve_segment(self.data, folder)
        with path.open("xb") as stream:
            stream.write(b"s" * 5000)
        audio.publish_closed(self.data, folder, path, number, 100 + number * 60, 160 + number * 60)
        return folder, path.name

    def engine(self, recognize=recognized, **options):
        options.setdefault("capacity", Budget())
        options.setdefault("publish", self.states.append)
        engine = SweepEngine(self.data, recognize=recognize, monotonic=lambda: self.clock,
                             wall_time=lambda: 1000 + self.clock, **options)
        self.addCleanup(engine.close)
        return engine

    def test_out_of_order_same_room_has_one_writer_and_sorted_text(self):
        first, second = sorted((self.closed(), self.closed()))
        paired = Barrier(2, timeout=8)
        committed_second = Event()
        loads, writers, workers = [], [], []
        finish = results.finish_segment

        def recognize(path):
            workers.append(get_ident())
            with self.assertRaises(results.WriterBusy):
                with results.writer(self.data):
                    self.fail("worker took write lock")
            paired.wait()
            if path.name == first[1]:
                self.assertTrue(committed_second.wait(8))
            return recognized(path)

        def commit(data, folder, name, *args):
            writers.append((get_ident(), name))
            outcome = finish(data, folder, name, *args)
            if name == second[1]:
                committed_second.set()
            return outcome

        engine = self.engine(recognize, prepare_model=lambda: loads.append(get_ident()))
        with patch.object(results, "finish_segment", commit):
            engine.step()
        self.assertEqual(loads, [get_ident()])
        self.assertEqual(len(set(workers)), 2)
        self.assertEqual(writers, [(get_ident(), second[1]), (get_ident(), first[1])])
        self.assertEqual(max(p["parallel"]["active"] for p in self.states), 2)
        self.assertEqual(engine.snapshot()["parallel"]["active"], 0)
        speech = results.projection_paths(self.data, first[0])[0]
        self.assertEqual([json.loads(line)["text"] for line in speech.read_bytes().splitlines()],
                         [Path(name).stem for _, name in (first, second)])
        for item in (first, second):
            self.assertTrue(results.validate_success(self.data, *item)["cleanup_eligible"])

    def test_one_failure_is_durable_other_source_is_not_repeated(self):
        bad, good = self.closed("A"), self.closed("B")
        calls = []

        def mixed(path):
            calls.append(path.parent)
            if path.parent == bad[0]:
                raise ValueError("private diagnostic")
            return recognized(path)

        engine = self.engine(mixed)
        engine.step()
        self.assertTrue(results.validate_success(self.data, *good)["history_usable"])
        self.assertTrue((bad[0] / bad[1]).exists())
        self.assertEqual(engine.snapshot()["counts"]["retryable"], 1)
        self.assertNotIn("private diagnostic", json.dumps(self.states))
        engine.close()
        restarted = self.engine(lambda p: calls.append(p.parent) or recognized(p))
        restarted.step()
        self.assertCountEqual(calls, [bad[0], good[0]])
        self.clock += 40
        restarted.step()
        self.assertCountEqual(calls, [bad[0], good[0], bad[0]])
        self.assertTrue(results.validate_success(self.data, *bad)["history_usable"])

    def test_stop_drains_accepted_pair_no_more_attempts_or_cleanup(self):
        items = [self.closed(room) for room in "ABC"]
        paired = Barrier(2, timeout=8)
        stopped = Event()
        calls = []

        def recognize(path):
            calls.append((path.parent, path.name))
            paired.wait()
            stopped.set()
            return recognized(path)

        engine = self.engine(recognize, capacity=Budget(3, 2), cleanup_enabled=True,
                             should_stop=stopped.is_set)
        engine.step()
        engine.step()
        self.assertEqual(len(calls), 2)
        self.assertEqual(engine.snapshot()["state"], "stopping")
        for folder, name in items:
            self.assertTrue((folder / name).exists())
            if (folder, name) in calls:
                self.assertTrue(results.validate_success(self.data, folder, name)["cleanup_eligible"])
            else:
                self.assertFalse(results.attempt_path(self.data, folder, name).exists())

    def test_model_outage_does_not_starve_discovered_projection(self):
        source, repair = self.closed("A"), self.closed("B")
        results.process_segment(self.data, *repair, recognized, "generated")
        loaded = []

        def missing():
            loaded.append(True)
            raise RuntimeError("offline")

        engine = self.engine(prepare_model=missing)
        with patch.object(engine, "_candidate", side_effect=[source, repair]):
            engine.step()
        self.assertEqual(loaded, [True])
        self.assertFalse(results.attempt_path(self.data, *source).exists())
        self.assertTrue(results.validate_success(self.data, *repair)["projection_ready"])

    def test_pressure_after_slow_load_stops_new_parallel_admissions(self):
        items = [self.closed(room) for room in "ABC"]
        budget = Budget(3)
        loaded, calls = [], []

        def refresh(backlog):
            if loaded:
                budget.reason = "cpu_pressure"
                budget.limit = 1
            return budget.limit

        budget.refresh = refresh
        engine = self.engine(lambda p: calls.append(p.parent) or recognized(p),
                             prepare_model=lambda: loaded.append(True), capacity=budget)
        engine.step()
        self.assertCountEqual(calls, [folder for folder, _ in items])
        self.assertEqual(max(s["parallel"]["active"] for s in self.states), 1)
        self.assertEqual(engine.snapshot()["parallel"]["reason"], "cpu_pressure")

    def test_slow_read_and_duplicate_cursor_do_not_disable_fair_parallelism(self):
        a, b = self.closed("A"), self.closed("B")
        paired, calls = Barrier(2, timeout=8), []

        def recognize(path):
            paired.wait()
            calls.append(path.parent)
            return recognized(path)

        engine = self.engine(recognize)
        probe = engine._probe

        def slow(folder, name, **kw):
            if not kw and folder == a[0] and engine.snapshot()["scan"]["checked"] == 1:
                self.clock += 2
            return probe(folder, name, **kw)

        with patch.object(engine, "_candidate", side_effect=[a, a, b, None]), patch.object(engine, "_probe", slow):
            engine.step()
        self.assertCountEqual(calls, [a[0], b[0]])
        self.assertEqual(engine.snapshot()["counts"]["complete"], 2)

    def test_failed_second_thread_start_cannot_leave_untracked_recognition(self):
        first, second = self.closed("A"), self.closed("B")
        attempted = Event()
        calls = []
        start = Thread.start

        def start_thread(thread):
            if thread.name == "asr_1":
                attempted.set()
                raise RuntimeError("synthetic start failure after enqueue")
            return start(thread)

        def recognize(path):
            calls.append(path.parent)
            self.assertTrue(attempted.wait(8))
            return recognized(path)

        engine = self.engine(recognize)
        with (patch.object(Thread, "start", start_thread),
              patch.object(engine, "_candidate", side_effect=[first, second, None])):
            engine.step()
        self.assertTrue(attempted.is_set())
        self.assertEqual(calls, [first[0]])
        self.assertTrue(results.validate_success(self.data, *first)["history_usable"])
        self.assertFalse(results.result_path(self.data, *second).exists())
        self.assertTrue((second[0] / second[1]).exists())
        engine.close()
        self.clock += 40
        retry = self.engine(recognize)
        retry.step()
        self.assertEqual(calls, [first[0], second[0]])
        self.assertTrue(results.validate_success(self.data, *second)["history_usable"])

    def test_lower_limit_during_second_probe_defers_its_attempt(self):
        first, second = self.closed("A"), self.closed("B")
        budget = Budget()
        pressure = Event()

        def refresh(backlog):
            if pressure.is_set():
                budget.limit = 1
            return budget.limit

        budget.refresh = refresh
        engine = self.engine(capacity=budget)
        probe = engine._probe

        def slow(folder, name, **kw):
            entry = probe(folder, name, **kw)
            if kw.get("fresh") and folder == second[0] and not pressure.is_set():
                pressure.set()
                self.clock += 3
            return entry

        with (patch.object(engine, "_candidate", side_effect=[first, second, None]),
              patch.object(engine, "_probe", slow)):
            engine.step()
        self.assertEqual(max(s["parallel"]["active"] for s in self.states), 1)
        self.assertEqual(engine.snapshot()["counts"]["complete"], 2)

    def test_long_batch_resamples_disk_without_waiting_for_next_scan(self):
        for room in "ABC":
            self.closed(room)
        samples = []

        def disk_usage(path):
            samples.append(self.clock)
            return SimpleNamespace(free=1024, total=10 ** 10)

        def work(path):
            self.clock += 35
            return recognized(path)

        storage = StorageSummary(self.data, monotonic=lambda: self.clock,
                                 wall_time=lambda: 1000 + self.clock, disk_usage=disk_usage)
        storage.poll_disk()
        engine = self.engine(work, capacity=Budget(2, 1), storage=storage)
        engine.step()
        self.assertEqual(engine.snapshot()["counts"]["complete"], 3)
        self.assertEqual(samples, [10, 45, 80])
        self.assertTrue(storage.snapshot()["disk"]["low_space"])

    def test_eta_uses_elapsed_batch_time_and_expires(self):
        items = [self.closed(room) for room in "ABC"]

        def work(path):
            if path.parent.name.startswith("audio_A_"):
                self.clock += 30
            return recognized(path)

        engine = self.engine(work, scan_items=2)
        with patch.object(engine, "_candidate", side_effect=items + [None]):
            engine.step()
            self.assertEqual(engine.snapshot()["parallel"]["speed_x"], 4.0)
            engine.step()
        self.assertEqual(engine.snapshot()["parallel"]["speed_x"], 4.0)
        self.assertTrue(any(s["parallel"]["pending_seconds"] == 60 and
                            s["parallel"]["eta_seconds"] == 15 for s in self.states))
        self.clock += 301
        self.assertIsNone(engine.snapshot()["parallel"]["speed_x"])

    def test_discovery_gives_a_second_room_a_slot_before_a_long_room_finishes(self):
        for _ in range(4):
            self.closed("A")
        self.closed("B")
        calls = []
        engine = self.engine(lambda p: calls.append(p.parent.name) or recognized(p), scan_items=2)
        engine.step()
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(set(calls)), 2)

    def test_recent_directory_wakes_early_without_rescanning_unchanged_files(self):
        first = self.closed()
        calls = []
        engine = self.engine(lambda path: calls.append(path.name) or recognized(path))
        self.assertLessEqual(engine.step(), 1)
        self.clock += 1
        with patch.object(engine, "_begin_scan", side_effect=AssertionError("unnecessary scan")):
            self.assertLessEqual(engine.step(), 1)
        # Creating an unclosed file does not authorize recognition. A change
        # to the closures directory is a wakeup hint, never a success proof.
        folder = first[0]
        number, source = audio.reserve_segment(self.data, folder)
        source.write_bytes(b"x" * 5000)
        directory = folder / audio.CLOSED
        stamp = directory.stat().st_mtime + 2
        os.utime(directory, (stamp, stamp))
        self.clock += 1
        engine.step()
        self.assertEqual(calls, [first[1]])
        self.assertFalse(results.attempt_path(self.data, folder, source.name).exists())
        audio.publish_closed(self.data, folder, source, number, 300, 360)
        self.clock += 1
        engine.step()
        self.assertEqual(calls, [first[1], source.name])
        self.clock += 95
        engine.step()
        self.clock += 1
        self.assertGreater(engine.step(), 1)

    def test_a_recording_closed_during_inference_is_seen_before_the_next_periodic_scan(self):
        first = self.closed()
        calls, created = [], []

        def work(path):
            calls.append(path.name)
            if not created:
                created.append(self.closed())
                directory = path.parent / audio.CLOSED
                stamp = directory.stat().st_mtime + 2
                os.utime(directory, (stamp, stamp))
            return recognized(path)

        engine = self.engine(work)
        engine.step()
        self.clock += 1
        engine.step()
        self.assertEqual(calls, [first[1], created[0][1]])
        self.assertTrue(results.validate_success(self.data, *created[0])["history_usable"])

    def test_a_slow_job_does_not_hold_up_the_next_free_slot(self):
        items = [self.closed(room) for room in "ABC"]
        released = Event()

        def recognize(path):
            if path.parent == items[0][0]:
                self.assertTrue(released.wait(8))
            if path.parent == items[2][0]:
                released.set()
            return recognized(path)

        engine = self.engine(recognize)
        with patch.object(engine, "_candidate", side_effect=items + [None]):
            engine.step()
        self.assertEqual(engine.snapshot()["counts"]["complete"], 3)
        self.assertEqual(max(s["parallel"]["active"] for s in self.states), 2)

    def test_changed_audio_is_kept_and_a_peer_can_still_commit(self):
        changed, good = self.closed("A"), self.closed("B")
        paired = Barrier(2, timeout=8)

        def recognize(path):
            paired.wait()
            if path.parent == changed[0]:
                with path.open("ab") as stream:
                    stream.write(b"replaced")
            return recognized(path)

        engine = self.engine(recognize, cleanup_enabled=True)
        engine.step()
        self.assertTrue((changed[0] / changed[1]).is_file())
        self.assertFalse(results.result_path(self.data, *changed).exists())
        self.assertTrue(results.validate_success(self.data, *good)["history_usable"])


class StatusPublication(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.ctx = {"instance_id": "synthetic", "data": temp.name}
        scope = worker.protocol.ensure(self.ctx)
        self.path = worker.protocol.paths(self.ctx)["status"]
        identity = {"state": "alive", "pid": 1, "created": 100.0}
        self.publish = worker.Publisher(self.ctx, "boot", identity, dict(identity, pid=2), scope)
        self.assertTrue(self.publish(worker.empty_summary("starting")))
        self.previous = self.path.read_bytes()

    def denied(self, code=5, path=None):
        error = PermissionError("synthetic share conflict")
        error.winerror = code
        error.filename2 = os.fspath(path or self.path)
        return error

    def test_reader_briefly_blocks_status_replace(self):
        replace = os.replace
        errors = [self.denied(code) for code in (5, 32, 33)]

        def busy(source, target):
            self.assertEqual(target, self.path)
            if errors:
                raise errors.pop(0)
            return replace(source, target)

        with patch.object(os, "replace", busy), patch.object(worker.time, "sleep") as sleep:
            self.assertTrue(self.publish(worker.empty_summary("processing")))
        self.assertFalse(self.publish.failed)
        self.assertEqual(sleep.call_count, 3)
        self.assertLessEqual(sum(c.args[0] for c in sleep.call_args_list), .101)
        status = worker.protocol.read_record(self.path)
        self.assertEqual((status["sequence"], status["summary"]["state"]), (2, "processing"))
        self.assertFalse(list(self.path.parent.glob("*.tmp")))

    def test_persistent_lock_or_unrelated_io_error_fails_closed(self):
        for error, attempts in ((self.denied(), 4), (self.denied(112), 1),
                                (self.denied(path=self.path.with_name("other.json")), 1)):
            with self.subTest(error=error), patch.object(worker.time, "sleep"), patch.object(
                    worker.protocol, "write_record", side_effect=error) as write:
                self.assertFalse(self.publish(worker.empty_summary("idle")))
                self.assertTrue(self.publish.failed)
                self.assertEqual(write.call_count, attempts)
                self.assertEqual(self.path.read_bytes(), self.previous)

    def test_scope_is_rechecked_after_waiting_for_reader(self):
        with (patch.object(worker.time, "sleep"),
              patch.object(worker.protocol, "write_record", side_effect=self.denied()) as write,
              patch.object(audio, "data_scope", side_effect=[self.publish.scope, {}])):
            self.assertFalse(self.publish(worker.empty_summary("idle")))
        self.assertTrue(self.publish.failed)
        self.assertEqual(write.call_count, 1)
        self.assertEqual(self.path.read_bytes(), self.previous)


if __name__ == "__main__":
    unittest.main()
