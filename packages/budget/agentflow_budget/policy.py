"""The pause rule: should an unattended run start right now?"""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .weights import DEFAULT_WEIGHTS

DEFAULT_FREE_MODELS = ("swe-2-*",)


def free_patterns(budget: dict) -> tuple[str, ...]:
    """The model slugs/patterns a Devin quota pause must not hold -
    ``[budget] devin_free_models`` (fnmatch patterns or exact slugs). Key
    absent: the default. An explicit empty list means no free models, which
    restores the model-blind pause."""
    value = (budget or {}).get("devin_free_models")
    if value is None:
        return DEFAULT_FREE_MODELS
    try:
        return tuple(str(p) for p in value)
    except TypeError:
        return DEFAULT_FREE_MODELS


def is_free_model(slug: str, patterns) -> bool:
    """True when ``slug`` matches a free pattern - case-insensitive, so
    ``SWE-2-Max`` counts. An empty slug is never free: it is the account
    default, which is paid."""
    if not slug:
        return False
    slug = slug.lower()
    return any(fnmatch.fnmatch(slug, str(p).lower()) for p in patterns)


@dataclass(frozen=True)
class Verdict:
    ok: bool
    reason: str
    back_at: datetime | None
    source: str = ""         # the winning Limit's source, when the reason came from one
    gate: str = ""           # which gate produced the verdict ("quota", "credits",
                           # "ceiling", "limit"), "" when nothing fired
    families_paused: dict[str, datetime | None] = field(default_factory=dict)


def _limit_family(lim) -> str | None:
    """The model family a Limit is scoped to: its kind when that is a family
    ("You've hit your Opus limit"), else its session tag when the kind is
    weekly. Session, untagged and other kinds stay lane-global."""
    if lim.kind in DEFAULT_WEIGHTS:
        return lim.kind
    if lim.kind == "weekly":
        return lim.family
    return None


def claude(blocks, limits, capacity, now, reserve=0.7, weekly=None,
           weekly_reserve=0.8, five_hour=None) -> Verdict:
    """In order:
    1. a Limit whose reset_at is after now (any kind)   -> not ok, "<kind> limit hit"
    2. a Limit with reset_at None seen in the last 5 h -> not ok, reset unknown
       (rules 1-2 scope to families_paused instead of pausing the lane when
       the Limit names a family - kind in DEFAULT_WEIGHTS, or a weekly Limit
       carrying the session's family tag)
    3. weekly window at/over weekly_reserve, but only on a fresh official pct;
       an estimate never pauses and rides the ok reason as advisory
       (`weekly` = {"pct": 0..1 fraction, "resets_at": dt|None,
       "official": bool}) -> not ok until resets_at (spec L6)
    4. 5-hour window at/over reserve. A fresh official pct decides
       (`five_hour` = same shape as `weekly`) -> not ok until its resets_at;
       the units/capacity estimate then only rides the reason as advisory
       (capacity samples go stale, e.g. across a plan change). Without a fresh
       official pct: capacity known, current block (now inside it)
       units/capacity >= reserve -> not ok until the block's end
    5. otherwise ok."""
    fams: dict[str, datetime | None] = {}
    unknown_fams: set[str] = set()
    for l in limits:
        fam = _limit_family(l)
        if fam is None:
            continue
        if l.reset_at is not None and l.reset_at > now:
            if fams.get(fam) is None or l.reset_at > fams[fam]:
                fams[fam] = l.reset_at
        elif l.reset_at is None and l.ts >= now - timedelta(hours=5):
            unknown_fams.add(fam)
    for fam in unknown_fams:
        fams[fam] = None
    lane = [l for l in limits if _limit_family(l) is None]
    future = [l for l in lane if l.reset_at is not None and l.reset_at > now]
    if future:
        lim = max(future, key=lambda l: l.reset_at)
        return Verdict(False, f"{lim.kind} limit hit", lim.reset_at,
                       families_paused=fams)
    recent = [l for l in lane
              if l.reset_at is None and l.ts >= now - timedelta(hours=5)]
    if recent:
        lim = max(recent, key=lambda l: l.ts)
        return Verdict(False, f"{lim.kind} limit hit, reset unknown", None,
                       families_paused=fams)
    advisory = ""
    if weekly is not None:
        pct = weekly.get("pct")
        if pct is not None and pct >= weekly_reserve:
            if weekly.get("official"):
                return Verdict(False, f"weekly window {round(pct * 100)}% used",
                               weekly.get("resets_at"), families_paused=fams)
            advisory = f" · weekly ~{round(pct * 100)}% (est.) - advisory"
    five = five_hour or {}
    five_pct = five.get("pct")
    if five.get("official") and five_pct is not None:
        if five_pct >= reserve:
            return Verdict(False, f"5h window {round(five_pct * 100)}% used",
                           five.get("resets_at"), families_paused=fams)
        estimate = ""
        if capacity is not None and capacity > 0:
            current = next((b for b in blocks if b.start <= now < b.end), None)
            est = current.units / capacity if current else 0.0
            if est >= reserve:
                estimate = f" · window ~{round(est * 100)}% (est.) - advisory"
        return Verdict(True, f"5h window {round(five_pct * 100)}% used"
                             f"{estimate}{advisory}", None, families_paused=fams)
    if capacity is not None and capacity > 0:
        current = next((b for b in blocks if b.start <= now < b.end), None)
        pct = current.units / capacity if current else 0.0
        if current is not None and pct >= reserve:
            return Verdict(False, f"window ~{round(pct * 100)}% used", current.end,
                           families_paused=fams)
        return Verdict(True, f"window ~{round(pct * 100)}% used{advisory}", None,
                       families_paused=fams)
    return Verdict(True, f"no calibration yet{advisory}", None,
                   families_paused=fams)


def claude_model(status: dict, settings) -> str:
    """Which tier a dispatched Claude run takes (spec L7): "opus" while the
    7-day window is under [budget] opus_ceiling (default 0.6) and the opus
    family window - when one has ever been observed - is under weekly_reserve;
    otherwise "sonnet". Fable is never returned: unattended runs never use it.

    `status` is the budget picture; the ledgers carry pct as a percentage."""
    budget = getattr(settings, "budget", None) or {}
    ceiling = float(budget.get("opus_ceiling", 0.6))
    fam_reserve = float(budget.get("weekly_reserve", 0.8))
    row = next((a for a in (status or {}).get("agents", [])
                if a.get("agent") == "claude"), None) or {}
    ledgers = row.get("ledgers") or {}
    week = ledgers.get("seven_day") or {}
    if week.get("pct") is not None and week["pct"] >= ceiling * 100:
        return "sonnet"
    opus = (ledgers.get("families") or {}).get("opus") or {}
    if opus.get("pct") is not None and opus["pct"] >= fam_reserve * 100:
        return "sonnet"
    return "opus"


def _iso_dt(value) -> datetime | None:
    """An ISO timestamp off a devin-usage.jsonl line; None on any gap."""
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def devin(usage: dict, limits, ceilings: dict, now, spend: dict | None = None,
          reserve: float = 0.8, free_lane: bool = False,
          sources: dict | None = None) -> Verdict:
    """ceilings keys (each optional, None = no ceiling): max_runs_per_day,
    max_minutes_per_day, max_runs_per_week, max_minutes_per_week, plus the
    Spend_Ceiling additions max_credits_per_day and max_credits_per_week.

    `spend` is the newest devin-usage.jsonl line, passed only while it is
    fresh (the caller applies snapshots.FRESH_AFTER, the same 30-minute rule
    plan-usage.jsonl gets for Claude). Fresh spend data runs the new gates
    first (S1/S2): the daily or weekly quota at `reserve` pauses unattended
    work - never into billed extra usage - and the credit ceilings cap the
    ledger's meter. A quota reset timestamp from the line is the back_at when
    it parses and is still ahead. Stale or missing spend data simply skips
    those checks: the run/minute ceilings and the 24 h Limit scan below are
    the fallback, and the verdict names which gate fired (Verdict.gate).

    ``free_lane=True`` is the free-SWE-2 view of the same picture: the two
    quota-percent checks are skipped (the paid quota does not price free
    models) while the credit ceilings, run/minute ceilings and the Limit
    scan apply unchanged.

    `sources` maps a ceiling key to its provenance (spend.cfg fills
    {key: power-mode-name} for ceilings the overlay tightened) - a ceiling
    that fires with a power-mode source names the mode instead of reading
    like a provider-quota hit."""
    ceilings = ceilings or {}
    next_midnight = (now + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    days_to_monday = (7 - now.weekday()) % 7 or 7
    next_monday = (now + timedelta(days=days_to_monday)).replace(
        hour=0, minute=0, second=0, microsecond=0)

    def _reset_at(value, fallback):
        at = _iso_dt(value)
        return at if at is not None and at > now else fallback

    if spend is not None:
        if not free_lane:
            # Both windows are read before answering: the lane is back only when
            # the LAST exhausted window resets, so a spent week must not hide
            # behind a day that resets tonight.
            over: list[tuple[str, datetime]] = []
            daily = spend.get("daily_pct")
            if (isinstance(daily, (int, float)) and not spend.get("hide_daily_quota")
                    and daily >= reserve * 100):
                over.append((f"daily quota {daily:g}% used",
                             _reset_at(spend.get("daily_reset_at"), next_midnight)))
            weekly = spend.get("weekly_pct")
            if isinstance(weekly, (int, float)) and weekly >= reserve * 100:
                over.append((f"weekly quota {weekly:g}% used",
                             _reset_at(spend.get("weekly_reset_at"), next_monday)))
            if over:
                what = " and ".join(text for text, _ in over)
                return Verdict(False, f"{what} (devin_quota_reserve {reserve:.0%})",
                               max((at for _, at in over), key=datetime.timestamp),
                               gate="quota")
        for key, field, back_at in (
                ("max_credits_per_day", "credits_today", next_midnight),
                ("max_credits_per_week", "credits_week", next_monday)):
            cap, used = ceilings.get(key), spend.get(field)
            if cap is not None and isinstance(used, (int, float)) and used >= cap:
                return Verdict(False, f"{key} reached ({used:g}/{cap:g} credits)",
                               back_at, gate="credits")

    checks = [
        ("max_runs_per_day", usage.get("runs_today", 0), next_midnight),
        ("max_minutes_per_day", usage.get("minutes_today", 0), next_midnight),
        ("max_runs_per_week", usage.get("runs_week", 0), next_monday),
        ("max_minutes_per_week", usage.get("minutes_week", 0), next_monday),
    ]
    for key, value, back_at in checks:
        cap = ceilings.get(key)
        if cap is not None and value >= cap:
            mode = (sources or {}).get(key)
            reason = (f"{key} reached ({value:g}/{cap:g})" if mode is None else
                      f"power mode '{mode}' sets {key} to {cap:g} "
                      f"({value:g} used)")
            return Verdict(False, reason, back_at, gate="ceiling")
    recent = [l for l in limits
              if l.kind == "devin" and l.ts >= now - timedelta(hours=24)]
    if recent:
        lim = max(recent, key=lambda l: l.ts)
        reason = ("devin limit hit" if lim.reset_at is not None
                  else "devin limit hit, reset unknown")
        return Verdict(False, reason, lim.reset_at, source=lim.source,
                       gate="limit")
    return Verdict(True, "within ceilings", None)
