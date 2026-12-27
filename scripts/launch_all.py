# -*- coding: utf-8 -*-
"""客户 CLI 委托 local_app.py start，参数以该入口 --help 为准。

以下辅助函数兼容旧脚本导入。旧式按 PID 清理和独立启动均不接入客户 CLI。
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = ROOT / ".venv" / "Scripts" / "python.exe"
DATA = ROOT / "data"
SCRIPT = "scripts\\run_watchdog.py"

sys.path.insert(0, str(Path(__file__).resolve().parent))
import anchor_roster  # noqa: E402

# 保留三元组视图。强制既有状态时，读取失败也不得暴露迁移种子。
def _bootstrap_anchors():
    try:
        roster, _created = anchor_roster.ensure()
        legacy = anchor_roster.as_legacy_anchors(roster)
        if legacy:
            return legacy
    except Exception:
        pass
    if os.environ.get("WB_REQUIRE_EXISTING_STATE") == "1":
        return []
    return [(a["tag"], a["sec_uid"], a["tag"]) for a in anchor_roster.SEED]

ANCHORS = _bootstrap_anchors() if __name__ != "__main__" else []


def _no_window_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _run_hidden(cmd) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace",
                          creationflags=_no_window_flags())


def pidfile_path(name: str) -> Path:
    # 和 run_watchdog 写入的文件名一致，name 为中文 tag。
    return DATA / ("watchdog_%s.pid" % name)


def _instance_pid(path):
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except Exception:
        return None


def instance_running(name: str) -> bool:
    """pidfile 指向仍在运行的 Python 实例。"""
    pid = _instance_pid(pidfile_path(name))
    if pid is None:
        return False
    r = _run_hidden(["tasklist", "/FI", "PID eq %d" % pid, "/FO", "CSV"])
    return "python.exe" in (r.stdout or "")


def kill_instance(name: str) -> None:
    """按 pidfile 杀整棵进程树（/T 连带 watch 子进程），并清 pidfile。"""
    pf = pidfile_path(name)
    pid = _instance_pid(pf)
    if pid is None:
        return
    _run_hidden(["taskkill", "/F", "/T", "/PID", str(pid)])
    try:
        pf.unlink()
    except Exception:
        pass


def launch(name: str, sec_uid: str, tag: str, headless: bool = False,
           llm: bool = True) -> None:
    if instance_running(tag):
        print("[skip] %s 已在运行（pidfile 活）" % tag)
        return
    env = os.environ.copy()
    # 清掉父进程残留的无头开关，默认保留可供人工验证的浏览器窗口。
    if headless:
        env["WATCH_HEADLESS"] = "1"
    else:
        env.pop("WATCH_HEADLESS", None)
    cmd = [str(PY), SCRIPT, "--sec-uid", sec_uid, "--tag", tag, "--start"]
    if llm:
        cmd.append("--llm")
    subprocess.Popen(
        cmd,
        cwd=str(ROOT), env=env,
        # Watchdogs have their own file logs. Do not retain a health caller's pipes.
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=_no_window_flags(),
    )
    print("[ok] 已拉起 %s（%s%s）"
          % (name, tag, "，无头（会被风控抓验证码）" if headless else "，有头"))


def kill_browser() -> int:
    """仅按监控 profile 选择旧浏览器，避免人工验证时复用旧的无头实例。"""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import run_watchdog as rw
        profile = rw.resolve_profile()
        pids = rw._profile_pids(profile)
    except Exception as e:  # noqa: BLE001 诊断类操作，失败不阻断主流程
        print("[fix] 查旧浏览器进程失败（忽略）：%s" % e)
        return 0
    for pid in pids:
        _run_hidden(["taskkill", "/PID", str(pid), "/T", "/F"])
    if pids:
        time.sleep(3)          # 等 profile 锁释放，否则新实例会撞 SingletonLock
    return len(pids)


def _legacy_main() -> int:
    ap = argparse.ArgumentParser(description="手动/开机拉起全部主播监控实例（隐藏形态）")
    ap.add_argument("--kill", action="store_true", help="先杀掉全部旧实例再拉起")
    ap.add_argument("--headed", action="store_true",
                    help="（兼容旧用法：现在默认就是有头，本参数无副作用）")
    ap.add_argument("--headless", action="store_true",
                    help="本次强制无头（无人值守/云端）。⚠️ 桌面场景别用：无头指纹"
                         "会被抖音给验证码中间页，而且人看不到窗口、没法过验证码")
    ap.add_argument("--no-llm", action="store_true",
                    help="纯采集模式：不带 --llm（零 token，事后画像用 "
                         "portrait_backfill.py 按需补）")
    ap.add_argument("--fix-captcha", action="store_true",
                    help="人工过验证码专用：杀掉全部实例**和浏览器**，重新拉起"
                         "**不最小化**的有头窗口，然后人在窗口里过验证码。"
                         "（只 --kill 不行：浏览器没关的话会被原样复用，还是那个被拦的实例）")
    ap.add_argument("--browser", choices=["chrome", "edge"], default=None,
                    help="切监控浏览器（2026-10-27）：本机 Chrome 是 32 位"
                         "（2 GB 地址空间上限），Edge 是 64 位。exe 与 profile 一起换。"
                         "★ 换之前必须先关掉旧浏览器，否则新实例会复用旧的那一个。")
    args = ap.parse_args()

    if args.browser:
        # 子进程继承 os.environ，所以在这里设一次就够了（watch 和 record 都会带上）
        os.environ["WATCH_BROWSER"] = args.browser
        print("[browser] 本次使用 %s（profile 随之切换）" % args.browser)

    if not PY.exists():
        print("venv python 不存在：%s" % PY)
        return 1
    DATA.mkdir(parents=True, exist_ok=True)

    roster, fell_back = anchor_roster.ensure()
    if fell_back:
        print("[warn] anchors.json 缺失或损坏，已用内置种子重建"
              "（原文件若存在已改名 .broken-<时间戳>）")

    entries = [a for a in roster["anchors"] if a.get("watch")]
    if args.kill or args.fix_captcha:
        # --kill 连「已停用」的也杀：用户刚把 enabled 改 false 时进程可能还活着，
        # 只杀 enabled 会留下孤儿。
        for a in entries:
            kill_instance(a["tag"])

    if args.fix_captcha:
        print("[fix] 全部实例已停，接着关浏览器（不关的话新实例会复用被拦的那个）...")
        n = kill_browser()
        print("[fix] 已关闭浏览器主进程 %d 个" % n)
        # 保留窗口给人工操作：ensure_browser 拉起后不最小化
        os.environ["WATCH_NO_MINIMIZE"] = "1"
        print("[fix] 接下来拉起的浏览器窗口**不会最小化**，请在弹出的窗口里过验证码/扫码。")
        print("[fix] 处理完它自己会继续跑，不用再执行别的命令。")

    started = skipped = 0
    # 参数会覆盖名册里的 llm 意愿，提醒操作者本次不会生成建议。
    if args.no_llm:
        would = [a["tag"] for a in entries
                 if a.get("llm") and a.get("enabled", True)]
        if would:
            print("[warn] --no-llm 本次不启动 LLM 层，但名册里这些路 llm=true：%s"
                  % "、".join(would))
            print("[warn] 实时页的「观众在问什么 / LLM 给主播的建议」会一直空白。"
                  "要 LLM 就去掉 --no-llm。")
    for a in entries:
        if not a.get("enabled", True):
            print("[skip] %s 名册里已停用（enabled=false）" % a["tag"])
            skipped += 1
            continue
        launch(a["tag"], a["sec_uid"], a["tag"], headless=args.headless,
               llm=bool(a.get("llm")) and not args.no_llm)
        started += 1
    print("[roster] 尝试拉起 %d 路，跳过停用 %d 路" % (started, skipped))
    return 0


def main(argv=None) -> int:
    """Compatibility CLI: all customer starts use the single local application."""
    from local_app import main as application_main
    return application_main(["start", *(sys.argv[1:] if argv is None else argv)])


if __name__ == "__main__":
    sys.exit(main())
