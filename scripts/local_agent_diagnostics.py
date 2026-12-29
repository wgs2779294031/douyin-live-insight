"""Summarize bounded, identity-checked observations. No repair or active probing."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

from scripts import audio_segments as audio
from scripts.local_context import validate_role_tag
from scripts.record_io import observed_by
from scripts.watch_records import classify_env_failure, committed_rows

_BEIJING = timezone(timedelta(hours=8))
_READ_ERRORS = (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError)


def _day_rows(path, limit):
    # Never follow a redirected history file, return its text or read a partial last line.
    try:
        audio._regular(path)
    except FileNotFoundError:
        return
    for row in committed_rows(path, limit, barriers=True):
        if row is None:
            raise ValueError("history_gap")
        yield row


def _last_segment(data, folder, start, now):
    # Recorders reserve a number before opening a segment. A newer one may
    # still be open. Check a fixed tail, never enumerate a whole recording.
    if not folder.exists():
        return None
    folder = audio.safe_folder(data, folder)
    last = audio._last_reserved(data, folder)
    for n in range(last, max(0, last - 3), -1):
        try:
            row = audio.verify_closed(data, folder, f"seg_{n:04d}.flv", require_source=False)
        except FileNotFoundError:
            continue
        end = row["end_ts"]
        if (start <= end <= now and 0 < row["start_ts"] <= end and row["size"] > 13
                and type(row["details"].get("tags")) is int and row["details"]["tags"] > 0):
            return end
    return None


def _today(data, row, now):
    """A positive, bounded signal across restarts. Never infer a missed recording from silence."""
    day = datetime.fromtimestamp(now, _BEIJING)
    start = day.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    result = dict(date=day.date().isoformat(), scope="bounded_tag_history", state="unknown",
                  last_live_at=None, last_segment_end_at=None, last_speech_at=None, read_error=False)
    if row.get("identity_conflict"):
        return dict(result, state="identity_conflict")
    if data is None:
        return result
    data = Path(data)
    try:
        tag = validate_role_tag(row["tag"])
        audio.data_scope(data)
    except _READ_ERRORS:
        return dict(result, read_error=True)
    try:
        for event in _day_rows(data / f"watch_{tag}.jsonl", 65536):
            stamp = event.get("ts")
            if (observed_by(stamp, now) and stamp >= start and event.get("tag", tag) == tag
                    and event.get("is_live") is True and event.get("web_rid") and not classify_env_failure(event)):
                result["last_live_at"] = max(result["last_live_at"] or 0, stamp)
    except _READ_ERRORS:
        result["read_error"] = True

    # Audio folders use the recorder's local start date. Include yesterday's
    # folder for sessions crossing midnight, but filter evidence in Beijing time.
    dates = {datetime.fromtimestamp(t).date().isoformat() for t in (start - 86400, start, now)}
    for date in dates:
        try:
            end = _last_segment(data, data / f"audio_{tag}_{date}", start, now)
            if end:
                result["last_segment_end_at"] = max(result["last_segment_end_at"] or 0, end)
        except _READ_ERRORS:
            result["read_error"] = True
        try:
            for line in _day_rows(data / f"speech_{tag}_{date}.jsonl", 16384):
                stamp = line.get("ts")
                if (observed_by(stamp, now) and stamp >= start and line.get("tag") == tag
                        and isinstance(line.get("text"), str) and line["text"].strip()):
                    result["last_speech_at"] = max(result["last_speech_at"] or 0, stamp)
        except _READ_ERRORS:
            result["read_error"] = True

    if result["last_speech_at"]:
        result["state"] = "speech_observed"
    elif result["last_segment_end_at"]:
        result["state"] = "segment_closed"
    elif observed_by(row["last_audio_at"], now) and row["last_audio_at"] >= start:
        result["state"] = "recent_audio"
    elif result["last_live_at"]:
        result["state"] = "live_without_audio_evidence"
    return result



def _data(result):
    return (result.get("data") or {}) if result and result.get("ok") else {}


def _shutdown_state(roles, message):
    # A worker in transition is not reported as running by instance_status.
    if any(r["running"] or r["state"] in {"starting", "stopping", "draining"} for r in roles):
        return "draining", message + "，仍在切换或收尾，稍后复查。"
    if any(r["state"] not in {"stopped", "disabled", "disabled_by_user", "not_owned"} for r in roles):
        return "stop_unconfirmed", message + "，尚未确认进程停止，请复查进程状态。"


def _anchor_state(row):
    if row.get("identity_conflict"):
        return "identity_conflict", "标签或账号存在冲突，先人工核对，不能将资料归到某个主播。"
    watch, record = (row["roles"][name] for name in ("watch", "record"))
    if row["mode"] == "paused":
        return _shutdown_state((watch, record), "已设为暂停") or ("paused", "已暂停。")
    if not row["watch"]:
        return "record_only", "旧版单独录音模式，无法核实开播状态。"
    if watch["suppressed"]:
        return "watch_suppressed", "监测已被停用，先确认是否需要恢复。"
    if not watch["running"]:
        return "watch_unconfirmed", "尚未确认监测已运行，请检查监测进程状态。"
    probe = row["probe_state"]
    if probe == "auth_hint":
        return "verification_hint", "可能需要平台验证。若持续异常，请本人查看专用浏览器。"
    if probe == "channel_hint":
        return "channel_hint", "探测通道异常，请复查网络和后续探测，暂不能判断下播。"
    if probe == "stale":
        return "probe_stale", "最近探测已过期，检查监测进程和网络。"
    if probe == "offline" and row["is_live"] is False:
        return "waiting", "最近确认未开播，等待开播。"
    if probe != "live" or row["is_live"] is not True:
        return "live_unknown", "还没有可靠的开播证据，稍后复查。"
    if not row["record"]:
        return _shutdown_state((record,), "已设为仅监测") or ("watch_only", "已开播，当前只监测，未要求录音。")
    if record["suppressed"]:
        return "record_suppressed", "已开播，录音已停用，先确认用户意图。"
    if not record["running"]:
        return "record_unconfirmed", "已开播，尚未确认录音进程运行，请核对进程和磁盘状态。"
    if row["record_state"] != "recent_audio" or row["last_audio_at"] is None:
        return "audio_unconfirmed", "录音进程在运行，尚未确认近期音频。稍后复查音频时间是否前进。"
    return "recent_audio", "本场近期收到音频，整场完整性仍需按时间核对。"


def _anchors(result, online, data, now):
    page = _data(result)
    if "items" not in page:
        return {"state": "unavailable" if online else "not_checked", "items": None}
    output = []
    for row in page["items"]:
        state, hint = _anchor_state(row)
        output.append({key: row[key] for key in ("tag", "name", "mode", "roles", "probe_state", "watch_age_sec",
                                                 "last_confirmed_probe_at", "last_audio_at", "record_age_sec")})
        output[-1].update(state=state, hint=hint, today=_today(data, row, now))
    return {"state": "observed", "items": output,
            **{key: page[key] for key in ("offset", "limit", "total", "next_offset", "intent_error")}}


def _transcription(health, now, findings):
    current = (health.get("runtime") or {}).get("verified") is True
    asr = health.get("asr") or {}
    stamp = asr.get("snapshot_at")
    if not (current and asr.get("verified") and not asr.get("stale") and
            observed_by(stamp, now) and now - stamp <= 15):
        findings.append("转写状态缺失或已过期，无法判断积压量。")
        return {"verified": False, "state": "unknown", "pending_seconds": None}
    counts = asr["counts"]
    scan = asr["scan"]
    disk = (asr.get("storage") or {}).get("disk") or {}
    low = disk.get("low_space") if disk.get("verified") and not disk.get("stale") else None
    if low:
        findings.append("磁盘剩余空间偏低，请本人检查存储。")
    if asr["no_progress"] or asr["state"] in {"failed", "backoff", "dependency_error", "storage_error", "restart_limited"}:
        findings.append("转写进度异常，请检查转写后台状态和可用资源。")
    if counts.get("blocked") or counts.get("retryable"):
        findings.append("近期检查发现受阻或等待重试的片段，请查看转写状态。")
    if counts.get("pending") or counts.get("projection_pending") or asr.get("pending_seconds"):
        findings.append("仍有片段在等转写或整理，完成后再更新复盘资料。")
    return {"verified": True, "state": asr["state"], "snapshot_at": stamp, "counts": counts,
            "pending_seconds": asr.get("pending_seconds"), "scope": "recent_window_all_rooms",
            "partial": scan["partial"] or scan["limited"], "no_progress": asr["no_progress"],
            "last_completed_at": asr.get("last_completed_at"), "low_disk_space": low}


def _materials(status, online, asr, findings):
    local = status.get("material") or {}
    state = local.get("state", "unknown")
    stamp = local.get("generated_at")
    http = status.get("http") if online and (status.get("runtime") or {}).get("verified") else None
    busy = bool(http.get("active_id")) if http else None
    completed = asr.get("last_completed_at")
    behind = bool(completed and stamp and completed > stamp)
    if busy:
        findings.append("资料正在更新，请等待回执，不要重复提交。")
    elif state == "not_ready":
        findings.append("还没有可查询的资料快照。应用在线且用户要求时可更新。")
    elif state != "ready":
        findings.append("资料索引暂不可用，请核对资料状态。")
    elif behind or (local.get("refresh") or {}).get("snapshot_stale"):
        findings.append("资料快照可能落后，用户要求时更新并复查回执。")
    return {"state": state, "generated_at": stamp, "refresh_active": busy,
            "transcription_after_snapshot": behind if completed and stamp else None,
            "snapshot_stale": (local.get("refresh") or {}).get("snapshot_stale"),
            "source_coverage": "not_rechecked"}


def diagnose(application, roster, health, materials, now, *, data=None):
    """Use only projected fields. An offline or failed read is never an empty roster."""
    online = application["code"] == "application_online"
    state = _data(application).get("state", "unknown")
    findings = []
    page = _anchors(roster, online, data, now)
    if not online:
        findings.append({"stopped": "应用已停止，仍可查询已整理的资料。",
                         "exited": "应用已退出，请检查上次运行情况。",
                         "stopping": "应用正在停止，等待收尾。",
                         "starting": "应用正在启动，等待就绪。"}.get(state, "无法核实应用状态，请先检查本机实例。"))
    elif page["state"] != "observed" or page["intent_error"]:
        findings.append("未能完整核实名册或停用记录，请在看板检查。")
    elif page["total"] == 0:
        findings.append("名册为空。仅在用户要求时登记主播。")
    if any(item["today"]["state"] == "live_without_audio_evidence" for item in page["items"] or []):
        findings.append("本页有今日开播但尚无录音证据的标签。核对需要录音的时段、录音设置和转写状态，不要直接判定漏录。")
    if any(item["today"]["read_error"] for item in page["items"] or []):
        findings.append("部分历史记录无法核实，今日证据可能不完整。")
    asr = _transcription(_data(health), now, findings) if online else {
        "verified": False, "state": "not_checked", "pending_seconds": None}
    snapshot = _materials(_data(materials), online, asr, findings)
    return {"observed_at": now, "application": state, "anchors": page, "transcription": asr,
            "materials": snapshot, "findings": findings, "platform_login": "not_checked",
            "coverage": "current_and_bounded_today"}
