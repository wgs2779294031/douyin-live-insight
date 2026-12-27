#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""看板 SSH 反向转发。OpenSSH 将远端回环端口转到本机看板，由远端代理提供 TLS。

直接等待本轮 ssh 子进程，退出后延时重连。--once 仅读取看护进程状态。

用法
----
    python scripts/board_tunnel.py              # 常驻（开机自启走它）
    python scripts/board_tunnel.py --once       # 只探一次（看当前是否在跑）
"""
from __future__ import annotations

import argparse
from contextlib import suppress
import os
import subprocess
import sys
import time
from pathlib import Path

if __package__:
    from .process_info import pid_alive
else:
    from process_info import pid_alive

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
PIDFILE = DATA / "board_tunnel.pid"
LOG_PATH = DATA / "board_tunnel.log"
KEY = Path(os.path.expanduser("~")) / ".ssh" / "id_ed25519_board"

REMOTE_HOST = "47.86.41.209"
REMOTE_PORT = 18765          # ECS 上的回环端口（nginx 8443 反代到这里）
LOCAL_PORT = 8765            # 本机看板
RETRY_SECONDS = 5.0


def log(msg: str) -> None:
    line = "[隧道 %s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    with suppress(Exception):
        print(line, flush=True)
    with suppress(OSError):
        DATA.mkdir(parents=True, exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")


def build_cmd(host: str = REMOTE_HOST, remote_port: int = REMOTE_PORT,
              local_port: int = LOCAL_PORT, key: Path = KEY) -> list:
    return [
        "ssh", "-N",
        "-i", str(key),
        "-o", "BatchMode=yes",              # 只用 key，绝不弹密码（无窗口时会卡死）
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ServerAliveInterval=30",
        "-o", "ServerAliveCountMax=3",
        "-o", "TCPKeepAlive=yes",
        "-o", "ExitOnForwardFailure=yes",   # 端口被占就退出，别假装活着
        "-R", "%d:127.0.0.1:%d" % (remote_port, local_port),
        "root@%s" % host,
    ]


def _read_pid():
    if PIDFILE.exists():
        with suppress(OSError, ValueError):
            return int(PIDFILE.read_text(encoding="utf-8").strip())
    return None


def acquire_pidfile() -> bool:
    DATA.mkdir(parents=True, exist_ok=True)
    old = _read_pid()
    if old and old != os.getpid() and pid_alive(old):
        return False
    PIDFILE.write_text(str(os.getpid()), encoding="utf-8")
    return True


def run_forever(host: str, remote_port: int, local_port: int) -> int:
    if not acquire_pidfile():
        log("已有隧道看护在跑（pidfile 活），本实例退出")
        return 0
    if not KEY.exists():
        log("找不到私钥 %s —— 先在 ECS 的 authorized_keys 里登记公钥" % KEY)
        return 2
    log("启动：本机 %d -> %s:%d（每 %ds 检查一次子进程）"
        % (local_port, host, remote_port, int(RETRY_SECONDS)))
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        while True:
            fh = subprocess.DEVNULL
            with suppress(OSError):
                fh = open(LOG_PATH, "ab", buffering=0)
            try:
                proc = subprocess.Popen(
                    build_cmd(host, remote_port, local_port),
                    stdin=subprocess.DEVNULL, stdout=fh, stderr=fh,
                    creationflags=flags)
            finally:
                with suppress(Exception):
                    if fh is not subprocess.DEVNULL:
                        fh.close()
            log("ssh 已起 pid=%d" % proc.pid)
            rc = proc.wait()
            log("ssh 退出 rc=%s，%.0fs 后重连" % (rc, RETRY_SECONDS))
            time.sleep(RETRY_SECONDS)
    finally:
        with suppress(OSError):
            PIDFILE.unlink(missing_ok=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="看板 SSH 反向隧道（常驻，断了自动重连）")
    ap.add_argument("--host", default=REMOTE_HOST)
    ap.add_argument("--remote-port", type=int, default=REMOTE_PORT)
    ap.add_argument("--local-port", type=int, default=LOCAL_PORT)
    ap.add_argument("--once", action="store_true", help="只报告当前状态，不常驻")
    args = ap.parse_args(argv)

    if args.once:
        alive = False
        pid = _read_pid()
        if pid is not None:
            with suppress(OSError, ValueError):
                alive = pid_alive(pid)
        log("状态：%s（pidfile=%s）" % ("在跑" if alive else "未运行", PIDFILE))
        return 0 if alive else 1

    return run_forever(args.host, args.remote_port, args.local_port)


if __name__ == "__main__":
    sys.exit(main())
