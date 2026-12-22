"""`agentflow free status` (§3.5): today's used/limit per provider, the live
markers (exhausted-until, pace resets), the picks the router would use, and
the per-task-kind breakdown - all read from the lane's own state files."""

from __future__ import annotations

from datetime import datetime

from agentflow_free import budget, inventory, limits, usage


def text(settings, now: datetime | None = None) -> str:
    now = now or datetime.now().astimezone()
    lane = getattr(settings, "free", None) or {}
    state_dir = getattr(settings, "state_dir", None)
    providers = lane.get("providers") or []
    if isinstance(providers, str):
        providers = [providers]

    lines = [f"free lane - {now.date().isoformat()}", ""]
    if not providers:
        lines.append("no providers configured ([free] providers in agentflow.toml)")
        return "\n".join(lines)

    doc = inventory.load(state_dir) or {}
    inv = doc.get("providers") or {}
    lines.append(f"{'provider':<11} {'today':>9} {'cap':>9}  cap source")
    for provider in providers:
        counts = usage.daily_counts(state_dir, provider, now)
        cap, source = budget.effective_cap(settings, provider)
        cap_s = str(cap) if cap is not None else "-"
        marks = []
        live = limits.live_exhaustion(state_dir, provider, now)
        if live is not None:
            until, key = live
            scope = "" if key == provider else f"{key.split('/', 1)[1]} "
            marks.append(f"{scope}exhausted until {until:%H:%M}")
        wait = limits.pace_seconds(state_dir, provider, now)
        if wait > 0:
            marks.append(f"paced {wait:.0f}s")
        minute = limits.learned_minute_caps(state_dir, provider)
        if minute.get("requests_per_minute"):
            marks.append(f"{minute['requests_per_minute']} rpm learned")
        entry = inv.get(provider) or {}
        pick = (entry.get("picks") or {}).get("review")
        if pick:
            marks.append(f"pick {pick}")
        if provider == "openrouter":
            paid = budget.paid_model(lane)
            if paid:
                remaining, _err = budget.openrouter_balance(
                    settings, refresh=False)
                marks.append(f"paid-first {paid}"
                             + (f" (${remaining:.2f} left)"
                                if remaining is not None
                                else " (balance unreadable)"))
        tail = f"  ({'; '.join(marks)})" if marks else ""
        lines.append(f"{provider:<11} {counts['requests']:>9} {cap_s:>9}  "
                     f"{source or '-'}{tail}")
    if not doc:
        lines.append("  (no inventory yet - `agentflow free inventory --refresh`)")

    kinds = usage.daily_counts_by_kind(state_dir, now)
    if kinds:
        lines += ["", f"{'kind':<11} {'calls':>5} {'ok':>5} {'tokens':>10}"]
        for kind in sorted(kinds):
            k = kinds[kind]
            lines.append(f"{kind:<11} {k['requests']:>5} {k['ok']:>5} "
                         f"{k['tokens_in'] + k['tokens_out']:>10}")
    return "\n".join(lines)
