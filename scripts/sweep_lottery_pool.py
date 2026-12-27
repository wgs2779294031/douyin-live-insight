#!/usr/bin/env python
"""按内部房间号合并多轮推荐，再按人气排序逐房记录福袋状态。

输出 feed-pool_<ts>.json 和 sweep_lottery_<date>.jsonl。
--capture-on-hit 仅对第一个命中房间执行既有抓帧流程。
"""
from __future__ import annotations

import argparse
import json
import subprocess  # 保留调用方替换 subprocess.run 的入口
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))   # 便于 import scan_luckybox

from config import load_config  # noqa: E402
from scan_luckybox import by_popularity, parse_feed_capture, query_luckybox, report_hits, scan_hits  # noqa: E402
from browser_tools import capture_feed, capture_path, cdp_env, cdp_script, node_binary  # noqa: E402
from scripts.scan_feed import scan_output  # noqa: E402

_REPO = Path(__file__).resolve().parents[1]


def _node_bin() -> str:
    return node_binary()


def _cdp_env() -> Dict[str, str]:
    return dict(cdp_env(), MSYS_NO_PATHCONV="1")


def fetch_feed_once(tag: str, wait_ms: int = 12000) -> List[Dict[str, Any]]:
    """回首页 + 抓一次 feed，返回房间清单。失败返回空列表。"""
    out = capture_path(f"feed-pool-{tag}.json")
    env = _cdp_env()
    try:
        capture_feed(out, env, wait_ms, wait_ms / 1000 + 90, node=_node_bin, bridge=cdp_script)
    except Exception as e:
        print(f"  [攒池] feed 抓取异常: {e}", flush=True)
        return []
    try:
        return parse_feed_capture(str(out))
    except Exception as e:
        print(f"  [攒池] 解析异常: {e}", flush=True)
        return []


def build_pool(reloads: int) -> List[Dict[str, Any]]:
    """循环抓 feed，按 id_str 去重累加，返回大候选池（按人气降序）。"""
    pool: Dict[str, Dict[str, Any]] = {}
    for i in range(reloads):
        tag = time.strftime("%H%M%S") + f"-{i}"
        rooms = fetch_feed_once(tag)
        before = len(pool)
        for room in rooms:
            pool.setdefault(room["id_str"], room)
        new = len(pool) - before
        print(f"  [攒池 {i+1}/{reloads}] 本轮 {len(rooms)} 房，新增 {new}，池共 {len(pool)}", flush=True)
        if not rooms:
            print("    ⚠️ 本轮没抓到 feed（浏览器不在首页/未登录？）", flush=True)
    return sorted(pool.values(), key=by_popularity)


def sweep(rooms: List[Dict[str, Any]], passes: int, interval: float,
          cfg, out_path: Path) -> List[Dict[str, Any]]:
    """对池扫 luckybox。返回命中记录列表。"""
    return list(scan_hits(rooms, passes, interval, cfg, out_path, query=query_luckybox, pooled=True))


def main() -> int:
    ap = argparse.ArgumentParser(description="福袋大池扫描（攒池 + 全池扫 luckybox）")
    ap.add_argument("--config", default="data/livetest.config.json")
    ap.add_argument("--reloads", type=int, default=8, help="攒池时抓 feed 的次数（每次约 20 房）")
    ap.add_argument("--passes", type=int, default=1, help="对池扫描的轮数")
    ap.add_argument("--interval", type=float, default=30.0, help="轮间秒数")
    ap.add_argument("--capture-on-hit", action="store_true",
                    help="命中首房后抓 WSS 帧并解码找 WebcastLotteryEventNewMessage")
    ap.add_argument("--capture-ms", type=int, default=120000, help="抓帧时长（毫秒）")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    cfg = load_config(args.config)
    out_path = Path(scan_output(args.out, "sweep_lottery"))

    print(f"=== 阶段 1：攒池（{args.reloads} 次 feed 抓取）===", flush=True)
    rooms = build_pool(args.reloads)
    if not rooms:
        print("池为空 —— 浏览器可能不在首页或未登录。")
        return 1
    print(f"池共 {len(rooms)} 房（去重后）", flush=True)
    pool_dump = _REPO / "data" / f"feed-pool_{time.strftime('%H%M%S')}.json"
    pool_dump.write_text(json.dumps(rooms, ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"\n=== 阶段 2：扫池（{args.passes} 轮）===", flush=True)
    hits = sweep(rooms, args.passes, args.interval, cfg, out_path)

    if not report_hits(hits, out_path, f"命中 {len(hits)} 条。命中房："):
        print(f"未命中在发福袋的房间（池 {len(rooms)} 房 × {args.passes} 轮）。"
              f"福袋脉冲式，可加大 --reloads / --passes 或换时段。")
        return 0

    if args.capture_on_hit:
        first = hits[0]
        print(f"\n=== 阶段 3：对首个命中房 {first['web_rid']} 抓 WSS 帧 ===", flush=True)
        try:
            from hunt_lottery_ws import capture_frames  # 复用
            tag = time.strftime("%H%M%S") + "_" + first["web_rid"]
            stats = capture_frames(first["web_rid"], args.capture_ms, tag)
            print("抓帧/解码结论：", json.dumps(stats, ensure_ascii=False)[:800], flush=True)
        except Exception as e:
            print(f"抓帧失败: {e}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
