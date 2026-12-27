"""离线报告共用的 JSONL 读取、时间展示和用户标识脱敏。"""
import hashlib
import json
from collections import Counter
from datetime import datetime
from itertools import islice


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


def format_timestamp(ts, pattern, missing):
    try:
        return datetime.fromtimestamp(float(ts)).strftime(pattern)
    except Exception:
        return missing


def mask_uid(uid):
    """用户 ID 脱敏：取 sha256 前 12 位（稳定不可逆，跨天一致）。"""
    return hashlib.sha256(str(uid).encode("utf-8")).hexdigest()[:12]
