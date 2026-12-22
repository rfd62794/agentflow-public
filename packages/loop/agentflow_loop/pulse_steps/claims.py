"""Queue status-log claim helpers for the pulse (In progress / Approved stamps)."""

from __future__ import annotations

import re
from datetime import datetime


_CLAIM_RE = re.compile(r"^-?\s*(?P<when>\d{4}-\d{2}-\d{2} \d{2}:\d{2})\s*·.*?→\s*In progress\b"
                       r"(?:.*?\bdispatched \S+ on (?P<install>[^\s;]+))?")


def _foreign_claim(queue_log, run: dict | None, install: str) -> bool:
    """True when the directive's current In progress claim is not this install's run.

    The claim is the newest "→ In progress" status-log entry. It is foreign when it
    says "dispatched <agent> on <other install>", or when it is newer than this
    install's own run record (a hand or self claim made after our run ended) - either
    way our records describe an older, finished attempt. With no run record of ours
    only the first test applies. No claim entry at all, or an unreadable one, is not
    foreign: the tick keeps judging as before."""
    for entry in reversed(tuple(queue_log)):
        m = _CLAIM_RE.match(str(entry).strip())
        if not m:
            continue
        other = m.group("install")
        if other and install and other != install:
            return True
        if run is None:
            return False
        try:
            claimed = datetime.strptime(m.group("when"), "%Y-%m-%d %H:%M")
            started = datetime.fromisoformat(str(run.get("started"))).replace(
                tzinfo=None, second=0, microsecond=0)
        except (TypeError, ValueError):
            return False
        return claimed > started
    return False


def _own_stale_claim(queue_log, install: str, now: datetime,
                     min_age_s: int) -> str | None:
    """The newest '-> In progress' entry's stamp when it is THIS install's
    own dispatch claim and at least `min_age_s` old; None otherwise.

    The lost-spawn sweep's no-run-record half (Lost_Spawn_Sweep): a peer
    install's synced claim names the peer (its records live there), a hand
    or interactive claim never reads 'dispatched <agent> on <install>', and
    a claim still inside the window may legitimately be mid-setup. An
    unconfigured install proves nothing either - the row is left alone."""
    for entry in reversed(tuple(queue_log or ())):
        m = _CLAIM_RE.match(str(entry).strip())
        if not m:
            continue
        if not install or m.group("install") != install:
            return None
        try:
            stamp = datetime.strptime(m.group("when"), "%Y-%m-%d %H:%M")
        except ValueError:
            return None
        if (now.replace(tzinfo=None) - stamp).total_seconds() >= min_age_s:
            return m.group("when")
        return None
    return None


_APPROVED_RE = re.compile(r"^-?\s*(?P<when>\d{4}-\d{2}-\d{2} \d{2}:\d{2})\s*·.*?→\s*Approved\b")


def _last_approved_at(queue_log) -> datetime | None:
    """The newest "→ Approved" status-log timestamp, or None with no such entry.

    A re-approval (Robert's, or the tick's own marked auto-retry) is the fresh
    start a dead run record must postdate before it can Block this Approved row:
    a record older than the row's latest Approved stamp describes an earlier,
    already-judged attempt from before this approval - the mirror of
    _foreign_claim's "newer claim" test, but keyed on Approved instead of
    In progress since an Approved row has no In progress claim of its own yet."""
    for entry in reversed(tuple(queue_log)):
        m = _APPROVED_RE.match(str(entry).strip())
        if m:
            try:
                return datetime.strptime(m.group("when"), "%Y-%m-%d %H:%M")
            except ValueError:
                return None
    return None


def _stale_before_approval(run: dict | None, approved_at: datetime | None) -> bool:
    """True when `run` started at or before `approved_at` - too old to be
    evidence about the directive's current Approved life. None `approved_at`
    (no Approved entry found) or an unreadable `started` fails open, exactly
    like _foreign_claim's own unreadable-date case."""
    if run is None or approved_at is None:
        return False
    try:
        started = datetime.fromisoformat(str(run.get("started"))).replace(
            tzinfo=None, second=0, microsecond=0)
    except (TypeError, ValueError):
        return False
    return started <= approved_at
