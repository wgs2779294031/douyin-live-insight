"""Read process state without acquiring ownership or sending a Windows signal."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import os


@contextmanager
def _query(pid, handle=None):
    """Borrow an existing Popen handle or open exactly the requested PID."""
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    api.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(ctypes.c_ulonglong)] * 4
    if handle is not None:
        yield api, wintypes.HANDLE(int(handle))
        return
    api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    api.OpenProcess.restype = wintypes.HANDLE
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    owned = api.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    try:
        yield api, owned
    finally:
        if owned:
            api.CloseHandle(owned)


def _active(api, handle):
    code = wintypes.DWORD()
    if not api.GetExitCodeProcess(handle, ctypes.byref(code)):
        return None  # A rejected process query cannot prove exit.
    return code.value == 259  # STILL_ACTIVE


def _created(api, handle):
    stamps = [ctypes.c_ulonglong() for _ in range(4)]
    if not api.GetProcessTimes(handle, *(ctypes.byref(t) for t in stamps)):
        raise OSError
    return stamps[0].value / 1e7 - 11644473600.0  # FILETIME to Unix seconds


def windows_identity(pid, handle=None):
    """Read both fields from the same handle. Access denied does not mean dead."""
    result = {"state": "unknown", "pid": pid, "created": None}
    try:
        with _query(pid, handle) as (api, proc):
            if not proc:
                if handle is None and ctypes.get_last_error() in (87, 1168):
                    result["state"] = "dead"
            else:
                active = _active(api, proc)
                if active:
                    result.update(state="alive", created=_created(api, proc))
                elif active is False:
                    result["state"] = "dead"
    except Exception:
        return {"state": "unknown", "pid": pid, "created": None}
    return result


def pid_alive(pid: int) -> bool:
    """Compatibility probe only. Never use os.kill(pid, 0) on Windows."""
    if pid <= 0:
        return False
    if os.name == "nt":
        # A binding failure must propagate so callers do not discard a valid pidfile.
        with _query(pid) as (api, proc):
            return bool(proc) and bool(_active(api, proc))
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def process_create_time(pid: int) -> float | None:
    if pid > 0 and os.name == "nt":
        try:
            with _query(pid) as (api, proc):
                return _created(api, proc) if proc else None
        except Exception:
            return None
    return None
