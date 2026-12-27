#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""重放冻结的弹幕文件，通过实时分析器和无主播卡的 PortraitService 生成画像。

标准 CLI/API 由 TaskStore 互斥和记账，保留模型门禁、预算与 metrics。
--max-calls 限制 generate 次数，--force 新建任务并追加归属行，不覆盖历史。
backfill_tag 仅保留旧式调用兼容，不负责耐久任务的成功判定。

用法：
  python scripts/portrait_backfill.py --tag synthetic --date 2026-10-12
  python scripts/portrait_backfill.py --tag synthetic --all-dates --every 300
  python scripts/portrait_backfill.py --tag A --tag B --date 2026-10-12 --force
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import uuid
from collections import deque
from datetime import date as CalendarDate
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import analyzer as az  # noqa: E402
from backfill_tasks import DEFAULT_PARAMETERS  # noqa: E402
from file_lock import file_lock  # noqa: E402
from scripts.record_io import finite  # noqa: E402
from llm_service import (  # noqa: E402
    DailyJsonlWriter, LLMConfig, PortraitService, load_llm_config,
)

DEFAULT_EVERY = DEFAULT_PARAMETERS["every"]  # 画像点间隔（秒），对齐实时 portrait_interval_seconds
DEFAULT_MIN_DANMAKU = DEFAULT_PARAMETERS["min_danmaku"]  # 冷场窗口弹幕下限，对齐实时 portrait_min_danmaku
DEFAULT_MAX_CALLS = DEFAULT_PARAMETERS["max_calls"]  # 单任务generate上限，不代表HTTP尝试数


def _parse_records(text, *, legacy=False):
    """旧入口先去空白，并保留其接受布尔值和非有限时间戳的历史行为。"""
    records, invalid = [], 0
    parse_errors = json.JSONDecodeError if legacy else (ValueError, TypeError)
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line.strip() if legacy else line)
        except parse_errors:
            record = None
        ts = record.get("ts") if isinstance(record, dict) else None
        valid = isinstance(ts, (int, float)) if legacy else finite(ts)
        if valid:
            records.append(record)
        else:
            invalid += 1
    records.sort(key=lambda item: item["ts"])
    return records, invalid


def _snapshot_input(data_dir: Path, tag: str, date: str):
    """Freeze one exact byte read; later appends cannot extend this execution."""
    name = f"danmu_douyin_{tag}_{date}.jsonl"
    try:
        raw = (data_dir / name).read_bytes()
        missing = False
    except FileNotFoundError:
        raw, missing = b"", True
    records, invalid = _parse_records(raw.decode("utf-8-sig", errors="replace"))
    return records, {
        "input_ref": name, "captured_at": time.time(), "missing": missing,
        "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw),
        "records": len(records), "invalid_records": invalid,
        "ts_min": records[0]["ts"] if records else None,
        "ts_max": records[-1]["ts"] if records else None,
    }


def _window_ends(analyzer, records, every):
    last_snapshot = None
    for record in records:
        try:
            analyzer.feed(record)
        except Exception:
            continue  # 单条坏记录不影响整体重放
        ts = record["ts"]
        if last_snapshot is not None:
            if ts - last_snapshot < every:
                continue
            yield ts
        last_snapshot = ts  # 对齐实时「首窗不推」


def _replay_windows(records, every, *, minimum=None, maximum=None):
    """冻结完整时间范围。过冷和超出调用上限的窗口只记录时间，不持有完整快照。"""
    analyzer = az.DanmuAnalyzer(az.AnalyzerConfig())
    eligible = 0
    for ts in _window_ends(analyzer, records, every):
        snapshot = None
        if maximum is None or eligible < maximum:
            sample = analyzer.get_snapshot()
            if minimum is None or _cold_count(sample) >= minimum:
                snapshot = sample
                eligible += 1
        yield ts, snapshot


def _dates_for_tag(data_dir, tag):
    prefix = f"danmu_douyin_{tag}_"
    dates = []
    for path in data_dir.glob("danmu_douyin_*.jsonl"):
        if not path.stem.startswith(prefix):
            continue
        suffix = path.stem[len(prefix):]
        try:
            if CalendarDate.fromisoformat(suffix).isoformat() == suffix:
                dates.append(suffix)
        except ValueError:
            continue
    return dates


def _read_records(path: Path) -> List[Dict[str, Any]]:
    """读弹幕 jsonl，按 ts 升序；坏行跳过。"""
    if not path.exists():
        return []
    return _parse_records(path.read_text(encoding="utf-8", errors="replace"), legacy=True)[0]


def backfill_tag(data_dir: Path, tag: str, date: str, svc: PortraitService,
                 every: int = DEFAULT_EVERY,
                 min_danmaku: int = DEFAULT_MIN_DANMAKU,
                 max_calls: int = DEFAULT_MAX_CALLS,
                 force: bool = False) -> Dict[str, Any]:
    """兼容旧入口，返回状态、窗口数、成功失败计数和输出路径。"""
    out_path = data_dir / f"portrait_{tag}_{date}.jsonl"
    result = {"status": "skipped", "windows": 0, "ok": 0, "fail": 0, "out_path": str(out_path)}
    if not force and out_path.exists() and out_path.stat().st_size > 0:
        return result

    records = _read_records(data_dir / f"danmu_douyin_{tag}_{date}.jsonl")
    if not records:
        result["status"] = "no_danmu"
        return result

    prefix = f"[{tag} {date}]"
    # 逐点落盘并刷新日志，让前端能展示进度，中途退出也保留已完成的点。
    with open(out_path, "a", encoding="utf-8") as fout:
        for ts, snap in _replay_windows(records, every, minimum=min_danmaku, maximum=max_calls):
            result["windows"] += 1
            calls = result["ok"] + result["fail"]
            if calls >= max_calls:
                break
            if snap is None:
                continue
            calls += 1
            print(f"{prefix} 第 {calls}/{max_calls} 次调用中…", flush=True)
            portrait = svc.generate(snap, profile=None)
            if portrait is None:
                result["fail"] += 1
                print(f"{prefix} 第 {calls} 次失败", flush=True)
                continue
            result["ok"] += 1
            row = {"ts": int(snap.get("ts") or ts), "room_tag": tag, "portrait": portrait}
            fout.write(json.dumps(row, ensure_ascii=False) + "\n")
            fout.flush()
            print(f"{prefix} 第 {result['ok']} 个画像点已落盘（调用 {calls}/{max_calls}）", flush=True)
    result["status"] = "done"
    return result


def _cold_count(snapshot):
    return int((snapshot.get("cold_window") or {}).get("count") or 0)


class _TaskAbort(RuntimeError):
    def __init__(self, state, reason):
        super().__init__(reason)
        self.state, self.reason = state, reason


_BLOCK_REASONS = {
    "global_paused", "purpose_paused", "control_changed", "control_epoch_changed", "credentials_changed",
    "client_unavailable", "daily_budget_exhausted", "budget_ledger_error", "task_blocked",
    "application_stopping",
}


def _credentials(cfg):
    return tuple(sorted((name, *(str(row.get(key) or "") for key in
                        ("api_key", "base_url", "model", "protocol")))
                        for name, row in cfg.providers.items()))


def _data_path(data_dir, name):
    base = Path(data_dir).resolve()
    path = base / name
    if Path(name).name != name or "\\" in name or path.resolve().parent != base:
        raise _TaskAbort("failed", "invalid_scope")
    return path


def _append_task_output(path, record):
    encoded = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    with file_lock(str(path)):
        with path.open("a+b") as stream:
            stream.seek(0, os.SEEK_END)
            if stream.tell():
                stream.seek(-1, os.SEEK_END)
                tail = stream.read(1)
                stream.seek(0, os.SEEK_END)
                if tail != b"\n":
                    stream.write(b"\n")
            start = stream.tell()
            if stream.write(encoded) != len(encoded):
                raise OSError("backfill output incomplete")
            stream.flush()
            os.fsync(stream.fileno())
            return start, stream.tell()


def execute_task(run, data_dir: Path, config_path: str) -> Dict[str, Any]:
    """Execute one claimed run; TaskStore remains the durable authority."""
    record = dict(run.record)
    task_id, tag, date = record["task_id"], record["tag"], record["data_date"]
    parameters = record.get("parameters") or {}
    counts = dict.fromkeys(("windows_total", "windows_seen", "calls", "ok", "fail", "skipped", "unknown"), 0)
    output_ref = {"path": f"portrait_{tag}_{date}.jsonl", "task_id": task_id,
                  "rows": 0, "byte_start": None, "byte_end": None}
    captured = None
    router = metrics_writer = None
    context = SimpleNamespace(reason="", pending=False, sent=False, signature=None)
    stages = []
    state, reason = "failed", "execution_failed"
    processed = {}

    def stop_reason():
        return (getattr(run, "stop_reason", "") or context.reason
                or getattr(router, "last_block_reason", "") or "task_blocked")

    def guarded():
        if context.reason:
            return False
        try:
            if not run.guard():
                return False
            if context.signature is not None:
                fresh = load_llm_config(config_path)
                if _credentials(fresh) != context.signature:
                    context.reason = "credentials_changed"
                    return False
            return True
        except Exception:
            context.reason = "task_state_unavailable"
            return False

    def fields():
        return {"counts": dict(counts), "input_snapshot": captured,
                "output_ref": dict(output_ref), "processed": dict(processed)}

    def progress(settled=False):
        try:
            run.progress(dispatch_settled=settled, **fields())
            if settled:
                context.pending = False
        except Exception:
            context.reason = "task_state_unavailable"
            raise _TaskAbort("unknown", "task_state_unavailable") from None

    def dispatch(provider, model):
        if not guarded():
            raise RuntimeError("task_blocked")
        try:
            # 同一供应商和模型的重试共用一个阶段。切换后不能替前一个阶段确认结果。
            if not stages or stages[-1].target != (provider, model):
                stages.append(SimpleNamespace(target=(provider, model), observed=False))
            context.pending = True  # 发送标记写失败也可能处于不确定状态。
            if run.before_send(provider, model) is False:
                raise RuntimeError("task_blocked")
            context.sent = True
        except Exception:
            context.reason = getattr(run, "stop_reason", "") or "task_state_unavailable"
            raise RuntimeError("task_state_unavailable") from None

    def metrics(rec):
        error_type = str(rec.get("error_type") or "")
        known = (rec.get("success") is True or error_type in ("empty_content", "credential_in_response")
                 or error_type.rsplit("_", 1)[-1] in ("400", "401", "403", "404", "422"))
        target = (rec.get("provider"), rec.get("model"))
        if known and not rec.get("probe") and stages and stages[-1].target == target:
            stages[-1].observed = True
        item = dict(rec, task_id=task_id, room_tag=tag, purpose="review", data_date=date)
        try:
            metrics_writer.write(item)
        except Exception:
            context.reason = "task_state_unavailable"
            raise RuntimeError("task_state_unavailable") from None

    try:
        every = int(parameters.get("every", DEFAULT_EVERY))
        minimum = int(parameters.get("min_danmaku", DEFAULT_MIN_DANMAKU))
        maximum = int(parameters.get("max_calls", DEFAULT_MAX_CALLS))
        if every <= 0 or minimum < 0 or maximum <= 0:
            raise _TaskAbort("failed", "invalid_parameters")
        output_path = _data_path(data_dir, output_ref["path"])
        _data_path(data_dir, f"danmu_douyin_{tag}_{date}.jsonl")
        if not guarded():
            raise _TaskAbort("blocked", stop_reason())
        cfg = load_llm_config(config_path)
        context.signature = _credentials(cfg)
        records, captured = _snapshot_input(Path(data_dir), tag, date)
        windows = deque(_replay_windows(records, every, minimum=minimum, maximum=maximum))
        counts["windows_total"] = len(windows)
        progress()
        if not records:
            raise _TaskAbort("failed", "no_data")
        del records
        metrics_writer = DailyJsonlWriter(str(data_dir), "llm_metrics")
        router = cfg.build_router(on_metrics=metrics, budget_dir=str(data_dir), tag=tag,
                                  automatic=False, control_epoch=record["control_epoch"],
                                  request_guard=guarded, control_data_dir=str(data_dir),
                                  on_dispatch=dispatch)
        if router is None or not router.is_available:
            raise _TaskAbort("blocked", "client_unavailable")
        svc = PortraitService(router, purpose="review")
        while windows:
            if not guarded():
                blocked = stop_reason()
                raise _TaskAbort("unknown" if blocked == "task_state_unavailable" else "blocked", blocked)
            if counts["calls"] >= maximum:
                state, reason = ("partial" if counts["ok"] else "failed"), "call_limit"
                break
            ts, snapshot = windows.popleft()
            counts["windows_seen"] += 1
            processed["current_window_ts"] = ts
            if snapshot is None:
                counts["skipped"] += 1
                processed["processed_ts_end"] = ts
                progress()
                continue
            progress()
            counts["calls"] += 1
            stages.clear()
            try:
                portrait = svc.generate(snapshot, profile=None)
            except Exception:
                portrait = None
            blocked = getattr(router, "last_block_reason", "") if guarded() else stop_reason()
            unresolved = context.pending and any(not stage.observed for stage in stages)
            if portrait is not None:
                try:
                    start, end = _append_task_output(output_path, {
                        "ts": int(snapshot.get("ts") or ts), "room_tag": tag,
                        "task_id": task_id, "purpose": "review", "portrait": portrait,
                    })
                except Exception:
                    counts["unknown"] += 1
                    raise _TaskAbort("unknown", "output_write_failed") from None
                counts["ok"] += 1
                output_ref["rows"] += 1
                if output_ref["byte_start"] is None:
                    output_ref["byte_start"] = start
                output_ref["byte_end"] = end
            elif not blocked and not unresolved:
                counts["fail"] += 1
            if portrait is not None or not unresolved:
                processed["processed_ts_end"] = ts
            if unresolved:
                counts["unknown"] += 1
                progress()
                raise _TaskAbort("unknown", "task_state_unavailable" if context.reason
                                 == "task_state_unavailable" else "request_result_unknown")
            progress(settled="task_state_unavailable" not in (context.reason, blocked))
            if blocked:
                raise _TaskAbort("blocked" if blocked in _BLOCK_REASONS else "unknown", blocked)
        else:
            state = "succeeded"
            reason = "completed" if counts["calls"] else "no_eligible_windows"
            if counts["fail"]:
                state, reason = ("partial" if counts["ok"] else "failed"), "completed_with_failures"
    except _TaskAbort as error:
        state, reason = error.state, error.reason
    except Exception:
        state, reason = ("unknown" if context.sent else "failed"), "execution_failed"
    finally:
        for resource in (metrics_writer, router):
            close = getattr(resource, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    state, reason = "unknown", "cleanup_failed"
        for settled in (not context.pending, False):
            try:
                run.finish(state, reason=reason, dispatch_settled=settled, **fields())
                break
            except Exception:
                state, reason = "unknown", "task_state_unavailable"
        else:
            return {"task_id": task_id, "state": state, "status": state, "reason": reason}
    try:
        return run.public()
    except Exception:
        return {"task_id": task_id, "state": "unknown", "status": "unknown",
                "reason": "task_state_unavailable"}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="事后批量画像（弹幕重放→LLM→portrait jsonl）")
    ap.add_argument("--task-id", help=argparse.SUPPRESS)
    ap.add_argument("--tag", action="append",
                    help="主播标签（可多次）")
    ap.add_argument("--date", action="append",
                    help="日期 YYYY-MM-DD（可多次；与 --all-dates 二选一）")
    ap.add_argument("--all-dates", action="store_true",
                    help="自动扫描该 tag 全部有弹幕数据的日期")
    ap.add_argument("--every", type=int,
                    help=f"画像点间隔秒（默认 {DEFAULT_EVERY}，对齐实时）")
    ap.add_argument("--min-danmaku", type=int,
                    help=f"窗口弹幕下限（默认 {DEFAULT_MIN_DANMAKU}，对齐实时熔断）")
    ap.add_argument("--max-calls", type=int,
                    help=f"单任务generate调用封顶（默认 {DEFAULT_MAX_CALLS}）")
    ap.add_argument("--force", action="store_true",
                    help="明确新建独立run并追加结果，保留旧输出和历史任务")
    ap.add_argument("--data-dir", default=str(REPO_ROOT / "data"))
    ap.add_argument("--config", default=str(REPO_ROOT / "config.json"))
    args = ap.parse_args(argv)
    overrides = {key: value for key, value in vars(args).items() if key in DEFAULT_PARAMETERS and value is not None}
    if args.task_id and (args.tag or args.date or args.all_dates or args.force or overrides):
        ap.error("子任务只允许从任务记录读取处理范围与参数")
    if not args.task_id and (not args.tag or bool(args.date) == bool(args.all_dates)):
        ap.error("请提供 --tag，并选择 --date 或 --all-dates")
    from backfill_tasks import TaskStore
    data_dir, config_path = Path(args.data_dir).resolve(), str(Path(args.config).resolve())
    try:
        store = TaskStore(data_dir=str(data_dir), config_path=config_path)
        if args.task_id:
            run = store.claim(args.task_id, timeout=10)
            result = execute_task(run, data_dir, config_path)
            print(json.dumps(result, ensure_ascii=False), flush=True)
            return 0 if result.get("state", result.get("status")) == "succeeded" else 2
        code = 0
        parameters = dict(DEFAULT_PARAMETERS, **overrides)
        seen = set()
        for tag in dict.fromkeys(item.strip() for item in args.tag):
            dates = _dates_for_tag(data_dir, tag) if args.all_dates else args.date
            for date in sorted(set(item.strip() for item in dates)):
                physical = os.path.normcase(str(data_dir / f"portrait_{tag}_{date}.jsonl"))
                if physical in seen:
                    continue
                seen.add(physical)
                response, run = store.reserve_inline(tag, date, force=args.force, parameters=parameters,
                                                     request_id=uuid.uuid4().hex if args.force else None)
                if run is not None:
                    result = execute_task(run, data_dir, config_path)
                    response = dict(response, task=result, status=result.get("state", result.get("status")))
                print(json.dumps(response, ensure_ascii=False), flush=True)
                status = (response.get("task") or {}).get("state", response.get("status"))
                if status not in ("succeeded", "running", "launching", "queued"):
                    code = 2
        return code
    except Exception:
        print(json.dumps({"ok": False, "state": "unknown", "reason": "task_state_unavailable"}), flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
