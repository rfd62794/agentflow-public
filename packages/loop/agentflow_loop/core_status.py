"""`agentflow core status`: the one-panel report over the deterministic core.

P3 of the decentralized deterministic core (docs/architecture/deterministic-core.md
section 2.5): `collect_status` builds the status document - supervisor, lanes,
runner jobs, capacity, queue, verify ledger, watchdog findings, connected
overseers and open judgment - one field per source, each source fail-soft (a
dead source is {"error": ...} and renders "unavailable", never an exception).
`render_status` draws the document as the panel; `show_status` is the TTY
refresher `core up` and `core status` share. Read-only: nothing on this path
writes or spawns. Split out of core_up.py so each file stays under the
architecture ratchet's 600-line guard.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

from agentflow_loop.core_up import (COMPONENTS, _component_state, _enabled,
                                    _file_age_s, _lock_owner, _read_json,
                                    real_seams)

#: Findings shown from the watchdog ledger on the status panel.
FINDINGS_SHOWN = 3


def _attempt_status(fn):
    """One status source fail-soft: a dead source is {"error": ...} in the dict
    and "unavailable" on the panel, never an exception."""
    try:
        return fn()
    except Exception as exc:                                            # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}


def _supervisor_status(settings, seams) -> dict:
    from agentflow_loop import shell_liveness
    lv = shell_liveness.read(settings.state_dir, pid_alive=seams.pid_alive,
                             now=seams.now)
    uptime = None
    if lv.pid is not None:
        _pid, started = _lock_owner(shell_liveness.pid_path(settings.state_dir))
        if started:
            uptime = max(0.0, seams.now() - started)
    return {"pid": lv.pid, "alive": lv.alive, "stale": lv.stale,
            "heartbeat_age_s": lv.heartbeat_age_s, "uptime_s": uptime}


def _lanes_status(settings, seams) -> dict:
    return {comp.name: {"enabled": _enabled(settings, comp),
                        **_component_state(settings.state_dir, comp,
                                           pid_alive=seams.pid_alive, now=seams.now)}
            for comp in COMPONENTS}


def _jobs_status(settings, seams) -> dict:
    """`<state_dir>/jobs/*.json` by state (the P2 runner's specs; absent dir is
    empty, not an error). pending|held read as pending, the stage names as
    running."""
    counts: dict[str, int] = {}
    for path in sorted(Path(settings.state_dir).glob("jobs/*.json")):
        rec = _read_json(path) or {}
        stage = str(rec.get("state") or rec.get("status") or "pending")
        counts[stage] = counts.get(stage, 0) + 1
    buckets = {"pending": 0, "running": 0, "rolled_back": 0, "done": 0, "failed": 0}
    for stage, n in counts.items():
        if stage in ("pending", "held", "queued"):
            buckets["pending"] += n
        elif stage in ("rolled_back",):
            buckets["rolled_back"] += n
        elif stage in ("done", "failed"):
            buckets[stage] += n
        else:
            buckets["running"] += n
    return buckets


def _capacity_status(settings, seams) -> dict:
    """Budget + headroom: the P-later `capacity.json` snapshot when one exists,
    plus today's power line and per-family spend verdicts."""
    out = {"snapshot": None}
    snap_path = Path(settings.state_dir) / "capacity.json"
    snap = _read_json(snap_path)
    if snap is not None:
        out["snapshot"] = snap
        out["snapshot_age_s"] = _file_age_s(snap_path, now=seams.now)
    from agentflow_loop import power
    out["power"] = f"{power.current(settings)} · {power.limits_line(settings)}"
    if getattr(settings, "budget", None):
        from agentflow_loop import spend
        picture = spend.current(settings)
        out["spend"] = {family: spend.verdict(picture, family)
                        for family in ("claude", "devin", "free")}
    return out


def _queue_status(settings, seams) -> dict:
    from agentflow_loop import shell_overview
    grouped = shell_overview._queue_by_status(settings)
    return {status: len(titles) for status, titles in grouped.items()}


def _verify_status(settings, seams) -> dict:
    from agentflow_loop import verify_lane_requests, verify_ledger
    ledger = verify_lane_requests.default_ledger(settings)
    if ledger is None:
        return {"open": 0, "oldest_age_s": None, "note": "no ledger"}
    records = ledger.read()
    open_reqs = verify_ledger.open_requests(records)
    ages = [verify_ledger._age_s(r.get("requested_at") or r.get("origin_at"))
            for r in open_reqs]
    return {"open": len(open_reqs), "oldest_age_s": max(ages) if ages else None}


def _employees_status(settings, seams) -> dict:
    """Front-door employee leases: the factory-floor agents, one row per lease."""
    from agentflow_loop import employees
    rows = employees.status_rows(settings.state_dir, seams.pid_alive)
    return {"rows": rows, "live": sum(1 for row in rows if row.get("live")),
            "stale": sum(1 for row in rows if not row.get("live"))}


def _overseers_status(settings, seams) -> dict:
    """Connected overseer entities: every session.json whose presence lease has
    not expired (entity_leases' own freshness)."""
    from agentflow_loop import overseer_entities
    now_ts = seams.now()
    out = []
    for name, session in sorted(
            (overseer_entities.sessions(settings.state_dir) or {}).items()):
        expiry = session.get("lease_expires_at")
        live = True
        try:
            live = expiry is None or \
                datetime.fromisoformat(str(expiry)).timestamp() > now_ts
        except (TypeError, ValueError, OSError):
            live = True
        if live:
            out.append(name)
    return {"connected": out}


def _judgment_status(settings, seams) -> dict:
    """Open judgment tickets (P-later `tickets/*.json`) plus today's pending
    queue decisions - the things waiting on a human or connector."""
    tickets = 0
    for path in sorted(Path(settings.state_dir).glob("tickets/*.json")):
        rec = _read_json(path) or {}
        if str(rec.get("status") or "open").lower() not in ("closed", "done",
                                                          "resolved", "answered"):
            tickets += 1
    from agentflow_loop import oversight
    dec = oversight.decisions(settings)
    items = []
    if isinstance(dec, dict) and "error" not in dec:
        items = (dec.get("decisions") or {}).get("items") or []
    return {"tickets_open": tickets, "decisions": len(items)}


def _watchdog_findings(settings, seams) -> list:
    """Last FINDINGS_SHOWN records of watchdog-findings.jsonl (P0's ledger;
    absent = none)."""
    path = Path(settings.state_dir) / "watchdog-findings.jsonl"
    try:
        lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    except OSError:
        return []
    out = []
    for ln in lines[-FINDINGS_SHOWN:]:
        try:
            rec = json.loads(ln)
        except ValueError:
            rec = {"raw": ln}
        out.append(rec if isinstance(rec, dict) else {"raw": str(rec)})
    return out


def collect_status(settings, *, seams=None) -> dict:
    """The `core status` document: one field per source, each fail-soft."""
    seams = seams or real_seams(settings)
    lanes = _attempt_status(lambda: _lanes_status(settings, seams))
    watchdog_row = (lanes.get("watchdog") if isinstance(lanes, dict)
                    and isinstance(lanes.get("watchdog"), dict) else None)
    findings = _attempt_status(lambda: _watchdog_findings(settings, seams))
    if isinstance(watchdog_row, dict):
        watchdog_row["last_findings"] = findings
    return {"install": settings.name,
            "supervisor": _attempt_status(lambda: _supervisor_status(settings, seams)),
            "lanes": lanes,
            "jobs": _attempt_status(lambda: _jobs_status(settings, seams)),
            "capacity": _attempt_status(lambda: _capacity_status(settings, seams)),
            "queue": _attempt_status(lambda: _queue_status(settings, seams)),
            "verify": _attempt_status(lambda: _verify_status(settings, seams)),
            "employees": _attempt_status(lambda: _employees_status(settings, seams)),
            "overseers": _attempt_status(lambda: _overseers_status(settings, seams)),
            "judgment": _attempt_status(lambda: _judgment_status(settings, seams))}


def _fmt_age(seconds) -> str:
    if seconds is None:
        return "never"
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s ago"
    if s < 3600:
        return f"{s // 60}m ago"
    return f"{s // 3600}h{(s % 3600) // 60:02d}m ago"


def _fmt_dur(seconds) -> str:
    if seconds is None:
        return "?"
    s = max(0, int(seconds))
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s // 3600}h{(s % 3600) // 60:02d}m"


def render_status(status: dict, width: int = 80) -> str:
    """The status document as the panel: one line per source."""
    def unavail(value):
        return isinstance(value, dict) and "error" in value

    lines = ["agentflow core - status"]
    sup = status.get("supervisor")
    if unavail(sup) or not isinstance(sup, dict):
        lines.append(f"supervisor: unavailable ({(sup or {}).get('error', '?')})"
                     if isinstance(sup, dict) else "supervisor: unavailable")
    elif sup.get("pid") is None:
        lines.append("supervisor: not running")
    elif sup.get("alive"):
        stale = " STALE" if sup.get("stale") else ""
        lines.append(f"supervisor: alive (pid {sup['pid']}) · up "
                     f"{_fmt_dur(sup.get('uptime_s'))} · heartbeat "
                     f"{_fmt_age(sup.get('heartbeat_age_s'))}{stale}")
    else:
        lines.append(f"supervisor: pid {sup['pid']} gone")
    lanes = status.get("lanes")
    if unavail(lanes) or not isinstance(lanes, dict):
        lines.append("lanes: unavailable")
    else:
        parts = []
        for name, row in lanes.items():
            if name == "watchdog":
                continue                        # its own line below
            if not isinstance(row, dict) or not row.get("enabled"):
                parts.append(f"{name} not enabled")
            elif row.get("alive"):
                step = f" · step {row['last_step']}" if row.get("last_step") else ""
                stale = " STALE" if row.get("stale") else ""
                parts.append(f"{name} alive (pid {row['pid']} · hb "
                             f"{_fmt_age(row.get('heartbeat_age_s'))}{step}){stale}")
            else:
                parts.append(f"{name} enabled, not running")
        lines.append("lanes: " + " · ".join(parts))
        wd = lanes.get("watchdog")
        if not isinstance(wd, dict) or not wd.get("enabled"):
            lines.append("watchdog: not enabled")
        elif wd.get("alive"):
            lines.append(f"watchdog: alive (pid {wd['pid']} · hb "
                         f"{_fmt_age(wd.get('heartbeat_age_s'))})")
        else:
            lines.append("watchdog: enabled, not running")
        findings = wd.get("last_findings") if isinstance(wd, dict) else None
        if isinstance(findings, list):
            if not findings:
                lines.append("watchdog findings: none")
            else:
                last = findings[-1]
                what = last.get("what") or last.get("condition") or \
                    last.get("raw") or last.get("type") or "?"
                at = last.get("at") or last.get("ts") or ""
                lines.append(f"watchdog findings: last \"{what}\""
                             + (f" ({at})" if at else ""))
    jobs = status.get("jobs")
    if unavail(jobs) or not isinstance(jobs, dict):
        lines.append("jobs: unavailable")
    elif not any(jobs.values()):
        lines.append("jobs: none")
    else:
        lines.append("jobs: " + " · ".join(f"{n} {k}" for k, n in jobs.items() if n))
    cap = status.get("capacity")
    if unavail(cap) or not isinstance(cap, dict):
        lines.append("capacity: unavailable")
    else:
        seg = f"capacity: {cap.get('power')}" if cap.get("power") else "capacity:"
        if cap.get("snapshot") is not None:
            seg += f" · snapshot {_fmt_age(cap.get('snapshot_age_s'))}"
        spend = cap.get("spend") or {}
        verdicts = [f"{fam} {'ok' if (spend.get(fam) or {}).get('ok') else 'paused'}"
                    for fam in spend]
        if verdicts:
            seg += " · spend " + ", ".join(verdicts)
        lines.append(seg)
    queue = status.get("queue")
    if unavail(queue) or not isinstance(queue, dict):
        lines.append("queue: unavailable")
    elif not queue:
        lines.append("queue: empty")
    else:
        lines.append("queue: " + " · ".join(f"{n} {k}" for k, n in queue.items()))
    ver = status.get("verify")
    if unavail(ver) or not isinstance(ver, dict):
        lines.append("verify: unavailable")
    elif not ver.get("open"):
        lines.append("verify: none open" +
                     (f" ({ver['note']})" if ver.get("note") else ""))
    else:
        lines.append(f"verify: {ver['open']} open · oldest "
                     f"{_fmt_age(ver.get('oldest_age_s'))}")
    emps = status.get("employees")
    if unavail(emps) or not isinstance(emps, dict):
        lines.append("employees: unavailable")
    else:
        rows = emps.get("rows") or []
        if not rows:
            lines.append("employees: none")
        else:
            from agentflow_loop import employees
            lines.extend(employees.render_rows(rows))
    ov = status.get("overseers")
    if unavail(ov) or not isinstance(ov, dict):
        lines.append("overseers: unavailable")
    else:
        names = ov.get("connected") or []
        lines.append("overseers: none connected" if not names else
                     f"overseers: {len(names)} connected ({', '.join(names)})")
    jud = status.get("judgment")
    if unavail(jud) or not isinstance(jud, dict):
        lines.append("judgment: unavailable")
    else:
        lines.append(f"judgment: {jud.get('decisions', 0)} decisions · "
                     f"{jud.get('tickets_open', 0)} tickets open")
    width = max(20, int(width or 80))
    return "\n".join(line if len(line) <= width else line[: width - 1] + "…"
                     for line in lines)


def show_status(settings, *, every_s=None, once_only: bool = False, seams=None,
                out=None, is_tty=None, width: int = 80) -> int:
    """`core status` and `core up`'s panel half: refresh until Ctrl-C on a TTY,
    one frame otherwise (and always with --once)."""
    out = out or print
    tty = sys.stdout.isatty() if is_tty is None else is_tty
    if once_only or not tty:
        out(render_status(collect_status(settings, seams=seams), width))
        return 0
    every = max(1.0, float(every_s or 5.0))
    sleep = (seams or real_seams(settings)).sleep
    try:
        while True:
            out("\033[2J\033[H" +
                render_status(collect_status(settings, seams=seams), width))
            sleep(every)
    except KeyboardInterrupt:
        return 0


def status(settings, args, *, seams=None, out=None) -> int:
    """`agentflow core status`: the panel, or the status document as JSON."""
    if getattr(args, "json", False):
        out = out or print
        out(json.dumps(collect_status(settings, seams=seams), indent=2,
                       default=str))
        return 0
    return show_status(settings, every_s=getattr(args, "every", None),
                       once_only=getattr(args, "once", False),
                       seams=seams, out=out)
