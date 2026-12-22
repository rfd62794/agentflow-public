"""The machine-wide heavy-test slot: at most one full pytest suite at a time.

Overnight 2026-11-13 two or three verify runs started side by side on the one
laptop (temp clones `agentflow-verify-*`, ~275 MB each plus a `-n auto` worker
fan-out) and took a 16 GB machine under 2 GB free. The lane already held
`verify_lane.LOCK_NAME` around ITS own pass, but the two entry points that
actually start a suite - `verify._verify` and `precheck_recheck._merged_recheck`
- could each start one beside the lane and beside each other.

This module owns exactly one thing: taking (and waiting for) that slot around a
suite invocation. It adds no RAM policy (that is `heavy_gate`), no lane policy
(that is `verify_lane`) and no new lock primitive - the exclusion is
`verify_lane._LaneLock`, the OS file lock (os_file_lock) the lane uses: the OS
frees it when a holder dies, so there is no stale slot and nothing to steal.

Rules:
  * WAIT, do not refuse: a caller blocks until a slot frees or `timeout_s`
    (default 45 min) elapses, which raises `HeavySlotTimeout`.
  * One log line when it has to wait, naming the holder's pid and verb.
  * A slot whose sidecar is briefly missing or half-written (a holder mid-release
    or mid-acquire) is re-read, never taken as "no holder": a waiter past
    `timeout_s` behind a healthy suite does not give up as that suite finishes.
  * Re-entrant per thread: a caller already inside a slot takes no second one,
    so a nested wrap can never deadlock against itself.
  * Fail-open: no install settings, or no state_dir, means no machine-wide
    identity to serialize on - the suite runs, exactly as before this module.

Config lives in the existing permissive `[verify]` section (registered since
the section exists, so an old process reading a new agentflow.toml sees only
unknown KEYS in a known section - it does not break):

    [verify.heavy_slot]
    enabled = true      # default
    slots = 1           # concurrent full suites allowed outside team hours
    timeout_s = 2700    # wait before raising - unless a live holder is still inside
                        # the suite limit it declared (a 7200 s suite is waited out)
    busy_slots = 1      # slots offered while headroom admission says the box is busy

Order: waiters are served first come, first served (heavy_slot_queue): only the
oldest live waiter may take a freed slot; a dead waiter's ticket is dropped.

Busy rule (Core_Verify_Admit_One_Heavy_Suite): when `headroom_admission.busy`
is true (`[profile] admission = true`, a running profiled app, non-low
confidence - never a clock window) `effective_slots` caps the offered indices
at `busy_slots`. A suite already running on a higher index is never touched; it
finishes and new suites wait for an index below the effective count. Waiting
happens BEFORE the suite's own timeout starts (`guarded` hands the run its full
timeout once the slot is held), so queue time never counts against the suite.

Inside `[verify] office_hours` (default 09:00-17:00 local) the effective slot
count is always 1, whatever `slots` says; a wider value is off-hours width only.
"""

from __future__ import annotations

import functools
import json
import math
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from agentflow_loop import heavy_slot_queue, office_hours, os_file_lock

SLOT_STEM = "agentflow-heavy-test"      # <state_dir>/agentflow-heavy-test[.N].lock
DEFAULT_ENABLED = True
DEFAULT_SLOTS = 1
DEFAULT_BUSY_SLOTS = 1
BUSY_RECHECK_S = 60.0                   # how often a waiter re-reads "busy"
HOLD_MARGIN_S = 600.0                   # slack past a holder's declared suite limit
SIDECAR_SETTLE_S = 10.0                 # how long an offered index may show no readable
                                        # live holder (a holder between its unlink and
                                        # unlock, or between its acquire and its sidecar
                                        # write) before a waiter past timeout_s gives up
DEFAULT_MAX_HOLD_S = 3 * 3600.0         # absolute ceiling on a declared limit (and on
                                        # a waiter ticket's age): [verify.heavy_slot] max_hold_s
DEFAULT_TIMEOUT_S = 45 * 60             # 45 min - longer than a full suite, short
                                        # enough that a wedged holder is not forever
POLL_S = 5.0

_depth = threading.local()              # per-thread re-entrancy; two THREADS still
                                        # serialize against each other (they contend
                                        # on the same file), a nested call does not


class HeavySlotTimeout(RuntimeError):
    """No slot came free within the configured wait."""


def slot_path(state_dir: Path, index: int = 0, stem: str = SLOT_STEM) -> Path:
    return Path(state_dir) / (f"{stem}.lock" if index == 0
                              else f"{stem}.{index}.lock")


def _settings(settings=None):
    """The install's Settings, or None when unconfigured - the same fail-soft
    posture verify._load_settings takes (a bare clone has no agentflow.toml)."""
    if settings is not None:
        return settings
    try:
        from agentflow_loop import config as loop_config
        return loop_config.load()
    except Exception:                                            # noqa: BLE001
        return None


def config_of(settings, *, now=None) -> tuple[bool, int, float]:
    """(enabled, slots, timeout_s) from [verify.heavy_slot]; defaults on anything
    unreadable - a malformed key never stops a suite from running. A wider
    `slots` value is an off-hours width only: inside the local team window
    the effective machine admission is pinned back to one suite."""
    raw = getattr(settings, "verify", None)
    cfg = raw.get("heavy_slot") if isinstance(raw, dict) else None
    cfg = cfg if isinstance(cfg, dict) else {}
    enabled = cfg.get("enabled", DEFAULT_ENABLED)
    enabled = DEFAULT_ENABLED if not isinstance(enabled, bool) else enabled
    try:
        slots = max(1, int(cfg.get("slots", DEFAULT_SLOTS)))
    except (TypeError, ValueError):
        slots = DEFAULT_SLOTS
    if office_hours.active(raw if isinstance(raw, dict) else {}, now=now):
        slots = 1
    try:
        timeout_s = float(cfg.get("timeout_s", DEFAULT_TIMEOUT_S))
    except (TypeError, ValueError):
        timeout_s = float(DEFAULT_TIMEOUT_S)
    return enabled, slots, timeout_s


def _heavy_cfg(settings) -> dict:
    raw = getattr(settings, "verify", None)
    cfg = raw.get("heavy_slot") if isinstance(raw, dict) else None
    return cfg if isinstance(cfg, dict) else {}


def busy_slots_of(settings) -> int:
    """[verify.heavy_slot] busy_slots (default 1, floor 1); anything unreadable
    reads as the default."""
    try:
        return max(1, int(_heavy_cfg(settings).get("busy_slots",
                                                   DEFAULT_BUSY_SLOTS)))
    except (TypeError, ValueError):
        return DEFAULT_BUSY_SLOTS


def max_hold_s_of(settings) -> float:
    """[verify.heavy_slot] max_hold_s: the ceiling no declared suite limit or
    waiter ticket may exceed (default 3 h); a bad value reads as the default."""
    return clamp_limit(_heavy_cfg(settings).get("max_hold_s"),
                       DEFAULT_MAX_HOLD_S) or DEFAULT_MAX_HOLD_S


def clamp_limit(value, ceiling: float = DEFAULT_MAX_HOLD_S) -> float | None:
    """A declared limit as a finite positive number no larger than `ceiling`;
    None for NaN, inf, negative, zero or a non-number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return min(float(value), float(ceiling))


def effective_slots(settings, *, now=None, busy=None) -> int:
    """How many slot indices `slot` may offer right now: the configured `slots`,
    or `busy_slots` (never more than `slots`) while the box is busy. `busy` is a
    seam - a bool, or a callable (settings, now) -> bool; None reads
    headroom_admission.busy. A busy signal that cannot be read FAILS CLOSED to
    `busy_slots` (the box could not be proven idle) and never raises."""
    _enabled, slots, _wait = config_of(settings)
    try:
        if busy is None:
            from agentflow_loop import headroom_admission
            busy = headroom_admission.busy
        is_busy = busy(settings, now) if callable(busy) else bool(busy)
    except Exception:                                            # noqa: BLE001
        is_busy = True
    return min(slots, busy_slots_of(settings)) if is_busy else slots


def _offered(settings, now, busy) -> int:
    """`effective_slots` under the busy-hours cap read at `now` (a datetime;
    None = the local clock). Kept apart because `busy` takes headroom's own
    `now` (an epoch), not the busy-hours clock."""
    return min(config_of(settings, now=now)[1],
               effective_slots(settings, busy=busy))


def live_holders(state_dir, slots: int, pid_alive=None,
                 started_reader=None, stem: str = SLOT_STEM) -> list[dict]:
    """The live holders read off the `.info` sidecars of slot indices
    0..slots-1: [{"index", "pid", "at", "verb", "limit_s"}]. Reads files only (no
    scan, no kill); a gone, mid-write or malformed sidecar, a dead pid and a
    reused pid (the sidecar's recorded start time no longer matches) are
    skipped. `limit_s` is the holder's declared suite limit, or None."""
    out = []
    for i in range(slots):
        try:
            data = json.loads(os_file_lock.info_path(
                slot_path(Path(state_dir), i, stem)).read_text(encoding="utf-8"))
            pid = int(data["pid"])
            at = float(data.get("at") or 0.0)
        except (OSError, ValueError, TypeError, KeyError):
            continue
        if heavy_slot_queue.alive(pid, data.get("proc_started"), pid_alive,
                                  started_reader):
            out.append({"index": i, "pid": pid, "at": at,
                        "verb": str(data.get("verb") or "a test suite"),
                        "limit_s": clamp_limit(data.get("limit_s"), math.inf)})
    return out


def _bound_verdict(state_dir, slots: int,
                   ceiling: float = DEFAULT_MAX_HOLD_S,
                   stem: str = SLOT_STEM) -> str:
    """"within" while a live holder is still inside the suite limit it declared
    (+ HOLD_MARGIN_S): a waiter behind a healthy 7200 s suite keeps waiting
    past its own `timeout_s`. "beyond" when every offered index shows a live
    holder and none is inside a declared limit (no limit declared, or past it:
    wedged) - the wait may time out. "unsettled" when some offered index shows
    no readable live holder: the sidecar is gone or half-written while a holder
    is between its unlink and its unlock (`_LaneLock.release`), or between its
    acquire and its sidecar write - a moment, not a verdict, so the caller
    re-reads instead of giving up on a slot that is about to free. The declared
    limit is clamped to `ceiling` ([verify.heavy_slot] max_hold_s), so a holder
    declaring a huge value, or a sidecar dated in the future, cannot hold
    waiters forever."""
    now = time.time()
    holders = live_holders(state_dir, slots, stem=stem)
    for h in holders:
        lim = clamp_limit(h["limit_s"], ceiling)
        age = now - h["at"]
        if lim is not None and math.isfinite(age) and -60 <= age < lim + HOLD_MARGIN_S:
            return "within"
    return "beyond" if len({h["index"] for h in holders}) >= slots \
        else "unsettled"


def _within_declared_bound(state_dir, slots: int,
                           ceiling: float = DEFAULT_MAX_HOLD_S,
                           stem: str = SLOT_STEM) -> bool:
    """True while a live holder is still inside the suite limit it declared
    (see `_bound_verdict`)."""
    return _bound_verdict(state_dir, slots, ceiling, stem) == "within"


def _state_dir(settings, state_dir):
    if state_dir:
        return Path(state_dir)
    configured = getattr(settings, "state_dir", None)
    return Path(configured) if configured else None


def _holder(state_dir: Path, slots: int, stem: str = SLOT_STEM) -> str:
    """"pid 1234 (verify AgentFlow/branch) since 20:15:03" for the first readable slot file -
    for the one wait line. Never raises; "an unreadable holder" when the file
    is mid-write or gone (the info file is advisory, never a decision)."""
    for i in range(slots):
        try:
            data = json.loads(os_file_lock.info_path(slot_path(state_dir, i, stem))
                              .read_text(encoding="utf-8"))
            since = ""
            try:
                since = " since " + time.strftime(
                    "%H:%M:%S", time.localtime(float(data["at"])))
            except (KeyError, TypeError, ValueError, OverflowError, OSError):
                pass
            return (f"pid {int(data['pid'])} "
                    f"({data.get('verb') or 'a test suite'}){since}")
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return "an unreadable holder"


@contextmanager
def slot(verb: str = "a test suite", *, settings=None, state_dir=None,
         timeout_s: float | None = None, poll_s: float = POLL_S,
         log=print, sleep=time.sleep, clock=time.monotonic, busy=None,
         hold_limit_s: float | None = None,
         stem: str = SLOT_STEM, slots_cfg: tuple | None = None, now=None):
    """Hold the machine-wide heavy-test slot for the body, waiting for it.

    Bypasses (yields straight through) when disabled, when this thread already
    holds one, or when no state_dir resolves. Waiters are served first come,
    first served (heavy_slot_queue). Raises HeavySlotTimeout when no slot frees
    within timeout_s - unless a live holder is still inside the suite limit it
    declared (`hold_limit_s`, recorded in its sidecar). While headroom says
    busy (`effective_slots`), only indices below `busy_slots` are offered.
    `stem`/`slots_cfg` (enabled, slots, timeout_s) let verify_fast_lane reuse
    the primitive for its fast slots: an explicit `slots_cfg` is offered as
    given (no busy/busy-hours cap), and only the heavy stem joins the
    heavy_slot_queue line (its tickets are heavy-test tickets)."""
    settings = _settings(settings)
    enabled, slots, configured_timeout = slots_cfg or config_of(settings, now=now)
    sd = _state_dir(settings, state_dir)
    if not enabled or sd is None or getattr(_depth, "n", 0):
        yield
        return
    limit = float(configured_timeout if timeout_s is None else timeout_s)
    label = "heavy test" if stem == SLOT_STEM \
        else stem.replace("agentflow-", "").replace("-", " ")
    queued = stem == SLOT_STEM
    from agentflow_loop.verify_lane import _LaneLock

    info = {"verb": verb, "proc_started": heavy_slot_queue.proc_started_now()}
    ceiling = max_hold_s_of(settings)
    if clamp_limit(hold_limit_s, ceiling) is not None:
        info["limit_s"] = clamp_limit(hold_limit_s, ceiling)
    started, waited = clock(), False
    if slots_cfg is None:
        slots = _offered(settings, now, busy)
    checked, ticket = started, None
    unsettled = []                         # when the holders first read unsettled
    try:
        while True:
            if not queued or heavy_slot_queue.my_turn(sd, ticket, max_age_s=ceiling):
                for i in range(slots):
                    lock = _LaneLock(sd, name=slot_path(sd, i, stem).name, info=info)
                    if lock.try_acquire():
                        heavy_slot_queue.leave(ticket)
                        ticket, entered = None, False
                        try:
                            if waited:
                                log(f"{label} slot: got a slot after "
                                    f"{int(clock() - started)}s ({verb})")
                            _depth.n = getattr(_depth, "n", 0) + 1
                            entered = True
                            yield
                        finally:
                            if entered:
                                _depth.n -= 1
                            lock.release()
                        return
            if ticket is None and queued:
                ticket = heavy_slot_queue.enqueue(sd, verb)
            if not waited:
                waited = True
                log(f"{label} slot: waiting for {_holder(sd, slots, stem)} "
                    f"before starting {verb}")
            if clock() - started >= limit and _gives_up(
                    _bound_verdict(sd, slots, ceiling, stem), unsettled, clock):
                raise HeavySlotTimeout(
                    f"{label} slot: no slot free after "
                    f"{int(clock() - started)}s (limit {int(limit)}s, slots "
                    f"{slots}); held by {_holder(sd, slots, stem)} - {verb} did not "
                    "start")
            sleep(poll_s)
            if slots_cfg is None and clock() - checked >= BUSY_RECHECK_S:
                checked = clock()                  # busy can flip while we wait
                slots = _offered(settings, now, busy)
    finally:
        heavy_slot_queue.leave(ticket)


def _gives_up(verdict: str, unsettled: list, clock) -> bool:
    """Past timeout_s: give up on "beyond" at once, never on "within", and on
    "unsettled" only once it has lasted SIDECAR_SETTLE_S (a holder whose sidecar
    never appears still lets the wait end). `unsettled` holds the clock reading
    of the first unsettled poll of the current streak; any other verdict ends
    the streak."""
    if verdict != "unsettled":
        unsettled.clear()
        return verdict == "beyond"
    if not unsettled:
        unsettled.append(clock())
    return clock() - unsettled[0] >= SIDECAR_SETTLE_S


def guarded(run, *, verb: str = "a test suite", **kwargs):
    """A `seams.run(command, cwd, timeout)` that takes the slot around each call -
    the same wrapping shape verify._heartbeat_run uses, applied to the suite seam
    only (it is built after the clone and the env prep, so neither is covered)."""
    @functools.wraps(run)
    def wrapped(command, cwd, timeout):
        with slot(verb, hold_limit_s=timeout, **kwargs):
            return run(command, cwd, timeout)
    return wrapped
