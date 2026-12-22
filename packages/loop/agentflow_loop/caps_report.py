"""caps_report.py - every cap, band and power mode in force, with what it held.

Spec: docs/directives/Caps_Evidence_Report_Directive.md (2026-10-10). On
2026-10-10 one session hit six caps - Review pile, per-repo in-progress, RAM
headroom, Devin's daily cap, power `paused`, the eval budget - and not one of
them could say how often it had held in the last month, what it held, or what
the held item did next. This reports exactly that, so a cap's value becomes a
conclusion from its own hold history instead of a number someone typed. It
changes nothing: report only, no model calls.

This module is the pure core: the row types plus `holds`/`assess`, which run
over injected rows only. `inventory` lives in caps_inventory.py (the 600-line
ratchet) and the live readers/tables in caps_report_live.py; both are lazily
re-exported here so the spec's API surface - inventory, holds, assess, text -
keeps `caps_report.<name>` as its address.

The kind matters (Renovate's prHourlyLimit vs prConcurrentLimit lesson): a
too-tight RATE cap usually means the real limit is downstream (review time) and
raising it moves the pile; a too-tight CONCURRENCY cap can simply be raised.
"""

from __future__ import annotations

import re
import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta

LABELS = ("never-held", "holds-and-protects", "holds-without-cause", "too-tight")


# ---- the data types ---------------------------------------------------------


@dataclass(frozen=True)
class Cap:
    """One thing the queue can hold or refuse a start on."""
    name: str
    value: object                 # the number/rule as it stands today
    source: str                   # default | toml | power-overlay | learned/adjuster
    scope: str                    # install | repo | agent | directive
    kind: str                     # rate | concurrency | gate | mode | band
    path: str                     # the config path that sets it
    markers: tuple = ()           # regexes matching this cap's held strings
    guards: str = ""              # the resource-fact key this cap protects

    def matches(self, text: str) -> bool:
        return any(re.search(m, str(text)) for m in self.markers)


@dataclass(frozen=True)
class Hold:
    """One recorded refusal: when, what it held, how long until it released,
    and what the held item did next."""
    item: str                     # "Repo/Directive.md"
    at: datetime
    reason: str
    released_at: datetime | None
    wait_minutes: float | None    # release - at; None while still waiting
    next_: str                    # "dispatched" | "waiting"
    outcome: str                  # success | death | running | requeued | waiting


@dataclass(frozen=True)
class Verdict:
    """Numbers plus one of the four labels - the cap's row in the report."""
    cap: str
    label: str                    # one of LABELS
    holds: int
    median_wait_minutes: float | None
    success: int
    death: int
    nothing: int                  # waiting + running + requeued: no terminal outcome
    pct_success: float
    pct_death: float
    pct_nothing: float
    fact: str                     # the resource fact the cap guards, as measured


# ---- hold reconstruction ------------------------------------------------------


def cap_for_reason(caps: list[Cap], reason: str) -> str | None:
    """The cap whose markers match this held/refuse reason, else None."""
    for cap in caps:
        if cap.matches(reason):
            return cap.name
    return None


def _reasons(text: str) -> list[str]:
    """One note's component reasons: `approved; held for: a; b`, `held for: a`,
    `held for budget: x` and `held: x` all decompose; anything else is the
    whole string."""
    text = str(text or "").strip()
    if not text:
        return []
    for marker in ("held for:", "held:"):
        if marker in text:
            text = text.split(marker, 1)[1]
            break
    return [part.strip() for part in text.split(";") if part.strip()]


def _item(row) -> str:
    return f"{row.get('repo')}/{row.get('file')}"


def _at(row):
    at = row.get("at")
    if isinstance(at, datetime):
        return at
    return None


def _is_held_note(note: str) -> bool:
    n = str(note or "")
    return "held" in n.lower() or "refused" in n.lower() or "declined" in n.lower()


def _events_for(cap: Cap, queue_log, dispatch_log) -> list[dict]:
    """Every recorded hold of this cap: queue-log `held for:`/`held:` notes and
    dispatch-ledger held/refused rows, each decomposed to single reasons."""
    out = []
    for row in queue_log or ():
        note = str(row.get("note") or "")
        if not _is_held_note(note):
            continue
        for reason in _reasons(note):
            if cap.matches(reason):
                out.append({"at": _at(row), "item": _item(row), "reason": reason})
    for row in dispatch_log or ():
        if str(row.get("kind") or "") not in ("held", "refused"):
            continue
        for reason in _reasons(row.get("reason") or row.get("detail") or ""):
            if cap.matches(reason):
                out.append({"at": _at(row), "item": _item(row), "reason": reason})
    return sorted((e for e in out if e["at"] is not None), key=lambda e: e["at"])


def _next_move(item: str, at: datetime, queue_log, dispatch_log):
    """(released_at, next_, outcome): the held item's next dispatch and what the
    run did after it. `next_` is 'dispatched' or 'waiting'."""
    released = None
    for row in queue_log or ():
        if _item(row) != item or _at(row) is None or _at(row) <= at:
            continue
        new = str(row.get("new") or "").strip()
        if new == "In progress" and released is None:
            released = _at(row)
    for row in dispatch_log or ():
        if _item(row) != item or _at(row) is None or _at(row) <= at:
            continue
        if str(row.get("kind") or "") in ("dispatched", "run") and released is None:
            released = _at(row)
    if released is None:
        return None, "waiting", "waiting"
    outcome = "running"
    for row in queue_log or ():
        if _item(row) != item or _at(row) is None or _at(row) <= released:
            continue
        new = str(row.get("new") or "").strip()
        if new in ("Review", "Done", "Superseded"):
            outcome = "success"
            break
        if new == "Blocked":
            outcome = "death"
            break
        if new == "Queued":
            outcome = "requeued"
            break
        if new == "In progress":
            continue
    for row in dispatch_log or ():
        if _item(row) != item or _at(row) is None or _at(row) <= released:
            continue
        if str(row.get("kind") or "") in ("death", "killed", "blocked"):
            outcome = "death"
            break
    return released, "dispatched", outcome


def holds(cap: Cap, queue_log, dispatch_log, days: int = 30,
          *, now: datetime | None = None) -> list[Hold]:
    """The cap's hold history over the window, oldest first. `queue_log` rows are
    {repo, file, at, actor, old, new, note}; `dispatch_log` rows are
    {repo, file, at, kind, reason|detail} with kind in held/refused/dispatched/
    death. `now` defaults to the newest row's stamp - pure over injected rows."""
    events = _events_for(cap, queue_log, dispatch_log)
    if now is None:
        stamps = [_at(r) for r in (list(queue_log or ()) + list(dispatch_log or ()))
                  if _at(r) is not None]
        now = max(stamps) if stamps else datetime.now()
    horizon = now - timedelta(days=days)
    out = []
    for e in events:
        if e["at"] < horizon:
            continue
        released, nxt, outcome = _next_move(e["item"], e["at"], queue_log, dispatch_log)
        wait = ((released - e["at"]).total_seconds() / 60
                if released is not None else None)
        out.append(Hold(item=e["item"], at=e["at"], reason=e["reason"],
                        released_at=released, wait_minutes=wait,
                        next_=nxt, outcome=outcome))
    return out


# ---- the verdict ----------------------------------------------------------------


def assess(cap: Cap, holds_list, *, capacity) -> Verdict:
    """Numbers plus one of LABELS. `capacity` is the measured fact dict for the
    resource the cap guards: {"at_limit": bool|None, "idle": bool|None,
    "fact": str} - at_limit proves protection, idle proves headroom, None is
    unmeasured (the hold itself is then the only evidence, read conservatively).
    """
    capacity = capacity or {}
    rows = list(holds_list or ())
    n = len(rows)
    waits = [h.wait_minutes for h in rows if h.wait_minutes is not None]
    med = statistics.median(waits) if waits else None
    success = sum(1 for h in rows if h.outcome == "success")
    death = sum(1 for h in rows if h.outcome == "death")
    nothing = n - success - death
    if n == 0:
        label = "never-held"
    elif capacity.get("at_limit") is True or capacity.get("idle") is False:
        label = "holds-and-protects"      # the resource was measurably near its limit
    elif any(h.released_at is None for h in rows):
        label = "too-tight"               # items waited and nothing proved it had to
    else:
        label = "holds-without-cause"     # items went on to run; no limit evidence
    return Verdict(
        cap=cap.name, label=label, holds=n, median_wait_minutes=med,
        success=success, death=death, nothing=nothing,
        pct_success=success / n if n else 0.0,
        pct_death=death / n if n else 0.0,
        pct_nothing=nothing / n if n else 0.0,
        fact=str(capacity.get("fact") or ""))


def review_throughput(queue_events, days: int = 30) -> tuple[float, int]:
    """(Reviews cleared per day, total closes) over the window - the Review-exit
    count the daily report's Caps line carries."""
    exits = [e for e in queue_events
             if e["old"] == "Review" and e["at"] is not None]
    days = max(days, 1)
    return len(exits) / days, len(exits)


# ---- lazily re-exported siblings (the 600-line ratchet) ----------------------------


def inventory(settings) -> list[Cap]:
    """Every cap in force - implemented in caps_inventory."""
    from agentflow_loop import caps_inventory
    return caps_inventory.inventory(settings)


def build(settings, days: int = 30, *, now: datetime | None = None,
          seams=None) -> dict:
    """The assembled report - implemented in caps_report_live."""
    from agentflow_loop import caps_report_live
    return caps_report_live.build(settings, days, now=now, seams=seams)


def text(report: dict) -> str:
    """The three tables - implemented in caps_report_live."""
    from agentflow_loop import caps_report_live
    return caps_report_live.text(report)


def daily_line(settings, now: datetime, *, days: int = 7, seams=None) -> str:
    """The daily report's one call - implemented in caps_report_live."""
    from agentflow_loop import caps_report_live
    return caps_report_live.daily_line(settings, now, days=days, seams=seams)


def main(settings, args) -> int:
    """`agentflow caps report` - implemented in caps_report_live."""
    from agentflow_loop import caps_report_live
    return caps_report_live.main(settings, args)
