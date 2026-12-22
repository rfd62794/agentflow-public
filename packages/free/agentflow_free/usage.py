"""The free lane's own usage store: append-only JSONL under state_dir/free/.

Same pattern as agentflow_loop.model_probe.append(): mkdir the parents, open
"a", one json.dumps(record) + "\n" per call. This is the lane's OWN counter
(F3) - it never reads or writes OpenClaw's watchdog db.
"""

from __future__ import annotations

import json
import math
from datetime import datetime
from pathlib import Path

USAGE_FILE = "usage.jsonl"
CREDITS_KIND = "credits"          # a balance probe, not a call - daily_counts skips it
INVENTORY_FILE = "inventory.json"


def _dollars(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _catalog_pricing(state_dir, provider: str, model: str) -> tuple | None:
    """(prompt, completion) USD/token for `model` from the stored inventory
    snapshot's `pricing` field - None when the snapshot does not say. Read
    straight off the JSON file: this module is the lane's ledger, and an
    inventory import would close a usage -> inventory -> client -> usage
    cycle."""
    try:
        doc = json.loads((Path(state_dir) / "free" / INVENTORY_FILE).read_text(
            encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    rows = (((doc or {}).get("providers") or {}).get(provider) or {}) \
        .get("models") or []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or row.get("id") != model:
            continue
        pricing = row.get("pricing") or {}
        prompt = _dollars(pricing.get("prompt"))
        completion = _dollars(pricing.get("completion"))
        if prompt is None or completion is None:
            return None
        return prompt, completion
    return None


def _cost_usd(state_dir, event: dict) -> float | None:
    """The row's catalog-priced cost: tokens_in * prompt + tokens_out *
    completion at the model's stored inventory rate. None when the snapshot
    does not price the model - absent means unknown, never a $0 guess."""
    provider, model = event.get("provider"), event.get("model")
    if not provider or not model:
        return None
    pricing = _catalog_pricing(state_dir, str(provider), str(model))
    if pricing is None:
        return None
    try:
        tokens_in = int(event.get("tokens_in") or 0)
        tokens_out = int(event.get("tokens_out") or 0)
    except (TypeError, ValueError):
        return None
    return tokens_in * pricing[0] + tokens_out * pricing[1]


def record(state_dir: Path, event: dict) -> None:
    """event = {"ts": <iso>, "provider": str, "model": str, "kind": str,
    "tokens_in": int, "tokens_out": int, "ok": bool}. Appends to
    state_dir/free/usage.jsonl, creating the folder if needed.

    The event may carry `cost_usd` (the provider's own per-call figure -
    OpenRouter answers `usage.cost` when asked); when it does not, a
    catalog-priced estimate is attached instead so every row on a priced
    model reports its dollars (mail #853181)."""
    event = dict(event)
    if "cost_usd" not in event and event.get("kind") != CREDITS_KIND:
        try:
            cost = _cost_usd(state_dir, event)
        except Exception:                                   # noqa: BLE001
            cost = None
        if cost is not None:
            event["cost_usd"] = cost
    path = Path(state_dir) / "free" / USAGE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(event) + "\n")


def record_credits(state_dir: Path, provider: str, credits: dict) -> None:
    """One credit-balance reading appended to the same usage.jsonl. Vercel
    carries {"balance", "total_used"}; OpenRouter carries {"total_credits",
    "total_usage"}. The provider's dollar guard reads it back through
    latest_credits; it is a probe, never a call."""
    if not state_dir:
        return
    row = {"ts": datetime.now().isoformat(timespec="seconds"),
           "provider": provider, "model": "", "kind": CREDITS_KIND,
           "tokens_in": 0, "tokens_out": 0, "ok": True,
           "balance": str(credits.get("balance", "")),
           "total_used": str(credits.get("total_used", ""))}
    for field in ("total_credits", "total_usage"):
        if field in credits:
            row[field] = str(credits.get(field, ""))
    record(state_dir, row)


def latest_credits(state_dir: Path, provider: str) -> dict | None:
    """The newest credits row for this provider - {"ts", "balance",
    "total_used"} - or None when none is on file."""
    try:
        lines = (Path(state_dir) / "free" / USAGE_FILE).read_text(encoding="utf-8").splitlines()
    except (OSError, TypeError):
        return None
    for line in reversed(lines):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if (isinstance(row, dict) and row.get("provider") == provider
                and row.get("kind") == CREDITS_KIND):
            return row
    return None


def rows(state_dir) -> list[dict]:
    """Every well-formed object row in usage.jsonl, in append order - credits
    probes included (callers skip them by kind). The all-history read the
    provider-kind quality join needs: a prediction can resolve days after
    the call that logged it. Missing/unreadable file -> []."""
    try:
        lines = (Path(state_dir) / "free" / USAGE_FILE).read_text(encoding="utf-8").splitlines()
    except (OSError, TypeError):
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def _rows_today(state_dir, now: datetime | None = None) -> list[dict]:
    """Every call row stamped on today's local date. Missing/unreadable -> [].
    CREDITS_KIND rows are balance probes, not calls, so they never count."""
    today = (now or datetime.now()).date().isoformat()
    return [row for row in rows(state_dir)
            if row.get("kind") != CREDITS_KIND
            and str(row.get("ts", "")).startswith(today)]


def daily_counts(state_dir: Path, provider: str, now: datetime | None = None) -> dict:
    """{"requests": n, "tokens_in": n, "tokens_out": n} for this provider's rows
    with ts on today's local date. Missing/unreadable file -> all zeros, never raises."""
    counts = {"requests": 0, "tokens_in": 0, "tokens_out": 0}
    for row in _rows_today(state_dir, now):
        if row.get("provider") != provider:
            continue
        counts["requests"] += 1
        try:
            counts["tokens_in"] += int(row.get("tokens_in") or 0)
            counts["tokens_out"] += int(row.get("tokens_out") or 0)
        except (TypeError, ValueError):
            pass
    return counts


def daily_counts_by_kind(state_dir: Path, now: datetime | None = None) -> dict:
    """{kind: {"requests", "tokens_in", "tokens_out", "ok"}} across providers -
    the per-task breakdown `free status` shows (§3.4's used/limit by kind)."""
    out: dict[str, dict] = {}
    for row in _rows_today(state_dir, now):
        kind = str(row.get("kind") or "ask")
        entry = out.setdefault(kind, {"requests": 0, "tokens_in": 0,
                                      "tokens_out": 0, "ok": 0})
        entry["requests"] += 1
        if row.get("ok"):
            entry["ok"] += 1
        try:
            entry["tokens_in"] += int(row.get("tokens_in") or 0)
            entry["tokens_out"] += int(row.get("tokens_out") or 0)
        except (TypeError, ValueError):
            pass
    return out


def daily_by_provider_kind(state_dir: Path, now: datetime | None = None) -> dict:
    """{provider: {kind: {"requests", "ok", "tokens_in", "tokens_out"}}} for
    today's rows - the same ledger read as daily_counts, grouped both ways,
    for the provider section of `agentflow free outcomes`
    (Free_Provider_Routing §4)."""
    out: dict[str, dict] = {}
    for row in _rows_today(state_dir, now):
        provider = str(row.get("provider") or "")
        kind = str(row.get("kind") or "ask")
        entry = out.setdefault(provider, {}).setdefault(
            kind, {"requests": 0, "ok": 0, "tokens_in": 0, "tokens_out": 0})
        entry["requests"] += 1
        if row.get("ok"):
            entry["ok"] += 1
        try:
            entry["tokens_in"] += int(row.get("tokens_in") or 0)
            entry["tokens_out"] += int(row.get("tokens_out") or 0)
        except (TypeError, ValueError):
            pass
    return out
