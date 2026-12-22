"""The no-slot fast lane for docs-tier work (Verify_Lane_Width P2, shipped
with P1 by owner order 2026-12-06): `agentflow verify-lane --fast`, its own
single-pass process (`agentflow-verify-fast.lock`), serves requests the router
will run at `docs`/`skip` (or allowed `targeted`) with NO heavy_gate.admit
lease and NO heavy_test_slot slot; the suite seam takes a fast slot
(`agentflow-fast-test[.N].lock`).
Enabled by `[verify.fast_lane] enabled = true` AND the brakes on main today
(brake() below). Main has no user-idle (GetLastInputInfo) reader, so the
interactive brake is games.game_active plus power mode gaming/paused. A held
brake skips the pass: nothing claimed, nothing written."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import heavy_gate, heavy_test_slot, verify_lane_fit, verify_router_ops
from agentflow_loop.verify_ledger import SCOPED_MIN_RAM_GB, open_requests

FAST_LOCK = "agentflow-verify-fast.lock"
SLOT_STEM = "agentflow-fast-test"
DEFAULT_SLOTS = 2
_HOLD_MODES = ("gaming", "paused")


def config_of(settings) -> dict:
    """`[verify.fast_lane]`; a malformed value reads as its default."""
    raw = getattr(settings, "verify", None)
    cfg = raw.get("fast_lane") if isinstance(raw, dict) else None
    cfg = cfg if isinstance(cfg, dict) else {}

    def _int(key, default):
        try:
            return max(1, int(cfg.get(key, default)))
        except (TypeError, ValueError):
            return default
    return {"enabled": cfg.get("enabled") is True, "slots": _int("slots", DEFAULT_SLOTS),
            "max_workers": _int("max_workers", 2), "warm_clone": cfg.get("warm_clone") is True}


def default_probes(settings) -> SimpleNamespace:   # the live readers on main
    from agentflow_loop import games, hardware_health, hardware_health_io, power
    return SimpleNamespace(
        profile=lambda: hardware_health.profile(settings),
        thermal=hardware_health_io.read_thermal_zones,
        power_line=hardware_health_io.read_power_line,
        game=lambda: games.game_active(settings),
        mode=lambda: power.current(settings))


def brake(settings, *, log=None, free_ram=None, probes=None) -> str | None:
    """The first engaged brake's reason, or None; probe failure is unreadable."""
    log = log or (lambda line: None)
    if not heavy_gate.ram_ok(settings, log=log, free_ram=free_ram):
        return "ram: below the heavy floor"
    free = heavy_gate._free(free_ram or heavy_gate._free_ram)
    if free is None or not verify_lane_fit.fits(
            SCOPED_MIN_RAM_GB + heavy_gate.mode_floor(settings), free):
        return f"ram: under {SCOPED_MIN_RAM_GB:g} GB scoped need above the floor"
    probes = probes or default_probes(settings)
    from agentflow_loop import hardware_profile
    prof = probes.profile()
    laptop = prof.device_class in hardware_profile.LAPTOP_FAMILY
    try:
        zones = probes.thermal()
    except Exception:                                                # noqa: BLE001
        zones = None
    if zones:
        if max(zones) >= float(prof.thermal_warn_c):
            return f"thermal: {max(zones):g} C >= warn {prof.thermal_warn_c:g} C"
    elif laptop:
        return "thermal: unreadable on a laptop-family device"
    try:
        line = probes.power_line()
    except Exception:                                                # noqa: BLE001
        line = None
    if (laptop or prof.require_ac_for_full) and line != "ac":
        return f"battery: power line {line or 'unreadable'}"
    try:
        hit, why = probes.game()
    except Exception:                                                # noqa: BLE001
        hit, why = False, ""
    if hit:
        return f"interactive: {why}"
    mode = str(probes.mode() or "")
    return f"interactive: power mode {mode}" if mode in _HOLD_MODES else None


def fast_lane_enabled(settings, *, log=None, free_ram=None, probes=None) -> bool:
    """True when `[verify.fast_lane] enabled` and no brake holds; logs why not."""
    log = log or (lambda line: None)
    if not config_of(settings)["enabled"]:  # dark by default
        return False
    try:
        why = brake(settings, log=log, free_ram=free_ram, probes=probes)
    except Exception as exc:                                         # noqa: BLE001
        why = f"brake probes unavailable ({type(exc).__name__}) - lane dark"
    if why:
        log(f"fast lane: held - {why}")
    return why is None


def status(settings) -> str:
    cfg = config_of(settings)
    return f"enabled, {cfg['slots']} slot(s)" if cfg["enabled"] else "off"


def is_fast_tier(tier: str, settings, repo: str = "") -> bool:
    """verify._verify's slot choice: a fast-class suite takes a fast slot,
    never a heavy one, once the fast lane is enabled in config."""
    return verify_router_ops.fast_tier(settings, repo, tier) \
        and config_of(settings)["enabled"]


def guarded(run, *, verb: str, settings=None, state_dir=None):
    """heavy_test_slot.guarded on the fast slots (`agentflow-fast-test[.N]`)."""
    slots = config_of(settings)["slots"]
    return heavy_test_slot.guarded(
        run, verb=verb, settings=settings, state_dir=state_dir, stem=SLOT_STEM,
        slots_cfg=(True, slots, float(heavy_test_slot.config_of(settings)[2])))


def skip_for_heavy(settings, route, repo: str = "") -> bool:
    """A heavy worker leaves a fast-class request for the fast lane - only
    while the fast lane is enabled; disabled, heavy serves it as today."""
    return route is not None and verify_router_ops.fast_tier(
        settings, repo, route.run_tier) and config_of(settings)["enabled"]


def cold_fields(rep, duration_s: float) -> dict:
    """{"cold_s"}: the run's seconds outside the suite (clone, env prep,
    merge) - recorded so the median can decide `warm_clone` (3.2.4)."""
    suite = getattr(rep, "suite_seconds", None)
    if not isinstance(suite, (int, float)) or isinstance(suite, bool):
        return {}
    return {"cold_s": round(max(0.0, float(duration_s) - float(suite)), 1)}


def run_fast(workspace_root, state_dir, holder: str, *, settings, seams=None):
    """One fast pass: the first open fast-class request that fits is claimed
    and run through `_run_request`. None when held, busy or nothing fits."""
    from agentflow_loop import (verify_cloud_lane, verify_lane,
                                verify_lane_expiry, verify_lane_pr_scan)
    seams = seams or verify_lane.default_seams()
    lock = verify_lane._LaneLock(Path(state_dir), name=FAST_LOCK)
    if not lock.try_acquire():
        return None
    try:
        log = lambda line: verify_lane._lane_log(seams, settings, line)  # noqa: E731
        free = getattr(seams, "free_ram", None) or verify_lane._free_ram
        if not verify_lane._accepts_requests(settings) \
                or verify_cloud_lane.serve_enabled(settings) or \
                not fast_lane_enabled(settings, log=log, free_ram=free,
                                      probes=getattr(seams, "probes", None)):
            return None
        ledger = getattr(seams, "ledger", None) or verify_lane.default_ledger(settings)
        if ledger is None:
            return None
        records = ledger.read()
        allowed = verify_lane_pr_scan.allowed_repos(settings)
        now = (getattr(seams, "now", None) or (lambda: datetime.now(timezone.utc)))()
        ttl_s = verify_lane_expiry.request_ttl_s(settings)
        floor = verify_lane._ram_floor(settings)
        for req in open_requests(records):
            if (allowed is not None and str(req.get("repo") or "") not in allowed) \
                    or verify_lane_expiry.is_stale(req, now, ttl_s):
                continue
            route = verify_router_ops.serve_route(seams, settings, workspace_root,
                                                  req, state_dir)
            if route is None or not verify_router_ops.fast_tier(
                    settings, str(req.get("repo") or ""), route.run_tier):
                continue
            need = max(SCOPED_MIN_RAM_GB,
                       verify_lane._request_need(records, req, holder,
                                                 tier=route.run_tier))
            if not verify_lane_fit.fits(need, float(free()), floor):
                log(f"fast lane: request {req['id']} deferred: needs {need:g} GB")
                continue
            if ledger.claim(req["id"], holder):
                log(f"fast lane: serving {req['id']} at tier {route.run_tier}")
                return verify_lane._run_request(workspace_root, holder, settings,
                                                seams, ledger, req, state_dir=state_dir)
        return None
    finally:
        lock.release()


def main(args) -> int:
    from agentflow_loop import config
    settings = config.load(args.config) if getattr(args, "config", None) else config.load()
    holder = getattr(settings, "name", "") or "verify-lane"
    result = run_fast(Path(settings.workspace), settings.state_dir, holder,
                      settings=settings)
    if result is None:
        return print("verify-lane --fast: nothing to do (held, busy or none)") or 0
    print(f"verify-lane --fast: {result['repo']}/{result['branch']} @ "
          f"{result['sha'][:7]} -> {result['outcome']}")
    return 0
