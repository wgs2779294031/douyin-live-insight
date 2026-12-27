"""Optional user-entered estimate prices; immutable snapshots live in metrics.

This module neither calls a model nor reads/writes a budget or usage ledger.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, localcontext
import json
from pathlib import Path
import re
import uuid

from file_lock import atomic_bytes, file_lock
from llm_client import (
    PROVIDER_NAME as _IDENTITY, TOKEN_FIELDS, _configured_secrets, _token_count,
    canonical_llm_source, has_controls, matches_secret, read_llm_document, source_secret_set,
)

FIELD = "cost_estimates"
_CURRENCY = re.compile(r"[A-Z]{3,8}\Z")
_VERSION = re.compile(r"[0-9a-f]{32}\Z")


class PriceError(ValueError):
    def __init__(self, code="invalid_price"):
        self.code = code
        super().__init__("估算单价字段无效或配置不可读取。")


def _canonical(path):
    return Path(canonical_llm_source(str(path)))


def _config(path):
    try:
        return read_llm_document(path)
    except Exception:
        raise PriceError("price_config_unavailable") from None


def _secrets(config, path=None):
    result = _configured_secrets(config)
    if path is not None:
        result.update(source_secret_set(str(path)).copy())
    return result


def _contains_secret(row, secrets):
    # Called only after schema validation. All accepted values are scalar.
    return any(matches_secret(value, secrets) for value in row.values())


def _identity(provider, model):
    if not isinstance(provider, str) or not _IDENTITY.fullmatch(provider):
        raise PriceError()
    if (not isinstance(model, str) or not 1 <= len(model) <= 256 or model != model.strip()
            or has_controls(model)):
        raise PriceError()
    return provider, model


_RATES = ("input_per_million", "output_per_million")
_FIELDS = {"provider", "model", "currency", *_RATES}
_STAMP = {"source", "version", "saved_at"}


def _validate(value, *, stored):
    if not isinstance(value, dict) or value.keys() != (_FIELDS | _STAMP if stored else _FIELDS):
        raise PriceError()
    _identity(value["provider"], value["model"])
    rates = [value[key] for key in _RATES if value[key] is not None]
    # Both comparisons must hold. This also rejects infinities and NaN.
    if any(type(rate) not in (int, float) or not 0 <= rate <= 10**12 for rate in rates):
        raise PriceError()
    removing = not stored and not rates
    currency = value["currency"]
    if not isinstance(currency, str) or (not removing or currency) and not _CURRENCY.fullmatch(currency):
        raise PriceError()
    return removing


def _snapshot(value):
    _validate(value, stored=True)
    if value["source"] != "user_entered" or not isinstance(value["version"], str) or not _VERSION.fullmatch(value["version"]):
        raise PriceError()
    try:
        stamp = datetime.fromisoformat(value["saved_at"])
        if stamp.tzinfo is None:
            raise ValueError
    except (TypeError, ValueError):
        raise PriceError() from None
    return value.copy()  # Every accepted field is scalar.


def _entries(config, path=None):
    """Retain the identity index used for duplicate rejection through reads and edits."""
    raw = config.get("llm", {}).get(FIELD, {"schema": 1, "entries": []})
    if (not isinstance(raw, dict) or set(raw) != {"schema", "entries"}
            or type(raw["schema"]) is not int or raw["schema"] != 1
            or not isinstance(raw["entries"], list) or len(raw["entries"]) > 256):
        raise PriceError("price_config_unavailable")
    entries, secrets = {}, _secrets(config, path)
    try:
        for value in raw["entries"]:
            row = _snapshot(value)
            key = row["provider"], row["model"]
            if key in entries or _contains_secret(row, secrets):
                raise PriceError()
            entries[key] = row
    except PriceError:
        raise PriceError("price_config_unavailable") from None
    return entries


def read_prices(config_path):
    path = _canonical(config_path)
    return {"schema": 1, "entries": list(_entries(_config(path), path).values())}


def price_snapshot(config_path, provider, model):
    """Capture before final send admission. Missing/invalid prices remain absent."""
    if not config_path:
        return None
    try:
        key = _identity(provider, model)
        path = _canonical(config_path)
        return _entries(_config(path), path).get(key)
    except Exception:
        return None


def _write(path, value):
    try:
        raw = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8") + b"\n"
        if len(raw) > 1024 * 1024 or path.is_symlink():
            raise ValueError
        before = path.read_bytes()
        # Keep the established private configuration backup convention.
        backup = Path(str(path) + ".bak")
        if backup.is_symlink():
            raise ValueError
        atomic_bytes(backup, before)
        atomic_bytes(path, raw)
        if path.read_bytes() != raw:
            raise OSError
    except Exception:
        raise PriceError("price_storage_error") from None


def save_prices(config_path, body):
    """Save only estimate metadata; blank both sides removes the current price."""
    removing = _validate(body, stored=False)
    key = body["provider"], body["model"]
    path = _canonical(config_path)
    with file_lock(path):
        config = _config(path)
        if _contains_secret(body, _secrets(config, path)):
            raise PriceError()
        entries = _entries(config, path)
        entries.pop(key, None)
        entry = None if removing else dict(body, source="user_entered", version=uuid.uuid4().hex,
                                           saved_at=datetime.now(timezone.utc).isoformat())
        if entry:
            entries[key] = _snapshot(entry)
        if len(entries) > 256:
            raise PriceError()
        config.setdefault("llm", {})[FIELD] = {"schema": 1, "entries": [entries[k] for k in sorted(entries)]}
        _write(path, config)
    return {"ok": True, "config_saved": True, "entry": entry, "prices": config["llm"][FIELD]}


def estimate_known_usage(record):
    """Exact decimal known-part estimate using only this record's saved snapshot."""
    if not isinstance(record, dict):
        return None
    try:
        price = _snapshot(record.get("price_snapshot"))
        if any(record.get(key) is not None and record[key] != price[key] for key in ("provider", "model")):
            return None
    except PriceError:
        return None
    result = {key: price[key] for key in ("currency", "version", "source", "saved_at")}
    known = []
    with localcontext() as context:
        context.prec = 80
        for name, token_field in zip(("input", "output"), TOKEN_FIELDS):
            count, rate = _token_count(record.get(token_field)), price[name + "_per_million"]
            priced = count is not None and count <= 10**30 and rate is not None
            if priced:
                known.append(Decimal(count) * Decimal(str(rate)) / 1000000)
            result[name + "_priced"] = priced
            result[name + "_amount"] = format(known[-1], "f") if priced else None
        return dict(result, amount=format(sum(known), "f") if known else None, complete=len(known) == 2)
