"""Ownership leases expire - the pure half of the ownership sweep.

(Ownership_Lease_Expiry_Directive; Robert 2026-10-09: "Cloud is not live,
they can be re-assigned, and we need to prevent ownership for extended
periods.") No directive may sit owned by an actor for an extended period
without proof of life. This module is the judgment over facts the caller
already gathered - no I/O, no clock reads, no git, no network: every input
is passed in.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

#: Verdict kinds. The hyphenated spellings are the ones the sweep's log
#: lines and result dicts carry verbatim.
OK = "ok"
STALE_IN_PROGRESS = "stale-in-progress"
OWNER_OFFLINE = "owner-offline"

#: The statuses an owner can hold. Done/Draft/Review/Canceled are never an
#: owner's problem: Review is Robert's queue, the terminal states own nothing.
OWNED_STATUSES = ("Queued", "Approved", "In progress", "Blocked")

DEFAULT_STALE_HOURS = 6.0
DEFAULT_OFFLINE_DAYS = 3.0
DEFAULT_OFFLINE_ACTORS = frozenset({"claude-cloud"})


@dataclass(frozen=True)
class OwnershipSettings:
    """The sweep's windows: an In progress row with no live run and no proof
    of life for `stale_in_progress_hours` is stale; an assignee in
    `offline_actors` (gone for good) or whose last presence hello is older
    than `owner_offline_days` is offline. `reassign_to` overrides the
    reassign target when set."""
    stale_in_progress_hours: float = DEFAULT_STALE_HOURS
    owner_offline_days: float = DEFAULT_OFFLINE_DAYS
    offline_actors: frozenset = DEFAULT_OFFLINE_ACTORS
    reassign_to: str | None = None


@dataclass(frozen=True)
class Verdict:
    """One row's ownership verdict: `kind` is OK/STALE_IN_PROGRESS/
    OWNER_OFFLINE; `reason` is the human-readable evidence for the log."""
    kind: str = OK
    reason: str = ""


def _number(value, default: float) -> float:
    """A positive numeric config value, else the default - a bool, a string
    or a non-positive window all fall back, never raise."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return default
    return float(value)


def from_queue_config(queue: dict) -> OwnershipSettings:
    """`[queue]` ownership_* keys -> OwnershipSettings. A missing or
    non-numeric value falls back to the default; never raises. An explicit
    `ownership_offline_actors` list replaces the built-in set entirely -
    an install declaring its own gone actors owns the whole list."""
    queue = queue if isinstance(queue, dict) else {}
    raw_actors = queue.get("ownership_offline_actors")
    if isinstance(raw_actors, (list, tuple)):
        actors = frozenset(str(a) for a in raw_actors if a)
    else:
        actors = DEFAULT_OFFLINE_ACTORS
    reassign = queue.get("ownership_reassign_to")
    return OwnershipSettings(
        stale_in_progress_hours=_number(
            queue.get("ownership_stale_in_progress_hours"), DEFAULT_STALE_HOURS),
        owner_offline_days=_number(
            queue.get("ownership_owner_offline_days"), DEFAULT_OFFLINE_DAYS),
        offline_actors=actors,
        reassign_to=str(reassign) if reassign else None)


def judge(row: dict, now: datetime, settings: OwnershipSettings) -> Verdict:
    """One row's verdict, first matching rule wins.

    `row` is a plain dict: `status`, `assigned_to`, `run_alive` (the caller's
    record_alive result), `last_run_at` (the last run record's start),
    `last_log_at` (the last status-log entry's time), `last_seen` (the
    assignee's last presence hello; None when never seen).

    1. In progress + no live run + the newest of last_run_at/last_log_at
       older than the stale window (or neither on record) -> STALE.
    2. An owned status + an assignee gone for good or unseen past the
       offline window -> OWNER_OFFLINE. A None last_seen counts as offline
       ONLY for an actor in offline_actors: an actor that is simply not
       tracked by presence is not offline.
    3. Otherwise OK.
    """
    status = str(row.get("status") or "")
    if status == "In progress" and not row.get("run_alive"):
        proofs = [t for t in (row.get("last_run_at"), row.get("last_log_at"))
                  if isinstance(t, datetime)]
        newest = max(proofs) if proofs else None
        if newest is None or (now - newest) > timedelta(
                hours=settings.stale_in_progress_hours):
            if newest is None:
                reason = "no live run and no proof of life on record"
            else:
                hours = (now - newest).total_seconds() / 3600.0
                reason = f"no live run; {hours:.1f}h since proof of life"
            return Verdict(STALE_IN_PROGRESS, reason)
    if status in OWNED_STATUSES:
        actor = str(row.get("assigned_to") or "")
        if actor:
            if actor in settings.offline_actors:
                return Verdict(OWNER_OFFLINE,
                               f"{actor} is gone for good (offline_actors)")
            last_seen = row.get("last_seen")
            if isinstance(last_seen, datetime) and (now - last_seen) > timedelta(
                    days=settings.owner_offline_days):
                days = (now - last_seen).total_seconds() / 86400.0
                return Verdict(OWNER_OFFLINE, f"{actor} last seen {days:.1f}d ago")
    return Verdict(OK)


def plan_reassign(row: dict, settings: OwnershipSettings, *,
                  default_assignee: str | None = None) -> str | None:
    """The new assignee for an OWNER_OFFLINE row: `settings.reassign_to`,
    else `default_assignee`, else "robert". Always "robert" when the dead
    actor's name starts with `claude-cloud` (the gone install's rows go to
    the human, never to another lane) or when no default exists. Never
    returns the dead actor itself - None when every candidate IS the dead
    actor and no safe target remains."""
    dead = str(row.get("assigned_to") or "")
    if dead.startswith("claude-cloud"):
        return "robert"
    for cand in (settings.reassign_to, default_assignee, "robert"):
        if cand and cand != dead:
            return cand
    return None
