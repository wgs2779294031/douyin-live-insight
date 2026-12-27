#!/usr/bin/env python
"""每个标签独占一个 watch 子树。连续五次存活不足 60 秒则熔断，否则退避重启。

客户安装的共享浏览器由应用管理，角色只验证归属。独立部署每 30 秒检查
调试端口，故障时串行恢复浏览器，保持原有 watch 继续运行。

用法
----
    python scripts/run_watchdog.py --sec-uid <MS4w...> --tag <标签> --start --llm
环境变量
----
    WATCH_CHROME           chrome 可执行文件路径（默认自动探测）
    WATCH_BROWSER_PROFILE  浏览器 user-data-dir（Windows 默认 D:/wb-browser-profile，
                           其他平台默认 <仓库>/browser-profile）
    WATCH_NODE / WATCH_CDP 透传给 watch 脚本（见 watch_anchor_live.resolve_*）
    WATCH_HEADLESS=1       无头启动浏览器（云端/Docker 用；扫码需另用 CDP 截图）
"""
from __future__ import annotations

import argparse
from contextlib import suppress
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from scripts.local_installation import bootstrap_entry, installed_layout
bootstrap_entry()
from file_lock import FileLock, atomic_json  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import notify  # noqa: E402  告警推送（缺凭据/失败时静默）
from scripts.record_io import observed_by
from watch_records import read_object, rotate_log, watchdog_log
from scripts.local_context import (activate_customer_environment, browser_owner_valid,
    customer_stop_requested, load_customer_context, publish_role_ready, validate_role_tag)

CUSTOMER = load_customer_context()
activate_customer_environment(CUSTOMER)
DATA = Path(CUSTOMER["data"]) if CUSTOMER else ROOT / "data"


def _notify(*args, **kwargs):
    if CUSTOMER:
        kwargs["config_path"] = CUSTOMER["config"]
    return notify.send_text(*args, **kwargs)

_CUSTOMER_IDENTITY = None

RESTART_BACKOFF = [60, 120, 240, 480, 900]   # 子进程退出后的重启退避（秒）
FAST_EXIT_SECONDS = 60                        # 存活短于该值视为「秒退」
FAST_EXIT_LIMIT = 5                           # 连续秒退次数上限
PORT_CHECK_SECONDS = 30                       # 浏览器体检间隔
DEBUG_PORT = CUSTOMER["cdp_port"] if CUSTOMER else 9222

_LOG_PATH: Optional[Path] = None              # 文件日志路径（main 里按 tag 定）

# WATCH_BROWSER 同时决定可执行文件候选、进程名和独立登录目录。
_BROWSER_CANDIDATES: Dict[str, List[str]] = {
    "chrome": [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ],
    "edge": [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ],
}
_CHROME_CANDIDATES = _BROWSER_CANDIDATES["chrome"]


def log(msg: str) -> None:
    watchdog_log("看门狗", _LOG_PATH, msg)


def browser_name(env: Optional[Dict[str, str]] = None) -> str:
    """默认优先 Edge（避免旧版 32 位 Chrome 地址空间受限），可指定 WATCH_BROWSER。"""
    env = os.environ if env is None else env
    explicit = (env.get("WATCH_BROWSER") or "").strip().lower()
    if explicit in ("chrome", "edge"):
        return explicit
    # 没显式指定：有 Edge 就用 Edge，没有才退回 Chrome（云/Linux 上没有 Edge）
    return "edge" if any(Path(p).exists() for p in _BROWSER_CANDIDATES.get("edge", [])) else "chrome"


def resolve_chrome(env: Optional[Dict[str, str]] = None) -> Optional[str]:
    """定位浏览器可执行文件：WATCH_CHROME 显式指定 → PATH → WATCH_BROWSER 对应清单。"""
    env = os.environ if env is None else env
    installed = installed_layout()
    if installed is not None:
        selected = installed["browser_executable"]
        return str(selected) if selected is not None and selected.is_file() else None
    explicit = env.get("WATCH_CHROME") or ""
    if explicit:
        return explicit if Path(explicit).exists() else None
    cand = [shutil.which(name) for name in ("google-chrome", "chromium", "chrome")]
    browser = browser_name(env)
    cand.extend(_BROWSER_CANDIDATES[browser])
    if browser == "chrome" and env.get("LOCALAPPDATA"):
        cand.append(str(Path(env["LOCALAPPDATA"]) / "Google/Chrome/Application/chrome.exe"))
    return next((path for path in cand if path and Path(path).exists()), None)


def resolve_profile(env: Optional[Dict[str, str]] = None) -> str:
    """Windows 按浏览器保留各自登录目录，避免跨浏览器争用 SingletonLock。"""
    env = os.environ if env is None else env
    if env.get("WATCH_BROWSER_PROFILE"):
        return env["WATCH_BROWSER_PROFILE"]
    if os.name != "nt":
        return str(ROOT / "browser-profile")
    return "D:/wb-edge-profile" if browser_name(env) == "edge" else "D:/wb-browser-profile"


def port_alive(timeout: float = 3.0) -> bool:
    """调试端口是否可访问。"""
    try:
        with urllib.request.urlopen(
                "http://127.0.0.1:%d/json/version" % DEBUG_PORT, timeout=timeout):
            return True
    except Exception:
        return False


def clear_crash_flag(profile: str) -> None:
    """启动前重置崩溃标记，避免恢复流程阻塞页面。新建目录没有 Preferences。"""
    prefs = Path(profile) / "Default" / "Preferences"
    try:
        d = json.loads(prefs.read_text(encoding="utf-8"))
        prof = d.setdefault("profile", {})
        if prof.get("exit_type") != "Normal" or prof.get("exited_cleanly") is not True:
            prof.update(exit_type="Normal", exited_cleanly=True)
            prefs.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
            log("已清除浏览器崩溃恢复标记（%s）" % prefs)
    except FileNotFoundError:
        pass
    except Exception as e:
        log("清除崩溃标记失败（不影响启动）：%s" % e)


def clear_session_files(profile: str) -> int:
    """仅在新启动前清理旧标签快照，避免反复恢复导致内存耗尽。跳过锁定文件。"""
    sd = Path(profile) / "Default" / "Sessions"
    if not sd.is_dir():
        return 0
    n = 0
    for p in sd.iterdir():
        if not p.is_file() or not p.name.startswith(("Session_", "Tabs_")):
            continue
        with suppress(Exception):
            p.unlink()
            n += 1
    if n:
        log("已清空浏览器会话快照 %d 个（重启后不再恢复上一轮标签页）" % n)
    return n


def _proc_name(env: Optional[Dict[str, str]] = None) -> str:
    """当前浏览器的进程名。换 Edge 后必须跟着变 —— 否则找旧实例永远找不到。"""
    return "msedge.exe" if browser_name(env) == "edge" else "chrome.exe"


def _main_procs(name: str) -> list:
    """返回 (pid, cmdline)。优先 CIM，部分 Windows 的 wmic 会缺少命令行。"""
    def lines(command, timeout, **kwargs):
        result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
                                errors="replace", timeout=timeout, **kwargs)
        return (result.stdout or "").splitlines()

    ps = (
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
        "Get-CimInstance Win32_Process -Filter \"Name='%s'\" | "
        "Where-Object { $_.CommandLine -and $_.CommandLine -notlike '*--type=*' } | "
        "ForEach-Object { \"$($_.ProcessId)|$($_.CommandLine)\" }" % name
    )
    with suppress(Exception):
        output = lines(["powershell", "-NoProfile", "-Command", ps], 30,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        rows = []
        for line in output:
            pid, _, cmd = line.strip().partition("|")
            if pid.strip().isdigit() and cmd.strip():
                rows.append((int(pid.strip()), cmd))
        if rows:
            return rows
    # 后备：wmic（老系统；输出列是否完整不保证，仅作兜底）
    rows = []
    with suppress(Exception):
        for line in lines(["wmic", "process", "where", "name='%s'" % name,
                           "get", "ProcessId,CommandLine", "/format:csv"], 20):
            if "user-data-dir" in line.lower():
                pid = next((p for p in line.strip().split(",") if p.strip().isdigit()), None)
                if pid:
                    rows.append((int(pid), line))
    return rows


def _profile_pids(profile: str, env: Optional[Dict[str, str]] = None) -> list:
    """按当前浏览器进程名和 profile 选择旧实例，避免重启时争用同一目录。"""
    key = profile.replace("\\", "/").lower()
    return [pid for pid, cmd in _main_procs(_proc_name(env)) if key in cmd.replace("\\", "/").lower()]


_LAUNCH_LOCKS = threading.local()


def _acquire_launch_lock(timeout: float = 60.0) -> bool:
    """跨进程只让一个去拉浏览器（八路 watchdog 同时发现端口不通时会打群架）。"""
    directory = Path(CUSTOMER["data"]) if CUSTOMER else ROOT / "data"
    lock = FileLock(directory / ".chrome_launch", timeout=timeout)
    deadline = time.monotonic() + timeout
    while True:
        try:
            if lock.acquire(blocking=False):
                stack = getattr(_LAUNCH_LOCKS, "stack", [])
                stack.append(lock)
                _LAUNCH_LOCKS.stack = stack
                return True
        except OSError as exc:
            log("浏览器启动锁不可用：%s" % type(exc).__name__)
            return False
        if port_alive(timeout=0.8) or time.monotonic() >= deadline:
            return False
        time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))


def _release_launch_lock() -> None:
    stack = getattr(_LAUNCH_LOCKS, "stack", [])
    if stack:
        stack.pop().release()  # 稳定 sidecar 绝不 unlink；进程硬退出由内核释放锁。


CHROME_MARK = DATA / ".chrome_last_launch"
NEWBORN_GRACE = 150.0      # 刚起过的 Chrome 给 2.5 分钟初始化，别当尸体清掉
# 端口探测宽限（2026-10-27）：CDP 在内存吃紧时会短暂无响应，单次失败就杀 Chrome
# 会把活着的当尸体 —— 2026-10-27 17:35 就是这么把正常浏览器清掉重起的。
PORT_PROBE_TRIES = 3
PORT_PROBE_GAP = 5.0

# 标签页巡检：同一 URL 的重复 tab 直接关掉（2026-10-27）
_TAB_SWEEP_MARK = DATA / ".tab_sweep_last"
TAB_SWEEP_INTERVAL = 900.0      # 15 分钟内最多巡检一次，8 路都会调进来


def _debug_json(endpoint, timeout):
    url = "http://127.0.0.1:%d/json/%s" % (DEBUG_PORT, endpoint)
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", "replace"))


def _list_pages() -> list:
    try:
        return [t for t in _debug_json("list", 3) if t.get("type") == "page"]
    except Exception:
        return []


def sweep_duplicate_tabs(min_gap: float = TAB_SWEEP_INTERVAL) -> int:
    """只清理同一 URL 的重复页，保留不同直播间并记录标签页数量。"""
    with suppress(Exception):
        now = time.time()
        if _TAB_SWEEP_MARK.exists() and now - _TAB_SWEEP_MARK.stat().st_mtime < min_gap:
            return 0
        _TAB_SWEEP_MARK.parent.mkdir(parents=True, exist_ok=True)
        _TAB_SWEEP_MARK.write_text(str(int(now)), encoding="utf-8")

    pages = _list_pages()
    if not pages:
        return 0
    seen, killed = set(), 0
    for t in pages:
        url = t.get("url") or ""
        if not url or url.startswith("chrome://"):
            continue
        if url in seen:
            with suppress(Exception):
                req = urllib.request.Request(
                    "http://127.0.0.1:%d/json/close/%s" % (DEBUG_PORT, t.get("id")),
                    method="PUT")
                urllib.request.urlopen(req, timeout=3).read()
                killed += 1
        else:
            seen.add(url)
    if killed:
        log("标签页巡检：关掉 %d 个重复页（当前剩 %d 个）" % (killed, len(seen)))
    elif len(seen) > 12:
        # 不主动杀（可能是 8 路同时在抓），只留个刻度供排查
        log("标签页巡检：当前 %d 个页面，偏多，留意是否有泄漏" % len(seen))
    return killed


def _wait_for_port(tries: int, gap: float = 1, *, immediate=False) -> bool:
    for attempt in range(tries):
        if attempt or not immediate:
            time.sleep(gap)
        if port_alive():
            return True
    return False


def port_alive_with_grace(tries: int = PORT_PROBE_TRIES,
                          gap: float = PORT_PROBE_GAP) -> bool:
    """连续失败 `tries` 次才认定调试端口真的不通（约 10 秒宽限）。"""
    return _wait_for_port(max(1, tries), gap, immediate=True)


def minimize_windows_of(pid: int) -> int:
    """仅最小化本次新启动进程的可见顶层窗口。声明 argtypes 防止 64 位 HWND 截断。"""
    if os.name != "nt":
        return 0
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND,
                                                ctypes.POINTER(wintypes.DWORD)]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]

    SW_MINIMIZE = 6
    found: List[int] = []

    def _cb(hwnd, _lparam):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(hwnd):
            found.append(hwnd)
        return True

    try:
        user32.EnumWindows(WNDENUMPROC(_cb), 0)
        for hwnd in found:
            user32.ShowWindow(hwnd, SW_MINIMIZE)
    except Exception as e:  # noqa: BLE001 最小化失败不影响采集
        log("最小化浏览器窗口失败（忽略）：%s" % e)
        return 0
    return len(found)


def _recent_launch(sec: float = NEWBORN_GRACE) -> bool:
    try:
        return time.time() - CHROME_MARK.stat().st_mtime < sec
    except OSError:
        return False


def _stamp_launch() -> None:
    with suppress(OSError):
        CHROME_MARK.write_text(str(int(time.time())), encoding="utf-8")


_MISMATCH_WARN_TS = 0.0


def _warn_browser_mismatch(env: Optional[Dict[str, str]] = None) -> None:
    """复用非预期浏览器时每 30 分钟至多提示一次。"""
    global _MISMATCH_WARN_TS
    now = time.time()
    if now - _MISMATCH_WARN_TS < 1800:
        return
    want = browser_name(env)
    try:
        v = _debug_json("version", 4)
        ua = "%s %s" % (v.get("Browser") or "", v.get("User-Agent") or "")
    except Exception:
        return
    if "Edg/" in ua or "Edg " in ua:
        got = "edge"
    elif "Chrome/" in ua:
        got = "chrome"
    else:
        return
    if got == want:
        return
    _MISMATCH_WARN_TS = now
    log("调试端口 %d 上是 %s，与配置的 %s 不一致 —— 换浏览器必须先关掉旧浏览器，"
        "否则 ensure_browser 会一直复用旧的（本路继续用 %s）"
        % (DEBUG_PORT, got, want, got))


def _browser_command(chrome, profile, env):
    # Chromium 只接受一组 --disable-features。关掉遮挡降频及 Edge 睡眠标签页。
    features = ["CalculateNativeWinOcclusion"]
    if browser_name(env) == "edge":
        features += ["msSleepingTabs", "msEdgeSidebarV2", "msImplicitSignin",
                     "msEdgeIdentityFeature"]
    cmd = [chrome,
           "--remote-debugging-port=%d" % DEBUG_PORT,
           "--user-data-dir=%s" % profile,
           "--no-first-run", "--no-default-browser-check",
           "--hide-crash-restore-bubble", "--disable-session-crashed-bubble",
           "--no-proxy-server", "--disable-hang-monitor",
           "--disable-backgrounding-occluded-windows",
           "--disable-renderer-backgrounding", "--disable-background-timer-throttling",
           "--disable-features=" + ",".join(features),
           "--disable-ipc-flooding-protection", "--mute-audio",
           "--autoplay-policy=document-user-activation-required",
           "https://www.douyin.com"]
    if (env or os.environ).get("WATCH_HEADLESS") == "1":
        cmd.insert(1, "--headless=new")
    return cmd


def ensure_browser(env: Optional[Dict[str, str]] = None) -> bool:
    """复用现有浏览器。仅独立部署可在持锁并通过新进程宽限与端口复查后重启。"""
    if CUSTOMER:
        # The application owns one shared browser. Roles never adopt, launch,
        # enumerate, kill, or sweep a browser merely because a port responds.
        return browser_owner_valid(CUSTOMER) and port_alive()
    if port_alive():
        try:
            sweep_duplicate_tabs()
        except Exception as e:      # 巡检永远不能影响主流程
            log("标签页巡检异常（忽略）：%s" % e)
        with suppress(Exception):
            _warn_browser_mismatch(env)
        return True
    chrome = resolve_chrome(env)
    if not chrome:
        log("未找到 %s（设 WATCH_CHROME 指定路径，或 WATCH_BROWSER=edge 切浏览器），"
            "无法自动拉起浏览器" % browser_name(env))
        return False
    profile = resolve_profile(env)
    Path(profile).mkdir(parents=True, exist_ok=True)

    if not _acquire_launch_lock():
        return port_alive()  # 未取得锁不得清理旧浏览器或另起一个。
    try:
        if port_alive():
            return True                      # 等锁期间别人已经拉好了
        if _recent_launch():
            # 初始化期间禁止把其他路刚启动的浏览器当成卡死进程。
            if _wait_for_port(int(NEWBORN_GRACE)):
                return True
            log("浏览器起了 %.0fs 仍不通，按卡死处理" % NEWBORN_GRACE)
        stale = _profile_pids(profile, env)
        if stale:
            # 内存紧张时 CDP 可能短暂超时，必须再次连续探测。
            if port_alive_with_grace():
                log("调试端口短暂无响应但已恢复，不清浏览器")
                return True
            log("调试端口 %d 次探测均不通，判定卡死 → 清掉重起：%s"
                % (PORT_PROBE_TRIES, stale))
            for pid in stale:
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                               capture_output=True)
            time.sleep(3)
        clear_crash_flag(profile)
        clear_session_files(profile)
        cmd = _browser_command(chrome, profile, env)
        try:
            # detach：浏览器独立于本进程存活
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
            _stamp_launch()          # 给后来者一个"刚起过"的信号，别再杀再起
            log("已启动浏览器：%s（browser=%s profile=%s）"
                % (chrome, browser_name(env), profile))
        except Exception as e:
            log("浏览器启动失败：%s" % e)
            return False
        if not _wait_for_port(15):            # 最多等 15s
            log("浏览器已启动但 %d 端口未就绪" % DEBUG_PORT)
            return False
        # 人工验证时保留可见窗口。
        if (env or os.environ).get("WATCH_NO_MINIMIZE") == "1":
            log("窗口保持可见（WATCH_NO_MINIMIZE=1，等人工过验证码）")
            return True
        n = minimize_windows_of(proc.pid)
        if n:
            log("已最小化 %d 个浏览器窗口" % n)
        return True
    finally:
        _release_launch_lock()


def build_watch_cmd(python_exe: str, args: argparse.Namespace) -> List[str]:
    cmd = [python_exe, *(["-B"] if installed_layout() is not None else []), str(ROOT / "scripts" / "watch_anchor_live.py"),
           "--sec-uid", args.sec_uid, "--tag", args.tag]
    if args.start:
        cmd.append("--start")
    if args.llm:
        cmd.append("--llm")
    if args.interval:
        cmd += ["--interval", str(args.interval)]
    if args.max_rounds:
        cmd += ["--max-rounds", str(args.max_rounds)]
    return cmd


_BROWSER_ALERT_FILE = DATA / ".browser_alert.json"
BROWSER_ALERT_WINDOW = 1800.0     # 计数窗口（秒）
BROWSER_ALERT_THRESHOLD = 3       # 窗口内第 N 次掉线才喊人


def _alert_browser_drop(env: Dict[str, str], tag: str = "") -> bool:
    """在共用锁内预留告警窗口。发送期间释放锁，回执只更新自己的时间。"""
    path = _BROWSER_ALERT_FILE
    try:
        with FileLock(path, timeout=1):
            now = time.time()
            st = read_object(path)
            start, count = st.get("window_start"), st.get("count")
            if not observed_by(start, now) or now - start > BROWSER_ALERT_WINDOW:
                start, count = now, 0
            count = count + 1 if type(count) is int and 0 <= count < 2 ** 31 else 1
            last = st.get("last_alert")
            attempt = st.get("last_attempt")
            last = last if observed_by(last, now) else 0
            attempt = max(last, attempt) if observed_by(attempt, now) else last
            due = count >= BROWSER_ALERT_THRESHOLD and now - attempt > BROWSER_ALERT_WINDOW
            atomic_json(path, dict(window_start=now if due else start, count=0 if due else count,
                                   last_alert=last, last_attempt=now if due else attempt, ts=now, tag=tag))
    except (OSError, ValueError, RecursionError):
        log("浏览器掉线计数暂不可用，继续看护")
        return False
    if not due:
        return False
    bname = "Edge" if browser_name(env) == "edge" else "Chrome"
    try:
        delivered = _notify(
            "[竞品监控][需人工查看] 浏览器 %d 分钟内掉线 %d 次，看门狗每次都自动重拉，"
            "但这个频率不正常（%s）。常见原因：内存吃紧被系统结束、标签页泄漏。"
            % (round(BROWSER_ALERT_WINDOW / 60), count, bname),
            key="browser-restart", cooldown=BROWSER_ALERT_WINDOW)
    except Exception:
        delivered = False
    if not delivered:
        log("浏览器反复掉线，告警未确认送达")
        return False
    with suppress(OSError, ValueError, RecursionError), FileLock(path, timeout=1):
        current = read_object(path)
        if current.get("last_attempt") == now:
            atomic_json(path, dict(current, last_alert=now))
    return True


_BACKOFF = object()


def _check_browser(env, running_tag=_BACKOFF):
    """独立部署在运行期和退避期都恢复端口，只有运行中掉线才计入跨进程告警。"""
    if CUSTOMER or port_alive():
        return
    running = running_tag is not _BACKOFF
    log("浏览器掉线（子进程运行中体检），尝试重新拉起" if running else "浏览器掉线，尝试重新拉起")
    ensure_browser(env)
    if running and _alert_browser_drop(env, running_tag):
        log("已推送「浏览器反复掉线」告警（窗口内第 %d 次）" % BROWSER_ALERT_THRESHOLD)


def _wait_with_port_check(proc: subprocess.Popen, env: Dict[str, str],
                          check_seconds: float = PORT_CHECK_SECONDS,
                          tag: str = "") -> int:
    """等待子进程退出，运行期间也要检查端口。客户角色始终由应用恢复浏览器。"""
    next_browser_check = time.monotonic() + check_seconds
    while True:
        if CUSTOMER and customer_stop_requested(CUSTOMER, _CUSTOMER_IDENTITY):
            # The exact ancestor request is visible to watch/main as well.
            # Keep this owner and its Job alive until normal child cleanup ends.
            while proc.poll() is None:
                time.sleep(.25)
            return proc.returncode
        with suppress(subprocess.TimeoutExpired):
            return proc.wait(timeout=min(check_seconds, .5) if CUSTOMER else check_seconds)
        if not CUSTOMER:
            _check_browser(env, tag)
        elif time.monotonic() >= next_browser_check:
            # 客户浏览器由应用恢复。现有 watcher 仍需验证 CDP 归属。
            ensure_browser(env)
            next_browser_check = time.monotonic() + check_seconds


def plan_backoff(backoff_idx: int, alive_seconds: float,
                 table: Optional[List[int]] = None,
                 healthy_seconds: Optional[float] = None) -> tuple:
    """返回 (等待秒数, 下轮索引)，健康运行后回到首档，避免长期滞留最大退避。"""
    table = RESTART_BACKOFF if table is None else table
    healthy = FAST_EXIT_SECONDS if healthy_seconds is None else healthy_seconds
    if alive_seconds >= healthy:
        backoff_idx = 0
    wait = table[min(backoff_idx, len(table) - 1)]
    return wait, backoff_idx + 1


def start_watch_process(command):
    """Windows 在执行第一条指令前纳入本轮私有 Job；浏览器不在此 Job 内。"""
    kwargs = {"cwd": str(ROOT),
              "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    if os.name == "nt":
        from windows_job import spawn_in_job
        return spawn_in_job(command, **kwargs)
    return subprocess.Popen(command, **kwargs)


def write_stop_protocol(path: Path) -> None:
    """声明本进程使用私有子 Job，允许管理器仅停止 watchdog 本体。"""
    from anchor_manager import process_create_time
    pid = os.getpid()
    created = process_create_time(pid)
    if created is None:
        raise RuntimeError("无法核实 watchdog 身份，拒绝发布停止协议")
    atomic_json(path, {"protocol": "owned-watch-job-v1", "pid": pid, "created": created})


def stop_watch_tree(proc: Optional[subprocess.Popen], timeout: float = 15.0) -> None:
    """回收本次拉起的 watch；Windows 必须在根进程退出前结束整棵子树。

    先 terminate() 会使 taskkill /T 失去查找 main.py 后代的根，因此 Windows
    分支只对本次拥有的存活 PID 使用 taskkill，不按进程名称清理。回收失败要
    明确报错，不能把仅杀掉 watch 当作成功。根已退出时不再追杀旧 PID，以免
    PID 被无关进程重用。标准启动入口已使用 Job，根先死/看门狗硬杀也会回收；
    taskkill 分支仅兼容没有 Job 的外部调用者。
    """
    if proc is None:
        return
    job = getattr(proc, "_watch_job", None)
    if job is not None:
        # 根 watch 已退出也必须关闭 Job：它可能留下仍活着的 main 后代。
        job.close(timeout=timeout)
        proc.wait(timeout=timeout)
        return
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            result = subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired) as exc:
            if proc.poll() is None:
                raise RuntimeError("无法回收 watch 进程树 pid=%s" % proc.pid) from exc
        else:
            if result.returncode != 0 and proc.poll() is None:
                raise RuntimeError("回收 watch 进程树失败 pid=%s rc=%s"
                                   % (proc.pid, result.returncode))
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("回收后 watch 仍未退出 pid=%s" % proc.pid) from exc
    else:
        # 保留其他平台现有的直接子进程回收行为。
        proc.terminate()
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=timeout)


def main() -> int:
    ap = argparse.ArgumentParser(description="蹲开播看门狗：守护浏览器 + watch 子进程")
    ap.add_argument("--sec-uid", required=True)
    ap.add_argument("--tag", required=True)
    ap.add_argument("--start", action="store_true", help="透传给 watch：开播自动采集")
    ap.add_argument("--llm", action="store_true", help="透传给 watch：启用 LLM 层")
    ap.add_argument("--interval", type=float, default=60.0)
    ap.add_argument("--max-rounds", type=int, default=0)
    ap.add_argument("--python", default=sys.executable,
                    help="跑 watch 用的 python（默认当前解释器）")
    args = ap.parse_args()
    if CUSTOMER:
        args.python = CUSTOMER["python"]
        validate_role_tag(args.tag)

    data_dir = Path(CUSTOMER["data"]) if CUSTOMER else ROOT / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    pidfile = data_dir / ("watchdog_%s.pid" % args.tag)
    # launch_all、健康探针和面板可能同时拉起同一路。PID 文本不是互斥锁；
    # 先持有稳定 sidecar，直到子树/身份文件清理完成才允许下一位 owner。
    instance_lock = FileLock(pidfile)
    if not instance_lock.acquire(blocking=False):
        log("同一路看门狗已运行，拒绝重复启动：%s" % args.tag)
        return 3
    try:
        if CUSTOMER:
            global _CUSTOMER_IDENTITY
            _CUSTOMER_IDENTITY = publish_role_ready(CUSTOMER, "watch", args.tag)
        return _run_owned_watchdog(args, data_dir, pidfile)
    finally:
        instance_lock.release()  # 不删除 .pid.lock；硬退出时由操作系统释放。


def _run_owned_watchdog(args, data_dir: Path, pidfile: Path) -> int:
    env = os.environ
    proc: Optional[subprocess.Popen] = None
    backoff_idx = 0
    fast_exits = 0

    # 文件日志 + pidfile（2026-10-07 隐藏运行形态：控制台不存在了，
    # 排查靠 data/watchdog_<tag>.log；防双开由外层全生命周期 FileLock 负责）
    global _LOG_PATH
    _LOG_PATH = data_dir / ("watchdog_%s.log" % args.tag)
    rotate_log(_LOG_PATH)
    pidfile.write_text(str(os.getpid()), encoding="utf-8")
    protocol_path = pidfile.with_suffix(".protocol.json")

    signal.signal(signal.SIGINT, signal.default_int_handler)
    with suppress(Exception):
        signal.signal(signal.SIGTERM, signal.default_int_handler)

    try:
        if os.name == "nt":
            write_stop_protocol(protocol_path)  # 发布失败时不启动浏览器或采集子树。
        log("启动：tag=%s start=%s llm=%s python=%s"
            % (args.tag, args.start, args.llm, args.python))
        if not ensure_browser(env) and not CUSTOMER:
            log("⚠️ 浏览器暂不可用，继续拉起 watch（watch 侧会暂停喊人重试）")
        while True:
            if CUSTOMER:
                while not ensure_browser(env):
                    _customer_wait(1)
                _customer_wait(0)
            cmd = build_watch_cmd(args.python, args)
            log("拉起子进程：%s" % " ".join(cmd))
            started_at = time.time()
            proc = start_watch_process(cmd)
            try:
                rc = _wait_with_port_check(proc, env, tag=args.tag)
            finally:
                # 每场/异常退出都先清空本轮 Job，再允许退避或重拉。不能覆盖
                # proc 后才清理，否则根已死时的孤儿采集会与下一轮并发。
                stop_watch_tree(proc)
                proc = None
            alive = time.time() - started_at
            log("子进程退出 rc=%s（存活 %.0fs）" % (rc, alive))

            fast_exits = fast_exits + 1 if alive < FAST_EXIT_SECONDS else 0
            if fast_exits >= FAST_EXIT_LIMIT:
                log("⛔ 连续 %d 次秒退，判定为配置类故障（sec_uid 错 / 参数错 / "
                    "python 环境坏），停止重启。请人工排查后重新运行。" % fast_exits)
                _notify("[竞品监控][需人工处理] 看门狗熔断：%s 连续 %d 次"
                        "秒退（配置类故障），已停止重启，请人工排查" % (args.tag, fast_exits),
                        key="fuse-%s" % args.tag, cooldown=3600.0)
                return 2

            wait, backoff_idx = plan_backoff(backoff_idx, alive)
            log("%.0fs 后重启（第 %d 次退避）" % (wait, backoff_idx))
            if CUSTOMER:
                _customer_wait(wait)
                continue
            for _ in range(int(wait // PORT_CHECK_SECONDS)):
                time.sleep(PORT_CHECK_SECONDS)
                _check_browser(env)
            time.sleep(wait % PORT_CHECK_SECONDS)
    except KeyboardInterrupt:
        log("收到退出信号，回收 watch 进程树并退出")
        return 0
    finally:
        try:
            if proc is not None:
                stop_watch_tree(proc)
        finally:
            with suppress(Exception):
                pidfile.unlink(missing_ok=True)     # 防双开 pidfile：退出即清
            with suppress(OSError, ValueError, AttributeError):
                if read_object(protocol_path).get("pid") == os.getpid():
                    protocol_path.unlink()


def _customer_wait(seconds):
    deadline = time.monotonic() + seconds
    while True:
        if customer_stop_requested(CUSTOMER, _CUSTOMER_IDENTITY):
            raise KeyboardInterrupt
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(.25, remaining))


if __name__ == "__main__":
    sys.exit(main())
