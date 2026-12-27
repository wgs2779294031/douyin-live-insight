# -*- coding: utf-8 -*-
"""从主播转写提取称呼、口癖、话题词和原话样本，供写卡和离线核对。

人设注入最多 300 字，口头禅只保留前三条。跨主播特异性帮助辨别通用话术。

用法：
    python scripts/profile_digest.py                  # 全部主播
    python scripts/profile_digest.py --tag 框框看升学
    python scripts/profile_digest.py --out data/profile_digest.md

输出：每个主播一节，含时长/句数、称呼语、口癖候选（n-gram）、高频话题词、
均匀采样原话。零 API 成本。
"""
from __future__ import annotations

import argparse
import collections
import glob
import json
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from report_utils import iter_jsonl, read_json

# 称呼语候选：这些词原样出现在句子里才算「他真的这么叫观众」
ADDRESS = ["同学们", "同学", "家长朋友们", "家长", "各位家长", "各位", "大家",
           "朋友们", "宝子", "宝宝", "家人们", "兄弟", "姐妹们", "老铁",
           "学弟学妹", "学弟学妹们", "孩子们", "小伙子", "姑娘"]

# 口癖候选：主持人常用的过渡/确认/强调小词
TICS = ["对吧", "是不是", "对不对", "你知道", "你知道吗", "我跟你说", "说实话",
        "说句实话", "说白了", "记住了", "记好了", "注意", "重点来了", "划重点",
        "一定要", "千万别", "不要", "就是说", "然后", "其实", "问题是",
        "第一个", "第二个", "第三个", "最后", "举个例子", "比如说", "你看",
        "你想想", "想清楚", "我再说一遍", "听懂了吗", "有没有", "能不能",
        "好不好", "行不行", "是不是这个道理", "对吧同学们"]

# 话题词（教育/就业赛道）
TOPICS = ["考研", "考公", "考编", "就业", "实习", "校招", "秋招", "春招", "简历",
          "面试", "笔试", "调剂", "复试", "初试", "分数线", "国家线", "专业",
          "学校", "院校", "985", "211", "双一流", "本科", "专科", "研究生", "博士",
          "保研", "留学", "志愿", "填报", "选专业", "跨考", "二战", "上岸",
          "编制", "事业单位", "国企", "央企", "私企", "大厂", "银行", "教师编",
          "薪资", "待遇", "年薪", "五险一金", "户口", "落户", "签三方",
          "家长", "孩子", "规划", "赛道", "信息差", "避坑", "踩坑", "干货"]

STOP_HEAD = set("的了是我你他她它们这那就都也很还又不是在有和跟把被让给对说个一下么呢啊吧嘛")


def _sentence_split(text: str):
    return [s.strip() for s in re.split(r"[。！？!?；;\n]+", text) if s.strip()]


def _records(path):
    yield from iter_jsonl(path, errors="replace", skip_errors=Exception)


def _speech_rows(paths):
    rows = ((path, row) for path in paths for row in _records(path)
            if len(str(row.get("text") or "").strip()) >= 2)
    return sorted(rows, key=lambda pair: float(pair[1].get("ts") or 0))


def _load_speech(paths):
    return [row for _, row in _speech_rows(paths)]


def _days(rows):
    return sorted({str(r["time"])[:10] for r in rows if r.get("time")})


def _tagged_files(prefix):
    for path in glob.glob(str(DATA / (prefix + "*.jsonl"))):
        yield os.path.basename(path)[len(prefix):-len("_YYYY-MM-DD.jsonl")], path


def _room_ids():
    """tag -> 该 tag 在弹幕里出现最多的平台 room_id（人设文件名要用它）。"""
    out = {}
    for tag, p in _tagged_files("danmu_douyin_"):
        try:
            ids = (str(r.get("room_id") or "").strip() for r in _records(p))
            counts = collections.Counter(rid for rid in ids if len(rid) > 8 and rid.isdigit())
        except OSError:
            continue
        if counts:
            out.setdefault(tag, max(counts, key=counts.get))
    return out


def _tag_texts() -> dict:
    """tag -> 全部原话拼成的一段文本（算跨主播特异性用）。"""
    return {tag: _joined(rows) for tag, paths in _speech_by_tag().items()
            if (rows := _load_speech(sorted(paths)))}


def _joined(rows):
    return "\n".join(str(r.get("text") or "") for r in rows)


def _rates(text, counts=None):
    scale = max(1, len(text))
    count = text.count if counts is None else counts.__getitem__
    return {word: count(word) * 10000.0 / scale for word in set(TICS) | set(ADDRESS)}


def specificity_table(texts: dict, min_chars: int = 2000) -> dict:
    """特异性为本主播每万字频率除以其他主播的上中位频率，分母为零时保留原频率。"""
    return _specificity({t: _rates(text) for t, text in texts.items() if len(text) >= min_chars})


def _specificity(rates):
    if len(rates) < 3:
        return {}
    table = {}
    middle = (len(rates) - 1) // 2
    for w in next(iter(rates.values())):
        # 删除当前主播后取其余主播的上中位数，每个词只需排序一次。
        ordered = sorted(values[w] for values in rates.values())
        per_tag = table[w] = {}
        for tag, values in rates.items():
            rate = values[w]
            base = ordered[middle + 1] if rate <= ordered[middle] else ordered[middle]
            per_tag[tag] = rate / base if base > 0 else rate
    return table


_Fingerprint = collections.namedtuple("_Fingerprint", "header frequencies head tail picks")


def _fingerprint(tag, rows, room_id, extra_words=(), *, joined=None):
    """换行就是分句符。指纹与跨主播特异性共用原文，保留空白在频率分母中的权重。"""
    if joined is None:
        joined = _joined(rows)
    sentences = [s for s in _sentence_split(joined) if 3 <= len(s) <= 60]
    frequencies = {w: joined.count(w) for w in set(ADDRESS + TICS + TOPICS)}
    # 内置词均无空白，扩展词仍按原先的逐行去空白口径匹配。
    for word in set(extra_words).difference(frequencies):
        frequencies[word] = sum(str(r.get("text") or "").strip().count(word) for r in rows)
    # 句首 2~4 字口头短语（他开口的方式）
    head = collections.Counter(s[:4] for s in sentences if s[0] not in STOP_HEAD)
    # 句尾 3 字（他的收尾习惯）
    tail = collections.Counter(s[-3:] for s in sentences if len(s) >= 6)

    # 按固定步长从首句开始采样。
    N = 18
    picks = sentences[::max(1, len(sentences) // N)][:N]
    lines = [
        "### %s" % tag, "",
        "- room_id（人设文件名）：`%s`" % (room_id or "（未在弹幕里找到）"),
        "- 素材：%d 段 / 约 %.0f 分钟 / 日期 %s" % (len(rows), _minutes(rows), ", ".join(_days(rows))),
        "- 句数：%d（3~60 字）" % len(sentences), "",
    ]

    return _Fingerprint(lines, frequencies, head, tail, picks)


def digest(tag: str, rows, room_id: str, spec: dict = None) -> str:
    return _render_digest(tag, _fingerprint(tag, rows, room_id, spec or {}), spec)


def _render_digest(tag, summary, spec):
    header, frequencies, head, tail, picks = summary
    lines = list(header)

    def counts(words):
        return collections.Counter({w: frequencies[w] for w in words if frequencies[w]})

    def section(title, counter, limit, empty="（无）"):
        text = "、".join("%s×%d" % pair for pair in counter.most_common(limit))
        lines.extend([title, "  " + (text or empty), ""])

    section("**他怎么叫观众**（次数）：", counts(ADDRESS), 8)
    section("**口癖/过渡词**（次数）：", counts(TICS), 14)
    if spec:
        cand = [(w, scores[tag], frequencies[w]) for w, scores in spec.items()
                if scores.get(tag, 0.0) >= 1.5 and frequencies[w] >= 3]
        cand.sort(key=lambda x: -x[1])
        lines.append("**候选口癖（特异性 = 本主播每万字频率 ÷ 其他主播中位频率；"
                     "≥2 才算他特有的，≈1 是全行业通用词，别写进人设卡）**：")
        lines.append("  " + ("、".join("%s×%d（×%.1f）" % (w, n, s)
                                       for w, s, n in cand[:12]) or "（无）"))
        lines.append("")
    section("**高频话题词**：", counts(TOPICS), 16)
    section("**句首习惯**（开口头 2~4 字）：", head, 10, empty="")
    section("**句尾习惯**（末 3 字）：", tail, 8, empty="")
    lines.append("**原话采样**（按时段均匀取）：")
    lines.extend("  - %s" % s for s in picks)
    lines.append("")
    return "\n".join(lines)


def _speech_by_tag() -> dict:
    """tag -> [speech_*.jsonl]，文件名约定 `speech_<tag>_<YYYY-MM-DD>.jsonl`。"""
    files = collections.defaultdict(list)
    for tag, p in _tagged_files("speech_"):
        files[tag].append(p)
    return files


def _count_word(rows, word: str) -> int:
    return sum(str(r.get("text") or "").count(word) for r in rows)


def _minutes(rows) -> float:
    return sum(float(r.get("dur") or 0) for r in rows) / 60.0


# 素材量阈值（分钟）—— 写一张卡要的是「他说了多少话」，不是「等了多少天」
READY_THIN_MIN = 15.0     # 以下只能写薄卡：称呼 + 1~2 个高频口癖
READY_OK_MIN = 60.0       # 够写一张能用的卡
READY_SOLID_MIN = 180.0   # 多场覆盖，够写稳的卡


def _material_hint(minutes: float) -> str:
    for threshold, hint in ((READY_SOLID_MIN, "素材够，可写稳卡"),
                            (READY_OK_MIN, "可写卡"),
                            (READY_THIN_MIN, "只能写薄卡（再攒一些更好）")):
        if minutes >= threshold:
            return hint
    return "素材太少，先别写"


def _roster_tags(roster_path=None) -> list:
    """名册里的 tag（读不到就返回空，不影响体检）。"""
    p = Path(roster_path) if roster_path else ROOT / "anchors.json"
    try:
        data = read_json(p, {})
        return [str(a["tag"]) for a in data.get("anchors", [])
                if isinstance(a, dict) and a.get("tag")]
    except Exception:  # noqa: BLE001
        return []


def _card_block(tag: str, card_path, files, min_new_minutes: float = 10.0):
    """一张卡的体检段。返回 (lines, stale)；stale=True 表示该重写。"""
    out = ["### %s" % tag]
    try:
        card = json.loads(card_path.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        out.append("- **读不出来**：%s" % e)
        return out, False
    cps = [c for c in (card.get("catchphrases") or []) if c]
    fan = card.get("fan_call") or ""
    all_paths = sorted(files.get(tag, []))
    card_mtime = card_path.stat().st_mtime
    new_paths = {p for p in all_paths if os.path.getmtime(p) > card_mtime}
    speech = _speech_rows(all_paths)
    all_rows = [row for _, row in speech]
    new_rows = [row for path, row in speech if path in new_paths]
    if not all_rows:
        out.append("- 没有转写素材（卡里的内容无法核对）")
        return out, False

    def evidence(rows, empty):
        if not rows:
            return "（无新素材）", 0, 0
        counts = [(c, _count_word(rows, c)) for c in cps]
        summary = "、".join("%s×%d" % pair for pair in counts) or empty
        return summary, _count_word(rows, fan), sum(n for _, n in counts)

    days = _days(all_rows)
    cp_all, all_calls, _ = evidence(all_rows, "（卡里没写）")
    cp_new, new_calls, new_hits = evidence(new_rows, "（无）")
    new_min = _minutes(new_rows)
    out.append("- 卡：`%s`（改于 %s）" % (card_path.name,
                 time.strftime("%m-%d %H:%M", time.localtime(card_mtime))))
    out.append("- 素材：%d 段 / %.0f 分钟 / %d 天" % (len(all_rows), _minutes(all_rows), len(days)))
    out.append("- 口头禅（全部素材）：%s；称呼「%s」×%d" % (cp_all, fan, all_calls))
    out.append("- **卡后新素材**：%d 段 / %.0f 分钟；口头禅 %s；称呼×%d" % (
        len(new_rows), new_min, cp_new, new_calls))
    if not new_rows or new_min < min_new_minutes:
        out.append("- 判定：**无法验证**（卡后素材不足 %.0f 分钟，继续攒）" % min_new_minutes)
        return out, False
    rate = (new_hits + new_calls) / new_min
    stale = rate < 0.3
    verdict = "- 判定：**⚠️ 该重写**（%.2f 次/分钟，主播可能换了讲法）" if stale else "- 判定：正常（%.2f 次/分钟）"
    out.append(verdict % rate)
    return out, stale


def _append_cards(out, paths, files, min_new_minutes):
    stale = []
    for path in paths:
        if path.stem != "default":
            lines, outdated = _card_block(path.stem, path, files, min_new_minutes)
            out.extend(lines)
            out.append("")
            if outdated:
                stale.append(path.stem)
    return stale


def check_cards(cards_dir, min_new_minutes: float = 10.0) -> "tuple[str, bool]":
    """只看写卡后的转写。素材充足而口头禅与称呼合计不足每分钟 0.3 次时提示重写。"""
    files = _speech_by_tag()
    out = ["# 人设卡保鲜检查", "",
           "> 卡写完之后的转写才算「新素材」。卡里的口头禅/称呼在新素材里不再出现，"
           "说明卡过时了（主播换了讲法）。", ""]
    stale = _append_cards(out, sorted(Path(cards_dir).glob("*.json")), files, min_new_minutes)
    return "\n".join(out), bool(stale)


def status_report(cards_dir, roster_path=None, min_new_minutes: float = 10.0):
    """返回写卡准备情况、已有卡体检结果和需要重写的标签。"""
    files = _speech_by_tag()
    cards = {p.stem: p for p in Path(cards_dir).glob("*.json") if p.stem != "default"}
    roster = _roster_tags(roster_path)

    out = ["# 人设卡状态", "",
           "> 写卡看的是**他说了多少分钟**，不是等了几天："
           "≥%.0f 分钟能写薄卡，≥%.0f 分钟够用，≥%.0f 分钟算稳。" % (
               READY_THIN_MIN, READY_OK_MIN, READY_SOLID_MIN), ""]

    out.append("## 还没建卡")
    missing = sorted((set(files) | set(roster)) - set(cards))
    ready = []
    if not missing:
        out.append("- （无）")
    for tag in missing:
        rows = _load_speech(sorted(files.get(tag, [])))
        if not rows:
            out.append("- **%s**：没有转写素材（开播后自动攒；名册里 record=false 的永远没有）" % tag)
            continue
        days = len(_days(rows))
        mins = _minutes(rows)
        if mins >= READY_THIN_MIN:
            ready.append(tag)
        out.append("- **%s**：%d 段 / %.0f 分钟 / %d 天 → **%s**" % (
            tag, len(rows), mins, days, _material_hint(mins)))
    out.extend(["", "## 已有卡"])
    stale = _append_cards(out, (cards[tag] for tag in sorted(cards)), files, min_new_minutes)

    out.extend(["## 结论", "- ⚠️ 该重写：%s" % "、".join(stale) if stale else "- 没有卡被判过时"])
    if ready:
        out.append("- 可以开写：%s" % "、".join(ready))
    return "\n".join(out), stale


def main() -> int:
    ap = argparse.ArgumentParser(description="主播原话 → 语言指纹（写人设卡用）")
    ap.add_argument("--tag", help="只跑一个主播")
    ap.add_argument("--out", default=str(DATA / "profile_digest.md"))
    ap.add_argument("--check", action="store_true",
                    help="不生成指纹，改查现有 人设卡 是否过时（卡后新素材里口头禅还在不在）")
    ap.add_argument("--status", action="store_true",
                    help="一张表：谁该写卡（按素材分钟数）、谁的卡该重写、谁还没素材")
    ap.add_argument("--roster", default=str(ROOT / "anchors.json"),
                    help="名册路径（--status 用它找「名册里有但没卡」的主播）")
    ap.add_argument("--cards", default=str(ROOT / "anchor_profiles"),
                    help="人设卡目录（默认 anchor_profiles/）")
    args = ap.parse_args()

    if args.status or args.check:
        text, stale = status_report(args.cards, args.roster) if args.status else check_cards(args.cards)
        print(text)
        return 1 if stale else 0

    files = _speech_by_tag()
    rids = _room_ids()
    tags = sorted(files) if not args.tag else [args.tag]
    # --tag 也需要全体主播的频率作分母。每次只载入一个主播，避免重复读取。
    rates, summaries = {}, {}
    for tag, paths in files.items():
        rows = _load_speech(sorted(paths))
        if not rows:
            continue
        text = _joined(rows)
        summary = None
        if not args.tag or tag == args.tag:
            summary = summaries[tag] = _fingerprint(tag, rows, rids.get(tag, ""), joined=text)
        if len(text) >= 2000:
            rates[tag] = _rates(text, summary.frequencies if summary else None)
    spec = _specificity(rates)
    if not spec:
        print("⚠️ 样本主播不足 3 个（或文本太短），本次不输出特异性", file=sys.stderr)
    chunks = []
    for tag in tags:
        if tag not in summaries:
            reason = "转写为空" if tag in files else "没有转写"
            print(f"{reason}：{tag}", file=sys.stderr)
            continue
        chunks.append(_render_digest(tag, summaries[tag], spec))

    text = "# 主播语言指纹（供写人设卡）\n\n" + "\n".join(chunks)
    Path(args.out).write_text(text, encoding="utf-8")
    print("已写出 %s（%d 个主播 / %d 字符）" % (args.out, len(chunks), len(text)))
    for tag in tags:
        if tag in rids:
            print("  %-24s room_id=%s" % (tag, rids[tag]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
