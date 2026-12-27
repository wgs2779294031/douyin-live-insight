"""Read-only projections of existing LLM metrics; never a budget or billing ledger.

Version-2 attempt timestamps define the local call date. A logical metric may
touch two dates; its record count is therefore not an HTTP-attempt count.
Historical usage without attempt evidence remains explicitly incomplete.
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal, localcontext
import json
import hashlib
from pathlib import Path
import re
import sys

_PROJECT_ROOT = str(Path(__file__).resolve().parents[1])
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from llm_client import TOKEN_FIELDS, _token_count as _tokens
from scripts.backfill_tasks import _TASK as _TASK_ID, read_manifest, valid_day

# All SDK groupings count the same token components. Include explicit zeroes.
_ATTEMPT_COUNTS = {"sdk_attempts": 0, **{"known_" + key: 0 for key in TOKEN_FIELDS}}
_COVERAGE_COUNTS = ("known_usage_records", "unknown_usage_records", "legacy_records", "invalid_records",
                    "conflicting_records", "unattributed_records", "undated_records", "uncovered_dispatches",
                    "unknown_price_components")
_METRIC_FILE = re.compile(r"^llm_metrics_(\d{4}-\d{2}-\d{2})\.jsonl$")
_METRIC_ID = re.compile(r"[0-9a-f]{32}")
_INCOMPLETE_FILE = object()


class UsageError(ValueError):
    code = "invalid_usage_filter"


def _day(value):
    if value is None or value == "":
        return None
    if not valid_day(value):
        raise UsageError("日期筛选无效。")
    return value


def _text(value):
    return value if isinstance(value, str) and len(value) <= 256 and not any(ord(c) < 32 for c in value) else ""


def _call_day(value):
    if type(value) not in (int, float):
        return None
    try:
        return datetime.fromtimestamp(value).date().isoformat()
    except (ValueError, OSError, OverflowError):
        return None


def _price_attempt(prices, record, attempt):
    """Accumulate an attempt's known price, returning its missing component count."""
    # The sole price implementation belongs to llm_pricing. No config fallback.
    try:
        from llm_pricing import estimate_known_usage
        estimate = estimate_known_usage(dict(attempt, provider=record.get("provider"), model=record.get("model")))
        if not isinstance(estimate, dict) or estimate.get("amount") is None:
            return 2
        currency = estimate["currency"]
        amount = Decimal(str(estimate["amount"]))
        if not amount.is_finite() or amount < 0 or not re.fullmatch(r"[A-Z]{3,8}", currency):
            return 2
    except Exception:
        return 2
    priced = sum(estimate.get(key) is True for key in ("input_priced", "output_priced"))
    group = _add_price(prices, currency, amount)
    group["priced_components"] += priced
    group["unknown_price_components"] += 2 - priced
    if version := _text(estimate.get("version")):
        group["price_versions"].add(version)
        group["price_snapshots"][version] = {"version": version,
            "source": "user_entered" if estimate.get("source") == "user_entered" else "unknown",
            "saved_at": _text(estimate.get("saved_at")) or None}
    return 2 - priced


def _diagnostic(record):
    if record.get("probe") is True:
        return "probe"
    if record.get("test") is True or record.get("purpose") in ("connection_test", "test"):
        return "test"
    return None


def _filters(call_date, tag, task_id, purpose, data_date):
    call_date, data_date = _day(call_date), _day(data_date)
    if any(value is not None and not _text(value) for value in (tag, purpose)):
        raise UsageError("用量筛选无效。")
    if task_id is not None and (not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id)):
        raise UsageError("任务标识无效。")
    return {"kind": "task" if task_id else "room" if tag else "global",
            "call_date": call_date, "data_date": data_date, "room_tag": tag,
            "task_id": task_id, "purpose": purpose, "date_basis": "sdk_attempt_time",
            "coverage_basis": "recorded_metrics_only"}


def _attempts(record):
    values = record.get("sdk_attempt_usage")
    valid = (_tokens(record.get("metrics_version")) == 2 and isinstance(values, list)
             and isinstance(record.get("metric_id"), str)
             and _METRIC_ID.fullmatch(record["metric_id"]) is not None
             and len(values) <= 3 and all(isinstance(item, dict) for item in values)
             and _tokens(record.get("sdk_attempts")) == len(values)
             and record.get("sent") is bool(values))
    return values if valid else None


def _conflicting_metric_ids(records, *, select=None):
    """Exact duplicate payloads dedupe; conflicting identities are untrusted."""
    signatures, conflicts = {}, set()
    for record in records:
        if select is not None:
            select(record)
        if not isinstance(record, dict):
            continue
        metric_id = record.get("metric_id")
        if not isinstance(metric_id, str) or not _METRIC_ID.fullmatch(metric_id):
            continue
        try:
            payload = json.dumps(record, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
            signature = hashlib.sha256(payload.encode("utf-8")).digest()
        except (TypeError, ValueError):
            # Non-JSON payloads cannot be accepted as evidence for this identity.
            conflicts.add(metric_id)
            continue
        if signatures.setdefault(metric_id, signature) != signature:
            conflicts.add(metric_id)
    return conflicts


def _add_tokens(record, totals, provider, date=None):
    """Only count known components, including an explicitly reported zero."""
    known = {"known_" + key: value for key in TOKEN_FIELDS if (value := _tokens(record.get(key))) is not None}
    groups = (totals, provider) if date is None else (totals, provider, date)
    for group in groups:
        group["sdk_attempts"] += date is not None
        for key, value in known.items():
            group[key] += value
    return len(known)


def _add_price(prices, currency, amount, initial=None):
    if currency not in prices:
        prices[currency] = dict(initial or {}, currency=currency, amount=Decimal(0),
                                priced_components=0, unknown_price_components=0,
                                price_versions=set(), price_snapshots={})
    group = prices[currency]
    with localcontext() as context:
        context.prec = 80
        group["amount"] += amount
    return group


def _finish_usage(result, prices, *, partial):
    totals = result["totals"]
    estimates = []
    for currency, group in sorted(prices.items()):
        group["amount"] = format(group["amount"], "f")
        group["price_versions"] = sorted(group["price_versions"])
        snapshots = group["price_snapshots"]
        group["price_snapshots"] = [snapshots[key] for key in sorted(snapshots)]
        group["partial"] = group.get("partial", False) or partial
        estimates.append(group)
    result.update(estimates=estimates, calls=totals["metric_records"],
                  prompt_tokens=totals["known_prompt_tokens"],
                  completion_tokens=totals["known_completion_tokens"],
                  total_tokens=totals["known_total_tokens"], cost_cny=None,
                  note="仅汇总已记录指标；模型记录数不等于画像点或HTTP尝试数，缺失记录与usage不代表免费。")
    if len(estimates) == 1 and estimates[0]["currency"] == "CNY" and not estimates[0]["partial"]:
        result["cost_cny"] = float(estimates[0]["amount"])
    return result


def aggregate_records(records, *, call_date=None, tag=None, task_id=None, purpose=None,
                      data_date=None, include_probes=False, invalid_records=0,
                      source_complete=True):
    """Aggregate recorded evidence only, with no model/config/ledger writes.

    ``calls`` is retained for old clients and means metric records, never task
    generate count or actual HTTP count. Known token components can be partial.
    """
    scope = _filters(call_date, tag, task_id, purpose, data_date)
    return _aggregate(records, scope, include_probes, invalid_records, source_complete,
                      data_date=data_date)


def _select_usage(records, scope, data_date, coverage, diagnostics):
    """Scan every identity once. Keep only the requested rows and task-wide evidence."""
    call_date = scope["call_date"]
    ownership = {key: scope[key] for key in ("room_tag", "task_id", "purpose")
                 if scope[key] is not None}
    # An explicit empty date still requires material ownership, even though scope displays None.
    if data_date is not None:
        ownership["data_date"] = data_date

    selected, task_rows = {}, []

    def select(record):
        if record is _INCOMPLETE_FILE:
            coverage["source_complete"] = False
            return
        if not isinstance(record, dict):
            coverage["invalid_records"] += 1
            return
        if scope["task_id"] and record.get("task_id") == scope["task_id"]:
            task_rows.append(record)
        if any(record.get(key) and record[key] != expected for key, expected in ownership.items()):
            return
        attempts = _attempts(record)
        # Legacy and unsent rows use the record timestamp for filtering only.
        dated = [(_call_day(item.get("ts")), item) for item in attempts or (record,)]
        coverage["undated_records"] += any(day is None for day, _ in dated)
        if call_date:
            dated = [(day, item) for day, item in dated if day == call_date]
        if not dated:
            return
        # Missing ownership is a coverage gap, never a reason to use global totals.
        missing = any(not record.get(key) for key in ownership)
        diagnostic = _diagnostic(record)
        if diagnostic and diagnostics["excluded"]:
            if not missing:
                diagnostics[diagnostic + "_records"] += 1
            return
        if missing:
            coverage["unattributed_records"] += 1
            return
        # Integer slots never collide with a real (string) identity. Legacy
        # rows lacking a usable ID must each count, even for identical payloads.
        key = record.get("metric_id")
        if not isinstance(key, str) or not 8 <= len(key) <= 128:
            key = len(selected)
        # None means a legacy record. An empty list proves no SDK send.
        selected.setdefault(key, (record, dated if attempts else attempts, diagnostic))

    conflicting_ids = _conflicting_metric_ids(records, select=select)
    for key in conflicting_ids:
        if selected.pop(key, None) is not None:
            coverage["invalid_records"] += 1
            coverage["conflicting_records"] += 1
    return selected.values(), task_rows, conflicting_ids


def _aggregate(records, scope, include_probes, invalid_records, source_complete, data_dir=None,
               *, data_date):
    if type(include_probes) is not bool:
        raise UsageError("用量筛选无效。")
    scope["include_probes"] = include_probes
    totals = {"metric_records": 0, "business_records": 0, "probe_records": 0, "test_records": 0,
              "not_sent_records": 0, "failed_records": 0, "successful_records": 0,
              "latency_ms_total": 0, "latency_records": 0, **_ATTEMPT_COUNTS, "known_total_tokens": 0}
    # Preserve the original JSON field order for report exports, including empty reports.
    coverage = {"status": "no_records", **dict.fromkeys(_COVERAGE_COUNTS[:-1], 0),
                "pending_task": False, "source_complete": source_complete, "unknown_price_components": 0}
    coverage["invalid_records"] = max(0, invalid_records)
    diagnostics = {"probe_records": 0, "test_records": 0, "excluded": not include_probes,
                   "connection_tests_included": False, "connection_tests_status": "not_recorded",
                   "daily_report_included": False, "daily_report_status": "report_local_only"}
    prices, dates, providers = {}, {}, {}
    known_components = 0
    selected, task_rows, conflicting_ids = _select_usage(records, scope, data_date, coverage, diagnostics)
    source_complete = coverage["source_complete"]
    coverage["source_complete"] = source_complete is True
    for record, attempts, diagnostic in selected:
        category = (diagnostic or "business") + "_records"
        if diagnostic:
            diagnostics[category] += 1
        totals["metric_records"] += 1
        totals[category] += 1
        totals["failed_records"] += record.get("success") is False
        totals["successful_records"] += record.get("success") is True
        latency = _tokens(record.get("latency_ms"))
        if latency is not None:
            totals["latency_ms_total"] += latency
            totals["latency_records"] += 1
        pkey = tuple(_text(record.get(key)) or "unknown" for key in ("provider", "model"))
        provider = providers.get(pkey)
        if provider is None:
            provider = providers[pkey] = dict(provider=pkey[0], model=pkey[1], metric_records=0, **_ATTEMPT_COUNTS)
        provider["metric_records"] += 1
        # Legacy totals are useful, but never proof of a send or price.
        fully_known = attempts is not None
        if attempts is None:
            coverage["legacy_records"] += 1
            coverage["unknown_price_components"] += 2
            known_components += _add_tokens(record, totals, provider)
        elif not attempts:
            totals["not_sent_records"] += 1
        else:
            for day, attempt in attempts:
                bucket = day or "unknown"
                if bucket not in dates:
                    dates[bucket] = dict(call_date=day, **_ATTEMPT_COUNTS)
                known = _add_tokens(attempt, totals, provider, dates[bucket])
                known_components += known
                fully_known &= day is not None and known == 2
                coverage["unknown_price_components"] += _price_attempt(prices, record, attempt)
        coverage["known_usage_records" if fully_known else "unknown_usage_records"] += 1

    if not source_complete or any(coverage[key] for key in (
            "unknown_usage_records", "invalid_records", "unattributed_records", "undated_records")):
        coverage["status"] = "partial" if known_components else "unknown"
    elif totals["metric_records"]:
        coverage["status"] = "complete"
    coverage["price_complete"] = coverage["status"] == "complete" and not coverage["unknown_price_components"]
    totals["known_total_tokens"] = totals["known_prompt_tokens"] + totals["known_completion_tokens"]
    result = {"scope": scope, "totals": totals, "coverage": coverage, "estimates": [],
              "diagnostics": diagnostics, "by_call_date": [dates[key] for key in sorted(dates)],
              "by_provider": list(providers.values())}
    if data_dir is not None:
        _task_coverage(result, data_dir, scope["task_id"], task_rows, conflicting_ids)
    return _finish_usage(result, prices, partial=not coverage["price_complete"])


def usage_text(usage):
    """Shared plain-text estimate wording for existing report/health exports."""
    if not isinstance(usage, dict):
        return "用量与估算费用未知"
    estimates = usage.get("estimates") or []
    if not estimates:
        return "无估价依据；已记录用量覆盖" + ("完整" if usage.get("coverage", {}).get("status") == "complete" else "不完整或未知")
    parts = [f"{item['currency']} {item['amount']}" + ("（仅已知部分）" if item.get("partial") else "")
             for item in estimates]
    return "按发送时用户单价快照估算：" + "；".join(parts) + "（非提供商账单）"


def merge_usage_summaries(summaries):
    """Sum disjoint report sections, never re-price or mix currencies."""
    summaries = list(summaries)
    result = aggregate_records([])
    result["scope"]["kind"] = "report"
    result["scope"]["coverage_basis"] = "report_local_metrics_only"
    prices = {}
    for summary in summaries:
        for field, keys in (("totals", result["totals"]), ("coverage", _COVERAGE_COUNTS)):
            for key in keys:
                result[field][key] += summary.get(field, {}).get(key, 0)
        for estimate in summary.get("estimates", []):
            group = _add_price(prices, estimate["currency"], Decimal(estimate["amount"]), estimate)
            group["partial"] = group["partial"] or estimate["partial"]
            group["priced_components"] += estimate["priced_components"]
            group["unknown_price_components"] += estimate["unknown_price_components"]
            group["price_versions"].update(estimate["price_versions"])
            group["price_snapshots"].update({item["version"]: item for item in estimate["price_snapshots"]})
    complete = bool(summaries) and all(item["coverage"]["status"] == "complete" for item in summaries)
    result["coverage"]["status"] = "complete" if complete else "partial" if summaries else "no_records"
    result["coverage"]["price_complete"] = bool(summaries) and all(item["coverage"]["price_complete"] for item in summaries)
    return _finish_usage(result, prices, partial=not result["coverage"]["price_complete"])


def _metric_files(data_dir):
    return (p for p in sorted(Path(data_dir).glob("llm_metrics_*.jsonl")) if _METRIC_FILE.fullmatch(p.name))


def metrics_fingerprint(data_dir):
    """All call-date files participate, including today's backfill of old data."""
    result = []
    try:
        for path in _metric_files(data_dir):
            try:
                stat = path.stat()
                result.append((path.name, stat.st_mtime_ns, stat.st_size))
            except OSError:
                result.append((path.name, None, None))
    except OSError:
        return (("unavailable", None, None),)
    return tuple(result)


def _task_coverage(result, data_dir, task_id, records, conflicting_ids=None):
    if not task_id:
        return
    path = Path(data_dir) / "backfill_tasks" / (_TASK_ID.fullmatch(task_id).group(1) + ".json")
    try:
        manifest = read_manifest(path, usage=True)
        record, = (row for row in manifest["runs"] if row["task_id"] == task_id)
        markers = record.get("dispatch_count")
        sent, settled = record.get("may_have_sent"), record.get("dispatch_settled")
        tag, data_date = record.get("tag"), _day(record.get("data_date"))
        if (_tokens(markers) is None
                or type(sent) is not bool or type(settled) is not bool
                or sent != bool(markers)
                or not _text(tag) or data_date is None):
            raise ValueError
        # Only the same task's material ownership can cover its durable markers.
        # Call-date filtering is deliberately absent: a task can span midnight.
        seen_ids = _conflicting_metric_ids(records) if conflicting_ids is None else set(conflicting_ids)
        all_task_attempts = 0
        for metric in records:
            if metric.get("task_id") != task_id:
                continue
            if (metric.get("room_tag"), metric.get("data_date"), metric.get("purpose")) != (tag, data_date, "review"):
                raise ValueError
            if (attempts := _attempts(metric)) and metric["metric_id"] not in seen_ids:
                seen_ids.add(metric["metric_id"])
                all_task_attempts += len(attempts)
        if all_task_attempts > markers:
            raise ValueError
        # Marker writes precede actual SDK sends, so this is a conservative gap,
        # explicitly not an additional HTTP count or token estimate.
        uncovered = markers - all_task_attempts
        pending = sent and not settled
    except (OSError, ValueError, KeyError, TypeError, AttributeError, StopIteration):
        result["coverage"]["task_state_unavailable"] = True
        uncovered, pending = 0, True
    result["coverage"].update(uncovered_dispatches=uncovered, pending_task=pending)
    if uncovered or pending:
        result["coverage"]["status"] = "partial" if result["totals"]["metric_records"] else "unknown"
        result["coverage"]["price_complete"] = False


def read_usage(data_dir, call_date=None, *, tag=None, task_id=None, purpose=None,
               data_date=None, include_probes=False):
    """Read existing metrics and (only for task lookup) conservative lease evidence."""
    scope = _filters(call_date, tag, task_id, purpose, data_date)
    return _aggregate(_metric_rows(data_dir), scope, include_probes, 0, True, data_dir,
                      data_date=data_date)


def _metric_lines(stream, limit=1024 * 1024):
    """Consume an oversized line once without first loading its entire contents."""
    while line := stream.readline(limit + 1):
        if len(line) > limit:
            blank = line.isspace()
            while line and not line.endswith("\n"):
                line = stream.readline(limit + 1)
                blank = blank and not line.strip()
            if not blank:
                yield None
        elif line.strip():
            try:
                yield json.loads(line)
            except (ValueError, TypeError, RecursionError):
                yield None


def _metric_rows(data_dir):
    """A missing file is a coverage gap, distinct from a malformed row."""
    try:
        for path in _metric_files(data_dir):
            if path.is_symlink():
                yield _INCOMPLETE_FILE
                continue
            try:
                with path.open(encoding="utf-8-sig") as stream:
                    yield from _metric_lines(stream)
            except (OSError, UnicodeError):
                yield _INCOMPLETE_FILE
    except OSError:
        yield _INCOMPLETE_FILE
