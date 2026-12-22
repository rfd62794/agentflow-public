"""Eval ladder: the cheapest config above each task family's floor, measured.

Model_Ladder_Exploration_Directive (2026-10-10). Every benchmark that varies
the model under a locked harness finds the same shape: a task family has a
reasoning floor, scaffolding cannot rescue a model below it, and above it the
harness multiplies whatever model you pick. This module measures the floor
instead of assuming it.

- **ladder(records, *, families)** - pure over evals.jsonl records: per family,
  one rung per config carrying fair pass@1 and its Wilson interval, pass^3,
  infra share, cost per resolved trial, median minutes and n (fair trials),
  sorted cheapest first. `families` maps task id -> family (task_families()
  builds it from the task.tomls); a record whose task the map does not name
  lands in its own role bucket - eval_matrix's convention, and role == family
  on every task that names a family today.
- **floor(rungs)** - the cheapest config whose Wilson *lower* bound clears
  min_pass with at least min_n fair trials. None when no config does: the
  family needs a frontier model (or more trials), and the report says so
  instead of picking the least-bad rung.
- **ladder run** - `eval run` over several configs in sequence under the same
  D1 budget (used_today counts today's paid Devin trials across every config,
  so the sequence shares the day's eval share), stopping when the share is
  spent and reporting how far each config got. Scaffold parity: every config
  in one run carries the identical resolved type/persona scaffold - the run
  refuses a mix, since a different prompt is a different eval, not a rung.

Read-only except `ladder run`: `agentflow eval ladder` spends nothing. The
ladder is evidence for a lane decision; it changes no lane itself.
"""

from __future__ import annotations

import json
import re
import statistics
from pathlib import Path

from agentflow_loop import eval_economics, eval_run, eval_stats
from agentflow_loop.scorecard import wilson

#: pass^3 - tau-bench's all-k-resolved reliability number, k = 3 per cell like
#: eval_matrix's DEFAULT_K.
PASS_K = 3

#: The floor bar floor() applies: the Wilson *lower* bound of fair pass@1 must
#: clear this, at this many fair trials - documented constants, Robert can move.
MIN_PASS = 0.5
MIN_N = 6


def _family_of(rec: dict, families: dict | None) -> str:
    """The bucket a trial lands in: the task map's family first, else the
    record's own role stamp, else "feature" (eval_tasks.load's default role)."""
    fam = (families or {}).get(str(rec.get("task") or ""))
    return str(fam) if fam else str(rec.get("role") or "feature")


def task_families(tasks_dir: Path | None = None) -> dict[str, str]:
    """task id -> family for every task.toml: the `family` field first, else
    the task's `role`, else "feature". A task whose family is unnamed groups
    with the other untagged work under its role, which is what the role
    families (small-fix, review-verdict, ...) are spelled as anyway."""
    out = {}
    for task_id, task in eval_economics._tasks_by_id(tasks_dir).items():
        out[task_id] = str(task.get("family") or task.get("role") or "feature")
    return out


def _rung(config: str, rows: list[dict]) -> dict:
    """One (family, config) intersection - the rung's five numbers.

    fair pass@1 is resolved / (resolved + unresolved) with its Wilson 95% -
    eval_stats' fair view; infra-lost, suspect and unknown stay outside the
    denominator. pass^3 averages eval_stats.pass_hat per task over tasks with
    >= 3 recorded trials, counting EVERY trial in n (an infra-lost trial is a
    failed unattended run - eval_matrix's convention). infra share is infra /
    all trials. cost per resolved trial is total usd_marginal over the priced
    trials / resolved - eval_stats' cost_per_success: the spend one resolution
    actually took; None when nothing resolved or nothing was priced (a free
    trial's 0.0 is a real price, a missing one is not 0)."""
    resolved = unresolved = infra = 0
    per_task: dict[str, list[int]] = {}
    for r in rows:
        bucket = per_task.setdefault(str(r.get("task") or ""), [0, 0])
        bucket[1] += 1
        if r.get("resolved"):
            bucket[0] += 1
        outcome, _ = eval_stats.classify(r)
        if outcome == "resolved":
            resolved += 1
        elif outcome == "unresolved":
            unresolved += 1
        elif outcome == "infra":
            infra += 1
    fair = resolved + unresolved
    ci = wilson(resolved, fair)
    ests = [eval_stats.pass_hat(n, c, PASS_K)
            for c, n in per_task.values() if n >= PASS_K]
    priced = [float(r["usd_marginal"]) for r in rows
              if r.get("usd_marginal") is not None]
    minutes = [float(r["minutes"]) for r in rows if r.get("minutes") is not None]
    return {"config": config, "tasks": len(per_task), "trials": len(rows),
            "n": fair, "resolved": resolved, "infra": infra,
            "fair_pass1": round(resolved / fair, 3) if fair else None,
            "ci95": [round(ci[0], 3), round(ci[1], 3)] if ci else None,
            "pass3": round(statistics.fmean(ests), 3) if ests else None,
            "infra_share": round(infra / len(rows), 3) if rows else 0.0,
            "cost_per_resolved": (round(sum(priced) / resolved, 6)
                                  if resolved and priced else None),
            "median_minutes": (round(statistics.median(minutes), 1)
                               if minutes else None)}


def _cost_key(rung: dict):
    """Cheapest first; a rung with no measured cost sorts last - unknown cost
    is not $0 and never gets to claim the floor on price alone."""
    return (rung["cost_per_resolved"] is None,
            rung["cost_per_resolved"] or 0.0, rung["config"])


def ladder(records, *, families: dict | None) -> dict[str, list[dict]]:
    """{family: [rung]} - one rung per config seen on the family's tasks,
    cheapest first. `families` maps task id -> family (task_families()); a
    record whose task the map does not name lands in its own role bucket."""
    groups: dict[str, dict[str, list]] = {}
    for r in records or []:
        if not (isinstance(r, dict) and r.get("config")):
            continue
        groups.setdefault(_family_of(r, families), {}) \
            .setdefault(str(r["config"]), []).append(r)
    return {fam: sorted((_rung(c, rows) for c, rows in cfgs.items()),
                        key=_cost_key)
            for fam, cfgs in sorted(groups.items())}


def floor(rungs, *, min_pass: float = MIN_PASS, min_n: int = MIN_N) -> str | None:
    """The cheapest config whose Wilson *lower* bound clears `min_pass` with at
    least `min_n` fair trials. Rungs arrive cheapest first, so the first rung
    over the bar is the floor. None when no config clears it - the family
    needs a frontier model (or more fair trials); the caller says so rather
    than promoting a below-floor rung."""
    for rung in rungs or []:
        ci = rung.get("ci95")
        if rung.get("n", 0) >= min_n and ci and ci[0] >= min_pass:
            return rung["config"]
    return None


def text(lad: dict) -> str:
    """One table per family, cheapest first, the floor rung marked."""
    if not lad:
        return "no eval trials yet - `agentflow eval ladder run`"
    lines = []
    for fam, rungs in lad.items():
        fl = floor(rungs)
        lines.append(f"family: {fam}   floor: "
                     + (fl or "none measured - a frontier model (or more fair "
                             "trials) is needed"))
        lines.append(f"  {'config':28} {'n':>3} {'fair pass@1 [95% CI]':22} "
                     f"{'pass^3':>6} {'infra':>6} {'$/resolve':>9} {'med min':>7}")
        for r in rungs:
            p1 = ("-" if r["fair_pass1"] is None else
                  f"{r['fair_pass1']:.0%} "
                  f"[{r['ci95'][0]:.0%}-{r['ci95'][1]:.0%}]")
            p3 = "-" if r["pass3"] is None else f"{r['pass3']:.0%}"
            cost = ("-" if r["cost_per_resolved"] is None
                    else f"{r['cost_per_resolved']:.4f}")
            med = "-" if r["median_minutes"] is None else f"{r['median_minutes']:g}"
            mark = "  <- floor" if r["config"] == fl else ""
            lines.append(f"  {r['config'][:28]:28} {r['n']:>3} {p1:22} {p3:>6} "
                         f"{r['infra_share']:>5.0%} {cost:>9} {med:>7}{mark}")
    lines.append("")
    lines.append(f"n = fair trials (resolved + unresolved). floor = the cheapest "
                 f"config whose Wilson lower bound clears {MIN_PASS:.0%} at "
                 f"{MIN_N}+ fair trials; none measured = every config on the "
                 "ladder is below the family's floor. Read-only over "
                 "evals.jsonl; `agentflow eval ladder run` fills gaps under the "
                 "same D1 eval share.")
    return "\n".join(lines)


# ---- the live side of the gap -------------------------------------------------


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")


def live_config(row: dict) -> str:
    """A live dispatch row's config in eval notation: the agent's base name
    (devin-laptop -> devin, claude-review-any -> claude) : its lane when the
    row names one, else its model, else "default"."""
    agent = str(row.get("agent") or "?").split("-", 1)[0]
    return f"{agent}:{row.get('lane') or row.get('model') or 'default'}"


def live_by_family(rows, families: dict | None) -> dict[str, dict[str, int]]:
    """family -> {"agent:model-or-lane": attempts} over live dispatch rows.

    The join is the harvest's own naming convention: task ids are
    "<family>-<slug>" and the directives those tasks were harvested from are
    <Family>_..._Directive.md, so a live directive whose slug starts
    "<family>-" belongs to the family (longest family name wins). Rows that
    prefix no family land on no line - there is no better join today and
    inventing one would be fabrication."""
    fams = sorted((f for f in {str(v) for v in (families or {}).values()} if f),
                  key=len, reverse=True)
    out: dict[str, dict[str, int]] = {}
    for r in rows or []:
        slug = _slug(str(r.get("directive") or ""))
        fam = next((f for f in fams if slug.startswith(f"{f}-")), None)
        if fam is None:
            continue
        cell = out.setdefault(fam, {})
        cfg = live_config(r)
        cell[cfg] = cell.get(cfg, 0) + 1
    return out


def floor_lines(records, live_rows, families) -> tuple[str, ...]:
    """One line per family for the daily report: the measured floor config and
    its cost per resolved trial beside the config(s) live dispatches actually
    used in the window - "what would work" next to "what we pay for". Empty
    tuple when nothing measured yet."""
    lad = ladder(records, families=families)
    live = live_by_family(live_rows, families)
    lines = []
    for fam, rungs in lad.items():
        fl = floor(rungs)
        rung = next((r for r in rungs if r["config"] == fl), None)
        if fl is None or rung is None:
            side = f"none measured ({len(rungs)} config(s) below the floor)"
        else:
            cost = rung["cost_per_resolved"]
            side = f"{fl} @ " + ("$?/resolve" if cost is None
                                 else f"${cost:.4f}/resolve")
        used = live.get(fam) or {}
        live_txt = ", ".join(f"{cfg} x{n}" for cfg, n in sorted(
            used.items(), key=lambda kv: (-kv[1], kv[0]))) or "none seen"
        lines.append(f"{fam}: floor {side} - live (7d): {live_txt}")
    return tuple(lines)


def daily_floors(seams, live_rows) -> tuple[str, ...]:
    """floor_lines with the daily report's seams resolved: `eval_records` for
    the ledger (eval_report's own seam), `eval_families` for the task->family
    map - each defaulting to the real file when the seam is absent, so the
    report reads production state and tests inject fixtures the same way."""
    from agentflow_loop import eval_report
    records_fn = getattr(seams, "eval_records", None) or eval_report._eval_records
    fams_fn = getattr(seams, "eval_families", None) or task_families
    return floor_lines(records_fn(), live_rows, fams_fn())


# ---- ladder run (spends, inside the same D1 share) ----------------------------


def scaffold_of(cfg: eval_run.Config) -> tuple[str | None, str | None]:
    """The (type, persona) scaffold a trial of this config is composed under -
    the template, prompt and allowlist half of the config axis. A bare config
    resolves to its agent's default type (builder on the code agents), the
    same default _compose applies at launch."""
    from directive_queue_mcp import agent_types
    return (cfg.type or agent_types.default_type(cfg.agent), cfg.persona)


def check_parity(configs) -> str | None:
    """None when every config in the run shares one scaffold - the ladder
    varies the model, never the prompt. The refusal message otherwise: a
    type/persona pinned on one config and not the others (or different pins)
    is a different eval, not another rung of the same ladder."""
    if len({scaffold_of(c) for c in configs}) <= 1:
        return None
    return ("ladder run needs scaffold parity: every --config must carry the "
            "same type/persona scaffold, but they differ: "
            + ", ".join(f"{c} -> {scaffold_of(c)}" for c in configs))


def ladder_run(configs, tasks, *, k: int, max_credits, repos, out_dir,
               seams=None, allowance=None,
               timeout_minutes: float = eval_run.DEFAULT_TIMEOUT_MINUTES,
               keep: bool = False, say=print) -> dict:
    """`eval run` over several configs in sequence under the same D1 budget.

    eval_run.run's own allowance counts today's paid Devin trials across every
    config (evals.jsonl is the spend ledger), so the sequence shares the day's
    eval share with itself and with anything else run today - a config that
    comes back short of its wanted trials means the share is spent, and the
    run stops there instead of trying the rest. The report says how far each
    config got."""
    refused = check_parity(configs)
    if refused:
        raise eval_run.RunError(refused)
    out_dir = Path(out_dir)
    entries, stopped = [], None
    for cfg in configs:
        done = eval_run.recorded(out_dir / eval_run.EVALS_FILE, str(cfg))
        wanted = sum(max(0, k - done.get(t["id"], 0)) for t in tasks)
        heard: list[str] = []

        def relay(line: str, _say=say, _heard=heard) -> None:
            _heard.append(str(line))
            _say(line)

        try:
            trials = eval_run.run(
                tasks, cfg, k=k, max_credits=max_credits, repos=repos,
                out_dir=out_dir, seams=seams, timeout_minutes=timeout_minutes,
                keep=keep, say=relay, allowance=allowance)
            note = next((ln for ln in heard if ln.startswith("stopped:")), None)
        except eval_run.RunError as exc:
            trials, note = [], f"refused: {exc}"
        entries.append({"config": str(cfg), "trials": len(trials),
                        "wanted": wanted, "note": note})
        if note or len(trials) < wanted:
            stopped = note or f"{cfg} returned {len(trials)} of {wanted} trials"
            break
    return {"configs": entries, "stopped": stopped}


# ---- CLI -----------------------------------------------------------------------


def _split(text) -> list[str]:
    """A comma-separated CLI list (None-safe): "a,b" -> ["a", "b"]."""
    return [p.strip() for p in str(text or "").split(",") if p.strip()]


def _evals_file(args) -> Path:
    if getattr(args, "file", None):
        return Path(args.file)
    return eval_run._state_dir() / "evals" / eval_run.EVALS_FILE


def main(args) -> int:
    """`agentflow eval ladder` - report only; spends nothing."""
    if getattr(args, "ladder_cmd", None) == "run":
        return main_run(args)
    try:
        records = eval_stats.load(_evals_file(args))
        lad = ladder(records,
                     families=task_families(getattr(args, "tasks", None)))
    except eval_run.RunError as exc:
        print(f"eval ladder refused: {exc}")
        return 1
    only = set(_split(getattr(args, "families", None)))
    if only:
        lad = {f: rungs for f, rungs in lad.items() if f in only}
    if getattr(args, "json", False):
        print(json.dumps(lad, indent=2))
    else:
        print(text(lad))
    return 0


def main_run(args) -> int:
    """`agentflow eval ladder run --configs <a,b,c>` - eval_run.main's own
    gates and repo resolution per config, then ladder_run."""
    from agentflow_loop import eval_tasks, scorecard
    from agentflow_loop.config import REPO_ROOT
    from directive_queue_mcp import config as qconfig
    tasks_dir = Path(args.tasks) if args.tasks else Path(REPO_ROOT) / eval_tasks.TASKS_DIR
    try:
        configs = [eval_run.Config.parse(n) for n in _split(args.configs)]
        if not configs:
            raise eval_run.RunError("--configs needs at least one config")
        refused = check_parity(configs)      # before any checkout or spend
        if refused:
            raise eval_run.RunError(refused)
        s = eval_run._settings()
        for cfg in configs:
            if cfg.agent.startswith("aider"):
                # eval_run.main's free-lane gate, applied to every config up
                # front: a paid model refuses here with zero trials run.
                refused = eval_run.check_free_model(s, eval_run._aider_model(cfg, s))
                if refused:
                    raise eval_run.RunError(refused)
            refused = eval_run.check_claude_eval_lane(cfg)
            if refused:
                raise eval_run.RunError(refused)
        tasks = eval_run.select(
            tasks_dir, args.task or (), args.suite,
            include_contract_gaps=getattr(args, "include_contract_gaps", False))
        if not tasks:
            raise eval_run.RunError("no tasks selected")
        root = scorecard.workspace(args.workspace)
        repos = {t["repo"]: root / t["repo"] for t in tasks
                 if t["repo"] and (root / t["repo"]).is_dir()}
        repos.setdefault("", Path(REPO_ROOT))
        protected = sorted({t["repo"] for t in tasks} & set(qconfig.PROTECTED_REPOS))
        if protected:
            raise eval_run.RunError(f"protected repo(s) {protected}: never run")
        out_dir = Path(args.out) if args.out else eval_run._state_dir() / "evals"
        result = ladder_run(
            configs, tasks, k=args.k, max_credits=args.max_credits,
            repos=repos, out_dir=out_dir, timeout_minutes=args.timeout,
            keep=args.keep,
            allowance=eval_run.Allowance.from_budget(
                eval_run._ceilings(s), share=eval_run.eval_share(s)))
    except eval_run.RunError as exc:
        print(f"eval ladder run refused: {exc}")
        return 1
    for e in result["configs"]:
        line = f"{e['config']}: {e['trials']}/{e['wanted']} trial(s)"
        if e.get("note"):
            line += f" - {e['note']}"
        print(line)
    if result.get("stopped"):
        print(f"stopped at the day's eval share: {result['stopped']}")
    print("numbers: `agentflow eval ladder`")
    return 0
