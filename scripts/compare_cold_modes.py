#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""离线比较自适应旧下限、新下限和相对中位数三种冷场口径。

每种模式调用生产回放。只将已配对且不短于 --min-duration 的时段计入时长，
保留未闭合冷场的原始开始次数和阈值样本。

用法：
    python scripts/compare_cold_modes.py --date 2026-10-26
    python scripts/compare_cold_modes.py --date 2026-10-26 --min-duration 0
"""
from __future__ import annotations

import argparse
import glob
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import analyzer as az  # noqa: E402

MODES: List[Tuple[str, Dict[str, Any]]] = [
    ("adaptive-旧(3/6)", dict(cold_mode="adaptive",
                            cold_floor_enter=3.0, cold_floor_exit=6.0)),
    ("adaptive-新(.5/1)", dict(cold_mode="adaptive",
                             cold_floor_enter=0.5, cold_floor_exit=1.0)),
    ("relative(.5/.8)", dict(cold_mode="relative")),
]


def _danmu_files(data_dir: Path, date: str,
                 tags: Optional[List[str]] = None) -> List[Tuple[str, Path]]:
    out = []
    for p in sorted(glob.glob(str(data_dir / ("danmu_douyin_*_%s.jsonl" % date)))):
        m = re.match(r"^danmu_douyin_(.+)_(\d{4}-\d{2}-\d{2})\.jsonl$", os.path.basename(p))
        if m and (not tags or m.group(1) in tags):
            out.append((m.group(1), Path(p)))
    return out


def _run_mode(path: Path, cfg_kwargs: Dict[str, Any], baseline_minutes: int,
              min_duration: int) -> Dict[str, Any]:
    """按时间配对，直接保留有效时长和过滤次数。"""
    cfg = az.AnalyzerConfig(adaptive_baseline_minutes=baseline_minutes, **cfg_kwargs)
    events = []
    az.replay_jsonl(str(path), cfg, on_event=events.append)

    thresholds, kept = set(), []
    starts = filtered = 0
    start = None
    for event in sorted(events, key=lambda e: float(e.get("ts") or 0)):
        ts = float(event.get("ts") or 0)
        if event.get("event") == "cold_start":
            start = ts
            starts += 1
            thresholds.add(round(float(event.get("threshold") or 0), 1))
        elif event.get("event") == "cold_end" and start is not None:
            duration = max(0, int(ts - start))
            start = None
            if duration >= min_duration:
                kept.append(duration)
            else:
                filtered += 1
    kept.sort()
    return {
        "segments_raw": starts, "segments": len(kept), "filtered": filtered,
        "total_seconds": sum(kept),
        "max_seconds": kept[-1] if kept else 0,
        "median_seconds": kept[len(kept) // 2] if kept else 0,
        "thresholds": sorted(thresholds)[:4],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="冷场口径横向对比")
    ap.add_argument("--date", required=True)
    ap.add_argument("--tags", nargs="*", default=None)
    ap.add_argument("--baseline-minutes", type=int, default=15,
                    help="基线窗口（分钟），默认 15")
    ap.add_argument("--min-duration", type=int, default=30,
                    help="短于该秒数的冷场段不计（抖动过滤），0=不过滤")
    ap.add_argument("--data-dir", default=str(REPO_ROOT / "data"))
    args = ap.parse_args()

    files = _danmu_files(Path(args.data_dir), args.date, args.tags)
    if not files:
        print("没有匹配的 danmu 文件", file=sys.stderr)
        return 2

    print("日期 %s | 基线 %d 分钟 | 抖动过滤 ≥%d 秒\n" % (
        args.date, args.baseline_minutes, args.min_duration))
    head = "%-22s %-18s %6s %6s %10s %9s %8s" % (
        "主播", "口径", "段数", "被滤", "总时长", "最长段", "中位段")
    print(head)
    print("-" * len(head))
    for tag, path in files:
        res = []
        for label, kw in MODES:
            r = _run_mode(path, kw, args.baseline_minutes, args.min_duration)
            res.append(r)
            print("%-22s %-18s %6d %6d %9d秒 %8d秒 %7d秒" % (
                tag, label, r["segments"], r["filtered"],
                r["total_seconds"], r["max_seconds"], r["median_seconds"]))
        old, new = res[:2]
        print("%-22s → 最长段 %d→%d 秒，总时长 %d→%d 秒，阈值样本 %s→%s" % (
            "", old["max_seconds"], new["max_seconds"],
            old["total_seconds"], new["total_seconds"],
            old["thresholds"][:2], new["thresholds"][:2]))
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
