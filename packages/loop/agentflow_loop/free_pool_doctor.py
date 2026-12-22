"""Doctor rows for OpenRouter's account-level free pool and key credit state.

Every row is advisory. The probe cache carries only the numeric and boolean
fields the rows need; the key itself is never written, logged or returned.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from agentflow_free import budget, key_check, pool, usage

KEY_VAR = "OPENROUTER_API_KEY"
CACHE_TTL_S = 600
CACHE_FILE = "pool_key_check.json"


def _number(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _money(value) -> str:
    return "-" if value is None else f"${value:.2f}"


def _percent(value) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:g}"


def _bool_text(value) -> str:
    return "-" if value is None else str(value).lower()


def _key(settings, read_secret=None) -> str | None:
    """env first, then the install's secrets file through the injected reader."""
    if os.environ.get(KEY_VAR):
        return os.environ[KEY_VAR]
    path = getattr(settings, "secrets_file", None)
    if not path or read_secret is None:
        return None
    try:
        return read_secret(Path(path), {KEY_VAR})
    except Exception:                                                   # noqa: BLE001
        return None


def _cache_path(settings) -> Path | None:
    state_dir = getattr(settings, "state_dir", None)
    if not state_dir:
        return None
    try:
        return Path(state_dir) / "free" / CACHE_FILE
    except (TypeError, ValueError):
        return None


def _valid_doc(doc) -> bool:
    return (isinstance(doc, dict)
            and isinstance(doc.get("key"), dict)
            and isinstance(doc.get("credits"), dict))


def _scrub_secret(value, secret: str):
    """Remove the key wherever a hostile or broken probe payload echoed it."""
    if isinstance(value, str):
        return value.replace(secret, "") if secret else value
    if isinstance(value, dict):
        return {_scrub_secret(k, secret) if isinstance(k, str) else k:
                _scrub_secret(v, secret) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub_secret(item, secret) for item in value]
    if isinstance(value, tuple):
        return tuple(_scrub_secret(item, secret) for item in value)
    return value


def _cache_doc(doc) -> dict:
    """The small allow-listed probe shape cached on disk - never the key."""
    key_doc = doc["key"]
    credits_doc = doc["credits"]
    return {"key": {"is_free_tier": key_doc.get("is_free_tier"),
                    "limit_remaining": key_doc.get("limit_remaining")},
            "credits": {"total_credits": credits_doc.get("total_credits"),
                        "total_usage": credits_doc.get("total_usage")}}


def _write_cache(path: Path | None, doc) -> None:
    if path is None:
        return
    tmp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"ts": datetime.now().isoformat(timespec="seconds"),
                   "doc": _cache_doc(doc) if doc is not None else None}
        fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, path)
    except Exception:                                                   # noqa: BLE001
        if tmp is not None:
            try:
                Path(tmp).unlink(missing_ok=True)
            except OSError:
                pass


def _read_cache(path: Path | None) -> tuple[bool, dict | None]:
    """(hit, doc). A cached failed probe is a hit with doc=None."""
    if path is None:
        return False, None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        ts = datetime.fromisoformat(str(payload.get("ts")))
    except (OSError, TypeError, ValueError, AttributeError):
        return False, None
    now = datetime.now(ts.tzinfo) if ts.tzinfo is not None else datetime.now()
    age = (now - ts).total_seconds()
    if not 0 <= age < CACHE_TTL_S:
        return False, None
    if "doc" not in payload:
        return False, None
    doc = payload["doc"]
    if doc is not None and not _valid_doc(doc):
        return False, None
    return True, doc


def _probe_doc(settings, key: str, probe) -> tuple[dict | None, bool]:
    """(doc, fresh). The probe runs at most once per CACHE_TTL_S."""
    path = _cache_path(settings)
    hit, cached = _read_cache(path)
    if hit:
        return cached, False
    try:
        doc = probe(key)
    except Exception:                                                   # noqa: BLE001
        doc = None
    if doc is not None and not _valid_doc(doc):
        doc = None
    if doc is not None:
        doc = _scrub_secret(doc, key)
    _write_cache(path, doc)
    return doc, True


def _first_total_usage_today(state_dir) -> float | None:
    """The first OpenRouter credits reading in today's local usage ledger."""
    today = datetime.now().date().isoformat()
    for row in usage.rows(state_dir):
        if (row.get("provider") != "openrouter" or row.get("kind") != usage.CREDITS_KIND
                or not str(row.get("ts", "")).startswith(today)):
            continue
        value = _number(row.get("total_usage"))
        if value is not None:
            return value
    return None


def _spent_today(settings, credits: dict) -> float | None:
    current = _number(credits.get("total_usage"))
    first = _first_total_usage_today(getattr(settings, "state_dir", None))
    if current is None or first is None:
        return None
    return current - first


def _record_probe(settings, doc: dict) -> None:
    try:
        usage.record_credits(getattr(settings, "state_dir", None), "openrouter", doc["credits"])
    except Exception:                                                   # noqa: BLE001
        pass


def _cap_row(settings) -> tuple[bool, str] | None:
    cfg = pool.pool_config(settings)
    if cfg is None:
        return None
    cap = pool.cap_for(settings)
    if cap is None:
        return None
    return (True, f"free pool: openrouter {cap}/day for this install "
                  f"(pool {cfg['requests_per_day']}, {cfg['installs']} installs, "
                  f"{_percent(cfg['headroom_percent'])}% headroom)")


def _report_rows(report: key_check.KeyReport, budget: float) -> list[tuple[bool, str]]:
    rows = [(True, f"free pool: key is_free_tier={_bool_text(report.is_free_tier)}, "
                   f"free requests used today {report.free_requests_used}, "
                   f"credits {_money(report.credits_purchased)} purchased / "
                   f"{_money(report.credits_remaining)} remaining")]
    if report.can_spend:
        budget_kind = "(free only)" if budget == 0 else "(owner-approved)"
        warning = (f"free pool: WARNING key can pay for non-free models - "
                   f"paid budget {_money(budget)} {budget_kind}, "
                   f"spent today {_money(report.spent_today)}, "
                   f"credits remaining {_money(report.credits_remaining)}")
        if (report.spent_today is not None and report.spent_today >= budget
                and (budget > 0 or report.spent_today > 0)):
            warning += " BUDGET REACHED"
        rows.append((True, warning))
    return rows


def _paid_first_row(settings, report: key_check.KeyReport) -> tuple[bool, str] | None:
    """The paid-first gate's current verdict as one advisory row (mail
    #853181): which model the lane would serve now - the configured paid
    slug while the account balance is above the floor, the `:free` hold
    below it or on an unreadable balance. None when no [free.paid_models]
    openrouter entry is configured. The figures come from the probe doc the
    checks already fetched - no extra endpoint call."""
    free_cfg = getattr(settings, "free", None) or {}
    paid = budget.paid_model(free_cfg)
    if not paid:
        return None
    floor = budget._paid_floor(free_cfg)
    cfg = pool.pool_config(settings)
    remaining = report.credits_remaining
    spent_s = (f", {_money(report.spent_today)} spent today"
               if report.spent_today is not None else "")
    if remaining is None:
        return (True, "free pool: paid-first gate: openrouter balance "
                      "unreadable - holding :free")
    if cfg is not None and cfg["paid_budget_usd"] <= 0:
        return (True, "free pool: paid-first gate: held free-only "
                      "([free.pool] paid_budget_usd is 0)")
    if (cfg is not None and cfg["paid_budget_usd"] > 0
            and report.spent_today is not None
            and report.spent_today >= cfg["paid_budget_usd"]):
        return (True, f"free pool: paid-first gate: held - paid budget "
                      f"{_money(cfg['paid_budget_usd'])} spent today"
                      f"{spent_s}")
    if remaining > floor:
        return (True, f"free pool: paid-first gate: paid {paid} serving "
                      f"({_money(remaining)} left{spent_s} > "
                      f"{_money(floor)} floor)")
    return (True, f"free pool: paid-first gate: :free serving "
                  f"({_money(remaining)} left{spent_s} at/below "
                  f"{_money(floor)} floor)")


def checks(settings, *, probe=key_check.probe, read_secret=None) -> list[tuple[bool, str]]:
    """Advisory `free pool:` rows for the install split and the OpenRouter key."""
    rows = []
    cap_row = _cap_row(settings)
    if cap_row is not None:
        rows.append(cap_row)

    key = _key(settings, read_secret)
    if not key:
        return rows

    doc, fresh = _probe_doc(settings, key, probe)
    if doc is None:
        rows.append((True, "free pool: key check unavailable (fetch failed)"))
        return rows

    counts = usage.daily_counts(getattr(settings, "state_dir", None), "openrouter")
    spent = _spent_today(settings, doc["credits"])
    if fresh:
        _record_probe(settings, doc)
    report = key_check.classify(doc, counts["requests"])
    report = replace(report, spent_today=spent)
    rows.extend(_report_rows(report, pool.paid_budget_usd(settings)))
    try:
        gate_row = _paid_first_row(settings, report)
    except Exception:                                                   # noqa: BLE001
        gate_row = None
    if gate_row is not None:
        rows.append(gate_row)
    return rows
