"""Four check levels on one scheduler: the `AgentFlow Pulse` task runs every minute
and `run()` picks up whichever levels are due.

    liveness   ~2 min    scheduled servers running? watched ports answering?
    flow       ~3-5 min  the merged pulse (fetch, behind-upstream, dead dispatches),
                         then queue maintenance and a board snapshot
    attention  ~10 min   tell Robert what waits on him, at most once an hour
    full       ~30 min   spawn the existing tick, unchanged
    report     ~60 min   the daily harness report, once a day at/after report_hour_local

Each level is only as expensive as its cadence allows, and a failing level never
stops the others: `run()` logs the error, records it as the level's result, and
still schedules the level's next run.

State lives in `state_dir / "levels.json"`:

    {"next": {"<level>": "<iso datetime>"}, "last": {"<level>": "<iso it last ran>"},
     "ports": {"<label>": "up"|"down"},
     "tasks": {"<name>": "<last action iso>"}, "attention_sent": "<iso>",
     "report_sent_date": "<iso date>",
     "overseer": {<the beat's pace: fingerprint, escalate, quiet_streak, day,
                  beats_today, hour_beats, last_beat, review_fp>}}
"""

from __future__ import annotations

import copy
import json
import os
import random
import socket
import subprocess
import tempfile
import time
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_core.ports import Dispatcher
from agentflow_loop import accounts_stamp, board, bookkeeping, boot_reconcile, collective, controller_beat, flow_budget, flow_debt, flow_slices, games, handoff, hard_stop, inbox, inbox_janitor, live_checkout, mailbox_recycle, messages, overseer, overseer_driver, pacing, plugins, power, pulse, resources, specialists, tick_watchdog, update, watchdog_beat
from agentflow_loop.messages import Message
from agentflow_loop import state as st
from agentflow_loop import tick
from agentflow_loop.pulse_steps import queue as queue_step
from agentflow_loop.config import REPO_ROOT
from agentflow_loop.run_alive import run_alive

LEVELS = ("liveness", "flow", "attention", "full", "overseer", "controller",
          "cloud", "pipelines", "report")
STATE_FILE = "levels.json"
RESTART_GAP_MIN = 10           # a task liveness just started may still be starting

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
_DETACH = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
_BELOW_NORMAL = subprocess.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 0


def _load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    out = {"next": {}, "last": {}, "ports": {}, "tasks": {}, "attention_sent": None}
    # "overseer" is the beat's pace (overseer._pace): without it here the dedup
    # fingerprint and the day's beat count were dropped on every reload.
    if isinstance(data.get("overseer"), dict):
        out["overseer"] = dict(data["overseer"])
    # "pace" and "why" are the smart timers' (agentflow_loop.pacing): back-off streaks, the
    # runs seen live, and the reason each level got its next time (`agentflow pulse --why`).
    # "update" is update.run/devin_cli's debounce store: without it here,
    # devin_checked_at and the *_failed_at keys were dropped on every reload, so a
    # six-hour throttle behaved like a two-minute one (2026-09-25: ~70 devin
    # install retries/day).
    # "game" is the auto-gaming hysteresis (liveness): without it here the detection
    # hold-off clock reset on every reload and the doctor had no last-probe reading.
    # "held" is flow's last queue-maintenance hold list ([{key, reasons}]) - the
    # beat report reads it between flow passes.
    if isinstance(data.get("held"), list):
        out["held"] = list(data["held"])
    # "dirt" is the repo-dirt scan's last record (Repo_Dirt_Classifier) -
    # beat-report and doctor read it between scans; dropping it on reload
    # would flap the report whenever a pass skipped the step.
    if isinstance(data.get("dirt"), dict):
        out["dirt"] = dict(data["dirt"])
    # "hard_stops" is the level hard-stop ledger ({level: {streak, step, at}}) -
    # without it here a twice-hung level's streak dropped on every reload and the
    # doctor finding could never reach two. "skipped" is the still-running skip
    # ledger ({level: {count, first_at, last_at}}) - same deal: without it a
    # permanently-skipped level's count restarted at 1 on every reload.
    for key in ("pace", "why", "update", "game", "adaptive", "hard_stops", "skipped",
                "skipped_watch", "maintenance_deferred", "flow_budget",
                "mailbox_recycle", "mailbox_manager"):
        if isinstance(data.get(key), dict):
            out[key] = dict(data[key])
    for key in ("next", "last", "ports", "tasks"):
        if isinstance(data.get(key), dict):
            out[key] = dict(data[key])
    if isinstance(data.get("attention_sent"), str):
        out["attention_sent"] = data["attention_sent"]
    # "report_sent_date" is the report level's once-a-day gate: without it here every
    # reload forgot the day already ran and the pulse could re-publish the same report.
    if isinstance(data.get("report_sent_date"), str):
        out["report_sent_date"] = data["report_sent_date"]
    # "dispatch_skipped" is flow's record of the last queue-step skip
    # ({at, reason, mode, streak}) - beat_report prints it between passes, and
    # without it here the streak restarted at 1 on every reload.
    if isinstance(data.get("dispatch_skipped"), dict):
        out["dispatch_skipped"] = dict(data["dispatch_skipped"])
    return out


def _save(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(state, indent=2, sort_keys=True, default=str) + "\n")
    os.replace(tmp, path)


def _parse(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def due(settings, state: dict, now: datetime, seen: dict | None = None) -> list[str]:
    """Enabled levels whose next time has come (a level never run is due), in LEVELS order.
    With pacing on, a paced level is also due when something happened since it last ran."""
    enabled = set(settings.pulse.levels)
    ov = power.overlay(settings, now)
    if ov.levels is not None:
        enabled &= set(ov.levels)               # the power mode's overlay only ever tightens
    out = []
    for level in LEVELS:
        if level not in enabled:
            continue
        nxt = _parse(state.get("next", {}).get(level))
        if nxt is None or nxt <= now or (seen is not None and pacing.fresh(
                settings, state, level, seen.get("last_event"))):
            out.append(level)
    return out


def schedule(settings, state: dict, level: str, now: datetime, rand=random.uniform,
             seen: dict | None = None) -> None:
    """state["next"][level] = now + rand(lo, hi) minutes, from settings.pulse.<level>_minutes
    - except the overseer, whose interval adapts to its last beats (overseer.cadence).
    With `[pulse] pace = true` that interval is only the base: pacing.next_due moves it to
    what is in flight, or backs it off when nothing is. The reason lands in state["why"]."""
    if level == "overseer":
        base = overseer.cadence(settings, state)
    else:
        base = getattr(settings.pulse, f"{level}_minutes")
        base = power.pulse_interval(settings, level, base, now)  # under max, flow runs at lo
    nxt, why = pacing.next_due(settings, state, level, now, base, rand, seen)
    state.setdefault("next", {})[level] = nxt.isoformat()
    state.setdefault("why", {})[level] = why


#: level -> the worker its last pass spawned. Module-global because an
#: abandoned worker outlives the run() call that made it (the hard stop
#: abandons, never kills): a due level whose previous worker is still alive
#: is skipped and rescheduled, not stacked - identical scans piling up was
#: the self-reinforcing load behind the 2026-11-15 heat alert.
_LIVE_WORKERS: dict = {}


def _worker_alive(worker) -> bool:
    """True while a spawned worker is still running. `wait(0)` is the one
    probe every worker - a real _Worker or a test fake - shares."""
    try:
        return not worker.wait(0)
    except Exception:                                        # noqa: BLE001
        return False


def run(settings, now: datetime | None = None, *, seams=None) -> dict:
    """Run every due level; return {"ran": [...], "<level>": <that level's result>}.

    The pulse never waits on work that can wait: a tick.lock left by a hung or
    dead holder is taken over up front ([pulse] stale_lock_s), and a level that
    spends past its [pulse] level_budget_s stops at the next step boundary - the
    skipped steps resume on a later pass. A step that never returns is abandoned
    at its [pulse] level_hard_stop_s (hard_stop.run_level) so one hung level
    cannot starve the rest of the pulse - and a level whose abandoned worker is
    still alive is skipped outright rather than stacked with a twin. The
    2026-09-25 freeze was a lock outliving a stuck pulse process plus a precheck
    with no such budget; the 2026-10-08 stall was a 54-minute flow inside one
    watch call.
    """
    now = now or datetime.now()
    seams = seams or default_seams()
    path = settings.state_dir / STATE_FILE
    state = _load(path)
    out = {"ran": []}
    try:
        taken = tick_watchdog.take_hung_lock(
            settings, pid_alive=getattr(seams, "pid_alive", None))
        if taken:
            last = tick_watchdog.last_step_line(settings.state_dir)
            tick._log(settings, f"tick.lock taken over: {taken}"
                                + (f"; {last}" if last else ""))
            try:
                boot_reconcile.run(settings, "lock-takeover", now)
            except Exception as exc:                                    # noqa: BLE001
                tick._log(settings, f"boot reconcile failed: {exc}")
            removed = tick_watchdog.release_holder_claims(settings.state_dir)
            if removed:
                tick._log(settings, f"tick claims released: {removed}")
    except Exception as exc:                                        # noqa: BLE001
        tick._log(settings, f"stale-lock check failed: {exc}")
    try:
        # Stale dispatch-pending markers a killed _dispatch never retired:
        # roll back the ones still holding this install's own claim, drop the
        # rest - a bare In progress row must never hold a WIP slot (Dispatch_Atomic).
        from directive_queue_mcp import dispatch_txn
        rolled = dispatch_txn.sweep(settings.state_dir, now=now,
                                    workspace=settings.workspace)
        if rolled:
            tick._log(settings, f"dispatch sweep rolled back: {', '.join(rolled)}")
    except Exception as exc:                                        # noqa: BLE001
        tick._log(settings, f"dispatch sweep failed: {exc}")
    seen = None
    if getattr(settings.pulse, "pace", False):
        try:
            seen = pacing.observe(settings, state, now, seams)
        except Exception as exc:
            tick._log(settings, f"pacing observe failed: {exc}")
    budgets = getattr(settings.pulse, "level_budget_s", None) or {}
    hard_stops = getattr(settings.pulse, "level_hard_stop_s", None) or {}
    clock = getattr(seams, "monotonic", time.monotonic)
    spawn = getattr(seams, "spawn_level", None)
    for level in due(settings, state, now, seen):
        prev = _LIVE_WORKERS.get(level)
        if prev is not None:
            if _worker_alive(prev):
                # The last pass's worker never finished: spawning another
                # stacks identical work on a level that is already behind.
                # It still finishes on its own; this pass just reschedules.
                # The skip is NOT a hard stop - but it IS counted: a worker
                # that never returns would freeze the hard-stop streak at 1
                # and leave the level silently dead until restart, so
                # state["skipped"] feeds the doctor, the digest and the
                # notifier (hard_stop.SKIP_FINDING / ESCALATE_AT).
                tick._log(settings, f"level {level} still running, pass skipped")
                out[level] = {"skipped": "still running"}
                skips = state.get("skipped")
                if not isinstance(skips, dict):
                    skips = state["skipped"] = {}
                rec = skips.get(level)
                rec = rec if isinstance(rec, dict) else {}
                try:
                    count = int(rec.get("count") or 0) + 1
                except (TypeError, ValueError):
                    count = 1
                skips[level] = {"count": count,
                                "first_at": str(rec.get("first_at") or now.isoformat()),
                                "last_at": now.isoformat()}
                if count in hard_stop.ESCALATE_AT:
                    line = hard_stop.skip_escalation_line(level, skips[level])
                    try:
                        seams.notifier(settings).notify(line, urgent=True)
                    except Exception as exc:                        # noqa: BLE001
                        tick._log(settings, f"skip notify failed: {exc}")
                schedule(settings, state, level, now, seen=seen)
                out["ran"].append(level)
                try:
                    _save(path, state)
                except Exception as exc:                        # noqa: BLE001
                    tick._log(settings, f"levels.json save failed: {exc}")
                continue
            del _LIVE_WORKERS[level]
        skipped_map = state.get("skipped")
        if isinstance(skipped_map, dict):
            skipped_map.pop(level, None)     # it ran again: the skip count ends
        budget = _Budget(budgets.get(level))
        try:
            # The worker gets a snapshot, not the live dict: a level abandoned
            # by its hard stop keeps running, and a shared dict would let its
            # late writes tear a later _save ("dict changed size during
            # iteration") or persist stale scheduling values. On a normal
            # return the copy's changes merge back below; on a hard stop the
            # copy is discarded with the worker, so it touches nothing live.
            snapshot = copy.deepcopy(state)
        except Exception as exc:                                    # noqa: BLE001
            tick._log(settings, f"levels {level}: state snapshot failed: {exc}")
            snapshot = state
        try:
            outcome = hard_stop.run_level(
                lambda level=level, budget=budget, snap=snapshot:
                    _LEVELS[level](settings, snap, now, seams, budget),
                timeout_s=hard_stops.get(level), clock=clock, spawn=spawn,
                kill_grace_s=_step_kill_grace_s(settings))
            if level == "flow" and outcome is not None:
                # A hard-stopped worker's snapshot is discarded, so that case
                # must record into the live state. A returning worker merges
                # its snapshot back below, so that case records into the
                # snapshot instead - either way the pass lands exactly once.
                target = state if outcome.timed_out else snapshot
                try:
                    flow_budget.record_flow(
                        target, at=now, elapsed_s=outcome.elapsed_s,
                        steps=outcome.steps, hard_stopped=outcome.timed_out,
                        step=outcome.step)
                except Exception as exc:                            # noqa: BLE001
                    # a history write must never replace the level's own result
                    tick._log(settings, f"flow budget record failed: {exc}")
                if level == "flow" and outcome is not None and _slices_mode(settings) != "off":
                    # The single accounting point for the tail's skip debt and the
                    # watch step's p50: the step journal names what a pass reached
                    # even when it was hard-stopped and its snapshot discarded.
                    try:
                        marks = {name for name, _span in outcome.steps}
                        if _prologue_on(settings):
                            flow_debt.account_pass(target, marks, timed_out=outcome.timed_out)
                            missed = [s for s in flow_slices.PROLOGUE_STEPS
                                      if flow_slices.MARKS[s] not in marks]
                            if missed:
                                debt = flow_debt.tail_debt(target)
                                tick._log(settings, "flow slices: prologue not reached: "
                                          + ", ".join(f"{s} (debt x{debt.get(s, 0)})"
                                                      for s in missed))
                        for name, span in outcome.steps:
                            if name == "watch":
                                flow_slices.record_unit(target, "step:watch", span)
                    except Exception as exc:                        # noqa: BLE001
                        tick._log(settings, f"flow slices accounting failed: {exc}")
        except Exception as exc:                                    # noqa: BLE001
            tick._log(settings, f"levels {level} failed: {exc}")
            out[level] = {"error": str(exc)}
            outcome = None
        if outcome is not None and outcome.worker is not None:
            _LIVE_WORKERS[level] = outcome.worker     # the next pass stacks nothing on it
        if outcome is not None and outcome.timed_out:
            # The level never returned inside its hard stop: the daemon worker
            # is abandoned, the stop is logged and recorded, and the level is
            # scheduled like any other pass. Two in a row is a doctor finding
            # (hard_stop.doctor_checks reads state["hard_stops"]).
            step = outcome.step or "start"
            tick._log(settings, f"level {level} hard-stopped after "
                                f"{int(outcome.elapsed_s)}s at step {step}")
            if step.startswith("queue row "):
                # The stop landed while that row was being worked: if a
                # dispatch-pending marker for it survives, the kill fell
                # inside _dispatch - roll its claim back to Approved before
                # the phantom row can hold a WIP slot (Dispatch_Atomic).
                try:
                    from directive_queue_mcp import dispatch_txn
                    rolled = dispatch_txn.rollback_if_pending(
                        settings.state_dir, step.removeprefix("queue row ").strip(),
                        reason=f"{level} hard-stopped")
                    if rolled:
                        tick._log(settings, f"pending dispatch rolled back: {rolled}")
                except Exception as exc:                            # noqa: BLE001
                    tick._log(settings, f"pending-dispatch rollback failed: {exc}")
            out[level] = {"error": "hard-stopped", "step": step}
            streaks = state.setdefault("hard_stops", {})
            prev = streaks.get(level)
            try:
                streak = int(prev.get("streak") if isinstance(prev, dict) else 0) + 1
            except (TypeError, ValueError):
                streak = 1
            first_at = (str(prev.get("first_at")) if isinstance(prev, dict)
                        and prev.get("first_at") else now.isoformat())
            streaks[level] = {"streak": streak, "step": step,
                              "at": now.isoformat(), "first_at": first_at}
            if streak in hard_stop.ESCALATE_AT:
                # WP3: a repeat hang announces itself loudly at 3/12/48/288
                # instead of sitting in one doctor row for a month.
                line = hard_stop.escalation_line(level, streaks[level])
                try:
                    seams.notifier(settings).notify(line, urgent=True)
                except Exception as exc:                            # noqa: BLE001
                    tick._log(settings, f"hard-stop notify failed: {exc}")
        elif outcome is not None:
            if snapshot is not state:
                state.clear()
                state.update(snapshot)      # the returning worker's changes merge back
            if isinstance(state.get("hard_stops"), dict):
                state["hard_stops"].pop(level, None)   # it returned: streak resets
            if outcome.error is not None:
                if not isinstance(outcome.error, Exception):
                    raise outcome.error        # a worker BaseException still propagates
                tick._log(settings, f"levels {level} failed: {outcome.error}")
                out[level] = {"error": str(outcome.error)}
            else:
                out[level] = outcome.value
        if outcome is not None and outcome.elapsed_s > 10:
            slow = ", ".join(f"{name} {int(span)}s" for name, span
                             in sorted(outcome.steps, key=lambda kv: kv[1],
                                       reverse=True)[:2])
            tick._log(settings, f"level {level} took {int(outcome.elapsed_s)}s; "
                                f"slowest steps: {slow}")
        if budget.over():
            res = out.get(level)
            step = (res.get("overrun") or res.get("step")) \
                if isinstance(res, dict) else None
            tick._log(settings, f"level {level} overran {int(budget.elapsed())}s "
                                f"at step {step or 'end'}")
        schedule(settings, state, level, now, seen=seen)   # rescheduled whether it worked or not
        state.setdefault("last", {})[level] = now.isoformat()   # collective publishes this
        out["ran"].append(level)
        try:
            _save(path, state)
        except Exception as exc:                                    # noqa: BLE001
            # an abandoned worker may still be mutating `state` - a failed dump
            # must not take the remaining levels down with it
            tick._log(settings, f"levels.json save failed: {exc}")
    # The watchdog beat: proof this pulse ran, for the heartbeat service's external
    # liveness check. Opt-in via [watchdog_beat] enabled; emit() never raises
    # and caps its own POST (DNS included) at [watchdog_beat] timeout_s under
    # hard_stop, and the extra guard keeps a beat bug from altering the pulse.
    try:
        stops = state.get("hard_stops") if isinstance(state, dict) else None
        stops = stops if isinstance(stops, dict) else {}
        ran = len(out.get("ran", []))
        errors = sum(1 for k, v in out.items()
                     if k != "ran" and isinstance(v, dict) and v.get("error"))
        watchdog_beat.emit(
            settings,
            status="degraded" if (stops or errors) else "ok",
            detail=(f"pulse ran {ran} level(s)"
                    + (f", {errors} error(s)" if errors else "")
                    + (f", {len(stops)} hard stop(s)" if stops else "")),
            metrics={"levels_ran": ran, "level_errors": errors,
                     "hard_stops": len(stops)},
            log_fn=lambda m: tick._log(settings, m),
            spawn=getattr(seams, "spawn_step", None))
    except Exception:                                               # noqa: BLE001
        pass
    return out


def why(settings, now: datetime | None = None, *, seams=None) -> str:
    """`agentflow pulse --why`: each level's next time and its reason. Reads only - a copy of
    the state is observed, nothing is recorded or saved."""
    now = now or datetime.now()
    state = _load(settings.state_dir / STATE_FILE)
    seen = None
    if getattr(settings.pulse, "pace", False):
        seen = pacing.peek(settings, copy.deepcopy(state), now, seams or default_seams())
    return "\n".join(pacing.why_lines(settings, state, now, seen))


# --- the machine-touching defaults; tests replace this whole namespace ---------


def _task_state(name: str) -> str:
    try:
        r = hard_stop.run_process(["powershell", "-NoProfile", "-Command",
                                   f"(Get-ScheduledTask -TaskName '{name}').State"],
                                  timeout_s=30, text=True, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def _start_task(name: str) -> bool:
    try:
        r = hard_stop.run_process(["powershell", "-NoProfile", "-Command",
                                   f"Start-ScheduledTask -TaskName '{name}'"],
                                  timeout_s=60, text=True, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def _address(port: int | str) -> tuple[str, int]:
    """A [pulse] ports value as (host, port): a bare port is on 127.0.0.1."""
    if isinstance(port, str):
        host, _, num = port.rpartition(":")
        return host, int(num)
    return "127.0.0.1", int(port)


def _port_open(port: int | str) -> bool:
    try:
        with socket.create_connection(_address(port), timeout=2):
            return True
    except OSError:
        return False


def _spawn_tick(args: tuple[str, ...] = ("tick",)) -> subprocess.Popen:
    """A full tick detached from the pulse: it takes ~100 s and the next minute's
    pulse must not wait on it. `tick.run`'s own lock makes a second tick a no-op.

    Also the detached precheck/verify-lane worker launcher. Those workers can
    fan pytest out, so the detached root itself starts below normal rather than
    inheriting whatever class the pulse or an interactive parent happens to hold."""
    pythonw = REPO_ROOT / ".venv" / "Scripts" / "pythonw.exe"
    return subprocess.Popen([str(pythonw), "-m", "agentflow_loop.cli", *args],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, close_fds=True, cwd=REPO_ROOT,
                            creationflags=_NO_WINDOW | _DETACH | _BELOW_NORMAL)


def _proc_started(pid) -> float | None:
    try:
        from directive_queue_mcp.runner import _proc_started
        return _proc_started(int(pid))
    except Exception:                                                   # noqa: BLE001
        return None


def _loop_procs() -> list[dict]:
    """This install's live `agentflow_loop.cli` beats: [{"pid", "verb", "started"}].

    Only the `tick`/`pulse` verbs ever appear - the hung-beat reaper works this
    list, and a foreign process (a dispatch, another tool's python) is never ours
    to end.
    """
    from agentflow_loop import doctor
    try:
        rows = doctor.running_python_processes() or []
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    out = []
    for row in rows:
        try:
            _exe, cmd, pid, _ppid = row
            tokens = str(cmd).split()
            verb = tokens[tokens.index("agentflow_loop.cli") + 1]
            pid = int(pid)
        except (TypeError, ValueError, IndexError):
            continue
        if verb not in ("tick", "pulse"):
            continue
        if "--serve" in tokens:
            # The resident `pulse --serve` supervisor (and its venv shim) is long-lived by
            # design and silent between passes; its liveness is the shell heartbeat, watched
            # by the core watchdog - the quiet-beat reaper must never end it (it did, 6.5 h
            # after `core up`, 2026-12-01 23:07).
            continue
        try:
            ppid = int(_ppid)
        except (TypeError, ValueError):
            ppid = None
        out.append({"pid": pid, "verb": verb, "started": _proc_started(pid), "ppid": ppid})
    return out


def _terminate_proc(pid: int) -> bool:
    """End one hung beat process by pid. (os.kill as a liveness PROBE is unsafe on
    Windows - see state._pid_alive - but ending a hung process is its real job.)"""
    try:
        os.kill(int(pid), 9)
        return True
    except OSError:
        return False


def _family(proc: dict, procs: list) -> set:
    """The pids that count as THIS beat: its own plus every descendant among the
    listed beats. A scheduled tick is a launcher chain (run-hidden.pyw -> venv
    python -> the interpreter that actually runs the tick, each carrying
    `agentflow_loop.cli tick` in its command line) and only the innermost writes
    the heartbeat - judged alone, every wrapper looked silent from its own start
    and was ended at max_tick_age_s of wall age, killing the healthy tick below
    it (2026-12-04 01:27 and 02:58: "ended hung ... quiet 1875s" = the tick's
    age, while the tick had beaten two minutes earlier)."""
    try:
        root = int(proc.get("pid") or 0)
    except (TypeError, ValueError):
        return set()
    children: dict = {}
    for other in procs:
        try:
            children.setdefault(int(other.get("ppid")), []).append(int(other.get("pid")))
        except (TypeError, ValueError):
            continue
    family, todo = {root}, [root]
    while todo:
        for child in children.get(todo.pop(), ()):
            if child not in family:
                family.add(child)
                todo.append(child)
    return family


def _step_marks(settings, proc: dict, family=None) -> list:
    """Every epoch this beat is known to have crossed a step boundary at:
    tick.heartbeat.json's beat_at when the file names this pid (a `pulse`
    process writes the same file while its flow level's queue watchdog is
    active), plus - for a `pulse` verb, which leaves no heartbeat while the
    pulse watch runs - the phase-completion stamps in pulse-phases.json.
    [] when nothing on disk proves progress; the caller then has only the
    process's recorded start."""
    marks = []
    try:
        beat = tick_watchdog.read_heartbeat(settings.state_dir) or {}
        beat_pid = int(beat.get("pid") or 0)
        if beat_pid == int(proc.get("pid") or 0) or (family and beat_pid in family):
            marks.append(float(beat.get("beat_at")))
    except (TypeError, ValueError):
        pass
    if proc.get("verb") == "pulse":
        # The stamps carry no pid: only one at/after this process's own start can
        # be its progress; with no known start none can be told from a leftover.
        try:
            began = float(proc.get("started"))
        except (TypeError, ValueError):
            return marks
        marks.extend(v for v in pulse.load_phase_state(settings.state_dir).values()
                     if v >= began)
    return marks


def _max_tick_total_s(settings) -> float:
    """[pulse] max_tick_total_s: the absolute cap on a tick's age. 0/unset derives
    3 x tick_hard_budget_s (2 h by default); 0 hard budget means no cap."""
    pulse = getattr(settings, "pulse", None)
    try:
        explicit = float(getattr(pulse, "max_tick_total_s", 0) or 0)
        if explicit > 0:
            return explicit
        return 3.0 * float(getattr(pulse, "tick_hard_budget_s", 0) or 0)
    except (TypeError, ValueError):
        return 0.0


def _reap_hung(settings, now: datetime, seams) -> list:
    """End this install's hung `agentflow tick|pulse` processes: silent longer
    than [pulse] max_tick_age_s. A beat's silence is measured from its own
    last step heartbeat when one is on record (_step_marks), never earlier
    than its recorded start - a beat that is alive and stepping is never
    reaped for wall age alone, and a mark that predates the start is a
    leftover, not this process's progress. A process with no marks and an
    unreadable start is left alone, never guessed at. Pids ended."""
    procs_fn = getattr(seams, "loop_procs", None)
    term_fn = getattr(seams, "terminate_proc", None)
    try:
        max_age = float(getattr(settings.pulse, "max_tick_age_s", 0) or 0)
    except (TypeError, ValueError):
        max_age = 0.0
    if procs_fn is None or term_fn is None or max_age <= 0:
        return []
    me = os.getpid()
    now_ts = now.timestamp()
    killed = []
    procs = list(procs_fn() or [])
    total_cap = _max_tick_total_s(settings)
    for proc in procs:
        # The absolute cap, whatever the tick beats: a loop that notes progress
        # without making any must not hold tick.lock forever. Logged apart from
        # a hang so the two are never confused.
        try:
            age = now_ts - float(proc.get("started"))
        except (TypeError, ValueError):
            age = None
        if (total_cap and age is not None and age > total_cap and proc.get("verb") == "tick"
                and int(proc.get("pid") or 0) not in (0, me)):
            if term_fn(int(proc["pid"])):
                killed.append(int(proc["pid"]))
                tick._log(settings, f"liveness: ended over-age agentflow tick pid {proc['pid']} "
                                    f"(age {int(age)}s > cap {int(total_cap)}s)")
            continue
        try:
            pid = int(proc.get("pid") or 0)
            marks = _step_marks(settings, proc, _family(proc, procs))
            started = proc.get("started")
            if started is not None:
                marks.append(float(started))
            ref = max(marks) if marks else None
        except (TypeError, ValueError):
            continue
        if pid <= 0 or pid == me or ref is None or now_ts - ref <= max_age:
            continue
        if term_fn(pid):
            killed.append(pid)
            # The heartbeat the ended process left names WHERE it hung; the
            # pid check keeps a leftover beat from being misattributed to it.
            last = tick_watchdog.last_step_line(settings.state_dir, pid=pid)
            tick._log(settings, f"liveness: ended hung agentflow {proc.get('verb')} "
                                f"pid {pid} (quiet {int(now_ts - ref)}s "
                                f"> {int(max_age)}s)"
                                + (f"; {last}" if last else ""))
    return killed


class _Budget:
    """One level's wall-clock allowance ([pulse] level_budget_s), consulted at step
    boundaries. Monotonic; a non-positive limit never trips."""
    __slots__ = ("limit", "_t0", "_clock")

    def __init__(self, seconds, clock=time.monotonic):
        try:
            self.limit = float(seconds) if seconds else 0.0
        except (TypeError, ValueError):
            self.limit = 0.0
        self._clock = clock
        self._t0 = clock()

    def over(self) -> bool:
        return self.limit > 0 and self._clock() - self._t0 >= self.limit

    def elapsed(self) -> float:
        return self._clock() - self._t0


def _overrun(budget, out: dict, step: str):
    """out (marked with the step it stopped at) when the level's budget is spent."""
    tick_watchdog.note_step(step)
    if budget is not None and budget.over():
        out["overrun"] = step
        return out
    return None


def _hardware_sample_entry(settings, now):
    """The attention level's hardware hook through the real seams - lazy import
    so a non-Windows install (or a test namespace without it) never loads the
    readers. After the sample the alerts pass folds every new ledger row into
    the debounce state, mails held findings and applies the rest policy; a
    failure there never masks the sample's own result."""
    from agentflow_loop import hardware_health
    row = hardware_health.maybe_sample(settings, now)
    try:
        from agentflow_loop import disk_report
        disk_report.maybe_sample(settings, now)
    except Exception as exc:                                        # noqa: BLE001
        tick._log(settings, f"disk sample failed: {exc}")
    try:
        from agentflow_loop import hardware_alerts
        hardware_alerts.evaluate(settings, now)
    except Exception as exc:                                        # noqa: BLE001
        tick._log(settings, f"hardware alerts failed: {exc}")
    return row


def _deps(settings) -> SimpleNamespace:
    from agentflow_loop import deps as deps_mod
    deps = deps_mod.default(settings, plugins.build(settings.ledger, settings))
    raw_directives = deps.directives
    deps.directives = lambda: [x for x in raw_directives()
                               if getattr(x, "repo", None) not in settings.protected]
    return deps


def _low_ram_watch(settings):
    from agentflow_loop import reclaim_auto
    return reclaim_auto.watch(settings)


def default_seams() -> SimpleNamespace:
    # collective.default_seams() contributes git (input-capable, for status plumbing),
    # task_state, scan, last_runs, pid_alive, push and budget_lines.
    base = dict(vars(collective.default_seams()))
    base.update(
        task_state=_task_state, start_task=_start_task, port_open=_port_open,
        spawn_tick=_spawn_tick, deps=_deps,
        spawn_cloud_watch=lambda: _spawn_tick(("cloud-watch",)),
        spawn_pipelines=lambda: _spawn_tick(("pipeline", "run")),
        notifier=lambda settings: plugins.build_notifier(settings),
        enough_ram=resources.enough_ram, snapshot=board.snapshot,
        game_active=games.game_active,
        free_ram=resources.free_ram_gb, cpu_pct=resources.cpu_load_pct,
        spawn_overseer=overseer.spawn_overseer,
        loop_procs=_loop_procs, terminate_proc=_terminate_proc,
        watch=lambda settings, notifier: pulse.run(
            settings, notifier=notifier,
            budget_s=(getattr(settings.pulse, "watch_budget_s", 0) or None)),
        exists=update.exists, uv_sync=update.uv_sync,
        stop_task=update.stop_task, task_started=update.task_started,
        devin=update.devin, ps=update.ps,
        hardware_sample=_hardware_sample_entry,
        low_ram_watch=_low_ram_watch)
    return SimpleNamespace(**base)


class _QuietBehind:
    """Drops the behind/even-with-upstream lines from a pulse report; passes the rest."""

    def __init__(self, notifier):
        self.notifier = notifier

    @staticmethod
    def _noise(line: str) -> bool:
        return (" behind " in line and "/main" in line) or "even with" in line

    def notify(self, text: str, urgent: bool = False, message: Message | None = None) -> str:
        if message is not None:
            keep = [ln for ln in str(message.affects).splitlines() if not self._noise(ln)]
            if not keep:
                return "sent"
            return messages.deliver(self.notifier.notify,
                                    replace(message, affects="\n".join(keep)), urgent=urgent)
        keep = [ln for ln in text.splitlines() if not self._noise(ln)]
        if not keep:
            return "sent"          # nothing left to say; count it as delivered so it isn't retried
        return self.notifier.notify("\n".join(keep), urgent=urgent)


def _notify_fn(notifier):
    def notify_fn(text: str, urgent: bool = False, message: Message | None = None) -> str:
        if message is not None:
            return messages.deliver(notifier.notify, message, urgent=urgent)
        return notifier.notify(text, urgent=urgent)
    return notify_fn


# --- the levels ------------------------------------------------------------------


def liveness(settings, state: dict, now: datetime, seams, budget=None) -> dict:
    """Scheduled servers running? Watched ports answering? Reports, never restarts a port.

    The hung-beat reaper runs FIRST ([pulse] max_tick_age_s, measured from each
    beat's own step heartbeat): a stuck tick/pulse holds tick.lock against
    every level, and the update block's 120s hard stops used to sit ahead of
    the sweep and starve it, so hung beats outlived the bound. With
    `[pulse] auto_update` on it then fast-forwards `main` and bounces the
    servers onto the new code (update.run, recorded under "update"), recycles
    the mailbox task (mailbox_recycle.run, under "mailbox_recycle") and keeps
    the devin CLI binary itself current (update.devin_cli, under "devin_cli") -
    each behind a note_step boundary so a hard stop inside one names the step.
    """
    out = {"started": [], "down": [], "back": []}
    if _overrun(budget, out, "hung sweep"):
        return out
    try:
        killed = _reap_hung(settings, now, seams)
        if killed:
            out["terminated"] = killed
    except Exception as exc:                                        # noqa: BLE001
        tick._log(settings, f"hung-beat sweep failed: {exc}")
    watch = getattr(seams, "low_ram_watch", None)
    if watch is not None:
        tick_watchdog.note_step("low_ram_watch")
        try:
            low_ram = watch(settings)
        except Exception as exc:                                    # noqa: BLE001
            tick._log(settings, f"low_ram_watch failed: {exc}")
        else:
            if low_ram is not None:
                out["low_ram_watch"] = {"before": low_ram.before,
                                        "after": low_ram.after}
                tick._log(settings, "low_ram_watch: "
                                    f"before {low_ram.before} GB free, "
                                    f"after {low_ram.after} GB free")
    if settings.pulse.auto_update:
        upd = SimpleNamespace(**{**vars(seams),
                                 "notify": _notify_fn(seams.notifier(settings))})
        tick_watchdog.note_step("update")
        out["update"] = update.run(settings, state, now, upd)
        tick_watchdog.note_step("mailbox_recycle")
        out["mailbox_recycle"] = mailbox_recycle.run(settings, state, now, upd)
        tick_watchdog.note_step("devin_cli")
        out["devin_cli"] = update.devin_cli(settings, state, now, upd)
    tasks = state.setdefault("tasks", {})
    for name in settings.pulse.tasks:
        if _overrun(budget, out, "tasks"):
            return out
        if seams.task_state(name) != "Ready":
            continue                              # Running: nothing; Disabled: Robert's choice
        last = _parse(tasks.get(name))
        if last is not None and now - last < timedelta(minutes=RESTART_GAP_MIN):
            continue
        ok = seams.start_task(name)
        tasks[name] = now.isoformat()
        if ok:
            out["started"].append(name)
        tick._log(settings, f"liveness: {name} was Ready; Start-ScheduledTask {'ok' if ok else 'failed'}")

    ports = state.setdefault("ports", {})
    notifier = None
    for label, port in settings.pulse.ports:
        if _overrun(budget, out, "ports"):
            return out
        addr = "%s:%d" % _address(port)
        was = ports.get(label)
        ports[label] = "up" if seams.port_open(port) else "down"
        if was is None or was == ports[label]:
            continue                              # first sighting is recorded silently
        if notifier is None:
            notifier = seams.notifier(settings)
        if ports[label] == "down":
            messages.deliver(notifier.notify, Message(
                sender=messages.sender_of(settings), category="alert",
                what=f"{label} is down",
                affects=f"nothing answers on {addr} - {label} is unreachable",
                reply="liveness only watches; the fix is the server behind the port"))
            out["down"].append(label)
        else:
            messages.deliver(notifier.notify, Message(
                sender=messages.sender_of(settings), category="fyi",
                what=f"{label} is back",
                affects=f"{addr} answers again"))
            out["back"].append(label)

    # Auto-gaming (opt-in via [power] auto_gaming): the state machine lives in
    # power.auto_game_step - the detection dwell, the human-record guard (a game
    # may replace `max`, nothing else a human set) and the restore to normal.
    # liveness only probes the machine, steps it, and logs the lines it returns.
    if bool((getattr(settings, "power", None) or {}).get("auto_gaming", False)):
        active, reason = seams.game_active(settings)
        for line in power.auto_game_step(settings, state, active, reason, now):
            tick._log(settings, line)

    # Adaptive power rides the same liveness tick. The step itself checks the
    # recorded mode before evaluating either probe, so a non-adaptive install
    # never pays the CPU sample cost and a human-set mode is never resurrected.
    # A corrupted adaptive record or state key is logged, never fatal: the mode
    # line below and the rest of the tick still run.
    try:
        for line in power.adaptive_step(
                settings, state,
                getattr(seams, "free_ram", resources.free_ram_gb),
                getattr(seams, "cpu_pct", resources.cpu_load_pct), now):
            tick._log(settings, line)
    except Exception as exc:
        tick._log(settings, f"liveness: adaptive power step failed: {exc}")

    mode = power.current(settings, now)
    if mode != "normal":
        # liveness is the one level still running under `low`, so its line is how
        # the dimmed state stays visible in the tick log every couple of minutes
        tick._log(settings, f"liveness: power={mode}")
    return out


def _publish_collective(settings, now: datetime, seams, out: dict) -> dict:
    """The flow level's last step: publish this install's status document (spec C1).

    The publish is itself hard-stop bounded ([collective] publish_budget_s): the
    early return paths run before tick_watchdog exists, so this bound is the only
    one they have. A timeout abandons the worker and hard_stop reaps its child
    process trees after the configured grace. A publish failure is a result,
    not a crash - the rest of the level still stands.
    """
    tick_watchdog.note_step("collective publish")
    if not (getattr(settings, "collective", None) or {}).get("enabled"):
        return out
    timeout = _publish_budget_s(settings)

    def call():
        return collective.publish_if_changed(settings, now, seams)

    try:
        outcome = hard_stop.run_level(
            call, timeout_s=timeout, clock=getattr(seams, "monotonic", time.monotonic),
            spawn=getattr(seams, "spawn_step", None),
            kill_grace_s=_step_kill_grace_s(settings))
    except Exception as exc:                                        # noqa: BLE001
        tick._log(settings, f"collective failed: {exc}")
        out["collective"] = {"error": str(exc)}
        return out
    if outcome.timed_out:
        where = outcome.step if outcome.step not in (None, "start") else "collective publish"
        tick._log(settings, f"collective publish over its {timeout:.0f}s budget "
                            f"at {where} - abandoned")
        out["collective"] = {"error": f"over {timeout:.0f}s at {where} - abandoned"}
    elif outcome.error is not None:
        # run_level boxes BaseException: KeyboardInterrupt/SystemExit (and the
        # level's own stall) propagate exactly as the inline call did, so the
        # enclosing hard stop still names 'collective publish'; ordinary errors
        # stay a result, not a crash.
        if not isinstance(outcome.error, Exception):
            raise outcome.error
        tick._log(settings, f"collective failed: {outcome.error}")
        out["collective"] = {"error": str(outcome.error)}
    else:
        out["collective"] = outcome.value
    return out


def _mailbox_hello_on(settings) -> bool:
    try:
        from directive_queue_mcp import mailbox_client
        block = mailbox_client.config_block({"AGENTFLOW_CONFIG": str(getattr(settings, "source", ""))})
        return block.get("hello") is True
    except Exception:                                                    # noqa: BLE001
        return False


def _record_dispatch_skip(state: dict, reason: str, mode: str, now: datetime) -> None:
    """Stamp state["dispatch_skipped"] for a queue-step skip (pipeline-v2 D2 §3.E).

    Every gate that keeps flow's queue maintenance from running records the same
    shape: {"at", "reason", "mode", "streak"}. The streak counts consecutive
    passes skipped for the SAME reason - a new reason restarts at 1 - so a beat
    report can say "x7" instead of an operator having to infer it. A pass that
    reaches queue_maintenance with dispatch_ok=True pops the key instead.
    """
    streak = 1
    prev = state.get("dispatch_skipped")
    if isinstance(prev, dict) and prev.get("reason") == reason:
        try:
            streak = int(prev.get("streak") or 0) + 1
        except (TypeError, ValueError):
            streak = 1
    state["dispatch_skipped"] = {"at": now.isoformat(), "reason": reason,
                                 "mode": mode, "streak": streak}


def _ff_only_self_heal(settings, seams, behind: int, mode: str) -> str | None:
    """Gate-1 self-heal at power full/max: get the live checkout back to
    canonical main so this pass's queue step sees current queue state.

    None on success; the refusal reason otherwise. Only ever fast-forwards:
    the checkout must already be ON main with a clean tree, and the merge is
    `merge --ff-only <canonical>/main` through the same seams.git update.run uses -
    the ONE existing writer of main (Live_Checkout_Guard). Never reset,
    checkout, pull, or force: a refused merge is information, not an obstacle.
    """
    git = getattr(seams, "git", None)
    if git is None:
        return "no git seam"
    code, branch = git(REPO_ROOT, "rev-parse", "--abbrev-ref", "HEAD")
    if code != 0 or branch.strip() != "main":
        return f"HEAD is {branch.strip() or 'detached'}, not main"
    # Tracked changes only: untracked files (an overseer's notes, autofix
    # drafts) never stop a fast-forward - git itself refuses the one real
    # hazard, an untracked path the incoming commits add, and we name it first.
    code, dirty = git(REPO_ROOT, "status", "--porcelain", "--untracked-files=no")
    if code != 0:
        return f"git status failed: {dirty.strip() or f'exit {code}'}"
    if dirty.strip():
        return "checkout is dirty"
    # The canonical remote's main, never a literal origin/main: on the Tower
    # origin is the diverged fork (2026-12-03, update.canonical_remote).
    canon = update.canonical_remote(settings, REPO_ROOT, seams)
    if canon is None:
        return "no canonical remote resolved"
    clash = live_checkout.collisions(git, REPO_ROOT, f"{canon}/main")
    if clash:
        return "untracked file(s) would be overwritten: " + ", ".join(clash[:5]) + (
            f" (+{len(clash) - 5} more)" if len(clash) > 5 else "")
    code, out = git(REPO_ROOT, "merge", "--ff-only", f"{canon}/main")
    if code != 0:
        return (out or f"exit {code}").strip()
    tick._log(settings,
              f"flow: fast-forwarded main {behind} commit(s) to dispatch at power {mode}")
    return None


# A flow pass's drain budget. drain_inbox only checks it BEFORE starting each
# headless review (a review in flight is never killed, ~65-95 s each), so the
# pass costs at most budget + one review. 240 s let 3 reviews run inline and,
# ahead of watch (~65-130 s) and the queue push (~55 s), blew flow's 300 s hard
# stop three beats running at 'janitor pass' (2026-11-16 22:39-22:57; dispatch
# skipped 'watch step did not complete'). 45 s admits exactly one review
# (<= ~150 s worst case); the rest drain on later beats.
INBOX_INTAKE_BUDGET_S = 45.0


def _inbox_intake(settings, now: datetime, seams, notify_fn) -> dict:
    """The pipeline's work-intake, run ahead of the expensive watch/doctor steps
    so a flow hard-stop can never starve it (Inbox_Drain_Starvation, 2026-11-16:
    21 triggers sat ~14 h behind a stale_worktrees hang). Finishes provably-stale
    queue triggers, then drains eligible pending ones under a tightened budget.
    Lock-gated like the tick's queue lane - a live tick drains on its own."""
    if not inbox.pending(settings.inbox):
        return {"pending": 0}
    stale_lock_s = getattr(settings.pulse, "stale_lock_s", None) or 900
    if tick_watchdog.holder_progressing(
            settings, pid_alive=getattr(seams, "pid_alive", None)) or \
            not st.acquire_lock(settings.lock_file, stale_after_s=stale_lock_s):
        return {"skipped": "another tick is running"}
    try:
        claude_ok, _ = tick.budget_gates(settings, now, notify_fn)
        if not claude_ok:
            return {"skipped": "claude paused"}
        deps = seams.deps(settings)
        tick_state = st.load(settings.state_file)
        from agentflow_loop.pulse_steps import _resident_alive
        from agentflow_loop.pulse_steps.pacing import FALLBACK_AFTER_MIN
        stale = inbox_janitor.sweep(settings, deps.directives(), tick_state, now,
                                    min_age_min=FALLBACK_AFTER_MIN)
        headless, _clean_runs, _ = tick.run_step(
            "drain_inbox", settings, deps, tick_state, now, notify_fn,
            True, _resident_alive(settings, now), True,
            budget_s=INBOX_INTAKE_BUDGET_S)
        st.save(tick_state, settings.state_file)
        return {"stale": stale, "headless": headless}
    finally:
        st.release_lock(settings.lock_file)


#: The flow level's tier-2 (best-effort) steps and each one's own bound in
#: seconds (Pulse_Tiered_Scheduler). A step past its bound is abandoned through
#: hard_stop.run_level and named on the level result under "skipped_tier2" -
#: the expensive optional work (the 2026-11-15/16 stalls: doctor: ledgers ~256s,
#: bookkeeping ~299s, stale_worktrees hangs) can no longer eat the level or
#: starve the tier-1 steps. All bounds sit well under flow's 300s hard stop so
#: the tail's reserve logic, not the level hard stop, is the backstop.
FLOW_STEP_BUDGET_S = {
    "watch": 240.0,
    "mailbox hello": 30.0,
    "mail peek": 30.0,
    "power remote": 45.0,
    "alert triage": 90.0,
    "specialists": 120.0,
    "free lane": 120.0,
    "dirt watch": 60.0,
}

#: Wall-clock room tier-2 stops starting steps inside of, measured back from
#: the level's hard stop - the locked queue lane must always get its turn.
_FLOW_TAIL_RESERVE_S = 60.0

#: The watch step's tail room on top of [pulse] watch_budget_s: notify +
#: summary + file saves after the last phase yields. The cooperative budget
#: yields the pass at watch_budget_s; the step bound only cuts a watch that
#: ignored it (a hang the phase boundaries cannot see). The bound keeps
#: FLOW_STEP_BUDGET_S["watch"] as its floor: behind/peer_events are not
#: cooperative - they always run - so a bound under the old 240s could cut a
#: healthy watch and close the dispatch lane on missing freshness evidence
#: (the review's should-fix #3). watch_budget_s is the soft budget, 240s the
#: hard bound a bigger configured budget can still push past.
_WATCH_STEP_SLACK_S = 30.0

#: One collective publish is normally seconds; two slow 120s remote pushes are
#: the tail. [collective] publish_budget_s overrides this default.
_DEFAULT_PUBLISH_BUDGET_S = 120.0

#: Room the post-maintenance tail (review_pr, judgment, snapshot, the
#: collective publish) keeps inside flow's level_hard_stop_s: the locked
#: queue lane's row share is computed back from the same hard stop the
#: tier-2 clamp reads, so a loaded box defers rows instead of dying mid-list.
_FLOW_MAINT_RESERVE_S = 45.0

#: The review_pr tail's own allowance: cooperative inside the step, plus ten
#: seconds of run_level slack because one gh call may already be inside its own
#: 30s timeout when the cooperative deadline fires.
_REVIEW_PR_BOUND_S = 30.0

#: Fraction of flow's hard stop past which the post-maintenance review_pr pass
#: is owed to the next flow rather than started inside this one's tail.
_REVIEW_PR_SKIP_FRACTION = 0.70

#: tier-2 step -> the worker its last pass spawned, for the same anti-pileup
#: rule _LIVE_WORKERS applies at level granularity: a step whose abandoned
#: worker is still alive is skipped, never stacked.
_LIVE_STEPS: dict = {}


def _flow_hard_stop_s(settings) -> float | None:
    """flow's own level_hard_stop_s, or None when unconfigured (no reserve clamp)."""
    try:
        val = (getattr(settings.pulse, "level_hard_stop_s", None) or {}).get("flow")
        return float(val) if val else None
    except (TypeError, ValueError):
        return None


def _watch_hard_stop_s(settings) -> float:
    """The watch step's run_level bound: [pulse] watch_budget_s of cooperative
    work plus _WATCH_STEP_SLACK_S for its tail - but never below
    FLOW_STEP_BUDGET_S["watch"], the old unbounded-watch bound: the mandatory
    phases (behind, peer_events) do not yield, so a bound tighter than that
    could cut a healthy pass and close the dispatch lane where it stayed open
    before. A 0/unreadable knob is the floor alone."""
    try:
        coop = float(getattr(settings.pulse, "watch_budget_s", 0.0) or 0.0)
    except (TypeError, ValueError):
        coop = 0.0
    if coop <= 0:
        return FLOW_STEP_BUDGET_S["watch"]
    return max(FLOW_STEP_BUDGET_S["watch"], coop + _WATCH_STEP_SLACK_S)


def _step_kill_grace_s(settings) -> float:
    """[pulse] step_kill_grace_s as a non-negative float; unreadable/missing is
    the schema default, never an accidental no-grace kill."""
    try:
        value = float(getattr(settings.pulse, "step_kill_grace_s",
                              hard_stop.DEFAULT_STEP_KILL_GRACE_S))
        return max(0.0, value)
    except (TypeError, ValueError):
        return float(hard_stop.DEFAULT_STEP_KILL_GRACE_S)


def _publish_budget_s(settings) -> float:
    """[collective] publish_budget_s, preferring the raw table's explicit key
    and falling back to the flattened Settings field/default."""
    value = (getattr(settings, "collective", None) or {}).get("publish_budget_s")
    if value is None:
        value = getattr(settings, "collective_publish_budget_s", _DEFAULT_PUBLISH_BUDGET_S)
    try:
        value = float(value)
    except (TypeError, ValueError):
        return _DEFAULT_PUBLISH_BUDGET_S
    return value if value > 0 else _DEFAULT_PUBLISH_BUDGET_S


def _slices_mode(settings) -> str:
    """[pulse] flow_slices: off | shadow | prologue | live. A pulse namespace without
    the key (every older test's) reads as off - the pre-slice flow, byte for byte.
    prologue = the cheap tail first, then the queue walk exactly as today; live =
    full row slicing (experimental)."""
    mode = str(getattr(getattr(settings, "pulse", None), "flow_slices", "off") or "off").lower()
    return mode if mode in ("shadow", "prologue", "live") else "off"


def _prologue_on(settings) -> bool:
    return _slices_mode(settings) in ("prologue", "live") and bool(
        getattr(getattr(settings, "pulse", None), "flow_prologue", True))


def _queue_maint_share(settings, budget, t0: float, clock, state=None) -> float | None:
    """The locked queue lane's wall-clock share for this pass:
    level_hard_stop_s minus elapsed minus the tail reserve, or None when no
    hard stop is configured (the row loop then keeps its pre-budget
    always-finish contract). A share <= 0 means the pass must defer every row
    rather than eat the reserve."""
    hard_s = _flow_hard_stop_s(settings)
    if not hard_s:
        return None
    elapsed = budget.elapsed() if budget is not None else clock() - t0
    if state is not None:
        # Live slices: the tail reserve is sized from recent measured tail
        # durations (floor = today's static reserve, ceiling = the hard stop,
        # which is never raised). The prologue has already run, so its real
        # time is inside `elapsed`. Minimal local version: the shared
        # adaptive-timer service (Adaptive_Timer_Service_Directive) replaces
        # flow_slices' record and formula later.
        pl = flow_slices.plan(state, hard_stop_s=hard_s, elapsed_s=elapsed,
                              tail_floor_s=_FLOW_MAINT_RESERVE_S, prologue_pending=())
        if pl.feasible:
            return pl.queue_share_s
        # Infeasible: today's share for this pass (the loop still completes
        # one unit and defers the rest), said so in the log.
        tick._log(settings, f"flow slices: plan infeasible ({pl.note}); using today's share")
    return hard_s - elapsed - _FLOW_MAINT_RESERVE_S


def _tier2_plan(settings, now: datetime, seams, watch_notifier) -> list:
    """The flow level's best-effort steps as (name, fn) pairs in run order.
    Each fn returns the level-result dict its step contributes; an abandoned
    worker's half-written result is simply never merged into `out`."""

    def watch():
        # fetch / behind / dead runs - the queue lane's freshness evidence.
        return {"watch": seams.watch(settings, watch_notifier)}

    def hello():
        # The mailbox hello: opt-in ([mailbox] hello = true), only when the intro changed.
        if not _mailbox_hello_on(settings):
            return {}
        from agentflow_loop import intro
        return {"hello": intro.hello(settings)}

    def mail_peek():
        # Mail as a standard step (laptop relay #57): peek for this install's names, so the
        # prompt hook can show unread mail without any agent remembering to poll.
        from agentflow_loop import mail_beat
        got = mail_beat.peek(settings)
        return {"mail": got} if got else {}

    def power_remote_step():
        # Cross-install power delegation (Power_On_Command_Directive.md): applies a peer's
        # signed power-request to this install, only under [power] remote_from + setters/
        # approvers checks. Independent read/cursor from mail_beat's (see the directive) so a
        # failure here follows the exact same isolation pattern as every neighboring step.
        from agentflow_loop import power_remote
        got = power_remote.check_inbox(settings)
        return {"power_remote": got} if got else {}

    def alert_triage_step():
        # Alert triage (Alert_Triage_P1): read the alert feed's open alerts, diagnose
        # each through its own runbook's read-only commands, write one finding per
        # alert. Advisory and self-gated (config flag + power mode).
        from agentflow_loop import alert_triage
        got = alert_triage.run(settings, now)
        return {"alert_triage": got} if got else {}

    def specialist_lane():
        # The specialist lane is advisory and budget-gated on its own, so it runs even when
        # the queue work below is skipped; a failure in it must never stop the flow level.
        lane = {}
        if not (getattr(settings, "specialists", None) or {}).get("enabled"):
            return lane
        try:
            lane["specialists"] = specialists.run(settings, now)
        except Exception as exc:                                        # noqa: BLE001
            tick._log(settings, f"specialists failed: {exc}")
            lane["specialists"] = {"error": str(exc)}
        try:
            lane["specialist_jobs"] = specialists.scheduled(settings, now)
        except Exception as exc:                                        # noqa: BLE001
            tick._log(settings, f"specialist jobs failed: {exc}")
            lane["specialist_jobs"] = {"error": str(exc)}
        return lane

    def free_lane():
        # The free lane's quota fill (Smart_Inventory §3.4) and ramp sweep (Free_Lane_Ramp):
        # advisory, self-gated on [free] providers - same discipline as specialists.
        lane = {}
        if not (getattr(settings, "free", None) or {}).get("providers"):
            return lane
        try:
            from agentflow_loop import free_fill
            lane["free_fill"] = free_fill.run(settings, now)
        except Exception as exc:                                        # noqa: BLE001
            tick._log(settings, f"free fill failed: {exc}")
            lane["free_fill"] = {"error": str(exc)}
        try:
            from agentflow_loop import free_ramp
            lane["free_ramp"] = free_ramp.sweep(settings, now)
        except Exception as exc:                                        # noqa: BLE001
            tick._log(settings, f"free ramp sweep failed: {exc}")
            lane["free_ramp"] = {"error": str(exc)}
        return lane

    def dirt_watch():
        # Repo_Dirt_Classifier: per-checkout dirt type + verdict over every
        # workspace repo - read-only, so it sits in tier 2 with the rest of
        # the advisory work. The record lands in state["dirt"] (levels.json)
        # for beat-report and doctor to read between passes.
        from agentflow_loop import dirt_report
        return {"dirt": dirt_report.scan_summary(settings, now=now)}

    return [
        ("watch", watch),
        ("mailbox hello", hello),
        ("mail peek", mail_peek),
        ("power remote", power_remote_step),
        ("alert triage", alert_triage_step),
        ("specialists", specialist_lane),
        ("free lane", free_lane),
        ("dirt watch", dirt_watch),
    ]


def _run_tier2(settings, seams, budget, out: dict, plan: list, *,
               reserve_s: float = _FLOW_TAIL_RESERVE_S,
               watch_bound_s: float | None = None) -> list[dict]:
    """Run each (name, fn) tier-2 step under its own hard_stop.run_level bound;
    return the skipped_tier2 rows for the level result.

    A step is skipped - honestly, with the reason - when the level budget is
    already spent, when its previous worker is still running, or when it runs
    past its bound (the worker is abandoned, never killed, and the next pass
    reuses the same skip rule). A crashed step lands {step: {"error": ...}} in
    `out` and the plan continues: best-effort work never kills the level, and
    only tier-1 work is allowed to be a level hard-stop. Step bounds are
    additionally clamped so the tier-1 tail keeps _FLOW_TAIL_RESERVE_S of room
    inside flow's level_hard_stop_s."""
    skipped: list[dict] = []
    clock = getattr(seams, "monotonic", time.monotonic)
    hard_s = _flow_hard_stop_s(settings)
    t0 = clock()
    elapsed = (lambda: budget.elapsed()) if budget is not None else (lambda: clock() - t0)
    for name, fn in plan:
        tick_watchdog.note_step(name)
        if budget is not None and budget.over():
            skipped.append({"step": name, "reason": "level budget spent"})
            continue
        prev = _LIVE_STEPS.get(name)
        if prev is not None:
            if _worker_alive(prev):
                skipped.append({"step": name, "reason": "previous worker still running"})
                continue
            del _LIVE_STEPS[name]
        timeout = (_watch_hard_stop_s(settings) if name == "watch"
                   else FLOW_STEP_BUDGET_S.get(name, 60.0))
        if name == "watch" and watch_bound_s:
            timeout = min(timeout, watch_bound_s)       # tighter, never looser
        if hard_s:
            room = hard_s - elapsed() - reserve_s
            if room <= 0:
                skipped.append({"step": name, "reason": "level hard-stop reserve"})
                continue
            timeout = min(timeout, room)
        outcome = hard_stop.run_level(
            fn, timeout_s=timeout, clock=clock,
            spawn=getattr(seams, "spawn_step", None),
            kill_grace_s=_step_kill_grace_s(settings))
        if outcome.timed_out:
            if outcome.worker is not None:
                _LIVE_STEPS[name] = outcome.worker
            where = outcome.step if outcome.step not in (None, "start") else name
            skipped.append({"step": name, "reason": f"over {timeout:.0f}s at {where}"})
            tick._log(settings, f"flow: {name} over its {timeout:.0f}s step "
                                f"budget at {where} - abandoned")
            continue
        if outcome.error is not None:
            tick._log(settings, f"flow: {name} failed: {outcome.error}")
            out[name] = {"error": str(outcome.error)}
            continue
        if isinstance(outcome.value, dict):
            out.update(outcome.value)
        elif outcome.value is not None:
            out[name] = outcome.value
    return skipped


def _run_review_pr(settings, deps, now: datetime, notify_fn, seams) -> tuple[dict, bool]:
    """One bounded review_pr pass as (result, actually_started).

    The cooperative deadline inside review_pr_pass stops new repo/gh work at
    _REVIEW_PR_BOUND_S; run_level's slightly larger bound is the backstop for a
    gh call already inside its own timeout. The abandoned-worker case reuses
    _LIVE_STEPS exactly like a tier-2 step: this pass records the bound, and
    later passes skip rather than stacking a twin while that worker is alive.
    """
    name = "review_pr"
    tick_watchdog.note_step(name)
    prev = _LIVE_STEPS.get(name)
    if prev is not None:
        if _worker_alive(prev):
            return {"skipped": "previous worker still running"}, False
        del _LIVE_STEPS[name]
    clock = getattr(seams, "monotonic", time.monotonic)

    def call():
        return tick.run_step("review_pr", settings, deps, now, notify_fn,
                             deadline_s=_REVIEW_PR_BOUND_S, clock=clock)

    timeout = _REVIEW_PR_BOUND_S + 10.0
    outcome = hard_stop.run_level(
        call, timeout_s=timeout, clock=clock,
        spawn=getattr(seams, "spawn_step", None),
        kill_grace_s=_step_kill_grace_s(settings))
    if outcome.timed_out:
        if outcome.worker is not None:
            _LIVE_STEPS[name] = outcome.worker
        where = outcome.step if outcome.step not in (None, "start") else name
        tick._log(settings, f"flow: review_pr over its {timeout:.0f}s bound "
                            f"at {where} - abandoned")
        return {"bounded": ["review_pr: bounded"],
                "skipped": f"over {timeout:.0f}s at {where}"}, True
    if outcome.error is not None:
        tick._log(settings, f"review-pr pass failed: {outcome.error}")
        return {"error": str(outcome.error)}, True
    return (outcome.value if isinstance(outcome.value, dict) else {}), True


#: Tier-2 steps that are advisory, not freshness evidence for the dispatch gate:
#: when the queue lane's deferral streak is up they wait behind queue maintenance.
_DEFERRABLE_TIER2 = ("alert triage", "specialists", "free lane", "dirt watch")


def _run_prologue(settings, state, deps, now, notify_fn, devin_ok, focus, out,
                  seams, elapsed, hard_s) -> dict:
    """The flow tail's guaranteed slice (Flow_Tail_Guarantee): the queue
    bookkeeping sweep and propel's status sync, right after the lock and ahead
    of queue maintenance, each in its own reserved slice that per-row work
    cannot consume. Neither approves, dispatches, merges or pushes. A step that
    carries skip debt runs first and is never skipped on room alone; a step
    whose abandoned worker is still alive is skipped honestly, never stacked.
    Returns {step: seconds} for the steps that ran."""
    clock = getattr(seams, "monotonic", time.monotonic)
    ran: dict = {}
    pl = flow_slices.plan(state, hard_stop_s=hard_s or 0.0, elapsed_s=0.0)
    for step in flow_debt.run_order(state):
        debt = flow_debt.tail_debt(state).get(step, 0)
        slice_s = pl.prologue_budgets.get(step, flow_slices.PROLOGUE_FLOOR_S)
        if hard_s:
            room = hard_s - elapsed() - pl.tail_need_s
            if debt:
                slice_s = flow_slices.PROLOGUE_FLOOR_S if room < slice_s else slice_s
            elif room < slice_s:
                tick._log(settings, f"flow: prologue {step} skipped - {room:.0f}s of room "
                                    f"< its {slice_s:.0f}s slice (owed first next pass)")
                continue
        key = f"prologue:{step}"
        prev = _LIVE_STEPS.get(key)
        if prev is not None:
            if _worker_alive(prev):
                tick._log(settings, f"flow: prologue {step} skipped - previous worker still running")
                continue
            del _LIVE_STEPS[key]
        tick_watchdog.note_step(flow_slices.MARKS[step])
        if step == "propel" and not (getattr(settings, "propel", None) or {}).get("enabled"):
            flow_debt.note_prologue(state, step, "ran")       # nothing to sync: not a skip
            continue
        if step == "bookkeeping":
            from agentflow_loop import bookkeeping_pass
            configured = bookkeeping_pass.budget_s(settings)
            coop = min(slice_s, configured) if configured else slice_s
            backstop = coop + 30.0                  # one gh call may be inside its own timeout
            def fn(coop=coop):
                return queue_step.bookkeeping_prologue(settings, deps, now, budget_s=coop,
                                                       focus=focus)
        else:
            backstop = slice_s + 10.0
            def fn():
                return tick.run_step("propel_pass", settings, deps, now, notify_fn,
                                     devin_ok, create=False)
        outcome = hard_stop.run_level(fn, timeout_s=backstop, clock=clock,
                                      spawn=getattr(seams, "spawn_step", None),
                                      kill_grace_s=_step_kill_grace_s(settings))
        if outcome.timed_out:
            if outcome.worker is not None:
                _LIVE_STEPS[key] = outcome.worker
            flow_slices.record_unit(state, key, outcome.elapsed_s, flow_slices.STARVED)
            flow_debt.note_prologue(state, step, "starved")
            tick._log(settings, f"flow: prologue {step} over its {backstop:.0f}s bound - abandoned")
            continue
        ran[step] = outcome.elapsed_s
        if outcome.error is not None:
            tick._log(settings, f"flow: prologue {step} failed: {outcome.error}")
        elif step == "bookkeeping" and isinstance(outcome.value, dict):
            for line in outcome.value.get("errors") or ():
                tick._log(settings, line)
            for k in ("bookkeeping", "ownership"):
                if k in outcome.value:
                    out[k] = outcome.value[k]
        over = outcome.elapsed_s > slice_s + 10.0
        flow_slices.record_unit(state, key, outcome.elapsed_s,
                                flow_slices.STARVED if over else flow_slices.OK)
        flow_debt.note_prologue(state, step, "starved" if over else "ran")
    return ran


def _slices_line(mode: str, state, ran: dict, sl: dict, maint: dict, pl, share) -> str:
    """The pass's one measurable line: what ran, what was deferred and why, the
    tail debt and its consecutive-skip count."""
    if mode == "prologue":
        # the cheap tail ran first; the queue walk was the pre-slice walk
        debt = flow_debt.tail_debt(state)
        return ("flow slices (prologue): ran "
                + (", ".join(f"{k} {v:.0f}s" for k, v in ran.items()) or "nothing")
                + f"; queue share {'n/a' if share is None else format(share, '.0f') + 's'} (static)"
                + ("; tail debt " + ", ".join(f"{k} x{v}" for k, v in sorted(debt.items()))
                   if debt else ""))
    if mode == "shadow":
        # Nothing here changed the pass: this is what live WOULD have done.
        would = [f"{s} ({pl.prologue_budgets.get(s, 0):.0f}s slice)"
                 for s in flow_debt.run_order(state)]
        return ("flow slices (shadow): would run prologue " + ", ".join(would)
                + f"; would defer {', '.join(sl.get('would_defer') or ()) or 'none'}"
                + f"; would reserve tail {pl.tail_need_s:.0f}s (static "
                f"{_FLOW_MAINT_RESERVE_S:.0f}s), queue share would be "
                f"{pl.queue_share_s:.0f}s"
                + (f" (>= {flow_slices.QUEUE_MIN_S:.0f}s guaranteed"
                   + (f"; {pl.note}" if pl.note else "") + ")" if pl.feasible else
                   f" - plan INFEASIBLE, {pl.note}; live would use today's share")
                + f" (ran with {'n/a' if share is None else format(share, '.0f') + 's'})"
                + "".join(
                    f"; heavy row: {k} p90 {n:.0f}s would get a protected slice of {s:.0f}s"
                    if kd == "heavy" else
                    f"; heavy row: {k} p90 {n:.0f}s needs out-of-band dispatch (full tick)"
                    for k, n, s, kd in sl.get("would_heavy") or ()))
    debt = flow_debt.tail_debt(state)
    why = sl.get("deferred_why") or {}
    deferred = [f"{k} ({why[k]})" if k in why else k
                for k in (maint.get("deferred_rows") or ())]
    parts = [f"prologue ran={', '.join(f'{k} {v:.1f}s' for k, v in ran.items()) or 'none'}",
             f"deferred={'; '.join(deferred) or 'none'}"]
    if sl.get("would_defer"):
        parts.insert(0, f"would defer {', '.join(sl['would_defer'])}")
    if sl.get("heavy_ran"):
        parts.insert(1, f"heavy row {sl['heavy_ran'][0]} protected slice "
                        f"{sl['heavy_ran'][1]:.0f}s")
    parts.append(f"tail need {pl.tail_need_s:.0f}s, queue share "
                 f"{'n/a' if share is None else format(share, '.0f') + 's'}")
    parts.append("tail debt " + (", ".join(f"{k} x{v}" for k, v in sorted(debt.items())) or "none"))
    parts.append(f"consecutive skips {max(debt.values(), default=0)}")
    return f"flow slices{' (shadow)' if mode == 'shadow' else ''}: " + "; ".join(parts)


def flow(settings, state: dict, now: datetime, seams, budget=None) -> dict:
    """The old pulse, then queue maintenance - but never under unverified accounts.

    Two scheduling tiers (Pulse_Tiered_Scheduler): the tier-1 essentials -
    inbox intake, the queue/autosave publish path and the locked queue lane -
    always run, first where their inputs allow it, and are the only work that
    can hard-stop the level. Every tier-2 step is bounded on its own
    (FLOW_STEP_BUDGET_S) and its overrun lands on the result as skipped_tier2,
    so expensive optional work can never prevent a tier-1 step.
    """
    notifier = seams.notifier(settings)
    # With auto-update on, "main is N behind" fixes itself within minutes, so saying it is
    # noise (2026-09-21: a Telegram message every few minutes). Dead runs are still reported.
    watch_notifier = _QuietBehind(notifier) if getattr(settings.pulse, "auto_update", False) else notifier
    out = {}
    clock = getattr(seams, "monotonic", time.monotonic)
    flow_t0 = clock()
    smode = _slices_mode(settings)
    prologue_on = _prologue_on(settings)
    live = smode == "live"
    hard_s = _flow_hard_stop_s(settings)
    elapsed_fn = (lambda: budget.elapsed()) if budget is not None else (lambda: clock() - flow_t0)
    streak_rec = state.get("maintenance_deferred") if isinstance(state, dict) else None
    try:
        maint_streak = int(streak_rec.get("streak") or 0) if isinstance(streak_rec, dict) else 0
    except (TypeError, ValueError):
        maint_streak = 0

    def _timed(step: str, fn):
        """fn() with its wall time recorded as tail:<step> when slices are on."""
        t1 = clock()
        try:
            return fn()
        finally:
            if smode != "off":
                try:
                    flow_slices.record_unit(state, f"tail:{step}", clock() - t1, flow_slices.OK)
                except Exception as exc:                                # noqa: BLE001
                    tick._log(settings, f"flow slices record failed: {exc}")

    def _publish(result):
        return _timed("publish", lambda: _publish_collective(settings, now, seams, result))

    # --- tier 1: essential, bounded in seconds, always ahead of tier 2 -------
    tick_watchdog.note_step("inbox intake")  # intake before watch: a hung scan must not starve it
    try:
        out["inbox"] = _inbox_intake(settings, now, seams, _notify_fn(notifier))
    except Exception as exc:                                        # noqa: BLE001
        tick._log(settings, f"inbox intake failed: {exc}")
        out["inbox"] = {"error": str(exc)}

    # Status commits that are not claims wait here for one push per repo per beat.
    tick_watchdog.note_step("queue push")
    try:
        from directive_queue_mcp import store as queue_store
        if queue_store.pending_repos():
            out["queue_push"] = queue_store.flush_pending(lane="flow")
    except Exception as exc:
        tick._log(settings, f"queue push failed: {exc}")

    # Autosave runs on every flow - even one whose queue work is skipped - so a
    # dispatch's commits are off the machine within one flow of being made.
    tick_watchdog.note_step("autosave")
    try:
        out["autosave"] = handoff.autosave(settings, now, seams)
    except Exception as exc:
        tick._log(settings, f"autosave failed: {exc}")
        out["autosave"] = {"error": str(exc)}

    # --- tier 2: best-effort, each step under its own bound -------------------
    tier2 = _tier2_plan(settings, now, seams, watch_notifier)
    tier2_kw: dict = {}
    post_tier2: list = []
    if live and hard_s:
        # The reserve the tier-2 clamp holds back is the measured tail, never
        # below today's static 60 s: the guaranteed prologue and tail keep room.
        pl0 = flow_slices.plan(state, hard_stop_s=hard_s, elapsed_s=0.0,
                               prologue_pending=flow_slices.PROLOGUE_STEPS if prologue_on else ())
        # tail + prologue + the queue minimum stay out of tier-2's reach (capped so a
        # short hard stop still leaves tier-2 room, as before)
        want = pl0.tail_need_s + sum(pl0.prologue_budgets.values()) + flow_slices.QUEUE_MIN_S
        tier2_kw["reserve_s"] = max(_FLOW_TAIL_RESERVE_S, min(want, 0.6 * hard_s))
    if live and maint_streak >= 2:
        # Debt first: the queue lane is already deferring work, so the advisory
        # steps wait behind it, and watch (80-90 s of every pass) is bounded by
        # its own recent p50 instead of the 240 s ceiling. watch keeps its
        # position: the dispatch gate reads its evidence.
        post_tier2 = [(n, f) for n, f in tier2 if n in _DEFERRABLE_TIER2]
        tier2 = [(n, f) for n, f in tier2 if n not in _DEFERRABLE_TIER2]
        p50 = flow_slices.p50(state, "step:watch")
        if p50:
            tier2_kw["watch_bound_s"] = max(1.2 * p50, float(
                getattr(settings.pulse, "watch_budget_s", 0) or 0))
    skipped = _run_tier2(settings, seams, budget, out, tier2, **tier2_kw)
    if post_tier2:
        skipped.append({"step": "deferred tier-2", "reason":
                        f"{', '.join(n for n, _f in post_tier2)} wait behind queue "
                        f"maintenance (deferral streak {maint_streak})"})
    if skipped:
        out["skipped_tier2"] = skipped
    # The dirt record is report state, not level output: it persists in
    # levels.json so beat-report and doctor can name dirty repos between
    # scans, and a skipped step leaves last pass's record standing.
    if isinstance(out.get("dirt"), dict):
        state["dirt"] = out["dirt"]

    # Never dispatch from a stale checkout: queue state lives in the directive files, so a
    # checkout behind origin/main still shows work as Approved that the other install already
    # finished. 2026-09-22 10:44: back from a night off, the laptop re-dispatched a directive
    # the Tower had in Review. Auto-update catches up within minutes; queue work waits for it.
    mode = power.current(settings, now)
    watch_out = out.get("watch")
    if isinstance(watch_out, dict) and "error" not in watch_out:
        if watch_out.get("deferred"):
            # Phases the watch budget could not reach this pass. They resume
            # oldest-first next pass; the rows land on the level result and in
            # levels.json ("skipped_watch") so the deferral is as visible as a
            # skipped_tier2 row - a deferred phase is work owed, never lost work.
            rows = [{"step": d.get("phase"), "reason": d.get("reason")}
                    for d in watch_out["deferred"]]
            out["skipped_watch"] = rows
            prev = state.get("skipped_watch")
            try:
                streak = int(prev.get("streak") or 0) + 1 \
                    if isinstance(prev, dict) else 1
            except (TypeError, ValueError):
                streak = 1
            state["skipped_watch"] = {
                "at": now.isoformat(), "rows": rows, "streak": streak,
                "first_at": (prev.get("first_at") if isinstance(prev, dict)
                             else None) or now.isoformat()}
        else:
            # A completed watch clears the streak. A failed or absent watch
            # leaves it: the debt is still owed and the failure is the
            # louder signal of the two.
            state.pop("skipped_watch", None)
    if not isinstance(watch_out, dict) or "error" in watch_out:
        # The watch step is the only source of the behind count this gate trusts:
        # a skipped, timed-out or dead watch must close the lane, not leave it open.
        reason = "watch step did not complete - queue work waits for a fresh behind count"
        out["skipped"] = reason
        _record_dispatch_skip(state, reason, mode, now)
        return _publish(out)
    behind = sum((watch_out.get("behind") or {}).values())
    if behind:
        reason = f"checkout is {behind} commit(s) behind origin - queue work waits for auto-update"
        if mode in ("full", "max"):
            # Self-heal instead of waiting on auto-update (pipeline-v2 D2 §3.E):
            # a peer's queue commit alone puts this checkout "behind", and with
            # auto_update off nothing else ever cleared this gate.
            refused = _ff_only_self_heal(settings, seams, behind, mode)
            if refused is None:
                behind = 0
            else:
                reason += f" (ff-only refused: {refused})"
        if behind:
            out["skipped"] = reason
            _record_dispatch_skip(state, reason, mode, now)
            return _publish(out)

    # The accounts-ok stamp: refreshed here in EVERY power mode, inside its own
    # small budget (not the level's - `watch` alone spends that), and from
    # NEAR_EXPIRY_MIN before it lapses so dispatch never closes on a healthy
    # install. See accounts_stamp for the 2026-12-04 incident.
    stamp = accounts_stamp.read(settings)
    fresh_for = accounts_stamp.fresh_for(settings)
    stale = stamp is None or now - stamp > fresh_for
    if stale or now - stamp > fresh_for - timedelta(minutes=accounts_stamp.NEAR_EXPIRY_MIN):
        refreshed, failed = accounts_stamp.refresh(
            settings, now, spawn=getattr(seams, "spawn_step", None))
        if refreshed:
            state.pop("accounts_stamp_alert", None)
        elif stale:
            reason = "no recent account check" if stamp is None else "accounts-ok is stale"
            reason += f" (account check failed: {', '.join(failed)})"
            out["skipped"] = reason
            _record_dispatch_skip(state, reason, mode, now)
            accounts_stamp.alert_once(settings, state, now, reason, tick._log)
            return _publish(out)
        else:
            tick._log(settings, "accounts-ok expires soon and the account check failed: "
                                f"{', '.join(failed)}")
    ok, why = seams.enough_ram(settings)
    if not ok:
        tick._log(settings, why)
        out["skipped"] = why
        _record_dispatch_skip(state, why, mode, now)
        return _publish(out)
    stale_lock_s = getattr(settings.pulse, "stale_lock_s", None) or 900
    # A live holder still beating inside its own watchdog budget is a
    # progressing tick - the lock's mtime age alone must never steal it.
    if tick_watchdog.holder_progressing(
            settings, pid_alive=getattr(seams, "pid_alive", None)) or \
            not st.acquire_lock(settings.lock_file, stale_after_s=stale_lock_s):
                                        # the tick's own lock: never both dispatch
        out["skipped"] = "another tick is running"
        _record_dispatch_skip(state, out["skipped"], mode, now)
        return _publish(out)
    wd = tick_watchdog.Watchdog(
        settings,
        hard_budget_s=getattr(settings.pulse, "tick_hard_budget_s", 2400))
    try:
        wd.start()                          # inside try: a start failure must not leak the lock
        tick_watchdog.note_step("hidden-children hook")
        for venv in tick_watchdog.ensure_hidden_children(settings):
            tick._log(settings, f"hidden-children hook installed in {venv}")
        tick_watchdog.note_step("console hider")
        started = tick_watchdog.ensure_console_hider(settings)
        if started in ("started", "reclaimed"):
            tick._log(settings, f"console-hider {started}")
        tick_watchdog.note_step("budget gates")
        claude_ok, devin_ok = tick.budget_gates(settings, now, _notify_fn(notifier))
        tick_watchdog.note_step("deps build")
        deps = seams.deps(settings)
        running = tick.running_count(deps.directives(), deps.last_runs(), lambda rec: run_alive(rec, pid_check=deps.pid_alive))
        tick_watchdog.note_step("focus repos")
        try:
            focus = board.focus_repos(settings)
        except Exception as exc:
            tick._log(settings, f"focus unreadable: {exc}")
            focus = set()
        # A peer install that went dark hands its AgentFlow work here: requeue it
        # (under the tick's auto-retry edge) before this pass's dispatch picks it up.
        if (getattr(settings, "collective", None) or {}).get("takeover"):
            try:
                out["takeover"] = handoff.takeover(settings, now, seams)
            except Exception as exc:
                tick._log(settings, f"takeover failed: {exc}")
                out["takeover"] = {"error": str(exc)}
        # The tail guarantee: bookkeeping sweep and propel status sync in their
        # own reserved slice, before any per-row work can use the level up.
        prologue_ran: dict = {}
        if prologue_on:
            prologue_ran = _run_prologue(settings, state, deps, now, _notify_fn(notifier),
                                         devin_ok, focus, out, seams, elapsed_fn, hard_s)
        # A review_pr pass owed by last pass's 70% skip is the first tail work
        # inside the lock, ahead of queue maintenance. Its cost is honestly
        # subtracted from the maintenance share through budget.elapsed(); the
        # queue lane's own deferred_rows record remains the visible debt. The
        # owed clear lives in this worker's snapshot: if a later hard stop
        # discards that snapshot, the flag from the last returning pass stands
        # rather than the work being forgotten.
        review_pr_started = False
        review_pr_waiting = False
        if flow_budget.review_pr_owed(state):
            t_rp = clock()
            out["review_pr"], review_pr_started = _run_review_pr(
                settings, deps, now, _notify_fn(notifier), seams)
            if review_pr_started and smode != "off":
                flow_slices.record_unit(state, "tail:review_pr", clock() - t_rp, flow_slices.OK)
            if review_pr_started:
                flow_budget.clear_review_pr_owed(state)
            else:
                review_pr_waiting = True
        # Queue maintenance is tier 1: once the lock is held it runs to its end
        # - the 2026-11-16 dispatch starvation was this step skipped on a level
        # budget spent by tier-2 scans. Its share of the level hard stop keeps
        # the tail's reserve: at it, the row loop yields and defers the
        # remainder visibly (deferred_rows) instead of the 300s stop landing
        # mid-row-list. The level hard stop itself stays the backstop for a
        # row that never returns.
        tick_watchdog.note_step("queue maintenance")
        maint_kw: dict = {}
        sl: dict = {}
        if smode != "off":
            sl = ({"mode": "prologue",
                   # the ring's bookkeeping unit goes only when the prologue RAN it; nothing
                   # else changes: no p90 admission, workers, reordering or orphans
                   "skip_sweeps": ({"queue bookkeeping sweep"}
                                   if "bookkeeping" in prologue_ran else set())}
                  if smode == "prologue" else
                  {"mode": smode, "state": state, "spawn": getattr(seams, "spawn_step", None),
                  # the ring's own bookkeeping unit goes only when the prologue RAN it
                  "skip_sweeps": ({"queue bookkeeping sweep"}
                                  if "bookkeeping" in prologue_ran else set()),
                   "max_orphans": max(1, int(getattr(settings.pulse, "flow_max_orphans", 2) or 2)),
                   "live_steps": _LIVE_STEPS, "alive": _worker_alive})
            maint_kw["slices"] = sl
        # The plan is made at the START of the queue walk: elapsed after it would
        # count the walk's own time as a fixed cost (the first shadow line did).
        pl = (flow_slices.plan(state, hard_stop_s=hard_s or 0.0, elapsed_s=elapsed_fn(),
                               prologue_pending=() if live else flow_slices.PROLOGUE_STEPS)
              if smode != "off" else None)
        if sl and pl is not None and hard_s and smode != "prologue":
            # what ONE row can be given: hard stop - fixed costs - the static tail.
            # An infeasible plan falls back to today's share (as _queue_maint_share
            # does), so rows are never classified against its clamped 0.
            sl["plan_share_s"] = (pl.queue_share_s if pl.feasible else
                                  hard_s - elapsed_fn() - _FLOW_MAINT_RESERVE_S)
            sl["protected_cap_s"] = max(0.0, hard_s - elapsed_fn() - sum(
                pl.prologue_budgets.values()) - flow_slices.TAIL_FLOOR_S)
        share = _queue_maint_share(settings, budget, flow_t0, clock,
                                   state=state if live else None)
        maint = tick.queue_maintenance(
            settings, deps, now, running, focus, dispatch_ok=devin_ok,
            budget_s=share, **maint_kw)
        if smode != "off":
            try:
                tick._log(settings, _slices_line(smode, state, prologue_ran, sl, maint, pl,
                                                 share if hard_s else None))
            except Exception as exc:                                    # noqa: BLE001
                tick._log(settings, f"flow slices line failed: {exc}")
        if post_tier2:
            late = _run_tier2(settings, seams, budget, out, post_tier2, **tier2_kw)
            out["skipped_tier2"] = [r for r in out.get("skipped_tier2", [])
                                    if r.get("step") != "deferred tier-2"] + late
        for line in maint["errors"]:
            tick._log(settings, line)
        if maint["blocked"] or maint["dispatched"]:
            tick._log(settings,
                      f"queue maintenance: blocked={maint['blocked']} dispatched={maint['dispatched']}")
        # The band auto-approve sweep's own line: every attempt — granted or
        # refused — is visible without digging through status logs.
        auto_report = (maint.get("auto_approve") or {}).get("report")
        if auto_report:
            tick._log(settings, f"queue maintenance: {auto_report}")
        out.update(maint)
        # Rows and tail sweeps the queue lane's share did not reach (the yield,
        # never a hard stop) - the same visible-debt record skipped_watch uses,
        # so a chronic shortfall names itself instead of silently starving the
        # tail of the sorted list.
        deferred_rows = maint.get("deferred_rows") or []
        deferred_sweeps = maint.get("deferred") or []
        if deferred_rows or deferred_sweeps:
            prev = state.get("maintenance_deferred")
            try:
                streak = int(prev.get("streak") or 0) + 1 \
                    if isinstance(prev, dict) else 1
            except (TypeError, ValueError):
                streak = 1
            state["maintenance_deferred"] = {
                "at": now.isoformat(), "rows": deferred_rows,
                "sweeps": deferred_sweeps, "streak": streak,
                "first_at": (prev.get("first_at") if isinstance(prev, dict)
                             else None) or now.isoformat()}
        else:
            state.pop("maintenance_deferred", None)
        # Gate 5, made visible (pipeline-v2 D2 §3.E): a pass that reached the
        # queue step with dispatch_ok clears the skip record; one where the
        # budget gate kept every Approved row on `continue` says so plainly.
        if devin_ok:
            state.pop("dispatch_skipped", None)
        elif not maint.get("dispatched"):
            out["skipped"] = "devin budget gate: dispatch_ok=false"
            _record_dispatch_skip(state, out["skipped"], mode, now)
        # Held rows land in levels.json so `agentflow beat-report` can name what
        # waits and why between passes - an admission or dependency hold retries
        # every flow pass but was invisible until this ran (2026-09-25).
        held_reasons = maint.get("held_reasons") or {}
        state["held"] = [{"key": k, "reasons": [str(r) for r in held_reasons.get(k) or []]}
                         for k in maint.get("held") or []]
        # A row queue maintenance just moved to Review gets its PR on this same
        # pass, not on the next merge-ready sweep (Review_Opens_PR_Step) - but
        # not when the level has already spent the skip fraction of its hard
        # stop. That skip is owed to the next pass, which runs it ahead of the
        # queue lane; one gh failure is an errors entry inside the step and a
        # crash is a log line, never a lost level.
        if not review_pr_started and not review_pr_waiting:
            hard_s = _flow_hard_stop_s(settings)
            elapsed_s = budget.elapsed() if budget is not None else None
            if budget is not None and hard_s and flow_budget.should_skip_review_pr(
                    elapsed_s, hard_s, _REVIEW_PR_SKIP_FRACTION):
                out["review_pr"] = {"skipped": "level 70% spent",
                                    "elapsed_s": elapsed_s,
                                    "limit_s": hard_s}
                flow_budget.record_review_pr_skip(state, now)
            else:
                t_rp = clock()
                out["review_pr"], _started = _run_review_pr(
                    settings, deps, now, _notify_fn(notifier), seams)
                if _started and smode != "off":
                    flow_slices.record_unit(state, "tail:review_pr", clock() - t_rp,
                                            flow_slices.OK)
        # The judgment sweep (Judgment_Rows_Ask_Claude_Directive): rows a Devin
        # overseer filed as one bounded question get a Claude answer here -
        # a no-Claude install skips and leaves the row for a peer's pulse.
        if _overrun(budget, out, "judgment"):
            return _publish(out)
        try:
            out["judgment"] = _timed("judgment", lambda: tick.run_step(
                "judgment_pass", settings, deps, now, _notify_fn(notifier), seams,
                claude_ok=claude_ok))
        except Exception as exc:                                        # noqa: BLE001
            tick._log(settings, f"judgment pass failed: {exc}")
        out["snapshot"] = False
        if board.enabled(settings):
            tick_watchdog.note_step("snapshot")
            _timed("snapshot", lambda: seams.snapshot(settings, now))
            out["snapshot"] = True
        return _publish(out)
    finally:
        wd.stop()
        st.release_lock(settings.lock_file)


def _hardware_tick(settings, now: datetime, seams) -> None:
    """The hardware-health sampler rides the attention level: its own stamp
    file under state_dir paces it to [hardware] interval_minutes, and it runs
    ahead of the quiet-hours gate because heat and wear do not sleep. The
    pulse seams carry the entry point - a seams namespace without it (every
    test's) never spawns a reader. Any failure is a log line, never a level's."""
    fn = getattr(seams, "hardware_sample", None)
    if fn is None:
        return
    try:
        fn(settings, now)
    except Exception as exc:                                        # noqa: BLE001
        tick._log(settings, f"hardware sample failed: {exc}")


def attention(settings, state: dict, now: datetime, seams, budget=None) -> dict:
    """Tell Robert what waits on him - in waking hours, and at most once an hour."""
    _hardware_tick(settings, now, seams)
    if not st.notify_ok(now):
        return {"skipped": "quiet hours"}
    sent = _parse(state.get("attention_sent"))
    if sent is not None and now - sent < timedelta(minutes=settings.pulse.attention_gap_minutes):
        return {"skipped": "attention already sent recently"}
    if _overrun(budget, {}, "decisions pass"):
        return {"skipped": "level budget spent", "overrun": "decisions pass"}
    # WP4: name the sub-boundaries so an attention hard stop says whether the
    # stall was the deps build, the notifier plugin build, or the pass itself.
    tick_watchdog.note_step("deps build")
    deps = seams.deps(settings)
    tick_watchdog.note_step("notifier build")
    notify_fn = _notify_fn(seams.notifier(settings))
    tick_watchdog.note_step("decisions pass")
    result = tick.decisions_pass(settings, deps, now, notify_fn)
    if result.get("sent"):
        state["attention_sent"] = now.isoformat()
    try:
        from agentflow_loop import wip
        wip.announce_stale_blocked(settings, state, now, result)  # stale Blocked, once per row
    except Exception as exc:
        tick._log(settings, f"stale-Blocked scan failed: {exc}")
    # The Review backlog the overseer beat leaves alone: one nudge per change of the set.
    if "overseer" in settings.pulse.levels:
        if _overrun(budget, result, "review nudge"):
            return result
        try:
            result["review"] = overseer.review_nudge(settings, state, deps.directives(), notify_fn,
                                                     digest_sent=bool(result.get("sent")))
        except Exception as exc:
            tick._log(settings, f"review nudge failed: {exc}")
    return result


_BOOKKEEPING_TAIL_S = 15.0   # room the sweep leaves for the level's report tail


def _bookkeeping_budget(settings, budget) -> float:
    """The bookkeeping sweep's own ceiling ([queue] bookkeeping_budget_s, else
    bookkeeping.DEFAULT_BUDGET_S), clamped to the level's remaining budget
    minus a tail so a truncating pass still leaves the level room to report."""
    cfg = getattr(settings, "queue", None) or {}
    try:
        limit = float(cfg.get("bookkeeping_budget_s") or bookkeeping.DEFAULT_BUDGET_S)
    except (TypeError, ValueError):
        limit = bookkeeping.DEFAULT_BUDGET_S
    if budget is not None and budget.limit > 0:
        limit = min(limit, max(0.0, budget.limit - budget.elapsed() - _BOOKKEEPING_TAIL_S))
    return limit


def full(settings, state: dict, now: datetime, seams, budget=None) -> dict:
    """Kick off the existing tick and get out of the way - the pulse never waits on it.

    With `[queue] push_bookkeeping` on, also sweep the workspace's repo checkouts
    and push the ones whose only unpushed commits are queue bookkeeping - a
    failure there is a result, never something that stops the spawn. The sweep
    is itself budgeted and truncates honestly rather than eating the level.
    """
    seams.spawn_tick()
    out = {"spawned": True}
    if _overrun(budget, out, "slow queue push"):
        return out
    try:
        from directive_queue_mcp import store as queue_store
        if queue_store.pending_repos():
            tick_watchdog.note_step("slow queue push")
            out["queue_push"] = queue_store.flush_pending(
                lane="full", budget_s=_bookkeeping_budget(settings, budget),
                clock=getattr(seams, "monotonic", time.monotonic))
    except Exception as exc:
        tick._log(settings, f"slow queue push failed: {exc}")
        out["queue_push"] = {"error": str(exc)}
    if _overrun(budget, out, "bookkeeping"):
        return out
    if (getattr(settings, "queue", None) or {}).get("push_bookkeeping"):
        try:
            out["bookkeeping"] = bookkeeping.sweep(
                settings, seams, budget_s=_bookkeeping_budget(settings, budget))
        except Exception as exc:
            tick._log(settings, f"bookkeeping failed: {exc}")
            out["bookkeeping"] = {"error": str(exc)}
    # The workspace directive-lint sweep rides the full beat (every ~30 min) —
    # too expensive for the minute-level pulses. The one-line digest lands on
    # the brief so the daily report carries it; a failure logs, never blocks.
    try:
        from agentflow_loop import brief, directive_lint
        brief.append(settings.brief_file, "pulse", directive_lint.summary(
            directive_lint.lint_all(settings.workspace,
                                    protected=getattr(settings, "protected", None),
                                    state_dir=getattr(settings, "state_dir", None))))
    except Exception as exc:                                         # noqa: BLE001
        try:
            tick._log(settings, f"directive lint failed: {exc}")
        except Exception:                                            # noqa: BLE001
            pass
    return out


def cloud(settings, state: dict, now: datetime, dispatcher: Dispatcher, budget=None) -> dict:
    """Start one `agentflow cloud-watch` beat, detached like the tick: a beat can run an
    8-12 minute verify, and its own lock makes a second start a no-op."""
    dispatcher.spawn_cloud_watch()
    return {"spawned": True}


def pipelines(settings, state: dict, now: datetime, dispatcher: Dispatcher, budget=None) -> dict:
    """Start one `agentflow pipeline run` beat, detached: a command step (verify) can run for
    minutes, and the beat's own lock makes a second start a no-op (pipeline_runner)."""
    dispatcher.spawn_pipelines()
    return {"spawned": True}


def report(settings, state: dict, now: datetime, seams, budget=None) -> dict:
    """Once per calendar day, at or after report_hour_local local time - never earlier,
    matching attention's own gate shape but per-day rather than per-hour. The report's
    own file check (docs/reports/daily/<date>.md) is the second, independent gate."""
    from agentflow_loop import daily_report
    today = now.date().isoformat()
    if state.get("report_sent_date") == today:
        return {"skipped": "already sent today"}
    if now.hour < settings.pulse.report_hour_local:
        return {"skipped": f"before {settings.pulse.report_hour_local}:00 local"}
    result = daily_report.run_and_publish(settings, now, seams)
    state["report_sent_date"] = today
    return result


_LEVELS = {"liveness": liveness, "flow": flow, "attention": attention, "full": full,
           "overseer": overseer_driver.level, "controller": controller_beat.level,
           "cloud": cloud, "pipelines": pipelines, "report": report}
