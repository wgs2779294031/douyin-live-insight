"""监控日志与状态记录。尾窗仅供巡检，不能证明整场记录完备。"""
from __future__ import annotations

from contextlib import suppress
import json
import os
import time
from typing import Any, Dict, Optional


def classify_env_failure(rec: Dict[str, Any]) -> Optional[str]:
    """登录受限或空壳响应归 auth，通道异常或无法判定状态归 channel。"""
    if "error" in rec:
        return "auth" if "blocked" in str(rec["error"]) else "channel"
    if str(rec.get("api_msg") or "").lower() == "blocked":
        return "auth"
    if all(rec.get(key) is None for key in ("live_status", "nick", "room_id_str")):
        return "auth"
    if "room_data_parse_error" in rec:
        return "channel"
    if rec.get("is_live") and rec.get("web_rid"):
        return None
    # 只有整数 0 表示未播。缺状态、状态矛盾或解析失败都不能停止采集。
    status = rec.get("live_status")
    return None if type(status) is int and status == 0 and rec.get("room_status") != 2 else "channel"


def is_confirmed_offline(rec: Dict[str, Any], kind: Optional[str] = None) -> bool:
    """探测异常时保留原有下播计数和采集进程。"""
    return kind is None and not rec.get("is_live") and classify_env_failure(rec) is None


def watchdog_log(label, path, message):
    """隐藏运行可能没有 stdout，控制台和文件日志分别容错。"""
    with suppress(Exception):
        print("[%s %s] %s" % (label, time.strftime("%H:%M:%S"), message), flush=True)
    if path is not None:
        with suppress(Exception):
            with open(path, "a", encoding="utf-8") as stream:
                stream.write(time.strftime("[%Y-%m-%d %H:%M:%S] ") + message + "\n")


def rotate_log(path, max_bytes=5 * 1024 * 1024):
    with suppress(Exception):
        if path.exists() and path.stat().st_size > max_bytes:
            path.replace(path.with_suffix(".log.old"))


def read_object(path, encoding="utf-8"):
    """仅用于可缺失的缓存和状态；不可读或非对象时不给出任何字段。"""
    with suppress(OSError, ValueError):
        value = json.loads(path.read_text(encoding=encoding))
        if isinstance(value, dict):
            return value
    return {}


def tail_window(stream, limit, *, pinned=False, growing=False):
    """返回 (截断了开头, 原始字节)。巡检固定 EOF，实时展示也读取定位后的追加。"""
    size = stream.seek(0, os.SEEK_END)
    offset = max(0, size - limit)
    stream.seek(offset)
    count = size - offset if pinned else limit
    return bool(offset), stream.read() if growing else stream.read(count)


def committed_rows(path, limit, *, barriers=False, object_pairs_hook=None):
    """Read complete lines newest first. A probe must not bridge gaps in history."""
    try:
        with path.open("rb") as stream:
            truncated, data = tail_window(stream, limit, pinned=barriers)
    except FileNotFoundError:
        return
    except OSError:
        if barriers:
            yield None
        return
    for line in reversed(data.split(b"\n")[1 if truncated else 0:-1]):
        if not line.strip():
            continue
        try:
            row = json.loads(line, object_pairs_hook=object_pairs_hook)
        except ValueError:
            row = None
        if isinstance(row, dict):
            yield row
        elif barriers:
            yield None


def recent_rows(path, limit, *, objects_only=False, skip_errors=ValueError, strip=True):
    """Limit the lookback, but include rows appended after locating the tail."""
    try:
        with open(path, "rb") as stream:
            _, data = tail_window(stream, limit, growing=True)
    except OSError:
        return
    yield from decode_rows(data, objects_only=objects_only, skip_errors=skip_errors, strip=strip)


def decode_rows(data, *, truncated=False, objects_only=False, skip_errors=ValueError, strip=True):
    lines = data.decode("utf-8", "replace").splitlines()
    if truncated:
        lines = lines[1:]  # 首行可能残缺，不能据此证明场次边界。
    for line in reversed(lines):
        if strip:
            line = line.strip()
        if not line or objects_only and not line.lstrip(" \t").startswith("{"):
            continue
        try:
            value = json.loads(line)
        except skip_errors:
            continue
        if not objects_only or isinstance(value, dict):
            yield value
