# -*- coding: utf-8 -*-
"""设置页 /api/llm 的只读快照、运行时闸门、配置同步和显式连接测试。

- **运行时总控制** `data/llm_runtime.json`：实际发送前fresh读取，暂停覆盖所有内置
  模型用途；显式允许不等于开启任何主播自动分析。
- **配置默认许可** `config.json → llm.enabled`：没有runtime enabled时的默认总许可。
  标准loader绑定主配置，副本不再拥有独立控制权；worker按当前许可热启停。

三条纪律：
1. **绝不抛异常**（读路径）。设置页不能因为 LLM 数据不全就白屏。
2. **密钥只返回是否存在**。任何接口不返回明文 key、尾号或长度。
3. 写 config 一律 **原子写 + 先备份 .bak**：这台机器上唯一带 key 的文件，写坏了
   比开关失效严重得多。
"""
from __future__ import annotations

import json
import http.client
import ipaddress
import os
import re
import socket
import ssl
import sys
import threading
import time
from contextlib import ExitStack, closing, suppress
from urllib.parse import unquote, urlsplit


def _project_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


_ROOT = _project_root()
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
from file_lock import atomic_json, file_lock
from scripts.record_io import finite
from llm_client import (
    DISPLAY_FIELDS, GATE_FILENAME, PROVIDER_NAME as _PROVIDER_NAME, TOKEN_FIELDS,
    _configured_secrets as _provider_secrets, _token_count as _nonnegative_int, application_control,
    budget_path, canonical_llm_source, control_block_reason, has_controls as _has_controls,
    invalidate_gate_cache, matches_secret as _matches_secret, pause_generation,
    provider_metadata, read_bounded_json, runtime_gate, source_secret_set, valid_epoch,
)


def _load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _dict_or_empty(value):
    return value if isinstance(value, dict) else {}


def _num(v):
    for convert in (int, float):
        with suppress(TypeError, ValueError, OverflowError):
            return int(convert(v))
    return 0


_PROVIDER_PROTOCOLS = ("doubao", "openai_compatible")
_DRAFT_FIELDS = ("protocol", "base_url", "model")
_PROVIDER_TEST_TIMEOUT = 8.0
_TEST_LOCKS = {}
_TEST_LOCKS_GUARD = threading.Lock()


def _plain_field(value, limit, *, empty=False):
    if not isinstance(value, str) or len(value) > limit or _has_controls(value):
        raise ValueError("invalid_model_settings")
    value = value.strip()
    if not empty and not value:
        raise ValueError("invalid_model_settings")
    return value


def _provider_name(value):
    value = _plain_field(value, 64)
    if not _PROVIDER_NAME.fullmatch(value):
        raise ValueError("invalid_model_settings")
    return value


def _provider_protocol(name, value=None):
    if value is None:
        return "doubao" if name == "doubao" else "openai_compatible"
    if value not in _PROVIDER_PROTOCOLS:
        raise ValueError("invalid_model_settings")
    return value


def _provider_url(value):
    value = _plain_field(value, 2048)
    if (any(char.isspace() for char in value) or "\\" in value
            or "?" in value or "#" in value or _has_controls(unquote(value))):
        raise ValueError("invalid_model_settings")
    try:
        parts = urlsplit(value)
        host = parts.hostname
        port = parts.port
        if (parts.scheme not in ("http", "https") or not host
                or parts.username is not None or parts.password is not None
                or parts.query or parts.fragment or parts.netloc.endswith(":")):
            raise ValueError
        if port is not None and not 1 <= port <= 65535:
            raise ValueError
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
            ascii_host = host.encode("idna").decode("ascii")
            if not re.fullmatch(r"[A-Za-z0-9.-]+", ascii_host):
                raise ValueError
        if parts.scheme == "http" and not (host.lower() == "localhost"
                                           or address is not None and address.is_loopback):
            raise ValueError
    except (TypeError, ValueError, UnicodeError):
        raise ValueError("invalid_model_settings") from None
    return value.rstrip("/")


def _provider_key(value):
    value = _plain_field(value, 4096, empty=True)
    if value and (not value.isascii() or any(char.isspace() for char in value)):
        raise ValueError("invalid_model_settings")
    return value


def _provider_draft(body):
    required = {"provider", *_DRAFT_FIELDS}
    if (not isinstance(body, dict) or not required <= body.keys() <= required | {"api_key"}
            or body.get("protocol") not in _PROVIDER_PROTOCOLS):
        raise ValueError("invalid_model_settings")
    return {"provider": _provider_name(body["provider"]), "protocol": body["protocol"],
            "base_url": _provider_url(body["base_url"]), "model": _plain_field(body["model"], 256),
            "api_key": _provider_key(body.get("api_key", ""))}


def _safe_display(value, limit, secret=""):
    try:
        value = _plain_field(value, limit, empty=True)
    except ValueError:
        return ""
    return "" if secret and secret in value else value


def _saved_provider_key(entry):
    entry = _dict_or_empty(entry)
    return entry.get("api_key") or entry.get("key") or ""


def _remember_provider_secrets(config_path, secrets):
    """Keep observed credentials private across edits, within this source only."""
    known = source_secret_set(canonical_llm_source(config_path))
    known.update(secrets)
    return known.copy()


def _public_metadata(config):
    llm = _dict_or_empty(_dict_or_empty(config).get("llm"))
    for field in ("active_provider", *DISPLAY_FIELDS):
        yield llm.get(field), field == "base_url"
    yield from provider_metadata(_dict_or_empty(llm.get("providers")), public=True)
    prices = _dict_or_empty(llm.get("cost_estimates")).get("entries")
    if isinstance(prices, list):
        for entry in prices:
            yield from ((value, False) for value in _dict_or_empty(entry).values() if isinstance(value, str))


def _draft_key(draft, config):
    """Use the saved alias only when the submitted key is blank."""
    if draft["api_key"]:
        return draft["api_key"]
    _, providers = _provider_sections(config)
    return _provider_key(_saved_provider_key(providers.get(draft["provider"])))


def _metadata_has_secret(config, secrets):
    return any(_matches_secret(value, secrets, url=url)
               for value, url in _public_metadata(config))


def _draft_discloses_key(settings, config, secrets):
    # Test checks the resolved key, save checks the new key before mutation
    # and revalidates the complete public surface after the edit.
    key = settings.get("api_key")
    return (any(_matches_secret(settings.get(field), secrets, url=field == "base_url")
                for field in ("provider", "model", "base_url"))
            or bool(key and _metadata_has_secret(config, {key})))


def _public_status(value, secrets, field=""):
    """Redact public values and dynamic metric identities, never key fragments."""
    if isinstance(value, dict):
        return {key: _public_status(item, secrets, key)
                for key, item in value.items()
                if field != "by_provider" or not _matches_secret(key, secrets)}
    if isinstance(value, list):
        return [_public_status(item, secrets, field) for item in value]
    if isinstance(value, str) and _matches_secret(value, secrets, url=field == "base_url"):
        return ""
    return value


def _metrics_today(data_dir, date):
    """Actual SDK-send day, including records written after midnight."""
    if __package__:
        from .board_usage import read_usage
    else:
        from board_usage import read_usage
    stat = read_usage(data_dir, date)
    # Older projections expose the two known components without a combined field.
    totals = stat["totals"]
    stat.update(date=date, total_tokens=sum(totals["known_" + field] for field in TOKEN_FIELDS),
                probe_calls=stat["diagnostics"]["probe_records"], failed=totals["failed_records"])
    return stat


def _budget(data_dir, provider, date):
    """主账 llm_budget_<date>.json 不带 provider 后缀，找不到才尝试备用账。"""
    for name in ("", provider):
        raw = _load_json(budget_path(data_dir, name, date))
        if isinstance(raw, dict):
            total = _num(raw.get("total"))
            cap = _num(raw.get("budget"))
            return {"used_tokens": total, "cap_tokens": cap,
                    "ratio": round(total / cap, 4) if cap > 0 else None}
    return None


def _provider_status(name, entry, active):
    row = _dict_or_empty(entry)
    key = _saved_provider_key(row)
    key = key if isinstance(key, str) else ""
    url, protocol = "", "openai_compatible"
    with suppress(ValueError):
        url = _provider_url(row.get("base_url"))
    with suppress(ValueError):
        protocol = _provider_protocol(name, row.get("protocol"))
    return {"name": _safe_display(name, 64, key), "protocol": protocol,
            "model": _safe_display(row.get("model") or "", 256, key),
            "base_url": "" if key and key in unquote(url) else url,
            "label": _safe_display(row.get("label") or "", 128, key),
            "owner": _safe_display(row.get("owner") or "", 128, key),
            # Keep the old response field for clients, without exposing even short keys.
            "has_key": bool(key), "key_tail": "", "active": name == active}


def read_status(data_dir: str, config_path: str, date: str) -> dict:
    """给设置页看的 LLM 现状。任何缺文件都不抛异常，用 `errors` 说明缺什么。"""
    control = application_control(config_path, data_dir)
    cfg = _load_json(config_path)
    secrets = _remember_provider_secrets(config_path, _provider_secrets(cfg))
    llm = _dict_or_empty(cfg).get("llm")
    # 配置缺失也要如实回报闸门状态：这两个东西是独立的
    runtime = "enabled" in runtime_gate(data_dir, fresh=True)
    available = isinstance(llm, dict)
    active = str(llm.get("active_provider") or "") if available else ""
    errors = []
    out = {
        "available": available, "enabled": control["allowed"],
        "enabled_source": "runtime" if runtime else "config" if available else "default",
        "active_provider": active, "providers": [], "today": _metrics_today(data_dir, date),
        "budget": None, "flags": {},
        "note": "总控制决定是否允许新的内置AI调用；自动实况还需逐主播明确开启。保存密钥不会自动调用。",
        "control": control,
        # 兼容诊断字段：配置默认值不是worker运行证明，当前许可看control。
        "config_enabled": available and bool(llm.get("enabled")),
    }
    if not available:
        out["errors"] = ["读不到 config.json 的 llm 段（文件缺失或格式不对）"]
        return _public_status(out, secrets)
    providers = llm.get("providers")
    if isinstance(providers, dict):
        out["providers"] = [_provider_status(name, row, active) for name, row in providers.items()]
    else:
        errors.append("config.json 的 llm.providers 不是字典")

    cfg_cap = _num(llm.get("daily_token_budget"))
    out["budget"] = _budget(data_dir, active or "default", date) or {
        "used_tokens": out["today"]["total_tokens"], "cap_tokens": cfg_cap, "ratio": None}
    # 页面同时展示配置目标值和进程启动时采用的账本上限，方便判断改动是否已生效。
    budget = out["budget"]
    budget.update(config_cap_tokens=cfg_cap, pending=cfg_cap != budget["cap_tokens"])
    flags = ("coldline_enabled", "recommend_enabled", "metrics_enabled")
    out["flags"] = {key: bool(llm.get(key)) for key in flags}
    out["flags"].update(daily_token_budget=cfg_cap,
                        portrait_interval_seconds=_num(llm.get("portrait_interval_seconds")))
    # 用途维度开关（2026-10-25）：realtime=实时台词辅助，review=对外复盘建议。
    # 没配 = 都算开（旧行为）。
    gate = _dict_or_empty(_load_json(gate_path(data_dir)))
    pur = _dict_or_empty(gate.get("purposes"))
    out["purposes"] = {key: bool(pur.get(key, True)) for key in ("realtime", "review")}
    # 单主播开关：这些 tag 的 LLM 调用会被 LLMRouter 直接跳过（秒生效）。
    for field in ("tags_off", "tags_on"):
        out[field] = [str(x) for x in (gate.get(field) or [])]
    out["errors"] = errors
    return _public_status(out, secrets)


# 配置写入只改 llm 节，旧版 watch 工具仍需同步副本。
def _atomic_write_json(path, obj, backup=False):
    """同目录 tmp → fsync →（可选）备份 → os.replace。半截文件永远不会出现在原位。"""
    path = os.fspath(path)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    # This is the recovery copy of the private main configuration.
    # A failed backup must prevent replacing that original.
    atomic_json(path, obj, indent=2, backup=backup)
    return path


def _now_iso():
    from datetime import datetime
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def gate_path(data_dir):
    return os.path.join(data_dir, GATE_FILENAME)


def write_gate(data_dir, enabled=None, active_provider=None, actor="board",
               purposes=None, tag_off=None):
    """写运行时闸门（秒生效，不需要重启任何进程）。

    :param purposes: {"realtime": bool, "review": bool} —— 用途维度开关，与全局
        enabled 是**与**关系（enabled=false 时全关）。缺省不动已有配置。
    :param tag_off: (tag, bool) —— 单主播自动许可。关闭移出tags_on并递增该主播
        暂停代际；开启显式加入tags_on。此开关不限制人工复盘。
    """
    path = gate_path(data_dir)
    with file_lock(path):
        cur = _write_gate_unlocked(path, enabled, active_provider, actor, purposes, tag_off)
    # 立刻让同进程内的 2s 缓存失效，别让读接口自己打自己的脸
    with suppress(Exception):
        invalidate_gate_cache()
    return cur


def _write_gate_unlocked(path, enabled, active_provider, actor, purposes, tag_off):
    cur = _load_json(path)
    if cur is None and not os.path.exists(path):
        cur = {}
    if not isinstance(cur, dict):
        raise ValueError("运行时闸门损坏，保留原文件并拒绝覆盖")
    def advance(name, identity=None):
        old = pause_generation(cur, name)
        if old is None:
            raise ValueError("运行时暂停代际损坏，保留原文件")
        if identity is not None:
            old[identity] = old.get(identity, 0) + 1
        cur[name] = old if identity is not None else old + 1

    if enabled is not None:
        if type(enabled) is not bool:
            raise ValueError("enabled必须是布尔值")
        cur["enabled"] = enabled
        if not enabled:
            advance("pause_generation")
    if active_provider is not None:
        cur["active_provider"] = str(active_provider)
    if purposes:
        cur["purposes"] = _dict_or_empty(cur.get("purposes"))
        for name, allowed in purposes.items():
            key = str(name)
            cur["purposes"][key] = bool(allowed)
            if allowed is False:
                advance("purpose_pause_generation", key)
    if tag_off:
        tag, off = str(tag_off[0]), bool(tag_off[1])
        for field, include in (("tags_off", off), ("tags_on", not off)):
            existing = (str(x) for x in (cur.get(field) or []) if x)
            tags = [x for x in existing if include or x != tag]
            if include and tag not in tags:
                tags.append(tag)
            # Keep the original key order on the first per-room pause.
            if field == "tags_on" and off:
                advance("tag_pause_generation", tag)
            cur[field] = tags
    cur["updated_at"] = _now_iso()
    cur["updated_by"] = actor
    _atomic_write_json(path, cur)
    return cur


def read_tags_off(data_dir):
    """单主播关闭名单（闸门 tags_off）。"""
    g = _dict_or_empty(_load_json(gate_path(data_dir)))
    return [str(x) for x in (g.get("tags_off") or []) if x]


def automatic_status(data_dir, config_path, tag, *, is_live=None, identity_reader=None):
    """Read intent and a bounded, current process-owned worker receipt separately."""
    gate = runtime_gate(data_dir, fresh=True)
    enabled = tag in (gate.get("tags_on") or []) and tag not in (gate.get("tags_off") or [])
    control = application_control(config_path, data_dir, tag=tag, automatic=True)
    intent = {"enabled": enabled, "effective": control["allowed"], "reason": control["reason"]}
    worker = {"state": "waiting_collector", "reason": "no_worker_receipt", "worker_alive": False,
              "collector_alive": False}
    try:
        record = read_bounded_json(os.path.join(data_dir, "llm_worker_%s.json" % tag), 16384)
        now = time.time()
        pid, created, observed = record.get("pid"), record.get("process_created_at"), record.get("observed_at")
        if (type(pid) is not int or pid <= 0 or record.get("room_tag") != tag
                or not finite(created) or not finite(observed)
                or not created <= observed <= now + 1 or now - observed > 10
                or any(type(record.get(key)) is not bool for key in ("worker_alive", "collector_alive", "live_ready"))
                or any(_nonnegative_int(record.get(key)) is None for key in ("generation", "live_generation"))):
            raise ValueError
        epoch = record.get("epoch")
        if (epoch is not None or record["worker_alive"]) and not valid_epoch(epoch):
            raise ValueError
        if identity_reader is None:
            from scripts.process_info import process_create_time
            identity_reader = process_create_time
        actual = identity_reader(pid)
        if actual is None or abs(actual - created) > .001:
            raise ValueError
        alive = record["worker_alive"]
        active = {"running", "waiting_input"}
        states = {"starting", *active, "stopping", "waiting_permission", "no_key",
                  "waiting_collector", "waiting_live", "stopped", "error"}
        if record.get("state") not in states:
            raise ValueError
        if alive and (any(type(record.get(key)) is not int for key in ("thread_ident", "thread_native_id"))
                      or _nonnegative_int(record.get("worker_live_generation")) is None):
            raise ValueError
        worker = {key: record.get(key) for key in ("state", "reason", "worker_alive", "collector_alive",
                  "pid", "process_created_at", "observed_at", "generation", "thread_ident", "thread_native_id", "epoch",
                  "live_ready", "live_generation", "worker_live_generation")}
        reasons = {"not_started", "collection_stopped", "collector_not_running", "no_credentials",
                   "worker_retry_wait", "worker_starting", "worker_running", "worker_waiting_input",
                   "worker_stopped", "worker_error", "configuration_unavailable", "control_epoch_changed",
                   "legacy_memory_config", "global_paused", "control_unavailable", "automatic_disabled",
                   "purpose_paused", "allowed", "live_ready", "live_unknown", "not_live",
                   "waiting_connection", "live_generation_changed"}
        if worker["reason"] not in reasons:
            worker["reason"] = "unavailable"
        live_changed = not worker["live_ready"] or worker["live_generation"] != worker["worker_live_generation"]
        if alive and worker["epoch"] != control["epoch"]:
            worker.update(state="stopping", reason="control_epoch_changed")
        elif alive and live_changed:
            worker.update(state="stopping", reason="live_generation_changed")
        elif not control["allowed"] and (worker["state"] == "starting" or worker["state"] in active):
            worker.update(state="stopping" if alive else "waiting_permission", reason=control["reason"])
        elif is_live is False and worker["state"] in active:
            worker.update(state="waiting_live", reason="room_offline")
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        worker = {"state": "unknown", "reason": "unverified_worker", "worker_alive": False,
                  "collector_alive": False}
    return {"automatic_analysis": intent, "worker_state": worker}


def watch_config_paths(data_dir):
    import glob
    return sorted(glob.glob(os.path.join(data_dir, "watch_*.config.json")))


def sync_llm_config(config_path, data_dir, enabled=None, providers=None,
                    budget=None, sync_copies=True):
    """把 llm 段写回 config.json（备份 .bak）并同步到各路 watch 副本。

    :param enabled: 非 None 时改 llm.enabled（无runtime enabled时的默认总许可）
    :param providers: 非 None 时整体替换 llm.providers（换 key / 加 provider 用）
    :param budget: 非 None 时改 llm.daily_token_budget（日 token 护栏；0=不设限）
    """
    # Keep the main lock through all copies: a later edit must not publish its
    # copies before this transaction finishes publishing an older llm snapshot.
    with file_lock(config_path):
        return _sync_llm_config_unlocked(config_path, data_dir, enabled, providers,
                                         budget, sync_copies)


def _sync_llm_config_unlocked(config_path, data_dir, enabled, providers,
                              budget, sync_copies):
    cfg = _load_json(config_path)
    if not isinstance(cfg, dict):
        raise RuntimeError("config.json 读不出来：%s" % config_path)
    llm = _dict_or_empty(cfg.get("llm"))
    if enabled is not None:
        llm["enabled"] = bool(enabled)
    if providers is not None:
        llm["providers"] = providers
    if budget is not None:
        llm["daily_token_budget"] = max(0, int(budget))
    cfg["llm"] = llm
    with ExitStack() as copy_locks:
        paths = watch_config_paths(data_dir) if sync_copies else []
        for p in paths:
            copy_locks.enter_context(file_lock(p))
        prepared = []
        # Validate every enumerated copy before publishing anything. Keep all
        # copy locks until the transaction finishes, so validation stays valid.
        for p in paths:
            sub = _load_json(p)
            if not isinstance(sub, dict):
                raise RuntimeError("watch 配置副本无法读取或已损坏，未开始同步: %s" % p)
            sub["llm"] = llm
            prepared.append((p, sub))
        _atomic_write_json(config_path, cfg, backup=True)
        # Publication spans files: an I/O failure can leave partial progress.
        # Propagate it explicitly; never report a partial synchronization as OK.
        for p, sub in prepared:
            _atomic_write_json(p, sub)

    return {"config": config_path, "copies": paths,
            "enabled": bool(llm.get("enabled")),
            "budget": _num(llm.get("daily_token_budget")), "count": len(paths)}


def _settings_result(code, saved=False, total=0, synced=0, *, deleting=False):
    messages = {
        "ok": "密钥已删除并同步。" if deleting else "模型配置已保存并同步。",
        "invalid": "配置字段不正确，请检查协议、地址和模型。",
        "config_error": "配置文件无法读取，未保存。",
        "storage_error": "配置保存未完成，请刷新核对后重试。",
        "partial_sync": "主配置已保存，部分监控配置尚未同步，请重试。",
        "provider_not_found": "未找到该提供商配置，未删除密钥。",
    }
    message = messages[code]
    result = {"ok": code == "ok", "code": code, "config_saved": bool(saved),
              "sync": {"total": total, "synced": synced, "failed": total - synced},
              "message": message}
    if not result["ok"]:
        result["error"] = message
    return result


def _provider_sections(config):
    llm = config.get("llm", {}) if isinstance(config, dict) else None
    providers = llm.get("providers", {}) if isinstance(llm, dict) else None
    if not isinstance(providers, dict):
        raise ValueError("invalid_saved_config")
    return llm, providers


def _update_provider(config, name, entry):
    """Update one provider only. Deletion leaves copy-specific settings intact."""
    llm, providers = _provider_sections(config)
    if entry is None and providers.get(name) is not None:
        saved = providers[name]
        if not isinstance(saved, dict):
            raise ValueError("invalid_saved_config")
        entry = {key: value for key, value in saved.items() if key not in ("api_key", "key")}
    if entry is not None:
        providers[name] = entry
    llm["providers"] = providers
    config["llm"] = llm


def _write_confirmed(path, value):
    # Replacement may have succeeded even when subsequent cleanup failed.
    with suppress(Exception):
        _atomic_write_json(path, value, backup=True)
    return _load_json(path) == value


def _persist_provider(config_path, data_dir, name, draft=None, *, deleting=False):
    total = synced = 0
    saved = False

    def result(code):
        return _settings_result(code, saved=saved, total=total, synced=synced, deleting=deleting)

    try:
        with file_lock(config_path):
            config = _load_json(config_path)
            try:
                _, providers = _provider_sections(config)
            except ValueError:
                return result("config_error")
            current = providers.get(name)
            if current is not None and not isinstance(current, dict):
                return result("config_error")
            if deleting and current is None:
                return result("provider_not_found")
            secrets = _provider_secrets(config, draft["api_key"] if draft else "")
            _remember_provider_secrets(config_path, secrets)
            entry = None
            if not deleting:
                entry = dict(current or {}, **{k: draft[k] for k in _DRAFT_FIELDS})
                try:
                    secret = _draft_key(draft, config)
                except ValueError:
                    return result("config_error")
                if secret:
                    entry["api_key"] = secret
                    entry.pop("key", None)
                if _draft_discloses_key(draft, config, secrets):
                    return result("invalid")
            _update_provider(config, name, entry)
            if _metadata_has_secret(config, secrets):
                return result("invalid")
            paths = watch_config_paths(data_dir)
            total = len(paths)
            if not _write_confirmed(config_path, config):
                return result("storage_error")
            saved = True
            # Keep the canonical lock through copy publication. Only this provider
            # is changed; per-room/global gates, budgets and active choice stay put.
            for path in paths:
                # A failed copy cannot hide later successes or expose private filenames.
                with suppress(Exception), file_lock(path):
                    sub = _load_json(path)
                    _update_provider(sub, name, entry)
                    synced += _write_confirmed(path, sub)
            return result("ok" if synced == total else "partial_sync")
    except Exception:
        return result("storage_error")


def save_provider_config(config_path, data_dir, body):
    """Save one provider without enabling LLM or changing runtime controls."""
    try:
        draft = _provider_draft(body)
    except (TypeError, ValueError):
        return _settings_result("invalid")
    return _persist_provider(config_path, data_dir, draft["provider"], draft)


def delete_provider_key(config_path, data_dir, body):
    """Only this explicit operation removes both current and legacy key fields."""
    try:
        if not isinstance(body, dict) or set(body) != {"provider"}:
            raise ValueError
        name = _provider_name(body["provider"])
    except (TypeError, ValueError):
        return _settings_result("invalid", deleting=True)
    return _persist_provider(config_path, data_dir, name, deleting=True)


_TEST_MESSAGES = {
    "application_stopping": "应用正在停止，连接测试未发送。",
    "global_paused": "内置AI调用已暂停；请先明确允许，再进行连接测试。",
    "control_unavailable": "暂时无法确认AI控制状态；连接测试未发送。",
    "ok": "连接测试成功。",
    "missing_key": "请先填写或保存 API 密钥。",
    "invalid_config": "测试配置不正确，请检查协议、地址和模型。",
    "auth_failed": "接口未接受该密钥，请核对密钥及权限。",
    "rate_limited": "接口限流或额度不足，请稍后重试。",
    "model_not_found": "接口地址或模型不存在，请核对设置。",
    "timeout": "连接测试超时，请稍后重试。",
    "network_error": "无法连接模型接口，请检查网络与地址。",
    "busy": "该提供商已有连接测试进行中。",
    "upstream_error": "接口未返回可用的测试结果，请核对协议和模型。",
}


def _test_result(code, usage=None):
    result = {"ok": code == "ok", "code": code, "message": _TEST_MESSAGES[code],
              "transport": "direct"}
    if usage:
        result["usage"] = {key: value for key, value in usage.items() if key in (*TOKEN_FIELDS, "total_tokens")
                           and _nonnegative_int(value) is not None and value <= 10**9}
    return result


def _test_remaining(deadline, cancelled):
    remaining = deadline - time.monotonic()
    if cancelled.is_set() or remaining <= 0:
        raise TimeoutError
    return remaining


class _TestControlPaused(RuntimeError):
    def __init__(self, code):
        self.code = code


def _provider_http_request(settings, deadline, cancelled, state):
    """Exactly one POST, no redirects/retries; never log response or credentials.

    DNS may block below Python's socket timeout. The outer deadline returns on
    time, and the post-connect cancellation check prevents a late HTTP request.
    """
    def apply_deadline():
        remaining = _test_remaining(deadline, cancelled)
        if state.get("socket") is not None:
            state["socket"].settimeout(remaining)

    parts = urlsplit(settings["base_url"])
    connection_type = (http.client.HTTPSConnection if parts.scheme == "https"
                       else http.client.HTTPConnection)
    options = {"timeout": _test_remaining(deadline, cancelled)}
    if parts.scheme == "https":
        options["context"] = ssl.create_default_context()
    connection = connection_type(parts.hostname, parts.port, **options)
    state["connection"] = connection
    with closing(connection):
        connection.connect()
        state["socket"] = connection.sock
        apply_deadline()
        payload = {"model": settings["model"],
                   "messages": [{"role": "user", "content": "Reply OK."}],
                   "max_tokens": 8, "stream": False}
        if settings["protocol"] == "doubao":
            payload["thinking"] = {"type": "disabled"}
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        path = (parts.path.rstrip("/") or "") + "/chat/completions"
        state["check_control"]()  # DNS/connect may have outlived a global pause.
        apply_deadline()  # A control read can itself outlive a cancellation.
        connection.request("POST", path, body=data, headers={
            "Authorization": "Bearer " + settings["api_key"],
            "Content-Type": "application/json", "Accept": "application/json"})
        response = connection.getresponse()
        if not 200 <= response.status < 300:
            errors = {401: "auth_failed", 403: "auth_failed", 429: "rate_limited",
                      404: "model_not_found"}
            return _test_result(errors.get(response.status, "upstream_error"))
        content = bytearray()
        while True:
            apply_deadline()
            chunk = response.read1(min(8192, 65537 - len(content)))
            if not chunk:
                break
            content.extend(chunk)
            if len(content) > 65536:
                return _test_result("upstream_error")
        _test_remaining(deadline, cancelled)
        try:
            record = json.loads(content)
            text = record["choices"][0]["message"]["content"]
            if not isinstance(text, str) or not text.strip():
                raise ValueError
            usage = record.get("usage")
        except (KeyError, IndexError, TypeError, ValueError, UnicodeError):
            return _test_result("upstream_error")
        return _test_result("ok", usage if isinstance(usage, dict) else None)


def test_provider_connection(config_path, data_dir, body, *, application_guard=None):
    """Test an unsaved draft using an entered or saved key, without saving it.

    Caller gets an answer within the eight-second wall-clock budget. A timed-out
    worker retains its provider lock until it really exits, preventing a second
    potentially billable request while a blocked resolver/connection unwinds.
    """
    deadline = time.monotonic() + _PROVIDER_TEST_TIMEOUT
    try:
        draft = _provider_draft(body)
    except (TypeError, ValueError):
        return _test_result("invalid_config")
    control = application_control(config_path, data_dir)
    if not control["allowed"]:
        return _test_result(control["reason"])
    identity = (os.path.normcase(os.path.abspath(config_path)), draft["provider"])
    with _TEST_LOCKS_GUARD:
        lock = _TEST_LOCKS.setdefault(identity, threading.Lock())
    if not lock.acquire(blocking=False):
        return _test_result("busy")
    cancelled, finished = threading.Event(), threading.Event()
    def check_control():
        if application_guard is not None and application_guard() is not True:
            raise _TestControlPaused("application_stopping")
        reason = control_block_reason(application_control(config_path, data_dir), control["epoch"],
                                      changed="global_paused")
        if reason:
            raise _TestControlPaused(reason)
    state = {"check_control": check_control}

    def run():
        result = _test_result("network_error")
        try:
            config = _load_json(config_path)
            secrets = _provider_secrets(config, draft["api_key"])
            try:
                key = _draft_key(draft, config)
            except ValueError:
                key = ""
            settings = dict(draft, api_key=key)
            if _draft_discloses_key(settings, config, secrets):
                result = _test_result("invalid_config")
            elif not key:
                result = _test_result("missing_key")
            else:
                _test_remaining(deadline, cancelled)
                check_control()
                result = _provider_http_request(settings, deadline, cancelled, state)
        except _TestControlPaused as error:
            result = _test_result(error.code)
        except (TimeoutError, socket.timeout):
            result = _test_result("timeout")
        except Exception:
            pass  # Never expose transport exceptions, URLs or credentials.
        finally:
            state["result"] = result
            lock.release()
            finished.set()

    try:
        threading.Thread(target=run, name="provider-connection-test", daemon=True).start()
    except Exception:
        lock.release()
        return _test_result("network_error")
    if finished.wait(max(0, deadline - time.monotonic())):
        return state["result"]
    cancelled.set()
    # Interrupt slow response bodies without waiting on buffered-reader locks.
    connection = state.get("connection")
    sock = state.get("socket") or getattr(connection, "sock", None)
    if sock is not None:
        with suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)
            sock.close()
    return _test_result("timeout")


def set_key(config_path, data_dir, provider, key):
    """换/加 key。调用方负责交互输入（不回显、不进 shell 历史）。"""
    with file_lock(config_path):
        cfg = _load_json(config_path)
        if not isinstance(cfg, dict):
            raise RuntimeError("config.json 读不出来，保留原文件并拒绝换 key: %s" % config_path)
        llm = _dict_or_empty(cfg.get("llm"))
        providers = _dict_or_empty(llm.get("providers"))
        entry = _dict_or_empty(providers.get(provider))
        entry["api_key"] = str(key).strip()
        providers[provider] = entry
        return sync_llm_config(config_path, data_dir, providers=providers)


def _main(argv):
    """命令行入口。状态机不在这里，这里只改文件。

    status | on | off | provider <name> | config-on | config-off | set-key <provider>
    purpose-on <realtime|review> | purpose-off <realtime|review> | budget <tokens>
    """
    import argparse
    from datetime import date
    root = _project_root()
    data_dir = os.path.join(root, "data")
    config_path = os.path.join(root, "config.json")
    required = {
        "provider": "provider <name>", "set-key": "set-key <provider>",
        "budget": "budget <每日 token 上限>（0=不设限）",
    }
    parser = argparse.ArgumentParser(prog="board_llm")
    parser.add_argument("cmd", choices=["status", "on", "off", "provider", "config-on", "config-off",
                                        "set-key", "purpose-on", "purpose-off", "budget"])
    parser.add_argument("arg", nargs="?")
    args = parser.parse_args(argv)
    cmd, arg = args.cmd, args.arg
    if cmd in required and not arg:
        print("用法：" + required[cmd])
        return 2
    if cmd == "status":
        status = read_status(data_dir, config_path, date.today().isoformat())
        status.pop("providers", None)
        print(json.dumps(status, ensure_ascii=False, indent=2))
    elif cmd == "budget":
        try:
            tokens = int(float(arg))
        except ValueError:
            print("不是数字：%s" % arg)
            return 2
        result = sync_llm_config(config_path, data_dir, budget=tokens)
        print("日护栏 daily_token_budget=%s，同步副本 %d 份" % (result["budget"], result["count"]))
        print("注意：账本进程启动时读一次；改完想立刻按新值算，重启对应 watch。")
    elif cmd.startswith("config-"):
        if cmd == "config-off":
            write_gate(data_dir, enabled=False, actor="cli")
        result = sync_llm_config(config_path, data_dir, enabled=cmd == "config-on")
        print("默认总许可 enabled=%s，同步副本 %d 份" % (result["enabled"], result["count"]))
        print("config-off同时暂停运行许可；config-on不解除既有运行时暂停，需显式on。主播自动另行开启。")
    elif cmd == "set-key":
        import getpass
        key = getpass.getpass("输入 %s 的 api_key（不回显）：" % arg)
        if not key.strip():
            print("空值，已放弃")
            return 1
        result = set_key(config_path, data_dir, arg, key)
        print("已写入 config.json（.bak 已备份）并同步 %d 份副本" % result["count"])
    else:
        if cmd.startswith("purpose-"):
            if arg not in ("realtime", "review"):
                print("用法：purpose-on|purpose-off <realtime|review>"
                      "（realtime=实时台词辅助/画像，review=对外复盘建议）")
                return 2
            result = write_gate(data_dir, purposes={arg: cmd == "purpose-on"}, actor="cli").get("purposes")
        elif cmd == "provider":
            result = write_gate(data_dir, active_provider=arg, actor="cli")
        else:
            result = write_gate(data_dir, enabled=cmd == "on", actor="cli")
        print(json.dumps(result, ensure_ascii=False))
        if cmd != "provider":
            print("已写入 %s（调用链 2s 内生效，无需重启）" % gate_path(data_dir))
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
