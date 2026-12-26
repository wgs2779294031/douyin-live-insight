"""Bound the shared CPU model and adapt admissions on the sweep thread."""
from __future__ import annotations

import ctypes
import os
from pathlib import Path
import time
from typing import NamedTuple

from scripts import asr_protocol as protocol
from scripts import audio_segments as audio

LIMITS = (0, 1, 2, 3, 4, 8)
GIB = 1024 ** 3
SAMPLE_INTERVAL = 2.0


def prefer_recording():
    """Lower only this ASR process. Keep the recorder at its normal priority."""
    if os.name == "nt":
        try:
            api = ctypes.windll.kernel32
            # BELOW_NORMAL_PRIORITY_CLASS is best effort. Admission limits
            # still guard CPU and memory if Windows rejects this change.
            api.SetPriorityClass(ctypes.c_void_p(api.GetCurrentProcess()), 0x4000)
        except (AttributeError, OSError):
            pass


def _limit(value):
    if type(value) is not int or value not in LIMITS:
        raise ValueError("invalid_asr_limit")
    return value


def _settings(context):
    return Path(context["data"]) / ".local_app" / "asr-capacity.json"


def read_limit(context) -> int:
    record = protocol.read_record(_settings(context), limit=128)
    if record is None:
        return 0
    if set(record) != {"limit"}:
        raise ValueError("invalid_asr_limit")
    return _limit(record["limit"])


def write_limit(context, value) -> None:
    value = _limit(value)
    path = _settings(context)
    audio.data_scope(context["data"])
    audio._no_links(path.parent)
    path.parent.mkdir(exist_ok=True)
    audio.atomic_json(path, {"limit": value})


class _MemoryStatus(ctypes.Structure):
    _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
                ("total", ctypes.c_uint64), ("available", ctypes.c_uint64),
                ("unused", ctypes.c_uint64 * 5)]


class _Sample(NamedTuple):
    idle: int
    ticks: int
    total: int
    available: int


def _sample():
    if os.name != "nt":
        return None
    try:
        api = ctypes.windll.kernel32
        memory = _MemoryStatus(length=ctypes.sizeof(_MemoryStatus))
        idle, kernel, user = (ctypes.c_uint64() for _ in range(3))
        if (not api.GlobalMemoryStatusEx(ctypes.byref(memory))
                or not 0 <= memory.available <= memory.total or not memory.total
                or not api.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user))):
            return None
        # GetSystemTimes includes idle time in the kernel counter.
        return _Sample(idle.value, kernel.value + user.value, memory.total, memory.available)
    except (AttributeError, OSError):
        return None


class Capacity:
    def __init__(self, context, *, monotonic=time.monotonic):
        self.context, self.now = context, monotonic
        self._previous = _sample()
        self._next = monotonic() + SAMPLE_INTERVAL
        self._cores = getattr(os, "process_cpu_count", os.cpu_count)() or 1
        self._healthy = 0
        self._initial = True
        self._bound = False
        self.limit = 1
        self.reason = "warming_up"
        self._plan(self._previous, self._read_ceiling())

    def _read_ceiling(self):
        try:
            self.configured = read_limit(self.context)
            # Keep roughly three CPU threads per automatic lane on larger
            # machines. Manual ceilings still obey the hardware/memory plan.
            return self.configured or min(max(LIMITS), max(2, self._cores // 6))
        except (ValueError, OSError):
            self.configured = 1
            return 0

    def _plan(self, current, ceiling, model_size=0):
        if current is None or not ceiling:
            self.capacity, self.reason = 1, "unknown"
        else:
            # Reserve 3 GiB for other work, and extra space for larger local models.
            per_worker = max(3 * GIB // 2, 2 * model_size + GIB // 2)
            available = (current.available - 3 * GIB) // per_worker
            hardware = min(self._cores // 4, (current.total // GIB - 4) // 3)
            self.capacity = max(1, min(hardware, ceiling, available))
            if self.capacity == 1:
                self.reason = "memory_pressure" if available < 2 else "single"
            elif self.reason in {"unknown", "single"}:
                self.reason = "warming_up"
        self.limit = min(self.limit, self.capacity)

    def model_options(self, model_size):
        # Only the first load binds the model. A pre-load preference can still change.
        if not self._bound:
            self._plan(_sample(), self._read_ceiling(), model_size)
            self._bound = True
        threads = max(1, min(4, self._cores // (2 * self.capacity)))
        return {"num_workers": self.capacity, "cpu_threads": threads}

    def load_failed(self):
        # Any new load still needs the sweep's durable retry budget and cooldown.
        self._bound = True
        self.capacity = self.limit = 1
        self.reason = "single"

    def refresh(self, backlog: bool) -> int:
        now = self.now()
        if now < self._next:
            return self.limit
        self._next = now + SAMPLE_INTERVAL
        ceiling = self._read_ceiling()
        previous, self._previous = self._previous, _sample()
        current = self._previous
        if not self._bound:
            self._plan(current, ceiling)
        ceiling = min(self.capacity, ceiling)
        if not ceiling or current is None:
            reason = "unknown"
        elif current.available < max(2 * GIB, current.total // 10):
            reason = "memory_pressure"
        elif ceiling == 1:
            reason = "single"
        elif previous is None:
            reason = "warming_up"
        else:
            ticks, idle = current.ticks - previous.ticks, current.idle - previous.idle
            if ticks <= 0 or not 0 <= idle <= ticks:
                reason = "unknown"
            elif idle * 100 <= ticks * 15:
                reason = "cpu_pressure"
            else:
                self.limit = min(self.limit, ceiling)
                self.reason = "normal" if backlog else "idle"
                if backlog and idle * 100 >= ticks * 35 and current.available >= max(4 * GIB, current.total // 5):
                    self._healthy += 1
                    if self._initial or self._healthy >= 3:
                        self.limit = min(ceiling, self.limit + 1)
                        self._healthy, self._initial = 0, False
                else:
                    self._healthy = 0
                return self.limit
        self.limit, self.reason = 1, reason
        self._healthy, self._initial = 0, False
        return self.limit
