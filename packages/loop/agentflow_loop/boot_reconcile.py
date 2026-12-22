"""Reconcile Devin run records a host shutdown left `running` forever.

D2 of the 2026-10-10 dead-agents slate: the OS takes every detached helper
of a run with it, so nobody moves the record out of `state: running` (gaps
A/B). A post-boot `tick.lock taken over` or a fresh `agentflow up` calls
run() once: every `running` record D1's running_record_alive calls not alive
is saved `lost-at-boot` (terminal - pulse's dead list picks it up), its
dispatch log gains the `[lost-at-boot] host restarted` marker the classifier
reads as a transient death (requeue once, existing policy), and a record
started inside CHECKPOINT_WITHIN gets dead_run_wip.checkpoint - a failed
push is recorded, never raised. One refusal gate first (G10): a last boot
that predates the record's last_activity cannot have killed the run - a
tick-lock takeover is not a reboot - so the "host shutdown/reboot" class is
refused and the record stays `running` for the watcher's own dead-pid
verdict. Idempotent; a liveness read that raised is "cannot tell" and leaves
the record untouched. Ends no process.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from types import SimpleNamespace

#: A record started inside this window gets its worktree WIP checkpointed too.
CHECKPOINT_WITHIN = timedelta(hours=24)


def _boot_time(now: datetime) -> datetime:
    """Last boot estimate: `now` minus GetTickCount64() ms. Fast Startup can
    leave this reading older than the true boot - a label, never a decision."""
    if os.name != "nt":
        return now
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        kernel32.GetTickCount64.restype = ctypes.c_ulonglong
        return now - timedelta(milliseconds=int(kernel32.GetTickCount64()))
    except Exception:                                                    # noqa: BLE001
        return now


def _seams() -> SimpleNamespace:
    """Real collaborators; tests inject a namespace with the same attrs."""
    from directive_queue_mcp import runner
    return SimpleNamespace(
        pid_check=runner.pid_alive, proc_started_of=runner._proc_started,
        last_runs=runner.last_runs, boot_time=_boot_time)


def _boot_predates_activity(record, boot: datetime) -> bool:
    """True only when the record's last_activity provably postdates the last
    boot - a boot before the last sign of life cannot have killed the run.
    An unreadable stamp cannot prove the boot wrong, so it keeps the mark."""
    try:
        activity = datetime.fromisoformat(
            str(getattr(record, "last_activity", None)))
        return boot < activity.replace(tzinfo=None)
    except (TypeError, ValueError):
        return False


def _guarded(fn, failures: list):
    """Record a liveness read's raise - the record then reads 'cannot tell'."""
    def call(*a, **k):
        try:
            return fn(*a, **k)
        except Exception as exc:                                        # noqa: BLE001
            failures.append(exc)
            raise
    return call


def _audit(settings, out: dict, now: datetime) -> None:
    """The result dict on the registered boot-reconcile ledger - append()
    stamps v+ts and never raises, so a failed write cannot stop a reconcile."""
    from agentflow_loop import ledgers
    ledgers.append(settings.state_dir, "boot-reconcile", out, now=now)


def run(settings, trigger: str, now: datetime | None = None, seams=None) -> dict:
    """Mark every stale `running` Devin record lost-at-boot; see the module doc."""
    now = now or datetime.now()
    out = {"trigger": trigger, "marked": [], "skipped": [],
           "checkpointed": [], "errors": []}
    try:
        from devin_cli_mcp import runs as devin_runs
        from agentflow_loop import dead_run_wip, liveness, liveness_running, tick
        sm = seams or _seams()
        records, rows = devin_runs.all_records(), sm.last_runs() or {}
    except Exception as exc:                                            # noqa: BLE001
        out["errors"].append(f"reconcile setup failed: {exc}")
        _audit(settings, out, now)
        return out
    try:
        boot_dt = sm.boot_time(now)
        boot_s = boot_dt.isoformat(timespec="seconds")
    except Exception:                                                   # noqa: BLE001
        boot_dt, boot_s = now, now.isoformat(timespec="seconds")
    # Every liveness read happens before any marker write: two stale records
    # on one row share its log, and the first mark's append would otherwise
    # read as a fresh log - the second record as alive.
    stale = []
    for record in records:
        if record.state != "running":
            continue
        row = rows.get((str(record.repo).lower(),
                        str(record.directive).lower())) or {}
        failures = []
        alive, _ = liveness_running.running_record_alive(
            record, now=now, minutes=tick.RUN_SILENT_MIN,
            pid_check=_guarded(sm.pid_check, failures),
            proc_started_of=_guarded(sm.proc_started_of, failures),
            log_fresh=_guarded(
                lambda: liveness.recently_active(
                    row.get("log"), record.repo, record.directive, now,
                    tick.RUN_SILENT_MIN), failures))
        if failures or alive:
            continue
        # G10: a boot that predates the run's last activity cannot have
        # killed it - the mark would be the mislabel a lock takeover left.
        if _boot_predates_activity(record, boot_dt):
            out["skipped"].append(
                {"session": record.session_id, "boot": boot_s,
                 "last_activity": str(record.last_activity)})
            continue
        stale.append((record, row.get("log")))
    for record, log_path in stale:
        record.state = "lost-at-boot"
        record.note = (f"host shutdown/reboot; last activity {record.last_activity}, "
                       f"found gone at {now.isoformat(timespec='seconds')} "
                       f"(boot {boot_s}, trigger {trigger})")
        try:
            devin_runs.save(record)
        except Exception as exc:                                        # noqa: BLE001
            out["errors"].append(f"{record.session_id}: save failed: {exc}")
            continue
        out["marked"].append(record.session_id)
        if log_path:
            try:
                with open(log_path, "a", encoding="utf-8") as handle:
                    handle.write(f"[lost-at-boot] host restarted; run "
                                 f"{record.session_id} pid {record.pid} gone "
                                 f"(last activity {record.last_activity})\n")
            except OSError as exc:
                out["errors"].append(f"{record.session_id}: log marker failed: {exc}")
        else:
            out["errors"].append(f"{record.session_id}: no dispatch log found")
        try:
            recent = now - datetime.fromisoformat(str(record.started)) < CHECKPOINT_WITHIN
        except (TypeError, ValueError):
            recent = False
        if recent:
            try:
                cp = dead_run_wip.checkpoint(
                    settings, record.repo, record.directive, record.branch,
                    now, seams=seams)
                out["checkpointed"].append(
                    {"session": record.session_id, "wip": cp.wip_branch,
                     "sha": cp.sha, "pushed": cp.pushed, "note": cp.note})
            except Exception as exc:                                    # noqa: BLE001
                out["errors"].append(f"{record.session_id}: checkpoint failed: {exc}")
    _audit(settings, out, now)
    return out
