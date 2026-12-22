"""How many Claude subagents, of which tier, right now. Spec:
docs/superpowers/specs/2026-09-25-dynamic-agent-allowance.md, phase 1.

compute() reads the budget picture agentflow_loop.spend.current(settings) already
builds (agentflow_budget.report.build()'s "claude" row) and the live lease counts
from agentflow_budget.leases, and returns how many more sonnet/haiku subagents the
caller may open right now, and why."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

DEFAULTS = {
    "max_total": 6,
    "max_depth": 2,
    "sonnet_max": 3,
    "haiku_max": 4,
    "throttle_at": 0.80,
    "stop_at": 0.95,
    "spend_before_reset": False,
}

RESET_SOON_MINUTES = 30

# Unreadable budget never blocks - same rule as the rest of the budget layer
# (agentflow_budget.report.build's own except-Exception fallbacks). Conservative,
# not zero: a controller with no calibration yet still gets two of each tier.
FALLBACK = {"sonnet": 2, "haiku": 2, "max_depth": 1}


@dataclass(frozen=True)
class Allowance:
    sonnet: int
    haiku: int
    max_depth: int
    reason: str

    def to_dict(self) -> dict:
        return {"sonnet": self.sonnet, "haiku": self.haiku,
                "max_depth": self.max_depth, "reason": self.reason}


def _cfg(settings) -> dict:
    raw = getattr(settings, "allowance", None) or {}
    out = dict(DEFAULTS)
    for key in DEFAULTS:
        if key in raw:
            out[key] = raw[key]
    return out


def _fraction(window: dict, now: datetime, throttle_at: float,
             spend_before_reset: bool) -> float | None:
    """0..1 used fraction for one ledger window (report.py's "five_hour"/"seven_day"
    dict), floored at throttle_at when its reset is under RESET_SOON_MINUTES away -
    unless spend_before_reset is set (Robert's decision #2, default False: never
    spend past throttle_at just before a reset)."""
    pct = window.get("pct")
    if pct is None:
        return None
    frac = pct / 100.0
    if spend_before_reset:
        return frac
    resets_at = window.get("resets_at")
    if not resets_at:
        return frac
    try:
        reset_dt = datetime.fromisoformat(resets_at)
    except (TypeError, ValueError):
        return frac
    if reset_dt.tzinfo is None:
        reset_dt = reset_dt.astimezone()
    now_aware = now if now.tzinfo is not None else now.astimezone()
    if reset_dt - now_aware < timedelta(minutes=RESET_SOON_MINUTES):
        frac = max(frac, throttle_at)
    return frac


def compute(status: dict, running: dict, free_gb: float, settings) -> Allowance:
    """`status`: the budget picture (agentflow_loop.spend.current()'s return).
    `running`: {"sonnet": n, "haiku": n} live lease counts, every depth (from
    leases.counts(leases.read(...)["leases"])). `free_gb`: agentflow_loop.
    resources.free_ram_gb() - carried into `reason` only; phase 1/2 never lets
    free RAM shrink the allowance below the budget curve (that is a phase-3
    doctor/status-bar concern per the spec)."""
    cfg = _cfg(settings)
    running = running or {}
    claude = next((a for a in (status or {}).get("agents", [])
                   if a.get("agent") == "claude"), None)
    ledgers = (claude or {}).get("ledgers") or {}
    five = ledgers.get("five_hour") or {}
    seven = ledgers.get("seven_day") or {}
    now = datetime.now().astimezone()
    throttle_at = float(cfg["throttle_at"])
    stop_at = float(cfg["stop_at"])
    spend_before_reset = bool(cfg["spend_before_reset"])
    f5 = _fraction(five, now, throttle_at, spend_before_reset)
    f7 = _fraction(seven, now, throttle_at, spend_before_reset)
    fracs = [f for f in (f5, f7) if f is not None]
    if not fracs:
        return Allowance(FALLBACK["sonnet"], FALLBACK["haiku"], FALLBACK["max_depth"],
                         "budget unreadable - static fallback")
    frac = max(fracs)                      # the tighter window wins (spec 3.1)
    if frac <= throttle_at:
        scale = 1.0
    elif frac >= stop_at:
        scale = 0.0
    else:
        scale = 1.0 - (frac - throttle_at) / (stop_at - throttle_at)
    sonnet_max, haiku_max = int(cfg["sonnet_max"]), int(cfg["haiku_max"])
    max_total, max_depth = int(cfg["max_total"]), int(cfg["max_depth"])
    sonnet_avail = round(sonnet_max * scale)
    haiku_avail = max(1, round(haiku_max * scale))   # verification lane never fully closes
    if sonnet_avail + haiku_avail > max_total:
        sonnet_avail = max(0, max_total - haiku_avail)
    running_sonnet, running_haiku = int(running.get("sonnet", 0)), int(running.get("haiku", 0))
    total_left = max(0, max_total - running_sonnet - running_haiku)
    sonnet_left = max(0, min(sonnet_avail - running_sonnet, total_left))
    haiku_left = max(0, min(haiku_avail - running_haiku, total_left - sonnet_left))
    win5 = f"5h {five['pct']:.0f}%" if five.get("pct") is not None else "5h no calibration"
    win7 = f"7d {seven['pct']:.0f}%" if seven.get("pct") is not None else "7d no calibration"
    reason = f"{win5}, {win7}, {round(free_gb, 1)} GB free"
    resets = five.get("resets_at") if f5 == frac else seven.get("resets_at")
    if resets:
        reason += f" (resets {resets})"
    return Allowance(sonnet_left, haiku_left, max_depth, reason)
