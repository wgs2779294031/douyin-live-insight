"""抖音弹幕协议解析模块。

抖音直播 WebSocket 协议（参考 DouyinLiveWebFetcher/liveMan.py）：
1. 顶层包为 PushFrame（betterproto Message），含 payload_type、log_id、payload 等；
2. payload 通常 gzip 压缩（开头 b'\\x1f\\x8b'），解压后为 Response；
3. Response 含 messages_list，每条 Message 有 method 字段标识业务类型；
4. 按常见 method 分发到对应 betterproto 类解析：
   - WebcastChatMessage   → danmaku（弹幕，必解析）
   - WebcastMemberMessage → enter（进场，加分项）
   - WebcastLikeMessage   → like（点赞，加分项）
   - WebcastGiftMessage   → gift（礼物，加分项）
5. 服务端可能回 need_ack=True，此时需回 ack 包（PushFrame payload_type='ack'、
   payload=internal_ext），否则会被断流。

落盘字段（与 B 站采集器对齐，差异：user_id 而非 uid、type 值 danmaku 而非 danmu）：
    {"ts": int, "type": "danmaku", "user_id": "...", "uname": "...", "text": "..."}
"""

from __future__ import annotations

import gzip
import json
import logging
import time
from typing import Any, Dict, Iterator, Optional, Tuple

from protobuf.douyin import (  # 开源 betterproto 预生成类
    ChatMessage,
    GiftMessage,
    LikeMessage,
    MemberMessage,
    PushFrame,
    Response,
)

logger = logging.getLogger(__name__)

# 业务 method → 落盘 type
_METHOD_TYPE_MAP = {
    "WebcastChatMessage": "danmaku",
    "WebcastMemberMessage": "enter",
    "WebcastLikeMessage": "like",
    "WebcastGiftMessage": "gift",
}


def parse_pushframe(buf: bytes) -> PushFrame:
    """解析顶层 PushFrame。"""
    return PushFrame().parse(buf)


def decompress_payload(pushframe: PushFrame) -> bytes:
    """取 PushFrame.payload 并按需 gzip 解压。"""
    payload = pushframe.payload
    if payload[:2] == b"\x1f\x8b":
        return gzip.decompress(payload)
    return payload


def parse_response(payload_decompressed: bytes) -> Response:
    """解析解压后的 payload 为 Response。"""
    return Response().parse(payload_decompressed)


def iter_messages(response: Response) -> Iterator[Tuple[str, str, bytes]]:
    """遍历 Response.messages_list，产出 (method, msg_type, payload_bytes)。

    method 不在 _METHOD_TYPE_MAP 中的会被跳过。
    """
    yield from _typed_messages(response, _METHOD_TYPE_MAP)


def _typed_messages(response, type_map):
    for msg in response.messages_list:
        method = msg.method
        msg_type = type_map.get(method)
        if msg_type is None:
            continue
        yield method, msg_type, msg.payload


def build_ack(log_id: int, internal_ext: str) -> bytes:
    """构造服务端存活确认 ack 包，用 OPCODE_BINARY 发送。"""
    return PushFrame(
        log_id=log_id,
        payload_type="ack",
        payload=internal_ext.encode("utf-8"),
    ).SerializeToString()


# —— v3.3 监控层：method → 监控 type 映射（与主链路 _METHOD_TYPE_MAP 完全独立，
#    互不影响；主链路 31 列契约 / danmu_*.jsonl 落盘零改动）
# One parser per message type. Only names declared here can select a proto.
# The three lottery methods share a schema, including old common-only payloads.
_CORE_MONITORS = {
    "room_stats": "RoomStatsMessage",
    "room_user_seq": "RoomUserSeqMessage",
    "control": "ControlMessage",
    "room": "RoomMessage",
    "social": "SocialMessage",
    "room_rank": "RoomRankMessage",
    "fansclub": "FansclubMessage",
    "product_change": "ProductChangeMessage",
    "live_shopping": "LiveShoppingMessage",
    "match_against": "MatchAgainstScoreMessage",
    "fan_ticket": "UpdateFanTicketMessage",
}
_EXTRA_MONITORS = {
    "lottery_draw_result": "LotteryDrawResultEventMessage",
    "lottery_event": "LotteryEventNewMessage",
    "luckybox": "LuckyBoxMessage",
    "luckybox_reward": "LuckyBoxRewardMessage",
    "linkmic_emoji": "LinkMicSendEmojiMessage",
    "linker_contribute": "LinkerContributeMessage",
    "teamfight_score": "LinkmicTeamfightScoreMessage",
    "teamfight": "LinkmicTeamfightMessage",
}
_MONITOR_TYPE_MAP = {"Webcast" + name: kind
                     for schema in (_CORE_MONITORS, _EXTRA_MONITORS)
                     for kind, name in schema.items()}
_MONITOR_TYPE_MAP.update(WebcastLotteryEventMessage="lottery_event", WebcastPreviewCjRpMessage="lottery_event")


def iter_monitor_messages(response: Response) -> Iterator[Tuple[str, str, bytes]]:
    """遍历 Response.messages_list，产出监控层消息 (method, monitor_type, payload)。

    与 iter_messages 互斥独立：主链路只认 4 类业务消息，本函数只认监控类。
    """
    yield from _typed_messages(response, _MONITOR_TYPE_MAP)


def _monitor_user(user, name_key="uname"):
    return {
        "user_id": str(getattr(user, "id_str", "") or getattr(user, "id", "") or ""),
        name_key: getattr(user, "nick_name", "") or "",
    }


def _ranks(message, include_rank=False):
    ranks = []
    for entry in (message.ranks_list or [])[:10]:
        user = getattr(entry, "user", None)
        if user is None:
            continue
        item = {"rank": int(getattr(entry, "rank", 0) or 0)} if include_rank else {}
        item.update(_monitor_user(user, "nick_name"))
        ranks.append(item)
    return ranks


def _as_int(value):
    # A mismatched wire type can give betterproto a list instead of a number.
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _promotion_id(item):
    value = getattr(item, "promotion_id", 0)
    return "" if value is None else str(value)


def _monitor_fields(kind, m, payload):
    if kind == "room_stats":
        return dict(online=int(m.display_value or m.total or 0), display_long=m.display_long or "",
                    is_hidden=bool(m.is_hidden), display_type=int(m.display_type))
    if kind == "room_user_seq":
        try:
            total_pv = int(getattr(m, "total_pv_for_anchor", "") or "")
        except (TypeError, ValueError):
            total_pv = int(getattr(m, "total_user", 0) or 0)
        return dict(online=int(m.total or 0), total_pv=total_pv,
                    popularity=int(getattr(m, "popularity", 0) or 0), ranks=_ranks(m, include_rank=True))
    if kind == "control":
        return {"status": int(m.status)}
    if kind == "room":
        return dict(content=(m.content or "").strip(), biz_scene=m.biz_scene or "",
                    roommessagetype=int(m.roommessagetype or 0))
    if kind == "room_rank":
        return {"ranks": _ranks(m)}
    if kind in ("social", "fansclub"):
        user = _monitor_user(getattr(m, "user", None) or None)
        if kind == "social":
            return dict(user, action=int(m.action or 0), share_type=int(m.share_type or 0),
                        follow_count=int(m.follow_count or 0))
        return dict(user, fan_type=int(m.type or 0), content=(m.content or "").strip())
    if kind == "product_change":
        products = [dict(promotion_id=_promotion_id(p), index=int(getattr(p, "index", 0) or 0),
                         explain_type=int(getattr(p, "explain_type", 0) or 0))
                    for p in (m.update_product_info_list or [])[:20]]
        return dict(update_timestamp=int(m.update_timestamp or 0), toast=(m.update_toast or "").strip(),
                    products=products, total=int(m.total or 0))
    if kind == "live_shopping":
        return dict(msg_type=int(m.msg_type or 0), promotion_id=_promotion_id(m))
    if kind == "match_against":
        against = getattr(m, "against", None) or None
        fields = {}
        for side in ("left", "right"):
            fields[side + "_name"] = getattr(against, side + "_name", "") or ""
            numeric = _as_int(getattr(against, side + "_goal_int", 0) or 0)
            text = getattr(against, side + "_goal", "") or ""
            fields[side + "_score"] = numeric or _as_int(str(text).strip())
        return dict(fields, match_status=int(getattr(m, "match_status", 0) or 0),
                    display_status=int(getattr(m, "display_status", 0) or 0),
                    current_goal_stage=int(getattr(against, "current_goal_stage", 0) or 0),
                    final_goal_stage=int(getattr(against, "final_goal_stage", 0) or 0))
    if kind == "fan_ticket":
        return dict(ticket_count_text=getattr(m, "room_fan_ticket_count_text", "") or "",
                    ticket_count=int(getattr(m, "room_fan_ticket_count", 0) or 0))
    if kind == "lottery_draw_result":
        extra = getattr(m, "extra_json", "") or ""
        try:
            candidates = int((json.loads(extra) or {}).get("candidate_num"))
        except Exception:
            candidates = None
        # Retain a bounded sample of the opaque winner bytes, never infer their contents.
        blob = m.winners_blob or b""
        return dict(draw_id=str(getattr(m, "draw_id", 0) or 0), winners_blob_len=len(blob),
                    winners_blob_head_hex=blob[:64].hex(), extra_json=extra, candidate_num=candidates)
    if kind == "lottery_event":
        conditions = {}
        for entry in getattr(m, "conditions", None) or []:
            key = getattr(entry, "name", "")
            if key:
                try:
                    conditions[key] = (getattr(entry, "value", b"") or b"").decode("utf-8", "replace")
                except Exception:
                    conditions[key] = ""
        return dict(activity_id=str(getattr(m, "activity_id", 0) or 0), status=_as_int(getattr(m, "status", 0)),
                    start_time=_as_int(getattr(m, "start_time", 0)), end_time=_as_int(getattr(m, "end_time", 0)),
                    prize_name=getattr(m, "prize_name", "") or "", conditions=conditions,
                    rule_url=(getattr(m, "rule_url", "") or "")[:300], payload_len=len(payload or b""))
    if kind == "luckybox":
        return dict(box_id=str(getattr(m, "box_id_str", "") or getattr(m, "box_id", 0) or 0),
                    box_name=getattr(m, "box_name", "") or "", status=_as_int(getattr(m, "status", 0)),
                    duration=_as_int(getattr(m, "duration", 0)))
    if kind == "luckybox_reward":
        winners = list(getattr(m, "winner_ids", None) or [])
        return dict(reward_id=str(getattr(m, "reward_id_str", "") or getattr(m, "reward_id", 0) or 0),
                    winner_count=len(winners), winners=winners[:50])
    if kind == "linkmic_emoji":
        user = getattr(m, "sender", None) or None
        return dict(peer_user_id=str(getattr(user, "id", "") or ""), peer_name=getattr(user, "nick_name", "") or "")
    if kind == "linker_contribute":
        users = (getattr(m, "contributors", None) or [])[:20]
        contributors = [str(getattr(u, "id", "") or "") for u in users]
        return dict(total_score=_as_int(getattr(m, "total_score", 0)), score=_as_int(getattr(m, "score", 0)),
                    score_text=getattr(m, "score_str", "") or "", contributors=[c for c in contributors if c])
    if kind in ("teamfight_score", "teamfight"):
        detail = getattr(m, "detail", None)
        sides = [dict(room_id=str(getattr(side, "room_id", 0) or 0), score=_as_int(getattr(side, "score", 0)),
                      score_str=getattr(side, "score_str", "") or "")
                 for side in getattr(detail, "sides", None) or []]
        return dict(battle_id=str(getattr(detail, "battle_id", 0) or 0) if detail else "",
                    status=_as_int(getattr(detail, "status", 0)) if detail else 0,
                    outer_status=_as_int(getattr(m, "status", 0)) if kind == "teamfight" else None,
                    start_time=_as_int(getattr(detail, "start_time", 0)) if detail else 0,
                    duration=_as_int(getattr(detail, "duration", 0)) if detail else 0,
                    sides=sides, side_count=len(sides))
    raise ValueError("unsupported monitor type")


def normalize_monitor(msg_type: str, payload: bytes) -> Optional[Dict[str, Any]]:
    """监控消息按原值落盘。扩展协议的字段语义仍以实测推断为限。"""
    from protobuf import douyin
    if not isinstance(msg_type, str):
        return None
    try:
        if msg_type in _CORE_MONITORS:
            m = getattr(douyin, _CORE_MONITORS[msg_type])().parse(payload)
        elif msg_type in _EXTRA_MONITORS:
            from protobuf import extras
            m = getattr(extras, _EXTRA_MONITORS[msg_type])().parse(payload)
        else:
            return None
        common = getattr(m, "common", None) or getattr(m, "common_info", None)
        raw = getattr(common, "create_time", 0) or getattr(common, "create_timestamp", 0)
        room_id = getattr(common, "room_id", "")
        record = dict(ts=int(raw // 1000) if raw else int(time.time()), type=msg_type,
                      room_id="" if room_id is None else str(room_id))
        record.update(_monitor_fields(msg_type, m, payload))
        if msg_type in _EXTRA_MONITORS:
            record["source"] = "proto/extras." + _EXTRA_MONITORS[msg_type]
        return record
    except Exception as e:
        logger.warning("解析监控消息 %s 失败: %s（payload 前 80 字节: %r）",
                       msg_type, e, payload[:80])
        return None


def normalize(msg_type: str, payload: bytes) -> Optional[Dict[str, Any]]:
    """把原始消息 payload 解析后统一成落盘结构。

    :return: dict 或 None（解析失败时返回 None，调用方忽略）
    """
    ts: int = int(time.time())
    if not isinstance(msg_type, str):
        return None
    message_class = {
        "danmaku": ChatMessage,
        "enter": MemberMessage,
        "like": LikeMessage,
        "gift": GiftMessage,
    }.get(msg_type)
    if message_class is None:
        return None
    try:
        m = message_class().parse(payload)
        # betterproto 字段：user.id / user.nick_name / content
        user_id = str(getattr(m.user, "id", "") or "")
        uname = getattr(m.user, "nick_name", "") or ""
        if msg_type == "danmaku":
            text = m.content or ""
            # common.create_timestamp 为毫秒级，优先用服务端时间
            if getattr(m.common, "create_timestamp", 0):
                ts = int(m.common.create_timestamp // 1000)
        elif msg_type == "enter":
            text = "进入了直播间"
        elif msg_type == "like":
            text = f"点了{m.count}个赞"
        else:
            gift_name = getattr(getattr(m, "gift", None), "name", "") or ""
            combo = getattr(m, "combo_count", 0) or 0
            text = f"送出 {gift_name} x{combo}" if combo else f"送出 {gift_name}"
    except Exception as e:
        logger.warning("解析 %s 消息失败: %s（payload 前 80 字节: %r）", msg_type, e, payload[:80])
        return None

    return {
        "ts": ts,
        "type": msg_type,
        "user_id": user_id,
        "uname": uname,
        "text": text,
    }
