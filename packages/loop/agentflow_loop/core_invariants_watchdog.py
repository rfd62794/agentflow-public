"""The core-invariants watchdog's cadence side (Core_Invariants_Watchdog_Directive
WP3/WP4): `run_once()` is the hook the independent watchdog task calls on
`[core] watchdog_interval_s`. The checks live in `agentflow_loop.core_invariants`;
this module owns everything they decide nothing about - the alert state machine,
the findings ledger, and the one narrow actuation.

One pass: every check runs, every finding appends to the
`"watchdog-findings.jsonl"` ledger under `<state_dir>` (registered in
ledgers.LEDGERS), the alert machine dedupes per condition
(once per condition, `alert_grace_passes` before the first page, an urgent
re-alert every `escalate_every_passes` further failures, auto-clear when the
condition resolves), and the restart pass fires last - restart authority reaches
ONLY a stale-heartbeat lane or the supervisor, and only after re-checking the
heartbeat (a beat that advanced since the decision is a progress signal, not a
dead lane) and the pid plus process start time (a recycled pid is a different
process, so a heartbeat record without `started` is alert-only). The watchdog
never relaunches - the lane's own scheduled task owns that - and never touches
anything else: every other finding is an alert carrying the fix command.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from agentflow_loop import core_invariants as ci
from agentflow_loop import shell_launcher

STATE_FILE = "watchdog-state.json"
FINDINGS_LEDGER = "watchdog-findings"
HEARTBEAT_FILE = "watchdog.heartbeat.json"      # what `core up` and `core status` read
LOCK_FILE = "watchdog.lock"                     # {pid, started}; one watchdog holds it
BEAT_EVERY_S = 60       # `core status` calls a beat stale at 180 s: beat at least this often
LOCK_SETTLE_S = 60      # an unreadable lock younger than this is a rival mid-write


def _beat(state_dir: Path, started) -> None:
    """Say who is watching, once a pass: the same pid and start-time shape a lane's heartbeat has."""
    state_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=state_dir, prefix=".watchdog-hb-", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump({"pid": os.getpid(), "proc_started": started,
                   "at": datetime.now(timezone.utc).isoformat()}, handle)
    os.replace(tmp, state_dir / HEARTBEAT_FILE)


def _state_path(state_dir) -> Path:
    return Path(state_dir) / STATE_FILE


def _load_state(state_dir) -> dict:
    rec = ci._read_json(_state_path(state_dir)) or {}
    return rec.get("conditions", {}) if isinstance(rec.get("conditions"), dict) else {}


def _load_restart_attempts(state_dir) -> dict:
    """target-key -> epoch seconds for the kill backoff, durable across watchdog restarts."""
    rec = ci._read_json(_state_path(state_dir)) or {}
    attempts = rec.get("restart_attempts", {})
    return attempts if isinstance(attempts, dict) else {}


def _save_state(state_dir, conditions: dict, restart_attempts: dict | None = None) -> None:
    path = _state_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"conditions": conditions,
               "restart_attempts": restart_attempts or {}}
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".wd-", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(payload))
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
            sender="agentflow-core-watchdog", category="alert",
            what=text), urgent=urgent)
    except Exception:                                            # noqa: BLE001
        pass


def run_once(settings, seams=None, notify=None, *, now_dt=None) -> list[ci.Finding]:
    """One watchdog pass: all six checks -> findings ledger -> dedupe/grace/
    escalate/auto-clear alerts -> the narrow restart pass. Returns the findings
    (the caller's report); the side effects live in the state dir."""
    seams = seams or ci.default_seams(settings)
    findings = ci.run_all(settings, seams)
    cfg = ci._cfg(settings)
    state_dir = Path(settings.state_dir)
    conditions = _load_state(state_dir)
    restart_attempts = _load_restart_attempts(state_dir)
    now = seams.now()
    grace = int(cfg["alert_grace_passes"])
    escalate_every = int(cfg["escalate_every_passes"])

    for finding in findings:
        if not finding.ok:
            _record(state_dir, {"condition": finding.key, "state": finding.state,
                                "text": finding.text, "fix": finding.fix}, now_dt)
        rec = conditions.get(finding.key, {"streak": 0, "alerted": False})
        if finding.ok:
            if rec.get("alerted"):
                _record(state_dir, {"condition": finding.key, "cleared": True,
                                    "text": f"{finding.key} cleared"}, now_dt)
                _notify(notify, f"core watchdog: {finding.key} cleared")
            conditions.pop(finding.key, None)
            continue
        rec["streak"] = int(rec.get("streak") or 0) + 1
        if not rec.get("alerted"):
            if rec["streak"] >= grace:
                _notify(notify, f"core watchdog: {finding.text}"
                                + (f" - fix: {finding.fix}" if finding.fix else ""))
                rec["alerted"] = True
                rec["escalated_at_streak"] = rec["streak"]
        elif rec["streak"] - int(rec.get("escalated_at_streak") or 0) >= escalate_every:
            _notify(notify, f"core watchdog ESCALATING (pass {rec['streak']}): "
                            f"{finding.text}", urgent=True)
            rec["escalated_at_streak"] = rec["streak"]
        conditions[finding.key] = rec

    _apply_restarts(findings, seams, state_dir, now_dt, notify,
                    cfg=cfg, restart_attempts=restart_attempts, now=now)
    _save_state(state_dir, conditions, restart_attempts)
    return findings


def _restart_target_key(restart: dict) -> str:
    """The process identity a backoff belongs to; a replacement pid/start time is a new target."""
    return (f"{restart['kind']}:{restart['name']}:{restart['pid']}:"
            f"{restart['started']}")


def _epoch(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _prune_restart_attempts(attempts: dict, now: float, backoff_s: float) -> None:
    """Drop malformed and expired backoff stamps in place, keeping watchdog-state.json bounded."""
    for key, value in list(attempts.items()):
        stamp = _epoch(value)
        if stamp is None or backoff_s <= 0 or now - stamp >= backoff_s:
            attempts.pop(key, None)


def _apply_restarts(findings, seams, state_dir, now_dt, notify, *, cfg=None,
                    restart_attempts=None, now=None) -> None:
    """WP4's narrow authority: kill a stale-heartbeat lane or the supervisor,
    ONLY after the heartbeat re-read shows no progress and the pid+start-time
    re-check proves the same process. Process actuation is opt-in
    (`[core] watchdog_kill`, default false), `watchdog_kill_dry_run` records the
    verified kill without sending it, and one target is acted on at most once per
    `watchdog_kill_backoff_s`. Never relaunch (the lane's own task owns that),
    never touch anything else."""
    cfg = cfg or ci.DEFAULTS
    attempts = restart_attempts if isinstance(restart_attempts, dict) else {}
    now = float(now if now is not None else time.time())
    backoff_s = float(cfg.get("watchdog_kill_backoff_s") or 0)
    kill_enabled = bool(cfg.get("watchdog_kill"))
    dry_run = bool(cfg.get("watchdog_kill_dry_run"))
    _prune_restart_attempts(attempts, now, backoff_s)

    for finding in findings:
        r = finding.restart
        if finding.ok or not r:
            continue
        name = f"{r['kind']} {r['name']}"
        fresh = seams.read_json(r["heartbeat"])
        if fresh and fresh.get("at") != r["at"]:
            _record(state_dir, {"condition": finding.key, "restart": "skipped",
                                "why": "heartbeat advanced - progress signal",
                                "name": r["name"]}, now_dt)
            continue
        if not seams.pid_alive(r["pid"], r["started"]):
            _record(state_dir, {"condition": finding.key, "restart": "skipped",
                                "why": "pid already gone - its task relaunches it",
                                "name": r["name"], "pid": r["pid"]}, now_dt)
            continue
        if not r.get("started"):
            _record(state_dir, {"condition": finding.key, "restart": "skipped",
                                "why": "no process start time recorded - cannot "
                                       "prove the pid is not reused",
                                "name": r["name"], "pid": r["pid"]}, now_dt)
            continue

        target = _restart_target_key(r)
        if not kill_enabled:
            _record(state_dir, {"condition": finding.key, "restart": "disabled",
                                "why": "[core] watchdog_kill = false",
                                "name": r["name"], "pid": r["pid"],
                                "target": target}, now_dt)
            continue
        last = _epoch(attempts.get(target))
        if backoff_s and last is not None and now - last < backoff_s:
            left = max(0, int(backoff_s - (now - last)))
            _record(state_dir, {"condition": finding.key, "restart": "skipped",
                                "why": f"kill backoff for this target ({left}s left)",
                                "name": r["name"], "pid": r["pid"],
                                "target": target}, now_dt)
            continue

        attempts[target] = now
        if dry_run:
            _record(state_dir, {"condition": finding.key, "restart": "dry-run",
                                "would_kill": True, "name": r["name"],
                                "pid": r["pid"], "target": target}, now_dt)
            _notify(notify,
                    f"core watchdog: dry-run - would kill stale {name} "
                    f"(pid {r['pid']}, heartbeat stale)",
                    urgent=True)
            continue
        try:
            killed = seams.kill_tree(int(r["pid"]))
        except Exception:                                        # noqa: BLE001
            killed = False
        _record(state_dir, {"condition": finding.key,
                            "restart": "killed" if killed else "kill-failed",
                            "name": r["name"], "pid": r["pid"],
                            "target": target}, now_dt)
        _notify(notify,
                f"core watchdog: killed stale {name} (pid {r['pid']}, heartbeat "
                "stale) - its task relaunches it"
                + ("" if killed else "; the kill call failed"),
                urgent=True)


def _claim_lock(state_dir: Path, started, process) -> int | None:
    """Take watchdog.lock exclusively (O_CREAT|O_EXCL). None when it is ours; else the pid
    of the live owner. Only a dead (or recycled-pid) owner's lock is reclaimed, and an
    unreadable one only once it is old - a young one is a rival between create and write."""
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
            if owner is None and age < LOCK_SETTLE_S:
                return -1
            if owner is not None and process.pid_alive(owner, since):
                return owner
            try:
                if state._read_lock(path) != (owner, since):
                    continue                # a rival reclaimed it while we decided: its lock, not ours to unlink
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


def _owns_lock(state_dir: Path) -> bool:
    """Does watchdog.lock still name this process? Only a missing file or another pid says no."""
    from agentflow_loop import state
    try:
        owner, _since = state._read_lock(state_dir / LOCK_FILE)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return owner is None or owner == os.getpid()


def serve(settings, seams=None, notify=None, process=None, sleep=None) -> int:
    """The resident loop the independent watchdog task runs: run_once on
    `[core] watchdog_interval_s`. One watchdog at a time: the loser of the exclusive
    watchdog.lock exits, and a watchdog whose lock stops naming it leaves rather than run
    beside its successor. The heartbeat is rewritten at least every BEAT_EVERY_S, also
    while resting between passes. A pass's own error logs to the findings ledger and the
    loop continues - the watchdog never dies on a broken seam."""
    from agentflow_loop import plugins
    sleep = sleep or time.sleep
    state_dir = Path(settings.state_dir)
    if process is None:
        from devin_cli_mcp import process
    other = ci._read_json(state_dir / HEARTBEAT_FILE) or {}
    pid = other.get("pid")
    if pid and pid != os.getpid() and process.pid_alive(pid, other.get("proc_started")):
        _record(state_dir, {"condition": "watchdog", "text": f"already running as pid {pid}; exiting"}, None)
        return 0
    started = process.process_started(os.getpid())
    holder = _claim_lock(state_dir, started, process)
    if holder is not None:
        _record(state_dir, {"condition": "watchdog",
                            "text": f"watchdog.lock is held by pid {holder}; exiting"}, None)
        return 0
    if notify is None:
        try:
            notify = plugins.build_notifier(settings)
        except Exception:                                        # noqa: BLE001
            notify = None
    interval = int(ci._cfg(settings)["watchdog_interval_s"])

    def beat() -> None:
        """One heartbeat; a failed write (disk full, a scanner holding the file) is logged, never fatal."""
        if not _owns_lock(state_dir):
            return
        try:
            _beat(state_dir, started)
        except OSError as exc:
            try:
                _record(state_dir, {"condition": "watchdog", "text": f"heartbeat write failed: {exc}"}, None)
            except Exception:                                    # noqa: BLE001
                pass

    try:
        while _owns_lock(state_dir):
            try:
                beat()
                with shell_launcher.beating(beat):               # a long pass keeps beating, to the 900 s ceiling
                    run_once(settings, seams=seams, notify=notify)
            except Exception as exc:                             # noqa: BLE001
                try:
                    _record(Path(settings.state_dir),
                            {"condition": "watchdog", "text": f"pass failed: {exc}"},
                            None)
                except Exception:                                # noqa: BLE001
                    pass
            left = float(interval)
            while left > 0 and _owns_lock(state_dir):
                step = min(float(BEAT_EVERY_S), left)
                sleep(step)
                left -= step
                if left > 0:
                    beat()
    finally:
        _release_lock(state_dir)
    return 0
