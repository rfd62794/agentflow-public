"""Measured per-(provider, kind) precision (Free_Routing_Quality_Learning).

routing.order's task-shape and quota rules know nothing about quality: they
cannot tell that provider A's `review` answers land verdicts more often than
provider B's. This module is the read path that feeds that signal back: it
joins the lane's own usage ledger (provider, kind, ts per attempted call) to
the outcome ledger's resolved predictions (provider, model, at) and returns

    {provider: {kind: {"samples": n, "precision": p}}}

A prediction's `provider` comes from the row itself (client.ask's meta at
emit time); when it is absent it is derivable only when the ledger shows the
prediction's model served by exactly one provider. The prediction's routing
kind comes from the usage row nearest its timestamp under the same
(provider, model) - the kind the call actually rode. Scoring is
outcomes.precision's - the ramp's own arithmetic, never reimplemented.

One exclusion (Free_Lane_Limits_Fail_Closed): a resolved row whose own
prediction acted on it - a verify-queue reorder, defer or prescreen the
verdict caused, recorded in outcomes' acted.json - never counts. The lane's
verdict changed the outcome it was then scored against; counting it would
let a provider be promoted on precision it manufactured.

Advisory only, like both ledgers: every read failure is an empty map, never
a raised ordering. agentflow_loop imports this module; this module imports
nothing back.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from agentflow_free import outcomes, usage

#: The default per-bucket window, mirroring free_ramp.DEFAULTS["window"].
#: Callers with settings pass the configured [free.ramp] window through.
DEFAULT_WINDOW = 30


def _ts(row: dict, field: str):
    """The row's parsed timestamp, or None on a missing/malformed one."""
    try:
        return datetime.fromisoformat(str(row.get(field) or ""))
    except (TypeError, ValueError):
        return None


def _calls(rows: list[dict]) -> list[dict]:
    """Usage rows that are real calls - credit-balance probes never join."""
    return [r for r in rows if str(r.get("kind") or "") != usage.CREDITS_KIND]


def _nearest(rows: list[dict], at, provider=None, model=None) -> dict | None:
    """The call row closest to `at` honoring the given filters (a None filter
    matches everything); None when nothing matches. Rows with unparseable
    timestamps sort behind datable ones."""
    best, best_d = None, None
    for row in rows:
        if provider is not None and row.get("provider") != provider:
            continue
        if model is not None and row.get("model") != model:
            continue
        ts = _ts(row, "ts")
        dist = abs((ts - at).total_seconds()) if ts and at else float("inf")
        if best is None or dist < best_d:
            best, best_d = row, dist
    return best


def _derive_provider(rows: list[dict], model) -> str | None:
    """The single provider the ledger shows serving `model` - the derivation
    for prediction rows written before provider was recorded. None when the
    model is unrecorded or ambiguous across providers."""
    if not model:
        return None
    seen = {str(r.get("provider") or "") for r in rows if r.get("model") == model}
    seen.discard("")
    return seen.pop() if len(seen) == 1 else None


def _self_influenced(row: dict, acted: dict) -> bool:
    """True when this prediction's own recorded action (a reorder, a defer,
    a prescreen - outcomes.acted) precedes its outcome: the verdict moved
    the queue row whose fate it is now scored against. Any doubt on the
    stamps - a missing or unparseable one on either side - counts as
    influenced: the exclusion fails closed."""
    mark = acted.get(str(row.get("id") or ""))
    if not isinstance(mark, dict):
        return False
    try:
        acted_at = datetime.fromisoformat(str(mark.get("at") or ""))
        resolved_at = datetime.fromisoformat(str(row.get("resolved_at") or ""))
    except (TypeError, ValueError):
        return True
    if (acted_at.tzinfo is None) != (resolved_at.tzinfo is None):
        acted_at = acted_at.replace(tzinfo=None)
        resolved_at = resolved_at.replace(tzinfo=None)
    return acted_at <= resolved_at


def provider_kind_precision(state_dir, window=None) -> dict:
    """{provider: {kind: {"samples", "precision"}}} over every resolved
    prediction the ledgers can attribute. Unattributable rows (no provider
    and no unambiguous model, or no matching call row) drop out; scoring per
    bucket is outcomes.precision over the newest `window` rows. Never
    raises."""
    try:
        folder = Path(state_dir) / "free" if state_dir else None
        ledger = folder / outcomes.OUTCOMES_FILE if folder else None
        resolved = outcomes.resolved(ledger) if ledger else []
        acted = outcomes.actions(ledger) if ledger else {}
        calls = _calls(usage.rows(state_dir)) if state_dir else []
    except Exception:                                   # noqa: BLE001
        return {}
    buckets: dict[str, dict[str, list]] = {}
    for row in resolved:
        if _self_influenced(row, acted):
            continue
        provider = (str(row.get("provider") or "")
                    or _derive_provider(calls, row.get("model")) or "")
        if not provider:
            continue
        model = row.get("model") or None
        match = _nearest(calls, _ts(row, "at"), provider=provider, model=model)
        if match is None and model is not None:
            match = _nearest(calls, _ts(row, "at"), provider=provider)
        if match is None:
            continue
        kind = str(match.get("kind") or "")
        if not kind:
            continue
        buckets.setdefault(provider, {}).setdefault(kind, []).append(row)
    try:
        window = int(window) if window is not None else DEFAULT_WINDOW
    except (TypeError, ValueError):
        window = DEFAULT_WINDOW
    out: dict[str, dict] = {}
    for provider, kinds in buckets.items():
        out[provider] = {}
        for kind, rows_in in kinds.items():
            score, samples = outcomes.precision(rows_in, window)
            out[provider][kind] = {"samples": samples, "precision": score}
    return out
