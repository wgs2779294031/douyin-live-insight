#!/usr/bin/env python
"""通过已登录的同源浏览器页面查询主播资料，按需启动采集。

profile/other 返回 live_status、room_id_str 和 JSON 字符串 room_data。
main.py 需要 room_data.owner.web_rid，不能用 19 位内部房间号替代。
资料受限时仅把缓存的 web_rid 当线索，房间接口须同时确认主播身份和直播状态。
平台仍可能要求人工登录或验证，无法确认的探测不计入下播次数。

用法
----
    # 只看状态（单次）
    python scripts/watch_anchor_live.py --sec-uid <ms4w...> --once

    # 蹲到开播为止（每 60s 一查），开播后自动起采集
    python scripts/watch_anchor_live.py --sec-uid <ms4w...> --tag "就业-冤种小徐" --start

    # 只蹲不采集（把命令打出来，自己决定何时起）
    python scripts/watch_anchor_live.py --sec-uid <ms4w...> --tag "就业-冤种小徐"

前置：浏览器已用 `--remote-debugging-port=9222` 起好、且**有一个 www.douyin.com 的标签页**
（同源才能带 cookie fetch）。真机启动命令见 douyin-web-channel 技能 §二。

产物：``data/watch_<tag>.jsonl``（每次轮询一行，含 live_status / web_rid / room_id / 在线人数）。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import shutil
from pathlib import Path
from typing import Any, Dict, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import notify  # noqa: E402  告警推送（缺凭据/失败时静默，不拖垮监控）

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from scripts.local_installation import bootstrap_entry, installed_layout
bootstrap_entry()
from file_lock import atomic_json, file_lock  # noqa: E402
from scripts.local_context import (activate_customer_environment, browser_owner_valid,
    customer_stop_requested, load_customer_context)
from scripts.monitoring_alerts import (MonitoringAlertState, deliver_event,
    business_filename_unique, latest_business_timestamp, target_watch_enabled)
from scripts.watch_records import classify_env_failure, is_confirmed_offline, read_object
from config import RoomConfig

CUSTOMER = load_customer_context()
activate_customer_environment(CUSTOMER)
DATA = Path(CUSTOMER["data"]) if CUSTOMER else ROOT / "data"


def _notify(*args, **kwargs):
    if CUSTOMER:
        kwargs["config_path"] = CUSTOMER["config"]
    return notify.send_text(*args, **kwargs)


PROFILE_API = ("https://www.douyin.com/aweme/v1/web/user/profile/other/"
               "?device_platform=webapp&aid=6383&channel=channel_pc_web"
               "&publish_video_strategy_type=2&source=channel_pc_web"
               "&sec_user_id={sec}&update_version_code=170400")

def resolve_node(env: Optional[Dict[str, str]] = None, *, fallbacks=()) -> str:
    """Prefer the installed runtime, then an explicit executable, then PATH."""
    installed = installed_layout()
    if installed is not None:
        selected = installed["node"]
        if not selected.is_file():
            raise NodeExecutableNotFound("客户安装缺少固定的 Node.js")
        return str(selected)
    for candidate in ((os.environ if env is None else env).get("WATCH_NODE"), *fallbacks):
        if candidate and Path(candidate).exists():
            return candidate
    node = shutil.which("node")
    return node if node and Path(node).exists() else "node"


class NodeExecutableNotFound(RuntimeError):
    """A missing local dependency is a configuration error, not browser failure."""


def resolve_cdp(env: Optional[Dict[str, str]] = None) -> str:
    bundled = ROOT / "scripts/cdp.mjs"
    if installed_layout() is not None:
        return str(bundled)
    custom = (os.environ if env is None else env).get("WATCH_CDP")
    if custom and Path(custom).exists():
        return custom
    return str(bundled) if bundled.exists() else custom or "cdp.mjs"

_JS_TMPL = (
    "(async()=>{const sec=%s;const u=%s;"
    "try{const r=await fetch(u,{credentials:'include'});const j=await r.json();"
    "const x=j.user||{};return JSON.stringify({ok:true,code:j.status_code,msg:j.status_msg,"
    "live_status:x.live_status,room_id_str:x.room_id_str,room_data:x.room_data||null,"
    "nick:x.nickname,fans:x.follower_count});}"
    "catch(e){return JSON.stringify({ok:false,err:String(e)});}})()"
)


def _q(s: str) -> str:
    """把 python 字符串塞进 JS 单引号字面量。"""
    return "'" + str(s).replace("\\", "\\\\").replace("'", "\\'") + "'"


def build_js(sec_uid: str) -> str:
    return _JS_TMPL % (_q(sec_uid), _q(PROFILE_API.format(sec=sec_uid)))


def _run_command(command, timeout, **options):
    # Node 的中文输出按 UTF-8 解码，避免 Windows 默认编码造成空响应。
    return subprocess.run(command, cwd=str(ROOT), timeout=timeout, capture_output=True,
                          encoding="utf-8", errors="replace",
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **options)


def cdp_eval(node: str, cdp: str, js: str, target_url: Optional[str], timeout: int = 40) -> str:
    if CUSTOMER and not browser_owner_valid(CUSTOMER):
        raise RuntimeError("customer browser ownership unavailable")
    env = dict(os.environ)
    if target_url:
        env["CDP_TARGET_URL"] = target_url
    try:
        p = _run_command([node, cdp, "eval", js], timeout, text=True, env=env)
    except FileNotFoundError as exc:
        raise NodeExecutableNotFound("未找到 Node.js 可执行文件，请安装 Node.js 或设置 WATCH_NODE") from exc
    if p.returncode != 0:
        raise RuntimeError((p.stderr or "").strip()
                           or "cdp eval 失败（浏览器没起 / 没有可定位的标签页？）")
    return (p.stdout or "").strip()


def _stamp():
    return {"ts": int(time.time()), "time": time.strftime("%Y-%m-%d %H:%M:%S")}


def poll_once(node: str, cdp: str, sec_uid: str, target_url: Optional[str]) -> Dict[str, Any]:
    raw = cdp_eval(node, cdp, build_js(sec_uid), target_url)
    try:
        data = json.loads(raw)
    except Exception as e:
        raise RuntimeError("浏览器返回非 JSON：%s（%s）" % (raw[:200], e)) from e
    if not data.get("ok"):
        raise RuntimeError("页面 fetch 失败：%s" % data.get("err"))

    out = _stamp()
    out.update((k, data.get(k)) for k in ("live_status", "room_id_str", "nick", "fans"))
    out.update(web_rid=None, room_status=None, user_count=None, title=None,
               api_code=data.get("code"), api_msg=data.get("msg"))  # 保留原值（如 blocked）
    rd = data.get("room_data")
    if rd:
        try:
            rdo = json.loads(rd) if isinstance(rd, str) else rd
            out["web_rid"] = (rdo.get("owner") or {}).get("web_rid")
            out["room_status"] = rdo.get("status")
            out["user_count"] = rdo.get("user_count")
            out["title"] = rdo.get("title")
        except Exception as e:
            out["room_data_parse_error"] = str(e)
    out["is_live"] = bool(out["web_rid"]) and (out.get("live_status") == 1
                                               or out.get("room_status") == 2)
    return out


def cached_web_rid(tag: str) -> Optional[str]:
    """A cached room number is only a lookup hint; it does not prove identity."""
    if not tag or any(c in '/\\:*?"<>|' for c in tag):
        return None
    path = DATA / ("watch_%s.config.json" % tag)
    rooms = read_object(path, "utf-8-sig").get("rooms")
    if not isinstance(rooms, list):
        return None
    matches = [r.get("room_id") for r in rooms if isinstance(r, dict) and r.get("label") == tag]
    if len(matches) != 1 or type(matches[0]) not in (str, int):
        return None
    rid = str(matches[0])
    return rid if rid.isascii() and rid.isdigit() and rid.strip("0") else None


def build_room_enter_js(sec_uid: str, rid: str) -> str:
    # Compare owner identity inside the page. Do not return raw owner or signed URLs.
    return r"""(async () => {
        const expected = %s, rid = %s;
        if (!['https://www.douyin.com','https://live.douyin.com'].includes(location.origin))
            return {reason:'unexpected_origin'};
        try {
            const url = new URL('https://live.douyin.com/webcast/room/web/enter/');
            url.search = new URLSearchParams({aid:'6383', device_platform:'web', web_rid:rid});
            const res = await fetch(url, {credentials:'include', cache:'no-store', redirect:'error'});
            if (!res.ok) return {reason:'http_failure'};
            const j = await res.json();
            if (j?.status_code !== 0) return {reason:'api_failure'};
            const items = j.data?.data;
            if (!Array.isArray(items) || items.length !== 1) return {reason:'unconfirmed_room'};
            const info = items[0]?.room_info || items[0];
            const room = info?.room || info;
            const owner = info?.owner || room?.owner;
            if (!expected || owner?.sec_uid !== expected) return {reason:'owner_unconfirmed'};
            const roomId = room.id_str || (typeof room.id === 'string' ? room.id : '');
            if (room.status !== 2 || typeof roomId !== 'string' || !/^[1-9][0-9]*$/.test(roomId))
                return {reason:'live_unconfirmed'};
            return {reason:'verified_live', room_id_str:roomId,
                    nick:owner.nickname, title:room.title, user_count:room.user_count};
        } catch (_) { return {reason:'request_failed'}; }
    })()""" % (json.dumps(sec_uid), json.dumps(rid))


def poll_with_fallback(node: str, cdp: str, sec_uid: str, target_url: str, tag: str) -> Dict[str, Any]:
    try:
        primary = poll_once(node, cdp, sec_uid, target_url)
        kind = classify_env_failure(primary)
        if _probe_status(primary, kind) != "unknown":
            return primary
        reason = "profile_blocked_or_empty" if kind == "auth" else "profile_unconfirmed"
    except NodeExecutableNotFound:
        raise
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError, AttributeError, TypeError) as exc:
        reason = "profile_blocked_or_empty" if "blocked" in str(exc).lower() else "profile_request_failed"

    result = {**_stamp(), "profile_error": reason, "error": reason, "is_live": False}
    rid = cached_web_rid(tag)
    if not rid:
        result["room_enter_result"] = "no_cached_room"
        return result
    try:
        details = json.loads(cdp_eval(node, cdp, build_room_enter_js(sec_uid, rid), target_url))
    except NodeExecutableNotFound:
        raise
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError):
        details = None
    outcome = details.get("reason") if isinstance(details, dict) else None
    internal = details.get("room_id_str") if isinstance(details, dict) else None
    if outcome != "verified_live" or not (isinstance(internal, str) and internal.isascii()
                                          and internal.isdigit() and internal.strip("0")):
        safe = ("unexpected_origin", "http_failure", "api_failure", "unconfirmed_room",
                "owner_unconfirmed", "live_unconfirmed", "request_failed")
        result["room_enter_result"] = outcome if outcome in safe else "request_failed"
        return result
    return {**_stamp(),
            "is_live": True, "live_status": None, "room_status": 2, "web_rid": rid,
            "room_id_str": internal, "nick": details.get("nick"),
            "title": details.get("title"), "user_count": details.get("user_count"),
            "api_code": 0, "probe_source": "room_enter_fallback", "profile_error": reason}


def _append(out_path: Path, rec: Dict[str, Any]) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


# 登录态或通道受限时降频重试，恢复后继续采集。
ASSIST_STREAK = 3        # 连续多少轮环境异常才判定「需要人工」
ASSIST_RETRY_SECONDS = 300  # 等待人工期间的重试间隔（降频，别 60s 打一次风控）

COLLECTOR_FAST_EXIT_SECONDS = 180.0  # 存活短于这个算「刚起就退」
COLLECTOR_FUSE = 4                   # 连续这么多次刚起就退 → 暂停自动重启
COLLECTOR_PAUSE_SECONDS = 900.0      # 暂停多久后自动再试（不永久放弃）
COLLECTOR_HEALTHY_SECONDS = 600.0    # 跑满这么久算健康，清零快速退出计数


def _probe_status(rec, kind):
    """资料接口和客户告警共用的有效响应判据。"""
    if kind is not None or rec.get("api_code") not in (None, 0):
        return "unknown"
    if rec.get("is_live") is True and rec.get("web_rid"):
        return "live"
    return "offline" if is_confirmed_offline(rec, kind) else "unknown"


def _announce_assist(streak: int) -> None:
    print("[探测] 连续 %d 轮未能确认主播开播状态，将间隔至少 %d 秒重试。"
          % (streak, ASSIST_RETRY_SECONDS))


def _customer_monitoring_step(state, tag, rec, kind, *, sec_uid, file_tag=None,
                              now=None, wall_now=None):
    """Observe one installed-role sample without changing collection decisions."""
    if not CUSTOMER:
        return None

    def active():
        # A slow probe or delivery may span a disable/stop request.
        current = False if _stopping() else target_watch_enabled(CUSTOMER["roster"], tag, sec_uid)
        if current is False:
            state.retire()
        elif current is None:
            state.pause()
        return current is True

    def permitted():
        return (not customer_stop_requested(CUSTOMER, allow_parent=True, strict=True)
                and target_watch_enabled(CUSTOMER["roster"], tag, sec_uid) is True)

    if not active():
        return state.snapshot()
    now = time.monotonic() if now is None else now
    wall_now = time.time() if wall_now is None else wall_now
    event = state.observe(now=now, wall_now=wall_now, probe=_probe_status(rec, kind),
        probe_ts=rec.get("ts"), active=True,
        business_ts=latest_business_timestamp(DATA, tag, wall_now, file_tag=file_tag)
        if business_filename_unique(CUSTOMER["roster"], tag, file_tag) else None)
    if event is not None and active():
        if deliver_event(state, event, tag, now, _notify, permitted=permitted):
            print("[通知] 持续异常%s已发送。" % ("恢复" if event.action == "recovery" else "提醒"))
        else:
            active()
            print("[通知] 持续异常通知未送达；仅在目标仍启用时按限频重试。")
    return state.snapshot()


HEAL_COOLDOWN_SECONDS = 90.0   # 通道自愈的最小间隔（多实例并发也各自限频，防反复导航）


def heal_channel(node: str, cdp: str, target_url: str) -> Optional[str]:
    """通道自愈（2026-10-05 实测新增）：定位页面是「假 douyin.com」时自动导航修复。

    实测场景：Chrome 被非正常关闭后重启走崩溃恢复，启动参数里的 URL 被忽略，
    标签页实际停在 about:blank（/json 里 url 仍显示 douyin.com，不可信）→
    页面内 fetch 全部 Failed to fetch，六实例同时报 [需人工协助]。
    导航结果仅说明页面操作是否成功，下一次探测再确认主播状态。

    返回动作描述字符串；页面本身健康返回 None（不动）。
    """
    probe = ('JSON.stringify({href:location.href,ready:document.readyState,'
             'title:document.title})')
    try:
        st = json.loads(cdp_eval(node, cdp, probe, target_url, timeout=20))
        if ("douyin.com" in st.get("href", "")
                and st.get("ready") == "complete" and st.get("title")):
            return None
    except Exception:
        pass  # eval 本身失败（端口死/页面异常）也走修复；goto 再失败由下轮兜底
    if CUSTOMER and not browser_owner_valid(CUSTOMER):
        return "客户浏览器身份待确认，未导航未知浏览器"
    try:
        r = _run_command([node, cdp, "goto", "https://www.douyin.com"], 60, text=True)
        if r.returncode == 0 and '"url"' in (r.stdout or ""):
            return "已发起监控页面重新导航，开播状态待下轮探测确认"
    except (OSError, subprocess.SubprocessError):
        pass  # 导航失败不代表下播，等待新探测，不中断已有采集。
    return "监控页面重新导航未成功，等下轮探测"


def make_config(web_rid: str, tag: str, llm: bool, template: Path) -> Path:
    """基于现有 config.json 生成只含目标房间的配置（落盘文件名带 tag）。"""
    template = Path(template)
    out = DATA / ("watch_%s.config.json" % tag)
    # Same lock order as board_llm: fresh main read -> derived copy write.
    # Holding the main lock prevents an older derived llm snapshot from being
    # published after the settings transaction has synchronized a newer one.
    with file_lock(template):
        cfg = json.loads(template.read_text(encoding="utf-8"))
        if CUSTOMER:
            if template.resolve() != Path(CUSTOMER["config"]):
                raise ValueError("customer watch template does not match this instance")
            cfg["output_dir"] = CUSTOMER["data"]
        cfg["rooms"] = [{"room_id": web_rid, "label": tag, "llm": llm, "feishu": False}]
        cfg.pop("web_rid", None)
        out.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(out):
            atomic_json(out, cfg, indent=2)
    return out


def start_collector(cfg_path: Path, llm: bool) -> subprocess.Popen:
    if _stopping():
        raise KeyboardInterrupt
    py = ROOT / ".venv" / "Scripts" / "python.exe"
    exe = CUSTOMER["python"] if CUSTOMER else str(py) if py.exists() else sys.executable
    cmd = [exe, *(["-B"] if installed_layout() is not None else []), str(ROOT / "main.py"), "--config", str(cfg_path)]
    if llm:
        cmd.append("--llm")
    # cfg_path.stem 形如 watch_<标签>.config，去掉 .config 后缀 = SOP 产物名 watch_<标签>.collector.log
    log = open(DATA / (cfg_path.stem.replace(".config", "") + ".collector.log"),
               "a", encoding="utf-8")
    print("[采集] 启动：%s" % " ".join(cmd))
    return subprocess.Popen(
        cmd, cwd=str(ROOT), stdout=log, stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def rebuild_dashboard(timeout: float = 60.0) -> bool:
    """在 watch 退出前有界等待重算，避免后台构建被本轮 Job 一并回收。"""
    dash = str(Path(__file__).resolve().parent / "dashboard_build.py")
    try:
        result = _run_command([sys.executable, dash], timeout)
    except subprocess.TimeoutExpired:
        print("[监控] 看板重算超时（不影响监控）")
        return False
    except OSError as exc:
        print("[监控] 看板重算启动失败（%s，不影响监控）" % type(exc).__name__)
        return False
    if result.returncode != 0:
        print("[监控] 看板重算失败 rc=%s（不影响监控）" % result.returncode)
        return False
    print("[监控] 看板重算完成")
    return True


def plan_collector(started: bool, rc: Optional[int], alive_seconds: float,
                   restarts: int, fast_exits: int, paused_until: float,
                   now: float, fuse: int = COLLECTOR_FUSE,
                   healthy_seconds: float = COLLECTOR_HEALTHY_SECONDS,
                   pause_seconds: float = COLLECTOR_PAUSE_SECONDS,
                   fast_exit_seconds: float = COLLECTOR_FAST_EXIT_SECONDS):
    """按进程退出码和存活时间返回 (action, restarts, fast_exits, paused_until)。

    start/restart 才能启动进程，alive/paused 继续探测，fuse 仅在进入冷却时告警。
    """
    if not started:
        return "start", restarts, fast_exits, paused_until
    if rc is None:
        # 持续健康则清零历史秒退；暂停期间不重复统计同一次退出。
        return "alive", restarts, 0 if alive_seconds >= healthy_seconds else fast_exits, paused_until
    if now < paused_until:
        return "paused", restarts, fast_exits, paused_until

    restarts += 1
    fast_exits = fast_exits + 1 if alive_seconds < fast_exit_seconds else 0
    if fast_exits >= fuse:
        # 熔断：计数归零 + 冷却一段时间。不永久放弃 —— 配置修好后自动恢复。
        return "fuse", restarts, 0, now + pause_seconds
    return "restart", restarts, fast_exits, paused_until


def _stopping():
    return CUSTOMER and customer_stop_requested(CUSTOMER, allow_parent=True)


class _Collector:
    """单场采集生命周期。只有确认直播才检查重启，未知探测不推进下播计数。"""

    def __init__(self, args, tag):
        self.args, self.tag = args, tag
        self.proc = self.file_tag = None
        self.started_at = self.paused_until = 0.0
        self.restarts = self.fast_exits = self.offline = 0
        self.resume_room = os.environ.get("WATCH_RESUME_ROOM_ID")
        self.prompted = False
        self.fail_streak = 0
        self.failure = None
        self.last_heal = 0.0

    def record_probe(self, rec, rnd, out_path, alert):
        """更新当前主播的探测状态，先落盘，再自愈和处理开下播。"""
        kind = classify_env_failure(rec)
        if alert is not None:
            # 安装版由 watcher 负责持续异常通知，诊断异常不得变成下播或泄露上游异常。
            try:
                rec["monitoring_alert"] = _customer_monitoring_step(
                    alert, self.tag, rec, kind, sec_uid=self.args.sec_uid, file_tag=self.file_tag)
            except Exception:
                rec["monitoring_alert"] = {"status": "check_unavailable"}
        if kind is None:
            if self.fail_streak >= ASSIST_STREAK:
                rec["probe_transition"] = "confirmed_again"
                print("[探测] 本轮已重新确认主播开播状态（轮 %d）。" % rnd)
            self.fail_streak = 0
        else:
            self.fail_streak = self.fail_streak + 1 if kind == self.failure else 1
            if self.fail_streak == ASSIST_STREAK:
                rec["probe_transition"] = "sustained_unknown"
                _announce_assist(self.fail_streak)
        self.failure = kind
        _append(out_path, rec)
        if kind == "channel" and time.time() - self.last_heal >= HEAL_COOLDOWN_SECONDS:
            self.last_heal = time.time()
            action = heal_channel(self.args.node, self.args.cdp, self.args.target_url)
            if action:
                print("[页面检查] %s" % action)
        return self.observe(rec, kind, rnd)

    def observe(self, rec, kind, rnd):
        """返回 True 表示已收到两次明确的下播响应，应结束本场。"""
        if rec.get("is_live"):
            self.offline = 0
            print("[轮 %d] ★开播 %s | web_rid=%s room_id=%s 在线=%s | %s"
                  % (rnd, rec.get("nick"), rec.get("web_rid"), rec.get("room_id_str"),
                     rec.get("user_count"), rec.get("title")))
            if self.args.start:
                self.ensure_live(rec)
            elif not self.prompted:
                print("[监控] 采集命令（自取）：")
                print("    .venv\\Scripts\\python.exe main.py --room %s  # 注意：--room 落盘文件名不带 tag"
                      % rec.get("web_rid"))
                print("    或（带 tag，推荐）：先写 rooms 再 python main.py --config <cfg>")
                self.prompted = True
        elif not is_confirmed_offline(rec, kind):
            print("[轮 %d] 探测异常（%s），本轮不判定开播状态；采集器%s"
                  % (rnd, kind, "保持运行" if self.proc is not None else "未启动"))
        elif self.proc is None or not self.args.start:
            print("[轮 %d] 未开播 live_status=%s nick=%s"
                  % (rnd, rec.get("live_status"), rec.get("nick")))
        else:
            self.offline += 1
            print("[轮 %d] 未在播（连续 %d 次）" % (rnd, self.offline))
            if self.offline >= 2:
                print("[监控] 已下播，停止采集。")
                _notify("[竞品监控] 已确认下播，准备结束采集：%s" % self.tag,
                        key="offline-%s" % self.tag, cooldown=600.0)
                return True
        return False

    def ensure_live(self, rec):
        proc, tag = self.proc, self.tag
        alive = time.time() - self.started_at if proc is not None else 0.0
        action, self.restarts, self.fast_exits, self.paused_until = plan_collector(
            started=proc is not None, rc=proc.poll() if proc is not None else None,
            alive_seconds=alive, restarts=self.restarts, fast_exits=self.fast_exits,
            paused_until=self.paused_until, now=time.time())
        if action == "fuse":
            print("[采集] ⛔ 连续刚起就退，暂停自动重启 %.0fs（探测继续）" % COLLECTOR_PAUSE_SECONDS)
            _notify("[竞品监控][需人工处理] %s：采集连续 %d 次刚起就退，"
                    "已暂停自动重启 %.0f 分钟，之后自动再试"
                    % (tag, COLLECTOR_FUSE, COLLECTOR_PAUSE_SECONDS / 60),
                    key="collector-fuse-%s" % tag, cooldown=1800.0)
            return
        if action == "restart":
            print("[采集] ⚠️ 上一轮采集已退出 rc=%s（存活 %.0fs，本场第 %d 次重启）"
                  % (proc.returncode, alive, self.restarts))
            _notify("[竞品监控][采集中断] %s：采集进程退出 rc=%s（存活 %.0fs），准备第 %d 次重启"
                    % (tag, proc.returncode, alive, self.restarts),
                    key="collector-restart-%s" % tag, cooldown=900.0)
        elif action != "start":
            return

        web_rid = str(rec["web_rid"])
        cfg_path = make_config(web_rid, tag, self.args.llm, Path(self.args.config))
        print("[监控] 已生成配置：%s" % cfg_path)
        self.proc = start_collector(cfg_path, self.args.llm)
        self.file_tag = RoomConfig(room_id=web_rid, label=tag).file_tag()
        self.started_at = time.time()
        if proc is None:
            if self.resume_room and self.resume_room == rec.get("room_id_str"):
                print("[监控] 维护前已确认同一场直播，本次不重复推送开播消息。")
            else:
                _notify("[竞品监控] ★开播 %s | %s | web_rid=%s，采集进程已启动"
                        % (rec.get("nick"), rec.get("title") or "无标题", web_rid),
                        key="live-%s" % tag, cooldown=600.0)
        self.resume_room = None

    def stop(self):
        proc = self.proc
        if proc is None:
            return
        print("[监控] 终止采集进程 pid=%s" % proc.pid)
        if _stopping():
            # main sees the same exact ancestor request and runs rt.stop().
            while proc.poll() is None:
                time.sleep(.25)
            return
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except Exception:
            proc.kill()


def main() -> int:
    ap = argparse.ArgumentParser(description="蹲主播开播 → 抓 web_rid → 起采集")
    ap.add_argument("--sec-uid", required=True, help="主播 sec_uid（MS4wLjABAAAA…）")
    ap.add_argument("--tag", default="", help="落盘标签（用 web_rid 时留空则用 room_id）")
    ap.add_argument("--interval", type=float, default=60.0, help="轮询间隔秒（默认 60）")
    ap.add_argument("--start", action="store_true", help="开播后自动启动 main.py 采集")
    ap.add_argument("--llm", action="store_true", help="采集时启用 LLM 层（会花钱）")
    ap.add_argument("--once", action="store_true", help="只查一次就退出")
    ap.add_argument("--max-rounds", type=int, default=0, help="最多轮询多少次（0=不限）")
    ap.add_argument("--node", default=None,
                    help="node 可执行文件；默认按 WATCH_NODE → PATH → 仓内约定探测")
    ap.add_argument("--cdp", default=None,
                    help="cdp.mjs 路径；默认按 WATCH_CDP → 仓内 scripts/cdp.mjs 探测")
    ap.add_argument("--config", default=CUSTOMER["config"] if CUSTOMER else str(ROOT / "config.json"))
    ap.add_argument("--target-url", default="https://www.douyin.com",
                    help="监控浏览器的目标页面，默认定位抖音 www 主页")
    args = ap.parse_args()
    # 路径延迟解析：环境变量 → 仓内自持副本 → PATH / 旧位置兜底
    installed = installed_layout() is not None
    try:
        node = resolve_node() if installed or not args.node else args.node
    except NodeExecutableNotFound:
        if not installed:
            raise
        print("客户安装缺少固定的 Node.js；请检查安装组件。", flush=True)
        return 4
    cdp = resolve_cdp() if installed or not args.cdp else args.cdp
    if installed and (args.node and Path(args.node).resolve() != Path(node).resolve()
                      or args.cdp and Path(args.cdp).resolve() != Path(cdp).resolve()):
        ap.error("客户安装的 Node.js 或 CDP 脚本路径不匹配")

    args.node, args.cdp = node, cdp
    tag = args.tag or "watch"
    out_path = DATA / ("watch_%s.jsonl" % tag)

    collector = _Collector(args, tag)
    print("[监控] 目标 sec_uid=%s 间隔=%.0fs 自动采集=%s 状态文件=%s"
          % (args.sec_uid, args.interval, args.start, out_path))

    rnd = 0
    monitoring_alert = MonitoringAlertState(time.monotonic()) if CUSTOMER else None
    try:
        while not _stopping():
            rnd += 1
            try:
                rec = poll_with_fallback(node, cdp, args.sec_uid, args.target_url, tag)
            except NodeExecutableNotFound as e:
                print("[配置错误] %s" % e)
                return 2
            except Exception as e:
                print("[轮 %d] 轮询失败：%s" % (rnd, e))
                rec = {**_stamp(), "error": str(e), "is_live": False}

            if _stopping():
                break
            if collector.record_probe(rec, rnd, out_path, monitoring_alert):
                break
            if args.once or (args.max_rounds and rnd >= args.max_rounds):
                break
            delay = args.interval
            if collector.fail_streak >= ASSIST_STREAK:
                delay = max(delay, ASSIST_RETRY_SECONDS)
            if CUSTOMER:
                deadline = time.monotonic() + delay
                while time.monotonic() < deadline:
                    if _stopping():
                        raise KeyboardInterrupt
                    time.sleep(min(.25, max(0, deadline - time.monotonic())))
            else:
                time.sleep(delay)
    except KeyboardInterrupt:
        print("\n[监控] Ctrl+C，退出。")
    finally:
        if monitoring_alert is not None:
            monitoring_alert.retire()
        collector.stop()
        # 采集落盘后重算看板，失败只记日志。
        if not CUSTOMER:
            rebuild_dashboard()
    return 0


if __name__ == "__main__":
    sys.exit(main())
