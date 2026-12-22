"""The free lane's row in the spend picture (split out of spend.py at the
600-line architecture ratchet).

agentflow_free's usage.jsonl under state_dir is a different store than Tobor's
openclaw_db pools - it renders as its own row so an "openrouter" number never reads
as Tobor's. agentflow_budget stays dependency-free; spend.refresh does the merge.
"""

from __future__ import annotations


def _free_lane_row(settings) -> dict | None:
    """The "free lane" agent row for `settings`, or None when no free providers."""
    free_cfg = getattr(settings, "free", None) or {}
    if not free_cfg.get("providers"):
        return None
    from agentflow_free import usage as free_usage
    limits, parts = free_cfg.get("limits") or {}, []
    for provider in free_cfg["providers"]:
        counts = free_usage.daily_counts(settings.state_dir, provider)
        if f"{provider}_tokens_per_day" in limits:
            used = counts["tokens_in"] + counts["tokens_out"]
            parts.append(f"{provider} {used}/{limits[f'{provider}_tokens_per_day']} tokens")
        elif f"{provider}_requests_per_day" in limits:
            parts.append(f"{provider} {counts['requests']}/{limits[f'{provider}_requests_per_day']} requests")
        else:
            parts.append(f"{provider} {counts['requests']} requests (uncapped)")
    return {"agent": "free lane", "ok": True,
            "reason": ", ".join(parts) + " today", "back_at": None}
