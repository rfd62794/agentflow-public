"""The shared heavy-start admission check: free-RAM floor + the one-at-a-time
lease (heavy_lease), logged once per state change (gate_log).

Three call sites answer the same question now - the verify lane's suite
(`verify_lane.run_one` scan and `_serve_request` request paths), a Devin
launch (`directive_queue_mcp.admission.hold`, through a fail-open late
import), and the verify worker spawn (`lane_spawn.spawn`, RAM half only - the
worker takes the lease itself). Before this, the lane-spawn path checked only
its file lock, so a suite started at 1.4 GB free.

The START floor is `max([harness] heavy_min_free_ram_gb, the mode floor)` - the
default 4.0 GB can only ever RAISE the effective floor, so a gaming mode's lift
still applies. The verify lane's suite-fit headroom uses the mode floor alone
(`verify_lane_requests._ram_floor`), so a suite's measured need is not stacked
on the 4.0 GB start check.
A probe that raises or reads unmeasurable fails closed: the blind 14:46 start
is exactly what a pass would repeat. A short first reading gets one automatic
reclaim attempt (reclaim_auto, cooldown inside) before the refusal - but only
on the real probe: an injected free_ram is a test and never triggers it.

A verify lease only needs to cover a suite's START window: once a suite has
run past `heavy_verify_warm_s` (default 120 s) its RAM is already inside the
free-RAM reading the floor enforces, so a Devin launch is admitted beside it
on the floor's say-so alone - the lease keeps verify-versus-verify exclusion
and the Devin settle window, nothing more.

Every probe, clock, pid check and the state dir come through arguments so
tests use fakes. This module never imports the queue package.
"""

from __future__ import annotations

import os
import time
import uuid
from dataclasses import dataclass

from agentflow_loop import gate_log, heavy_lease

#: [harness] keys - all optional, all read from the raw settings.harness dict
#: (the section has no _KNOWN_KEYS entry, so old processes ignore the keys).
DEFAULT_MIN_FREE_RAM_GB = 4.0       # heavy_min_free_ram_gb
DEFAULT_SETTLE_S = 90               # heavy_settle_s - a Devin launch keeps the lease
DEFAULT_TTL_S = 7200                # heavy_lease_ttl_s - a lease older than this is stale
DEFAULT_VERIFY_WARM_S = 120         # heavy_verify_warm_s - a verify lease blocks a
                                    # Devin launch only this long; <= 0 restores the
                                    # old whole-run block


@dataclass(frozen=True)
class Decision:
    ok: bool
    reason: str          # "" when ok
    kind: str
    lease: str = ""      # the exact lease identity taken; "" when none was


def _harness(settings) -> dict:
    cfg = getattr(settings, "harness", None)
    return dict(cfg) if isinstance(cfg, dict) else {}


def _float_key(settings, key: str, default: float) -> float:
    try:
        return float(_harness(settings).get(key, default))
    except (TypeError, ValueError):
        return default


def _int_key(settings, key: str, default: int) -> int:
    try:
        return int(_harness(settings).get(key, default))
    except (TypeError, ValueError):
        return default


def mode_floor(settings) -> float:
    """The floor _ram_floor always computed: power.mode_limits's
    min_free_ram_gb (gaming lifts it), falling back to settings.limits."""
    try:
        from agentflow_loop import power
        lim = power.mode_limits(settings)
    except Exception:                                                # noqa: BLE001
        lim = getattr(settings, "limits", None)
    try:
        return float(getattr(lim, "min_free_ram_gb", 4.0) or 4.0)
    except (TypeError, ValueError):
        return 4.0


def ram_floor(settings) -> float:
    """The free GB a heavy start needs: the greater of the configured heavy
    floor and the install's mode floor - never below the mode floor."""
    return max(_float_key(settings, "heavy_min_free_ram_gb",
                          DEFAULT_MIN_FREE_RAM_GB),
               mode_floor(settings))


def _free_ram() -> float:
    from agentflow_loop import resources
    return float(resources.free_ram_gb())


def _pid_alive(pid) -> bool:
    """The default pid check when no seam is injected - a bare liveness probe
    (no proc_started proof), good enough for a lease that also has a ttl."""
    if os.name == "nt":
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x00100000, False, int(pid))
        if not handle:
            return False
        try:
            return ctypes.windll.kernel32.WaitForSingleObject(handle, 0) == 258
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
    except OSError:
        return False
    return True


def _free(probe) -> float | None:
    """The free-RAM reading, or None when the probe cannot answer."""
    try:
        return float(probe())
    except Exception:                                                # noqa: BLE001
        return None


def _default_reclaim(settings, need_gb):
    """The real automatic reclaim: one ladder run per refusal, the cooldown
    and ledger inside reclaim_auto (lazy - the gate never pays for it on a
    pass)."""
    from agentflow_loop import reclaim_auto
    return reclaim_auto.attempt(settings, need_gb)


def _free_after_reclaim(settings, free, floor, *, log, free_ram, reclaim):
    """The reading admit/ram_ok decides on after a short first reading got
    ONE automatic reclaim attempt and a re-measure on the same probe.

    Reclaim runs only when a `reclaim` seam was handed in or the probe is
    the real one (free_ram unset): an injected probe is a test or a caller
    that manages memory itself, and behaviour stays byte-identical there.
    `reclaim=False` is the caller's explicit no-reclaim poll. Every failure
    falls back to the ORIGINAL reading, so reclaim can never
    turn a probe it could not read into a pass."""
    if free is None or free >= floor:
        return free
    if reclaim is False:
        return free
    if reclaim is None:
        if free_ram is not None:
            return free
        reclaim = _default_reclaim
    try:
        result = reclaim(settings, floor)
        steps = [str(s) for s in (getattr(result, "steps", None) or [])]
        note = str(getattr(result, "note", "") or "")
        gate_log.note(getattr(settings, "state_dir", None),
                      "heavy-gate:reclaim",
                      "; ".join(steps) or note or "ran, no steps", log)
        fresh = _free(free_ram or _free_ram)
        return free if fresh is None else fresh
    except Exception:                                                # noqa: BLE001
        return free


def ram_ok(settings, *, log, free_ram=None, reclaim=None) -> bool:
    """The RAM half only (no lease): True when free RAM meets ram_floor.
    lane_spawn gates the detached worker spawn on this."""
    state_dir = getattr(settings, "state_dir", None)
    free = _free(free_ram or _free_ram)
    floor = ram_floor(settings)
    free = _free_after_reclaim(settings, free, floor, log=log,
                               free_ram=free_ram, reclaim=reclaim)
    if free is None:
        gate_log.note(state_dir, "heavy-gate:spawn", "free RAM unmeasurable", log)
        return False
    if free < floor:
        gate_log.note(state_dir, "heavy-gate:spawn",
                      f"waiting: {free:.1f} GB free, needs {floor:.1f}", log)
        return False
    gate_log.note(state_dir, "heavy-gate:spawn", "ram ok", log)
    return True


def admit(settings, *, kind, holder, log, free_ram=None, now=None,
          pid_alive=None, pid=None, reclaim=None, need_gb=None) -> Decision:
    """May a heavy thing start now? (a) free RAM >= ram_floor - a probe that
    cannot answer fails closed; (b) heavy_lease.acquire - one start at a time.
    A wait is a Decision, never an exception and never a queue-row write.
    `need_gb` replaces the start floor with max(need_gb, mode_floor) for this
    call only; omitted, every caller keeps the ram_floor behaviour above."""
    state_dir = getattr(settings, "state_dir", None)
    floor = ram_floor(settings) if need_gb is None \
        else max(float(need_gb), mode_floor(settings))
    free = _free(free_ram or _free_ram)
    free = _free_after_reclaim(settings, free, floor, log=log,
                               free_ram=free_ram, reclaim=reclaim)
    if free is None:
        reason = "free RAM unmeasurable"
    elif free < floor:
        reason = f"waiting: {free:.1f} GB free, needs {floor:.1f}"
    else:
        reason = None
    if reason is not None:
        gate_log.note(state_dir, f"heavy-gate:{kind}", reason, log)
        return Decision(False, reason, kind)
    if state_dir is None:
        # No state dir means no lease file is possible: the RAM half still
        # gates, the serialization is best-effort.
        gate_log.note(state_dir, f"heavy-gate:{kind}", "admitted", log)
        return Decision(True, "", kind)
    t = time.time() if now is None else float(now)
    ttl = _int_key(settings, "heavy_lease_ttl_s", DEFAULT_TTL_S)
    settle = _int_key(settings, "heavy_settle_s", DEFAULT_SETTLE_S) \
        if kind == "devin" else None
    warm = _int_key(settings, "heavy_verify_warm_s", DEFAULT_VERIFY_WARM_S)
    alive = pid_alive or _pid_alive
    own = os.getpid() if pid is None else int(pid)
    # A per-start identity: callers pass the install name as `holder`, so the
    # bare name would let two starts (two Devin launches, or Devin + verify)
    # look like one holder and both be admitted.
    lease = f"{kind}:{holder}:{own}:{uuid.uuid4().hex[:8]}"
    if not heavy_lease.acquire(state_dir, lease, kind, own, t, alive, ttl,
                               settle_s=settle,
                               warm_s=warm if kind == "devin" else None):
        held = _blocking_lease(state_dir, t, alive, ttl)
        reason = (f"waiting: {heavy_lease.describe(held, t, warm)} "
                  f"(holder {held.get('holder') or 'unknown'})")
        gate_log.note(state_dir, f"heavy-gate:{kind}", reason, log)
        return Decision(False, reason, kind)
    gate_log.note(state_dir, f"heavy-gate:{kind}", "admitted", log)
    return Decision(True, "", kind, lease)


def _blocking_lease(state_dir, now, pid_alive, ttl_s) -> dict:
    """The live lease record a refused start waited on - the verify record
    first, then the Devin settle record; {} when neither reads live (the
    holder released mid-check, or the guard itself was busy)."""
    for rec in (heavy_lease.read(state_dir), heavy_lease.read_devin(state_dir)):
        if heavy_lease.live(rec, now, pid_alive, ttl_s):
            return rec
    return {}


def release(settings, lease) -> None:
    """Free the lease admit returned (`Decision.lease`) - the counterpart of
    admit; never raises. An empty lease (a pass that admitted nothing) or a
    call with no state dir is a no-op."""
    try:
        state_dir = getattr(settings, "state_dir", None)
        if state_dir is not None and lease:
            heavy_lease.release(state_dir, lease)
    except Exception:                                                # noqa: BLE001
        pass
