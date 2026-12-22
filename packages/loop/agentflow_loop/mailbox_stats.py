"""What /health and doctor say about a hub's traffic (Mailbox_Lag_And_Health).

Three pure counters over the store's messages and a fixed `now`, plus the
one-line row doctor renders per hub:

- `ids_per_min`: mail minted inside the trailing window, per minute. Mint time
  comes off the mid's ULID, so a re-admission burst counts when it lands, not
  when the mail was first written (the 01:36-01:40 burst of 2026-10-10).
- `admitted_old`: stored messages whose `at` trails their mid's mint time by
  more than `hours` - that gap is the re-admission signature (939 on Oct 10).
- `backlog_by_actor`: stored messages per `to` inside the last `hours` by `at`.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from directive_queue_mcp.ids import ULID_RE, id_time


def _aware(now: datetime) -> datetime:
    return now if now.tzinfo else now.replace(tzinfo=timezone.utc)


def _at_time(m: dict) -> datetime | None:
    """A message's `at` as an aware datetime; None when missing or unparseable."""
    try:
        t = datetime.fromisoformat(str(m.get("at") or ""))
    except ValueError:
        return None
    return _aware(t)


def _mid_time(m: dict) -> datetime | None:
    """Mint time off the mid's ULID prefix (<ULID>-<install>); None for a
    message carrying no parseable mid."""
    mid = str(m.get("mid") or "")[:26]
    return id_time(mid) if ULID_RE.match(mid) else None


def ids_per_min(msgs, now: datetime, window_min: int = 10) -> float:
    """Messages minted inside the trailing `window_min`, divided by it. A
    no-mid message cannot be timed directly: ids are sequential, so it counts
    when its `id` falls inside the id span the in-window messages mark."""
    if window_min <= 0:
        return 0.0
    cutoff = _aware(now) - timedelta(minutes=window_min)
    inside = [m.get("id") for m in msgs
              if (t := _mid_time(m)) is not None and t >= cutoff]
    n = len(inside)
    if inside:
        lo, hi = min(inside), max(inside)
        n += sum(1 for m in msgs if _mid_time(m) is None
                 and isinstance(m.get("id"), int) and lo <= m["id"] <= hi)
    return n / window_min


def looks_admitted_old(m: dict, now: datetime, hours: int = 6) -> bool:
    """The re-admission signature on one record: `at` trails the mid's mint
    time by more than `hours`. A mid-less record's mid is minted at admit, so
    `now` stands in for it; `now` also caps a mid dated in the future."""
    a = _at_time(m)
    if a is None:
        return False
    now = _aware(now)
    t = _mid_time(m) or now
    return min(t, now) - a > timedelta(hours=hours)


def admitted_old(msgs, now: datetime, hours: int = 6) -> int:
    """How many stored messages were admitted long after they were written -
    the re-admission burst signature (939 on the laptop hub, 2026-10-10)."""
    return sum(1 for m in msgs if looks_admitted_old(m, now, hours))


def backlog_by_actor(msgs, now: datetime, hours: int = 24) -> dict[str, int]:
    """Stored messages per `to` in the last `hours` by `at`; broadcasts count
    under `all` itself. A record with no parseable `at` cannot be proven
    outside the window and counts too."""
    cutoff = _aware(now) - timedelta(hours=hours)
    out: dict[str, int] = {}
    for m in msgs:
        a = _at_time(m)
        if a is not None and a < cutoff:
            continue
        to = str(m.get("to") or "") or "unknown"
        out[to] = out.get(to, 0) + 1
    return out


def stats_line(payload: dict) -> str | None:
    """doctor's per-hub stats detail from a /health payload:
    "<rate>/min, <n> old admitted, backlog <actor>=<n>, ...". None when the
    payload predates these fields - an older hub prints nothing extra."""
    try:
        rate = float(payload["ids_per_min"])
        old = int(payload["admitted_old"])
        backlog = payload["backlog_by_actor"]
    except (KeyError, TypeError, ValueError):
        return None
    if not isinstance(backlog, dict):
        return None
    tail = ", ".join(f"{actor}={n}" for actor, n in sorted(backlog.items()))
    return (f"{rate:g}/min, {old} old admitted"
            + (f", backlog {tail}" if tail else ""))
