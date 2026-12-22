"""The `accounts-ok` stamp the flow level dispatches under: read it, refresh it
inside its own small budget, and say so loudly when it goes stale.

The stamp used to be refreshed by exactly two paths: the full tick's account
gate, and a self-heal in the flow level's dispatch gate that ran only at power
full/max and only if the level's own wall-clock budget still had room. On
2026-12-04 neither held: power sat at `normal` (no full tick) and, back at max,
the flow level's 90 s budget was already spent by `watch` before the gate
(`_overrun` skipped the check, "level flow overran ... at step account check"),
so the stamp aged past 65 minutes and dispatch closed silently - the check
itself takes about a second.

Here the refresh runs in every power mode that reaches the gate, bounded by its
OWN budget (CHECK_BUDGET_S, not the level's), and starts NEAR_EXPIRY_MIN minutes
BEFORE the stamp expires, so dispatch never closes on a healthy install. A stamp
that does go stale is one doctor row and one alert line, not just a streak.
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta

from agentflow_loop import hard_stop, tick_watchdog

STAMP_FILE = "accounts-ok"

#: The account check's own wall-clock bound (the CLI probes take ~1 s; a hung
#: one is abandoned, not waited on).
CHECK_BUDGET_S = 20.0

#: Refresh when the stamp is this close to expiry, so a stamp that is still
#: valid never lapses between two passes.
NEAR_EXPIRY_MIN = 15

#: The worker of a check abandoned at CHECK_BUDGET_S, while it may still run. A
#: new check waits until it has finished, so a hung CLI costs its budget once per
#: hang, not once per pass, and leaves at most one abandoned thread behind.
_abandoned = None
_abandoned_lock = threading.Lock()


def reset() -> None:
    """Forget any abandoned check (tests: no test inherits another's fake worker)."""
    global _abandoned
    with _abandoned_lock:
        _abandoned = None


def fresh_for(settings) -> timedelta:
    """How long a stamp stays valid: two full-tick intervals plus 5 minutes."""
    return timedelta(minutes=2 * settings.pulse.full_minutes[1] + 5)


def read(settings) -> datetime | None:
    try:
        return datetime.fromisoformat(
            (settings.state_dir / STAMP_FILE).read_text(encoding="utf-8").strip())
    except (OSError, ValueError, TypeError):
        return None


def refresh(settings, now: datetime, *, spawn=None, clock=None) -> tuple[bool, list[str]]:
    """Run the account check inside CHECK_BUDGET_S; (True, []) after a clean check
    wrote the stamp, else (False, [names of what failed or "timeout"]). While a
    check abandoned at its budget is still running, no new one starts: (False,
    ["previous check still running"]) at no cost. Only a clean
    check writes the stamp, and only the tick sends the "AgentFlow did not run"
    alert - the flow level never does."""
    global _abandoned
    from agentflow_loop import accounts
    with _abandoned_lock:
        if _abandoned is not None:
            try:
                still_running = not _abandoned.wait(0)
            except Exception:                                       # noqa: BLE001
                still_running = False
            if still_running:
                return False, ["previous check still running"]
            _abandoned = None
    tick_watchdog.note_step("account check")

    def check():
        try:
            return accounts.check_all(settings)
        except Exception as exc:                                    # noqa: BLE001
            return [accounts.AccountCheck(False, "accounts", str(exc))]

    # The install's [pulse] step_kill_grace_s, as every other levels step uses
    # (levels._step_kill_grace_s; levels imports this module, so read it here).
    kwargs = {"timeout_s": CHECK_BUDGET_S, "spawn": spawn,
              "kill_grace_s": getattr(getattr(settings, "pulse", None),
                                      "step_kill_grace_s", None)}
    if clock is not None:
        kwargs["clock"] = clock
    outcome = hard_stop.run_level(check, **kwargs)
    if outcome.timed_out:
        with _abandoned_lock:
            _abandoned = outcome.worker
        return False, [f"timeout after {int(CHECK_BUDGET_S)}s"]
    if outcome.error is not None:
        return False, [str(outcome.error)]
    failed = [c.tool for c in outcome.value or [] if not c.ok]
    if failed:
        return False, failed
    (settings.state_dir / STAMP_FILE).write_text(now.isoformat(timespec="seconds"),
                                                 encoding="utf-8")
    return True, []


def alert_once(settings, state: dict, now: datetime, reason: str, log) -> None:
    """One ALERT line per stale episode (keyed on the stamp it is stale from), not
    one per pass: levels.json's dispatch_skipped streak counts passes, this names
    the cause where the log is read."""
    stamp = read(settings)
    key = stamp.isoformat(timespec="seconds") if stamp else "none"
    if state.get("accounts_stamp_alert") == key:
        return
    state["accounts_stamp_alert"] = key
    age = f"{int((now - stamp).total_seconds() // 60)} min old" if stamp else "missing"
    log(settings, f"ALERT accounts-ok stamp is {age} (limit "
                  f"{int(fresh_for(settings).total_seconds() // 60)} min): dispatch is "
                  f"closed - {reason}")


def doctor_checks(settings, now: datetime | None = None) -> list[tuple[bool, str]]:
    """`accounts stamp:` rows: a warn once the stamp is past its limit (dispatch is
    closed), and nothing while it is fresh or the install has never stamped."""
    now = now or datetime.now()
    stamp = read(settings)
    if stamp is None:
        return []
    age = now - stamp
    limit = fresh_for(settings)
    if age <= limit:
        return []
    return [(False, f"accounts stamp: accounts-ok is {int(age.total_seconds() // 60)} min "
                    f"old (limit {int(limit.total_seconds() // 60)} min) - the flow "
                    "level has closed dispatch")]
