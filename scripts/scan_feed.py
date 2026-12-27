#!/usr/bin/env python
"""从直播推荐流筛选福袋、连麦线索，每轮每房一行写入 feed_scan_<date>.jsonl。

直连返回值可能缺少 web_rid，按内部房间号识别。推荐池有限，零值不代表全站状态。
例如 python scripts/scan_feed.py --rounds 10 --interval 30 --only-hits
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

FEED_URL = "https://live.douyin.com/webcast/feed/"
_BASE = {
    "aid": "6383", "app_name": "douyin_web", "live_id": "1", "device_platform": "web",
    "language": "zh-CN", "cookie_enabled": "true", "screen_width": "1536",
    "screen_height": "864", "browser_language": "zh-CN", "browser_platform": "Win32",
    "browser_name": "Chrome", "browser_version": "153.0.0.0", "os_name": "Windows",
    "os_version": "10", "platform": "PC", "channel_id": "0", "count": "20",
    "web_rid": "", "is_draw": "0", "version_code": "170400", "pc_client_type": "1",
}


def fetch_feed(user_agent: str, cookie: str, timeout: int = 12) -> List[Dict[str, Any]]:
    """返回直播推荐流，保留拿不到网页房间号的条目。"""
    r = requests.get(FEED_URL, params=_BASE,
                     headers={"User-Agent": user_agent, "cookie": cookie},
                     timeout=timeout)
    r.raise_for_status()
    return list(iter_rooms(r.json(), captured=False))


def iter_rooms(payload, *, captured):
    """浏览器记录需要网页房间号。两种输入保留各自的字段名和顺序。"""
    data = payload.get("data")
    items = data if isinstance(data, list) else (data or {}).get("data")
    for item in items or ():
        room = item.get("data") or item
        owner = room.get("owner") or {}
        if not room.get("id_str") or (captured and not owner.get("web_rid")):
            continue
        row = {"web_rid": str(owner.get("web_rid") or ""),
               "id_str" if captured else "room_id": str(room["id_str"]),
               "nick": owner.get("nickname") or "", "title": room.get("title") or "",
               "user_count": room.get("user_count") or 0}
        if not captured:
            row.update(lottery_finish_time=room.get("lottery_finish_time") or 0,
                       luckymoney_num=room.get("luckymoney_num") or 0)
        row.update(with_linkmic=bool(room.get("with_linkmic")), linkmic_display_type=room.get("linkmic_display_type") or 0)
        if captured:
            row.update(linker_play_modes=(room.get("linker_detail") or {}).get("linker_play_modes") or [],
                       linker_map=room.get("linker_map") or {})
        else:
            row.update(linkmic_layout=room.get("linkmic_layout") or 0, linker_detail=room.get("linker_detail") or None,
                       room_tag=room.get("room_tag") or None, content_tag=room.get("content_tag") or "")
        yield row


def scan_output(out, prefix, extension="jsonl"):
    return out or f"data/{prefix}_{time.strftime('%Y-%m-%d')}.{extension}"


def judge(room: Dict[str, Any], now: int) -> str:
    marks = []
    lft = room["lottery_finish_time"]
    if lft and lft > now:
        marks.append(f"★福袋进行中(剩{(lft - now) // 60}分,红包{room['luckymoney_num']})")
    if room["with_linkmic"]:
        marks.append("★连麦/PK中")
    return " ".join(marks)


def main() -> int:
    ap = argparse.ArgumentParser(description="feed 轮询筛选（福袋 / 连麦房间）")
    ap.add_argument("--config", default="data/livetest.config.json")
    ap.add_argument("--rounds", type=int, default=1)
    ap.add_argument("--interval", type=float, default=30.0)
    ap.add_argument("--only-hits", action="store_true", help="控制台只打命中行")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    cfg = load_config(args.config)
    out_path = scan_output(args.out, "feed_scan")
    hits: List[Dict[str, Any]] = []

    with open(out_path, "a", encoding="utf-8") as f:
        for rnd in range(args.rounds):
            try:
                rooms = fetch_feed(cfg.user_agent, cfg.cookie or "")
            except Exception as e:
                print(f"[轮{rnd+1}] feed 请求失败: {e}")
                time.sleep(args.interval)
                continue
            now = int(time.time())
            print(f"\n===== 轮 {rnd+1}：{time.strftime('%H:%M:%S')} 在播 {len(rooms)} 房 =====")
            for rm in sorted(rooms, key=lambda r: -r["user_count"]):
                mark = judge(rm, now)
                rec = dict(rm, ts=now, round=rnd + 1, hit=bool(mark))
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                if mark:
                    hits.append(rec)
                if mark or not args.only_hits:
                    print(f"  {rm['user_count']:>6} {rm['web_rid']:>13} "
                          f"{rm['nick'][:14]:<16} {mark} | {rm['title'][:26]}")
            f.flush()
            if rnd + 1 < args.rounds:
                time.sleep(args.interval)

    print(f"\n已写 {out_path}")
    if hits:
        print(f"命中 {len(hits)} 条：")
        for rm in hits:
            print(f"  · {rm['web_rid']} {rm['nick'][:16]} "
                  f"lft={rm['lottery_finish_time']} linkmic={rm['with_linkmic']}")
    else:
        print("本轮未命中（福袋/PK 都是脉冲式的，需多轮或更长窗口）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
