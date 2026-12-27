"""用项目自己的聚合代码，从真实弹幕生成「飞书建表字段」与「指标行」两份 JSON。

为什么不用手写字段清单
------------------------------------------------
列清单手抄必错（本项目实测：手写「33 列」，真实只有 31 列）。
所以这里**从 `build_row({})` 推导列名与类型**，与落盘契约永远同步。

输出
------------------------------------------------
argv[1] = 字段数组 JSON（喂给 `lark-cli base +base-create --fields`）
argv[2] = 批量建记录 JSON（喂给 `lark-cli base +record-batch-create --json`）
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, ".")

from analyzer import load_analyzer_config  # noqa: E402
from scripts.check_feishu_rows import dry_run_sink, replay_rows  # noqa: E402
from feishu_sink import build_row, field_type_code, row_to_fields  # noqa: E402

DATA = "data/danmu_douyin_2026-09-17.jsonl"
LIMIT = 6          # 只取前若干行，够验证契约即可


def field_type(value) -> str:
    return {1: "text", 2: "number", 7: "checkbox"}[field_type_code(value)]


def _write(path, data):
    Path(path).write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def main(out_fields: str, out_records: str) -> int:
    # ---- 1. 列清单：由代码推导，不手抄
    sample = row_to_fields(build_row({}, room_id="x", platform="douyin"))
    fields = [{"name": k, "type": field_type(v)} for k, v in sample.items()]
    _write(out_fields, fields)
    n_text = sum(1 for f in fields if f["type"] == "text")
    n_num = sum(1 for f in fields if f["type"] == "number")
    print(f"[字段] 推出 {len(fields)} 列（文本 {n_text} / 数字 {n_num}）-> {out_fields}")

    # ---- 2. 真实指标行：回放真弹幕，按 60 秒窗口产行（= 真跑采集时的口径）
    cfg = load_analyzer_config("config.json")
    sink = dry_run_sink(cfg, "73210123456", "data/_probe")
    # 快照按墙上时钟推送，每 1800 条歇 1.2 秒，让一秒窗口有机会触发。
    rows, _ = replay_rows(DATA, cfg, sink, limit=LIMIT, name="probe", maxsize=20000,
                          interval=1, timeout=120, chunk=1800, pause=1.2)
    sink.close()

    recs = [row_to_fields(r) for r in rows]
    # 契约自检：每条记录的字段集合必须与列清单完全一致（少一列飞书就整条报错）
    want = {f["name"] for f in fields}
    for i, r in enumerate(recs):
        assert set(r) == want, f"第 {i} 行字段集与列清单不一致：{set(r) ^ want}"

    _write(out_records, {"create_records": recs})
    print(f"[记录] 真实弹幕回放产出 {len(recs)} 条指标行，"
          f"字段集 100% 对齐 {len(want)} 列 -> {out_records}")
    for r in recs[:3]:
        print(f"       ts={r['ts']} danmaku_cum={r['danmaku_cum']} "
              f"danmaku_delta={r['danmaku_delta']} is_cold={r['is_cold']} "
              f"active_top_cap={r['active_top_cap']}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2]))
