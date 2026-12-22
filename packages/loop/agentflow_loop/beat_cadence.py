"""The adaptive overseer beat wait (Adaptive_Overseer_Beat_Cadence_Directive).

`power.beat_minutes` gives the base beat (5m normal, 3m under `max`); this
module is the pure half of "wait longer while nothing moves". `next_wait`
maps the beat's outcome and the trailing quiet streak to the next wait inside
three bounds - never shorter than the base, never under the digest-cost floor
(a beat whose digest alone costs 4 minutes must not re-fire at 2), never over
the 10-minute cap the controller's idle ceiling and the 15-minute heartbeat
rule leave room for. `ledger_state` derives that streak plus the last digest
runtime and last report time from the existing beat-ledger lines - `beat-next`
is the only writer of the `cadence` object they carry.

No I/O, no clock reads, no imports from the CLI layer: every input is an
argument, so the same call always answers the same `Wait`.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime

#: The three rungs the new quiet streak picks; a rung never undercuts the base.
TIER_BASE, TIER_QUIET, TIER_DEEP = "base", "quiet", "deep"
_QUIET_MIN, _DEEP_MIN = 8.0, 10.0

CAP_MIN = 10.0            # controller_beat.IDLE_MINUTES: the beat ceiling
HARD_FLOOR_MIN = 2.0      # power.BEAT_MINUTES_FLOOR: never shorter than this
REPORT_EVERY_MIN = 15.0   # the heartbeat rule: report at least this often
DIGEST_FACTOR = 1.5       # the wait must outlast last digest's runtime by this


@dataclass(frozen=True)
class Wait:
    """`beat-next`'s answer: the wait, the tier that won, the one-line reason,
    the report-at-least-every-15m flag (independent of `minutes`), and the new
    streak the caller records back into the ledger."""
    minutes: float
    tier: str = TIER_BASE
    reason: str = ""
    report_due: bool = False
    streak: int = 0


_HUGE = 1e9   # no real duration/streak is larger; keeps every product finite


def _finite(value, default=None):
    """`value` as a finite float, else `default`: None, strings that do not
    parse, nan and +-inf all collapse to the safe default - never an error."""
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return num if math.isfinite(num) else default


def _tier(streak: int, base_min: float) -> tuple[str, float]:
    """(tier name, minutes) for the NEW streak: 0-1 the base, 2-3 the quiet
    rung (8m), 4+ the deep rung (10m) - never shorter than the base, so a base
    above a rung is kept."""
    if streak >= 4:
        return TIER_DEEP, max(base_min, _DEEP_MIN)
    if streak >= 2:
        return TIER_QUIET, max(base_min, _QUIET_MIN)
    return TIER_BASE, base_min


def next_wait(base_min, quiet_streak, outcome, last_digest_s,
              minutes_since_report, *, cap_min=CAP_MIN,
              hard_floor_min=HARD_FLOOR_MIN, report_every_min=REPORT_EVERY_MIN,
              digest_factor=DIGEST_FACTOR) -> Wait:
    """The next beat's wait, deterministically.

    `outcome` `quiet` extends the streak; `active`, `unknown` and every
    unrecognised value reset it - a signal that could not be read is activity,
    never quiet. The result is `min(cap_min, max(floor, tier_minutes))`: the
    floor is `max(hard_floor_min, digest_factor * last_digest_s / 60)` rounded
    up to the half minute (None or non-positive digest seconds leave only the
    hard floor), and the cap wins even over the floor - the reason names the
    bound that bound. `report_due` flags `minutes_since_report` past
    `report_every_min` (None is due) and never changes `minutes`.
    """
    quiet = outcome == "quiet"
    prior = min(max(0.0, _finite(quiet_streak, 0.0)), _HUGE)
    streak = int(prior) + 1 if quiet else 0
    base = min(max(0.0, _finite(base_min, 5.0)), _HUGE)
    tier, tier_minutes = _tier(streak, base)

    digest_s = min(_finite(last_digest_s, 0.0), _HUGE)
    floor_min = float(hard_floor_min)
    if digest_s > 0:
        floor_min = max(floor_min, digest_factor * digest_s / 60.0)
    floor_min = math.ceil(floor_min * 2) / 2

    head = "base" if tier == TIER_BASE else f"quiet x{streak}"
    floor_note = f"floor {floor_min:g}m" + (
        f" (digest {digest_s:g}s x{digest_factor:g})" if digest_s > 0 else "")
    floor_bound = floor_min > tier_minutes
    if max(floor_min, tier_minutes) > cap_min:
        minutes = float(cap_min)
        inner = floor_note if floor_bound else f"{tier_minutes:g}m"
        reason = f"{head} {inner} -> cap {cap_min:g}m"
    elif floor_bound:
        minutes = floor_min
        reason = f"{head} {floor_note}"
    else:
        minutes = tier_minutes
        reason = (f"{head} {tier_minutes:g}m" if tier == TIER_BASE
                  else f"{head} -> {tier_minutes:g}m")

    since_report = _finite(minutes_since_report)
    report_due = since_report is None or since_report >= report_every_min
    return Wait(minutes=minutes, tier=tier, reason=reason,
                report_due=report_due, streak=streak)


def _record_ts(rec) -> datetime | None:
    """A ledger record's `ts`; naive reads as local like summary._ts, and a
    stamp that cannot parse belongs to no timeline at all."""
    try:
        ts = datetime.fromisoformat(str(rec.get("ts") or ""))
    except (TypeError, ValueError):
        return None
    return ts if ts.tzinfo else ts.astimezone()


def ledger_state(records) -> dict:
    """`{streak, digest_s, reported_at}` from the newest cadence lines.

    Every record carrying a `cadence` dict updates streak/digest_s (newest
    wins); the newest one with `reported` true supplies `reported_at` (a
    parsed datetime or None). Old lines carry no cadence and read as "no
    cadence data" - a missing, unparseable or corrupt ledger yields streak 0
    and no report stamp, which is report_due True: fail toward the base wait
    and toward reporting, never toward a long quiet wait.
    """
    streak, digest_s, reported_at = 0, None, None
    for rec in records or []:
        cad = rec.get("cadence") if isinstance(rec, dict) else None
        if not isinstance(cad, dict):
            continue
        streak = int(min(max(0.0, _finite(cad.get("streak"), 0.0)), _HUGE))
        d = _finite(cad.get("digest_s"), 0.0)
        digest_s = d if d > 0 else None
        if cad.get("reported"):
            ts = _record_ts(rec)
            if ts is not None:
                reported_at = ts
    return {"streak": streak, "digest_s": digest_s, "reported_at": reported_at}


def minutes_since(ts, now) -> float | None:
    """Minutes between a parsed stamp and `now`; None when either is missing -
    the report-due caller reads None as 'due'."""
    if ts is None or now is None:
        return None
    return max(0.0, (now - ts).total_seconds() / 60.0)
