"""Eval phase 5: a METR-style 50% time horizon per configuration.

docs/superpowers/specs/2026-09-24-eval-framework.md, "Phase 5": "Success plotted
against `human_minutes` for each agent: a METR-style 50% time horizon, used to
size directives for each agent." METR's horizon is the task length (in human
minutes) at which success falls to 50%; we fit a logistic curve over
ln(human_minutes) to each configuration's trials and report the fitted 50%
point.

- **Fair trials only.** A trial classified infra/suspect/unknown
  (eval_stats.classify) never reaches the fit - a refusal or a dead process
  says nothing about the model's capability at that task length, the same
  fair-trial rule `eval results` applies.
- **The interval is clustered.** The bootstrap resamples TASKS, not trials -
  trials of one task share its length and its difficulty (Miller 2024's
  clustered standard error). A resample whose fit does not produce a finite
  horizon contributes no bound; the CI is reported only when most draws did.
- **Honest about degenerate data.** All-resolved, all-unresolved and
  non-declining fits print a note, never a fabricated number.

Read-only over evals.jsonl and the task.tomls: nothing launches, nothing
writes, nothing spends.
"""

from __future__ import annotations

import json
import math
import random
from pathlib import Path

from agentflow_loop import eval_stats

#: A config needs at least this many fair trials before its horizon is fitted.
MIN_FAIR_TRIALS = 3
#: Bootstrap draws per configuration (task-level resamples).
DEFAULT_DRAWS = 400
#: Report a CI only when this share of draws produced a finite horizon.
CI_MIN_COVERAGE = 0.5


def _log_minutes(records: list[dict], tasks_by_id: dict[str, dict]) -> dict:
    """config -> {task id: (ln human_minutes, [resolved bool per fair trial])}.

    A task without a usable human_minutes (>0) contributes no point - a zero
    or missing estimate is not evidence the task is instant. Trials classified
    other than resolved/unresolved are dropped."""
    out: dict[str, dict] = {}
    for rec in records:
        outcome, _ = eval_stats.classify(rec)
        if outcome not in ("resolved", "unresolved"):
            continue
        task = tasks_by_id.get(str(rec.get("task") or ""))
        minutes = (task or {}).get("human_minutes")
        if not isinstance(minutes, (int, float)) or isinstance(minutes, bool) \
                or minutes <= 0:
            continue
        config = str(rec.get("config") or "")
        entry = out.setdefault(config, {}).setdefault(
            str(rec["task"]), (math.log(float(minutes)), []))
        entry[1].append(bool(rec.get("resolved")))
    return out


#: Weak ridge on the slope only (g1/h11): without it a perfectly separable
#: dataset (every short task resolved, every long one failed) drives b -> -inf
#: and reports no horizon at exactly the case the fit should describe. The
#: penalty keeps b finite; a is unconstrained so the 50% point still lands
#: between the two groups. Too weak to move a non-separable fit.
SLOPE_RIDGE = 0.05


def fit_logistic(pairs: list[tuple[float, bool]], *,
                 iterations: int = 60) -> tuple[float, float] | None:
    """Maximum-likelihood (a, b) of p = sigmoid(a + b·x) by Newton's method on
    the ridge-penalized likelihood (SLOPE_RIDGE), or None when it cannot
    converge - a single x value or a single outcome never enters."""
    if len({x for x, _ in pairs}) < 2 or not pairs:
        return None
    if all(y for _, y in pairs) or not any(y for _, y in pairs):
        return None                                # one outcome: the MLE diverges
    a = b = 0.0
    for _ in range(iterations):
        g0 = g1 = h00 = h01 = h11 = 0.0
        for x, y in pairs:
            z = a + b * x
            p = 1.0 / (1.0 + math.exp(-z)) if -40.0 < z < 40.0 else (0.0 if z < 0 else 1.0)
            w = p * (1.0 - p)
            d = (1.0 if y else 0.0) - p
            g0 += d
            g1 += d * x
            h00 += w
            h01 += w * x
            h11 += w * x * x
        g1 -= 2 * SLOPE_RIDGE * b
        h11 += 2 * SLOPE_RIDGE
        det = h00 * h11 - h01 * h01
        if det <= 1e-12:
            return None
        da = (h11 * g0 - h01 * g1) / det
        db = (h00 * g1 - h01 * g0) / det
        a += da
        b += db
        if abs(da) + abs(db) < 1e-6:
            return a, b
        if abs(a) + abs(b) > 400.0:
            return None
    return None


def horizon_of(fit: tuple[float, float] | None) -> float | None:
    """The ln-scale 50% point turned back into minutes: sigmoid = 0.5 where
    a + b·ln(t) = 0, so t = exp(-a/b). Only a declining fit (b < 0) yields a
    horizon - a flat or rising curve says success does not fall off inside
    the task lengths seen."""
    if fit is None:
        return None
    a, b = fit
    if b >= 0:
        return None
    try:
        return math.exp(-a / b)
    except OverflowError:
        return None


def _pairs(by_task: dict) -> list[tuple[float, bool]]:
    return [(x, y) for x, ys in by_task.values() for y in ys]


def _bootstrap(by_task: dict, *, draws: int, seed: int) -> list[float]:
    """Finite horizons from `draws` task-level resamples, sorted. Tasks are the
    cluster unit: every trial of a resampled task enters together."""
    tasks = list(by_task.items())
    rng = random.Random(seed)
    out = []
    for _ in range(draws):
        sample = rng.choices(tasks, k=len(tasks))
        pairs = [(x, y) for _name, (x, ys) in sample for y in ys]
        h = horizon_of(fit_logistic(pairs))
        if h is not None:
            out.append(h)
    return sorted(out)


def per_config(records: list[dict], tasks_by_id: dict[str, dict], *,
               draws: int = DEFAULT_DRAWS, seed: int = 0,
               min_fair: int = MIN_FAIR_TRIALS) -> list[dict]:
    """One horizon row per config in evals.jsonl, config-sorted."""
    rows = []
    by_config = _log_minutes(records, tasks_by_id)
    for config in sorted(by_config):
        by_task = by_config[config]
        pairs = _pairs(by_task)
        row = {"config": config, "tasks": len(by_task), "fair_trials": len(pairs),
               "horizon_minutes": None, "ci95": None, "note": ""}
        rows.append(row)
        if len(pairs) < min_fair:
            row["note"] = f"too few fair trials ({len(pairs)} < {min_fair})"
            continue
        resolved = sum(1 for _, y in pairs if y)
        if resolved == len(pairs):
            row["note"] = "resolved at every length seen"
            continue
        if resolved == 0:
            row["note"] = "unresolved at every length seen"
            continue
        fit = fit_logistic(pairs)
        h = horizon_of(fit)
        if h is None:
            row["note"] = ("no declining fit" if fit is not None
                           else "fit did not converge (separable or tied data)")
            continue
        row["horizon_minutes"] = round(h, 1)
        draws_h = _bootstrap(by_task, draws=draws, seed=seed)
        if len(draws_h) >= CI_MIN_COVERAGE * draws:
            lo = draws_h[int(0.025 * len(draws_h))]
            hi = draws_h[min(len(draws_h) - 1, int(0.975 * len(draws_h)))]
            row["ci95"] = [round(lo, 1), round(hi, 1)]
        else:
            row["note"] = (f"interval under-covered ({len(draws_h)}/{draws} "
                           "draws produced a horizon)")
    return rows


def report_text(rows: list[dict]) -> str:
    if not rows:
        return "no eval trials with a human_minutes estimate yet - " \
               "`agentflow eval run` on tasks that carry one"
    lines = [f"{'config':30} {'tasks':>5} {'fair':>5}  "
             f"{'horizon min [95% CI]':24} note"]
    for r in rows:
        h = r["horizon_minutes"]
        if h is None:
            cell = f"{'-':>24}"
        elif r["ci95"]:
            cell = f"{h:g} [{r['ci95'][0]:g}-{r['ci95'][1]:g}]"
        else:
            cell = f"{h:g}"
        lines.append(f"{r['config'][:30]:30} {r['tasks']:>5} {r['fair_trials']:>5}  "
                     f"{cell:24} {r['note']}")
    lines.append("the 50% point of a logistic fit over ln(human_minutes) - the "
                 "task length at which the configuration is expected to resolve "
                 "half its trials (METR's time horizon; spec 2026-09-24 phase 5). "
                 "Fair trials only (infra/unknown excluded); the interval "
                 "resamples tasks, not trials.")
    return "\n".join(lines)


def main(args) -> int:
    records = eval_stats.load(eval_stats._evals_file(args))
    from agentflow_loop import eval_economics
    tasks = eval_economics._tasks_by_id()
    rows = per_config(records, tasks,
                      draws=int(getattr(args, "draws", None) or DEFAULT_DRAWS))
    print(json.dumps(rows, indent=2) if getattr(args, "json", False)
          else report_text(rows))
    return 0
