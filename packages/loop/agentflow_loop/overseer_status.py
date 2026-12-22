"""`agentflow overseer status`: the overseer pane's seven-line digest.

`beat-report` renders the six standing lines (mail, sync, runs, queue,
needs-Robert, sweep). This digest adds the reads the pane was doing by hand
(Overseer_Loop_Hardening_Directive): whether each live child's dispatch log
is still growing, how each repo's Review pile sits against its cap, whether
any queue MCP server on the box is serving stale code, how old the last
dead-agents sweep is, and when the last beat actually ran:

    mail: 2 new (devin-overseer: 1, tower: 1)
    sync: origin/main == upstream/main (0/0)
    children: 1 live (agentflow/x.md pid 9 log 1000s stalled)
    queue: 24 Review, 3 Approved waiting; AgentFlow pile 24/6
    services: ok
    sweep: last 7m ago (applied 3h ago)
    beat: last 2026-10-04T08:55:12+00:00, next 2026-10-04T09:20:00+00:00

Read-only like beat_report: nothing in the render path writes (the Review
cap is computed with persist=False so wip.json is untouched), every line is
wrapped so a failed source prints `<name>: unknown (<reason>)` instead of
raising, and the whole budget is one process list plus the scoped git reads
stale_queue_server_checks already owns - no fetching, no hub calls, no MCP
connections.
"""

from __future__ import annotations

import os
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import beat_report, dead_agents_age

STALL_S = 900            # the skill's own ~15-minute log-stall rule (SKILL.md item 3)
PILE_LIMIT = 3           # the queue line stays one line


def default_seams(settings) -> SimpleNamespace:
    """The real sources; a test passes its own namespace and never touches them."""
    from agentflow_loop import collective, doctor, overseer_driver, wip
    from directive_queue_mcp import runner, scanner
    base = beat_report.default_seams(settings)
    cache: dict = {"docs": None}

    def scan_once():
        """One workspace scan shared by the repo enumeration and wip's own
        per-repo counts - the scan is the expensive read, so it runs once."""
        if cache["docs"] is None:
            cache["docs"] = scanner.scan_workspace(Path(settings.workspace))
        return cache["docs"]

    wseams = wip.default_seams()
    wseams.scan = lambda root: scan_once()
    return SimpleNamespace(
        swarm=base.swarm,
        mail_new=base.mail_new,
        git=base.git,
        held=base.held,
        last_runs=runner.last_runs,
        record_alive=runner.record_alive,
        stale_servers=lambda: doctor.stale_queue_server_checks(settings),
        scan=scan_once,
        review_pile=lambda repo: wip.counts(repo, settings.workspace, wseams)[0],
        review_cap=lambda repo: wip.caps(repo, settings, datetime.now(), wseams,
                                         persist=False).review_cap,
        driver_state=lambda: overseer_driver.load_state(settings),
        levels_last=lambda: collective._levels_last(settings),
    )


def _log_age_s(rec) -> float | None:
    """service._last_run's log_age_s: time.time() minus the log file's mtime;
    None when the record carries no log or it is unreadable."""
    log = rec.get("log")
    try:
        return round(time.time() - os.path.getmtime(str(log)), 1) if log else None
    except OSError:
        return None


def _children_line(settings, seams) -> str:
    """Live dispatches (last_runs filtered by record_alive - a reused pid is
    not a run), each with its dispatch log's age. `stalled` past STALL_S flags
    a silent log so the pane does not tail every child's file."""
    live = []
    protected = getattr(settings, "protected", ())
    for (repo, file), rec in sorted((seams.last_runs() or {}).items()):
        if repo in protected or not isinstance(rec, dict):
            continue
        if not seams.record_alive(rec):
            continue
        live.append((f"{repo}/{file}", rec, _log_age_s(rec)))
    if not live:
        return "children: none live"
    parts = []
    for key, rec, age in live:
        seg = f"{key} pid {rec.get('pid') or '?'}"
        seg += f" log {int(age)}s" if age is not None else " log age unknown"
        if age is not None and age >= STALL_S:
            seg += " stalled"
        parts.append(seg)
    return f"children: {len(live)} live ({'; '.join(parts)})"


def _review_piles(seams) -> list[tuple[str, int, int]]:
    """(repo, pile, cap) per repo with a non-zero Review pile - wip.counts for
    the pile and wip.caps's review_cap for the ceiling, the same two numbers
    service._wip_review_hold refuses on - biggest pile first, capped at
    PILE_LIMIT so the line stays one line."""
    repos = {str(getattr(d, "repo", "") or "") for d in (seams.scan() or [])}
    piles = []
    for repo in sorted(repos - {""}):
        pile = seams.review_pile(repo)
        if pile:
            piles.append((repo, pile))
    piles.sort(key=lambda row: -row[1])
    return [(repo, pile, seams.review_cap(repo)) for repo, pile in piles[:PILE_LIMIT]]


def _queue_line(swarm, seams) -> str:
    """beat_report._queue_line's swarm counts (Review / Approved / Queued /
    In progress / Blocked, held rows at the tail) plus the Review pile vs cap."""
    text = beat_report._queue_line(swarm, seams)
    piles = _review_piles(seams)
    if piles:
        text += "; " + ", ".join(f"{repo} pile {pile}/{cap}"
                                 for repo, pile, cap in piles)
    return text


def _services_line(seams) -> str:
    """doctor.stale_queue_server_checks verbatim: one `queue mcp: ...` segment
    per stale server, already scoped to real code drift (queue-bookkeeping
    drift alone stays quiet). `ok` when nothing is stale. The hub probe stays
    a doctor row - one process list plus the scoped git calls is the budget."""
    rows = seams.stale_servers() or []
    if not rows:
        return "services: ok"
    return "services: " + " | ".join(str(msg) for _ok, msg in rows)


def _beat_line(seams) -> str:
    """Last beat time. The resident driver's state file (overseer-driver.json)
    carries pace.last_beat / next_beat; without it the newest timestamp in
    levels.json's last map is the closest record, and `no record` when both
    are absent - an interactive pane running the loop by hand has no beat
    state, and the line says so rather than guessing."""
    state = seams.driver_state() or {}
    pace = state.get("pace") if isinstance(state.get("pace"), dict) else {}
    parts = ([f"last {pace['last_beat']}"] if pace.get("last_beat") else []) + \
            ([f"next {state['next_beat']}"] if state.get("next_beat") else [])
    if parts:
        return "beat: " + ", ".join(parts)
    stamps = []
    for level, stamp in (seams.levels_last() or {}).items():
        try:
            when = datetime.fromisoformat(str(stamp)).timestamp()
        except (TypeError, ValueError, OverflowError, OSError):
            continue
        stamps.append((when, level, str(stamp)))
    if not stamps:
        return "beat: no record"
    _when, level, stamp = max(stamps)
    return f"beat: last level {level} at {stamp}"


def render(settings, seams=None) -> str:
    """Seven lines: mail, sync, children, queue, services, sweep, beat."""
    seams = seams or default_seams(settings)
    try:
        swarm = seams.swarm()
        swarm_err = None
    except Exception as exc:                                             # noqa: BLE001
        swarm, swarm_err = None, f"{type(exc).__name__}: {exc}"
    lines = [
        beat_report._report("mail", lambda: beat_report._mail_line(seams)),
        beat_report._report("sync", lambda: beat_report._sync_line(settings, seams)),
        beat_report._report("children", lambda: _children_line(settings, seams)),
    ]
    if swarm_err is not None:
        lines.append(f"queue: unknown ({swarm_err})")
    else:
        lines.append(beat_report._report("queue", lambda: _queue_line(swarm, seams)))
    lines.append(beat_report._report("services", lambda: _services_line(seams)))
    lines.append(beat_report._report("sweep", lambda: dead_agents_age.sweep_line(
        settings.state_dir, datetime.now())))
    lines.append(beat_report._report("beat", lambda: _beat_line(seams)))
    return "\n".join(lines)


def main(settings) -> int:
    print(render(settings))
    return 0
