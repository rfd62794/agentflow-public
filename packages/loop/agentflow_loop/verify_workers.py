"""verify's `-n` worker arithmetic (Agent_Resource_Tracking items 6-7), split
from verify.py under the 600-line ratchet (2026-10-08).

worker_decision() is the decision as data - the workers count plus the numbers
and caps that produced it; worker_count() is the int the suite command needs;
_workers_why() renders the one-line reason the verify output carries. The caps:
min(cores, free / per-worker), then the free-RAM reserve floor
(free - min_free_ram_mb) / per-worker, applied to every path including an
explicit [verify] workers - a starved machine runs serial rather than not at
all. The user's headroom caps apply on the same paths: [verify] reserve_cores
(default 25% of the cores, min 2, at most cores-1) are never used, and the live
CPU load (resources.cpu_load_pct, injectable as cpu_busy_pct) lowers the count
further to floor(cores * (1 - busy)) - reserve; an unreadable load adds no cap.
The per-worker cost is the ledger's measured p90 once enough verify-suite
records exist, else the flat 1.0 GB guess. Inside `[verify] office_hours`
(default 09:00-17:00 local) one final ceiling applies after all of the above:
half the otherwise-resolved count, floor 2, never a raise and never above the
resource-derived count.

verify.py re-imports all four names, so verify.worker_count /
verify.worker_decision / verify._workers_why keep working for callers and
monkeypatching tests unchanged.
"""

from __future__ import annotations

import os

from agentflow_loop import office_hours


def _typical_worker_mb(settings) -> tuple[float, int]:
    """(per-worker MB, sample count) item 6 feeds worker_decision: the ledger's
    p90 of peak_worker_mb over the last [limits] typical_cost_runs verify-suite
    records once >= typical_cost_min_samples exist, else the flat 1024 MB guess
    and 0 - "the existing flat guess unchanged" below the floor. Any read
    failure is the flat guess too."""
    from agentflow_loop import resource_sampler
    try:
        limits = getattr(settings, "limits", None)
        n_runs = int(getattr(limits, "typical_cost_runs",
                            resource_sampler.DEFAULT_TYPICAL_RUNS) or 0) \
            or resource_sampler.DEFAULT_TYPICAL_RUNS
        need = int(getattr(limits, "typical_cost_min_samples",
                           resource_sampler.DEFAULT_MIN_SAMPLES) or 0) \
            or resource_sampler.DEFAULT_MIN_SAMPLES
        state_dir = getattr(settings, "state_dir", None)
        stats = resource_sampler.typical_worker_mb(
            resource_sampler.read_records(resource_sampler.runs_path(state_dir)),
            n_runs=n_runs) if state_dir else None
    except Exception:                                                    # noqa: BLE001
        stats = None
    if stats and stats["n"] >= need and stats.get("p90"):
        return float(stats["p90"]), int(stats["n"])
    return resource_sampler.FLAT_WORKER_MB, 0


def _sample_busy_pct():
    """Current total CPU busy percentage (0-100) from the resources.py sampler, or
    None when it cannot be read - unknown load adds no cap. A module-level seam so
    tests that do not inject cpu_busy_pct never sample the real machine."""
    try:
        from agentflow_loop import resources
        return float(resources.cpu_load_pct())
    except Exception:                                                    # noqa: BLE001
        return None


def _reserve_cores(cfg, cpus: int) -> int:
    """Cores always left free for interactive work: [verify] reserve_cores, default
    25% of the logical cores (minimum 2), never more than cpus - 1 and never < 0."""
    try:
        raw = cfg.get("reserve_cores")
        reserve = int(raw) if raw is not None else max(2, cpus // 4)
    except (TypeError, ValueError):
        reserve = max(2, cpus // 4)
    return max(0, min(reserve, cpus - 1))


def _apply_office_cap(out: dict, cfg: dict, now=None) -> dict:
    """Apply the busy-hours ceiling to the otherwise-final count.

    This is deliberately the last cap in worker_decision, not a second worker
    mechanism: auto arithmetic, explicit `[verify] workers`, the RAM floor,
    reserve_cores and the live-CPU cap all answer first, and 9-5 local only
    lowers that answer (never raises it).
    """
    cap = office_hours.worker_cap(out.get("workers"), cfg, now=now)
    out["office_hours"] = cap is not None
    out["office_cap"] = cap
    if cap is not None:
        out["workers"] = max(1, min(int(out["workers"]), int(cap)))
    return out


def worker_decision(settings, *, cpu_count=None, free_ram_gb=None, mode=None,
                    cpu_busy_pct=None, now=None) -> dict:
    """The default suite's `-n` answer as data (Agent_Resource_Tracking items
    6-7): {"workers", "cpu", "free_mb", "worker_mb", "source", "min_free_mb",
    "configured", "reserve", "busy_pct", "core_cap", "office_cap"} - the
    numbers the verify line names. The final count is the minimum of every cap
    (cores minus the reserve, the live-load cap, the RAM caps, an explicit
    value, the busy-hours cap), floor 1."""
    out = {"workers": 1, "cpu": None, "free_mb": None, "worker_mb": None,
           "source": "", "min_free_mb": None, "configured": None,
           "reserve": None, "busy_pct": None, "core_cap": None,
           "office_cap": None, "office_hours": False}
    if settings is None:
        out["source"] = "no settings"
        return out
    if mode is None:
        try:
            from agentflow_loop import power
            mode = power.effective_mode(settings)
        except Exception:                                                # noqa: BLE001
            mode = None
    if mode in ("gaming", "low", "paused"):
        out["source"] = f"power:{mode}"
        return out
    cfg = getattr(settings, "verify", None) or {}
    raw = cfg.get("workers", "auto")
    cpus = cpu_count() if callable(cpu_count) else cpu_count
    if cpus is None:
        cpus = os.cpu_count() or 1
    if free_ram_gb is None:
        from agentflow_loop import resources
        free_ram_gb = resources.free_ram_gb
    ram = free_ram_gb() if callable(free_ram_gb) else free_ram_gb
    worker_mb, samples = _typical_worker_mb(settings)
    free_mb = float(ram) * 1024
    try:
        min_free = max(0, int(cfg.get("min_free_ram_mb", 2048)))
    except (TypeError, ValueError):
        min_free = 2048
    # Item 6's arithmetic: min(cores, free / per-worker) where per-worker is the
    # measured p90 or the flat 1.0 GB guess. Item 7's cap subtracts the reserve:
    # floor((free - min_free_ram_mb) / per-worker), applied to every path, floor
    # 1 - a starved machine runs serial rather than not at all.
    fit = max(1, min(int(cpus), int(free_mb // worker_mb)))
    cap_free = int(max(0.0, free_mb - min_free) // worker_mb)
    # Headroom for the person at the keyboard, on every path: cores minus the
    # reserve, and what the live CPU load leaves free (floor(cores * (1 - busy))
    # minus the reserve). Unknown load adds no cap.
    reserve = _reserve_cores(cfg, int(cpus))
    cap_cores = max(1, int(cpus) - reserve)
    try:
        if cpu_busy_pct is None:
            busy = _sample_busy_pct()
        else:
            busy = cpu_busy_pct() if callable(cpu_busy_pct) else cpu_busy_pct
        busy = None if busy is None else min(100.0, max(0.0, float(busy)))
    except Exception:                                                    # noqa: BLE001
        busy = None                                  # unknown load adds no cap
    if busy is not None:
        cap_cores = min(cap_cores,
                        max(1, int(int(cpus) * (1 - busy / 100.0)) - reserve))
    out.update({"cpu": int(cpus), "free_mb": round(free_mb, 1),
                "worker_mb": round(worker_mb, 1),
                "source": "measured" if samples else "flat guess",
                "min_free_mb": min_free, "configured": raw,
                "reserve": reserve, "core_cap": cap_cores,
                "busy_pct": None if busy is None else round(busy)})
    if str(raw).strip().lower() == "auto":
        out["workers"] = max(1, min(fit, cap_free, cap_cores))
        return _apply_office_cap(out, cfg, now)
    try:
        configured = max(1, int(raw))
    except (TypeError, ValueError):
        out["workers"] = 1                  # an unparsable value is 1, as before
        return _apply_office_cap(out, cfg, now)
    if samples:
        # Measured: the configured value is a ceiling over the computed fit.
        out["workers"] = max(1, min(fit, cap_free, cap_cores, configured))
    else:
        # Unmeasured: the explicit value stands (as before), bounded only by
        # item 7's free-RAM floor and the core headroom - the construction that
        # can never exhaust the machine or starve its user.
        out["workers"] = max(1, min(configured, cap_free, cap_cores))
    return _apply_office_cap(out, cfg, now)


def worker_count(settings, *, cpu_count=None, free_ram_gb=None, mode=None,
                 cpu_busy_pct=None, now=None) -> int:
    """The pytest `-n` worker count for the default suite - worker_decision's
    `workers` field; see it for the arithmetic and the source naming."""
    return int(worker_decision(settings, cpu_count=cpu_count,
                               free_ram_gb=free_ram_gb, mode=mode,
                               cpu_busy_pct=cpu_busy_pct, now=now)["workers"])


def _workers_why(d: dict) -> str:
    """The one-line reason item 7 puts in the verify output: workers chosen,
    free RAM, per-worker cost and its source, plus the caps that bound it - and
    the headroom numbers (`reserve=7, busy=63%`, `busy=?` when the load could not
    be read) when the decision carries them."""
    if d.get("worker_mb") is None:
        return ""
    head = (f"{d['workers']} (cpu={d['cpu']}, free={d['free_mb'] / 1024:.1f}GB, "
            f"worker={d['worker_mb']:.0f}MB {d['source']}, "
            f"min_free={d['min_free_mb']}MB")
    if d.get("reserve") is None:
        return head + ")"
    busy = "?" if d.get("busy_pct") is None else f"{d['busy_pct']}%"
    team = f", office_cap={d['office_cap']}" if d.get("office_cap") else ""
    return head + f", reserve={d['reserve']}, busy={busy}{team})"
