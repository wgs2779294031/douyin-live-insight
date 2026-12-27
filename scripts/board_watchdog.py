#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""看板看护器。默认每 10 秒直连 /api/health，故障后拉起并在 60 秒内复探。

以 HTTP 200 判活，连续恢复失败时告警。使用 python.exe + CREATE_NO_WINDOW，
保证看板能正常输出日志。看护退出时保留看板。

用法
----
    python scripts/board_watchdog.py             # 常驻（正常形态，开机自启走它）
    python scripts/board_watchdog.py --once      # 只探一轮并退出（人工冒烟用，不写 pidfile）
    python scripts/board_watchdog.py --interval 10
"""
from __future__ import annotations

import argparse
from contextlib import suppress
import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Callable, Optional

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
BOARD_SCRIPT = ROOT / "scripts" / "assist_board_server.py"
VENV_PY = ROOT / ".venv" / "Scripts" / "python.exe"
PIDFILE = DATA / "board_watchdog.pid"
LOG_PATH = DATA / "board_watchdog.log"
BOARD_LOG = DATA / "board_server.log"

BOARD_PORT = 8765
# /snapshot 需要鉴权，免鉴权的 /api/health 用于本地探活。
SNAPSHOT_URL = "http://127.0.0.1:%d/api/health" % BOARD_PORT
HEALTH_URL = SNAPSHOT_URL       # 语义别名（老测试仍引用 SNAPSHOT_URL）
PROBE_TIMEOUT = 5.0          # 单次探活超时（秒）。3s 太紧：看板刚起时首个请求
                             # 要抢 GIL + 建连接，实测偶尔超 3s，会被误判成死。
PROBE_EVERY = 10.0           # 探活间隔（秒）
LAUNCH_WAIT = 60.0           # 拉起后等复探的总时长（秒）
LAUNCH_POLL = 2.0            # 复探轮询间隔（秒）
FAIL_LIMIT = 3               # 连续拉起失败多少次告警

sys.path.insert(0, str(Path(__file__).resolve().parent))
from process_info import pid_alive  # noqa: E402
from watch_records import rotate_log, watchdog_log  # noqa: E402
try:                          # 告警是尽力而为：notify 挂掉不能让看护瘫痪
    import notify  # noqa: E402
except Exception:             # pragma: no cover - 环境异常兜底
    notify = None

# 绕过系统代理，避免代理故障影响本机探活。
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def log(msg: str) -> None:
    watchdog_log("看板看护", LOG_PATH, msg)


def board_alive(timeout: float = PROBE_TIMEOUT,
                url: str = SNAPSHOT_URL) -> bool:
    """直连健康端点，只有 HTTP 200 表示正常。"""
    try:
        with _OPENER.open(url, timeout=timeout) as r:
            return int(getattr(r, "status", None) or r.getcode()) == 200
    except Exception:
        return False


def resolve_python() -> str:
    """跑看板用的解释器：优先仓内 venv（六路同一套依赖），否则当前解释器。"""
    with suppress(Exception):
        if VENV_PY.exists():
            return str(VENV_PY)
    return sys.executable


def launch_board(python_exe: Optional[str] = None,
                 log_path: Optional[Path] = None) -> subprocess.Popen:
    """隐藏启动，日志不可写时回落到 DEVNULL，Popen 复制句柄后关闭父进程副本。"""
    exe = python_exe or resolve_python()
    path = Path(log_path) if log_path else BOARD_LOG
    fh = subprocess.DEVNULL
    with suppress(Exception):
        fh = open(path, "ab", buffering=0)
    try:
        return subprocess.Popen(
            [exe, str(BOARD_SCRIPT)], cwd=str(ROOT),
            stdin=subprocess.DEVNULL, stdout=fh, stderr=fh,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    finally:
        with suppress(Exception):
            if fh is not subprocess.DEVNULL:
                fh.close()


def wait_until_alive(seconds: float = LAUNCH_WAIT, interval: float = LAUNCH_POLL,
                     probe: Callable[[], bool] = board_alive) -> bool:
    """拉起后复探：到期前探到 200 返回 True。"""
    deadline = time.time() + seconds
    while True:
        if probe():
            return True
        if time.time() >= deadline:
            return False
        time.sleep(interval)


# ---------------------------------------------------------------- 告警 / 防双开

def alert_human(text: str, key: str = "board-watch",
                cooldown: float = 1800.0) -> bool:
    """飞书告警（webhook 通道现成）；通道不可用时只落日志，绝不抛。"""
    if notify is None:
        log("告警通道不可用（notify 未加载），仅落日志：%s" % text)
        return False
    try:
        return bool(notify.send_text(text, key=key, cooldown=cooldown))
    except Exception as e:
        log("告警发送失败：%s" % e)
        return False


def _read_pid(path: Path) -> int:
    try:
        return int(Path(path).read_text(encoding="utf-8").strip())
    except Exception:
        return 0


def acquire_pidfile(path: Path = PIDFILE, alive: Callable[[int], bool] = pid_alive) -> bool:
    """True=本实例拿到看守权；False=已有活着的看护器（防双开）。"""
    pid = _read_pid(path)
    if pid and pid != os.getpid() and alive(pid):
        return False
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(str(os.getpid()), encoding="utf-8")
    return True


class Guard:
    """探活、拉起、复探及连续失败计数。只报告通知通道已确认的送达。"""

    def __init__(self, probe: Callable[[], bool] = board_alive,
                 launch: Callable[[], object] = launch_board,
                 wait: Callable[[], bool] = wait_until_alive,
                 alert: Callable[..., bool] = alert_human,
                 fail_limit: int = FAIL_LIMIT):
        self.probe, self.launch, self.wait = probe, launch, wait
        self.alert, self.fail_limit = alert, fail_limit
        self.fails = self.revives = 0

    def _alert(self, text: str, key: str) -> bool:
        """告警是尽力而为：通道抛异常绝不能把看护循环打崩。"""
        try:
            return bool(self.alert(text, key=key))
        except Exception as e:
            log("告警调用失败（忽略，继续看护）：%s" % e)
            return False

    def tick(self) -> str:
        """返回 alive / revived / revive_failed / need_human。"""
        if self.probe():
            if self.fails:
                log("看板已恢复，连续失败计数 %d 清零" % self.fails)
                self.fails = 0
            return "alive"

        log("探活失败：%s 无响应 → 拉起看板" % SNAPSHOT_URL)
        try:
            self.launch()
        except Exception as e:
            log("拉起失败：%s" % e)

        if self.wait():
            self.revives += 1
            self.fails = 0
            log("看板已复活（累计第 %d 次），%s 恢复 200" % (self.revives, SNAPSHOT_URL))
            self._alert("[看板] 8765 曾掉线，看护器已自动拉起（本轮无需人工）",
                        "board-relaunch")
            return "revived"

        self.fails += 1
        log("拉起后复探 %.0fs 仍失败（连续 %d/%d）"
            % (LAUNCH_WAIT, self.fails, self.fail_limit))
        if self.fails >= self.fail_limit:
            sent = self._alert(f"[看板] 看护拉起 {self.fails} 次仍失败，需人工介入", "board-watch")
            outcome = "已告警" if sent else "告警未确认送达"
            log(f"{outcome}，连续 {self.fails} 次拉起无效，计数清零后继续重试")
            self.fails = 0
            return "need_human"
        return "revive_failed"


# ---------------------------------------------------------------- main

def _rotate_log(max_bytes: int = 5 * 1024 * 1024) -> None:
    rotate_log(LOG_PATH, max_bytes)


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description="看板看护：端口探活 + 死了自动拉起")
    ap.add_argument("--once", action="store_true",
                    help="只探一轮就退出（人工冒烟；不写 pidfile、不常驻）")
    ap.add_argument("--interval", type=float, default=PROBE_EVERY,
                    help="探活间隔秒数（默认 %.0f）" % PROBE_EVERY)
    args = ap.parse_args(argv)

    DATA.mkdir(parents=True, exist_ok=True)
    _rotate_log()

    # 显式传依赖（而不是吃 Guard 的默认参数）：调用时解析，便于测试与热替换
    guard = Guard(probe=board_alive, launch=launch_board,
                  wait=wait_until_alive, alert=alert_human)
    if args.once:
        action = guard.tick()
        print("once: %s（board_alive=%s）" % (action, board_alive()))
        return 0 if action in ("alive", "revived") else 1

    if not acquire_pidfile():
        log("已有看护器在跑（pid=%d），本实例退出（防双开）" % _read_pid(PIDFILE))
        return 0

    for sig_name in ("SIGINT", "SIGTERM"):
        with suppress(Exception):
            signal.signal(getattr(signal, sig_name), signal.default_int_handler)

    log("启动：探活 %s（每 %.0fs / 超时 %.0fs）｜拉起后复探 %.0fs｜连续 %d 次失败告警｜pid=%d"
        % (SNAPSHOT_URL, args.interval, PROBE_TIMEOUT, LAUNCH_WAIT, FAIL_LIMIT, os.getpid()))
    try:
        while True:
            guard.tick()
            time.sleep(max(1.0, args.interval))
    except KeyboardInterrupt:
        log("收到退出信号，退出（看板进程不随之退出）")
        return 0
    finally:
        with suppress(Exception):
            PIDFILE.unlink(missing_ok=True)     # 退出即清，防双开靠它


if __name__ == "__main__":
    sys.exit(main())
