# -*- coding: utf-8 -*-
"""直播辅助实时看板 · Web 服务（SSE，方案见 docs/直播辅助看板_SSE方案.md）。

架构（采集/分析进程零改动）：
    采集/分析进程照旧逐行落盘 data/*.jsonl
        ↓ 本服务只读 tail（1s 定时轮询 offset，绝不写、不用 fs.watch）
    广播器 1s 生成一帧快照（所有 SSE 连接共享，只序列化一次）
        ↓ 前端 EventSource 订阅 /api/sse
    Web 前端（web/dist 或 scripts/assist_board.html）

数据源（全部只读）：
    danmu_douyin_<tag>_<date>.jsonl   弹幕流（danmaku/enter/like/gift）
    stats_douyin_<tag>_<date>.jsonl   在线人数(room_stats)/累计观看(room_user_seq)
    portrait_<tag>_<date>.jsonl       LLM 画像快照（取最后一行 portrait）
    coldline_<date>.jsonl             冷场事件（多主播共文件，按 room_id 归 tag）
    watch_<tag>.jsonl                 开播探测（live_status/is_live，无日期按文件尾）

鉴权（2026-10-22 起必须）：
    除 /api/login、/api/health、静态资源外，全部要 Cookie 里的签名 token。
    ★ 绝不做「源 IP=127.0.0.1 免登录」：frp 的入站在本机看全是 127.0.0.1，
      任何本地豁免等于全公网豁免。

用法：
    python scripts/assist_board_server.py [--port 8765] [--bind 127.0.0.1]
        [--data <dir>] [--date YYYY-MM-DD]   # 不传 --date = 跟随今天（跨天自动切）
"""
import argparse
from contextlib import suppress
import glob
import json
import logging
import mimetypes
import os
from pathlib import Path
from operator import methodcaller
import re
import socket
import sys
import threading
import time
from functools import lru_cache, partialmethod, wraps
from collections import Counter, deque, namedtuple
from datetime import datetime
from http.server import ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import anchor_manager as anchors_mgr            # noqa: E402
import anchor_roster as roster_mod              # noqa: E402
import board_alert                              # noqa: E402
import board_auth as auth                       # noqa: E402
import board_broadcast as broadcast             # noqa: E402
import board_llm                                # noqa: E402
import board_review as review                   # noqa: E402
import dashboard                               # noqa: E402
import llm_pricing                              # noqa: E402
from backfill_tasks import TaskStore, TaskError  # noqa: E402
from scripts.local_agent_roster import registration_guard  # noqa: E402
from record_io import observed_by  # noqa: E402
from report_utils import read_json  # noqa: E402
from watch_anchor_live import classify_env_failure, is_confirmed_offline  # noqa: E402

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DATA = os.path.join(REPO_ROOT, "data")
DEFAULT_HTML = os.path.join(REPO_ROOT, "scripts", "assist_board.html")
DEFAULT_DIST = os.path.join(REPO_ROOT, "web", "dist")
BOARD_VERSION = "3.8.0-web1"

POLL_INTERVAL = 1.0     # 文件轮询周期（秒）
SSE_INTERVAL = 1.0      # SSE 推送粒度（秒）
PING_EVERY = 15         # 每 N 帧插一个 ping 保活
COLD_ACTIVE_WINDOW = 180    # cold_start 落盘后 N 秒内视为「冷场中」
LIVE_SILENCE_WINDOW = 600   # 无 watch 文件时，stats/danmu 近 N 秒有活动视为开播
RATE_WINDOW_MIN = 5         # 弹幕流速 = 最近 N 分钟均值
RECENT_FEED = 60            # 单 tag 保留条数（快照里带）
ONLINE_SERIES_SEC = 180     # 在线人数序列保留窗口
MAX_FILE_BYTES = 30 * 1024 * 1024   # 新接入文件过大时只读尾部
FEED_BURST = 500            # 单帧最多携带的新增弹幕（防突发刷屏把 payload 撑爆）

_LIKE_RE = re.compile(r"点(?:了)?(\d+)个赞")
_RE_DATED = review.DATED_FILE
_RE_WATCH = re.compile(r"^watch_(.+)\.jsonl$")
_RE_DATE = dashboard.DATE_RE

PUBLIC_PATHS = {"/api/login", "/api/health"}
STATIC_PREFIXES = ("/assets/",)
_FeedItem = namedtuple("_FeedItem", "tag seq ts uname text gift")


def api_path(path):
    return path.startswith("/api/") or path in ("/snapshot", "/sse")


def static_path(path):
    return path.startswith(STATIC_PREFIXES) or path == "/favicon.ico"


def _minute(ts):
    return datetime.fromtimestamp(ts).strftime("%H:%M")


class TagState:
    """单个主播 tag 的内存态（当前场次口径，文件按天切名自动跟随）。"""

    def __init__(self, tag):
        self.tag = tag
        self.totals = {"danmaku": 0, "enter": 0, "like": 0, "gift": 0}
        # permin 的 key 用「epoch 分钟」而不是 "HH:MM" 字符串：
        # 字符串跨零点比较 ("23:59" >= "00:05" 为 False) 会把昨天的分钟
        # 当成未来的，导致 rate_per_min 归零。输出时再格式化。
        self.permin = Counter()             # epoch_minute -> int 弹幕条数
        self.recent_danmaku = deque(maxlen=RECENT_FEED)
        self.online = None                  # 最新在线人数
        self.total_pv = None                # 最新累计观看
        self.online_series = deque()        # (ts, online)，滚动裁剪
        self.portrait = None                # 最后一行 portrait 整体
        self.cold = None                    # 最新 cold_start 事件
        self.watch_last = None              # watch_<tag>.jsonl 最后一行
        self.last_activity_ts = 0           # 最近一条弹幕/统计，供探测异常时判断是否在播
        self.room_id = None                 # 最近出现的 room_id
        self.last_ts = 0                    # 任一数据源最新落盘时间

    # ---- danmu ----
    def add_danmu(self, ev, seq=0):
        t = ev.get("type")
        ts = ev.get("ts") or int(time.time())
        text = ev.get("text") or ""
        self.room_id = ev.get("room_id") or self.room_id
        self._activity(ts)
        if t == "like":
            m = _LIKE_RE.search(text)
            self.totals["like"] += int(m.group(1)) if m else 1
        elif t == "enter":
            self.totals["enter"] += 1
        elif t in ("danmaku", "gift"):
            self.totals[t] += 1
            item = {"seq": seq, "ts": ts, "type": t, "uname": ev.get("uname") or "匿名", "text": text}
            if t == "gift":
                item["gift"] = True
            else:
                self.permin[int(ts) // 60] += 1
            self.recent_danmaku.append(item)

    # ---- stats ----
    def add_stats(self, ev):
        ts = ev.get("ts") or int(time.time())
        online = ev.get("online")
        if online is not None:
            self.online = online
            self.online_series.append((ts, online))
            cut = ts - ONLINE_SERIES_SEC
            while self.online_series and self.online_series[0][0] < cut:
                self.online_series.popleft()
        if ev.get("type") == "room_user_seq" and ev.get("total_pv") is not None:
            self.total_pv = ev["total_pv"]
        self._activity(ts)

    def _activity(self, ts):
        self.last_ts = max(self.last_ts, ts)
        self.last_activity_ts = max(self.last_activity_ts, ts)

    # ---- portrait / coldline / watch ----
    def set_portrait(self, ev):
        if isinstance(ev.get("portrait"), dict):
            self.portrait = ev["portrait"]
            self.last_ts = max(self.last_ts, ev.get("ts") or 0)

    def set_cold(self, ev):
        self.cold = {"ts": ev.get("ts"), "lines": ev.get("lines") or [],
                     "anchor_used": ev.get("anchor_used")}
        self.last_ts = max(self.last_ts, ev.get("ts") or 0)

    def set_watch(self, ev):
        self.watch_last = ev

    # ---- 派生指标 ----
    def rate_per_min(self, now_ts):
        """弹幕流速：最近 RATE_WINDOW_MIN 分钟均值（条/分）。"""
        if not self.permin:
            return 0
        cutoff = int(now_ts - RATE_WINDOW_MIN * 60) // 60
        return int(sum(v for k, v in self.permin.items() if k >= cutoff) / RATE_WINDOW_MIN)

    def _probe_state(self, now_ts):
        w = self.watch_last
        if w is None:
            return "missing"
        ts = w.get("ts")
        if not observed_by(ts, now_ts):
            return "error"
        if now_ts - ts > 300:
            return "stale"
        if classify_env_failure(w) is not None or w.get("api_code") not in (None, 0):
            return "error"
        if w.get("is_live") is True and w.get("web_rid"):
            return "live"
        return "offline" if is_confirmed_offline(w) else "error"

    def live_status(self, now_ts, probe_state=None):
        """保留二元组兼容旧消费者，未知状态由理由及 snapshot.probe_state 区分。"""
        state = probe_state or self._probe_state(now_ts)
        if state in ("live", "offline"):
            return state == "live", "watch探测"
        if self.last_activity_ts and 0 <= now_ts - self.last_activity_ts <= LIVE_SILENCE_WINDOW:
            return True, "数据流活动"
        return False, {"error": "探测异常，状态未知", "stale": "探测已过期，状态未知",
                       "missing": "尚无探测，状态未知"}[state]

    def cold_state(self, now_ts):
        if not self.cold or not self.cold.get("ts"):
            return {"state": "normal", "ts": None, "lines": []}
        dt = now_ts - self.cold["ts"]
        return {"state": "cold" if 0 <= dt <= COLD_ACTIVE_WINDOW else "normal",
                "ts": self.cold["ts"], "lines": self.cold["lines"]}

    def snapshot(self, now_ts):
        permin = sorted(self.permin)[-60:]
        p = self.portrait or {}
        questions = sorted(p.get("question_topics") or [], key=lambda q: -(q.get("count") or 0))[:5]
        # 数据停滞（2026-10-21 语义修正）：watch 探测新鲜且明确 is_live=False
        # 时，数据流停 = 主播正常下播，**不是**采集问题（此前误报黄字警告）。
        # 只有「watch 说在播但没数据」或「watch 与数据一起陈旧」才算采集异常。
        probe_state = self._probe_state(now_ts)
        age = now_ts - self.last_ts if self.last_ts else None
        return {
            "tag": self.tag,
            "room_id": self.room_id,
            "live": list(self.live_status(now_ts, probe_state)),
            "probe_state": probe_state,
            "probe_hint": {"error": "最近一次开播探测失败", "stale": "开播探测已过期",
                           "missing": "尚未收到开播探测"}.get(probe_state),
            "stale": age is not None and age > LIVE_SILENCE_WINDOW and probe_state != "offline",
            "data_age": age,
            "online": self.online,
            "total_pv": self.total_pv,
            "online_series": list(self.online_series),
            "rate_per_min": self.rate_per_min(now_ts),
            "permin": [{"minute": _minute(k * 60), "danmaku": self.permin[k]}
                       for k in permin],
            "totals": dict(self.totals),
            "cold": self.cold_state(now_ts),
            "portrait_ts": p.get("portrait_ts"),
            "questions": questions,
            "suggestions": p.get("suggestions") or [],
            "consumption_intent": p.get("consumption_intent"),
            "activity_layers": p.get("activity_layers"),
            "recent_danmaku": list(self.recent_danmaku),
            "last_ts": self.last_ts,
        }


class Store:
    """只读 tail 引擎 + 聚合状态（线程安全）。"""

    def __init__(self, data_dir, date_str=None, roster_path=None):
        """:param date_str: 固定日期（回放）；None = 跟随今天，跨天自动切换。

        2026-10-22 修：此前 --date 默认取启动当天并固化，过零点后看板仍在
        读昨天的文件，第二天早上看不到当天数据。
        """
        self.data_dir = data_dir
        self.roster_path = roster_path
        self.fixed_date = date_str or None
        self.lock = threading.Lock()
        self.tags = {}              # tag -> TagState
        self.room2tag = {}          # room_id -> tag（coldline 多主播共文件归位用）
        self.pending_cold = {}      # room_id -> 最新 cold_start 事件（等 tag 映射就绪再归位）
        self.tailers = {}           # path -> (已读字节 offset, 残行)，跨日/截断时一起重置
        self.errors = deque(maxlen=20)
        self._seq = 0               # 弹幕全局序号（前端按 seq 去重）
        self._new_danmu = deque(maxlen=FEED_BURST)   # 待推送增量
        self._last_day = None

    # ---- 日期 ----
    def today(self):
        return self.fixed_date or datetime.now().strftime("%Y-%m-%d")

    # ---- 文件发现 ----
    def _scan_paths(self):
        d = self.data_dir
        day = self.today()
        if self._last_day not in (None, day):
            # 跨天：老日期的 tailer 不再增长，清掉省内存（tag 状态保留，
            # 因为主播可能跨零点连着播，清空会丢当前场次数据）。
            self.tailers = {p: cursor for p, cursor in self.tailers.items()
                            if p.endswith(f"_{day}.jsonl") or not review.DATE_SUFFIX.search(p)}
        self._last_day = day
        dated = glob.glob(os.path.join(d, f"*_{day}.jsonl"))
        watch = glob.glob(os.path.join(d, "watch_*.jsonl"))
        # 注意 _classify 返回 (None, None) 时元组本身为真值，必须按位判
        return {p for p in dated + watch if _classify(os.path.basename(p))[0]}

    # ---- 行分发 ----
    def _tag_state(self, tag):
        return self.tags.get(tag) or self.tags.setdefault(tag, TagState(tag))

    def _feed(self, path, raw):
        filename = os.path.basename(path)
        try:
            ev = json.loads(raw.decode("utf-8", errors="replace"))
        except Exception as e:
            self.errors.append(f"{filename}: 解析失败 {e}")
            return
        if not isinstance(ev, dict):    # 合法 JSON 但非对象（如裸字符串）→ 按坏行处理
            self.errors.append(f"{filename}: 非 dict 行，跳过")
            return
        kind, tag = _classify(filename)
        rid = ev.get("room_id")
        # Register the room, update its snapshot and enqueue any delta atomically.
        with self.lock:
            if kind == "watch":
                return self._tag_state(tag).set_watch(ev)
            if kind == "coldline":
                # coldline 的 web_rid 可能与 stats 平台 room_id 不同。
                # 写入者已有明确 tag 时直接归属，不必等待画像/弹幕映射。
                tag = str(ev.get("room_tag") or "").strip()
                if not tag:
                    # 旧记录没有 tag：先等 room→tag 映射，poll 末尾统一归位。
                    if rid:
                        self.pending_cold[rid] = ev
                    # ★ 2026-10-28：没有 room_id 的冷场行直接丢。离线 A/B 产物
                    # （coldline_compare_*.jsonl）就是这种行，收下会变成 room_None 占位 tab。
                    return
                self._tag_state(tag).set_cold(ev)
                if rid:
                    self.room2tag.setdefault(rid, tag)
                    self.pending_cold.pop(rid, None)
                return
            if tag is None:
                return
            if rid:
                self.room2tag.setdefault(rid, tag)
            state = self._tag_state(tag)
            if kind != "danmu":
                return state.add_stats(ev) if kind == "stats" else state.set_portrait(ev)
            self._seq += 1
            state.add_danmu(ev, self._seq)
            if ev.get("type") in ("danmaku", "gift"):
                item = state.recent_danmaku[-1]
                # 排队时只保留快照中的公开值。按最新名册过滤后才组装对外的字典。
                self._new_danmu.append(_FeedItem(tag, item["seq"], ev.get("ts") or int(time.time()),
                                                 item["uname"], item["text"], item.get("gift", False)))

    # ---- tail ----
    def poll(self):
        try:
            paths = self._scan_paths()
        except Exception as e:
            self.errors.append(f"扫描失败: {e}")
            return
        for path in sorted(paths):
            try:
                size = os.path.getsize(path)
            except OSError as e:
                self.errors.append(f"{os.path.basename(path)}: {e}")
                continue
            offset, partial = self.tailers.get(path, (0, b""))
            if path not in self.tailers and size > MAX_FILE_BYTES:  # 只关心当前场次，过大只看尾部
                with open(path, "rb") as f:
                    f.seek(size - MAX_FILE_BYTES)
                    f.readline()
                    offset = f.tell()
            if path not in self.tailers or size < offset:  # 文件被截断/轮换 → 跳到当前文件尾，避免重复计数
                offset, partial = min(size, offset), b""
                self.tailers[path] = (offset, partial)  # 必须写回，否则下轮会吞新行
            if size == offset:
                continue
            try:
                with open(path, "rb") as f:
                    f.seek(offset)
                    chunk = f.read(size - offset)
            except OSError as e:
                self.errors.append(f"{os.path.basename(path)}: {e}")
                continue
            lines = (partial + chunk).split(b"\n")
            self.tailers[path] = (size, lines.pop())    # 残行留到下轮
            for raw in lines:
                if raw.strip():
                    self._feed(path, raw)
        # pending 冷场事件归位：映射已就绪的进对应 tag，超过 1 小时仍未知的落占位 tag 兜底
        with self.lock:
            for rid, ev in list(self.pending_cold.items()):
                t = self.room2tag.get(rid)
                if t or (ev.get("ts") and time.time() - ev["ts"] > 3600):
                    self._tag_state(t or f"room_{rid}").set_cold(ev)
                    del self.pending_cold[rid]

    def poll_loop(self):
        while True:
            try:
                self.poll()
            except Exception as e:
                self.errors.append(f"poll 异常: {e}")
            time.sleep(POLL_INTERVAL)

    def _live_roster(self):
        """A live view may legitimately have no enabled anchors. Never reseed the roster."""
        if self.roster_path is None:
            return None, None
        try:
            with open(self.roster_path, encoding="utf-8-sig") as f:
                roster = json.load(f)
            entries = roster.get("anchors") if isinstance(roster, dict) else None
            if not isinstance(entries, list):
                raise ValueError("名册缺少 anchors 列表")
            flags = {}
            for entry in entries:
                if not isinstance(entry, dict) or not isinstance(entry.get("tag"), str):
                    raise ValueError("主播条目格式不正确")
                tag = entry["tag"].strip()
                active = entry.get("enabled", True)
                if not tag or tag in flags or not isinstance(active, bool):
                    raise ValueError("主播标签或启用状态不正确")
                flags[tag] = active
            return [tag for tag, active in flags.items() if active], None
        except (OSError, ValueError):
            return [], "主播名册读取失败，请检查 anchors.json 是否可读、格式是否正确。"

    def take_new_danmu(self):
        """取走本帧新增弹幕（广播器的 feed 通道）。"""
        with self.lock:
            if not self._new_danmu:
                return None
            pending, self._new_danmu = self._new_danmu, deque(maxlen=FEED_BURST)
        enabled, _ = self._live_roster()
        allowed = None if enabled is None else set(enabled)
        items = [row._asdict() for row in pending if allowed is None or row.tag in allowed]
        return {"items": items} if items else None

    def snapshot(self):
        now_ts = time.time()
        enabled, roster_error = self._live_roster()
        with self.lock:
            names = self.tags if enabled is None else enabled
            tags = [(self.tags.get(tag) or TagState(tag)).snapshot(now_ts) for tag in names]
        # 排序：开播的在前，再按最近活动
        tags.sort(key=lambda t: (not t["live"][0], -(t["last_ts"] or 0)))
        result = {"now_ts": now_ts, "date": self.today(), "data_dir": self.data_dir,
                  "tags": tags, "errors": list(self.errors), "version": BOARD_VERSION}
        if self.roster_path is not None:
            result["roster_error"] = roster_error
        return result


@lru_cache(maxsize=256)
def _classify(filename):
    """返回 (kind, tag或None)。kind ∈ danmu/stats/portrait/coldline/watch/None。"""
    if filename.startswith("coldline_compare_"):
        # 离线 A/B 对比产物（compare_coldline.py），不是线上事件 → 不进看板
        return None, None
    if filename.startswith("coldline_") and filename.endswith(".jsonl"):
        return "coldline", None
    if m := _RE_WATCH.match(filename):
        return "watch", m[1]
    if m := _RE_DATED.match(filename):
        return m[1].removesuffix("_douyin"), m[2]
    return None, None


# ---------------- HTTP ----------------

class RequestBodyError(ValueError):
    """Fixed public errors; never include request bytes or parser exceptions."""
    def __init__(self, code, message):
        self.code, self.message = code, message
        super().__init__(message)

def _roster_transaction(method):
    """所有名册写请求共用读改写锁，包含同请求中的运行时 LLM 闸门更新。"""
    @wraps(method)
    def serialized(self, *args, **kwargs):
        with roster_mod.transaction(getattr(self, "roster_path", None)):
            return method(self, *args, **kwargs)
    return serialized


class Handler(dashboard.BoardHTTPHandler):
    disconnects = (*dashboard.BoardHTTPHandler.disconnects, ConnectionAbortedError)
    max_json_body = 64 * 1024
    max_rejection_drain = 256 * 1024
    body_read_timeout = 2.0
    rejection_drain_timeout = 2.0
    roster_path = None
    store = None
    broadcaster = None
    auth_db = None
    users_path = auth.DEFAULT_USERS_PATH
    config_path = os.path.join(REPO_ROOT, "config.json")
    throttle = None
    html_path = DEFAULT_HTML
    dist_dir = None
    started_at = 0.0
    response_headers = {}
    require_dist = False

    server_version = "AssistBoard/" + BOARD_VERSION

    def log_message(self, fmt, *args):
        pass

    # ---- 基础输出 ----
    def _send(self, code, ctype, body, extra_headers=None):
        # Keep the original duplicate Cache-Control for fingerprinted assets.
        headers = [("Cache-Control", "no-store"), *(self.response_headers | (extra_headers or {})).items()]
        self._send_body(code, body, {"Content-Type": ctype}, headers)

    def _json(self, code, obj, extra_headers=None):
        self._send(code, "application/json; charset=utf-8",
                   json.dumps(obj, ensure_ascii=False), extra_headers)

    def _error(self, http_status, message="not found", **details):
        return self._json(http_status, {"error": message, **details})

    def _redirect(self, location):
        self._send(302, "text/plain; charset=utf-8", b"", {"Location": location})

    # ---- 鉴权 ----
    def _auth_user(self):
        return auth.user_from_headers(self.headers, self.auth_db)

    def _deny(self, path):
        # API 类路径（含历史 /snapshot、/sse）一律回 401 JSON，不重定向：
        # 前端和探活脚本要能区分「没权限」和「地址不存在」。
        if not api_path(path):
            return self._redirect("/login")
        respond = self._reject_json if self.command in ("POST", "PATCH", "DELETE") else self._json
        return respond(401, {"error": "auth required"})

    def _csrf_ok(self):
        """写接口的 Origin 校验（SameSite=Lax 之外的第二道）。

        2026-10-22 修：只比**主机名**，不比端口。原因是反代链路下
        浏览器发 `Origin: https://weiguoshen.cn:8443`，而 nginx 转给后端的
        Host 头可能是 `weiguoshen.cn`（`$host` 不带端口），逐字比会误判
        403「bad origin」——老大登录时就撞上了。同端口差异在我们的部署里
        由 nginx 保证，跨站仍然会被 hostname 差异挡住。
        """
        origin = self.headers.get("Origin")
        if not origin:
            return True     # 非浏览器客户端（curl / 脚本）
        o = urlparse(origin)
        if not o.hostname:
            return False
        candidates = (self.headers.get("Host"), self.headers.get("X-Forwarded-Host"))
        hosts = {urlparse("//" + raw.split(",")[0].strip()).hostname for raw in candidates if raw}
        return o.hostname.lower() in {host.lower() for host in hosts if host}

    def _declared_length(self):
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) > 1 or self.headers.get("Transfer-Encoding"):
            raise RequestBodyError(400, "请求体长度或传输方式不受支持")
        raw = lengths[0].strip() if lengths else "0"
        if not re.fullmatch(r"[0-9]{1,12}", raw):
            raise RequestBodyError(400, "请求体长度无效")
        return int(raw)

    def _read_chunks(self, count, timeout):
        """Read an exact bounded body. Rejected requests discard the same chunks."""
        deadline = time.monotonic() + timeout
        previous = self.connection.gettimeout()
        try:
            while count:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                self.connection.settimeout(remaining)
                chunk = self.rfile.read1(min(8192, count))
                if not chunk:
                    raise RequestBodyError(400, "请求体不完整")
                count -= len(chunk)
                yield chunk
        finally:
            self.connection.settimeout(previous)

    def _request_body(self):
        if hasattr(self, "_body_bytes"):
            return self._body_bytes
        n = self._declared_length()
        if self.headers.get("Expect"):
            raise RequestBodyError(417, "不支持此请求体预发送方式")
        if n > self.max_json_body:
            raise RequestBodyError(413, "请求体过大")
        self._body_consumed = 0
        parts = bytearray()
        try:
            for chunk in self._read_chunks(n, self.body_read_timeout):
                parts.extend(chunk)
                self._body_consumed = len(parts)
        except TimeoutError:
            raise RequestBodyError(408, "读取请求体超时") from None
        self._body_bytes = bytes(parts)
        return self._body_bytes

    def _read_json(self):
        try:
            return json.loads(self._request_body().decode("utf-8"))
        except RequestBodyError:
            raise
        except (ValueError, RecursionError):
            return None

    def _reject_json(self, code, obj):
        """Reply first, half-close writes, then drain bounded untrusted input.

        Authentication/CSRF rejection runs no JSON parser or business action.
        A client may still be sending its body when it receives the response;
        keeping reads open briefly prevents closing across that valid upload.
        Arbitrarily late or unbounded peer input is deliberately not awaited.
        """
        self.close_connection = True
        self._json(code, obj, {"Connection": "close"})
        try:
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_WR)
        except OSError:
            return
        try:
            target = max(0, self._declared_length() - getattr(self, "_body_consumed", 0))
        except RequestBodyError:
            target = self.max_rejection_drain
        with suppress(OSError, RequestBodyError):
            for _ in self._read_chunks(min(target, self.max_rejection_drain), self.rejection_drain_timeout):
                pass

    # ---- 静态 ----
    def _dist_index(self):
        path = self.dist_dir and os.path.join(self.dist_dir, "index.html")
        return path if path and os.path.isfile(path) else None

    def _serve_index(self):
        try:
            path = self._dist_index()
            # A missing dist must never fall back to the legacy password page in local mode.
            if self.require_dist and not path:
                raise FileNotFoundError
            return self._send(200, "text/html; charset=utf-8", Path(path or self.html_path).read_bytes())
        except OSError:
            if self.require_dist:
                return self._error(503, "本地看板前端不可用，请检查应用安装。")
            self._send(500, "text/plain; charset=utf-8",
                       "前端入口缺失（web/dist/index.html 或 scripts/assist_board.html）")

    def _serve_legacy(self):
        """旧版单页（scripts/assist_board.html）。

        新前端上线后仍留一个月兜底：新页面出问题时同事能一键回旧页，
        而 SPA 回退会把任何未知路径都吃成新前端，所以要显式吐这个文件。
        """
        try:
            body = Path(self.html_path).read_bytes()
        except OSError:
            return self._error(404, "旧版页面不存在")
        self._send(200, "text/html; charset=utf-8", body)

    def _serve_static(self, path):
        root = os.path.abspath(self.dist_dir or "")
        target = os.path.abspath(os.path.join(root, path.lstrip("/")))
        if not root or not target.startswith(root + os.sep) or not os.path.isfile(target):
            return self._error(404)
        ctype = mimetypes.guess_type(target)[0] or "application/octet-stream"
        try:
            body = Path(target).read_bytes()
        except OSError:
            return self._error(404)
        # 构建产物文件名带 hash → 可长缓存；index.html 不走这条路径
        self._send(200, ctype, body,
                   {"Cache-Control": "public, max-age=31536000, immutable"})

    def _dispatch(self, method):
        try:
            path = urlparse(self.path).path
            if method == "GET":
                return self._get(path)
            if not self._csrf_ok():
                return self._reject_json(403, {"error": "bad origin"})
            if method == "POST" and path == "/api/login":
                return self._login()
            if self._auth_user() is None:
                return self._deny(path)
            if method == "POST":
                return self._post(path)
            if path != "/api/anchors":
                return self._error(404)
            if method == "PATCH":
                body = self._read_json()
                if not isinstance(body, dict):
                    return self._error(400, "请求体不是 JSON")
                return self._anchor_patch(body)
            if method == "DELETE":
                q = self._query()
                tag = (q.get("tag") or "").strip()
                if not tag:
                    return self._error(400, "缺少 tag")
                if q.get("confirm") != tag:
                    return self._error(400, "二次确认不一致：confirm 必须等于 tag")
                return self._anchor_delete(q)
        except RequestBodyError as exc:
            return self._reject_json(exc.code, {"error": exc.message})
        except self.disconnects:
            pass
        except Exception:
            with suppress(Exception):
                self._error(500, "服务处理失败，请稍后重试")

    do_GET = partialmethod(_dispatch, "GET")
    do_POST = partialmethod(_dispatch, "POST")
    do_PATCH = partialmethod(_dispatch, "PATCH")
    do_DELETE = partialmethod(_dispatch, "DELETE")

    # Resolve bound methods only after the caller's auth/origin checks. Local
    # mode overrides a subset of these methods on its per-instance subclass.
    _POST_ACTIONS = {
        "/api/logout": lambda h: h._json(200, {"ok": True}, {"Set-Cookie": auth.clear_cookie_header()}),
        "/api/anchors": methodcaller("_anchor_add"),
        **{"/api/anchors/" + action: methodcaller("_anchor_" + action) for action in ("start", "stop", "restart")},
        "/api/passwd": methodcaller("_passwd"),
        **{"/api/llm/" + field: methodcaller("_llm_" + field) for field in ("gate", "provider", "budget")},
        "/api/llm/settings": methodcaller("_llm_model_settings", "save"),
        "/api/llm/prices": methodcaller("_llm_prices", saving=True),
        "/api/llm/key/delete": methodcaller("_llm_model_settings", "delete"),
        "/api/llm/test": methodcaller("_llm_model_settings", "test"),
        "/api/review/backfill": methodcaller("_backfill_start"),
    }
    _GET_ACTIONS = {
        "/api/review": methodcaller("_review"),
        "/api/review/dates": lambda h: h._json(200, {"dates": review.available_dates(h.store.data_dir)}),
        "/api/review/tags": methodcaller("_review_tags"),
        "/api/review/backfill": methodcaller("_backfill_read"),
        "/api/anchors/health": lambda h: h._json(200, anchors_mgr.status_all(h._roster())["health"]),
        "/api/anchors": methodcaller("_anchor_status"),
        "/api/llm": lambda h: h._json(200, h._llm_status()),
        "/api/llm/prices": methodcaller("_llm_prices"),
        "/api/llm/usage": methodcaller("_llm_usage"),
        **dict.fromkeys(("/api/live", "/snapshot"), lambda h: h._json(200, h.store.snapshot())),
        **dict.fromkeys(("/api/sse", "/sse"), methodcaller("_handle_sse")),
        # P4 尾款：旧版单页兜底。方案书要求「保留一个月」，但新前端的
        # SPA 回退会把 /legacy 也吃成新页面 —— 所以这里显式吐旧 HTML。
        **dict.fromkeys(("/legacy", "/legacy/"), methodcaller("_serve_legacy")),
    }

    def _post(self, path):
        action = self._POST_ACTIONS.get(path)
        return action(self) if action else self._error(404)

    def _get(self, path):
        if path in ("/", "/index.html", "/login"):
            return self._serve_index()
        if static_path(path):
            return self._serve_static(path)
        if path == "/api/access":
            return self._json(200, {"mode": "account"})
        if path == "/api/health":
            return self._json(200, self._health())
        user = self._auth_user()
        if path not in PUBLIC_PATHS and user is None:
            return self._deny(path)
        if path == "/api/me":
            rec = auth.find_user(self.auth_db or {}, user) or {}
            return self._json(200, {"user": user,
                                    "role": rec.get("role", "member")})
        if action := self._GET_ACTIONS.get(path):
            return action(self)
        # SPA 路由回退：/review、/anchors 这类前端路由刷新时也要拿到 index.html，
        # 否则 F5 直接 404。API 类路径仍然严格 404。
        if path.startswith("/api/"):
            return self._error(404)
        return self._serve_index()

    def _review_tags(self):
        tags = review.available_tags(self.store.data_dir, self._query().get("date", ""))
        # 名册全量一起给：复盘下拉此前只列「当天有落盘」的 tag，没开播的
        # 主播直接不出现，看起来像「这个号没在监控」。2026-10-25 老大
        # 就是据此问「为什么复盘只有四个」——另外四路当天没开播。
        # 分成两组显示，才能区分「今天没播」和「压根没登记」。
        try:
            all_tags = [a["tag"] for a in (self._roster().get("anchors") or [])
                        if a.get("tag") and a.get("enabled")]
        except Exception:  # noqa: BLE001 名册读不出来时退回旧行为
            all_tags = list(tags)
        return self._json(200, {"tags": tags, "all_tags": all_tags})

    def _anchor_status(self):
        data = anchors_mgr.status_all(self._roster())
        # 单主播 LLM 开关有两个面：名册 llm（下次拉起带不带 --llm）
        # 与闸门 tags_off（现在花不花钱）。两个都回给前端，
        # 免得出现「开关是开的但其实一直没调用」。
        off = set()
        with suppress(Exception):
            off = set(board_llm.read_tags_off(self.store.data_dir))
        for a in data.get("anchors") or []:
            tag = str(a.get("tag"))
            a["llm_gate_off"] = tag in off
            # 2026-10-29：名册 llm=true 但进程是 --no-llm 起的（开机自启就是），
            # 页面只显示名册意愿 → 实时页两栏永远空着却没人知道。这里把
            # 进程真实状态一起回给前端，由前端在 LLM 列打提示。
            a["process_llm"] = self._process_llm_flag(tag)
            a.update(board_llm.automatic_status(self.store.data_dir, self.config_path, tag, is_live=a.get("is_live")))
        return self._json(200, data)

    # ---- 业务 ----
    def _query(self):
        q = parse_qs(urlparse(self.path).query)
        return {k: v[0] for k, v in q.items() if v}

    # ---- 名册（P6）----
    def _roster(self):
        """每次都重新读盘：名册可能被另一个请求/launch_all 改过。"""
        roster, rebuilt = roster_mod.ensure(self.roster_path or roster_mod.ROSTER_PATH)
        if rebuilt:
            logging.getLogger(__name__).warning("主播名册缺失或损坏，已使用种子重建，请核对主播配置")
        return roster

    def _save_roster(self, roster):
        roster_mod.save(roster, self.roster_path or roster_mod.ROSTER_PATH)

    def _write_gate(self, **settings):
        return board_llm.write_gate(self.store.data_dir, actor=self._auth_user() or "board", **settings)

    def _save_anchor(self, roster, entry, update_gate=True):
        # 关闭要先拦截后续费用。启用必须等名册写入成功，失败时仍保持关闭。
        gate = self._write_gate(tag_off=(entry["tag"], True)) if update_gate and not entry["llm"] else {}
        self._save_roster(roster)
        return self._write_gate(tag_off=(entry["tag"], False)) if update_gate and entry["llm"] else gate

    @_roster_transaction
    def _anchor_patch(self, body):
        roster, entry, sent = self._anchor_entry(self._query())
        if sent:
            return
        if "llm" in body and type(body["llm"]) is not bool:
            return self._error(400, "自动实况分析开关必须是布尔值")
        entry.update((key, bool(body[key])) for key in ("watch", "record", "llm") if key in body)
        errs = roster_mod.validate(entry)
        if errs:
            return self._error(400, "；".join(errs))
        gate = self._save_anchor(roster, entry, update_gate="llm" in body)
        auto = {kind: anchors_mgr.stop(kind, entry["tag"])
                for kind in ("watch", "record") if body.get(kind) is False}
        stop_failed = any(not result.get("ok") for result in auto.values())
        resp = {"ok": not stop_failed, "anchor": entry, "auto_stopped": auto}
        if stop_failed:
            resp.update({"state": "partial", "error": "配置已保存，但进程停止失败，请处理停止结果",
                         "note": "已保存配置与当前 LLM 闸门保持生效；仍运行的进程需要后续处理"})
        if "llm" in body:
            resp["tags_off"] = gate.get("tags_off") or []
            resp["process_llm"] = self._process_llm_flag(entry["tag"])
            resp.update(board_llm.automatic_status(self.store.data_dir, self.config_path, entry["tag"]))
            resp["hint"] = ("自动实况分析已允许；仍需总控制允许、有效密钥和运行中的采集。"
                            if entry["llm"] else "自动实况分析已关闭；未发送的自动调用停止，基础采集与人工分析不受此开关影响。")
        return self._json(409 if stop_failed else 200, resp)

    @_roster_transaction
    def _anchor_delete(self, q):
        roster, entry, sent = self._anchor_entry(q)
        if sent:
            return
        tag = entry["tag"]
        try:
            removed = roster_mod.remove(roster, tag)
        except ValueError as e:
            return self._error(400, str(e))
        self._write_gate(tag_off=(tag, True))
        stopped = anchors_mgr.stop_anchor(tag, entry)
        if any(not result.get("ok") for result in stopped.values()):
            return self._json(409, {"ok": False, "state": "stop_failed",
                                    "error": "进程停止失败，未删除名册条目",
                                    "stopped": stopped,
                                    "note": "该路 LLM 闸门已关闭；处理停止结果后可重试删除"})
        self._save_roster(roster)
        return self._json(200, {"ok": True, "removed": removed, "stopped": stopped,
                                "note": "历史 jsonl 保留在 data/ 下，未删除"})

    def _anchor_entry(self, q):
        """返回 (roster, entry, sent)。sent=True 表示已经回过响应，调用方直接 return。"""
        tag = (q.get("tag") or "").strip()
        if not tag:
            self._error(400, "缺少 tag")
            return None, None, True
        roster = self._roster()
        entry = roster_mod.find(roster, tag)
        if not entry:
            self._error(404, "名册里没有：%s" % tag)
            return None, None, True
        return roster, entry, False

    def _process_llm_flag(self, tag):
        """这一路的采集进程是以 --llm 起的吗？（True/False，查不到给 None）

        读 `data/watch_<tag>.config.json` 的 rooms[0].llm —— watch_anchor_live
        每次开播前用 --llm 的值重写这个副本，所以它就是「进程实际带了什么参数」。
        """
        p = os.path.join(self.store.data_dir, "watch_%s.config.json" % tag)
        rooms = read_json(p, {}, skip_errors=(OSError, ValueError)).get("rooms") or []
        return bool(rooms[0].get("llm")) if rooms and isinstance(rooms[0], dict) else None

    @_roster_transaction
    def _anchor_add(self):
        body = self._read_json()
        if not isinstance(body, dict):
            return self._error(400, "请求体不是 JSON")
        if any(key in body and type(body[key]) is not bool for key in ("watch", "record", "llm", "enabled")):
            return self._error(400, "主播功能开关必须是布尔值")
        roster = self._roster()
        try:
            entry, created = roster_mod.register(roster, body)
        except roster_mod.IdentityConflict as e:
            return self._error(409, str(e), code=e.code)
        except ValueError as e:
            return self._error(400, str(e))
        if not created:
            # The add form includes default switches. Never mistake them for an edit.
            return self._json(200, {"ok": True, "code": "anchor_exists", "anchor": entry,
                                    "note": "该账号已登记，原标签和所有设置保持不变。"})
        manager = anchors_mgr._CUSTOMER_CONTROLLER
        with registration_guard(self.store.data_dir, entry["tag"], manager) as reason:
            if not reason:
                self._save_anchor(roster, entry)
        if reason:
            if reason in ("tag_history_conflict", "llm_permission_present"):
                return self._error(409, "该标签关联旧资料、运行记录或自动分析授权，请换用全新标签。", code=reason)
            return self._error(503, "暂时无法核实名册、运行状态或自动分析授权，未添加主播。", code=reason)
        return self._json(200, {"ok": True, "code": "anchor_added", "anchor": entry,
                                "note": ("已入名册，将按已启用的功能运行。" if manager is not None
                                         else "已入名册，点「启动」才真正拉起采集")})

    @_roster_transaction
    def _toggle_anchor(self, *, start, restart=False):
        q = self._query()
        roster, entry, sent = self._anchor_entry(q)
        if sent:
            return
        all_kinds = ("watch", "record")
        if restart:
            result = anchors_mgr.restart_anchor(entry["tag"], entry, all_kinds)
            started = result.get("started") or {}
            stopped = result.get("stopped") or {}
            ok = bool(result.get("ok", True) and all(v.get("ok") for v in stopped.values())
                      and started and all(v.get("ok") for v in started.values()))
        else:
            kind = q.get("kind", "all")
            if start and kind in all_kinds and not entry.get(kind):
                return self._error(400, f"名册里这一路的 {kind} 已关闭，先打开 {kind}")
            kinds = all_kinds if kind == "all" else (kind,)
            # 先写意图再动进程，整路停用不能在下次开机时又被拉起。
            if kind == "all" or (not start and (q.get("persist") or "").lower() in ("1", "true", "yes")):
                entry["enabled"] = start
                self._save_roster(roster)
            result = (anchors_mgr.start_anchor(entry, kinds) if start
                      else anchors_mgr.stop_anchor(entry["tag"], entry, kinds))
            ok = all(v.get("ok") for v in result.values())
        status = 409 if restart and not ok else 200
        return self._json(status, {"ok": ok, "result": result, "enabled": entry.get("enabled")})

    _anchor_start = partialmethod(_toggle_anchor, start=True)
    _anchor_stop = partialmethod(_toggle_anchor, start=False)

    def _anchor_restart(self):
        """重启一路：先杀进程再拉起，**不动 enabled**（重启 ≠ 停用）。"""
        return self._toggle_anchor(start=True, restart=True)

    def _passwd(self):
        """改密码：验当前密码 → 写新哈希 → 热更新内存用户库。

        无状态 token 不会因改密码自动失效（签名密钥没变），所以返回里提示
        「建议退出重登」；真要强制全体掉线得换 secret，那是另一回事。
        """
        user = self._auth_user()
        body = self._read_json()
        if not isinstance(body, dict):
            return self._error(400, "请求体不是 JSON")
        old = body.get("old") or ""
        new = (body.get("new") or "").strip()
        if len(new) < 6:
            return self._error(400, "新密码至少 6 位")
        if not auth.check_login(self.auth_db or {}, user, old):
            return self._error(400, "当前密码不对")
        path = getattr(type(self), "users_path", auth.DEFAULT_USERS_PATH)
        try:
            auth.set_password(path, user, new)
        except ValueError as e:
            return self._error(400, str(e))
        if newdb := auth.load_db(path):  # 热更新，否则旧密码还能登到进程重启
            type(self).auth_db = self.auth_db = newdb
        return self._json(200, {"ok": True, "note": "已修改，建议退出后重新登录"})

    def _review(self):
        """复盘：单日单主播的历史聚合（带 mtime 缓存，见 board_review）。"""
        q = self._query()
        date = (q.get("date") or self.store.today()).strip()
        tag = (q.get("tag") or "").strip()
        if not _RE_DATE.match(date):
            return self._error(400, "date 格式应为 YYYY-MM-DD")
        if not tag:
            return self._error(400, "缺少 tag")
        try:
            data = review.review_tag(self.store.data_dir, date, tag)
        except Exception as e:
            return self._error(500, "review failed", detail=repr(e))
        # Cached aggregates stay private/raw; each response uses fresh secrets.
        data = {**data, "llm": self._public_llm_usage(data["llm"])}
        return self._json(200, data)

    # ---- 按需补画像（2026-10-25）----
    # 老大的原始设想：LLM 是「根据弹幕提炼」的，不必实时跑，需要时再提炼。
    # 那就要有一个入口，在复盘页上点一下，对某天某主播重放弹幕补一份画像。
    # 复用 scripts/portrait_backfill.py（与实时版同构：同一 analyzer 快照、
    # 同一 PortraitService），这里只负责起进程 + 报进度。
    def _backfill_store(self):
        return TaskStore(config_path=self.config_path, data_dir=self.store.data_dir,
                         python_exe=sys.executable)

    def _backfill_error(self, error):
        code = getattr(error, "code", "task_state_unavailable")
        status = 404 if code == "task_not_found" else 400 if code.startswith("invalid_") else 503
        return self._json(status, {"ok": False, "code": code,
                                  "error": "任务参数无效。" if status == 400 else
                                  "任务状态待确认，请只读重新查询；不要重复提交。"})

    def _backfill(self, *, submit):
        if submit:
            body = self._read_json()
            if (not isinstance(body, dict) or set(body) - {"tag", "date", "force", "request_id"}
                    or not all(isinstance(body.get(k), str) for k in ("tag", "date", "request_id"))
                    or type(body.get("force", False)) is not bool):
                return self._json(400, {"ok": False, "code": "invalid_request", "error": "任务参数无效。"})
            args = dict(tag=body["tag"], date=body["date"], force=body.get("force", False), request_id=body["request_id"])
        else:
            q = self._query()
            args = {name: q.get(name) or None for name in ("task_id", "tag", "date", "request_id")}
        try:
            store = self._backfill_store()
            return self._json(200, (store.submit if submit else store.status)(**args))
        except TaskError as exc:
            return self._backfill_error(exc)

    _backfill_read = partialmethod(_backfill, submit=False)
    _backfill_start = partialmethod(_backfill, submit=True)

    def _health(self):
        return {"ok": True, "version": BOARD_VERSION,
                "uptime": int(time.time() - (self.started_at or time.time())),
                "subscribers": self.broadcaster.subscribers if self.broadcaster else 0}

    # ---- P5：LLM 运行时闸门（写）----
    def _test_provider(self, body):
        return board_llm.test_provider_connection(self.config_path, self.store.data_dir, body)

    def _llm_model_settings(self, action):
        body = self._read_json()
        if not isinstance(body, dict):
            return self._reject_json(400, {"error": "请求体必须是 JSON 对象"})
        if action == "test":
            # A provider authentication failure must not log the user out of the board.
            return self._json(200, self._test_provider(body))
        change = {"save": board_llm.save_provider_config, "delete": board_llm.delete_provider_key}
        result = change[action](self.config_path, self.store.data_dir, body)
        code = 400 if result.get("code") == "invalid" else 200 if result.get("ok") else 503
        return self._json(code, result)

    def _llm_change(self, field):
        """开关 LLM 和切 active_provider 只写运行时闸门（秒生效）。
        不重启任何进程，调用链下次调用即走新 provider。

        改日 token 护栏（2026-10-25，老大要求前端可改）则写 config.json
        + 同步全部 watch 副本。**这是启动期配置**：账本进程启动时读一次，
        改完要重启该路 watch 才按新值算；但闸门/界面上显示的数字立刻更新。
        """
        body = self._read_json()
        value = body.get(field) if isinstance(body, dict) else None
        if field == "provider":
            name = str(value or "").strip()
            names = [p["name"] for p in self._llm_status().get("providers") or []]
            if name not in names:
                return self._error(400, "没有这个提供商，请从已配置列表选择。", providers=names)
            self._write_gate(active_provider=name)
            hint = "已切到 %s：下一次调用就生效。" % name
        elif field == "budget":
            if not isinstance(body, dict):
                return self._error(400, "空请求")
            amount = body.get("cap_tokens", value)
            if type(amount) is not int or not 0 <= amount <= 2**53 - 1:
                return self._error(400, "cap_tokens 必须是非负安全整数（0 = 不设限）")
            saved = board_llm.sync_llm_config(self.config_path, self.store.data_dir, budget=amount)
            hint = ("日护栏已改为 %s tok，同步 %d 份 watch 副本。"
                    "账本在进程启动时读一次 —— 想立刻按新值算，重启对应 watch。"
                    % (saved["budget"], saved["count"]))
        else:
            if type(value) is not bool:
                return self._error(400, "enabled必须是布尔值")
            self._write_gate(enabled=value)
            hint = ("已允许新的内置AI调用；各主播自动实况仍需单独开启，等待采集和有效密钥。"
                    if value else "内置AI调用已暂停；未发送请求停止，已发HTTP可收尾，基础采集不受影响。")
        status = self._llm_status()
        if field == "enabled" and value and not status.get("control", {}).get("allowed"):
            hint = "许可意图已保存，但控制状态暂不可确认；模型请求仍会阻断。"
        status["hint"] = hint
        return self._json(200, status)

    _llm_gate = partialmethod(_llm_change, "enabled")
    _llm_provider = partialmethod(_llm_change, "provider")
    _llm_budget = partialmethod(_llm_change, "budget")

    def _llm_status(self):
        return board_llm.read_status(self.store.data_dir, self.config_path,
                                     self.store.today())

    def _llm_prices(self, saving=False):
        try:
            value = (llm_pricing.save_prices(self.config_path, self._read_json()) if saving
                     else llm_pricing.read_prices(self.config_path))
            return self._json(200, value)
        except llm_pricing.PriceError as error:
            status = 400 if error.code == "invalid_price" else 503
            return self._json(status, {"ok": False, "code": error.code,
                "config_saved": None if error.code == "price_storage_error" else False,
                "error": "估算单价无效或状态待确认，请重新读取核对。"})

    def _public_llm_usage(self, value):
        secrets = board_llm._provider_secrets(board_llm._load_json(self.config_path))
        secrets = board_llm._remember_provider_secrets(self.config_path, secrets)
        return board_llm._public_status(value, secrets)

    def _llm_usage(self):
        import board_usage
        q = self._query()
        try:
            if set(q) - {"call_date", "data_date", "tag", "task_id", "purpose"}:
                raise ValueError
            # read_usage validates both dates, task IDs and control characters before any file access.
            if q.get("tag") and len(q["tag"]) > 100:
                raise ValueError
            if q.get("purpose") and not re.fullmatch(r"[a-z_]{1,64}", q["purpose"]):
                raise ValueError
            filters = {key: value for key, value in q.items() if value}
            if not filters.keys() & {"call_date", "tag", "task_id", "data_date"}:
                filters["call_date"] = self.store.today()
            value = board_usage.read_usage(self.store.data_dir, **filters)
            return self._json(200, self._public_llm_usage(value))
        except ValueError:
            return self._json(400, {"ok": False, "error": "用量查询参数无效。"})

    def _login(self):
        ip = self.client_address[0] if self.client_address else "?"
        if self.throttle and self.throttle.blocked(ip):
            return self._error(429, "尝试过于频繁，请 1 分钟后再试")
        body = self._read_json()
        if not isinstance(body, dict):
            return self._error(400, "请求体不是 JSON")
        name = (body.get("username") or "admin").strip() or "admin"
        pwd = body.get("password") or ""
        if not isinstance(pwd, str) or not pwd:
            return self._error(400, "缺少密码")
        if not auth.check_login(self.auth_db or {}, name, pwd):
            if self.throttle:
                self.throttle.fail(ip)
            return self._error(401, "用户名或密码不对")
        if self.throttle:
            self.throttle.reset(ip)
        token = auth.make_token(name, self.auth_db["secret"])
        rec = auth.find_user(self.auth_db, name) or {}
        self._json(200, {"ok": True, "user": name, "role": rec.get("role", "member")},
                   {"Set-Cookie": auth.cookie_header(token)})

    def _handle_sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")   # nginx 反代必须，否则流被缓冲
        self.end_headers()
        self.close_connection = True

        def send(payload: bytes):
            self.wfile.write(payload)
            self.wfile.flush()

        with suppress(OSError):
            broadcast.stream_to(send, self.broadcaster)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--bind", default=os.environ.get("BOARD_BIND", "127.0.0.1"),
                    help="监听地址：本机 127.0.0.1；走 frp 穿透时改 0.0.0.0")
    ap.add_argument("--data", default=DEFAULT_DATA)
    ap.add_argument("--date", default="", help="回放日期 YYYY-MM-DD；留空=跟随今天（跨天自动切）")
    ap.add_argument("--html", default=DEFAULT_HTML)
    ap.add_argument("--dist", default=DEFAULT_DIST, help="前端构建产物目录（存在则优先）")
    ap.add_argument("--users", default=auth.DEFAULT_USERS_PATH)
    args = ap.parse_args()

    store = Store(args.data, args.date or None, roster_path=None if args.date else roster_mod.ROSTER_PATH)
    # ★ 不要在这里同步 store.poll()（2026-10-22 现场踩过）：
    # 首扫要读当日所有 jsonl（研途单日 1.3 万行），实测把启动拖到 3s+，
    # 而看护器探活超时正好 3s → 判死 → 重复拉起 → 多个实例抢同一端口
    # （Windows 的 SO_REUSEADDR 允许重复绑）→ 互相拖慢 → 雪崩。
    # 先起服务，让 poll_loop 在后台把数据灌进来（1s 内就能出第一帧）。

    db, plain = auth.ensure_db(args.users)
    if plain:
        print("=" * 60)
        print("  首次启动，已生成登录账号")
        print("  用户名: admin")
        print("  密码  : %s" % plain)
        print("  同时写入 data/board_initial_password.txt")
        print("  改密码: python scripts/board_auth.py passwd admin")
        print("=" * 60)

    bc = broadcast.Broadcaster(store.snapshot, interval=SSE_INTERVAL,
                               ping_every=PING_EVERY,
                               feed_fn=store.take_new_danmu)
    bc.start()
    threading.Thread(target=store.poll_loop, daemon=True).start()

    # 采集异常兜底告警（飞书 dry_run/策略拒 → 至少落到桌面，别再一次 7 小时没人知道）
    def _alert_loop():
        while True:
            with suppress(Exception):
                board_alert.check_and_alert(roster_mod.ensure()[0])
            time.sleep(300)

    threading.Thread(target=_alert_loop, daemon=True, name="board-alert").start()

    Handler.store = store
    Handler.broadcaster = bc
    Handler.auth_db = db
    Handler.users_path = args.users
    Handler.throttle = auth.LoginThrottle()
    Handler.html_path = args.html
    Handler.dist_dir = args.dist
    Handler.started_at = time.time()

    srv = ThreadingHTTPServer((args.bind, args.port), Handler)
    use_dist = os.path.isfile(os.path.join(args.dist, "index.html"))
    print("[直播辅助看板] http://%s:%d  数据源=%s  日期=%s  前端=%s"
          % (args.bind, args.port, args.data, store.today(),
             "dist" if use_dist else "assist_board.html"))
    print("  已载入 %d 个 tag  已注册 %d 个用户"
          % (len(store.tags), len(db.get("users") or [])))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
