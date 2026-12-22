"""The independent watchdog (Independent_Watchdog_Directive): a small
standalone watcher of the watchers, deliberately OUTSIDE the pulse/tick tree
so a wedged pulse - which takes the in-pulse liveness reaper down with it -
is still seen, alerted on and, once proven wedged, killed so the "AgentFlow
Pulse" scheduled task relaunches it.

`agentflow watchdog` prints every check's finding read-only (no ledger, no
alerts, no restarts, no state writes). `agentflow watchdog --apply` is the
scheduled task's one-shot pass: an exclusive lock (a second firing, or a
manual --apply racing one, is a quiet no-op), a heartbeat write, then
checks -> the `independent-watchdog` ledger -> the alert state machine ->
the narrow restart pass.

The alert machine mirrors core_invariants_watchdog: alert once per condition
after `alert_grace_passes` failing passes, an urgent re-page every
`escalate_every_passes` further failures, auto-clear (and a cleared notice)
when the condition resolves.

Restart authority (Robert-approved, plan G11): the pulse process tree ONLY,
and only after `restart_wedge_passes` consecutive passes agree the pulse is
wedged - the newest progress signal older than `pulse_stale_s` AND no live
pulse worker whose own marks are inside that window. Progress signals are
exactly state-file mtimes (levels.json, pulse-phases.json, the tick log),
tick.heartbeat.json's beat_at and the process tree being alive; CPU is never
consulted. Before any kill the pid+proc_started identity is re-verified - a
process whose start time cannot be read is unproven and never killed. The
watchdog never relaunches (the task's every-minute firing owns that) and
never touches anything else: every other finding is an alert carrying the
fix. The checks are pure code - no LLM anywhere in the loop.

[watchdog] (permissive section): levels_stale_s, pulse_stale_s,
overseer_stale_s, dead_row_min, alert_grace_passes, escalate_every_passes,
restart_wedge_passes.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import core_invariants as ci
from agentflow_loop.independent_watchdog_checks import (  # noqa: F401 - re-exported
    _cursor_ages,
    _marks,
    _mtime,
    _task_key,
    check_dead_rows,
    check_hard_stops,
    check_levels,
    check_overseer,
    check_pulse_task,
    check_pulse_wedge,
    check_resources,
    check_tick,
    pulse_verdict,
)

STATE_FILE = "independent-watchdog-state.json"
FINDINGS_LEDGER = "independent-watchdog"
HEARTBEAT_FILE = "independent-watchdog.heartbeat.json"
LOCK_FILE = "independent-watchdog.lock"          # {pid, started}; one pass holds it
PULSE_TASK = "AgentFlow Pulse"                   # doctor.PULSE_TASK - the relauncher

DEFAULTS = {
    "levels_stale_s": 600,         # doctor.LEVELS_STALE_S: a pulse this quiet is
                                   # hung, not busy
    "pulse_stale_s": 900,          # no progress mark this old = wedge candidate;
                                   # a normal pass writes levels.json every minute
    "overseer_stale_s": 900,       # doctor.CLAUDE_HEARTBEAT_STALE_MIN (15 min)
    "dead_row_min": 10,            # plan G6: In progress with no live child
    "alert_grace_passes": 1,       # checks run every few minutes; page on first hit
    "escalate_every_passes": 10,   # after the first alert, re-page every N fails
    "restart_wedge_passes": 2,     # consecutive wedged passes before the kill
}


def _cfg(settings) -> dict:
    section = getattr(settings, "watchdog", None) or {}
    out = dict(DEFAULTS)
    for key in out:
        value = section.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)) and value >= 0:
            out[key] = type(out[key])(value)
    return out


# --- the checks live in independent_watchdog_checks; collect runs them ----------


def collect(settings, seams=None, *, state=None, task_history=True) -> list[ci.Finding]:
    """Every check -> Finding; each wrapped so a broken seam is a finding,
    never a dead pass. `task_history=False` keeps the pulse-task check from
    advancing the stored refusal streak (the read-only command's path)."""
    seams = seams or default_seams(settings)
    cfg = _cfg(settings)
    state = state if isinstance(state, dict) else {}
    now = float(seams.now())
    out = []

    def guard(key, fn):
        try:
            rows = fn()
        except Exception as exc:                                 # noqa: BLE001
            return [ci.Finding(key, False,
                               f"watchdog {key}: check itself failed ({exc})",
                               fix="the seam above it is broken - fix the "
                                   "watchdog, do not silence it")]
        return rows if isinstance(rows, list) else [rows]

    out += guard("pulse-wedged", lambda: check_pulse_wedge(settings, seams, cfg, state, now))
    out += guard("levels", lambda: check_levels(settings, seams, cfg, state, now))
    out += guard("tick", lambda: check_tick(settings, seams, cfg, state, now))
    out += guard("overseer", lambda: check_overseer(settings, seams, cfg, state, now))
    out += guard("dead", lambda: check_dead_rows(settings, seams, cfg, state, now))
    out += guard("hardstops", lambda: check_hard_stops(settings, seams, cfg, state, now))
    out += guard("task", lambda: check_pulse_task(settings, seams, cfg, state, now,
                                                  save=task_history))
    out += guard("resources", lambda: check_resources(settings, seams, cfg, state, now))
    return out


# --- state, ledger, notify --------------------------------------------------------


def _state_path(state_dir) -> Path:
    return Path(state_dir) / STATE_FILE


def _load_state(state_dir) -> dict:
    rec = ci._read_json(_state_path(state_dir)) or {}
    return {"conditions": rec.get("conditions", {}) if isinstance(rec.get("conditions"), dict) else {},
            "dead_rows": rec.get("dead_rows", {}) if isinstance(rec.get("dead_rows"), dict) else {}}


def _save_state(state_dir, wd_state: dict) -> None:
    path = _state_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".iw-", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(wd_state))
    os.replace(tmp, path)


def _record(state_dir, record: dict, now) -> None:
    from agentflow_loop import ledgers
    ledgers.append(state_dir, FINDINGS_LEDGER, record, now=now)


def _notify(notify, text: str, *, urgent: bool = False) -> None:
    if notify is None:
        return
    try:
        from agentflow_loop import messages
        messages.deliver(notify, messages.Message(
            sender="agentflow-watchdog", category="alert",
            what=text), urgent=urgent)
    except Exception:                                            # noqa: BLE001
        pass


# --- the pass ---------------------------------------------------------------------


def run_once(settings, seams=None, notify=None, *, now_dt=None) -> list[ci.Finding]:
    """One applying pass: checks -> findings ledger -> dedupe/grace/escalate/
    auto-clear -> the pulse-tree restart pass. The caller holds the lock."""
    seams = seams or default_seams(settings)
    cfg = _cfg(settings)
    state_dir = Path(settings.state_dir)
    wd_state = _load_state(state_dir)
    conditions = wd_state["conditions"]
    findings = collect(settings, seams, state=wd_state)
    grace = int(cfg["alert_grace_passes"])
    escalate_every = int(cfg["escalate_every_passes"])

    for finding in findings:
        if not finding.ok:
            _record(state_dir, {"condition": finding.key, "text": finding.text,
                                "fix": finding.fix}, now_dt)
        rec = conditions.get(finding.key, {"streak": 0, "alerted": False})
        if finding.ok:
            if rec.get("alerted"):
                _record(state_dir, {"condition": finding.key, "cleared": True,
                                    "text": f"{finding.key} cleared"}, now_dt)
                _notify(notify, f"watchdog: {finding.key} cleared")
            conditions.pop(finding.key, None)
            continue
        rec["streak"] = int(rec.get("streak") or 0) + 1
        if not rec.get("alerted"):
            if rec["streak"] >= grace:
                _notify(notify, f"watchdog: {finding.text}"
                                + (f" - fix: {finding.fix}" if finding.fix else ""))
                rec["alerted"] = True
                rec["escalated_at_streak"] = rec["streak"]
        elif rec["streak"] - int(rec.get("escalated_at_streak") or 0) >= escalate_every:
            _notify(notify, f"watchdog ESCALATING (pass {rec['streak']}): "
                            f"{finding.text}", urgent=True)
            rec["escalated_at_streak"] = rec["streak"]
        conditions[finding.key] = rec

    _apply_restarts(settings, findings, seams, cfg, conditions, state_dir,
                    now_dt, notify)
    _save_state(state_dir, wd_state)
    return findings


def _apply_restarts(settings, findings, seams, cfg, conditions, state_dir,
                    now_dt, notify) -> None:
    """The directive's one narrow authority: kill a proven-wedged pulse
    process tree, ONLY after restart_wedge_passes consecutive wedged
    verdicts, ONLY after re-checking the verdict (a mark that moved since the
    decision is progress, not a wedge) and re-proving each pid's start time
    (a record without one is never killed - a reused pid is a different
    process). Never relaunch - the AgentFlow Pulse task owns that."""
    need = int(cfg["restart_wedge_passes"])
    for finding in findings:
        r = finding.restart
        if finding.ok or not r:
            continue
        rec = conditions.get(finding.key, {})
        if int(rec.get("streak") or 0) < need:
            continue
        now = float(seams.now())
        verdict = pulse_verdict(settings, seams, cfg, now)
        if not verdict["wedged"]:
            _record(state_dir, {"condition": finding.key, "restart": "skipped",
                                "why": "a progress mark moved or the process "
                                       "left - progress signal, not a wedge"},
                    now_dt)
            continue
        # Roots only: kill_tree (/T) on a launcher-chain root takes every
        # descendant; a stale child whose parent is also in the tree dies with
        # it, and killing it again by itself would only double-log.
        live_pids = {p["pid"] for p in verdict["procs"]}
        roots = [p for p in verdict["stale_procs"] if p.get("ppid") not in live_pids]
        for proc in roots:
            pid, started = proc["pid"], proc.get("started")
            if not started:
                _record(state_dir, {"condition": finding.key,
                                    "restart": "skipped",
                                    "why": "no process start time - cannot "
                                           "prove the pid is not reused",
                                    "pid": pid}, now_dt)
                continue
            if not seams.pid_alive(pid, started):
                _record(state_dir, {"condition": finding.key,
                                    "restart": "skipped",
                                    "why": "pid already gone - its task "
                                           "relaunches it",
                                    "pid": pid}, now_dt)
                continue
            quiet = int(now - (proc.get("ref") or started))
            killed = seams.kill_tree(int(pid))
            _record(state_dir, {"condition": finding.key,
                                "restart": "killed" if killed else "kill-failed",
                                "pid": pid, "quiet_s": quiet}, now_dt)
            _notify(notify,
                    f"watchdog: killed wedged pulse pid {pid} (no progress "
                    f"{quiet}s) - '{PULSE_TASK}' relaunches it"
                    + ("" if killed else "; the kill call failed"),
                    urgent=True)


# --- the scheduled task's entry point ---------------------------------------------


def _beat(state_dir: Path, started) -> None:
    """Say who is watching, once a pass: the same pid+start-time shape a lane
    heartbeat carries."""
    state_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=state_dir, prefix=".iw-hb-", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump({"pid": os.getpid(), "proc_started": started,
                   "at": datetime.now(timezone.utc).isoformat()}, handle)
    os.replace(tmp, state_dir / HEARTBEAT_FILE)


def _claim_lock(state_dir: Path, started, process) -> int | None:
    """Take independent-watchdog.lock exclusively (O_CREAT|O_EXCL). None when it
    is ours; else the live owner's pid. Only a dead (or recycled-pid) owner's
    lock is reclaimed, and an unreadable one only once it is old - a young one
    is a rival between create and write."""
    from agentflow_loop import state
    path = state_dir / LOCK_FILE
    state_dir.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                owner, since = state._read_lock(path)
                age = time.time() - path.stat().st_mtime
            except OSError:
                return -1
            if owner == os.getpid():
                return None
            if owner is None and age < 60:
                return -1
            if owner is not None and process.pid_alive(owner, since):
                return owner
            try:
                if state._read_lock(path) != (owner, since):
                    continue
                path.unlink()
            except OSError:
                return -1
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"pid": os.getpid(), "started": started}, handle)
        return None
    return -1


def _release_lock(state_dir: Path) -> None:
    """Drop the lock, but only while it still names this process."""
    from agentflow_loop import state
    path = state_dir / LOCK_FILE
    try:
        if state._read_lock(path)[0] == os.getpid():
            path.unlink(missing_ok=True)
    except OSError:
        pass


def apply_once(settings, seams=None, notify=None, *, now_dt=None,
               process=None) -> list[ci.Finding]:
    """The 'AgentFlow Watchdog' task's pass: exclusive lock, one heartbeat,
    one applying pass. A live lock holder (a pass still running, or a manual
    --apply racing the firing) makes this firing a quiet no-op."""
    seams = seams or default_seams(settings)
    state_dir = Path(settings.state_dir)
    if process is None:
        from devin_cli_mcp import process
    started = process.process_started(os.getpid())
    holder = _claim_lock(state_dir, started, process)
    if holder is not None:
        _record(state_dir, {"condition": "watchdog",
                            "text": f"{LOCK_FILE} is held by pid {holder}; "
                                    "pass skipped"}, now_dt)
        return []
    if notify is None:
        try:
            from agentflow_loop import plugins
            notify = plugins.build_notifier(settings)
        except Exception:                                        # noqa: BLE001
            notify = None
    try:
        try:
            _beat(state_dir, started)
        except OSError:
            pass                            # a failed heartbeat write is never fatal
        return run_once(settings, seams, notify, now_dt=now_dt)
    finally:
        _release_lock(state_dir)


def once(settings, seams=None) -> list[ci.Finding]:
    """`agentflow watchdog`'s read path: every finding - no ledger, no alerts,
    no state writes, no restarts, and no advance of the pulse task's stored
    refusal streak."""
    seams = seams or default_seams(settings)
    return collect(settings, seams, state={}, task_history=False)


# --- default seams -----------------------------------------------------------------


def _stat_mtime(path) -> float | None:
    try:
        return Path(path).stat().st_mtime
    except OSError:
        return None


def _pulse_procs() -> list[dict]:
    """This install's live `agentflow pulse` beats under every launcher:
    `pythonw af_direct.py pulse` (the scheduled task - levels._loop_procs never
    sees it because it is not `-m agentflow_loop.cli`) or a module-invoked
    `pulse`. The resident `pulse --serve` supervisor is deliberately absent:
    it is long-lived and silent between passes by design (its liveness is the
    shell heartbeat, watched by the core watchdog - _loop_procs already never
    reaps it), and the pulse task would not relaunch it, so it is never a
    kill target here. `ppid` is kept so the kill pass can aim at tree roots
    only - `taskkill /T` on a root takes the whole af_direct launcher chain."""
    from agentflow_loop import doctor, levels
    try:
        rows = doctor.running_python_processes() or []
    except Exception:                                            # noqa: BLE001
        return []
    out = []
    for _exe, cmd, pid, ppid in rows:
        tokens = str(cmd).split()
        if "pulse" not in tokens or "--serve" in tokens:
            continue
        if not any("af_direct" in t or "agentflow_loop.cli" in t for t in tokens):
            continue
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            continue
        try:
            ppid = int(ppid)
        except (TypeError, ValueError):
            ppid = None
        out.append({"pid": pid, "ppid": ppid,
                    "started": levels._proc_started(pid),
                    "cmdline": str(cmd)})
    return out


def _scan():
    """The workspace scan _dead_dispatches wants: one memoized walk per pass."""
    from directive_queue_mcp import scanner
    return scanner.memoized_scan()


def _claude_age(settings, now_dt) -> float | None:
    from agentflow_loop import doctor
    return doctor._claude_heartbeat_age_s(settings, now=now_dt)


def _sessions(settings) -> dict:
    from agentflow_loop import overseer_entities
    return overseer_entities.sessions(Path(settings.state_dir))


def _cursor_path(name: str) -> Path:
    from directive_queue_mcp import mailbox_cursor
    return mailbox_cursor.cursor_path(name)


def _last_runs() -> dict:
    from directive_queue_mcp import runner
    return runner.last_runs()


def _ram_floor_gb(settings) -> float:
    from agentflow_loop import power
    return float(power.mode_limits(settings).min_free_ram_gb)


def _state_free_gb(settings) -> float | None:
    from agentflow_loop import disk_pressure
    return disk_pressure.state_free_gb(settings)


def _disk_floor_gb(settings) -> float:
    from agentflow_loop import disk_pressure
    return float(disk_pressure.config(settings)["critical_gb"])


def _free_ram_gb() -> float:
    from agentflow_loop import resources
    return resources.free_ram_gb()


def _task_info():
    from agentflow_loop import doctor
    return doctor._pulse_task_info


def default_seams(settings) -> SimpleNamespace:
    """The real seams: every fact read and every actuation, injectable by
    tests so no test touches a real process or file outside its tmp state_dir."""
    return SimpleNamespace(
        now=time.time,
        stat_mtime=_stat_mtime,
        read_json=ci._read_json,
        read_text=ci._read_text,
        pid_alive=ci._pid_alive,
        kill_tree=ci._kill_tree,
        pulse_procs=_pulse_procs,
        task_info=_task_info(),
        claude_age=lambda now_dt: _claude_age(settings, now_dt),
        sessions=lambda: _sessions(settings),
        cursor_path=_cursor_path,
        scan=_scan(),
        last_runs=_last_runs,
        free_ram_gb=_free_ram_gb,
        ram_floor_gb=lambda: _ram_floor_gb(settings),
        state_free_gb=lambda: _state_free_gb(settings),
        disk_floor_gb=lambda: _disk_floor_gb(settings),
    )
