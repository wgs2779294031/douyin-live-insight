#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""用当前规则配置重放历史弹幕，按原日期补写 cold_start / cold_end。

规则事件独立于模型台词。已有标签默认跳过，--force 会追加记录。

用法：
  python scripts/backfill_cold_events.py --tag 就业-冤种小徐 --date 2026-10-25
  python scripts/backfill_cold_events.py --all-dates
  python scripts/backfill_cold_events.py --all-tags --all-dates --force
"""
from __future__ import annotations

import argparse
import glob
from contextlib import closing, suppress
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import analyzer as az  # noqa: E402
from room_runtime import ColdEventLog  # noqa: E402
from report_utils import iter_jsonl  # noqa: E402

RE_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _today_str() -> str:
    import time as _t
    return _t.strftime("%Y-%m-%d")


def _records(path, limit=None):
    yield from iter_jsonl(path, errors="replace", skip_errors=ValueError, max_lines=limit)


def _first_room_id(path: Path) -> str:
    """从弹幕文件里取平台房间号（第一行有 room_id 的）。"""
    with suppress(OSError):
        return next((str(r["room_id"]) for r in _records(path, 200) if r.get("room_id")), "")
    return ""


def _already_has(out: Path, tag: str) -> bool:
    """沿用已落盘 JSON 的分隔符，遇到首条匹配就停止读取。"""
    marker = '"room_tag": "%s"' % tag
    with suppress(OSError):
        with out.open(encoding="utf-8", errors="replace") as rows:
            return any(marker in line for line in rows)
    return False


def backfill_one(data_dir: Path, tag: str, date: str,
                 force: bool = False) -> Dict[str, Any]:
    out = data_dir / ("cold_events_%s.jsonl" % date)
    danmu = data_dir / ("danmu_douyin_%s_%s.jsonl" % (tag, date))
    result = {"status": "no_danmu", "tag": tag, "date": date, "sessions": 0}
    if not danmu.exists():
        return result
    if not force and _already_has(out, tag):
        result["status"] = "skipped"
        return result

    room_id = _first_room_id(danmu)
    # 与生产共用配置文件中的阈值、基线和最短时长。
    cfg = az.load_analyzer_config()
    log = ColdEventLog(str(data_dir), tag, room_id, date=date,
                       min_duration=getattr(cfg, "cold_min_duration_seconds", 0))
    with closing(log):
        az.replay_jsonl(str(danmu), cfg, on_event=log)

    # 强制追加时仍汇总文件中该主播的全部历史段。
    rows = _records(out) if out.exists() else ()
    sessions = sum(r.get("room_tag") == tag and r.get("event") == "cold_start" for r in rows)
    result.update(status="done", sessions=sessions, room_id=room_id)
    return result


def _all_tags(data_dir: Path) -> List[str]:
    tags = set()
    for path in glob.iglob(str(Path(data_dir) / "danmu_douyin_*.jsonl")):
        stem = Path(path).name[len("danmu_douyin_"):-len(".jsonl")]
        if match := re.match(r"^(.+)_(\d{4}-\d{2}-\d{2})$", stem):
            tags.add(match[1])
    return sorted(tags)


def _all_dates(data_dir: Path, tag: Optional[str] = None) -> List[str]:
    paths = glob.iglob(str(Path(data_dir) / ("danmu_douyin_%s_*.jsonl" % (tag or "*"))))
    suffix = re.compile(r"_(\d{4}-\d{2}-\d{2})\.jsonl$")
    return sorted({match[1] for path in paths if (match := suffix.search(Path(path).name))})


def main() -> int:
    ap = argparse.ArgumentParser(description="回填历史冷场事件（规则层重放）")
    ap.add_argument("--tag", action="append", default=[],
                    help="主播标签（可多次；不给则配合 --all-tags）")
    ap.add_argument("--date", action="append", default=[],
                    help="日期 YYYY-MM-DD（可多次；不给则用 --all-dates）")
    ap.add_argument("--all-tags", action="store_true", help="所有有弹幕的 tag")
    ap.add_argument("--all-dates", action="store_true", help="该 tag 所有有弹幕的日期")
    ap.add_argument("--force", action="store_true",
                    help="已有记录也重跑（会追加重复行，慎用）")
    ap.add_argument("--skip-today", action="store_true",
                    help="跳过今天（文件正被采集进程追加写，移不走也覆盖不了）")
    ap.add_argument("--data-dir", default=str(REPO_ROOT / "data"))
    args = ap.parse_args()

    data_dir = Path(args.data_dir)
    tags = list(args.tag) or (_all_tags(data_dir) if args.all_tags else [])
    if not tags:
        print("没有指定 tag（用 --tag 或 --all-tags）", file=sys.stderr)
        return 2

    total = dict.fromkeys(("done", "skipped", "no_danmu", "sessions"), 0)
    for tag in tags:
        dates = list(args.date) or (_all_dates(data_dir, tag) if args.all_dates else [])
        if not dates:
            print("[%s] 没有指定日期（用 --date 或 --all-dates）" % tag, file=sys.stderr)
            continue
        for date in dates:
            if not RE_DATE.match(date):
                print("[%s %s] 日期格式不对，跳过" % (tag, date), file=sys.stderr)
                continue
            if args.skip_today and date == _today_str():
                continue
            r = backfill_one(data_dir, tag, date, force=args.force)
            total[r["status"]] = total.get(r["status"], 0) + 1
            total["sessions"] += r["sessions"]
            print("[%s %s] %s 冷场 %d 段 room_id=%s"
                  % (tag, date, r["status"], r["sessions"], r.get("room_id", "")))
    print("汇总：写入 %d 个 (tag,date)，跳过 %d，无弹幕 %d，共 %d 段冷场"
          % (total["done"], total["skipped"], total["no_danmu"], total["sessions"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
