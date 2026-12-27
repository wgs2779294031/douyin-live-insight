# -*- coding: utf-8 -*-
"""以名册和近七天数据生成单文件 dashboard.html。浏览器离线展示，不依赖常驻服务。

原始弹幕和用户标识不进入看板。在线序列按分钟抽样，默认由独立版监控退出时重算。
"""
from __future__ import annotations

import json
import os
import sys
import time
from collections import defaultdict, deque
from datetime import date as _date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT)]
from launch_all import ANCHORS  # noqa: E402  名册单一来源 (名, sec_uid, 中文标签)
from report_utils import CORE_EVENTS, fields, file_index, iter_jsonl as _rows, read_json  # noqa: E402

DATA = ROOT / "data"
OUT = DATA / "dashboard.html"
DAYS = 7
TYPE_LABELS = CORE_EVENTS.copy()


# ---------------------------------------------------------------- 基础工具
def iter_jsonl(path: Path):
    """容错读 jsonl：坏行/半行直接跳过。"""
    try:
        yield from _rows(path, errors="replace")
    except OSError:
        return


def last_jsonl(path: Path) -> Optional[Dict[str, Any]]:
    """取 jsonl 最后一行（画像/探测记录都是全量快照）。"""
    tail = deque(iter_jsonl(path), maxlen=1)
    return tail[0] if tail else None


def dates_for(tag: str) -> List[str]:
    """该主播有数据的日期并集（danmu/portrait/stats 三类文件名里的日期）。"""
    dates = set()
    for prefix in ("danmu_douyin_%s_", "portrait_%s_", "stats_douyin_%s_"):
        for p in DATA.glob((prefix % tag) + "*.jsonl"):
            # 文件名尾部 8 位日期：..._2026-10-07
            tail = p.stem.rsplit("_", 1)[-1]
            if len(tail) == 10 and tail[4] == "-" and tail[7] == "-":
                dates.add(tail)
    floor = (_date.today() - timedelta(days=DAYS - 1)).isoformat()
    return sorted(d for d in dates if d >= floor)[-DAYS:]


def downsample(series: List[List[int]], per_minute: int = 1) -> List[List[int]]:
    """[[ts, v], ...] 抽稀：每 per_minute 秒桶保留最后一个点。"""
    if not series:
        return []
    bucket = int(per_minute) * 60
    out = []
    for ts, value in series:
        _sample(out, ts, value, bucket)
    return out


def _sample(series, ts, value, bucket=60):
    """只覆盖相邻同桶的最后一点，保留跨场或时间倒退的边界。"""
    start = ts // bucket * bucket
    if series and series[-1][0] == start:
        series[-1][1] = value
    else:
        series.append([start, value])


# ---------------------------------------------------------------- 单日加载
def _read_json(path: Path):
    return read_json(path, {}, skip_errors=(json.JSONDecodeError, OSError))


def _load_room_meta(tag: str) -> Dict[str, Any]:
    return _read_json(DATA / ("room_meta_douyin_%s.json" % tag))


def _room_id_of(meta: Dict[str, Any]) -> str:
    return str(meta.get("room_id") or "")


def _cold_index(path, room_ids=None):
    """按房间缓存摘要。联合查询按文件顺序共用一条时间线，同秒取后者。"""
    rooms = defaultdict(lambda: {"count": 0, "last_lines": []})
    latest = {}
    for row in iter_jsonl(path):
        if row.get("event") != "cold_start":
            continue
        room = str(row.get("room_id"))
        if room_ids is not None:
            if room not in room_ids:
                continue
            room = None
        summary = rooms[room]
        summary["count"] += 1
        ts = row.get("ts")
        if isinstance(ts, int) and ts >= latest.get(room, -1):
            latest[room] = ts
            lines = row.get("lines")
            if isinstance(lines, list):
                summary["last_lines"] = lines[:3]
    return rooms


def load_day(tag: str, day: str, meta: Dict[str, Any],
             room_ids: set, *, cold_cache=None) -> Optional[Dict[str, Any]]:
    """汇总某主播某天的：弹幕统计 / 人气时序 / 画像 / 冷场。"""
    d = dict.fromkeys(("danmu", "stats", "portrait", "cold"))

    # ---- danmu：按 type 计数 + 首末条（时长） ----
    p = DATA / ("danmu_douyin_%s_%s.jsonl" % (tag, day))
    if p.exists():
        counts = dict.fromkeys(TYPE_LABELS, 0)
        first_ts = last_ts = None
        for rec in iter_jsonl(p):
            t = rec.get("type")
            if t in counts:
                counts[t] += 1
            if isinstance(ts := rec.get("ts"), int):
                if first_ts is None:
                    first_ts = ts
                last_ts = ts
        counts["total"] = sum(counts.values())
        duration_min = None
        if first_ts and last_ts and last_ts >= first_ts:
            duration_min = max(1, round((last_ts - first_ts) / 60))
        d["danmu"] = {"counts": counts, "first_ts": first_ts,
                      "last_ts": last_ts, "duration_min": duration_min}

    # ---- stats：online 抽稀时序 + 峰值 + total_pv ----
    p = DATA / ("stats_douyin_%s_%s.jsonl" % (tag, day))
    if p.exists():
        series: List[List[int]] = []
        peak = 0
        total_pv = None
        for rec in iter_jsonl(p):
            kind = rec.get("type")
            ts, online, pv = rec.get("ts"), rec.get("online"), rec.get("total_pv")
            if kind == "room_stats" and isinstance(online, int) and isinstance(ts, int):
                _sample(series, ts, online)
                peak = max(peak, online)
            elif kind == "room_user_seq" and isinstance(pv, int):
                total_pv = max(total_pv or 0, pv)
        d["stats"] = {"online_series": series, "online_peak": peak, "total_pv": total_pv}

    # ---- portrait：最后一行 = 全量快照 ----
    p = DATA / ("portrait_%s_%s.jsonl" % (tag, day))
    if p.exists():
        last = last_jsonl(p)
        if last and isinstance(last.get("portrait"), dict):
            d["portrait"] = last["portrait"]

    # ---- coldline：按天文件，room_id 区分主播 ----
    p = DATA / ("coldline_%s.jsonl" % day)
    if p.exists() and room_ids:
        if len(room_ids) == 1:
            cold = file_index(p, _cold_index, cold_cache).get(next(iter(room_ids)))
        else:
            cold = _cold_index(p, room_ids).get(None)
        if cold:
            d["cold"] = {"count": cold["count"], "last_lines": list(map(str, cold["last_lines"]))}

    if d["danmu"]:
        d["meta"] = fields(meta, ("title", "web_rid", "start_time", "anchor_name"))
    return d if any(d.values()) else None


def load_status(tag: str) -> Dict[str, Any]:
    """watch_<tag>.jsonl 最后一条含 fans/nick 的记录 → 在播状态。"""
    st = {"is_live": None, "nick": None, "fans": None, "title": None}
    p = DATA / ("watch_%s.jsonl" % tag)
    for rec in iter_jsonl(p):
        if not rec.get("error"):
            st.update({k: rec[k] for k in st if rec.get(k) is not None})
    return st


def load_llm_days(days: List[str]) -> Dict[str, Any]:
    """llm_budget_<date>.json → {date: {total, budget}}（全局，不分主播）。"""
    budgets = ((day, _read_json(DATA / f"llm_budget_{day}.json")) for day in days)
    return {day: {"total": budget["total"], "budget": budget.get("budget", 0)}
            for day, budget in budgets if isinstance(budget, dict) and "total" in budget}


# ---------------------------------------------------------------- 汇总
def build_payload() -> Dict[str, Any]:
    anchors: List[Dict[str, Any]] = []
    all_dates, cold_cache = set(), {}
    for _, _, tag in ANCHORS:
        meta = _load_room_meta(tag)
        room_ids = {_room_id_of(meta)} - {""}
        days = dates_for(tag)
        all_dates.update(days)
        days_data, overview = {}, []
        for day in days:
            sample = load_day(tag, day, meta, room_ids, cold_cache=cold_cache)
            if not sample:
                continue
            days_data[day] = sample
            dm, stats = sample.get("danmu"), sample.get("stats") or {}
            if dm:
                overview.append({
                    "date": day,
                    **{key: dm["counts"].get(key, 0) for key in ("total", *TYPE_LABELS)},
                    "duration_min": dm.get("duration_min"),
                    "online_peak": stats.get("online_peak") or 0,
                    "total_pv": stats.get("total_pv"),
                    "cold_count": (sample.get("cold") or {}).get("count", 0),
                })
        if days_data:
            anchors.append({"tag": tag, "status": load_status(tag), "dates": days,
                            "overview": overview, "days_data": days_data})
    days_sorted = sorted(all_dates)[-DAYS:]
    return {
        "generated_at": time.strftime("%Y-%m-%d %H:%M"),
        "days": days_sorted,
        "llm": load_llm_days(days_sorted),
        "anchors": anchors,
    }


# ---------------------------------------------------------------- HTML
_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta http-equiv="refresh" content="60">
<title>竞品直播监控看板</title>
<style>
:root { --bg:#f5f6f8; --card:#ffffff; --line:#e3e6ea; --txt:#24292f; --sub:#6a737d;
        --red:#d73a49; --blue:#0366d6; --green:#22863a; }
* { box-sizing:border-box; margin:0; padding:0; }
body { font-family:"Microsoft YaHei",system-ui,sans-serif; background:var(--bg);
       color:var(--txt); font-size:14px; padding:16px; }
.topbar { display:flex; justify-content:space-between; align-items:baseline;
          flex-wrap:wrap; gap:8px; margin-bottom:12px; }
.topbar h1 { font-size:20px; }
.topbar .hint { color:var(--sub); font-size:12px; }
.llmbar { color:var(--sub); font-size:12px; }
.tabs { display:flex; flex-wrap:wrap; gap:8px; margin-bottom:12px; }
.tab { padding:8px 14px; background:var(--card); border:1px solid var(--line);
       border-radius:8px; cursor:pointer; user-select:none; }
.tab.active { border-color:var(--blue); color:var(--blue); font-weight:bold; }
.dot { display:inline-block; width:8px; height:8px; border-radius:50%;
       margin-right:6px; background:#c0c4cc; }
.dot.live { background:var(--red); }
.daybar { display:flex; flex-wrap:wrap; gap:6px; margin-bottom:12px; align-items:center; }
.daybtn { padding:5px 10px; background:var(--card); border:1px solid var(--line);
          border-radius:6px; cursor:pointer; font-size:12px; }
.daybtn.active { background:var(--blue); color:#fff; border-color:var(--blue); }
.panel { background:var(--card); border:1px solid var(--line); border-radius:10px;
         padding:16px; margin-bottom:14px; }
.panel h2 { font-size:15px; margin-bottom:10px; }
.cards { display:flex; flex-wrap:wrap; gap:10px; margin-bottom:14px; }
.kpi { flex:1 1 120px; background:var(--bg); border-radius:8px; padding:10px 12px; }
.kpi .v { font-size:22px; font-weight:bold; }
.kpi .k { color:var(--sub); font-size:12px; margin-top:2px; }
.tagline { color:var(--sub); font-size:12px; margin-bottom:10px; }
table { width:100%; border-collapse:collapse; font-size:13px; }
th,td { border-bottom:1px solid var(--line); padding:6px 8px; text-align:left;
        vertical-align:top; }
th { color:var(--sub); font-weight:normal; white-space:nowrap; }
.chips { display:flex; flex-wrap:wrap; gap:6px; margin:6px 0; }
.chip { background:#eef3fb; color:var(--blue); border-radius:12px;
        padding:2px 10px; font-size:12px; }
.muted { color:var(--sub); }
.empty { color:var(--sub); text-align:center; padding:24px 0; }
.coldline { background:#fff8e6; border-radius:6px; padding:8px 10px;
            margin-top:6px; font-size:13px; }
.coldline li { margin-left:18px; }
.overview table td, .overview table th { text-align:right; }
.overview table td:first-child, .overview table th:first-child { text-align:left; }
</style>
</head>
<body>
<div class="topbar">
  <h1>竞品直播监控看板</h1>
  <span class="hint" id="gen"></span>
  <span class="llmbar" id="llm"></span>
</div>
<div class="tabs" id="tabs"></div>
<div id="content"></div>
<script>
const DATA = __PAYLOAD__;

const esc = s => String(s == null ? "" : s)
  .replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;")
  .replace(/"/g,"&quot;").replace(/'/g,"&#39;");
const fmt = n => (n == null ? "—" : Number(n).toLocaleString("zh-CN"));
const hm = ts => { const d = new Date(ts*1000);
  return d.getHours().toString().padStart(2,"0")+":"+d.getMinutes().toString().padStart(2,"0"); };

let curTab = 0, curDay = null, curMode = "day"; // day | overview

const compact = n => n >= 10000 ? (n / 10000).toFixed(1) + 'w' : n;

function tabLabel(a) {
  const {is_live, fans} = a.status;
  const count = fans == null ? '' : ' <span style="font-size:11px;color:#6a737d">'+compact(fans)+'粉</span>';
  return '<span class="dot'+(is_live?' live':'')+'"></span>'+esc(a.tag)+count;
}

// 60s meta refresh 会重置页面——交互状态存 localStorage，刷新后恢复
const SKEY = "wb_dash_state";
function saveState() {
  try { localStorage.setItem(SKEY, JSON.stringify(
    {t:curTab, d:curDay, m:curMode})); } catch(e) {}
}
function loadState() {
  try { const s = JSON.parse(localStorage.getItem(SKEY) || "null");
    if (s && typeof s.t === "number") return s; } catch(e) {}
  return null;
}

function renderTabs() {
  document.getElementById("tabs").innerHTML = DATA.anchors.map((a,i) =>
    '<div class="tab'+(i===curTab?' active':'')+'" onclick="pick('+i+')">'
    + tabLabel(a) + '</div>').join("");
}
function selectAnchor(index, day, mode) {
  curTab = index;
  const dates = DATA.anchors[index].dates;
  curDay = day && dates.indexOf(day) >= 0 ? day : (dates.length ? dates[dates.length-1] : null);
  curMode = mode === "overview" ? "overview" : "day";
}
function pick(i) { selectAnchor(i); saveState(); renderTabs(); renderContent(); }

function chart(width, height, content) {
  return '<svg viewBox="0 0 '+width+' '+height+'" style="width:100%;height:auto">'+content+'</svg>';
}

function lineSVG(series) {
  if (!series || series.length < 2) return '<div class="muted">人气数据不足，无法画折线</div>';
  const W=860,H=160,P=28;
  const x0=series[0][0], x1=series[series.length-1][0];
  const y1=series.reduce((max,[,v])=>Math.max(max,v),1);
  const px=t=>P+(t-x0)/Math.max(1,x1-x0)*(W-2*P);
  const py=v=>H-P-v/y1*(H-2*P);
  // 断档处标注下播/开播时刻（前段末点=下播，后段首点=开播）
  const mark=([t,v],label)=>'<text x="'+Math.max(P+22,Math.min(W-P-22,px(t)))+'" y="'+(py(v)-8)
    +'" font-size="10" fill="#6a737d" text-anchor="middle">'+label+' '+hm(t)+'</text>';
  // 相邻采样点间隔 > 5 分钟（正常每分钟 1 点）= 场次断档：两场直播之间未采样，
  // 断开不连线，避免画出「人慢慢走光」的假斜线
  const GAP=300;
  let lines="", marks="", start=0;
  for(let i=1;i<=series.length;i++){
    if(i<series.length && series[i][0]-series[i-1][0]<=GAP) continue;
    if(i-start>1){
      const points=series.slice(start,i).map(([t,v])=>px(t).toFixed(1)+","+py(v).toFixed(1));
      lines+='<polyline points="'+points.join(" ")+'" fill="none" stroke="#0366d6" stroke-width="2"/>';
    }
    if(i<series.length) marks+=mark(series[i-1],"下播")+mark(series[i],"开播");
    start=i;
  }
  let grid="";
  for(let i=0;i<=2;i++){const v=Math.round(y1*i/2);
    grid+='<line x1="'+P+'" y1="'+py(v)+'" x2="'+(W-P)+'" y2="'+py(v)
      +'" stroke="#e3e6ea"/><text x="4" y="'+(py(v)+4)
      +'" font-size="10" fill="#6a737d">'+v+'</text>';}
  return chart(W,H,grid+lines+marks
    +'<text x="'+P+'" y="'+(H-6)+'" font-size="10" fill="#6a737d">'+hm(x0)+'</text>'
    +'<text x="'+(W-P-30)+'" y="'+(H-6)+'" font-size="10" fill="#6a737d">'+hm(x1)+'</text>');
}

function barSVG(rows, key, label) {
  const vals = rows.map(r=>r[key]||0);
  if (!vals.some(v=>v>0)) return '<span class="muted">无数据</span>';
  const W=860,H=110,P=30,max=Math.max(1,...vals);
  const bw=(W-2*P)/rows.length;
  let s='';
  rows.forEach((r,i)=>{
    const v=vals[i], h=(H-2*P)*v/max;
    s+='<rect x="'+(P+i*bw+bw*0.15)+'" y="'+(H-P-h)+'" width="'+(bw*0.7)
      +'" height="'+Math.max(1,h)+'" fill="#0366d6" rx="2"/>'
      +'<text x="'+(P+i*bw+bw/2)+'" y="'+(H-P+12)+'" font-size="9" '
      +'text-anchor="middle" fill="#6a737d">'+r.date.slice(5)+'</text>';
    if(v>0) s+='<text x="'+(P+i*bw+bw/2)+'" y="'+(H-P-h-4)
      +'" font-size="9" text-anchor="middle" fill="#24292f">'
      +compact(v)+'</text>';
  });
  return chart(W,H,'<text x="2" y="12" font-size="11" fill="#6a737d">'+label+'</text>'+s);
}

function panel(title, body) {
  return '<div class="panel"><h2>'+title+'</h2>'+body+'</div>';
}
function list(items) {
  return '<ul>'+items.map(x=>'<li>'+esc(x)+'</li>').join('')+'</ul>';
}

function table(rows, columns) {
  const header = columns.map(([name])=>'<th>'+name+'</th>').join('');
  const body = rows.map(row=>{
    const cells = columns.map(([,key,format=fmt])=>'<td>'+format(row[key])+'</td>');
    return '<tr>'+cells.join('')+'</tr>';
  });
  return '<table><tr>'+header+'</tr>'+body.join('')+'</table>';
}

function portraitBlock(p) {
  if (!p) return '<div class="muted">该日无画像数据</div>';
  const missing = '<span class="muted">—</span>';
  const {question_topics: questions, sentiment, activity_layers, consumption_intent: intent} = p;
  const topics = p.interest_topics || [], cons = intent || {};
  const chips = topics.length
    ? '<div class="chips">'+topics.map(x=>'<span class="chip">'+esc(x)+'</span>').join('')+'</div>'
    : missing;
  const ranked = (questions || []).sort((a,b)=>(b.count||0)-(a.count||0)).slice(0,10);
  const answers = ranked.length ? table(ranked, [
    ['主题','topic',esc], ['次数','count'], ['示例原句','examples',v=>esc((v||[]).slice(0,2).join(" / "))]
  ]) : '<span class="muted">该日未提取到提问主题</span>';
  const pct = key => Math.round(((sentiment||{})[key]||0)*100)+'%';
  const layers = activity_layers || {};
  const layer = key => layers[key] == null ? '—' : layers[key];
  const section = (title,body,margin=10) =>
    '<div class="tagline" style="margin-top:'+margin+'px">'+title+'</div>'+body;
  return panel('观众画像（LLM 快照）',
    '<div class="tagline">兴趣主题</div>'+chips
    +section('情绪分布','<span>好评 '+pct('positive')+' · 中性 '+pct('neutral')+' · 负面 '+pct('negative')+'</span>')
    +section('消费意向','<span>'+(cons.level?esc(cons.level):'—')
      +((cons.keywords&&cons.keywords.length)?'：'+esc(cons.keywords.join("、")):'')+'</span>')
    +section('活跃分层','<span>高 '+layer('high')+' / 中 '+layer('mid')+' / 低 '+layer('low')+'</span>')
    +section('给主播的建议',p.suggestions&&p.suggestions.length ? list(p.suggestions) : missing)
    +section('提问聚类 Top10',answers,12));
}

function coldBlock(c) {
  if (!c) return panel('冷场记录','<span class="muted">该日无冷场触发</span>');
  const lines=c.last_lines&&c.last_lines.length
    ? '<div class="coldline"><b>最近一次冷场台词：</b>'+list(c.last_lines)+'</div>' : '';
  return panel('冷场记录','<p>触发 <b>'+c.count+'</b> 次</p>'+lines);
}

function kpi(v,k) { return '<div class="kpi"><div class="v">'+v+'</div><div class="k">'+k+'</div></div>'; }

function dayView(a, day) {
  const dd = a.days_data[day];
  if (!dd) return '<div class="panel"><div class="empty">'+esc(day)+' 无采集数据（未开播或未采到）</div></div>';
  const dm = dd.danmu||{}, st = dd.stats||{}, c = dm.counts||{};
  const meta = dd.meta||{};
  const title = meta.title ? esc(meta.title) : '<span class="muted">—</span>';
  const tagline = '<div class="tagline">直播标题：'+title
    +(meta.start_time?' · 开播 '+esc(String(meta.start_time)):'')
    +(dm.duration_min?' · 采集时长 '+dm.duration_min+' 分钟':'')+'</div>';
  const cards = [['弹幕总条数',c.total||0],['发言',c.danmaku||0],['点赞',c.like||0],['礼物',c.gift||0],
    ['在线峰值',st.online_peak||0],['累计观看',st.total_pv]].map(([name,v])=>kpi(fmt(v),name)).join('');
  return panel(esc(day)+' 场次', tagline+'<div class="cards">'+cards+'</div>')
    +panel('在线人数走势（每分钟 1 点）',lineSVG(st.online_series))
    +portraitBlock(dd.portrait)+coldBlock(dd.cold);
}

function overviewView(a) {
  const rows = a.overview;
  if (!rows || !rows.length)
    return '<div class="panel"><div class="empty">近 7 天无场次数据</div></div>';
  const columns = [['日期','date',esc],['弹幕总数','total'],['发言','danmaku'],['点赞','like'],['礼物','gift'],
    ['时长','duration_min',v=>v!=null?v+' 分':'—'],['在线峰值','online_peak'],['累计观看','total_pv'],['冷场次数','cold_count']];
  return '<div class="panel overview"><h2>近 7 天场次对比</h2>'+table(rows,columns)+'</div>'
    +panel('弹幕总量对比',barSVG(rows,"total","每日弹幕总条数"))
    +panel('直播时长对比',barSVG(rows,"duration_min","每日采集时长（分钟）"))
    +panel('在线峰值对比',barSVG(rows,"online_peak","每日在线人数峰值"));
}

function renderContent() {
  const a = DATA.anchors[curTab];
  let html = '';
  const st = a.status;
  html += '<div class="panel"><div class="tagline">当前状态：<b>'
    +(st.is_live===true?'<span style="color:#d73a49">● 直播中</span>'
      :st.is_live===false?'○ 未开播':'— 未知')
    +'</b>'+(st.nick?' · 抖音昵称 '+esc(st.nick):'')
    +(st.fans!=null?' · 粉丝 '+fmt(st.fans):'')+'</div></div>';
  if (curMode === "overview") {
    html += overviewView(a);
  } else if (!a.dates.length) {
    html += '<div class="panel"><div class="empty">近 7 天无数据</div></div>';
  } else {
    html += '<div class="daybar">'
      + a.dates.map(d=>'<div class="daybtn'+(d===curDay?' active':'')
        +'" onclick="pickDay(\\''+d+'\\')">'+d+'</div>').join('')
      + '<div class="daybtn" onclick="pickOverview()">近 7 天总览</div></div>';
    html += dayView(a, curDay);
  }
  document.getElementById("content").innerHTML = html;
}
function pickDay(d) { curDay = d; curMode = "day"; saveState(); renderContent(); }
function pickOverview() { curMode = "overview"; saveState(); renderContent(); }

(function init() {
  document.getElementById("gen").textContent =
    "数据生成于 " + DATA.generated_at + " · 下播后自动更新 · 页面每 60 秒自刷";
  const llm = DATA.llm || {};
  const days = Object.keys(llm).sort();
  if (days.length) {
    const parts = days.map(d=>d.slice(5)+": "+fmt(llm[d].total)
      +(llm[d].budget?" / "+fmt(llm[d].budget):"")+" tok");
    document.getElementById("llm").textContent = "LLM 账（7 天）：" + parts.join(" · ");
  }
  const sv = loadState();
  if (!DATA.anchors.length) {
    renderTabs();
    document.getElementById("content").innerHTML =
      '<div class="panel"><div class="empty">近 7 天无任何主播开播数据</div></div>';
    return;
  }
  if (sv && sv.t < DATA.anchors.length) selectAnchor(sv.t, sv.d, sv.m);
  else selectAnchor(0);
  renderTabs(); renderContent();
})();
</script>
</body>
</html>
"""


def render_html(payload: Dict[str, Any]) -> str:
    js = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    # 防止数据里的 </script> 提前闭合脚本标签
    js = js.replace("</", "<\\/")
    return _HTML_TEMPLATE.replace("__PAYLOAD__", js)


def _write_html(path: Path, html: str) -> None:
    tmp = path.with_suffix(".html.tmp")
    tmp.write_text(html, encoding="utf-8")
    os.replace(tmp, path)  # 原子覆盖：并发生成/打开中 F5 都安全


def _sync_desktop(html: str) -> Optional[Path]:
    """只同步已有的桌面副本，不主动创建。"""
    try:
        desk = Path(os.environ.get("USERPROFILE", "")) / "Desktop" / "dashboard.html"
        if desk.exists():
            _write_html(desk, html)
            return desk
    except OSError:
        return None
    return None


def build() -> Path:
    html = render_html(build_payload())
    DATA.mkdir(parents=True, exist_ok=True)
    _write_html(OUT, html)
    _sync_desktop(html)
    return OUT


def main() -> int:
    try:
        out = build()
        print("[看板] 已生成 %s（%.1f KB）" % (out, out.stat().st_size / 1024))
        return 0
    except Exception as e:  # 看板失败绝不拖垮监控
        print("[看板] 生成失败：%s" % e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
