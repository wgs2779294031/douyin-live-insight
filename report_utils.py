"""离线报告共用的 JSONL 读取、时间展示和用户标识脱敏。"""
import hashlib
import json
import os
import re
from collections import Counter
from datetime import datetime
from itertools import islice

# 日报和 Excel 都以连续中文、字母数字为词元，各自再按报告口径过滤。
WORD_RE = re.compile(r"[\u4e00-\u9fa5]{2,}|[A-Za-z0-9]{2,}")

# 看板只统计这四类。日报也展示这四类，但索引仍保留场次记录中的其他事件。
CORE_EVENTS = {"danmaku": "发言", "enter": "进场", "like": "点赞", "gift": "礼物"}


class EventLog:
    """流式读取主链路，只保留弹幕原文。预计算场次已存在时无需解析其余事件的时间。"""

    def __init__(self, rows, *, summarize=True):
        self.messages = []
        self.counts = Counter()
        self.start = self.end = self.total = 0
        for row in rows:
            kind = row.get("type")
            self.total += 1
            if kind == "danmaku":
                self.messages.append(row)
            if summarize:
                self.counts[kind or "?"] += 1
                ts = int(row.get("ts") or 0)
                if ts > 0:
                    self.start = min(self.start or ts, ts)
                    self.end = max(self.end, ts)


def fields(record, keys):
    """按指定顺序选取字段，保留缺失项为 None。"""
    return {key: record.get(key) for key in keys}


def file_index(path, loader, cache):
    """单次构建内复用共享文件，文件替换或追加后重新索引。"""
    if not path:
        return {}
    try:
        stat = os.stat(path)
    except (OSError, ValueError):
        return {}
    if cache is None:
        return loader(path)
    version = stat.st_ino, stat.st_size, stat.st_mtime_ns
    if path not in cache or cache[path][0] != version:
        cache[path] = version, loader(path)
    return cache[path][1]


def read_json(path, default=None, *, skip_errors=Exception):
    """仅用于容错读取已有报告和元数据，异常范围由各入口决定。"""
    try:
        with open(path, encoding="utf-8") as source:
            return json.load(source)
    except skip_errors:
        return default


def iter_jsonl(path, *, skip_errors=json.JSONDecodeError, errors="strict", on_error=None,
               encoding="utf-8", max_lines=None):
    """仅跳过调用方允许的解析错误。上限按原始行数计，空行与坏行也占读取预算。"""
    with open(path, encoding=encoding, errors=errors) as source:
        for line in islice(source, max_lines):
            line = line.strip()
            if not line:
                continue
            try:
                value = json.loads(line)
            except skip_errors as error:
                if on_error is not None:
                    on_error(line, error)
                continue
            yield value


def load_jsonl(path, *, skip_errors=json.JSONDecodeError):
    return list(iter_jsonl(path, skip_errors=skip_errors))


def time_buckets(timestamps, seconds):
    """计数桶以整秒对齐，空桶由冷场统计按需补齐。"""
    return Counter((ts // seconds) * seconds for ts in timestamps)


def message_times(messages):
    """爆发和冷场沿用同一规则，先排除空时间戳再转整数。"""
    return (int(row["ts"]) for row in messages if row.get("ts"))


def format_timestamp(ts, pattern, missing):
    try:
        return datetime.fromtimestamp(float(ts)).strftime(pattern)
    except Exception:
        return missing


def mask_uid(uid):
    """用户 ID 脱敏：取 sha256 前 12 位（稳定不可逆，跨天一致）。"""
    return hashlib.sha256(str(uid).encode("utf-8")).hexdigest()[:12]
