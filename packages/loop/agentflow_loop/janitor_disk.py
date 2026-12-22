"""The `disk_pressure` janitor kind: free-space tiers driving the janitor's
own trusted actions, in order of reversibility
(Disk_Pressure_Tiers_Janitor_Directive).

housekeeping frees the regenerable first: `uv cache prune`, aged task-output
captures, and done_worktrees on its own proofs. aggressive lowers the floors:
verify_dirs at 1 hour (ctx["verify_min_age_hours"]) and done_worktrees at 10
minutes (a SimpleNamespace copy of settings with the kind's min_age_minutes
overlaid). critical deletes nothing more - it runs the aggressive set and
reports `critical`; the Disk_Admission_Guard_Directive owns the refusal side.

Every reap still goes through the borrowed kind's own proofs, _quarantine and
the pass caps - this kind only chooses WHEN to ask. Cumulativity note: a tier
runs the borrowed kinds ONCE at that tier's floors (aggressive's 10-minute
done_worktrees subsumes housekeeping's 60-minute pass rather than repeating
it).

The last reading lands in <state_dir>/janitor/disk_pressure.json so the
Disk_Report_Doctor_Directive row reads it without rescanning. An absent
disk_free_gb seam makes the kind inert - it contributes nothing to the pass
out and writes no state, the same seam-absence posture _verify_dirs uses
for its extra roots; a seam that cannot answer is the directive's `ok` +
one errors line.
"""

from __future__ import annotations

import dataclasses
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import disk_guard, disk_pressure as dp

KIND = "disk_pressure"

_STATE_NAME = "disk_pressure.json"

#: The lowered floors the aggressive tier applies to the borrowed kinds.
VERIFY_MIN_AGE_HOURS = 1
DONE_WORKTREES_MIN_AGE_MINUTES = 10


def _read_volumes(_volume):
    """The `disk_free_gb` seam's real form: hardware_health_io.read_volumes()'s
    table, which dp.free_gb mines for the configured drive. Lazy like every
    cross-module read the janitor makes."""
    from agentflow_loop import hardware_health_io
    return hardware_health_io.read_volumes()


def extra_seams() -> dict:
    """The disk-pressure readers janitor.default_seams folds in - the real
    volume read, a captured subprocess runner and the uv cache dir - plus
    disk_guard's alert/pause seams: the mailbox send, the power authority
    chain and the mode record read. A test's own seams namespace simply
    omits them: absent means skip, never probe."""
    from agentflow_loop import hardware_alerts, janitor_caches, oversight, power
    return {"disk_free_gb": _read_volumes, "run": janitor_caches.run_argv,
            "uv_cache_dir": janitor_caches.uv_cache_dir_default,
            "send_mail": hardware_alerts._send_mail,
            "may_set_power": oversight.may_set_power,
            "set_power": oversight.power,
            "power_raw": power.read_raw,
            "power_current": power.current}


def _aged_settings(settings, min_age_minutes):
    """A SimpleNamespace copy of `settings` whose [janitor.done_worktrees]
    min_age_minutes is `min_age_minutes` - the directive's one sanctioned way
    to borrow the kind at a lower floor without touching its proofs."""
    raw = getattr(settings, "janitor", None)
    jcfg = dict(raw) if isinstance(raw, dict) else {}
    dw = dict(jcfg.get("done_worktrees") or {})
    dw["min_age_minutes"] = min_age_minutes
    jcfg["done_worktrees"] = dw
    if dataclasses.is_dataclass(settings) and not isinstance(settings, type):
        attrs = {f.name: getattr(settings, f.name)
                 for f in dataclasses.fields(settings)}
    else:
        attrs = dict(vars(settings))
    attrs["janitor"] = jcfg
    return SimpleNamespace(**attrs)


def _save_state(settings, volume: str, free, tier: str) -> None:
    """The reading for the doctor row: overwritten each logged pass, like
    done_worktrees' own measurement cache. A --dry-run preview writes
    nothing."""
    try:
        p = Path(settings.state_dir) / "janitor" / _STATE_NAME
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(
            {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
             "volume": volume, "free_gb": free, "tier": tier}),
            encoding="utf-8")
    except (OSError, TypeError, AttributeError):
        pass


def _done_worktrees_freed(out, before: int) -> int:
    """Bytes of the candidates a done_worktrees call just marked reapable -
    its reaped rows keep class "reapable" in out["candidates"] (a cap-blocked
    one is rewritten to "keep"), so the new rows' byte total is the action's
    freed figure."""
    return sum(int(c.get("bytes") or 0)
               for c in out.get("candidates", [])[before:]
               if c.get("class") == "reapable")


def disk_pressure(settings, now, seams, out, ctx) -> None:
    """One pass: read the tier, run its action list through the janitor's own
    kinds/helpers, report each action's would_free bytes plus the existing
    per-item lines the borrowed kinds write."""
    from agentflow_loop import janitor, janitor_budget, janitor_caches, janitor_done_worktrees

    reader = getattr(seams, "disk_free_gb", None)
    if reader is None:
        return     # no seam scoped a volume read - the kind is inert, like
                   # _verify_dirs' absent-roots rule: never probe for one and
                   # never publish a reading it did not take
    cfg = dp.config(settings)
    free = dp.free_gb(cfg["volume"], reader)
    t = dp.tier(free, cfg)
    if free is None:
        out["errors"].append(
            f"{KIND}: free space on {cfg['volume']} unreadable - tier 'ok'")
    if ctx["log"]:
        _save_state(settings, cfg["volume"], free, t)
    if ctx["log"] and not ctx["dry_run"]:
        # The admission guard rides this pass's reading (Disk_Admission_
        # Guard): the critical-tier mail and the opt-in auto_pause. Both are
        # seam-gated and fail-soft - neither may stop the cleanup itself.
        try:
            disk_guard.alert(settings, t, free, now, seams)
            disk_guard.maybe_pause(settings, now, seams)
        except Exception as exc:                                     # noqa: BLE001
            out["errors"].append(f"{KIND}: disk_guard failed: {exc}")
    if t == "ok":
        return

    def run_done_worktrees(min_age_minutes):
        st = settings if min_age_minutes is None \
            else _aged_settings(settings, min_age_minutes)
        before = len(out.get("candidates", []))
        janitor_done_worktrees.done_worktrees(st, now, seams, out, ctx)
        return _done_worktrees_freed(out, before)

    def run_verify_dirs():
        before = ctx["caps"]["bytes"]
        janitor._verify_dirs(settings, now, seams, out,
                             {**ctx, "verify_min_age_hours": VERIFY_MIN_AGE_HOURS})
        return ctx["caps"]["bytes"] - before

    dw_min_age = (None if t == "housekeeping"
                  else DONE_WORKTREES_MIN_AGE_MINUTES)
    actions = [
        ("uv_cache_prune", lambda: janitor_caches.uv_cache_prune(
            settings, now, seams, out, ctx, cfg)),
        ("temp_task_outputs", lambda: janitor_caches.temp_task_outputs(
            settings, now, seams, out, ctx, cfg)),
        ("done_worktrees", lambda: run_done_worktrees(dw_min_age)),
    ]
    if t in ("aggressive", "critical"):
        actions.append(("verify_dirs", run_verify_dirs))
    if t == "critical":
        out["reported"].append(
            f"{KIND}: tier=critical free={free:.1f}GB - "
            "nothing more is deleted at this tier")
    for name, fn in janitor_budget.budgeted_rows(ctx, KIND, actions, out):
        try:
            freed = fn()
        except Exception as exc:                                         # noqa: BLE001
            out["errors"].append(f"{KIND}: action {name} failed: {exc}")
            continue
        out["reported"].append(
            f"{KIND}: tier={t} free={free:.1f}GB action={name} "
            f"would_free={freed}")
