"""The tick's own hang watchdog: a hard wall-clock budget, a step heartbeat, and
the self-abort a hung tick can never reach through its callers' finally blocks.

Two files next to each other in the state dir:

    tick.lock            state.py's, unchanged - who holds the tick
    tick.heartbeat.json  this module's - the step the lock holder last entered
                         ({"pid", "step", "step_started", "beat_at"})

The running tick arms a daemon Watchdog whose timer calls _expire when the tick
STOPS BEATING for [pulse] tick_hard_budget_s - the budget is progress-based, so
a healthy long run (headless runs can pass 20 minutes) never dies on the clock:
each fresh heartbeat re-arms the timer for the remainder. A real expiry logs
"tick hung Ns in step X", releases the agentflow-tick claims and the lock while
this process still holds them (a taken-over lock names the new pid and is left
alone), then exits - the cleanup a hung process needs happens BEFORE os._exit
skips every finally. The pulse's side reads the same files from the outside:
levels.run's takeover declares a holder dead at min(stale_lock_s,
tick_hard_budget_s) but a live holder whose own heartbeat is still inside its
budget vetoes it, and the doctor's hang_checks reports the "tick hung" line for
a holder whose heartbeat went stale while its pid still lives. The takeover
and liveness-reap log lines carry the same step name through last_step_line, so
a declared hang says WHERE the tick stopped, not just THAT it did.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path

from agentflow_loop import leases
from agentflow_loop import state as st

HEARTBEAT_FILE = "tick.heartbeat.json"
HANGS_FILE = "tick-hangs.json"
CLAIM_HOLDER = "agentflow-tick"

#: how many recorded expires at the same step before the doctor row names the
#: count - hard_stop's escalation threshold, kept in sync by test_hard_stop.
HANG_REPORT_AT = 3


def _record_hang(settings, step: str) -> None:
    """Stamp this expiry into tick-hangs.json so the doctor row can say 'xN
    repeats' instead of another silent 'tick hung' (WP3). A different step
    restarts the count; the same step keeps it."""
    try:
        path = Path(settings.state_dir) / HANGS_FILE
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        now_iso = __import__("datetime").datetime.now().isoformat(timespec="seconds")
        if data.get("step") == step:
            streak = int(data.get("streak") or 0) + 1
            first_at = data.get("first_at") or now_iso
        else:
            streak, first_at = 1, now_iso
        path.write_text(json.dumps({"step": step, "streak": streak,
                                    "first_at": first_at, "at": now_iso}),
                        encoding="utf-8")
    except Exception:                                                    # noqa: BLE001
        pass


def _hang_streak(state_dir, step: str) -> int:
    """The recorded repeat count for `step`; 0 when absent/unreadable."""
    try:
        data = json.loads(
            (Path(state_dir) / HANGS_FILE).read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("step") == step:
            return int(data.get("streak") or 0)
    except (OSError, ValueError, TypeError):
        pass
    return 0

#: The Watchdog currently heartbeating for this process. At most one tick holds
#: tick.lock, so at most one is ever active; note_step is a no-op without it.
_active = None

#: While a pulse level runs under hard_stop.run_level, the worker thread's
#: `current` is its step journal (hard_stop.Journal): note_step appends the
#: boundary to it - the step name a hard stop names and the durations the
#: slowest-steps line prints. Thread-local on purpose: a worker abandoned by
#: its hard stop keeps writing to its own journal, never the next level's.
_journal = threading.local()


def heartbeat_path(state_dir) -> Path:
    return Path(state_dir) / HEARTBEAT_FILE


def note_step(step: str, *, clock=time.time) -> None:
    """Record the active watchdog's current step in tick.heartbeat.json.

    Calling with the same step name again is a beat (beat_at moves, step_started
    does not); a different name starts a new step (both move). No active
    watchdog: nothing. The heartbeat is advisory - a failed write is swallowed,
    never raised. Independently of the watchdog, a level running under
    hard_stop.run_level also gets its boundaries journaled for the hard stop's
    step name and the slowest-steps line."""
    journal = getattr(_journal, "current", None)
    if journal is not None:
        try:
            journal.note(step)
        except Exception:                                       # noqa: BLE001
            pass
    wd = _active
    if wd is None:
        return
    try:
        prev = read_heartbeat(wd.settings.state_dir) or {}
        try:
            step_started = float(prev.get("step_started"))
        except (TypeError, ValueError):
            step_started = None
        if prev.get("step") != step or step_started is None:
            step_started = clock()
        data = {"pid": os.getpid(), "step": step,
                "step_started": step_started, "beat_at": clock()}
        path = heartbeat_path(wd.settings.state_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".beat-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(data))
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except Exception:                                       # noqa: BLE001
        pass


def read_heartbeat(state_dir) -> dict | None:
    """The last note_step record, or None on a missing or corrupt file."""
    try:
        data = json.loads(heartbeat_path(state_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def ensure_hidden_children(settings, *, repo_root=None) -> list[Path]:
    """The watchdog's self-heal for "git terminal window spam": make sure every
    pythonw-swapped venv (the checkout's own and the worktrees') carries the
    hidden-children hook, so pytest and every other interpreter in it hides its
    console children. Idempotent and cheap (a console venv costs one stat);
    returns the venvs it changed; never raises."""
    try:
        from agentflow_loop import hidden_children_guard
        from agentflow_loop.config import REPO_ROOT
        return hidden_children_guard.ensure_all(
            settings.workspace, repo_root if repo_root is not None else REPO_ROOT)
    except Exception:                                           # noqa: BLE001
        return []


def ensure_console_hider(settings, *, ensure=None) -> str:
    """The watchdog's catch-all for non-Python console spawners (plink.exe, node,
    gcloud.exe): keep the resident console-hider helper running. Idempotent (an
    alive helper is a pid-file read); returns the outcome ("disabled",
    "already_running", "started", "reclaimed", "failed"); never raises."""
    try:
        from agentflow_loop import console_hider
        return (ensure or console_hider.ensure_running)(settings)
    except Exception:                                           # noqa: BLE001
        return "failed"


def _raw_claims(state_dir) -> dict:
    """claims.json unfiltered - expired-but-on-disk entries included (the way
    controller_beat._raw_claims reads it), so a dead tick's stale claim is
    still named in the release."""
    try:
        raw = json.loads(leases.claims_path(state_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def release_holder_claims(state_dir, holder: str = CLAIM_HOLDER,
                          *, now: float | None = None) -> list[str]:
    """Delete every claims.json entry held by `holder`; return the removed
    "kind:key" names. Entries held by other holders (the controller lease
    included) are untouched; a missing or corrupt file -> [].

    Reads the file raw rather than the live dict leases.locked yields: a claim
    of this holder that is expired but still on disk must come off too (the
    hung tick the pulse declared dead leaves exactly those). The first raw read
    names the holder's entries the locked load() then reaps itself, so they are
    still counted in the return."""
    before = _raw_claims(state_dir)
    removed = []
    with leases.locked(state_dir, now=now):
        raw = _raw_claims(state_dir)
        for ck, entry in raw.items():
            if isinstance(entry, dict) and entry.get("holder") == holder:
                removed.append(ck)
        for ck in removed:
            del raw[ck]
        # Holder entries load() reaped under the same lock were this holder's
        # too - they came off the disk in this pass, so they are named as removed.
        for ck, entry in before.items():
            if (ck not in raw and ck not in removed
                    and isinstance(entry, dict) and entry.get("holder") == holder):
                removed.append(ck)
        if removed:
            leases.save(state_dir, raw)
    return removed


def _pulse_int(settings, key: str, default: int) -> int:
    """A positive [pulse] int, or the default for a missing/bad/non-positive one."""
    try:
        value = int(getattr(getattr(settings, "pulse", None), key, default))
    except (TypeError, ValueError):
        value = default
    return value if value > 0 else default


def takeover_after_s(settings) -> int:
    """How old a live tick.lock holder's lock may get before the pulse takes it:
    min(stale_lock_s, tick_hard_budget_s) - 900 s by default, the same age
    acquire_lock's stale rule uses, so the takeover and the acquire agree. Lock
    age is only half the verdict: take_hung_lock's heartbeat veto keeps a live
    holder that is still beating inside its own watchdog budget, however old
    the file is."""
    return min(_pulse_int(settings, "stale_lock_s", 900),
               _pulse_int(settings, "tick_hard_budget_s", 2400))


def holder_progressing(settings, *, now=None, pid_alive=None) -> bool:
    """Is the tick.lock holder provably still working? True only while the
    lock's recorded pid is alive AND either that same pid's heartbeat is
    inside its own watchdog budget - a tick beating that recently is
    progressing mid-step, whatever the lock file's age says - or a verify
    lane `started` marker this pid wrote is inside the lane's own (larger)
    budget: the suite beats only once at lane entry, so without the marker
    check a healthy 2-3 h verify would read as hung at tick_hard_budget_s
    and the pulse would take tick.lock mid-suite. False hands the decision
    back to the lock's pid/age rules; a beat recorded by another pid (a
    leftover file, a re-taken lock) proves nothing about this holder."""
    beat = read_heartbeat(settings.state_dir)
    try:
        pid, started = st._read_lock(Path(settings.lock_file))
    except OSError:
        return False
    now = time.time() if now is None else now
    alive = pid is not None and st._pid_alive(pid, started, pid_alive)
    if isinstance(beat, dict) and alive:
        try:
            beat_at = float(beat.get("beat_at"))
            beat_pid = int(beat.get("pid"))
        except (TypeError, ValueError):
            beat_at, beat_pid = None, None
        if beat_pid == pid and beat_at is not None \
                and now - beat_at < _pulse_int(settings, "tick_hard_budget_s", 2400):
            return True
    if alive:
        try:
            from agentflow_loop import verify_lane_started
            if verify_lane_started.lane_budget_remaining(
                    settings.state_dir, pid=pid, now=now) > 0:
                return True
        except Exception:                                       # noqa: BLE001
            pass
    return False


def take_hung_lock(settings, *, pid_alive=None, now=None) -> str | None:
    """levels.run's lock takeover: state.take_stale_lock's pid/age rules behind
    the heartbeat veto - a live holder still beating inside tick_hard_budget_s
    is a progressing tick, and unlinking its lock used to put two ticks on the
    queue at once. Returns the takeover reason for the caller's log, or None."""
    if holder_progressing(settings, now=now, pid_alive=pid_alive):
        return None
    return st.take_stale_lock(Path(settings.lock_file),
                              takeover_after_s(settings), pid_alive=pid_alive)


class Watchdog:
    """A lock-holding tick's own hang budget.

    start() makes it the active watchdog (note_step begins recording heartbeats
    at "tick start") and arms a daemon timer at hard_budget_s; <= 0 arms nothing
    but still records heartbeats. The budget is PROGRESS-based: a timer that
    fires while the heartbeat is still inside the budget re-arms for the
    remainder, so a healthy long-running step is never aborted mid-work; only
    beat_at silence for a full budget expires the tick. stop() cancels the
    timer, clears the active watchdog and deletes the heartbeat file - the
    caller's finally runs it before release_lock. Usable as a context manager.
    """

    def __init__(self, settings, *, hard_budget_s, on_expire=None,
                 timer_factory=threading.Timer, clock=time.time, log=None):
        self.settings = settings
        self.hard_budget_s = hard_budget_s
        self.on_expire = on_expire or (lambda msg: os._exit(3))
        self.timer_factory = timer_factory
        self.clock = clock
        if log is None:
            def log(line):
                from agentflow_loop import tick      # lazy: tick imports this module
                tick._log(settings, line)
        self._log = log
        self._timer = None
        self._started = clock()

    def _arm(self, delay_s: float) -> None:
        self._timer = self.timer_factory(delay_s, self._expire)
        self._timer.daemon = True               # never what a test suite waits on
        self._timer.start()

    def start(self) -> None:
        global _active
        _active = self
        note_step("tick start", clock=self.clock)
        try:
            armed = float(self.hard_budget_s) > 0
        except (TypeError, ValueError):
            armed = False
        if armed:
            self._arm(self.hard_budget_s)

    def stop(self) -> None:
        global _active
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if _active is self:
            _active = None
        try:
            heartbeat_path(self.settings.state_dir).unlink(missing_ok=True)
        except OSError:
            pass

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.stop()
        return False

    def _expire(self) -> None:
        """The timer ran out. Re-check the heartbeat first: a beat by THIS
        process younger than hard_budget_s means the tick is still moving
        mid-step, so the timer re-arms for the remainder instead of killing a
        healthy run. A stopped or superseded watchdog's leftover timer is
        inert. On a real expiry the heartbeat names the step it last entered,
        and claims/lock are released BEFORE on_expire because the default is
        os._exit, which skips every finally the callers wrote - each release is
        wrapped so one failure cannot skip the next. Both releases are gated on
        the lock still naming this pid: after a pulse takeover the lock is the
        NEW tick's, and freeing it would cut the healthy replacement loose."""
        if _active is not self:
            return
        snapshot = read_heartbeat(self.settings.state_dir)
        if isinstance(snapshot, dict):
            try:
                beat_at = float(snapshot.get("beat_at"))
                ours = int(snapshot.get("pid")) == os.getpid()
            except (TypeError, ValueError):
                beat_at, ours = None, False
            if ours and beat_at is not None:
                try:
                    remaining = float(self.hard_budget_s) - (self.clock() - beat_at)
                except (TypeError, ValueError):
                    remaining = 0.0
                if remaining > 0:
                    self._arm(remaining)            # still beating: progress, not a hang
                    return
        step, started = "unknown", self._started
        if isinstance(snapshot, dict):
            step = str(snapshot.get("step") or "unknown")
            try:
                started = float(snapshot.get("step_started"))
            except (TypeError, ValueError):
                pass
        # The verify lane exemption (Verify_Lane_Tick_Budget): a suite run in
        # flight holds a `started` marker carrying the run's REAL ceiling - a
        # kill at the tick's hard budget used to reap healthy 2+ hour verifies
        # mid-suite. While that marker is inside its own bound the expiry is a
        # kill-SKIP (warned, re-armed to the lane's remaining budget), never a
        # silent pass: a lane past its own limit still dies here.
        try:
            from agentflow_loop import verify_lane_started
            lane_left = verify_lane_started.lane_budget_remaining(
                self.settings.state_dir, pid=os.getpid(), now=self.clock())
        except Exception:                                       # noqa: BLE001
            lane_left = 0.0
        if lane_left > 0:
            try:
                self._log(f"tick budget reached in step {step} - verify lane "
                          f"run holds {int(lane_left)}s of its own budget; "
                          "not killing")
            except Exception:                                   # noqa: BLE001
                pass
            try:
                self._arm(min(float(lane_left), float(self.hard_budget_s)))
            except (TypeError, ValueError):
                self._arm(float(lane_left))
            return
        # A real expiry: before os._exit skips every finally, stamp each live
        # `started` marker this pid owns as tick-killed - teardown-by-owner,
        # distinguishable from death-by-process, so the next pass retries the
        # head instead of burying it under a `died` report.
        try:
            from agentflow_loop import verify_lane_started
            verify_lane_started.mark_tick_killed(
                self.settings.state_dir, pid=os.getpid(), step=step,
                now=self.clock())
        except Exception:                                       # noqa: BLE001
            pass
        message = f"tick hung {int(self.clock() - started)}s in step {step}"
        try:
            _record_hang(self.settings, step)
        except Exception:                                       # noqa: BLE001
            pass
        try:
            self._log(message)
        except Exception:                                       # noqa: BLE001
            pass
        try:
            pid, _started = st._read_lock(Path(self.settings.lock_file))
        except OSError:
            pid = None
        if pid == os.getpid():
            try:
                release_holder_claims(self.settings.state_dir)
            except Exception:                                       # noqa: BLE001
                pass
            try:
                st.release_lock(self.settings.lock_file)
            except Exception:                                       # noqa: BLE001
                pass
        self.on_expire(message)


def hung_tick_report(settings, *, now: float | None = None, pid_alive=None,
                     hard_budget_s=None) -> str | None:
    """The "tick hung {N}s in step {X}" line for a tick.lock holder that is
    alive but has not beaten in hard_budget_s - the line the doctor surfaces.

    None when there is no lock, the holder is dead (take_stale_lock owns that
    case) or unreadable, the beat is fresh (a long step still progressing), or
    the step is under budget. N is now - heartbeat.step_started with the step
    from the heartbeat; with no heartbeat it is now - lock mtime and the step is
    "unknown"."""
    now = time.time() if now is None else now
    if hard_budget_s is None:
        hard_budget_s = getattr(getattr(settings, "pulse", None),
                                "tick_hard_budget_s", 2400) or 2400
    lock = Path(settings.lock_file)
    try:
        pid, started = st._read_lock(lock)
        mtime = lock.stat().st_mtime
    except OSError:
        return None
    if pid is None or not st._pid_alive(pid, started, pid_alive):
        return None
    step, n = "unknown", now - mtime
    beat = read_heartbeat(settings.state_dir)
    if isinstance(beat, dict):
        try:
            step_started = float(beat.get("step_started"))
            beat_at = float(beat.get("beat_at"))
        except (TypeError, ValueError):
            pass
        else:
            if now - beat_at < hard_budget_s:
                return None       # still beating: a slow step, not a hung one
            step, n = str(beat.get("step") or "unknown"), now - step_started
    if n < hard_budget_s:
        return None
    # A verify lane suite inside its own started-marker budget is a slow
    # step, not a hung tick - the same exemption take_hung_lock honors, so
    # the doctor does not cry wolf over a healthy 2-3 h verify (and the hang
    # streak below is not fed by it).
    try:
        from agentflow_loop import verify_lane_started
        if verify_lane_started.lane_budget_remaining(
                settings.state_dir, pid=pid, now=now) > 0:
            return None
    except Exception:                                           # noqa: BLE001
        pass
    repeat = _hang_streak(settings.state_dir, step)
    suffix = (f" (x{repeat} repeats)" if repeat >= HANG_REPORT_AT else "")
    return f"tick hung {int(n)}s in step {step}{suffix}"


def hang_checks(settings, *, now=None, pid_alive=None) -> list[tuple[bool, str]]:
    """The doctor's hung-tick row: [(False, "tick hung ...")] or []."""
    report = hung_tick_report(settings, now=now, pid_alive=pid_alive)
    return [(False, report)] if report else []


def last_step_line(state_dir, *, now: float | None = None, pid=None) -> str | None:
    """The "last step 'X' at Ns" suffix the takeover and liveness-reap log
    lines carry: the step the heartbeat last recorded and how long it has run.

    None on a missing/corrupt heartbeat. `pid`, when given, must match the
    beat's - a leftover file is never attributed to the process just ended.
    A beat with no usable step_started still names its step, without the age."""
    beat = read_heartbeat(state_dir)
    if not isinstance(beat, dict):
        return None
    if pid is not None:
        try:
            if int(beat.get("pid")) != int(pid):
                return None
        except (TypeError, ValueError):
            return None
    step = str(beat.get("step") or "unknown")
    try:
        started = float(beat.get("step_started"))
    except (TypeError, ValueError):
        return f"last step '{step}'"
    now = time.time() if now is None else now
    return f"last step '{step}' at {max(0, int(now - started))}s"
