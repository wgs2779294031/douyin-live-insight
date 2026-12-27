# -*- coding: utf-8 -*-
r"""竞品监控日报。从已落盘的场次、事件、元数据和画像生成就业辅导场景日报。

场次缺失时复用 session_report 现算。明确区分缺失数据与零值，关闭 PK/团战。
启用模型后每场只请求一次聚合总结，用量和单价以发送时记录为准。

输出（默认 <dir>/reports_<date>/）
    竞品监控日报_<date>.md          单文件总览（= 横向对比表 + 各主播分场）
    <tag>_分场_<date>.md            每主播一份独立分场
    report_index_<date>.json        机器可读摘要（供转飞书表格 / 次日涨跌对比）

用法：
    python daily_report.py --date 2026-09-30
    python daily_report.py --date 2026-09-30 --tag 教育-辰哥英语 --tag 高流量-锋哥说
    python daily_report.py --date 2026-09-30 --llm        # 启用 LLM 自动结论（真实计费）
"""

from __future__ import annotations

import argparse
import collections
import glob
import inspect
import json
import logging
import os
import re
import time
from datetime import datetime
from bisect import bisect_left
from itertools import chain
from statistics import median_high
from typing import Any, Dict, List, Optional, Tuple

# 复用既有规则层口径（场次统计 + 高能时刻），避免两套算法漂移
import report_utils
from report_utils import CORE_EVENTS, EventLog, WORD_RE as _TOKEN_RE, fields, mask_uid, message_times
from session_report import compute_session, discover_inputs
from scripts.board_usage import aggregate_records, merge_usage_summaries, usage_text

logger = logging.getLogger("danmu")

# ================================================================ 文本归类字典
STOPWORDS = set(
    "的了是在我有你就他她它们和也不都一个这那好吗吧啊哦嗯呀呢么什么怎么为什么"
    "这样那样现在今天明天大家我们你们他们真的觉得感觉可以知道看看看到喜欢主播"
    "直播间家人朋友有没有来了已经还是就是不是没有自己这个那个然后因为所以如果"
    "虽然但是其实应该可能大概一直非常特别哈哈哈哈哈嘿嘿谢谢感谢老师嗯嗯嗯"
)

# 观众提问聚类（按「命中词数」打分归类，命中多者优先；同分按本表先后；
# **零命中才落「其他」** —— 严禁把全部提问塞进兜底类）
CATEGORY_RULES: List[Tuple[str, List[str]]] = [
    ("简历修改", ["简历", "写简历", "改简历", "简历模板", "投简历", "简历优化", "简历怎么写"]),
    ("面试技巧", ["面试", "面经", "群面", "单面", "终面", "hr面", "面试技巧", "面试题"]),
    ("实习经验", ["实习", "找实习", "实习经历", "日常实习", "暑期实习", "实习经历"]),
    ("校招社招", ["校招", "社招", "秋招", "春招", "提前批", "补录", "内推", "应届"]),
    ("考公考编", ["考公", "公务员", "事业编", "考编", "国考", "省考", "选调", "编制", "体制"]),
    ("考研升学", ["考研", "研究生", "读研", "调剂", "初试", "保研", "专硕", "学硕", "上岸"]),
    ("转行跨行", ["转行", "跨行", "换行", "转岗", "换个行业", "不做本专业", "半路转"]),
    ("年龄学历焦虑", ["年龄", "几岁", "多岁", "大龄", "30岁", "35岁", "岁数", "太晚",
                  "来得及", "学历", "双非", "第一学历", "卡学历", "专升本", "大专", "不好找工作"]),
    ("专业选择", ["专业", "选专业", "学什么", "跨专业", "转专业", "对口"]),
    ("院校层次", ["学校", "院校", "大学", "985", "211", "双一流", "一本", "二本",
                "三本", "专科", "本科", "学院", "名校",
                # 常见院校简称（弹幕里几乎只写简称，不收会把「院校对比」整类漏掉）
                "上财", "暨大", "深大", "华师", "华科", "华五", "中大", "复旦",
                "清华", "北大", "华政", "两财一贸", "末流985", "末流211"]),
    ("薪资待遇", ["工资", "薪资", "收入", "待遇", "前景", "月薪", "年薪", "好就业", "坑不坑", "值不值"]),
    ("价格购买", ["价格", "多少钱", "收费", "费用", "报名", "课程", "资料", "链接",
                "怎么买", "优惠", "下单", "付费", "购买", "咨询费"]),
    ("政策条件", ["政策", "条件", "要求", "资格", "报名条件", "限制", "符合"]),
    ("志愿升学", ["高考", "志愿", "填报", "分数", "录取", "单招", "复读", "职高", "中专", "分数线"]),
    # 直播间特有的两类：问「怎么连麦/怎么领福利」与问「某公司/某岗位怎么样」，
    # 就业/升学类直播几乎每场都有，不归入它们就会全落「其他」。
    ("连麦福利", ["连麦", "上麦", "连线", "连上", "麦", "灯牌", "礼包", "粉丝团", "加团"]),
    ("企业与岗位", ["公司", "事务所", "国企", "央国企", "大厂", "这家", "岗位", "职位",
                "甲方", "乙方", "了解不了解", "值得去", "适合长期"]),
    # 与求职无关的直播间互动（问主播/问作息/夸主播）。这类在每个直播间都稳定出现，
    # 若不单列就会全落「其他」而掩盖上面的主题分布。
    ("直播闲聊", ["开播", "下播", "停播", "播吗", "加班", "放假", "美女", "帅哥",
                "声音", "主播", "直播间"]),
]

# 问候语 / 口头禅（不得进入「高频话题」——它们只是礼貌或复读，不带业务信息）
GREETING_PET_PHRASES = {
    "老师好", "老师们好", "老师好呀", "老师好老师好", "主播好", "大家好", "上午好", "中午好",
    "下午好", "晚上好", "早安", "晚安", "在吗", "来了", "来了来了", "打卡", "签到",
    "哈喽", "hello", "hi", "嗨", "拜拜", "再见", "对对对", "对对", "是的", "对啊",
    "嗯嗯", "哦哦", "好的", "收到", "谢谢", "谢谢老师", "感谢", "辛苦了", "加油",
    "棒棒哒", "优秀", "厉害", "厉害了", "牛逼", "好帅", "帅哥", "美女", "哈哈", "哈哈哈",
    "呵呵", "666", "支持", "点赞", "爱了", "真棒", "好棒", "知道了", "了解", "明白",
    "好可爱", "太好啦", "不错", "真好", "笑死", "没错", "确实", "真的吗",
}

# 情感（无画像时规则兜底）
NEG_WORDS = ["退费", "退款", "骗", "垃圾", "听不懂", "没用", "不值", "套路", "坑",
             "恶心", "太差", "假的", "割韭菜", "废话", "浪费时间", "取关"]
POS_WORDS = ["谢谢", "感谢", "厉害", "学到了", "有用", "支持", "加油", "喜欢", "真好",
             "受益", "讲得好", "有帮助", "涨知识"]

# 消费意愿信号
CONSUME_WORDS = ["价格", "多少钱", "收费", "费用", "报名", "报名费", "课程", "资料",
                 "链接", "怎么买", "优惠", "下单", "付费", "购买", "咨询", "领取", "私信"]

# 引导动作（主播话术侧，从弹幕/事件间接观察）
GUIDE_GROUPS: List[Tuple[str, List[str]]] = [
    ("引导关注", ["关注", "点关注", "关注一下", "加关注"]),
    ("引导加群", ["加群", "进群", "粉丝群", "社群", "扣1", "扣 1", "扣个1"]),
    ("引导领资料", ["领资料", "资料", "领取", "评论区", "置顶", "主页", "私信", "留言"]),
]

# 身份标签（从弹幕推断；推断不出**不硬编**）
IDENTITY_RULES: List[Tuple[str, List[str]]] = [
    ("考研", ["考研", "研究生", "读研", "二战", "上岸"]),
    ("考公", ["考公", "公务员", "事业编", "考编", "国考", "省考"]),
    ("在职", ["在职", "上班", "工作党", "职场"]),
    ("大三大四", ["大三", "大四", "应届"]),
    ("高三", ["高三", "高考生"]),
    ("大专/专科", ["大专", "专科", "职高", "中专"]),
    ("家长", ["家长", "孩子", "我妈", "我爸", "我儿子", "我女儿"]),
    ("跨考/转行", ["跨考", "跨专业", "转行"]),
]

# 福袋 / 抽奖相关事件类型（monitor 落盘 type 原值）
LOTTERY_EVENT_TYPES = {"lottery_event", "luckybox", "luckybox_reward", "lottery_draw_result"}

_QMARK_RE = re.compile(r"[?？]")
# 疑问语气助词：**只认 吗/呢/嘛**。`吧` 在弹幕里绝大多数是建议或推测
# （「15左右吧」「直接工作吧」「985吧」），把它们当问句会同时虚高问句数与污染主题聚类，
# 故 `吧` 不作疑问标记——除非同句另有 ? / 吗 / 呢 / 疑问词（由下面 return 逻辑覆盖）。
_QMODAL_RE = re.compile(r"(吗|呢|嘛)\s*$")
_QWORDS = ["怎么", "如何", "能不能", "可不可以", "是不是", "要不要", "多少", "怎么办",
           "哪些", "哪个", "哪里", "什么时候", "什么", "有没有", "请问", "想问", "求解",
           "求问", "咋", "能报", "够不够", "来得及", "行不行", "对吗", "求教"]
# 抖音弹幕里的表情/挂件文本形如「[流泪]」「【鼓掌】」→ 分词前先剔除，避免污染话题
_EMOJI_BRACKET_RE = re.compile(r"[\[【][^\]】]{1,8}[\]】]")


# ================================================================ 基础工具
def _load_jsonl(path: Optional[str]) -> List[Dict[str, Any]]:
    return report_utils.load_jsonl(path) if path and os.path.exists(path) else []


def _load_json(path: Optional[str]) -> Optional[Dict[str, Any]]:
    return report_utils.read_json(path) if path and os.path.exists(path) else None


# 部分房间所有用户都用同一占位值，按昵称回退并标明口径，避免误报互动集中。
_PLACEHOLDER_UIDS = {"", "0", "1", "111111", "1111111", "11111111111"}

_NICKNAME_KEY_NOTE = ("昵称（平台未返回真实 user_id，按昵称统计；同名/同掩码可能并成一人）")
_UID_KEY_NOTE = "平台 user_id"


def resolve_speaker(d: Dict[str, Any]) -> Tuple[str, str, bool]:
    """返回 (发言人键, 昵称, 是否按昵称兜底)。两者都缺失时不计入人数。"""
    uid = str(d.get("user_id") or d.get("user_hash") or "").strip()
    uname = str(d.get("uname") or "").strip()
    if uid not in _PLACEHOLDER_UIDS:
        return uid, uname, False
    return ("n:" + uname, uname, True) if uname else ("", "", False)


def speaker_key_note(used_fallback: bool) -> str:
    """说话人统计口径说明（进报告，避免读者把数字当成平台原值）。"""
    return _NICKNAME_KEY_NOTE if used_fallback else _UID_KEY_NOTE


def ts2clock(ts: Any) -> str:
    return report_utils.format_timestamp(ts, "%H:%M:%S", "—")


def ts2min(ts: Any) -> str:
    return report_utils.format_timestamp(ts, "%H:%M", "—")


def _has_substance(text: str) -> bool:
    """剔除表情后至少含一个双字词或两位字母数字，排除纯标点和单字语气词。"""
    stripped = _EMOJI_BRACKET_RE.sub(" ", text or "")
    return bool(_TOKEN_RE.search(stripped))


def _is_question(text: str) -> bool:
    t = (text or "").strip()
    return _has_substance(t) and bool(
        _QMARK_RE.search(t) or _QMODAL_RE.search(t) or any(w in t for w in _QWORDS)
    )


def _is_greeting(w: str) -> bool:
    """问候语 / 口头禅判定：整词命中，或包含长度 >=3 的问候短语。"""
    if w in GREETING_PET_PHRASES:
        return True
    return any(len(g) >= 3 and g in w for g in GREETING_PET_PHRASES)


def _tokens(texts: List[str]) -> collections.Counter:
    # 剔除表情文本、过长整句、纯数字和问候口头禅。
    words = (w for t in texts if t for w in _TOKEN_RE.findall(_EMOJI_BRACKET_RE.sub(" ", t)))
    return collections.Counter(w for w in words if len(w) <= 12 and not w.isdigit()
                               and w.lower() not in STOPWORDS and not _is_greeting(w))


_CORE_EVENT_TYPES = tuple(CORE_EVENTS)


def _norm_counts(raw: Dict[str, Any]) -> Dict[str, int]:
    """事件计数归一化：核心类型缺失即 0（该场文件完整，缺失=真 0，非「无数据」）。"""
    return dict.fromkeys(_CORE_EVENT_TYPES, 0) | {k: int(v or 0) for k, v in raw.items()}


def _fmt_num(value: Any) -> str:
    """数值格式化：整数千分位；缺失（None）→「—」（区分「无数据」与「为 0」）。"""
    if value is None:
        return "—"
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, float):
        value = round(value, 3)
    if isinstance(value, int) or (isinstance(value, float) and value.is_integer()):
        return f"{int(value):,}"
    return str(value)


def _arrow(cur: Any, prev: Any) -> str:
    """涨跌箭头（vs 前日）。任一缺失返回空串。"""
    try:
        c, p = float(cur), float(prev)
    except (TypeError, ValueError):
        return ""
    if p == 0:
        return ""
    delta = c - p
    if abs(delta) < 1e-9:
        return "（持平）"
    pct = delta / abs(p) * 100
    mark = "↑" if delta > 0 else "↓"
    return f"（{mark}{abs(pct):.0f}%）"


# ================================================================ 模块 ① 分场基础指标
def build_row(session: Dict[str, Any], events: List[Dict[str, Any]],
              meta: Optional[Dict[str, Any]], tag: str,
              topics: List[str]) -> Dict[str, Any]:
    """单场横向对比行（总览表一行）。口径全部来自落盘原值聚合。"""
    s = session.get("session") or {}
    tc = s.get("type_counts") or {}
    counts = {kind + "_total": int(tc.get(kind) or 0) for kind in ("danmaku", "like", "gift", "enter")}
    actions = collections.Counter(int(e.get("action") or 0) for e in events if e.get("type") == "social")
    follows, shares = actions[1], actions[2] + actions[3]
    lottery_n = sum(1 for e in events if e.get("type") in LOTTERY_EVENT_TYPES)

    pv_first = s.get("total_pv_first")
    pv_last = s.get("total_pv_last")
    pv_delta = None
    if isinstance(pv_first, int) and isinstance(pv_last, int):
        pv_delta = int(pv_last) - int(pv_first)

    interactions = counts["danmaku_total"] + counts["like_total"] + counts["gift_total"] + follows + shares
    interaction_rate = round(interactions / pv_delta * 100, 2) if pv_delta and pv_delta > 0 else None

    row = {
        "tag": tag,
        "anchor_name": (meta or {}).get("anchor_name") or tag,
        "title": (meta or {}).get("title") or "",
        **fields(s, ("duration_seconds", "start_ts", "end_ts", "online_peak", "online_peak_ts")),
        "pv_first": pv_first,
        "pv_last": pv_last,
        "pv_delta": pv_delta,
        **counts,
        "follow_total": follows,
        "share_total": shares,
        "interactions": interactions,
        "interaction_rate": interaction_rate,
        "lottery_count": lottery_n,
        "top_topic": topics[0] if topics else None,
    }
    # 次日涨跌对比所需的分母指标
    row["_cmp"] = fields(row, ("duration_seconds", "online_peak", "danmaku_total", "pv_delta", "interaction_rate"))
    return row


# ================================================================ 模块 ② 单场概览
def build_overview(session: Dict[str, Any], meta: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    s = session.get("session") or {}
    dur = s.get("duration_seconds")
    return {
        "anchor_name": (meta or {}).get("anchor_name") or s.get("room_tag"),
        "title": (meta or {}).get("title") or "（无标题）",
        "date": datetime.fromtimestamp(s.get("start_ts") or time.time()).strftime("%Y-%m-%d"),
        "time_range": f"{ts2clock(s.get('start_ts'))} - {ts2clock(s.get('end_ts'))}",
        "duration_text": f"{int(dur // 60)} 分 {int(dur % 60)} 秒" if isinstance(dur, int) else "—",
        "online_peak": s.get("online_peak"),
        "online_peak_clock": ts2clock(s.get("online_peak_ts")),
        "pv_first": s.get("total_pv_first"),
        "pv_last": s.get("total_pv_last"),
        "pv_delta": None,
        "type_counts": _norm_counts(s.get("type_counts") or {}),
        "event_total": s.get("event_total"),
    }


# ================================================================ 模块 ③ 高能时刻 TOP3
def _examples(texts, low, high, limit):
    examples = {}
    for t in texts:
        t = (t or "").strip()
        if low <= len(t) <= high:
            examples[t] = None
            if len(examples) >= limit:
                break
    return list(examples)


def _cluster_texts(texts: List[str], max_reps: int = 2) -> Dict[str, Any]:
    """把一窗弹幕聚成「几句话」：高频关键词 + 少量代表短句（不堆原文）。"""
    keywords = [w for w, _ in _tokens(texts).most_common(4)]
    return {"keywords": keywords, "examples": _examples(texts, 3, 28, max_reps)}


def _highlight_intensity(h: Dict[str, Any]) -> float:
    return float(max(int(h.get("rate_peak_per10s") or 0),
                     int(h.get("online_gain") or 0) / 4.0,
                     int(h.get("keyword_hits") or 0)))


def build_highlights(session: Dict[str, Any], top_n: int = 3) -> List[Dict[str, Any]]:
    """高能时刻 TOP3：按强度排序，附「窗口观众在刷什么」的聚类结果。"""
    ranked = sorted(session.get("highlights") or [], key=_highlight_intensity, reverse=True)
    keys = ("kind", "online_gain", "online_peak", "rate_peak_per10s", "window_danmaku_count")
    return [
        {"clock": ts2clock(h.get("ts")), **fields(h, keys), **_cluster_texts(h.get("window_texts") or [])}
        for h in ranked[:top_n]
    ]


# ================================================================ 模块 ④ 观众话题与高频提问
def analyze_topics(danmaku_texts: List[str], portrait: Optional[Dict[str, Any]] = None,
                   n: int = 8) -> List[str]:
    """先取画像话题再补弹幕高频词，两种来源均去重、过滤问候。"""
    def candidates():
        if isinstance(portrait, dict):
            yield from map(str, portrait.get("interest_topics") or ())
        yield from (word for word, _ in _tokens(danmaku_texts).most_common(n * 2))

    topics = {}
    for candidate in candidates():
        topic = candidate.strip()
        if topic and topic not in topics and not _is_greeting(topic):
            topics[topic] = None
        if len(topics) >= n:
            break
    return list(topics)[:n]


def _classify_question(text: str) -> Optional[str]:
    """按命中关键词数打分归类（命中多者优先；同分按 CATEGORY_RULES 顺序）。"""
    scores = ((name, sum(k in text for k in keys)) for name, keys in CATEGORY_RULES)
    name, hits = max(scores, key=lambda pair: pair[1], default=(None, 0))
    return name if hits else None


def analyze_questions(danmaku_texts: List[str],
                      portrait: Optional[Dict[str, Any]] = None,
                      max_examples: int = 3) -> Dict[str, Any]:
    """优先使用画像问题。规则回退按主题得分归类，仅零命中落到其他。"""
    clusters = []
    if isinstance(portrait, dict):
        for item in portrait.get("question_topics") or ():
            if isinstance(item, dict) and (topic := str(item.get("topic") or "").strip()):
                clusters.append({
                    "category": topic, "count": int(item.get("count") or 0),
                    "examples": list(map(str, item.get("examples") or []))[:max_examples],
                })

    # 两条路径共用排序和汇总。规则路径以原句频次选例，同频保留首次出现顺序。
    result = {"source": "画像(LLM)", "total_questions": 0, "clusters": clusters, "unmatched": 0}
    if not clusters:
        buckets = collections.defaultdict(collections.Counter)
        # 重复问题只打一次主题分，原始条数用于主题排序。
        questions = collections.Counter(t.strip() for t in danmaku_texts if _is_question(t))
        for text, count in questions.items():
            buckets[_classify_question(text) or "其他"][text] = count
        for name, counter in buckets.items():
            ranked = sorted(counter, key=counter.get, reverse=True)
            examples = _examples(ranked, 0, float("inf"), max_examples)
            clusters.append({"category": name, "count": counter.total(), "examples": examples})
        other = buckets["其他"]
        result.update(source="规则推断（无画像）", unmatched=other.total(), unmatched_unique=len(other))
    clusters.sort(key=lambda c: c["count"], reverse=True)
    result["total_questions"] = sum(c["count"] for c in clusters)
    return result


def analyze_sentiment(danmaku_texts: List[str],
                      portrait: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """情感分布：优先用画像 sentiment；否则规则兜底（并标注为规则推断）。"""
    if isinstance(portrait, dict) and isinstance(portrait.get("sentiment"), dict):
        s = portrait["sentiment"]
        return {"source": "画像(LLM)", **fields(s, ("negative", "neutral", "positive")),
                "negative_examples": []}
    pos = neg = 0
    neg_examples = []
    for t in danmaku_texts:
        if any(w in t for w in POS_WORDS):
            pos += 1
        if any(w in t for w in NEG_WORDS):
            neg += 1
            if len(neg_examples) < 5 and 2 <= len(t) <= 30:
                neg_examples.append(t.strip())
    total = max(1, len(danmaku_texts))
    return {"source": "规则推断（无画像）",
            "negative": round(neg / total, 3),
            "neutral": round(max(0, total - pos - neg) / total, 3),
            "positive": round(pos / total, 3),
            "negative_examples": neg_examples}


def analyze_consumption(danmaku_texts: List[str]) -> Dict[str, Any]:
    hits = [t.strip() for t in danmaku_texts if any(w in t for w in CONSUME_WORDS)]
    return {"count": len(hits), "examples": _examples(sorted(hits, key=len), 2, 30, 5)}


# ================================================================ 模块 ⑤ 运营动作时间线
def analyze_ops_timeline(events: List[Dict[str, Any]], danmaku: List[Dict[str, Any]],
                         session: Dict[str, Any]) -> Dict[str, Any]:
    """运营动作时间线：福袋 / 引导动作 / 冷场时段。（就业辅导场景**不含 PK/团战**。）"""
    # —— 福袋（优先结构化事件，缺失时用高能时刻里的弹幕推断兜底）
    lottery = []
    for e in events:
        if e.get("type") not in LOTTERY_EVENT_TYPES:
            continue
        item = {"clock": ts2clock(e.get("ts")), "type": e.get("type"),
                "prize": e.get("prize_name") or e.get("box_name") or e.get("reward_name") or "—",
                "source": "结构化事件(WSS)"}
        cond = e.get("conditions")
        if isinstance(cond, dict) and cond:
            item["conditions"] = cond
        details = fields(e, ("participants", "winner_count", "winners", "candidate_num"))
        item.update((k, v) for k, v in details.items() if v not in (None, "", []))
        lottery.append(item)
    lottery_source = "结构化事件(WSS)"
    if not lottery:
        lottery = [
            {"clock": ts2clock(h.get("ts")), "type": "lottery_suspect", "prize": "—",
             **fields(h, ("keyword_hits", "top_repeated_text")),
             "source": "弹幕推断（兜底）"}
            for h in session.get("highlights") or [] if "lottery_suspect" in str(h.get("kind") or "")
        ]
        lottery_source = "弹幕推断（兜底，非平台事件）" if lottery else None

    # 引导动作（主播话术侧，间接观察）
    guides = {}
    for name, keys in GUIDE_GROUPS:
        buckets = collections.Counter(ts2min(d.get("ts")) for d in danmaku
                                      if any(k in (d.get("text") or "") for k in keys))
        if buckets:
            peak_min, peak_n = buckets.most_common(1)[0]
            guides[name] = {"count": buckets.total(), "peak_minute": peak_min, "peak_count": peak_n}

    return {
        "lottery": lottery,
        "lottery_source": lottery_source,
        "guides": guides,
        "cold_windows": _detect_cold_windows(danmaku),
        "pk_teamfight": "本场景（就业辅导）不适用，已关闭",
    }


def _detect_cold_windows(danmaku: List[Dict[str, Any]], bucket_s: int = 60,
                         ratio: float = 0.3, min_len_s: int = 120,
                         max_out: int = 5) -> List[Dict[str, Any]]:
    stamps = sorted(message_times(danmaku))
    buckets = report_utils.time_buckets(stamps, bucket_s)
    if not buckets:
        return []
    threshold = max(1.0, median_high(buckets.values()) * ratio)
    # 空桶计入时长，只在非冷场桶处切开，避免遍历跨天的空档。
    boundaries = (ts for ts, count in buckets.items() if count > threshold)
    out, start = [], min(buckets)
    for end in chain(boundaries, (max(buckets) + bucket_s,)):
        if end > start and end - start >= min_len_s:
            out.append({
                "start": ts2clock(start), "end": ts2clock(end - 1),
                "duration_min": round((end - start) / 60, 1),
                "danmaku_count": bisect_left(stamps, end) - bisect_left(stamps, start),
            })
            if len(out) >= max_out:
                break
        start = end + bucket_s
    return out


# ================================================================ 模块 ⑥ 观众画像
_TOP_SPEAKERS = 5
_SUSPECT_SHARE = 0.6
_SUSPECT_TOTAL = 4


def _speaker_stats(danmaku):
    per_user = collections.Counter()
    uname_map: Dict[str, str] = {}
    texts = []
    used_fallback = False
    for d in danmaku:
        if d.get("type") != "danmaku":
            continue
        key, uname, fb = resolve_speaker(d)
        # 空弹幕也计入情感分母；身份词命中只看有内容的原文。
        texts.append(d.get("text") or "")
        if key:
            per_user[key] += 1
            if uname:
                uname_map[key] = uname
            used_fallback |= fb
    return per_user, uname_map, used_fallback, texts


def analyze_audience(danmaku: List[Dict[str, Any]], top_speakers: int = _TOP_SPEAKERS) -> Dict[str, Any]:
    """活跃分层 + 高频发言观众 + 身份标签（推断不出**不硬编**）。"""
    return _audience(_speaker_stats(danmaku), top_speakers)


def _audience(stats, top_speakers=_TOP_SPEAKERS):
    per_user, uname_map, used_fallback, texts = stats
    frequency = collections.Counter(per_user.values())
    layers = {"high": len(per_user) - frequency[1] - frequency[2], "mid": frequency[2], "low": frequency[1]}

    # 昵称兜底时给「(昵称)」标记，不给假 hash，避免读者当成平台 user_id。
    speakers = [
        {"uid": "(昵称)" if key.startswith("n:") else mask_uid(key),
         "uname": uname_map.get(key, ""), "danmaku": n}
        for key, n in per_user.most_common(top_speakers) if n >= 2
    ]
    joined = "\n".join(filter(bool, texts))
    hits = collections.Counter({name: sum(joined.count(k) for k in keys) for name, keys in IDENTITY_RULES})
    identities = [{"label": name, "hit": count} for name, count in hits.most_common(6) if count]

    return {
        "speaker_count": len(per_user),
        "danmaku_speakers": len(per_user),
        "speaker_key_source": speaker_key_note(used_fallback),
        "layers": layers,
        "top_speakers": speakers,
        "identities": identities,
        "identity_note": "" if identities else "未能从弹幕推断身份标签（保持原值，不硬编）",
    }


def analyze_concentration(danmaku: List[Dict[str, Any]],
                          suspect_share: float = _SUSPECT_SHARE,
                          suspect_total: int = _SUSPECT_TOTAL) -> Dict[str, Any]:
    """消息总量足够且发言人数少或头名占比高时提示集中风险。"""
    return _concentration(_speaker_stats(danmaku), suspect_share, suspect_total)


def _concentration(stats, suspect_share=_SUSPECT_SHARE, suspect_total=_SUSPECT_TOTAL):
    per_user, uname_map, used_fallback, _ = stats
    total = per_user.total()
    speakers = len(per_user)
    top_key = max(per_user, key=per_user.get, default=None)
    top_n = per_user[top_key]
    share = round(top_n / total, 3) if total else None
    if not total:
        level = "—"
    elif speakers == 1 or share >= 0.8:
        level = "极高"
    elif share >= suspect_share or speakers <= 2:
        level = "高"
    elif share >= 0.4:
        level = "中"
    else:
        level = "低"
    warning = ""
    if total and total >= suspect_total and (speakers <= 2 or share >= suspect_share):
        # 昵称兜底时，掩码昵称可能把不同人并成一人 → 结论必须带口径说明，别当成事实
        caveat = ("（注：平台未返回真实 user_id，本项按昵称统计；同名/同掩码可能被并成一人，"
                  "占比较真实值偏高，判读需谨慎）") if used_fallback else ""
        warning = (f"互动高度集中：{uname_map.get(top_key) or '(匿名)'} 一人占 {share * 100:.0f}%"
                   f"（{top_n}/{total} 条，全场仅 {speakers} 人发言）—— 疑似自己人/内部人撑场，"
                   f"非真实观众互动，评估人气时需打折。{caveat}")
    return {"total_danmaku": total, "speakers": speakers, "top_share": share,
            "level": level, "top_uname": uname_map.get(top_key, ""), "warning": warning,
            "key_source": speaker_key_note(used_fallback)}


# ================================================================ 模块 ⑦ LLM 自动结论（每场一次）
class LlmSummarizer:
    """每场一次聚合总结。client=None 时安全降级为「未启用」，不产生任何费用。

    真实 client 为 llm_service 的 LLMRouter（OpenAI 兼容），用量经 on_metrics 捕获。
    """

    SYSTEM = (
        "你是就业辅导机构的内容运营分析师。用户会给你一场竞品直播的结构化统计与"
        "观众的弹幕归类结果。请只输出 3 条以内的中文要点，每行一条，不要编号、不要"
        "解释、不要客套，覆盖：①今日最值得跟进的选题 ②观众痛点一句话 ③可借鉴的运营动作。"
        "信息不足时宁少勿编。"
    )

    def __init__(self, client: Any = None, price_in: Optional[float] = None,
                 price_out: Optional[float] = None, max_lines: int = 3) -> None:
        self.client = client
        # Legacy arguments are retained for callers, but cannot manufacture a
        # historical send-time price snapshot.
        self.max_lines = max_lines
        # 用量捕获：LLMClient 走「每次调用回调」，LLMRouter 只支持「构造时回调」
        # 两路都写进同一个 _records，由 summarize() 每次调用前清空
        self._records: List[Dict[str, Any]] = []

    def _on_metrics(self, record: Dict[str, Any]) -> None:
        if isinstance(record, dict):
            self._records.append(record)

    @property
    def enabled(self) -> bool:
        return self.client is not None

    def summarize(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        base = {"enabled": self.enabled, "ok": False, "provider": "", "model": "",
                "prompt_tokens": 0, "completion_tokens": 0, "cost_yuan": 0.0 if not self.enabled else None,
                "usage": aggregate_records([]),
                "lines": [], "error": ""}
        if not self.enabled:
            base["error"] = "LLM 未启用（--llm 且 config 已配置 key 才启用）"
            return base
        user = json.dumps(payload, ensure_ascii=False)[:6000]
        self._records.clear()
        text = None
        try:
            # Router 用构造时回调，保留 review 闸门；普通 client 支持每次调用回调。
            # 先检查签名，客户端内部的 TypeError 可能发生在计费之后，不能重发。
            chat = self.client.chat
            params = inspect.signature(chat).parameters
            options = {"purpose": "review", "on_metrics": self._on_metrics}
            if not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
                options = {k: v for k, v in options.items() if k in params}
            if not options:
                raise TypeError("客户端不支持复盘用途或用量回调")
            text = chat(self.SYSTEM, user, **options)
        except Exception:  # noqa: BLE001
            base["error"] = "模型请求未完成，用量覆盖可能不完整"

        records = self._records
        usage = aggregate_records(records)
        usage["scope"]["kind"] = "report_section"
        usage["scope"]["coverage_basis"] = "report_local_metrics_only"
        base["usage"] = usage
        base["prompt_tokens"] = usage["prompt_tokens"]
        base["completion_tokens"] = usage["completion_tokens"]
        base["cost_yuan"] = usage["cost_cny"]
        if records:
            base["provider"] = records[-1].get("provider", "")
            base["model"] = records[-1].get("model", "")
            base["ok"] = not base["error"] and bool(records[-1].get("success"))
        if text:
            base["ok"] = True
            base["lines"] = _parse_conclusion(text, self.max_lines)
        elif not base["error"]:
            base["error"] = "空响应"
        return base


_MD_EMPH_RE = re.compile(r"[*_~]+")
_MD_HEAD_RE = re.compile(r"^\s*#{1,6}\s*")
_INDEX_RE = re.compile(r"^\s*(?:[-*•+]|\d+\s*[.、:：)]|[①②③④⑤⑥⑦⑧⑨⑩])\s*")
# 中文之间残留的空白（多为模型插入的反引号/空格把词切断，如「不知` 道」→「不知道」）
_CJK_SPACE_RE = re.compile(r"(?<=[\u4e00-\u9fa5])\s+(?=[\u4e00-\u9fa5])")


def _parse_conclusion(text: str, max_lines: int) -> List[str]:
    """把 LLM 结论清洗成纯文本行：去反引号 / 强调符 / 标题 / 项目符号编号，
    并消掉中文之间被 markdown 切断的空白（「不知` 道」→「不知道」）。"""
    out = []
    for raw in re.split(r"[\n\r]+", text or ""):
        line = raw.replace("`", "")            # 反引号（行内代码）→ 直接删除
        line = _MD_HEAD_RE.sub("", line)        # 标题井号
        line = _INDEX_RE.sub("", line)          # 项目符号 / 序号
        line = _MD_EMPH_RE.sub("", line)        # **加粗** / *斜体* / ~~删除线~~
        line = re.sub(r"\s+", " ", line).strip()
        line = _CJK_SPACE_RE.sub("", line)      # 消掉中文之间残留空格
        if line:
            out.append(line)
        if len(out) >= max_lines:
            break
    return out


def build_llm_summarizer(enabled: bool = False,
                         config_path: Optional[str] = None) -> LlmSummarizer:
    """按需装配真实 LLM（enabled 且 config 有 provider key）；否则返回降级实例（零费用）。

    日报是独立人工消费者：命令行 --llm 仅表示请求模型分析，实际发送仍受
    canonical总许可/运行时暂停约束；主播自动实况开关不限制此人工用途。
    """
    summarizer = LlmSummarizer()
    if not enabled:
        return summarizer
    try:
        from llm_service import load_llm_config, DEFAULT_CONFIG_PATH
        cfg = load_llm_config(config_path or DEFAULT_CONFIG_PATH)
        if not any(str((p or {}).get("api_key") or "").strip() for p in cfg.providers.values()):
            logger.warning("--llm 已开，但 config 未配置任何 provider key，自动结论降级（零费用）")
            return summarizer
        # Router 的用量只在构造时回调。
        summarizer.client = cfg.build_router(on_metrics=summarizer._on_metrics)
        if summarizer.client is None:
            logger.warning("LLM router 装配为空，自动结论降级")
    except Exception as e:  # noqa: BLE001
        logger.warning("装配 LLM 失败，自动结论降级：%s", e)
        return LlmSummarizer()
    return summarizer


# ================================================================ 发现 + 装配
def _tag_from_filename(name: str, prefix: str, suffix: str) -> Optional[str]:
    if name.startswith(prefix) and name.endswith(suffix):
        return name[len(prefix):-len(suffix)]
    return None


def discover_bundles(data_dir: str, date: str, platform: str = "douyin",
                     tags: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """按 stats 和 danmu 文件并集发现当天主播，再补齐可选的场次与运营资料。"""
    found = {}
    suffix = f"_{date}.jsonl"
    for kind in ("stats", "danmu"):
        prefix = f"{kind}_{platform}_"
        for fp in sorted(glob.glob(os.path.join(data_dir, prefix + "*" + suffix))):
            tag = _tag_from_filename(os.path.basename(fp), prefix, suffix)
            if tag:
                found.setdefault(tag, {"tag": tag})[kind + "_path"] = fp

    for tag, bundle in found.items():
        stats, danmu = discover_inputs(data_dir, platform, tag, date)
        bundle.setdefault("stats_path", stats)
        bundle.setdefault("danmu_path", danmu)
        for kind, name in (("events", f"events_{platform}_{tag}_{date}.jsonl"),
                           ("session", f"session_{tag}_{date}.json"),
                           ("meta", f"room_meta_{platform}_{tag}.json")):
            path = os.path.join(data_dir, name)
            bundle[kind + "_path"] = path if os.path.exists(path) else None
    selected = found.keys() & set(tags) if tags else found
    return [found[tag] for tag in sorted(selected)]


def build_session_section(bundle: Dict[str, Any], llm: LlmSummarizer,
                          portrait: Optional[Dict[str, Any]] = None,
                          portrait_note: str = "") -> Dict[str, Any]:
    """组装单场分析，画像缺失时回退到规则并保留来源说明。"""
    tag = bundle["tag"]
    stats_path, danmu_path = bundle.get("stats_path"), bundle.get("danmu_path")
    session = _load_json(bundle.get("session_path"))
    rebuild = session is None and bool(stats_path and danmu_path)
    readable = danmu_path and os.path.exists(danmu_path)
    traffic = EventLog(report_utils.iter_jsonl(danmu_path) if readable else (), summarize=rebuild)
    events = _load_jsonl(bundle.get("events_path"))
    meta = _load_json(bundle.get("meta_path"))
    if rebuild:
        session = compute_session(stats_path, danmu_path, room_tag=tag, events=traffic if readable else None)
    elif session is None:
        session = {"session": {}, "highlights": [], "missing": True}

    danmaku = traffic.messages
    speakers = _speaker_stats(danmaku)
    danmaku_texts = speakers[-1]
    topics = analyze_topics(danmaku_texts, portrait)
    row = build_row(session, events, meta, tag, topics)
    overview = build_overview(session, meta)
    overview["pv_delta"] = row["pv_delta"]
    conc = _concentration(speakers)
    row.update(concentration_level=conc["level"], concentration_warning=conc["warning"])

    section = {
        "tag": tag,
        "row": row,
        "overview": overview,
        "highlights": build_highlights(session),
        "topics": topics,
        "questions": analyze_questions(danmaku_texts, portrait),
        "sentiment": analyze_sentiment(danmaku_texts, portrait),
        "consumption": analyze_consumption(danmaku_texts),
        "ops": analyze_ops_timeline(events, danmaku, session),
        "audience": _audience(speakers),
        "concentration": conc,
        "portrait_source": portrait_note or ("画像(LLM)" if portrait else "无画像（话题/提问/情感走规则）"),
        "data_flags": _data_flags(bundle, traffic.total, events, session),
    }

    # 模块⑦：每场一次 LLM（信息不足时也给，最多 3 行；未启用则标注）
    llm_payload = {
        "主播": row["anchor_name"],
        "标题": row["title"],
        "场次": overview,
        "高频话题": topics,
        "提问聚类": section["questions"]["clusters"][:5],
        "情感": fields(section["sentiment"], ("positive", "neutral", "negative")),
        "消费意愿条数": section["consumption"]["count"],
        "互动集中度": conc,
        "运营动作": {"福袋次数": row["lottery_count"],
                     "引导关注": section["ops"]["guides"].get("引导关注", {}).get("count", 0),
                     "冷场时段数": len(section["ops"]["cold_windows"])},
        "高能时刻": [{"时刻": h["clock"], "关键词": h["keywords"]} for h in section["highlights"]],
    }
    section["llm"] = llm.summarize(llm_payload)
    return section


def _data_flags(bundle: Dict[str, Any], danmu: Any,
                events: List[Dict[str, Any]], session: Dict[str, Any]) -> Dict[str, Any]:
    """数据边界：区分「无数据（—）」与「确实为 0」。"""
    return {
        "has_danmu": bool(danmu),
        "has_events": bool(events),
        "has_session": not session.get("missing"),
        "has_meta": bool(bundle.get("meta_path")),
        "no_lottery": not any(e.get("type") in LOTTERY_EVENT_TYPES for e in events),
        "note": "GMV 拿不到（平台侧）；PK/团战本场景关闭",
    }


# ================================================================ 渲染
def render_overview_md(rows: List[Dict[str, Any]], date: str,
                       prev: Optional[Dict[str, Any]], llm_total: Dict[str, Any]) -> str:
    def table_row(cells):
        return "| " + " | ".join(map(str, cells)) + " |"

    header = "主播 时长(分) 峰值在线 本场PV增量 弹幕量 互动率 福袋 集中度 最火话题".split()
    lines = [f"# 竞品监控日报 · 总览（{date}）", "",
             "> 口径：与场次统计一致；互动率 = （弹幕+点赞+礼物+关注+分享）÷ 本场PV增量。"
             "「—」表示无数据，不等同于 0。涨跌为 vs 前日。", "",
             table_row(header), "|" + "---|" * len(header)]

    prev_map = (prev or {}).get("rows", {}) if isinstance(prev, dict) else {}
    for r in rows:
        dur_min = round(r["duration_seconds"] / 60, 1) if r.get("duration_seconds") else None
        pr = prev_map.get(r["tag"], {})
        cmp_ = r.get("_cmp") or {}
        cells = [
            r["anchor_name"],
            _fmt_num(dur_min),
            *(_fmt_num(r[key]) + _arrow(r[key], pr.get(key))
              for key in ("online_peak", "pv_delta", "danmaku_total")),
            (f"{r['interaction_rate']}%" if r["interaction_rate"] is not None else "—")
            + _arrow(cmp_.get("interaction_rate"), pr.get("interaction_rate")),
            _fmt_num(r["lottery_count"]),
            (str(r.get("concentration_level") or "—")
             + ("⚠️" if r.get("concentration_warning") else "")),
            r["top_topic"] or "—",
        ]
        lines.append(table_row(cells))

    lines.append("")
    if not rows:
        lines.append("**本日无任何竞品场次数据（无数据，非 0）。**")
    lines.append("**LLM 成本（本报告合计）**：" + usage_text(llm_total.get("usage")) + " "
                 f"（{llm_total.get('calls', 0)} 个指标记录，"
                 f"prompt {llm_total.get('prompt_tokens', 0)} / "
                 f"completion {llm_total.get('completion_tokens', 0)} tokens）")
    lines.append("")
    return "\n".join(lines)


def render_session_md(section: Dict[str, Any]) -> str:
    row = section["row"]
    ov = section["overview"]

    def quoted(examples):
        return "；".join("「%s」" % text for text in examples)

    def metrics(values, labels, *, optional=False):
        return " / ".join(f"{label} {_fmt_num(values.get(key) if optional else values[key])}"
                          for key, label in labels.items())

    tc = metrics(ov["type_counts"], dict(CORE_EVENTS, danmaku="弹幕"), optional=True)
    rate = "—" if row["interaction_rate"] is None else f"{row['interaction_rate']}%"
    L = [
        f"# 竞品分场 · {row['anchor_name']}（{ov['date']}）", "",
        f"**直播标题**：{ov['title']}", "",
        "## ① 单场概览",
        f"- 时段：{ov['time_range']}（时长 {ov['duration_text']}）",
        f"- 峰值在线：{_fmt_num(ov['online_peak'])} 人（{ov['online_peak_clock']}）",
        f"- 累计观看 PV：{_fmt_num(ov['pv_first'])} → {_fmt_num(ov['pv_last'])}（本场增量 {_fmt_num(ov['pv_delta'])}）",
        f"- 互动计数：{tc}",
        f"- 关注 {_fmt_num(row['follow_total'])} / 分享 {_fmt_num(row['share_total'])}｜互动率 {rate}", "",
        "## ② 高能时刻 TOP3",
    ]
    if section["highlights"]:
        for i, h in enumerate(section["highlights"], 1):
            desc = []
            if h.get("online_gain"):
                desc.append(f"人气 +{_fmt_num(h['online_gain'])}（至 {_fmt_num(h['online_peak'])}）")
            if h.get("rate_peak_per10s"):
                desc.append(f"弹幕 {_fmt_num(h['rate_peak_per10s'])} 条/10 秒")
            if h.get("keyword_hits"):
                desc.append(f"关键词命中 {_fmt_num(h['keyword_hits'])}")
            L.append(f"{i}. **{h['clock']}**（{h.get('kind')}）：{'；'.join(desc) or '—'}")
            if h["keywords"]:
                L.append(f"   - 窗口观众聚焦：{' / '.join(h['keywords'])}")
            if h["examples"]:
                L.append("   - 代表弹幕：" + quoted(h["examples"]))
    else:
        L.append("- 无（本场未检出人气跳升 / 弹幕爆发；无数据，非 0）")

    q = section["questions"]
    L.extend([
        "", "## ③ 观众话题与高频提问",
        f"> 来源：{section['portrait_source']}；已过滤问候语/口头禅（老师好/上午好/对对对…）。",
        "**高频话题 TOP**：" + ("、".join(section["topics"]) or "—"), "",
        f"**观众提问聚类**（来源：{q['source']}；共识别 {_fmt_num(q['total_questions'])} 条问句）：",
    ])
    if not q["clusters"]:
        L.append("- 无（本场无观众提问，或弹幕量过少；无数据，非 0）")
    for c in q["clusters"]:
        L.append(f"- **{c['category']}**（{c['count']} 条）：" + quoted(c["examples"]))
    if q.get("unmatched"):
        pct = 100.0 * q["unmatched"] / max(1, q["total_questions"])
        L.append(f"- 未归类 {q['unmatched']} 条 / 共 {q['total_questions']} 条"
                 f"（占 {pct:.0f}%；去重后 {q.get('unmatched_unique', q['unmatched'])} 条，"
                 f"多为只说一次的个人情况咨询——共性主题已单列成类，此处不再归类，"
                 f"以免为单条个案硬造类别）")
    s = section["sentiment"]
    sentiment = metrics(s, {"positive": "积极", "neutral": "中性", "negative": "消极"})
    L.append(f"\n**情感分布**（来源：{s['source']}）：{sentiment}")
    if s.get("negative_examples"):
        L.append("- 负面弹幕：" + quoted(s["negative_examples"]))
    cons = section["consumption"]
    evidence = "｜" + quoted(cons["examples"]) if cons["examples"] else ""
    L.append(f"\n**消费意愿信号**：{_fmt_num(cons['count'])} 条{evidence}")

    L.extend(["", "## ④ 运营动作时间线"])
    ops = section["ops"]
    if ops["lottery"]:
        L.append(f"- **福袋/抽奖**（来源：{ops['lottery_source']}）")
        for it in ops["lottery"]:
            extra = ""
            if it.get("participants") is not None:
                extra += f"，参与 {_fmt_num(it['participants'])}"
            if it.get("winner_count") is not None:
                extra += f"，中奖 {_fmt_num(it['winner_count'])} 人"
            if it.get("top_repeated_text"):
                extra += f"，口令「{it['top_repeated_text']}」"
            L.append(f"  - {it['clock']}｜{it.get('prize', '—')}{extra}")
    else:
        L.append("- **福袋/抽奖**：无（当次未采集到福袋事件，也未见弹幕口令；无数据，非 0）")
    if ops["guides"]:
        L.append("- **引导动作**：")
        for name, g in ops["guides"].items():
            L.append(f"  - {name}：{_fmt_num(g['count'])} 次（峰值 {g['peak_minute']}，"
                     f"{_fmt_num(g['peak_count'])} 次）")
    else:
        L.append("- **引导动作**：无（未观察到关注/加群/领资料类话术；无数据，非 0）")
    if ops["cold_windows"]:
        L.append("- **冷场时段（竞品弱项）**：")
        for w in ops["cold_windows"]:
            L.append(f"  - {w['start']} - {w['end']}（{w['duration_min']} 分，"
                     f"弹幕 {_fmt_num(w['danmaku_count'])} 条）")
    else:
        L.append("- **冷场时段**：无")
    L.append(f"- **PK/团战**：{ops['pk_teamfight']}")
    L.extend(["", "## ⑤ 观众画像"])
    a = section["audience"]
    layers = metrics(a["layers"], {"high": "高", "mid": "中", "low": "低"})
    L.append(f"- 发言观众数：{_fmt_num(a['speaker_count'])}｜活跃分层：{layers}"
             f"（说话人口径：{a.get('speaker_key_source', '平台 user_id')}）")
    speakers = []
    for sp in a["top_speakers"]:
        # 昵称兜底时略掉括号和假 ID。
        uid = "" if sp["uid"] == "(昵称)" else f"({sp['uid']})"
        speakers.append(f"{sp['uname'] or '(匿名)'}{uid} {sp['danmaku']} 条")
    if speakers:
        L.append("- 高频发言观众：" + "；".join(speakers))
    if a["identities"]:
        L.append("- 身份标签（弹幕推断）：" + "、".join(
            f"{i['label']}×{i['hit']}" for i in a["identities"]))
    else:
        L.append(f"- 身份标签：{a['identity_note']}")
    # 互动集中度 / 疑似自己人撑场
    c = section["concentration"]
    if c["speakers"]:
        share_txt = "—" if c["top_share"] is None else f"{c['top_share'] * 100:.0f}%"
        L.append(f"- 互动集中度：**{c['level']}**（头名 {c['top_uname'] or '(匿名)'} "
                 f"占 {share_txt}，全场 {c['speakers']} 人发言 / {c['total_danmaku']} 条弹幕）")
    if c["warning"]:
        L.append(f"- ⚠️ **{c['warning']}**")
    L.extend(["", "## ⑥ 自动结论（LLM，每场一次）"])
    llm = section["llm"]
    if llm["ok"] and llm["lines"]:
        L.extend(f"- {line}" for line in llm["lines"])
    else:
        L.append(f"- （未生成：{llm.get('error') or '无输出'}）")
    L.append("- 本场 LLM 估算：" + (usage_text(llm.get("usage")) if llm["enabled"] else "未调用模型")
             + f"（{llm.get('provider') or '—'}/{llm.get('model') or '—'}，"
             f"prompt {llm['prompt_tokens']} / completion {llm['completion_tokens']} tokens）")
    L.append("")

    # 数据边界
    flags = section["data_flags"]
    L.append("## 数据边界")
    sources = {"has_meta": "房间元数据", "has_session": "session 预计算结果（已现算）",
               "has_danmu": "弹幕文件", "has_events": "运营事件文件"}
    miss = [label for field, label in sources.items() if not flags[field]]
    L.append("- 缺失：" + ("、".join(miss) if miss else "无"))
    L.append(f"- 说明：{flags['note']}；「—」= 无数据，不等同于 0。")
    L.append("")
    return "\n".join(L)


def render_combined_md(date: str, rows: List[Dict[str, Any]],
                       sections: List[Dict[str, Any]],
                       prev: Optional[Dict[str, Any]],
                       llm_total: Dict[str, Any]) -> str:
    overview = render_overview_md(rows, date, prev, llm_total)
    return _combine_md(overview, [render_session_md(sec) for sec in sections])


def _combine_md(overview, rendered):
    heading = f"# 分场明细（共 {len(rendered)} 个主播）\n"
    return overview + "\n\n---\n\n" + heading + "".join(f"\n{text}\n\n---\n" for text in rendered)


# ================================================================ 落盘
def _safe_tag(tag: str) -> str:
    return re.sub(r"[\\/:*?\"<>|]", "_", tag)


def write_reports(data_dir: str, date: str, sections: List[Dict[str, Any]],
                  rows: List[Dict[str, Any]], prev: Optional[Dict[str, Any]],
                  out_dir: Optional[str] = None) -> Dict[str, str]:
    out_dir = out_dir or os.path.join(data_dir, f"reports_{date}")
    os.makedirs(out_dir, exist_ok=True)

    report_usage = merge_usage_summaries(s["llm"]["usage"] for s in sections if s["llm"]["enabled"])
    llm_total = {
        "calls": report_usage["calls"],
        "prompt_tokens": sum(s["llm"]["prompt_tokens"] for s in sections),
        "completion_tokens": sum(s["llm"]["completion_tokens"] for s in sections),
        "cost_yuan": report_usage["cost_cny"] if any(s["llm"]["enabled"] for s in sections) else 0.0,
        "usage": report_usage,
    }

    def write_md(name, content):
        path = os.path.join(out_dir, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return path

    overview = render_overview_md(rows, date, prev, llm_total)
    rendered = [render_session_md(sec) for sec in sections]
    combined_path = write_md(f"竞品监控日报_{date}.md", _combine_md(overview, rendered))
    per_paths = [write_md(f"{_safe_tag(sec['tag'])}_分场_{date}.md", text)
                 for sec, text in zip(sections, rendered)]

    rows_idx: Dict[str, Dict[str, Any]] = {}
    for s in sections:
        r = s["row"]
        rows_idx[r["tag"]] = {
            **r.get("_cmp", {}),
            **fields(r, ("anchor_name", "top_topic", "interaction_rate", "lottery_count", "concentration_level")),
            "concentration_warning": bool(r.get("concentration_warning")),
            "portrait_source": s.get("portrait_source"),
            "questions_source": (s.get("questions") or {}).get("source"),
        }
    index = {
        "date": date,
        "generated_at": int(time.time()),
        "llm_total": llm_total,
        "rows": rows_idx,
        "anchors": [{"tag": r["tag"], "anchor_name": r["anchor_name"]} for r in rows],
    }
    index_path = os.path.join(out_dir, f"report_index_{date}.json")
    with open(index_path, "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False, indent=2)

    return {"combined": combined_path, "index": index_path, "per": per_paths}


def _load_prev_index(data_dir: str, date: str, out_dir: Optional[str] = None
                     ) -> Optional[Dict[str, Any]]:
    """读前一天的 report_index（用于涨跌对比）；无则返回 None。"""
    try:
        d = datetime.strptime(date, "%Y-%m-%d")
        prev_date = (d.timestamp() - 86400)
        prev_date = datetime.fromtimestamp(prev_date).strftime("%Y-%m-%d")
    except Exception:
        return None
    for directory in dict.fromkeys((out_dir, os.path.join(data_dir, f"reports_{prev_date}"))):
        if directory and (idx := _load_json(os.path.join(directory, f"report_index_{prev_date}.json"))):
            return idx
    return None


def _portrait_index(path):
    """同一对标签和房间只需最后一条。保留行号，以便无标签记录也参与时间排序。"""
    latest = {}
    for line, row in enumerate(report_utils.iter_jsonl(path)):
        if not isinstance(row, dict):
            continue
        value = row.get("portrait")
        if not isinstance(value, dict):
            if "interest_topics" not in row:
                continue
            value = row  # 兼容裸画像
        key = str(row.get("room_tag") or ""), str(row.get("room_id") or "")
        latest[key] = line, value
    return latest


def _latest_portrait_in(path: str, tag: Optional[str] = None,
                        room_id: Optional[str] = None, *, cache=None) -> Optional[Dict[str, Any]]:
    index = report_utils.file_index(path, _portrait_index, cache)
    matches = (item for (label, room), item in index.items()
               if (not tag or not label or label == str(tag))
               and (not room_id or not room or room == str(room_id)))
    return max(matches, default=(-1, None))[1]


def load_portrait_for(bundle: Dict[str, Any], date: str, platform: str = "douyin",
                      portrait_dir: Optional[str] = None,
                      search_dirs: Optional[List[str]] = None, *, cache=None
                      ) -> Tuple[Optional[Dict[str, Any]], str]:
    """先查按房间独立文件，再按文件顺序依次尝试标签和 web_rid。"""
    tag = bundle["tag"]
    meta = _load_json(bundle.get("meta_path"))
    room_id = (meta or {}).get("web_rid")
    dirs = dict.fromkeys(d for d in [portrait_dir, *(search_dirs or [])] if d)

    if cache is None:
        cache = {}
    for d in dirs:
        path = os.path.join(d, f"portrait_{tag}_{date}.jsonl")
        if portrait := _latest_portrait_in(path, cache=cache):
            return portrait, f"画像(按房间) {os.path.basename(path)}"
    for d in dirs:
        for path in sorted(glob.glob(os.path.join(d, f"portrait_*{date}*.jsonl"))):
            portrait = _latest_portrait_in(path, tag=tag, cache=cache)
            if not portrait and room_id:
                portrait = _latest_portrait_in(path, room_id=room_id, cache=cache)
            if portrait:
                return portrait, f"画像 {os.path.basename(path)}"
    return None, "无（当天无该房间画像 → 话题/提问/情感走规则兜底）"


# ================================================================ CLI
def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s - %(levelname)s - %(message)s")
    ap = argparse.ArgumentParser(description="竞品监控日报（离线生成）")
    ap.add_argument("--dir", default="data", help="落盘目录（默认 data）")
    ap.add_argument("--date", default=time.strftime("%Y-%m-%d"))
    ap.add_argument("--platform", default="douyin")
    ap.add_argument("--tag", action="append", default=None,
                    help="只生成指定 tag（可重复）；缺省=当天全部")
    ap.add_argument("--out-dir", default=None, help="输出目录（默认 <dir>/reports_<date>）")
    ap.add_argument("--portrait-dir", default=None,
                    help="画像目录（默认与 --dir 同；离线 mock 时指向 mock 目录）")
    ap.add_argument("--llm", action="store_true",
                    help="启用 LLM 自动结论（每场一次，真实计费）")
    ap.add_argument("--config", default=None, help="LLM 配置（config.json 路径）")
    args = ap.parse_args(argv)

    bundles = discover_bundles(args.dir, args.date, args.platform, args.tag)
    if not bundles:
        logger.error("目录 %s 下找不到 %s 在 %s 的任何场次数据", args.dir, args.platform, args.date)
    # 空日报复用写出流程，不装配模型，历史索引沿用默认目录。
    llm = build_llm_summarizer(args.llm, args.config) if bundles else None
    sections = []
    portraits = {}  # 仅当前日报复用文件索引，下一次运行会读取新增画像。
    for b in bundles:
        try:
            portrait, pnote = load_portrait_for(
                b, args.date, args.platform, args.portrait_dir, [args.dir], cache=portraits)
            logger.info("[%s] %s", b.get("tag"), pnote)
            sections.append(build_session_section(b, llm, portrait, pnote))
        except Exception as e:  # noqa: BLE001
            logger.exception("装配 %s 分场失败：%s", b.get("tag"), e)
    sections.sort(key=lambda s: (s["row"]["online_peak"] or 0), reverse=True)
    rows = [s["row"] for s in sections]

    prev = _load_prev_index(args.dir, args.date, args.out_dir if bundles else None)
    out = write_reports(args.dir, args.date, sections, rows, prev, args.out_dir)
    if bundles:
        logger.info("已生成总览：%s", out["combined"])
        logger.info("分场 %d 份：%s", len(out["per"]), out["index"])
        logger.info("LLM：%s", "启用（每场一次）" if llm.enabled else "未启用（零费用）")
    else:
        logger.info("已生成空报告：%s", out["combined"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
