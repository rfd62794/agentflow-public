"""The cadence experiment's three computed numbers, pure (spec
docs/superpowers/specs/2026-10-11-cadence-experiment.md).

Nothing here touches a file, a clock or a subprocess: the loop-side shell
(`agentflow_loop.cadence_report`) reads the ledgers and passes records in.
Records are plain mappings (`entry["when"]`) or attribute objects
(`entry.when`) - the shell may hand over `overnight_report.Entry` rows or
plain dicts; both work.
"""

from __future__ import annotations

import re
import statistics
from dataclasses import dataclass, field
from datetime import date, datetime

#: The interactive-Claude actors whose queue writes count as hand actions
#: (spec s.2 number 5). Delegated stamps ("<actor> (delegated)") never land on
#: these names - the queue derives them from DQ_ACTOR=robert-claude directly.
CLAUDE_ACTORS = ("robert-claude-laptop", "robert-claude-tower",
                 "robert-claude-cleanroom")

#: The transitions an interactive Claude writes when it does an overseer's job
#: by hand: approve, requeue (both edges), mark_done.
HAND_TRANSITIONS = frozenset({
    ("Queued", "Approved"),
    ("Blocked", "Queued"),
    ("In progress", "Queued"),
    ("Review", "Done"),
})

_PR_WORD_RE = re.compile(r"\bpr\b|\bpull request\b", re.I)
_PR_OPEN_VERB_RE = re.compile(
    r"\b(?:open(?:ed|s|ing)?|creat(?:e|ed|es|ing)|rais(?:e|ed|es|ing)|"
    r"pos(?:e|ed|es|ing)|fil(?:e|ed|es|ing))\b", re.I)


@dataclass(frozen=True)
class Burn:
    """One day's weekly-window burn: total points, the per-model split of
    every positive step, and whether a seven_day window reset inside the day."""
    points: float
    by_model: dict = field(default_factory=dict)
    reset_seen: bool = False


def _field(rec, name):
    """rec[name] on a mapping, rec.name otherwise."""
    if isinstance(rec, dict):
        return rec.get(name)
    return getattr(rec, name, None)


def _ts(entry: dict) -> datetime | None:
    """A plan-usage entry's `ts`, parsed exactly as snapshots._ts does
    (fromisoformat then astimezone to local; never raised)."""
    try:
        return datetime.fromisoformat(str((entry or {}).get("ts") or "")).astimezone()
    except (TypeError, ValueError):
        return None


def _dt(value) -> datetime | None:
    """A record's `when`: datetime through, ISO string parsed; anything else
    None. Aware stamps are normalised to local-naive like the log lines the
    queue writes."""
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value or ""))
        except (TypeError, ValueError):
            return None
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt


def weekly_burn(entries, day: date, tz) -> Burn:
    """Points burned in the weekly (seven_day) window on local `day`: the last
    `pct` of the day minus the first. A `resets_at` change inside the day means
    the window rolled - the day keeps the pre-reset delta plus the post-reset
    segment's last reading (a fresh window starts near zero, so that reading
    is the post-reset burn). `by_model` credits each positive step between
    consecutive entries to the LATER entry's `model`."""
    rows = []
    for entry in entries or ():
        ts = _ts(entry)
        if ts is None:
            continue
        if ts.astimezone(tz).date() != day:
            continue
        win = (entry or {}).get("seven_day")
        if not isinstance(win, dict) or win.get("pct") is None:
            continue
        try:
            pct = float(win["pct"])
        except (TypeError, ValueError):
            continue
        rows.append((ts, pct, win.get("resets_at"),
                     str(entry.get("model") or "unknown")))
    if not rows:
        return Burn(0.0, {}, False)
    rows.sort(key=lambda r: r[0])
    points = 0.0
    by_model: dict[str, float] = {}
    reset_seen = False
    _ts0, prev_pct, prev_reset, _m = rows[0]
    for _ts_i, pct, reset, model in rows[1:]:
        if reset != prev_reset:
            reset_seen = True
            step = pct                       # a new window's reading is its burn
        else:
            step = pct - prev_pct
        points += step
        if step > 0:
            by_model[model] = by_model.get(model, 0.0) + step
        prev_pct, prev_reset = pct, reset
    return Burn(points, by_model, reset_seen)


def review_age_hours(log_lines, day: date) -> float | None:
    """Median over rows closed (`Review -> Done`) on `day` of the hours from
    the row's last `-> Review` line to that Done line; None when no row
    closed. `log_lines` is the flat record list; a record's `row` groups it."""
    grouped: dict = {}
    for rec in log_lines or ():
        grouped.setdefault(_field(rec, "row"), []).append(rec)
    ages = []
    for row in grouped.values():
        recs = sorted(row, key=lambda r: _dt(_field(r, "when")) or datetime.min)
        last_close = None                      # the day's final Review -> Done
        for i, rec in enumerate(recs):
            if _field(rec, "frm") != "Review" or _field(rec, "to") != "Done":
                continue
            done_at = _dt(_field(rec, "when"))
            if done_at is None or done_at.date() != day:
                continue
            review = next((r for r in reversed(recs[:i])
                           if _field(r, "to") == "Review"), None)
            review_at = _dt(_field(review, "when")) if review is not None else None
            if review_at is not None:
                last_close = (done_at - review_at).total_seconds() / 3600.0
        if last_close is not None:
            ages.append(last_close)
    if not ages:
        return None
    return statistics.median(ages)


def _pr_open(note: str) -> bool:
    """A note that records a PR being opened ("opened PR #123", "PR 45 posed"),
    not a merge or a passing mention ("fixed in PR #774")."""
    return bool(note) and bool(_PR_WORD_RE.search(note)) \
        and bool(_PR_OPEN_VERB_RE.search(note))


def claude_hand_actions(log_lines, day: date,
                        claude_actors=CLAUDE_ACTORS) -> int:
    """Count of `day`'s queue-log lines written by an interactive Claude actor
    that a Devin overseer could have made: approve (`Queued -> Approved`),
    requeue (`Blocked -> Queued`, `In progress -> Queued`), mark_done
    (`Review -> Done`), a `* -> Review` the row's builder did not write, and a
    PR-open note. Each line counts once.

    A record's `row` (any hashable) groups lines of one directive: a `->
    Review` by the same actor that took the row `-> In progress` is the
    builder reporting its own work, not a hand action.
    """
    actors = set(claude_actors or CLAUDE_ACTORS)
    # The builder a `-> Review` is compared to is the actor of the row's most
    # recent `-> In progress` line before it, so the scan walks EVERY line in
    # time order (a row's claim may sit days back or carry a non-Claude actor);
    # only `day`'s lines by a Claude actor count.
    order = sorted(log_lines or (),
                   key=lambda r: _dt(_field(r, "when")) or datetime.min)
    count = 0
    builder_of: dict = {}
    for rec in order:
        key = _field(rec, "row")
        frm, to = _field(rec, "frm"), _field(rec, "to")
        actor = str(_field(rec, "actor") or "")
        if to == "In progress":
            builder_of[key] = actor
        when = _dt(_field(rec, "when"))
        if when is None or when.date() != day or actor not in actors:
            continue
        if ((frm, to) in HAND_TRANSITIONS
                or (to == "Review" and actor != builder_of.get(key))
                or _pr_open(str(_field(rec, "note") or ""))):
            count += 1
    return count
