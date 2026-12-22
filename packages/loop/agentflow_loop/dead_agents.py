"""`agentflow dead-agents`: find dead sub-agents and reap the ones proven dead.

Three kinds of dead sub-agent, one sweep:

1. Dead-pid dispatch records - the run's process is gone (record_alive, the
   pid-reuse-safe check: a live pid that is not the recorded process counts as
   dead, and an unverified record older than runner.UNVERIFIED_MAX_HOURS is
   dead even when its pid number happens to be alive again). Reported only:
   a row still In progress is the beat's death-policy business - the sweep
   names it, never requeues.
2. Ghost records - pid number alive but provably not the recorded process
   (reused pid, or an unverified record past its bound). Reported, never
   killed: that pid belongs to somebody else now.
3. Orphan processes - the pid IS the recorded run and still alive, but the
   directive's queue status moved past In progress (Review/Blocked/Done): the
   work ended and the process lingers. kill.evaluate's tier A, executed
   through the same _kill_one the smart-kill sweep drives - autosave,
   terminate, audit. Tiers B/D stay under [kill] config: this sweep ends
   only work already proven over, never a live run on a guess.

Plus the bookkeeping reap: expired agent-leases.json entries are hidden by
leases.read() but never removed from the file - --apply writes the filtered
view back (leases.prune, the janitor's 'leases' kind).

--apply performs the reaps and kills; without it the sweep is a pure report.
Every pass appends one audit line to <state_dir>/dead-agents.jsonl unless
audit=False - health's read-only sweep, which writes nothing at all.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import dead_agents_newest, kill, tick

AUDIT_NAME = "dead-agents.jsonl"


def _pid_of(run: dict) -> int:
    try:
        return int(run.get("pid") or 0)
    except (TypeError, ValueError):
        return 0


def _status_of(d) -> str:
    return kill._status_of(d)


def _default_seams(settings, deps, now: datetime) -> SimpleNamespace:
    """The real seams; tests replace the whole namespace. Built on kill.py's
    own seam set so classification uses the exact logic the smart-kill sweep
    does - only the live-record gate tightens (record_alive over raw
    pid_alive, so a reused pid can never reach the kill path)."""
    from agentflow_budget import leases as leases_mod
    from directive_queue_mcp import runner

    cfg = kill._kill_cfg(settings)
    kseams = kill.default_seams(settings, deps, now, cfg)
    # Lease timestamps are tz-aware (started carries an offset); a naive `now`
    # breaks read()'s subtraction. Normalize once for the lease seams only.
    leases_now = now if now.tzinfo is not None else now.astimezone()

    def _stale_leases(path) -> dict:
        data = leases_mod._load(path)
        if not data:
            return {"pending": 0, "leases": 0}
        live = leases_mod.read(path, leases_now)
        raw_pending = [p for p in (data.get("pending") or []) if isinstance(p, dict)]
        raw_leases = {k: v for k, v in (data.get("leases") or {}).items()
                      if isinstance(v, dict)}
        return {"pending": len(raw_pending) - len(live["pending"]),
                "leases": len(raw_leases) - len(live["leases"])}

    return SimpleNamespace(
        run_records=kseams.run_records,
        directive=kseams.directive,
        pid_alive=kseams.pid_alive,
        record_alive=lambda rec: runner.record_alive(rec, kseams.pid_alive, now),
        evaluate=lambda recs: kill.evaluate(now, recs, kseams),
        kill_one=lambda dec: kill._kill_one(settings, dec, now, kseams, None, cfg),
        leases_path=lambda: Path(settings.state_dir) / "agent-leases.json",
        leases_stale=_stale_leases,
        leases_prune=lambda p: leases_mod.prune(p, leases_now),
        log=lambda line: tick._log(settings, line),
    )


def sweep(settings, *, apply: bool = False, now: datetime | None = None,
          deps=None, seams=None, source: str = "manual", audit: bool = True) -> dict:
    """One dead-subagent pass. `apply` reaps stale leases and kills tier-A
    orphans through kill._kill_one; without it nothing is touched. Returns the
    report dict; every pass appends one audit line to dead-agents.jsonl unless
    audit=False - the read-only pass `agentflow health` makes."""
    now = now or datetime.now()
    if seams is None:
        if deps is None:
            from agentflow_loop import deps as deps_mod
            deps = deps_mod.default(settings, None)
        seams = _default_seams(settings, deps, now)
    out = {"dead_in_progress": [], "ghosts": [], "orphans": [], "killed": [],
           "stalled_or_pressure": [], "live_ok": 0, "stale_pending": 0,
           "stale_leases": 0, "leases_dropped": 0, "pending_dropped": 0,
           "stale_employees": 0, "employees_dropped": 0,
           "superseded": 0, "errors": [], "applied": bool(apply)}
    try:
        records = list(seams.run_records() or [])
    except Exception as exc:                                            # noqa: BLE001
        out["errors"].append(f"run records unreadable: {exc}")
        records = []
    records, out["superseded"] = dead_agents_newest.split_newest(records)
    live, seen = [], set()
    for rec in records:
        pid = _pid_of(rec)
        key = (str(rec.get("repo") or "").lower(),
               str(rec.get("file") or "").lower(), pid)
        if pid <= 0 or key in seen:
            continue
        seen.add(key)
        label = f"{rec.get('repo')}/{rec.get('file')}"
        if seams.record_alive(rec):
            live.append(rec)
            continue
        d = seams.directive(str(rec.get("repo") or ""), str(rec.get("file") or ""))
        status = _status_of(d)
        if status == "In progress":
            out["dead_in_progress"].append(
                f"{label} (pid {pid} gone; beat's death policy owns the row)")
        elif seams.pid_alive(pid):
            # The pid number is alive but record_alive said no: a reused pid
            # or an unverified record past its bound. Report only - that
            # process is somebody else's now, killing it would be a guess.
            out["ghosts"].append(
                f"{label} (pid {pid} alive but is not the recorded run)")
    for dec in seams.evaluate(live):
        label = f"{dec.run.get('repo')}/{dec.run.get('file')}"
        pid = _pid_of(dec.run)
        if dec.tier == "A" and dec.kill:
            out["orphans"].append(f"{label} (pid {pid}: {dec.evidence})")
            if apply:
                try:
                    killed, reap, held = seams.kill_one(dec)
                    if held:
                        # Not a kill: the force half stayed holstered, so the
                        # process may still be running (as kill.sweep reads it).
                        out["stalled_or_pressure"].append(
                            f"{label} (pid {pid}): force kill held - the "
                            f"autosave is only a local commit")
                    else:
                        out["killed"].append(
                            killed + (f"; worktree {reap}" if reap else ""))
                except Exception as exc:                                # noqa: BLE001
                    out["errors"].append(f"{label}: kill failed: {exc}")
        elif dec.kill or dec.escalate:
            # Tier B/C/D: stalled-live needs [kill] enabled, ambiguous needs a
            # human, pressure triage is the sweep's - here they are a report.
            out["stalled_or_pressure"].append(
                f"{label}: tier {dec.tier} - {dec.evidence}")
        elif dec.tier == "ok":
            out["live_ok"] += 1
    try:
        lpath = seams.leases_path()
        stale = seams.leases_stale(lpath) or {}
        out["stale_pending"] = int(stale.get("pending") or 0)
        out["stale_leases"] = int(stale.get("leases") or 0)
        if apply and (out["stale_pending"] or out["stale_leases"]):
            res = seams.leases_prune(lpath) or {}
            out["pending_dropped"] = int(res.get("dropped_pending") or 0)
            out["leases_dropped"] = int(res.get("dropped_leases") or 0)
    except Exception as exc:                                            # noqa: BLE001
        out["errors"].append(f"leases: {exc}")
    try:
        from agentflow_loop import employees
        rows = employees.status_rows(settings.state_dir, seams.pid_alive)
        out["stale_employees"] = sum(1 for row in rows if not row.get("live"))
        if apply:
            out["employees_dropped"] = len(
                employees.prune_stale(settings.state_dir, seams.pid_alive))
    except Exception as exc:                                            # noqa: BLE001
        out["errors"].append(f"employees: {exc}")
    if audit:
        _audit(settings, out, now, seams, source)
    return out


def _audit(settings, out: dict, now: datetime, seams, source: str = "manual") -> None:
    """One JSONL line per sweep - bookkeeping, never fatal."""
    rec = {"ts": now.isoformat(timespec="seconds"),
           "applied": bool(out.get("applied")),
           "dead_in_progress": len(out.get("dead_in_progress") or []),
           "ghosts": len(out.get("ghosts") or []),
           "orphans": len(out.get("orphans") or []),
           "killed": len(out.get("killed") or []),
           "leases_dropped": out.get("leases_dropped") or 0,
           "superseded": out.get("superseded") or 0,
           "errors": len(out.get("errors") or []),
           "source": source}
    try:
        path = Path(settings.state_dir) / AUDIT_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(rec) + "\n")
    except OSError:
        pass
    if out.get("killed") or out.get("errors"):
        try:
            seams.log("dead-agents: " + json.dumps(rec))
        except Exception:                                               # noqa: BLE001
            pass
