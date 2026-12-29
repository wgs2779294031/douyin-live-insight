# -*- coding: utf-8 -*-
"""Customer-owned anchor roster, shared by watch and recording.

New installations start empty; existing-state protection is preserved.
Account identifiers belong to local configuration, never the release seed.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from config import sanitize_label
from file_lock import atomic_json, file_lock

ROSTER_PATH = ROOT / "anchors.json"
SEC_UID_PREFIX = "MS4wLjABAAAA"
_UID = re.compile(SEC_UID_PREFIX + r"[A-Za-z0-9_-]+={0,2}")
_SCHEME = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://")
_FLAG_DEFAULTS = {"watch": True, "record": False, "llm": False, "enabled": True}
MAX_TAG_LEN = 40
_DEVICE_NAME = re.compile(r"(?:CON|PRN|AUX|NUL|(?:COM|LPT)[1-9])", re.IGNORECASE)

# The customer supplies its own accounts after installation.
SEED = []  # Customer baseline never embeds monitored accounts.


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def parse_anchor_uid(value: str) -> str:
    """Parse one identity at the entry boundary; never visit or follow a URL."""
    raw = value.strip()
    if not raw:
        raise ValueError("请粘贴主播的抖音个人主页长链接或 sec_uid")
    scheme = _SCHEME.search(raw)
    if scheme and _SCHEME.search(raw, scheme.end()):
        raise ValueError("一次只能添加一个主播，请只保留一个主页链接")
    if scheme:
        # 分享文案常用换行、中文标点、引号把 URL 与昵称或说明隔开。
        text = raw[scheme.start():]
        url = re.split(r"""[\s<>"'【】（）《》「」，。！？；、]""", text, maxsplit=1)[0]
        parsed = urlsplit(url.rstrip("),.;!"))
        host = parsed.netloc.lower()
        if host == "v.douyin.com":
            raise ValueError("这是抖音短链接，请打开主播个人主页后复制完整网址")
        if parsed.scheme not in {"https", "http"} or host not in {
                "douyin.com", "www.douyin.com", "www.iesdouyin.com", "iesdouyin.com"}:
            raise ValueError("请使用抖音个人主页长链接或 sec_uid")
        route = "/share/user/" if host.endswith("iesdouyin.com") else "/user/"
        path = parsed.path.removesuffix("/")
        uid = path[len(route):] if path.startswith(route) else ""
    else:
        # 兼容从地址栏手工截取的「ID?跟踪参数」，正文中的裸标识不猜测。
        uid, _, tracking = raw.partition("?")
        if tracking and any(char.isspace() for char in tracking):
            raise ValueError("请只保留一个主播的 sec_uid 或完整个人主页链接")
    if not 40 <= len(uid) <= 256 or not _UID.fullmatch(uid):
        raise ValueError("请提供个人主页 /user/ 下的完整 sec_uid；视频或直播间链接无法用来添加主播")
    if {match[0] for match in _UID.finditer(raw)} != {uid}:
        raise ValueError("发现多个主播标识，请只保留要添加的一个")
    return uid


def _normalize(raw: dict) -> dict:
    tag = str(raw.get("tag") or "").strip()
    return {
        "tag": tag,
        "name": str(raw.get("name") or tag).strip() or tag,
        "sec_uid": str(raw.get("sec_uid") or "").strip(),
        **{key: bool(raw.get(key, default)) for key, default in _FLAG_DEFAULTS.items()},
        "note": str(raw.get("note") or ""),
        "added_at": str(raw.get("added_at") or _today()),
    }


def validate(entry: dict) -> list:
    """返回错误列表（空 = 通过）。只做形状检查，不做在线验证。"""
    errs = []
    tag = str(entry.get("tag") or "").strip()
    if not tag:
        errs.append("tag 不能为空")
    elif len(tag) > MAX_TAG_LEN:
        errs.append("tag 超过 %d 字" % MAX_TAG_LEN)
    elif any(c in tag for c in '/\\:*?"<>|'):
        errs.append("tag 不能含 / \\ : * ? \" < > |")
    uid = str(entry.get("sec_uid") or "").strip()
    if not uid:
        errs.append("sec_uid 不能为空")
    elif not uid.startswith(SEC_UID_PREFIX):
        errs.append("sec_uid 应以 %s 开头" % SEC_UID_PREFIX)
    elif len(uid) < 40:
        errs.append("sec_uid 长度不对（正常 50+ 位）")
    if not entry.get("watch", True) and not entry.get("record", False):
        errs.append("watch 和 record 至少开一个，否则这一路没有任何作用")
    return errs


def _snapshot(roster, updated_at, anchors):
    """读盘和落盘共用同一份字段选择和默认值。类型校验由读盘入口先做。"""
    return {"version": int(roster.get("version") or 1), "updated_at": updated_at,
            "anchors": [_normalize(a) for a in anchors]}


def load(path=ROSTER_PATH) -> dict:
    """读名册。文件不存在或坏掉抛异常，由 ensure() 兜底。"""
    with open(str(path), "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("名册根节点必须是对象")
    anchors = data.get("anchors")
    if not isinstance(anchors, list):
        raise ValueError("名册 anchors 必须是列表")
    if os.environ.get("WB_REQUIRE_EXISTING_STATE") == "1" or not SEED:
        for anchor in anchors:
            if not isinstance(anchor, dict) or any(
                    key in anchor and not isinstance(anchor[key], bool) for key in _FLAG_DEFAULTS):
                raise ValueError("既有名册条目或开关类型错误，拒绝自动归一化")
    out = _snapshot(data, data.get("updated_at") or "", (a for a in anchors if isinstance(a, dict)))
    seen = set()
    for a in out["anchors"]:
        if a["tag"] in seen:
            raise ValueError("名册里 tag 重复：%s" % a["tag"])
        seen.add(a["tag"])
    return out


def transaction(path=None):
    """锁住读取到替换的整个事务；只锁 save 无法防止旧快照覆盖。"""
    return file_lock(ROSTER_PATH if path is None else path)


def _save_unlocked(roster: dict, path) -> None:
    data = _snapshot(roster, datetime.now().isoformat(timespec="seconds"), roster.get("anchors") or [])
    p = Path(str(path))
    with suppress(OSError):
        if p.exists():
            shutil.copyfile(str(p), str(p) + ".bak")
    atomic_json(p, data, indent=2, newline=True)


def save(roster: dict, path=ROSTER_PATH) -> None:
    """原子替换完整名册；读改写调用方须同时使用 transaction/update。"""
    with transaction(path):
        _save_unlocked(roster, path)


def update(mutator, path=ROSTER_PATH):
    """重新读盘、修改并落盘，返回 mutator 的结果；异常时不保存。"""
    with transaction(path):
        roster = load(path)
        result = mutator(roster)
        _save_unlocked(roster, path)
        return result


def ensure(path=ROSTER_PATH) -> tuple:
    """返回 (名册, 是否重建)。强制既有状态时禁止写入，读取权限错误始终上抛。

    默认仅可创建缺失的空名册。显式迁移 SEED 才能回退，并尝试保留损坏文件。
    """
    with transaction(path):
        required = os.environ.get("WB_REQUIRE_EXISTING_STATE") == "1"
        try:
            return load(path), False
        except (FileNotFoundError, ValueError, TypeError):
            if required:
                raise
            p = Path(str(path))
            if not SEED and p.exists():
                raise  # Never erase an existing customer roster by reseeding empty.
            with suppress(OSError):
                if p.exists():
                    os.replace(str(p), str(p) + ".broken-" + datetime.now().strftime("%Y%m%d%H%M%S"))
            seed = (dict(a, llm=False, enabled=True, note="", added_at=_today()) for a in SEED)
            roster = _snapshot({}, "", seed)
            _save_unlocked(roster, path)
            return roster, True


def find(roster: dict, tag: str) -> dict | None:
    return next((a for a in roster.get("anchors") or [] if a["tag"] == tag), None)


class IdentityConflict(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__({
            "tag_conflict": "该标签或对应的采集文件名已属于其他主播，请更换标签。",
            "anchor_ambiguous": "名册里有重复账号或标签，请先核对已有条目。",
            "anchor_exists": "这个账号已有其他标签，请使用原标签编辑。",
        }[code])


def label_key(tag):
    """Windows 上同名的采集文件共享一个标签；显示名不参与身份匹配。"""
    return sanitize_label(tag).casefold()


def valid_new_tag(tag):
    return (isinstance(tag, str) and bool(tag) and sanitize_label(tag) == tag
            and SEC_UID_PREFIX not in tag and not _DEVICE_NAME.fullmatch(tag))


def stored_uid(row):
    # 老名册可能留有主页链接或跟踪参数。只为比较解析，不改写其他条目。
    if not isinstance(row.get("sec_uid"), str):
        return None
    try:
        return parse_anchor_uid(row["sec_uid"])
    except ValueError:
        return None


def register(roster: dict, entry: dict, *, edit=False) -> tuple[dict, bool]:
    """返回 (条目, 是否新增)。重复登记保留原配置，显式编辑须同时匹配账号与标签。"""
    if not isinstance(entry.get("tag"), str) or not isinstance(entry.get("sec_uid"), str):
        raise ValueError("请填写主播标签和个人主页长链接或 sec_uid")
    e = _normalize(entry)
    e["sec_uid"] = parse_anchor_uid(e["sec_uid"])
    rows = roster["anchors"]
    label = label_key(e["tag"])
    same = [row for row in rows if stored_uid(row) == e["sec_uid"]]
    if len(same) > 1:
        raise IdentityConflict("anchor_ambiguous")
    current = same[0] if same else None
    if any(row is not current and label_key(row["tag"]) == label for row in rows):
        raise IdentityConflict("tag_conflict")
    if current is not None:
        if any(row is not current and label_key(row["tag"]) == label_key(current["tag"]) for row in rows):
            raise IdentityConflict("anchor_ambiguous")
        if not edit:
            return current, False
        if current["tag"] != e["tag"]:
            raise IdentityConflict("anchor_exists")
        e = _normalize({**current, **entry, "sec_uid": e["sec_uid"], "added_at": current.get("added_at")})
    elif not valid_new_tag(e["tag"]):
        raise ValueError("请使用不超过 40 字的中文、英文、数字标签，中间可用下划线或短横线，并避开设备保留名。")
    errs = validate(e)
    if errs:
        raise ValueError("；".join(errs))
    if current is not None:
        rows[rows.index(current)] = e
        return e, False
    rows.append(e)
    return e, True


def upsert(roster: dict, entry: dict) -> dict:
    """兼容显式编辑入口。不可通过覆盖标签把已有资料转给另一个账号。"""
    return register(roster, entry, edit=True)[0]


def remove(roster: dict, tag: str) -> dict:
    target = find(roster, tag)
    if not target:
        raise ValueError("名册里没有：%s" % tag)
    if len(roster["anchors"]) <= 1:
        raise ValueError("不能删掉最后一个主播")
    roster["anchors"] = [a for a in roster["anchors"] if a["tag"] != tag]
    return target


def _selected(roster, kind, only_enabled=True):
    for anchor in roster["anchors"]:
        if anchor.get(kind) and (anchor.get("enabled") or not only_enabled):
            yield anchor


def watch_tags(roster: dict, only_enabled: bool = True) -> list:
    return [a["tag"] for a in _selected(roster, "watch", only_enabled)]


def record_tags(roster: dict, only_enabled: bool = True) -> list:
    return [a["tag"] for a in _selected(roster, "record", only_enabled)]


def as_legacy_anchors(roster: dict) -> list:
    """(实例名, sec_uid, tag) 三元组，给仍按老格式消费的调用方（dashboard_build）。"""
    return [(a["tag"], a["sec_uid"], a["tag"]) for a in _selected(roster, "watch")]
