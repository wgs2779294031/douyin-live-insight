"""实时弹幕的消息分布、词频、发言和礼物活跃度、冷场检测与只读快照。

run_analyzer 单线程消费队列，replay_jsonl 从历史文件回放。规则与采集端解耦。
相邻记录时间跳跃超过 300 秒时只重置滑窗，保留累计统计、冷场历史和代表弹幕。

CLI：
    python analyzer.py --replay data/danmu_douyin_2026-09-16.jsonl
    python analyzer.py --replay data/xxx.jsonl --cold-mode fixed      # v1 单阈值回归
    python analyzer.py --replay data/xxx.jsonl --cold-mode adaptive   # 自适应基线
    python analyzer.py --replay data/xxx.jsonl --realtime             # 按记录 ts 节流回放
    python analyzer.py --replay data/xxx.jsonl --snapshot             # 输出最终指标 JSON
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import queue
import re
import statistics
import threading
import time
from collections import Counter, defaultdict, deque, namedtuple
from dataclasses import dataclass
from functools import lru_cache
from itertools import islice
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from report_utils import iter_jsonl

logger = logging.getLogger("analyzer")

# ================================================================ 配置
# 默认配置路径：与采集器 config.json 同目录共用
DEFAULT_CONFIG_PATH = "config.json"


class AnalyzerConfigError(RuntimeError):
    """规则层配置校验失败。"""


@dataclass
class AnalyzerConfig:
    """独立读取规则层字段，旧 cold_threshold 由 from_dict 兼容。"""
    cold_window_seconds: int = 60
    cold_mode: str = "adaptive"  # fixed 单阈值、adaptive 均值减 1.5σ、relative 中位数比例
    cold_enter_threshold: int = 3
    cold_exit_threshold: int = 6  # fixed 忽略，其他模式在冷启动阶段使用这对固定阈值

    # relative 建议取 15 分钟，短基线容易被冷场本身污染。下限防止 0 条永不触发。
    cold_relative_enter: float = 0.5
    cold_relative_exit: float = 0.8
    cold_absolute_floor: float = 1.0
    adaptive_baseline_minutes: int = 5
    adaptive_min_samples: int = 3

    # 2026-10-26 研途回放平均 1.02 条/分钟，旧下限 3/6 导致最长一段冷场挂了 121 分钟。
    # 0.5/1.0 允许一条即解除，短于 30 秒的抖动仍判定但不落盘（回放 57 段中有 38 段）。
    cold_floor_enter: float = 0.5
    cold_floor_exit: float = 1.0
    cold_min_duration_seconds: int = 30
    activity_window_minutes: int = 10
    gift_weight: float = 2.0
    active_top_n: int = 10
    snapshot_interval_seconds: int = 60
    top_words_n: int = 20
    recent_danmaku_maxlen: int = 200  # 最近 N 条 danmaku，不含 user_id
    stopwords_file: str = ""  # 空则仅使用内置停用词表

    def __post_init__(self) -> None:
        if self.cold_mode not in ("fixed", "adaptive", "relative"):
            raise AnalyzerConfigError(f"cold_mode 必须为 fixed / adaptive / relative，当前值={self.cold_mode!r}")
        for enter, exit_t in (("cold_enter_threshold", "cold_exit_threshold"),
                              ("cold_relative_enter", "cold_relative_exit")):
            low, high = getattr(self, enter), getattr(self, exit_t)
            if enter == "cold_relative_enter" and (low <= 0 or high <= 0):
                raise AnalyzerConfigError(f"cold_relative_enter/exit 必须 > 0，当前 {low}/{high}")
            if high <= low:
                raise AnalyzerConfigError(f"{exit_t}({high}) 必须大于 {enter}({low})")
        if self.adaptive_min_samples < 1:
            raise AnalyzerConfigError(f"adaptive_min_samples 必须 >=1，当前值={self.adaptive_min_samples}")
        for name in ("cold_window_seconds", "activity_window_minutes",
                     "snapshot_interval_seconds", "top_words_n",
                     "recent_danmaku_maxlen", "adaptive_baseline_minutes", "gift_weight"):
            if getattr(self, name) < 0:
                raise AnalyzerConfigError(f"{name} 不能为负数，当前值={getattr(self, name)}")

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "AnalyzerConfig":
        """忽略未知字段。新旧阈值同时存在时以新字段为准。"""
        known = {k: v for k, v in raw.items() if k in cls.__dataclass_fields__}
        # 兼容读法：旧 cold_threshold 自动映射为 cold_enter_threshold
        if "cold_threshold" in raw and "cold_enter_threshold" not in raw:
            legacy_val = raw["cold_threshold"]
            logger.warning(
                "[deprecation] 检测到旧字段 cold_threshold=%s，已映射为 cold_enter_threshold；"
                "建议改用新字段名（fixed 模式下 exit 字段被忽略，回退单阈值语义）",
                legacy_val,
            )
            known["cold_enter_threshold"] = legacy_val
        return cls(**known)


def load_analyzer_config(path: str = DEFAULT_CONFIG_PATH) -> AnalyzerConfig:
    """读取失败使用默认值；成功读取后的配置校验错误仍抛出。"""
    if not os.path.exists(path):
        return AnalyzerConfig()
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f) or {}
    except Exception as e:
        logger.warning("读取规则层配置失败，使用默认值: %s", e)
        return AnalyzerConfig()
    return AnalyzerConfig.from_dict(raw)


# ================================================================ 停用词
# 内置停用词：直播间高频但无信息量的词，分词后过滤掉避免污染 Top 词频
_STOPWORDS_DEFAULT: frozenset = frozenset({
    "主播", "直播", "一下", "这个", "那个", "什么", "怎么", "我们", "你们",
    "他们", "可以", "没有", "不是", "就是", "怎么", "出来", "过来", "回去",
    "哈哈", "哈哈哈", "哈哈哈哈", "666", "233", "2333", "111", "222", "333",
    "好的", "可以", "知道", "觉得", "感觉", "现在", "已经", "时间", "今天",
    "昨天", "明天", "觉得", "看到", "看到", "刚才", "其实", "一下", "看了",
})


def load_stopwords(cfg: AnalyzerConfig) -> frozenset:
    """合并内置词表与可选的每行一词文件。"""
    path = cfg.stopwords_file
    if not path:
        return _STOPWORDS_DEFAULT
    if not os.path.exists(path):
        logger.warning("停用词文件不存在，仅使用内置停用词表: %s", path)
        return _STOPWORDS_DEFAULT
    words = set(_STOPWORDS_DEFAULT)
    try:
        with open(path, "r", encoding="utf-8") as f:
            words.update(filter(None, map(str.strip, f)))
        logger.info("加载停用词文件成功，合计 %s 个停用词: %s", len(words), path)
    except Exception as e:
        logger.warning("读取停用词文件失败，仅使用内置停用词表: %s (%s)", path, e)
    return frozenset(words)


# ================================================================ 高频词分词
# 简单分词：按空白 / 中英文标点切分。不引入 jieba，对齐任务书"简单分词"要求。
# 过滤规则（任务书 3.3）：纯表情 [xxx] 形式、纯标点、长度 < 2 的字词、停用词。
_TOKEN_SPLIT_RE = re.compile(r"[\s，。！？!?.,;；:：、~～\-—\(\)（）【】「」\"'`]+")
# 整段表情符号 [doge] [微笑] 等：先剥离再做分词，避免把"捂脸"拆出来当词
_EMOTE_INLINE_RE = re.compile(r"\[[^\[\]]*\]")
# 纯标点（含纯符号组合）
_PUNCT_RE = re.compile(r"^[\W_]+$", re.UNICODE)


def tokenize(text: str, stopwords: Optional[frozenset] = None) -> List[str]:
    """剔除表情、纯标点、短词和可选停用词。"""
    if not text:
        return []
    # 先剥离所有 [xxx] 表情符号整段，再切词
    text = _EMOTE_INLINE_RE.sub(" ", text)
    return [tok for tok in _TOKEN_SPLIT_RE.split(text)
            if len(tok) >= 2 and not _PUNCT_RE.match(tok)
            and not (stopwords and tok in stopwords)]


# ================================================================ 冷场检测器
@lru_cache(maxsize=64)
def _rate_moments(samples):
    """采样按分钟改变，沿用统计库总体标准差，避免每条弹幕重复统计同一窗口。"""
    return statistics.fmean(samples), statistics.pstdev(samples)


class ColdDetector:
    """低于进入阈值判冷场，达到退出阈值解除，区间内维持原状态。"""

    def thresholds(self, analyzer: "DanmuAnalyzer") -> Tuple[float, float]:
        raise NotImplementedError


class FixedThresholdDetector(ColdDetector):
    """兼容 v1 单阈值，忽略 cold_exit_threshold。"""

    def __init__(self, enter: int) -> None:
        self._enter = float(enter)

    def thresholds(self, analyzer: "DanmuAnalyzer") -> Tuple[float, float]:
        return (self._enter, self._enter)


class AdaptiveBaselineDetector(ColdDetector):
    """冷启动用固定双阈值，采样充分后用均值减 1.5 倍总体标准差并施加下限。"""

    def __init__(self, enter: int, exit_t: int, min_samples: int,
                 floor_enter: float = 3.0, floor_exit: float = 6.0) -> None:
        self._enter = float(enter)
        self._exit = float(exit_t)
        self._min_samples = int(min_samples)
        self._floor_enter = float(floor_enter)
        self._floor_exit = float(floor_exit)

    def thresholds(self, analyzer: "DanmuAnalyzer") -> Tuple[float, float]:
        if len(analyzer._rate_history) < self._min_samples:
            return self._enter, self._exit
        mean, sigma = _rate_moments(tuple(analyzer._rate_history))
        adaptive = max(self._floor_enter, mean - 1.5 * sigma)
        return adaptive, max(self._floor_exit, adaptive * 1.5)


class RelativeBaselineDetector(ColdDetector):
    """低频房间按近期中位数的比例判定。样本不足时用固定阈值，零基线保留下限。"""

    def __init__(self, enter_ratio: float, exit_ratio: float, min_samples: int,
                 floor: float) -> None:
        self._enter_ratio = float(enter_ratio)
        self._exit_ratio = float(exit_ratio)
        self._min_samples = int(min_samples)
        self._floor = float(floor)

    def thresholds(self, analyzer: "DanmuAnalyzer") -> Tuple[float, float]:
        rate_history = analyzer._rate_history
        if len(rate_history) < self._min_samples:
            return (float(analyzer.cfg.cold_enter_threshold),
                    float(analyzer.cfg.cold_exit_threshold))
        baseline = float(statistics.median(rate_history))
        enter = max(self._floor, baseline * self._enter_ratio)
        exit_t = max(enter + 0.5, baseline * self._exit_ratio)
        return (enter, exit_t)


# ================================================================ 核心分析器
_Activity = namedtuple("_Activity", "user_id uname recent_count gift_count score total_count")


def _expire(timestamps, cutoff):
    while timestamps and timestamps[0] < cutoff:
        timestamps.popleft()


class DanmuAnalyzer:
    """单线程分析器。feed 记录事件并推进时间，tick 单独推进，快照不改变窗口。

    冷场状态翻转同步通知 on_event，回调异常只记日志。
    """

    # 抖音弹幕中游客 user_id 固定为 "111111"（系统匿名占位），不参与活跃度统计
    _GUEST_USER_ID = "111111"
    # 时间戳跳跃阈值：相邻两条 record |ts 差| > 该值视为断档
    _TS_JUMP_THRESHOLD = 300.0

    def __init__(self, cfg: AnalyzerConfig,
                 on_event: Optional[Callable[[Dict[str, Any]], None]] = None) -> None:
        self.cfg = cfg
        self._on_event = on_event
        # 停用词表（启动时加载一次，feed 内查询用）
        self._stopwords: frozenset = load_stopwords(cfg)

        # 冷场检测器：根据 cold_mode 选择 fixed / adaptive
        if cfg.cold_mode == "fixed":
            self._detector: ColdDetector = FixedThresholdDetector(cfg.cold_enter_threshold)
        elif cfg.cold_mode == "adaptive":
            self._detector = AdaptiveBaselineDetector(
                cfg.cold_enter_threshold, cfg.cold_exit_threshold, cfg.adaptive_min_samples,
                floor_enter=cfg.cold_floor_enter, floor_exit=cfg.cold_floor_exit)
        elif cfg.cold_mode == "relative":
            self._detector = RelativeBaselineDetector(
                cfg.cold_relative_enter, cfg.cold_relative_exit,
                cfg.adaptive_min_samples, cfg.cold_absolute_floor)
        else:  # __post_init__ 已校验，兜底防御
            raise AnalyzerConfigError(f"未知 cold_mode={cfg.cold_mode!r}")

        self._danmaku_ts: Deque[int] = deque()
        self._rate_history: Deque[int] = deque(maxlen=max(cfg.adaptive_baseline_minutes, 2))
        self._last_rate_sample_ts = 0.0
        self._type_counts = Counter()
        self._word_counts = Counter()
        self._user_total = defaultdict(int)
        # 仅写入时用 [] 创建窗口，快照和剪枝只用 get，不能凭空增加活跃用户。
        self._user_recent, self._user_gift_recent = {}, {}
        self._user_uname: Dict[str, str] = {}
        self._recent_danmaku = deque(maxlen=cfg.recent_danmaku_maxlen)
        self._cold_events = deque(maxlen=20)
        self._is_cold: Optional[bool] = None  # 初始未知，首次正常不发解除事件
        self._last_snapshot_ts = self._last_tick_ts = 0.0
        self._last_record_ts = self._window_start_ts = 0.0
        self.total_records = 0
        self._prune_counter = 0

    # ----- 时间戳跳跃检测 -----
    def _detect_ts_jump(self, ts: float) -> None:
        """断档仅重置时间窗口与采样起点。保留累计统计、冷场状态和历史、代表弹幕及快照节奏。"""
        if not self._last_record_ts:
            return
        diff = abs(ts - self._last_record_ts)
        if diff > self._TS_JUMP_THRESHOLD:
            logger.warning("[时间戳跳跃] |ts 差|=%.1fs（>%ss），重置窗口 deque ts=%s",
                           diff, int(self._TS_JUMP_THRESHOLD), int(ts))
            self._danmaku_ts.clear()
            self._user_recent.clear()
            self._user_gift_recent.clear()
            self._rate_history.clear()
            self._last_rate_sample_ts = 0.0
            self._window_start_ts = ts

    # ----- 剪枝 -----
    def _prune_cold_window(self, now_ts: float) -> None:
        """弹出冷场窗口外的 danmaku ts。"""
        _expire(self._danmaku_ts, now_ts - self.cfg.cold_window_seconds)

    def _prune_user(self, uid: str, now_ts: float) -> None:
        """弹出指定用户活跃窗口外的 ts。"""
        cutoff = now_ts - self.cfg.activity_window_minutes * 60
        for recent in (self._user_recent.get(uid), self._user_gift_recent.get(uid)):
            _expire(recent, cutoff)

    def _active_users(self):
        # 使用 keys 视图保留老版同分时的遍历顺序。直接从 dict 建集合会改变碰撞时的顺序。
        return set(self._user_recent.keys()) | set(self._user_gift_recent.keys())

    def _prune_all_users(self, now_ts: float) -> None:
        """每百条清理空窗口，历史累计数不变。"""
        for uid in self._active_users():
            self._prune_user(uid, now_ts)
            if uid in self._user_recent:
                if self._user_recent[uid]:
                    continue
                # 兼容旧口径：发言窗口过期时，连礼物和昵称一起清掉。
                del self._user_recent[uid]
                self._user_uname.pop(uid, None)
            elif self._user_gift_recent[uid]:
                continue
            self._user_gift_recent.pop(uid, None)


    # ----- 自适应基线采样 -----
    def _log_adaptive_threshold(self) -> None:
        """输出 [自适应] 日志：样本数、均值、标准差、当前阈值。"""
        history = self._rate_history
        logger.info("[自适应] 样本=%s mean=%.2f stdev=%.2f 阈值(进入=%.2f 解除=%.2f)",
                    len(history), *_rate_moments(tuple(history)), *self._detector.thresholds(self))

    def _maybe_sample_rate(self, now_ts: float) -> None:
        """每 60 秒记录一次当前窗口弹幕数，不补断档样本。"""
        if self._last_rate_sample_ts and now_ts - self._last_rate_sample_ts < 60:
            return
        # 采样前先剪枝，保证取的是当前窗口的计数
        self._prune_cold_window(now_ts)
        self._rate_history.append(len(self._danmaku_ts))
        self._last_rate_sample_ts = now_ts
        # 仅 adaptive / relative 模式 + 样本充足时输出 [自适应] 日志
        if (self.cfg.cold_mode in ("adaptive", "relative")
                and len(self._rate_history) >= self.cfg.adaptive_min_samples):
            self._log_adaptive_threshold()

    # ----- 冷场检测 -----
    def _check_cold(self, now_ts: float) -> None:
        """只在状态翻转时通知，首次正常无需发送解除事件。"""
        self._prune_cold_window(now_ts)
        count = len(self._danmaku_ts)
        enter_t, exit_t = self._detector.thresholds(self)
        if count < enter_t:
            cold, threshold = True, enter_t
            message = "[冷场] 近%ss 弹幕仅 %s 条（进入阈值 %s），直播间进入冷场状态 ts=%s"
        elif count >= exit_t:
            cold, threshold = False, exit_t
            message = "[冷场解除] 近%ss 弹幕 %s 条（解除阈值 %s），冷场结束 ts=%s"
        else:
            return  # 之间维持现状（迟滞防抖，不输出事件）
        if self._is_cold is cold:
            return
        if not cold and self._is_cold is None:
            self._is_cold = False  # 首次判定即正常，不输出事件，仅置状态
            return
        logger.info(message, self.cfg.cold_window_seconds, count, threshold, int(now_ts))
        self._is_cold = cold
        self._record_cold_event("cold_start" if cold else "cold_end", now_ts, count, threshold)

    def _record_cold_event(self, event_name: str, now_ts: float,
                           count: int, threshold: float) -> None:
        """记录冷场翻转事件到 history，并触发回调。"""
        event = {"event": event_name, "ts": int(now_ts),
                 "count": int(count), "threshold": float(threshold)}
        self._cold_events.append(event)
        self._fire_event(event)

    def _fire_event(self, event: Dict[str, Any]) -> None:
        """触发外部回调；异常被 try/except 包住避免影响主流程。"""
        if self._on_event is None:
            return
        try:
            self._on_event(event)
        except Exception as e:
            logger.warning("冷场事件回调抛异常，已忽略: %s event=%r", e, event)

    def tick(self, now_ts: float) -> None:
        """在无新消息时也采样速率、推进冷场和快照，不增加累计记录数。"""
        self._maybe_sample_rate(now_ts)
        self._check_cold(now_ts)
        self._last_tick_ts = now_ts
        self._maybe_snapshot(now_ts)

    # ----- 主喂入入口 -----
    def feed(self, record: Dict[str, Any]) -> None:
        """喂入一条 record，更新所有统计并触发冷场判定。"""
        ts = int(record.get("ts") or 0)
        msg_type = record.get("type") or ""
        uid = str(record.get("user_id") or record.get("user_hash") or "")
        uname, text = record.get("uname") or "", record.get("text") or ""
        self._detect_ts_jump(ts)
        self._last_record_ts = ts
        self._window_start_ts = self._window_start_ts or ts
        self.total_records += 1
        self._type_counts[msg_type] += 1

        # 抖音游客和无 ID 事件仍计入分布、冷场和代表弹幕，不参与用户活跃度。
        spoken = msg_type == "danmaku"
        if spoken:
            self._danmaku_ts.append(ts)
            self._recent_danmaku.append({"uname": uname, "text": text, "ts": ts})
        if uid and uid != self._GUEST_USER_ID and (spoken or msg_type == "gift"):
            if spoken:
                self._user_total[uid] += 1
            recent = self._user_recent if spoken else self._user_gift_recent
            if uid not in recent:
                recent[uid] = deque()
            recent[uid].append(ts)
            self._prune_user(uid, ts)
            if uname:
                self._user_uname[uid] = uname
        if spoken:
            self._word_counts.update(tokenize(text, self._stopwords))
        self.tick(ts)
        self._prune_counter += 1
        if self._prune_counter >= 100:
            self._prune_counter = 0
            self._prune_all_users(ts)

    # ----- 快照输出 -----
    def _maybe_snapshot(self, now_ts: float) -> None:
        """按 snapshot_interval_seconds 周期输出活跃快照 + 统计快照。"""
        if self._last_snapshot_ts == 0.0:
            # 首次：记录起点但不立即输出（避免启动瞬间刷屏）
            self._last_snapshot_ts = now_ts
            return
        if now_ts - self._last_snapshot_ts < self.cfg.snapshot_interval_seconds:
            return
        self._log_activity_snapshot(now_ts)
        self._log_stats_snapshot(now_ts)
        self._last_snapshot_ts = now_ts

    def _log_activity_snapshot(self, now_ts: float) -> None:
        """输出活跃用户 Top N 到日志（含 score / gift_count）。"""
        top = self._compute_active_top(now_ts)
        if not top:
            logger.info("[活跃快照] 近%s分钟无活跃用户 ts=%s",
                        self.cfg.activity_window_minutes, int(now_ts))
            return
        parts = [
            f"{i+1}.{u['uname'] or u['user_id']}"
            f"(发言{u['recent_count']}/礼{u['gift_count']}/分{u['score']:.1f}/总{u['total_count']})"
            for i, u in enumerate(top)
        ]
        logger.info("[活跃快照] 近%s分钟 Top%s: %s ts=%s",
                    self.cfg.activity_window_minutes, len(top), " ".join(parts), int(now_ts))

    def _log_stats_snapshot(self, now_ts: float) -> None:
        """输出消息类型分布 + 高频词到日志。"""
        dist = " ".join(f"{k}={v}" for k, v in sorted(self._type_counts.items()))
        top_words = self._word_counts.most_common(self.cfg.top_words_n)
        words_str = " ".join(f"{w}({c})" for w, c in top_words)
        logger.info("[统计快照] 类型分布: %s | 高频词Top%s: %s | 累计记录=%s ts=%s",
                    dist or "(无)", self.cfg.top_words_n, words_str or "(无)",
                    self.total_records, int(now_ts))

    # ----- 计算（供 get_snapshot / 日志共用，只读） -----
    def _compute_active_top(self, now_ts: float) -> List[Dict[str, Any]]:
        """只读统计窗口内发言和礼物，按加权分、累计发言数降序。"""
        cutoff = now_ts - self.cfg.activity_window_minutes * 60
        rows = []
        for uid in self._active_users():
            recent = sum(t >= cutoff for t in self._user_recent.get(uid, ()))
            gifts = sum(t >= cutoff for t in self._user_gift_recent.get(uid, ()))
            if recent or gifts:
                score = recent * 1.0 + gifts * self.cfg.gift_weight
                rows.append(_Activity(uid, self._user_uname.get(uid, ""), recent, gifts,
                                      round(score, 2), self._user_total.get(uid, 0)))
        rows.sort(key=lambda row: (row.score, row.total_count), reverse=True)
        return [row._asdict() for row in rows[: self.cfg.active_top_n]]

    def get_snapshot(self) -> Dict[str, Any]:
        """只读快照，窗口剪枝只在 feed/tick 中执行。"""
        now_ts = self._last_tick_ts or time.time()
        # 冷场计数只读统计：不调 _prune_cold_window，直接 sum 窗口内 ts
        cold_cutoff = now_ts - self.cfg.cold_window_seconds
        cold_count = sum(1 for t in self._danmaku_ts if t >= cold_cutoff)
        # 阈值取最近一次 detector 计算结果（仅 adaptive 模式有意义）
        enter_t, exit_t = self._detector.thresholds(self)
        top_words = self._word_counts.most_common(self.cfg.top_words_n)
        # 只复制最近 50 条，按时间正序展示，并补充相对年龄。
        latest = list(islice(reversed(self._recent_danmaku), 50))
        return {
            "ts": int(now_ts),
            "window": {
                "start_ts": int(self._window_start_ts) if self._window_start_ts else 0,
                "end_ts": int(now_ts),
                "duration_sec": int(now_ts - self._window_start_ts) if self._window_start_ts else 0,
            },
            "cold_window": {
                "is_cold": bool(self._is_cold),
                "count": cold_count,
                "threshold_enter": enter_t,
                "threshold_exit": exit_t,
                "window_seconds": self.cfg.cold_window_seconds,
                "mode": self.cfg.cold_mode,
            },
            "cold_events": list(self._cold_events),
            "active_top": self._compute_active_top(now_ts),
            "type_distribution": dict(self._type_counts),
            "top_words": [{"word": w, "count": c} for w, c in top_words],
            "representative_danmaku": [
                {**d, "age_sec": max(0, int(now_ts - d["ts"]))} for d in reversed(latest)
            ],
            "total_records": self.total_records,
        }


# ================================================================ 队列消费入口（实时旁路）
def run_analyzer(q: "queue.Queue", cfg: AnalyzerConfig,
                 stop_event: Optional[threading.Event] = None,
                 on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
                 on_snapshot: Optional[Callable[[Dict[str, Any]], None]] = None,
                 snapshot_interval_seconds: int = 60) -> None:
    """None 哨兵或 stop_event 停止消费。周期回调按真实时间节流，首点不推送。"""
    analyzer = DanmuAnalyzer(cfg, on_event=on_event)
    logger.info(
        "规则分析线程已启动 cold_mode=%s cold_window=%ss enter=%s exit=%s snapshot=%ss",
        cfg.cold_mode, cfg.cold_window_seconds, cfg.cold_enter_threshold,
        cfg.cold_exit_threshold, snapshot_interval_seconds,
    )
    last_push = 0.0
    while stop_event is None or not stop_event.is_set():
        try:
            record = q.get(timeout=1.0)
        except queue.Empty:
            now = time.time()
            analyzer.tick(now)  # 长静默时仍推进冷场
        else:
            if record is None:
                break
            try:
                analyzer.feed(record)
            except Exception as e:
                logger.warning("分析 record 失败: %s record=%r", e, record)
            now = time.time()

        # 推送按真实时间节流，首点只记起点，不能用弹幕的时间戳。
        if on_snapshot is None:
            continue
        if not last_push:
            last_push = now
        elif now - last_push >= snapshot_interval_seconds:
            last_push = now
            try:
                on_snapshot(analyzer.get_snapshot())
            except Exception as e:
                logger.warning("周期快照回调异常，已忽略: %s", e)
    logger.info("规则分析线程已退出，共处理 %s 条记录", analyzer.total_records)


# ================================================================ 历史回放入口
def replay_jsonl(path: str, cfg: AnalyzerConfig, realtime: bool = False,
                  on_event: Optional[Callable[[Dict[str, Any]], None]] = None
                  ) -> DanmuAnalyzer:
    """每条记录先 tick 再 feed。realtime 依时间差节流，每次最多等待 5 秒。"""
    analyzer = DanmuAnalyzer(cfg, on_event=on_event)
    logger.info("回放开始 file=%s realtime=%s cold_mode=%s",
                path, realtime, cfg.cold_mode)
    def warn_invalid(line, error):
        logger.warning("跳过非 JSON 行: %s (%s)", line[:60], error)

    last_ts: Optional[int] = None
    for record in iter_jsonl(path, skip_errors=Exception, on_error=warn_invalid):
        ts = int(record.get("ts") or 0)
        if realtime and last_ts is not None and ts > last_ts:
            time.sleep(min(ts - last_ts, 5.0))
        analyzer.tick(ts)
        analyzer.feed(record)
        last_ts = ts
    # 回放结束后输出最终快照
    final_ts = last_ts or int(time.time())
    analyzer._log_activity_snapshot(final_ts)
    analyzer._log_stats_snapshot(final_ts)
    logger.info("回放结束 共处理 %s 条记录", analyzer.total_records)
    return analyzer


# ================================================================ CLI
def _setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="抖音弹幕规则统计层（v2）")
    parser.add_argument("--replay", metavar="JSONL_PATH",
                        help="从历史 JSONL 回放验证规则逻辑")
    parser.add_argument("--config", default=DEFAULT_CONFIG_PATH,
                        help=f"配置文件路径（默认 {DEFAULT_CONFIG_PATH}）")
    parser.add_argument("--realtime", action="store_true",
                        help="回放时按记录 ts 节流模拟实时（默认全速回放）")
    parser.add_argument("--snapshot", action="store_true",
                        help="回放结束后输出最终实时指标 JSON（get_snapshot 结果）")
    parser.add_argument(
        "--cold-mode", choices=["fixed", "adaptive"], default=None,
        help="覆盖配置中的 cold_mode（fixed=v1 单阈值回归；adaptive=自适应基线）"
             "；不指定则用 config.json 中的值",
    )
    return parser.parse_args()


def main() -> int:
    _setup_logging()
    args = _parse_args()
    cfg = load_analyzer_config(args.config)
    # CLI 覆盖 cold_mode（便于论文对比实验，不修改 config.json）
    if args.cold_mode is not None and args.cold_mode != cfg.cold_mode:
        logger.info("[CLI 覆盖] cold_mode: %s → %s", cfg.cold_mode, args.cold_mode)
        # 直接改字段：__post_init__ 已确保 exit>enter，cold_mode 仅影响 detector 选择
        cfg.cold_mode = args.cold_mode

    if args.replay:
        if not os.path.exists(args.replay):
            logger.error("回放文件不存在: %s", args.replay)
            return 1
        analyzer = replay_jsonl(args.replay, cfg, realtime=args.realtime)
        if args.snapshot:
            print(json.dumps(analyzer.get_snapshot(), ensure_ascii=False, indent=2))
        return 0

    # 无 --replay 时仅打印配置说明，避免误启动空跑
    logger.info("analyzer.py 当前为分析模块，无 --replay 时不独立运行。")
    logger.info("实时模式由 main.py 自动起 daemon 线程调用 run_analyzer。")
    logger.info("回放测试: python analyzer.py --replay data/danmu_douyin_YYYY-MM-DD.jsonl")
    logger.info("对比实验: python analyzer.py --replay data/xxx.jsonl --cold-mode fixed|adaptive")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
