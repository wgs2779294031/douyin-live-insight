# -*- coding: utf-8 -*-
"""主播实例状态和热启停。客户部署委托所属应用，独立部署在锁内重读 PID。

使用 pidfile 和 pid_alive 判活，停止前另核对创建时间和 Job 协议。
Windows 不用进程枚举或 os.kill(pid, 0)，后者可能终止进程。
"""
from __future__ import annotations

import json
from collections import Counter
from contextlib import suppress
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

if __package__:
    from .process_info import pid_alive, process_create_time
    from .record_io import observed_by as _valid_progress_time
    from .watch_records import decode_rows, is_confirmed_offline, read_object, recent_rows, tail_window
else:
    from process_info import pid_alive, process_create_time
    from record_io import observed_by as _valid_progress_time
    from watch_records import decode_rows, is_confirmed_offline, read_object, recent_rows, tail_window

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
PY = ROOT / ".venv" / "Scripts" / "python.exe"

# 录音环境与 watch 分离，缺少 curl_cffi 会导致开播后零分片。
RECORD_PY_CANDIDATES = [
    os.environ.get("WB_RECORD_PY"),
    sys.executable,
    str(PY),
]
_record_py_cache: str | None = None

WATCHDOG_SCRIPT = "scripts\\run_watchdog.py"
RECORDER_SCRIPT = "scripts\\stream_recorder.py"

WATCH_STALE_SEC = 15 * 60      # watch 探测停写超过这么久 = 采集挂了
DANMU_STALE_SEC = 10 * 60      # 在播但弹幕停这么久 = 采集异常（黄灯）
RECORD_STALE_SEC = 3 * 60      # 默认 60 秒分片，连续三片时长无写入算异常
RECORD_START_GRACE_SEC = 3 * 60
START_SETTLE = 1.2             # 拉起后等 pidfile 落盘的宽限
CDP_URL = "http://127.0.0.1:9222/json/version"
CDP_WAIT_SEC = 12.0            # 起 watch 前等浏览器就绪的上限（见 _wait_cdp）


def _cdp_up(timeout: float = 0.8) -> bool:
    import urllib.request
    try:
        with urllib.request.urlopen(CDP_URL, timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def _wait_cdp(limit: float = CDP_WAIT_SEC) -> bool:
    """给已有监控实例时间启动共享浏览器。超时后仍由 watchdog 用启动锁协调。"""
    deadline = time.time() + max(0.0, limit)
    while time.time() < deadline:
        if _cdp_up():
            return True
        time.sleep(1.0)
    return False


def _any_watch_running() -> bool:
    """有没有别的 watch 在跑（有 = 它会把浏览器拉起来，我们只管等）。"""
    return any(pid_alive(pid) for path in DATA.glob("watchdog_*.pid")
               if (pid := _pid_from_file(path)) is not None)


_LOCK = threading.RLock()
_CUSTOMER_CONTROLLER = None


def configure_customer(controller):
    """Bind this Board's actions to its owning local application only."""
    global _CUSTOMER_CONTROLLER
    _CUSTOMER_CONTROLLER = controller


# ---------------- 底层 ----------------

def _flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def pid_owns_pidfile(pid: int, pf: Path, skew: float = 5.0,
                     max_gap: float = 300.0, *, strict: bool = False) -> bool:
    """防 PID 复用。只读判活有时间容差，停止时严格核对，证据不可读则拒绝。"""
    if not pid or not pid_alive(pid):
        return False
    ct = process_create_time(pid)
    if ct is None:
        if strict:
            raise RuntimeError("无法核实进程创建时间，拒绝终止该 PID")
        return True                      # 拿不到创建时间就退回旧行为（宁可误判为活着）
    try:
        mt = pf.stat().st_mtime
    except OSError:
        if strict:
            raise RuntimeError("无法核实 pidfile 时间，拒绝终止该 PID")
        return True
    # 只读判活保留既有时间容差；破坏性停止不能把新于 pidfile 的进程当成原实例。
    # 文件过早说明 PID 可能被复用，过晚则不能证明是启动时写入。
    return not (ct > mt + (0.0 if strict else skew) or mt - ct > max_gap)


def pidfile(kind: str, tag: str) -> Path:
    """watch -> watchdog_<tag>.pid；record -> stream_<tag>.pid（沿用既有命名）。"""
    name = "watchdog_%s.pid" % tag if kind == "watch" else "stream_%s.pid" % tag
    return DATA / name


def _pid_from_file(path):
    with suppress(OSError, ValueError):
        return int(path.read_text(encoding="utf-8").strip())


def read_pid(kind: str, tag: str) -> int:
    return _pid_from_file(pidfile(kind, tag)) or 0


def _clear_pidfile(kind: str, tag: str) -> None:
    with suppress(OSError):
        pidfile(kind, tag).unlink(missing_ok=True)


def _file_age(path: Path):
    try:
        return time.time() - path.stat().st_mtime
    except OSError:
        return None


def _run_hidden(cmd) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", creationflags=_flags())


# ---------------- 状态 ----------------

def instance_status(kind: str, tag: str) -> dict:
    if _CUSTOMER_CONTROLLER is not None:
        return _CUSTOMER_CONTROLLER.instance_status(kind, tag)
    pid = read_pid(kind, tag)
    pf = pidfile(kind, tag)
    alive = bool(pid) and pid_owns_pidfile(pid, pf)
    stale = pid if (pid and not alive and pid_alive(pid)) else 0
    return {"kind": kind, "pid": pid if alive else 0, "running": alive,
            "stale_pid": stale}


def _session_id(watch):
    return str(watch.get("room_id_str") or watch.get("room_id") or "")


def _watch_session_start(tag: str, session_id: str, stamp: float,
                         web_rid: str = "") -> float | None:
    """有界恢复当前连续场次首次观察时间，不用每轮新 ts 重置宽限。"""
    try:
        with open(DATA / ("watch_%s.jsonl" % tag), "rb") as fh:
            truncated, data = tail_window(fh, 65536)
    except OSError:
        return None
    earliest, boundary = None, not truncated
    rows = decode_rows(data, truncated=truncated, skip_errors=(ValueError, TypeError), strip=False)
    for row in rows:
        if not isinstance(row, dict) or row.get("error"):
            continue
        with suppress(ValueError, TypeError):
            ts = row.get("ts")
            if not _valid_progress_time(ts, stamp):
                continue
            sid = _session_id(row)
            live = row.get("is_live") is True
            room_matches = not web_rid or str(row.get("web_rid") or "") == web_rid
            if live and sid == session_id and room_matches:
                earliest = min(earliest or ts, ts)
            elif is_confirmed_offline(row) or (live and sid):
                boundary = True
                break
    # 未见边界且尾窗不足一个宽限周期时，只能说证据不足，不能滑窗永远 starting。
    if earliest is not None and (boundary or stamp - earliest > RECORD_START_GRACE_SEC):
        return earliest
    return None


def _record_audio_progress(tag, instance, watch, stamp):
    """Read only a current worker's progress; old PID/session receipts cannot keep it green."""
    path = DATA / ("stream_%s.progress.json" % tag)
    try:
        with path.open("rb") as fh:
            raw = fh.read(16385)
        if len(raw) > 16384:
            return None
        progress = json.loads(raw)
        created = process_create_time(instance["pid"])
        if (progress.get("schema") != 1 or progress.get("pid") != instance["pid"]
                or created is None
                or not _valid_progress_time(progress.get("process_created_at"), stamp)
                or abs(progress["process_created_at"] - created) > 0.001
                or not _valid_progress_time(progress.get("updated_at"), stamp)
                or progress["updated_at"] < created):
            return None
        session_id = _session_id(watch)
        last_audio = progress.get("last_valid_audio_at")
        if last_audio is not None and (
                not _valid_progress_time(last_audio, progress["updated_at"]) or last_audio < created):
            return None
        packets = progress.get("valid_audio_packets", 0)
        if type(packets) is not int or packets < 0 or (last_audio is not None and packets == 0):
            return None
        initializing = (progress.get("phase") == "starting" and not progress.get("web_rid")
                        and not progress.get("session_id") and last_audio is None and packets == 0)
        if not initializing and (
                str(progress.get("web_rid") or "") != str(watch.get("web_rid") or "")
                or (session_id and str(progress.get("session_id") or "") != session_id)):
            # This is an identified worker for another scope, not an old recorder
            # without receipts. Its newly-created files cannot prove this live room.
            return {"last_audio": None, "created": created, "invalid_audio": False,
                    "scope_mismatch": True}
        return {"last_audio": last_audio, "created": created,
                "invalid_audio": bool(progress.get("parser_error"))}
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        return None


def _flv_has_recent_aac(path):
    """Bounded legacy check: AAC setup at the front and complete recent tags at EOF.

    Read headers and short AAC prefixes only, skipping media payloads. An unfinished
    current fragment can fall back to the previous fragment. This checks packet
    structure, not decoded speech or loudness; encoded silence remains audio.
    """
    try:
        with path.open("rb", buffering=0) as fh:
            size = os.fstat(fh.fileno()).st_size
            header = fh.read(9)
            if len(header) != 9 or header[:4] != b"FLV\x01" or header[4] & ~5:
                return False
            offset = int.from_bytes(header[5:9], "big")
            if not 9 <= offset <= 4096:
                return False
            fh.seek(offset)
            if fh.read(4) != b"\0\0\0\0":
                return False
            first_tag = offset + 4

            def tag_at(position):
                """正反扫描共用边界和 AAC 封包校验。只读标签头、短前缀和尾部长度。"""
                fh.seek(position)
                head = fh.read(11)
                if len(head) != 11 or head[0] not in (8, 9, 18) or head[8:] != b"\0\0\0":
                    raise ValueError("invalid tag")
                length = int.from_bytes(head[1:4], "big")
                end = position + 15 + length
                if end > size:
                    raise ValueError("incomplete tag")
                prefix = fh.read(min(length, 8))
                fh.seek(end - 4)
                if int.from_bytes(fh.read(4), "big") != length + 11:
                    raise ValueError("invalid previous tag size")
                packet = None
                if head[0] == 8:
                    if len(prefix) < 2 or prefix[0] >> 4 != 10 or prefix[1] not in (0, 1):
                        raise ValueError("invalid AAC packet")
                    packet = prefix[1]
                    if packet == 1 and length <= 2:
                        raise ValueError("empty AAC frame")
                timestamp = int.from_bytes(head[4:7], "big") | head[7] << 24
                return packet, prefix, end, timestamp

            position, configured = first_tag, False
            for _ in range(32):
                packet, prefix, position, _ = tag_at(position)
                if packet == 1:
                    if not configured:
                        return False
                    break
                if packet == 0:
                    if len(prefix) < 4:
                        return False
                    audio_type = prefix[2] >> 3
                    frequency = ((prefix[2] & 7) << 1) | (prefix[3] >> 7)
                    channels = (prefix[3] >> 3) & 15
                    if audio_type in (0, 31) or frequency > 12 or channels > 7:
                        return False
                    configured = True
                if position >= size:
                    return False
            else:
                return False

            position, last_timestamp, has_audio = size, None, False
            for _ in range(16):
                if position == first_tag:
                    break
                if position < first_tag + 15:
                    return False
                fh.seek(position - 4)
                tag_size = int.from_bytes(fh.read(4), "big")
                start = position - 4 - tag_size
                if tag_size < 11 or start < first_tag:
                    return False
                packet, _, end, timestamp = tag_at(start)
                if end != position or (last_timestamp is not None and timestamp > last_timestamp):
                    return False
                has_audio = has_audio or packet == 1
                position, last_timestamp = start, timestamp
            return has_audio
    except (OSError, ValueError):
        return False


def _recent_recording_fragments(tag, stamp, since):
    # Enumerate filenames only. Read metadata for at most two files per directory.
    import heapq
    candidates = []
    for day in {time.strftime("%Y-%m-%d", time.localtime(stamp)),
                time.strftime("%Y-%m-%d", time.localtime(stamp - 86400))}:
        directory = DATA / ("audio_%s_%s" % (tag, day))
        names = (p for p in directory.glob("seg_*.flv") if p.stem[4:].isdigit())
        for path in heapq.nlargest(2, names, key=lambda p: int(p.stem[4:])):
            try:
                info = path.stat()
                # A previous broadcast's buffered file can be flushed after the
                # new broadcast starts. mtime alone does not establish ownership.
                born = getattr(info, "st_birthtime", None)
                if born is None and os.name == "nt":
                    born = info.st_ctime  # Windows Python before st_birthtime.
                if (info.st_size and _valid_progress_time(born, stamp)
                        and since <= born <= info.st_mtime <= stamp):
                    candidates.append((info.st_mtime, path))
            except OSError:
                pass
    return sorted(candidates, reverse=True)[:2]


_UNREAD = object()


def recording_health(entry: dict, now: float | None = None,
                     instance: dict | None = None, *, watch=_UNREAD) -> dict:
    """只在可信且新鲜的在播状态下要求录音；配额暂停是正常状态。"""
    stamp = time.time() if now is None else now
    if not entry.get("enabled", True) or not entry.get("record"):
        return {"state": "disabled", "age_sec": None}
    tag = entry["tag"]
    instance = instance_status("record", tag) if instance is None else instance
    # 仅录音路没有独立 watch 可替它蹲守，配置要求 recorder 自身常驻。
    if not entry.get("watch") and not instance["running"]:
        return {"state": "stopped", "age_sec": None}
    if watch is _UNREAD:
        watch = _last_watch_state(tag)
    if not watch or watch.get("error") or str(watch.get("api_msg") or "").lower() == "blocked":
        return {"state": "unknown", "age_sec": None}
    try:
        if stamp - float(watch.get("ts") or 0) > WATCH_STALE_SEC:
            return {"state": "unknown", "age_sec": None}
    except (TypeError, ValueError):
        return {"state": "unknown", "age_sec": None}
    if watch.get("is_live") is not True:
        return {"state": "idle" if is_confirmed_offline(watch) else "unknown",
                "age_sec": None}
    state = read_object(DATA / ("stream_%s.state.json" % tag))
    sid = _session_id(watch)
    old_sid = str(state.get("session_id") or "")
    room = str(watch.get("web_rid") or "")
    continuing = room and room == str(state.get("web_rid") or "") and not state.get("offline_seen")
    # 配额保护允许一端缺少场次 ID，沿用起播时间则必须两端明确匹配。
    if (continuing and state.get("exhausted") is True and state.get("phase") == "quota"
            and not (sid and old_sid and sid != old_sid)):
        return {"state": "quota", "age_sec": None}
    if not instance["running"]:
        return {"state": "stopped", "age_sec": None}
    # The grace belongs to a broadcast, never to a replacement process. A startup
    # receipt can have no room yet, and PID/receipt creation must not clear an
    # existing no-audio incident. Do not borrow another room/session's start time.
    since = state.get("live_since")
    if not (continuing and sid and sid == old_sid and _valid_progress_time(since, stamp)):
        since = _watch_session_start(tag, sid, stamp, room) if sid and room else None
    progress = _record_audio_progress(tag, instance, watch, stamp)
    latest = progress["last_audio"] if progress is not None else None
    if latest is not None and since is not None and latest < since:
        latest = None
    if latest is None and since is None:
        return {"state": "unknown", "age_sec": None}
    invalid_fragment = bool(progress and progress["invalid_audio"])
    if latest is None and not (progress and progress.get("scope_mismatch")):
        for modified, path in _recent_recording_fragments(tag, stamp, since):
            # For a new worker without audio, allow only already-written same-session
            # audio as a restart bridge. Current network/file growth is not a receipt.
            if progress is not None and modified > progress["created"]:
                continue
            if _flv_has_recent_aac(path):
                latest = modified
                break
            invalid_fragment = True
    has_audio = latest is not None
    age = max(0, stamp - (latest if has_audio else since))
    limit = RECORD_STALE_SEC if has_audio else RECORD_START_GRACE_SEC
    status = "ok" if has_audio else "starting"
    reason = "audio_progress" if has_audio else "no_audio"
    return {"state": "stalled" if age > limit else status, "age_sec": int(age),
            "reason": "invalid_audio" if invalid_fragment else reason}


def anchor_status(entry: dict) -> dict:
    """单路状态 + 数据新鲜度（给前端表格用）。"""
    tag = entry["tag"]
    w = instance_status("watch", tag)
    r = instance_status("record", tag)
    w_age = _file_age(DATA / ("watch_%s.jsonl" % tag))
    d_age = _file_age(DATA / ("danmu_douyin_%s_%s.jsonl" % (tag, _today())))
    # 前端在播标志与录音健康使用同一条探测记录，避免跨轮采样。
    watch = _last_watch_state(tag)
    is_live = watch.get("is_live") if watch else None
    recording = recording_health(entry, instance=r, watch=watch)

    watching = bool(entry.get("watch"))
    # 状态机（设计 §五）：深夜没播 ≠ 采集挂了
    if not entry.get("enabled", True):
        state = "disabled"
    elif watching and not w["running"]:
        state = "stopped"
    elif watching and (w_age is None or w_age > WATCH_STALE_SEC):
        state = "unknown" if w_age is None else "stalled"  # 刚加尚未探测 / 探测已停写
    elif recording["state"] in ("stopped", "stalled"):
        state = recording["state"]
    elif is_live and d_age is not None and d_age > DANMU_STALE_SEC:
        state = "silent"           # 在播但弹幕停了
    else:
        state = "ok"

    return {
        "tag": tag,
        "name": entry.get("name") or tag,
        "sec_uid": entry.get("sec_uid", ""),
        "watch": watching,
        "record": bool(entry.get("record")),
        "llm": bool(entry.get("llm")),
        "enabled": bool(entry.get("enabled", True)),
        "note": entry.get("note", ""),
        "added_at": entry.get("added_at", ""),
        "watch_pid": w["pid"],
        "record_pid": r["pid"],
        "watch_running": w["running"],
        "record_running": r["running"],
        "record_state": recording["state"],
        "record_age_sec": recording["age_sec"],
        "is_live": is_live,
        "watch_age_sec": int(w_age) if w_age is not None else None,
        "danmu_age_sec": int(d_age) if d_age is not None else None,
        "state": state,
    }


def _today() -> str:
    return time.strftime("%Y-%m-%d")


def _last_watch_state(tag: str):
    """读最后一条完整探测记录（None = 读不到）。"""
    p = DATA / ("watch_%s.jsonl" % tag)
    try:
        return next(recent_rows(p, 2000, objects_only=True, strip=False), None)
    except ValueError:
        return None


def _last_is_live(tag: str):
    row = _last_watch_state(tag)
    return row.get("is_live") if row else None


def status_all(roster: dict) -> dict:
    items = [anchor_status(a) for a in roster.get("anchors") or []]
    return {"anchors": items, "health": _health_of(items)}


def _health_of(items: list) -> dict:
    enabled = [x for x in items if x["enabled"]]
    counts = Counter(x["state"] for x in enabled if isinstance(x["state"], str))
    return {
        "total": len(items),
        "enabled": len(enabled),
        "ok": counts["ok"] + counts["unknown"],
        "stalled": counts["stalled"],
        "stopped": counts["stopped"],
        "silent": counts["silent"],
        "problems": [{"tag": x["tag"], "state": x["state"],
                      "watch_age_sec": x["watch_age_sec"],
                      "record_state": x.get("record_state"),
                      "record_age_sec": x.get("record_age_sec")}
                     for x in enabled if x["state"] in ("stalled", "stopped", "silent")],
    }


# ---------------- 启停 ----------------

def _spawn_hidden(cmd):
    return subprocess.Popen(cmd, cwd=str(ROOT), stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=_flags())


def _spawn_watch(entry: dict) -> subprocess.Popen:
    cmd = [str(PY), WATCHDOG_SCRIPT, "--sec-uid", entry["sec_uid"],
           "--tag", entry["tag"], "--start"]
    if entry.get("llm"):
        cmd.append("--llm")
    return _spawn_hidden(cmd)


def _resolve_record_python() -> str:
    """缓存能导入 curl_cffi 的解释器，未找到时返回空串并拒绝启动。"""
    global _record_py_cache
    if _record_py_cache is not None:
        return _record_py_cache
    for cand in RECORD_PY_CANDIDATES:
        if not cand:
            continue
        p = Path(cand)
        if not p.exists():
            continue
        try:
            r = subprocess.run([str(p), "-c", "import curl_cffi"],
                               capture_output=True, timeout=60,
                               creationflags=_flags())
            if r.returncode == 0:
                _record_py_cache = str(p)
                return _record_py_cache
        except Exception:
            continue
    _record_py_cache = ""
    return _record_py_cache


def _spawn_record(entry: dict) -> subprocess.Popen:
    py = _resolve_record_python()
    if not py:
        raise RuntimeError(
            "找不到能 import curl_cffi 的 Python，录音无法启动。候选=%s；"
            "设环境变量 WB_RECORD_PY 或补装 curl_cffi。"
            % [c for c in RECORD_PY_CANDIDATES if c])
    return _spawn_hidden([py, RECORDER_SCRIPT, "--tag", entry["tag"]])


def start(kind: str, entry: dict) -> dict:
    """拉起一路。幂等：已在跑直接返回 already_running。"""
    if _CUSTOMER_CONTROLLER is not None:
        return _CUSTOMER_CONTROLLER.start_role(kind, entry)
    tag = entry["tag"]
    with _LOCK:
        st = instance_status(kind, tag)
        if st["running"]:
            return {"ok": True, "state": "already_running", "pid": st["pid"]}
        if kind == "watch" and not entry.get("sec_uid"):
            return {"ok": False, "state": "error", "error": "名册里 sec_uid 为空"}
        if kind in ("watch", "record") and not entry.get(kind):
            return {"ok": False, "state": "error", "error": "这一路的 %s 已关闭" % kind}
        if kind == "watch" and not _cdp_up() and _any_watch_running():
            _wait_cdp()
        _clear_pidfile(kind, tag)        # 清掉可能残留的死 pid
        try:
            proc = _spawn_watch(entry) if kind == "watch" else _spawn_record(entry)
        except Exception as e:
            return {"ok": False, "state": "error", "error": str(e)[:300]}
        time.sleep(START_SETTLE)
        pid = read_pid(kind, tag) or proc.pid
        alive = pid_alive(pid)
        return {"ok": bool(alive), "state": "started" if alive else "failed",
                "pid": pid if alive else 0,
                "error": "" if alive else "拉起后 pidfile 未落盘/进程秒退，看 data/*.log"}


def stop(kind: str, tag: str) -> dict:
    """停一路；新 watchdog 由私有 Job 清子树，不能 /T 误杀共享浏览器。"""
    if _CUSTOMER_CONTROLLER is not None:
        return _CUSTOMER_CONTROLLER.stop_role(kind, tag)
    with _LOCK:
        pid = read_pid(kind, tag)
        if not pid or not pid_alive(pid):
            _clear_pidfile(kind, tag)
            return {"ok": True, "state": "not_running"}
        pf = pidfile(kind, tag)
        try:
            owned = pid_owns_pidfile(pid, pf, strict=True)
        except RuntimeError as exc:
            # 状态查询可以保守当作存活；破坏性操作必须确认归属，未知不能杀也不删证据。
            return {"ok": False, "state": "identity_unverified", "pid": pid,
                    "error": str(exc)}
        if not owned:
            _clear_pidfile(kind, tag)
            return {"ok": True, "state": "not_running"}
        if kind == "watch":
            marker = read_object(pf.with_suffix(".protocol.json"))
            verified_job = (marker.get("protocol") == "owned-watch-job-v1"
                            and marker.get("pid") == pid
                            and marker.get("created") == process_create_time(pid))
            if not verified_job:
                return {"ok": False, "state": "legacy_cleanup_required", "pid": pid,
                        "error": "旧版或无法验证 Job 协议；首次切换须在维护窗口完整清理旧实例，"
                                 "拒绝用 /T 误杀共享浏览器或仅杀根遗留采集进程"}
            command = ["taskkill", "/F", "/PID", str(pid)]
        else:
            command = ["taskkill", "/F", "/T", "/PID", str(pid)]
        _run_hidden(command)
        time.sleep(0.6)
        try:
            still = pid_owns_pidfile(pid, pf, strict=True)
        except RuntimeError as exc:
            return {"ok": False, "state": "identity_unverified", "pid": pid,
                    "error": str(exc)}
        if not still:
            _clear_pidfile(kind, tag)     # taskkill 不会让进程走 finally
            if kind == "watch":
                with suppress(OSError):
                    pf.with_suffix(".protocol.json").unlink(missing_ok=True)
        return {"ok": not still, "state": "stopped" if not still else "still_running",
                "pid": pid}


def start_anchor(entry: dict, kinds=("watch", "record")) -> dict:
    return {kind: start(kind, entry) for kind in kinds
            if kind not in ("watch", "record") or entry.get(kind)}


def stop_anchor(tag: str, entry: dict, kinds=("watch", "record")) -> dict:
    return {kind: stop(kind, tag) for kind in kinds}


def restart_anchor(tag: str, entry: dict, kinds=("watch", "record")) -> dict:
    """先停再起，保留 enabled。任一角色停止失败时禁止重启。"""
    stopped = stop_anchor(tag, entry, kinds)
    if any(not result.get("ok") for result in stopped.values()):
        # 看板按 started 的 ok 判定重启结果；不得把拒绝停止伪装成 already_running 成功。
        return {"stopped": stopped,
                "started": {kind: {"ok": False, "state": "restart_blocked",
                                   "error": "停止未完成，拒绝继续启动；先处理停止结果"}
                            for kind in stopped}}
    started = start_anchor(entry, kinds)
    return {"stopped": stopped, "started": started}
