# -*- coding: utf-8 -*-
"""
长期观众画像汇总脚本
扫描 data/ 下全部历史 JSONL（弹幕/画像/冷场台词/LLM指标），生成多 Sheet Excel：
  1. 场次总览    - 按天 x 平台聚合：弹幕量 / 画像量 / 台词量 / 调用量 / token / 费用估算
  2. 长期观众画像 - 跨天按 user 聚合：累计发言 / 活跃天数 / 高频词 / 首末活跃
  3. 画像时间线  - portrait 全量明细
  4. 情感趋势    - 按天 x 房间聚合 sentiment 均值
  5. 冷场台词    - coldline 全量明细
  6. LLM 调用    - metrics 全量明细

用法: python summarize.py [--out 输出xlsx路径]
说明: 每次采集结束后重跑一次即可自动累积更新。
"""
import os
import re
import argparse
import collections

import pandas as pd
import report_utils

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
DEFAULT_OUT = os.path.join(DATA, "观众画像汇总.xlsx")

# 价格口径（doubao-seed-2.1-turbo，元/百万tokens，仅估算）
PRICE_IN = 3.0
PRICE_OUT = 15.0

STOPWORDS = set("的了是在我有你就他她它们和也不都一个这那好吗吧啊哦嗯呀呢么什么怎么为什么这样那样现在今天明天大家我们你们他们真的觉得感觉可以知道看看看到喜欢主播直播间家人朋友有没有来了来了已经还是就是不是没有自己这个那个什么然后因为所以如果虽然但是其实应该可能大概觉得感觉一直真的非常特别多少分".strip())


def mask_uid(uid: str) -> str:
    """用户 ID 脱敏：取 sha256 前 12 位（稳定不可逆，跨天一致）。

    聚合层仍用原始 uid 在内存中完成，仅输出层调用本函数。
    """
    return report_utils.mask_uid(uid)


def load_jsonl(path):
    return report_utils.load_jsonl(path, skip_errors=Exception)


def ts2str(ts):
    return report_utils.format_timestamp(ts, "%Y-%m-%d %H:%M:%S", "")


def ts2date(ts):
    return report_utils.format_timestamp(ts, "%Y-%m-%d", "")


_WORD = re.compile(r"[\u4e00-\u9fa5]{2,}|[A-Za-z0-9]{2,}")


def _words(text):
    return (w for w in _WORD.findall(text or "") if w.lower() not in STOPWORDS)


def _top(counter, n):
    return "/".join(w for w, _ in counter.most_common(n))


def top_words(texts, n=5):
    """轻量高频词：中文连续段 + 英文数字token，去停用词"""
    return _top(collections.Counter(w for text in texts for w in _words(text)), n)


def _sessions():
    """一次读完弹幕，每个文件一行总览，跨天只保留观众计数和词频。"""
    sessions = []
    user_map = collections.defaultdict(lambda: {
        "发言": 0, "事件": 0, "days": set(), "first": None, "last": None,
        "uname": "", "words": collections.Counter(),
    })
    for fp in sorted(glob_("danmu_*.jsonl")):
        name = os.path.basename(fp)
        day = re.search(r"\d{4}-\d{2}-\d{2}", name)
        plat = "抖音" if "douyin" in name else ("B站" if "web" in name else "其他")
        events = messages = 0
        for r in report_utils.iter_jsonl(fp, skip_errors=Exception):
            events += 1
            spoken = r.get("type") == "danmaku"
            messages += spoken
            uid = r.get("user_id") or r.get("user_hash")
            if not uid:
                continue
            u = user_map[uid]
            u["事件"] += 1
            if spoken:
                u["发言"] += 1
                u["words"].update(_words(r.get("text")))
            u["uname"] = r.get("uname") or u["uname"]
            ts = r.get("ts")
            if d := ts2date(ts):
                u["days"].add(d)
            if ts:
                u["first"] = min(u["first"] or ts, ts)
                u["last"] = max(u["last"] or ts, ts)
        sessions.append((day.group(0) if day else name, plat, name, events, messages))
    return sessions, user_map


# ---------- 1. 场次总览 ----------
def _overview(sessions, daily):
    for session in sessions:
        counts = daily[session[0]]
        prompt, completion = counts["prompt_tokens"], counts["completion_tokens"]
        cost = None if counts["unknown"] else round(prompt * PRICE_IN / 1e6 + completion * PRICE_OUT / 1e6, 3)
        yield (*session, counts["portrait"], counts["coldline"], counts["llm_metrics"],
               prompt, completion, prompt + completion, cost)


# ---------- 2. 长期观众画像 ----------
def _audience(user_map):
    for uid, u in user_map.items():
        first, last = u["first"], u["last"]
        span = 1
        if first and last and last > first:
            span += int((last - first) / 86400)
        masked = mask_uid(uid)
        # 昵称可能包含自身 uid（如抖音默认"手机用户{uid}"），输出层一并脱敏
        yield (masked, u["uname"].replace(str(uid), masked), u["发言"], u["事件"],
               len(u["days"]), ts2str(first), ts2str(last), round(u["发言"] / span, 1),
               _top(u["words"], 5))


def _details(prefix, daily):
    """明细和总览共用一次读取。保留原来的文件名日期匹配，不按记录时间重分组。"""
    for path in sorted(glob_(prefix + "_*.jsonl")):
        counts = collections.Counter()
        for row in report_utils.iter_jsonl(path, skip_errors=Exception):
            counts[prefix] += 1
            yield row, counts
        name = os.path.basename(path)
        for day, totals in daily.items():
            if day in name:
                totals.update(counts)


# ---------- 3. 画像时间线 ----------
def _timeline(daily):
    for r, _ in _details("portrait", daily):
        p = r.get("portrait", r)
        sentiment = p.get("sentiment") or {}
        yield (ts2str(r.get("ts")), r.get("room_id", ""), "/".join(p.get("interest_topics", [])),
               (p.get("consumption_intent") or {}).get("level", ""),
               sentiment.get("positive", 0), sentiment.get("neutral", 0), sentiment.get("negative", 0),
               len(p.get("suggestions", [])), len((p.get("activity_layers") or {}).get("high", [])))


# ---------- 4. 情感趋势 ----------
def _trend(timeline):
    totals = collections.defaultdict(lambda: [0, 0.0, 0.0, 0.0])
    for when, room, _, _, pos, neu, neg, _, _ in timeline.itertuples(index=False, name=None):
        group = totals[when[:10], room or "未知"]
        for i, value in enumerate((1, pos, neu, neg)):
            group[i] += value
    for key, (n, *sums) in sorted(totals.items()):
        yield (*key, n, *(round(value / n, 3) for value in sums))


# ---------- 5. 冷场台词 ----------
def _coldlines(daily):
    for r, _ in _details("coldline", daily):
        lines = r.get("lines", [])
        yield (ts2str(r.get("ts")), r.get("event", ""), r.get("room_id", ""),
               len(lines), "\n".join(lines))


# ---------- 6. LLM 调用 ----------
def _calls(daily):
    for r, counts in _details("llm_metrics", daily):
        # 失败或部分返回时仍累计已知 token，不能把缺失用量当成免费。
        incomplete = r.get("usage_coverage") in ("unknown", "partial")
        for field in ("prompt_tokens", "completion_tokens"):
            value = r.get(field)
            if value is not None:
                counts[field] += value
            incomplete |= value is None or r.get(field + "_known") is False
        counts["unknown"] += incomplete
        yield (ts2str(r.get("ts")), r.get("provider", ""), r.get("model", ""),
               r.get("latency_ms", 0), r.get("success", False), r.get("prompt_tokens"),
               r.get("completion_tokens"), r.get("probe", False), r.get("error_type", ""))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=DEFAULT_OUT)
    args = ap.parse_args()

    sessions, users = _sessions()
    audience = pd.DataFrame(_audience(users), columns=[
        "用户ID(脱敏)", "最新昵称", "累计发言", "累计事件", "活跃天数",
        "首次出现", "最后出现", "日均发言", "高频词Top5"
    ]).sort_values("累计发言", ascending=False)
    del users  # 其余明细不需要保留每位观众的词频和活跃日期。

    daily = {row[0]: collections.Counter() for row in sessions}
    timeline = pd.DataFrame(_timeline(daily), columns=[
        "时间", "房间ID", "兴趣话题", "消费意向", "情感-积极", "情感-中性", "情感-消极", "建议条数", "高活跃层人数"
    ]).sort_values("时间")
    cold = pd.DataFrame(_coldlines(daily), columns=[
        "时间", "事件", "房间ID", "台词条数", "台词内容"
    ]).sort_values("时间")
    calls = pd.DataFrame(_calls(daily), columns=[
        "时间", "provider", "model", "延迟ms", "成功", "prompt_tokens", "completion_tokens", "probe探测", "错误"
    ]).sort_values("时间")
    sheets = {
        "场次总览": pd.DataFrame(_overview(sessions, daily), columns=[
            "日期", "平台", "文件", "弹幕事件", "发言(danmaku)", "画像数", "冷场台词批次数",
            "LLM调用数", "prompt_tokens", "completion_tokens", "总tokens", "费用估算(元)"
        ]),
        "长期观众画像": audience,
        "画像时间线": timeline,
        "情感趋势": pd.DataFrame(_trend(timeline), columns=[
            "日期", "房间ID", "画像数", "积极均值", "中性均值", "消极均值"
        ]),
        "冷场台词": cold,
        "LLM调用": calls,
    }
    # 长数字ID以文本写入，避免Excel科学计数法
    for _df in sheets.values():
        for _col in _df.columns:
            if "ID" in _col or "房间" in _col:
                _df[_col] = _df[_col].fillna("未知").astype(str).str.replace(r"\.0$", "", regex=True)

    with pd.ExcelWriter(args.out, engine="openpyxl") as w:
        for name, df in sheets.items():
            df.to_excel(w, sheet_name=name, index=False)
            ws = w.sheets[name]
            for col in "ABCDEFGHIJKLMN":
                ws.column_dimensions[col].width = 16
            ws.freeze_panes = "A2"

    print("已生成:", args.out)
    print("场次总览 %d 行 | 长期观众画像 %d 人 | 画像时间线 %d 条 | 情感趋势 %d 行 | 冷场台词 %d 条 | LLM调用 %d 条"
          % tuple(len(df) for df in sheets.values()))


def glob_(pat):
    import glob
    return glob.glob(os.path.join(DATA, pat))


if __name__ == "__main__":
    main()
