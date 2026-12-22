"""verify_light_slot: a default-off SECOND verify slot for one light request
beside the one heavy suite (Resource_Aware_Verify_Slots_Directive, first
work package).

`run_one` takes the install-global lane lock for a whole pass, so while a
full suite runs every other pass returns None - a docs-tier request waited
2 h behind pid 3800 with 4-6 GB of RAM idle. `serve_beside` is what `run_one`
calls when it did NOT get that lock: with `[verify] light_slots = 1` it may
serve ONE light-tier request, and ONLY when every proof holds:

- a live, warm VERIFY heavy lease is held by another pid (never a light run
  with no heavy to be beside: the lane's normal path owns that case; never
  while a Devin start is settling; never while the heavy's own start window
  is still landing its RAM),
- the declared tier is docs / skip / targeted / test-only (a declared `full`
  is a ceiling-less request and stays heavy), its footprint is measured
  where it matters and under MAX_LIGHT_NEED_GB,
- free RAM minus the heavy run's measured need stays above the floor:
  floor = max(the heavy-start floor, the mode floor, the suite governor's
  resource-kill floor) - so the heavy run is never pushed under the line
  that gets it resource-killed,
- CPU load is under the ceiling (itself capped under the governor's hot
  line), and
- the one light slot (an OS file lock - the OS frees it on a death) is free.

Any probe that raises, reads 0/NaN, or any unreadable state is a DENY. The
light run bypasses heavy_test_slot's wait through its own re-entrancy depth
(the light slot and the margins above are its exclusion instead), so it never
queues behind the heavy suite's pytest slot. Unset or 0 `light_slots`
returns None before touching anything: byte-identical to today.

Every probe, clock, pid check and the request runner come through arguments
so tests use fakes. The decision is a pure function (`decide`).
"""

from __future__ import annotations

import math
import os
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

LOCK_NAME = "verify-light-slot.lock"
LIGHT_TIERS = frozenset({"docs", "skip", "targeted", "test-only"})
MEASURED_TIERS = frozenset({"targeted", "test-only"})   # run pytest: need a measurement
MAX_LIGHT_NEED_GB = 3.0        # a request at or over this is not light
MIN_LIGHT_NEED_GB = 2.0        # never below the scoped default footprint
DEFAULT_MARGIN_GB = 0.0
DEFAULT_MAX_CPU_PCT = 85.0
DEFAULT_WARM_S = 120.0         # the heavy's start window (heavy_gate's default)
DEFAULT_LEASE_TTL_S = 7200.0


def config_of(settings) -> tuple[int, float, float, float]:
    """(light_slots, margin_gb, max_cpu_pct, heavy_reserve_frac) from
    `[verify]`. slots: 0 (off) unless a positive int, clamped to 1; a bad
    value reads as off. Every other bad value falls back to its default."""
    raw = getattr(settings, "verify", None)
    cfg = raw if isinstance(raw, dict) else {}

    def num(key, default):
        try:
            v = float(cfg.get(key, default))
        except (TypeError, ValueError):
            return default
        return default if math.isnan(v) else v

    try:
        slots = min(1, max(0, int(cfg.get("light_slots", 0))))
    except (TypeError, ValueError):
        slots = 0
    cpu = num("light_max_cpu_pct", DEFAULT_MAX_CPU_PCT)
    return (slots, max(0.0, num("light_ram_margin_gb", DEFAULT_MARGIN_GB)),
            cpu if cpu > 0 else DEFAULT_MAX_CPU_PCT,
            min(1.0, max(0.0, num("light_heavy_reserve_frac", 1.0))))


def decide(*, slots: int, light_held: bool, heavy_ok: bool, heavy_why: str,
           free_gb, floor_gb: float, heavy_reserve_gb: float, need_gb: float,
           margin_gb: float, cpu_pct, max_cpu_pct: float) -> tuple[bool, str]:
    """Pure admission: (ok, reason). Rules in order; every unknown denies."""
    if slots < 1:
        return False, "light slots off"
    if not heavy_ok:
        return False, heavy_why or "no live heavy lease to run beside"
    if light_held:
        return False, "light slot full"
    if free_gb is None or not free_gb > 0:
        return False, "free RAM unmeasurable"
    need = max(float(need_gb), MIN_LIGHT_NEED_GB)
    required = floor_gb + heavy_reserve_gb + need + margin_gb
    if free_gb < required:
        return False, f"light needs {required:.1f} GB free, have {free_gb:.1f}"
    if cpu_pct is None:
        return False, "CPU unmeasurable"
    if cpu_pct > max_cpu_pct:
        return False, f"CPU {cpu_pct:.0f}% over {max_cpu_pct:.0f}%"
    return True, ""


def _num_probe(fn):
    """A positive finite float, or None for a raise / 0 / NaN / non-number."""
    try:
        v = float(fn())
    except Exception:                                            # noqa: BLE001
        return None
    return v if v > 0 and math.isfinite(v) else None


def _cpu_probe(fn):
    """CPU %, or None on a raise / NaN. 0.0 is a real (idle) reading."""
    try:
        v = float(fn())
    except Exception:                                            # noqa: BLE001
        return None
    return v if math.isfinite(v) and v >= 0 else None


def floor_gb(settings) -> float:
    """The free GB the heavy run must keep: never below the heavy-start floor
    (which is never below the mode floor) nor the governor's resource-kill
    floor (`[verify.governor] min_free_ram_mb`)."""
    from agentflow_loop import heavy_gate
    floor = heavy_gate.ram_floor(settings)
    try:
        from agentflow_loop import verify_gov
        floor = max(floor, float(verify_gov.config_of(settings).min_free_ram_mb)
                    / 1024.0)
    except Exception:                                            # noqa: BLE001
        floor = max(floor, 1.0)
    return floor


def ceiling_pct(settings, max_cpu_pct: float) -> float:
    """The CPU ceiling, held under the governor's hot line so a light start
    can never be what tips the heavy run into `hot`."""
    try:
        from agentflow_loop import verify_gov
        return min(max_cpu_pct,
                   float(verify_gov.config_of(settings).hot_cpu_pct) - 1.0)
    except Exception:                                            # noqa: BLE001
        return max_cpu_pct


def light_need(records, req: dict, holder: str) -> float | None:
    """The GB a light request needs, or None when it is not light: a tier
    outside LIGHT_TIERS (a declared `full`, an absent tier, anything unknown),
    an unmeasured pytest tier, or a footprint at/over MAX_LIGHT_NEED_GB."""
    from agentflow_loop.verify_ledger import suite_footprint_gb
    tier = str(req.get("tier") or "full")
    if tier not in LIGHT_TIERS:
        return None
    try:
        measured = suite_footprint_gb(records, str(req.get("repo") or ""), tier,
                                      install=holder)
    except Exception:                                            # noqa: BLE001
        measured = None
    if tier in MEASURED_TIERS and not measured:
        return None
    need = max(MIN_LIGHT_NEED_GB, float(measured or 0))
    return need if need < MAX_LIGHT_NEED_GB else None


def heavy_need_gb(records, holder: str) -> float:
    """The running heavy suite's measured need on this install: the newest
    measured full-tier footprint (any repo), never below the 3 GB default."""
    from agentflow_loop.verify_ledger import footprint_need_gb
    measured = None
    for rec in reversed(records or []):
        try:
            if rec.get("type") == "result" and rec.get("install") == holder \
                    and (rec.get("tier") or "full") == "full" \
                    and rec.get("used_ram_gb"):
                measured = float(rec["used_ram_gb"])
                break
        except Exception:                                        # noqa: BLE001
            continue
    return footprint_need_gb(measured, "full")


def heavy_state(settings, state_dir, now: float, pid_alive) -> tuple[bool, str]:
    """(True, "") only for a live, warm verify lease held by another pid and
    NO live Devin lease; anything unreadable is (False, why)."""
    from agentflow_loop import heavy_gate, heavy_lease
    try:
        ttl = float(heavy_gate._int_key(settings, "heavy_lease_ttl_s",
                                        int(DEFAULT_LEASE_TTL_S)))
        warm = float(heavy_gate._int_key(settings, "heavy_verify_warm_s",
                                         int(DEFAULT_WARM_S)))
        verify = heavy_lease.read(state_dir)
        devin = heavy_lease.read_devin(state_dir)
        if heavy_lease.live(devin, now, pid_alive, ttl):
            return False, "a Devin heavy start is settling"
        if not heavy_lease.live(verify, now, pid_alive, ttl):
            return False, "no live heavy lease to run beside"
        if verify.get("kind") != "verify":
            return False, "heavy lease is not a verify run"
        if int(verify.get("pid") or 0) == os.getpid():
            return False, "heavy lease is this process's own"
        if now - float(verify.get("since", 0)) < max(warm, 0.0):
            return False, "heavy start window still landing its RAM"
    except Exception:                                            # noqa: BLE001
        return False, "heavy lease unreadable"
    return True, ""


@contextmanager
def _bypass_heavy_slot():
    """A light run must not queue behind the heavy suite's pytest slot: raise
    heavy_test_slot's own per-thread re-entrancy depth for the body."""
    from agentflow_loop import heavy_test_slot
    d = heavy_test_slot._depth
    d.n = getattr(d, "n", 0) + 1
    try:
        yield
    finally:
        d.n -= 1


def serve_beside(workspace_root, state_dir, holder: str, *, seams=None,
                 settings=None, free_ram=None, cpu_pct=None, now=None,
                 pid_alive=None, ledger=None, run_request=None):
    """The run_one hook for 'the lane lock was not ours'. Returns the served
    request's result dict, or None (off, denied, nothing light, or any
    failure - a denied light run is never an error)."""
    slots, margin, max_cpu, frac = config_of(settings)
    if slots < 1 or settings is None or state_dir is None \
            or not bool((getattr(settings, "verify", None) or {})
                        .get("accept_requests")):
        return None
    from agentflow_loop import gate_log, resources, verify_lane

    def log(line):
        verify_lane._lane_log(seams, settings, line)

    def note(why):
        gate_log.note(state_dir, "verify-light", why, log)
        return None

    try:
        return _serve(workspace_root, state_dir, holder, seams, settings,
                      (slots, margin, max_cpu, frac), note,
                      free_ram or resources.free_ram_gb,
                      cpu_pct or resources.cpu_load_pct,
                      now, pid_alive, ledger, run_request)
    except Exception as exc:                                     # noqa: BLE001
        return note(f"denied: {type(exc).__name__}: {exc}")


def _serve(workspace_root, state_dir, holder, seams, settings, cfg, note,
           free_ram, cpu_probe, now, pid_alive, ledger, run_request):
    from agentflow_loop import (heavy_gate, verify_cache, verify_lane,
                                verify_lane_expiry, verify_lane_pr_scan,
                                verify_lane_requests)
    from agentflow_loop.verify_ledger import open_requests
    slots, margin, max_cpu, frac = cfg
    t = time.time() if now is None else float(now)
    alive = pid_alive or getattr(seams, "pid_alive", None) or heavy_gate._pid_alive
    heavy_ok, heavy_why = heavy_state(settings, state_dir, t, alive)
    if not heavy_ok:
        return note(f"denied: {heavy_why}")
    ledger = ledger or getattr(seams, "ledger", None) \
        or verify_lane.default_ledger(settings)
    if ledger is None:
        return note("denied: no request ledger")
    records = verify_cache.ingest_ledger(settings, ledger.read())
    allowed = verify_lane_pr_scan.allowed_repos(settings)
    ttl_s = verify_lane_expiry.request_ttl_s(settings)
    dt = datetime.fromtimestamp(t, timezone.utc)
    live = [r for r in open_requests(records)
            if (allowed is None or str(r.get("repo") or "") in allowed)
            and not verify_lane_expiry.is_stale(r, dt, ttl_s)]
    live.sort(key=lambda r: 0 if verify_lane_requests._priority_of(r, settings)
              == "urgent" else 1)
    lights = [(r, n) for r in live
              if (n := light_need(records, r, holder)) is not None]
    if not lights:
        return note("denied: no light request open")
    lock = verify_lane._LaneLock(Path(state_dir), name=LOCK_NAME,
                                 info={"verb": "verify light", "class": "light"})
    if not lock.try_acquire():
        return note("denied: light slot full")
    try:
        free = _num_probe(free_ram)
        cpu = _cpu_probe(cpu_probe)
        reserve = heavy_need_gb(records, holder) * frac
        floor = floor_gb(settings)
        ceiling = ceiling_pct(settings, max_cpu)
        for req, need in lights:
            ok, why = decide(slots=slots, light_held=False, heavy_ok=True,
                             heavy_why="", free_gb=free, floor_gb=floor,
                             heavy_reserve_gb=reserve, need_gb=need,
                             margin_gb=margin, cpu_pct=cpu, max_cpu_pct=ceiling)
            if not ok:
                note(f"denied: {why}")
                continue
            if not ledger.claim(req["id"], holder):
                continue
            note(f"admitted {req['id']} (tier {req.get('tier')}, "
                 f"need {need:g} GB, free {free:.1f} GB)")
            run = run_request or verify_lane_requests._run_request
            with _bypass_heavy_slot():
                return run(Path(workspace_root), holder, settings, seams,
                           ledger, req, state_dir=state_dir)
        return None
    finally:
        lock.release()
