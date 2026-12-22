"""Apply a janitor Pace to a pass config.

The copy returned here changes time and count knobs only: pass/kind budgets,
max_per_pass, kind order and the trash folder cap. It never flips enabled,
dry_run, a kind toggle, an apply flag, a proof, a protected path or retention,
and a disabled kind is never enabled or pace-deferred.
"""

from __future__ import annotations

import copy

from agentflow_loop.janitor_pace import cost_class

PRESSURE_FIRST = ("disk_pressure", "done_worktrees")


def _num(value, default=0.0):
    if isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _scale(pace, cls: str) -> float:
    table = getattr(pace, "kind_scale", None) or {}
    return _num(table.get(cls), 1.0)


def _enabled(cfg: dict, kind: str) -> bool:
    kinds = cfg.get("kinds") if isinstance(cfg, dict) else {}
    return bool(kinds.get(kind, False)) if isinstance(kinds, dict) else False


def _defer_reason(pace, cls: str) -> str:
    reasons = [str(r) for r in (getattr(pace, "reasons", None) or [])]
    if cls == "heavy" and not bool(getattr(pace, "heavy_allowed", True)):
        for reason in reasons:
            if reason.startswith("ram "):
                return reason
    return reasons[0] if reasons else "pace inputs"


def apply(cfg: dict, pace, kinds) -> tuple[dict, list, list]:
    """(cfg2, order, deferred) for one pass.

    `kinds` is the ordered candidate list for this pass (normally KINDS filtered
    to the requested set). Pressure moves disk_pressure and done_worktrees to
    the front; every other level keeps that order. Deferrals are enabled kinds
    only, in that same candidate order."""
    cfg2 = copy.deepcopy(cfg)
    order = list(kinds)
    level = str(getattr(pace, "level", "normal") or "normal")
    if level == "pressure":
        first = [k for k in PRESSURE_FIRST if k in order]
        order = first + [k for k in order if k not in first]

    pass_budget = max(0.0, _num(getattr(pace, "pass_budget_s", 0.0)))
    floor = max(0.0, _num(getattr(pace, "floor_s", 20.0), 20.0))
    cfg2["pass_budget_s"] = pace.pass_budget_s
    cfg2["max_per_pass"] = max(1, int(_num(getattr(pace, "max_per_pass", 1), 1)))
    budgets = cfg2.get("kind_budget_s")
    if isinstance(budgets, dict):
        scaled = {}
        for kind, share in budgets.items():
            static_share = _num(share)
            scale = _scale(pace, cost_class(kind))
            if static_share <= 0:
                scaled[kind] = share          # no per-kind cap stays no cap
                continue
            value = static_share * scale
            if pass_budget > 0:
                value = min(value, pass_budget)
            # The floor never lifts a share above its own static value, and a
            # scale at or below 1 never exceeds the static share.
            value = max(value, min(floor, static_share))
            scaled[kind] = value if scale > 1.0 else min(value, static_share)
        cfg2["kind_budget_s"] = scaled

    heavy_allowed = bool(getattr(pace, "heavy_allowed", True))
    deferred = []
    for kind in order:
        if not _enabled(cfg, kind):
            continue
        cls = cost_class(kind)
        blocked = (level == "busy" and cls != "cheap") or (cls == "heavy" and not heavy_allowed)
        if blocked:
            deferred.append(f"{kind}: paced ({level}: {_defer_reason(pace, cls)})")
    if level == "busy":
        cfg2["purge_max_folders"] = min(max(0, int(_num(cfg2.get("purge_max_folders"), 1))), 1)
    return cfg2, order, deferred


def line(pace, static_budget_s, deferred=()) -> str:
    """The compact human line carried in out, the pass record and --report."""
    level = str(getattr(pace, "level", "normal") or "normal")
    reasons = ", ".join(str(r) for r in (getattr(pace, "reasons", None) or []))
    head = f"pace: {level}" + (f" ({reasons})" if reasons else "")
    budget = _num(getattr(pace, "pass_budget_s", 0.0))
    static = _num(static_budget_s)
    out = f"{head} budget {budget:g}s of {static:g}s"
    heavy_deferred = not bool(getattr(pace, "heavy_allowed", True)) or any(
        cost_class(str(d).split(":", 1)[0]) == "heavy" for d in deferred or ())
    if heavy_deferred:
        out += ", heavy deferred"
    return out


def trace(pace, inputs=None) -> dict:
    """The compact pass-record record: level, budget, reasons, volume tiers and
    confidence. It is embedded in janitor.jsonl's pass row; no new ledger."""
    inputs = inputs if isinstance(inputs, dict) else {}
    volumes = inputs.get("volumes")
    return {"level": getattr(pace, "level", "normal"),
            "budget_s": getattr(pace, "pass_budget_s", None),
            "reasons": list(getattr(pace, "reasons", None) or []),
            "volumes": list(volumes) if isinstance(volumes, (list, tuple)) else [],
            "confidence": getattr(pace, "confidence", "unknown")}
