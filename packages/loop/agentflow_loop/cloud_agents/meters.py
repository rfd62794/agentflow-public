"""The cloud lane's meters: cached reads only, never the network.

Devin's quota picture comes from <state_dir>/devin-usage.jsonl, the snapshot
line the tick's devin_meter.snapshot already writes (devin_track._SNAPSHOT_KEYS).
Claude's windows come from the same budget picture spend.current() serves the
budget gates. Missing data is available=False, never 0 - a cloud session
spends plan quota or dollars, so the lane fails CLOSED on an unreadable meter
(the deliberate opposite of admission._budget_hold's fail-open).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from agentflow_budget import snapshots
from agentflow_loop import spend


@dataclass(frozen=True)
class Reading:
    available: bool
    values: dict
    why: str


def devin_reading(settings, now: datetime, *,
                  latest=snapshots.latest) -> Reading:
    """The newest devin-usage.jsonl entry, fresh under snapshots.FRESH_AFTER,
    with both quota pcts present. `latest` is a seam: tests inject a reader."""
    path = Path(settings.state_dir) / "devin-usage.jsonl"
    try:
        entry, age = latest(path, now)
    except Exception as exc:                                    # noqa: BLE001
        return Reading(False, {}, f"devin-usage.jsonl unreadable ({exc})")
    if entry is None:
        return Reading(False, {}, "devin-usage.jsonl missing")
    if age is None or age >= snapshots.FRESH_AFTER:
        return Reading(False, {}, "devin-usage.jsonl stale")
    daily, weekly = entry.get("daily_pct"), entry.get("weekly_pct")
    if daily is None or weekly is None:
        return Reading(False, {}, "daily_pct or weekly_pct is None")
    return Reading(True, {"daily_pct": daily, "weekly_pct": weekly,
                          "overage_usd": entry.get("overage_usd")}, "")


def claude_reading(settings, now: datetime, *,
                   current=spend.current) -> Reading:
    """The claude row's five_hour/seven_day window pcts from the budget
    picture. Available needs at least one calibrated window. `current` is a
    seam: tests inject a picture or a raising stub."""
    try:
        picture = current(settings, now)
    except Exception as exc:                                    # noqa: BLE001
        return Reading(False, {}, f"budget picture unreadable ({exc})")
    row = next((a for a in (picture or {}).get("agents", [])
                if a.get("agent") == "claude"), None)
    if row is None:
        return Reading(False, {}, "no claude row in the budget picture")
    ledgers = row.get("ledgers") or {}
    five = (ledgers.get("five_hour") or {}).get("pct")
    seven = (ledgers.get("seven_day") or {}).get("pct")
    if five is None and seven is None:
        return Reading(False, {}, "claude windows uncalibrated")
    return Reading(True, {"five_hour_pct": five, "seven_day_pct": seven}, "")
