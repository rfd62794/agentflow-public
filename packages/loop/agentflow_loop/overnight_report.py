"""``agentflow report overnight``: the three numbers that say whether running
overnight is getting cheaper - prep minutes, in-window blocks, and morning
acceptance (Overnight_Report_Three_Numbers_Directive.md; the mechanism
freeze's exit test).

All three come from logs that already exist: every directive's own queue
status log (``YYYY-MM-DD HH:MM · actor · from → to`` lines, read through the
queue's scanner/store the way scorecard.collect does) and
``death_events.jsonl`` beside runs.jsonl. The night window is the install's
``[schedule] quiet_hours`` (default 22:00-07:00): it starts on a date's
evening and crosses midnight, so a "night" is named by the day it began.

Pure computation over injected rows - ``report()`` takes the entries and
events as arguments; the only I/O is the thin loader half (``load_entries``,
``load_death_events``, ``for_install``), which reads and never writes. The
stamps are local-naive like the log lines they measure.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path

from agentflow_loop import scorecard

DEFAULT_QUIET_HOURS = "22:00-07:00"
PREP_HOURS = 3                    # the pre-leave window prep_minutes measures
MORNING_HOURS = 6                 # acceptance is judged this far past window end
TOP_SIGNATURES = 3
TRAILING_NIGHTS = 7

#: render_markdown's lines when section() could not measure (the gap itself is
#: already named in report.gaps - same convention as focus_report.UNAVAILABLE).
UNAVAILABLE = ("unavailable - the overnight numbers could not be computed",)

_QUIET_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")


@dataclass(frozen=True)
class Entry:
    """One parsed queue-log status line."""
    repo: str
    directive: str
    when: datetime
    actor: str
    frm: str
    to: str
    note: str = ""


def _ts(value) -> datetime | None:
    """A ledger stamp -> naive local datetime; anything else -> None."""
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    try:
        return datetime.fromisoformat(str(value)).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def parse_entries(repo: str, directive: str, log) -> list[Entry]:
    """One directive's status-log lines as Entry rows - the same
    ``<stamp> · <actor> · <from> → <to> — <note>`` shape scorecard.attempts
    parses; unparseable lines are skipped."""
    out = []
    for raw in log or ():
        m = scorecard._LINE_RE.match(str(raw).strip().lstrip("- ").strip())
        if m is None:
            continue
        when = scorecard._when(m.group("at"))
        if when is None:
            continue
        out.append(Entry(repo, directive, when, m.group("actor").strip(),
                         m.group("old").strip(), m.group("new").strip(),
                         (m.group("note") or "").strip()))
    return out


def night_window(day: date, quiet_hours: str) -> tuple[datetime, datetime]:
    """(start, end): the quiet-hours span beginning on `day`. A range whose end
    is at or before its start crosses midnight, so end lands on day+1 (the
    default 22:00-07:00 always does). A malformed spec falls back to
    DEFAULT_QUIET_HOURS."""
    match = _QUIET_RE.match(quiet_hours or "")
    start = end = None
    if match:
        try:
            sh, sm, eh, em = (int(g) for g in match.groups())
            start = datetime.combine(day, time(sh, sm))
            end = datetime.combine(day, time(eh, em))
        except ValueError:
            start = end = None
    if start is None:
        sh, sm, eh, em = (int(g) for g in _QUIET_RE.match(DEFAULT_QUIET_HOURS).groups())
        start = datetime.combine(day, time(sh, sm))
        end = datetime.combine(day, time(eh, em))
    if end <= start:
        end += timedelta(days=1)
    return start, end


def _human_actor(actor: str, humans) -> bool:
    """`[approvers] humans` or `robert-claude*`; the "(delegated)" suffix a
    delegated write carries is stripped first, same as lineage.approver."""
    name = str(actor).replace("(delegated)", "").strip()
    return name in set(humans or ()) or name.startswith("robert-claude")


def prep_minutes(log_entries, window, humans=()) -> int:
    """First-to-last span of human-actor status writes in the PREP_HOURS before
    the window opens, in minutes; 0 when there are none. A PROXY for Robert's
    pre-leave unblocking time - the writes bound the span, they do not measure
    the work inside it (labelled a proxy in every output)."""
    lo = window[0] - timedelta(hours=PREP_HOURS)
    stamps = [e.when for e in log_entries
              if lo <= e.when < window[0] and _human_actor(e.actor, humans)]
    if len(stamps) < 2:
        return 0
    return int((max(stamps) - min(stamps)).total_seconds() // 60)


def blocks(death_events, log_entries, window) -> dict:
    """``→ Blocked`` transitions inside the window (any actor, any row), plus
    the window's top three death signatures from death_events.jsonl by ``at``."""
    count = sum(1 for e in log_entries
                if e.to == "Blocked" and window[0] <= e.when < window[1])
    sigs = Counter()
    for ev in death_events or ():
        at = _ts(ev.get("at"))
        if at is not None and window[0] <= at < window[1]:
            sigs[str(ev.get("signature") or "unknown")] += 1
    return {"count": count, "signatures": tuple(sigs.most_common(TOP_SIGNATURES))}


def acceptance(log_entries, window, morning_hours=MORNING_HOURS) -> dict:
    """Of rows that reached Review inside the window, judged by the first move
    out of Review: Done by window-end + morning_hours is "accepted", a Review
    -> Queued|Blocked|In progress move is "sent back" (any other non-Done close
    lands here too - it was decided against), and no move at all - or a Done
    past the morning - is "waiting". Each row counts once, on its LAST
    in-window Review."""
    cutoff = window[1] + timedelta(hours=morning_hours)
    rows: dict[tuple[str, str], list[Entry]] = {}
    for e in log_entries:
        rows.setdefault((e.repo, e.directive), []).append(e)
    out = {"reviewed": 0, "accepted": 0, "sent_back": 0, "waiting": 0}
    for entries in rows.values():
        entries = sorted(entries, key=lambda e: e.when)
        reviews = [i for i, e in enumerate(entries)
                   if e.to == "Review" and window[0] <= e.when < window[1]]
        if not reviews:
            continue
        out["reviewed"] += 1
        nxt = next((e for e in entries[reviews[-1] + 1:] if e.frm == "Review"), None)
        if nxt is None:
            out["waiting"] += 1
        elif nxt.to == "Done":
            out["accepted" if nxt.when <= cutoff else "waiting"] += 1
        else:
            out["sent_back"] += 1
    return out


def report(day: date, *, days=TRAILING_NIGHTS, quiet_hours=DEFAULT_QUIET_HOURS,
           humans=(), log_entries=(), death_events=(),
           morning_hours=MORNING_HOURS) -> dict:
    """The `days` nights before `day`, newest first (a night is named by the
    date its window started), each with prep_minutes / blocks / acceptance;
    plus the 7-night trailing line for each number."""
    nights = []
    for back in range(1, days + 1):
        d = day - timedelta(days=back)
        start, end = night_window(d, quiet_hours)
        blk = blocks(death_events, log_entries, (start, end))
        nights.append({"day": d.isoformat(),
                       "start": start.isoformat(timespec="minutes"),
                       "end": end.isoformat(timespec="minutes"),
                       "prep_minutes": prep_minutes(log_entries, (start, end), humans),
                       "blocks": blk["count"],
                       "signatures": [list(s) for s in blk["signatures"]],
                       **acceptance(log_entries, (start, end), morning_hours)})
    tail = nights[:TRAILING_NIGHTS]
    reviewed = sum(n["reviewed"] for n in tail)
    accepted = sum(n["accepted"] for n in tail)
    trailing = {
        "nights": len(tail),
        "prep_minutes": round(sum(n["prep_minutes"] for n in tail) / len(tail), 1)
                        if tail else 0.0,
        "blocks": round(sum(n["blocks"] for n in tail) / len(tail), 1)
                  if tail else 0.0,
        "reviewed": reviewed, "accepted": accepted,
        "accept_rate": round(accepted / reviewed, 3) if reviewed else None,
    }
    return {"day": day.isoformat(), "quiet_hours": quiet_hours,
            "morning_hours": morning_hours, "nights": nights,
            "trailing": trailing}


def _accept_phrase(n: dict) -> str:
    if not n["reviewed"]:
        return "no Reviews"
    line = f"{n['accepted']}/{n['reviewed']} accepted"
    if n["sent_back"] or n["waiting"]:
        line += f" ({n['sent_back']} sent back, {n['waiting']} waiting)"
    return line


def text(rep: dict) -> str:
    """One line per night, newest first, then the trailing line for each
    number. `prep` is labelled a proxy - the writes bound the span."""
    lines = [f"overnight: quiet {rep['quiet_hours']}, mornings judged "
             f"+{rep['morning_hours']}h past quiet end; 'prep' is a 3h-span proxy"]
    for n in rep["nights"]:
        line = (f"{n['day']}: prep {n['prep_minutes']} min · "
                f"blocks {n['blocks']} · {_accept_phrase(n)}")
        sigs = ", ".join(f"{name} {count}" for name, count in n["signatures"])
        if sigs:
            line += f" · top deaths: {sigs}"
        lines.append(line)
    t = rep["trailing"]
    rate = f"{t['accept_rate']:.0%}" if t["accept_rate"] is not None else "-"
    lines.append(f"{t['nights']}-night trailing: prep {t['prep_minutes']} min/night · "
                 f"blocks {t['blocks']}/night · acceptance {rate} "
                 f"({t['accepted']}/{t['reviewed']})")
    return "\n".join(lines)


# ---- the thin loader (the only I/O; reads, never writes) ---------------------


def load_entries(workspace_root, protected=frozenset()) -> list[Entry]:
    """Every queue-log entry across the workspace's directive files -
    scorecard.collect's own scan; protected repos are never opened."""
    from directive_queue_mcp import scanner, store
    out = []
    for repo in scanner.discover_repos(Path(workspace_root)):
        if repo.name in protected:
            continue                                     # never read
        for path in scanner.discover_directive_files(repo):
            try:
                st = store.read_state(path)
            except OSError:
                continue
            if st is None:
                continue
            out += parse_entries(repo.name, scanner.queue_name(path), st.log)
    return out


def load_death_events(dispatch_logs) -> list[dict]:
    """death_events.jsonl beside runs.jsonl; missing/garbage lines read as []."""
    try:
        lines = (Path(dispatch_logs) / "death_events.jsonl") \
            .read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def for_install(settings, *, days=TRAILING_NIGHTS, now=None) -> dict:
    """report() over this install's real ledgers - the one call the CLI and the
    daily-report section share."""
    from directive_queue_mcp import config as qconfig
    now = now or datetime.now()
    protected = getattr(settings, "protected", None) or qconfig.PROTECTED_REPOS
    logs = getattr(settings, "dispatch_logs", None) or qconfig.DISPATCH_LOG_DIR
    return report(
        now.date(), days=days,
        quiet_hours=getattr(settings, "quiet_hours", "") or DEFAULT_QUIET_HOURS,
        humans=tuple(getattr(settings, "approvers", ()) or ()),
        log_entries=load_entries(
            getattr(settings, "workspace", None) or scorecard.workspace(), protected),
        death_events=load_death_events(logs))


def section(settings, now: datetime, gaps: list[str]) -> tuple[str, ...] | None:
    """The daily report's ## Overnight lines: last night's three numbers and
    the 7-night trend - focus_report.section's contract (None plus one named
    gap when it cannot measure)."""
    if settings is None:
        gaps.append("overnight section: unavailable - no install settings")
        return None
    try:
        rep = for_install(settings, now=now)
    except Exception as exc:                                            # noqa: BLE001
        gaps.append(f"overnight section: could not read the ledgers ({exc})")
        return None
    last = rep["nights"][0]
    t = rep["trailing"]
    rate = f"{t['accept_rate']:.0%}" if t["accept_rate"] is not None else "-"
    line = (f"last night ({last['day']}): prep {last['prep_minutes']} min "
            f"(proxy) · blocks {last['blocks']} · {_accept_phrase(last)}")
    sigs = ", ".join(f"{name} {count}" for name, count in last["signatures"])
    if sigs:
        line += f" · top deaths: {sigs}"
    return (line,
            f"7-night: prep {t['prep_minutes']} min/night · "
            f"blocks {t['blocks']}/night · acceptance {rate} "
            f"({t['accepted']}/{t['reviewed']})")
