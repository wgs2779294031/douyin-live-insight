# -*- coding: utf-8 -*-
"""Windows 控制台闪现诊断。按可见窗口而非单一 node 进程定位，兼顾 conhost。
示例 python scripts/find_black_window.py --minutes 30
"""
from __future__ import annotations

import argparse
import ctypes
import csv
import io
import subprocess
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "_cap" / "blackwin.log"
u32 = ctypes.windll.user32


def _visible_windows(target, capacity):
    result = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def collect(handle, _):
        if not u32.IsWindowVisible(handle):
            return True
        pid = ctypes.c_ulong()
        u32.GetWindowThreadProcessId(handle, ctypes.byref(pid))
        if target is None or target == pid.value:
            title = ctypes.create_unicode_buffer(capacity)
            u32.GetWindowTextW(handle, title, capacity)
            result.append((int(handle), pid.value, title.value))
        return True

    u32.EnumWindows(collect, 0)
    return result


def windows_of(pid: int):
    return [] if pid is None else [title for _, _, title in _visible_windows(pid, 260)]


def all_visible_windows():
    return _visible_windows(None, 300)


def node_pids():
    r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq node.exe", "/FO", "CSV", "/NH"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    pids = []
    for row in csv.reader(io.StringIO(r.stdout or "")):
        if len(row) >= 2 and row[0].lower().startswith("node"):
            try:
                pids.append(int(row[1]))
            except Exception:
                pass
    return pids


def detail(pid: int) -> str:
    r = subprocess.run(["wmic", "process", "where", "processid=%d" % pid,
                        "get", "ParentProcessId,CommandLine", "/format:list"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    parts = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
    return " | ".join(parts)[:400]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=30)
    ap.add_argument("--interval", type=float, default=2.0)
    args = ap.parse_args()

    OUT.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.time() + args.minutes * 60
    seen = set()
    hits = 0
    with open(OUT, "a", encoding="utf-8") as f:
        f.write("\n===== probe start %s (%.0f min) =====\n"
                % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), args.minutes))
        while time.time() < deadline:
            suspects = []
            for _hwnd, pid, title in all_visible_windows():
                low = (title or "").lower()
                if ("node.exe" in low or low.startswith("c:")
                        or "cmd.exe" in low or "命令提示符" in title):
                    suspects.append((pid, title))
            for pid, title in suspects:
                key = (pid, title)
                line = "[%s] 窗口 pid=%d 标题=%r  %s" % (
                    datetime.now().strftime("%H:%M:%S"), pid, title, detail(pid))
                f.write(line + "\n")
                f.flush()
                if key not in seen:
                    seen.add(key)
                    hits += 1
                    print(line[:260], flush=True)
            time.sleep(args.interval)
        f.write("===== probe end %s，命中 %d =====\n"
                % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), hits))
    print("完成，命中 %d 次，日志 %s" % (hits, OUT))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
