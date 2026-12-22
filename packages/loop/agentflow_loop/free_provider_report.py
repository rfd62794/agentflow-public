"""The `providers` section of `agentflow free outcomes` (Free_Provider_Routing §4).

Per provider: today's calls, ok calls and tokens from the lane's own usage
ledger (usage.daily_by_provider_kind), the effective daily cap and the used
fraction - the same numbers routing.order's quota-fill rule reads - plus
the per-(provider, kind) split and, under "quality", the measured precision
per (provider, kind) that routing.order's quality rule reads
(Free_Routing_Quality_Learning). free_outcomes_report calls
provider_usage() for summary_json's `providers` key and text_lines() for
the printed section. Nothing here writes or touches a provider.
"""

from __future__ import annotations

from datetime import datetime

from agentflow_free import budget, quality, usage


def _quality_map(settings) -> dict:
    """quality.provider_kind_precision on the ramp's configured window -
    the same numbers routing.order's default quality seam reads. Never
    raises: a broken read is an empty map."""
    try:
        from agentflow_loop import free_ramp
        window = int(free_ramp.ramp_cfg(settings).get("window"))
    except Exception:                                   # noqa: BLE001
        window = None
    try:
        return quality.provider_kind_precision(
            getattr(settings, "state_dir", None), window=window)
    except Exception:                                   # noqa: BLE001
        return {}


def _provider_order(settings, by_kind: dict) -> list[str]:
    """Configured [free] providers first (in order), then any provider a
    ledger row names that the config no longer lists."""
    lane = getattr(settings, "free", None) or {}
    providers = lane.get("providers") or []
    if isinstance(providers, str):
        providers = [providers]
    out = [str(p) for p in providers]
    out += sorted(p for p in by_kind if p not in out)
    return out


def provider_usage(settings, now: datetime | None = None) -> dict:
    """{provider: {"requests", "ok", "tokens_in", "tokens_out", "cap",
    "cap_source", "used", "used_fraction", "kinds": {kind: counts},
    "quality": {kind: {"samples", "precision"}}}} for every
    configured provider plus any provider today's ledger rows name. `used`
    is in the provider's own unit (requests, or tokens for the token-counted
    ones); used_fraction is None when no cap is known."""
    now = now or datetime.now()
    by_kind = usage.daily_by_provider_kind(getattr(settings, "state_dir", None), now)
    measured = _quality_map(settings)
    # a provider with quality history but no calls today still surfaces
    by_kind_all = dict(by_kind)
    for provider in measured:
        by_kind_all.setdefault(provider, {})
    out: dict[str, dict] = {}
    for provider in _provider_order(settings, by_kind_all):
        kinds = by_kind.get(provider) or {}
        entry = {"requests": 0, "ok": 0, "tokens_in": 0, "tokens_out": 0}
        for kind_counts in kinds.values():
            for field in entry:
                entry[field] += kind_counts[field]
        try:
            cap, source = budget.effective_cap(settings, provider)
        except Exception:                                   # noqa: BLE001
            cap, source = None, None
        used = (entry["tokens_in"] + entry["tokens_out"]
                if provider in budget._TOKEN_COUNTED else entry["requests"])
        entry["cap"] = cap
        entry["cap_source"] = source
        entry["used"] = used
        entry["used_fraction"] = (used / cap) if cap else None
        entry["kinds"] = kinds
        entry["quality"] = measured.get(provider) or {}
        out[provider] = entry
    return out


def text_lines(settings, now: datetime | None = None) -> list[str]:
    """The report's provider section as lines to append verbatim: a per-
    provider row (calls, ok, tokens, cap, used fraction) with the per-kind
    split indented beneath it. [] when no provider is configured and no
    ledger rows exist."""
    now = now or datetime.now()
    data = provider_usage(settings, now)
    if not data:
        return []
    lines = ["", "providers:",
             f"{'provider':<11} {'calls':>6} {'ok':>6} {'tokens':>10} "
             f"{'cap':>8} {'used':>6}"]
    for provider, info in data.items():
        tokens = info["tokens_in"] + info["tokens_out"]
        cap = "-" if info["cap"] is None else str(info["cap"])
        frac = ("-" if info["used_fraction"] is None
                else f"{info['used_fraction'] * 100:.0f}%")
        lines.append(f"{provider:<11} {info['requests']:>6} {info['ok']:>6} "
                     f"{tokens:>10} {cap:>8} {frac:>6}")
        zero = {"requests": 0, "ok": 0, "tokens_in": 0, "tokens_out": 0}
        # quality can name a kind today's calls did not touch (verdicts join
        # calls from earlier days) - show the measured number either way
        for kind in sorted(set(info["kinds"]) | set(info.get("quality") or {})):
            k = info["kinds"].get(kind) or zero
            q = (info.get("quality") or {}).get(kind) or {}
            prec = (f"prec {q['precision']:.2f} (n={q['samples']})"
                    if q.get("samples") else "-")
            lines.append(f"  {kind:<9} {k['requests']:>6} {k['ok']:>6} "
                         f"{k['tokens_in'] + k['tokens_out']:>10}  {prec}")
    return lines
