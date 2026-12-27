#!/usr/bin/env python
"""从已保存的 feed 记录读取房间映射，逐轮扫描福袋并写出含未命中的 JSONL。

查询使用内部房间号 id_str，不能用网页展示号 web_rid 替代。
例如 python scripts/scan_luckybox.py --feed-capture ../captures/x.json --rounds 5 --interval 20
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import load_config  # noqa: E402
from scripts.scan_feed import iter_rooms, scan_output  # noqa: E402
from browser_tools import resolve_capture  # noqa: E402

LUCKYBOX_URL = "https://live.douyin.com/webcast/luckybox/box/list/"
_BASE_PARAMS = {
    "aid": "6383", "app_name": "douyin_web", "live_id": "1", "device_platform": "web",
    "language": "zh-CN", "cookie_enabled": "true", "screen_width": "1536",
    "screen_height": "864", "browser_language": "zh-CN", "browser_platform": "Win32",
    "browser_name": "Chrome", "browser_version": "153.0.0.0",
    "os_name": "Windows", "os_version": "10", "platform": "PC",
}


def _resolve_capture_path(path: str) -> Path:
    """完整路径/cwd 或显式抓包目录；不依赖另一台机器的 WorkBuddy 安装。"""
    return resolve_capture(path)


def parse_feed_capture(path: str) -> List[Dict[str, Any]]:
    """连麦字段是页面配置线索，不能据此判定正在连麦。"""
    captures = json.loads(_resolve_capture_path(path).read_text(encoding="utf-8"))
    return [room for item in captures
            if "/webcast/feed/?" in item.get("url", "") and len(item.get("body") or "") >= 100000
            for room in iter_rooms(json.loads(item["body"]), captured=True)]


def query_luckybox(room_id: str, user_agent: str, timeout: int = 8) -> Dict[str, Any]:
    p = dict(_BASE_PARAMS)
    p["room_id"] = str(room_id)
    r = requests.get(LUCKYBOX_URL, params=p, headers={"User-Agent": user_agent},
                     timeout=timeout)
    r.raise_for_status()
    return r.json()


def by_popularity(room):
    return -(room.get("user_count") or 0)


def report_hits(hits, path, heading="命中福袋房："):
    """完整消费扫描结果后，按首次命中顺序展示房间和昵称。"""
    names = dict.fromkeys((row["web_rid"], row["nick"]) for row in hits)
    print(f"\n已写 {path}")
    if not names:
        return False
    print(heading)
    for web_rid, nick in names:
        print(f"  · {web_rid} {nick}")
    return True


def scan_hits(rooms, rounds, interval, cfg, path, *, query, pooled):
    """成功响应逐条落盘。命中才向调用者返回，保留各自的记录格式和等待间隔。"""
    count = 0
    with open(path, "a", encoding="utf-8") as stream:
        for number in range(1, rounds + 1):
            for room in rooms:
                try:
                    result = query(room["id_str"], cfg.user_agent)
                except Exception as error:
                    label = "扫 " if pooled else "轮"
                    print(f"  [{label}{number}] ERR {room['web_rid']} {error}", flush=pooled)
                    continue
                boxes, extra = result.get("data") or [], result.get("extra") or {}
                row = {"ts": int(time.time()), "pass" if pooled else "round": number,
                       "web_rid": room["web_rid"], "room_id": room["id_str"], "nick": room["nick"],
                       "title": room.get("title", ""), "user_count": room.get("user_count") or 0, "box_count": len(boxes)}
                if pooled:
                    row["boxes"] = boxes
                row.update((key, extra.get(key)) for key in ("current_round", "pct", "rush_condition"))
                row.setdefault("boxes", boxes)
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
                stream.flush()
                if boxes:
                    count += 1
                    label = "扫" if pooled else "轮"
                    detail = f"round={row['current_round']} " if pooled else ""
                    print(f"  ★福袋 [{label}{number}] {room['web_rid']} {room['nick'][:14]} "
                          f"boxes={len(boxes)} {detail}pct={row['pct']}", flush=pooled)
                    print("     原始: " + json.dumps(boxes, ensure_ascii=False)[:800 if pooled else 600], flush=pooled)
                    yield row
                time.sleep(0.3 if pooled else 0.4)
            if pooled:
                print(f"  [扫 {number}/{rounds}] 完，累计命中 {count}", flush=True)
            if number < rounds:
                time.sleep(interval)


def main() -> int:
    ap = argparse.ArgumentParser(description="福袋状态扫描器（luckybox/box/list）")
    ap.add_argument("--feed-capture", required=True,
                    help="CDP net 抓包 JSON（含 /webcast/feed/ 响应）")
    ap.add_argument("--config", default="data/livetest.config.json")
    ap.add_argument("--rounds", type=int, default=1, help="轮询轮数")
    ap.add_argument("--interval", type=float, default=20.0, help="轮间秒数")
    ap.add_argument("--out", default=None, help="输出 jsonl（默认 data/luckybox_scan_<date>.jsonl）")
    args = ap.parse_args()

    cfg = load_config(args.config)
    rooms = parse_feed_capture(args.feed_capture)
    if not rooms:
        print("抓包里没有解析出房间（确认是 cdp.mjs net 抓的 feed 响应）")
        return 1
    print(f"待扫房间 {len(rooms)} 个，轮数 {args.rounds}，间隔 {args.interval}s")

    out_path = scan_output(args.out, "luckybox_scan")
    hits = scan_hits(rooms, args.rounds, args.interval, cfg, out_path, query=query_luckybox, pooled=False)
    if not report_hits(hits, out_path):
        print("本轮未捕获到在发福袋的房间（福袋是脉冲式的，需多轮/挑对时段）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
