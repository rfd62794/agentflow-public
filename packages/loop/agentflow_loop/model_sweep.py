"""Model sweep runner: `agentflow eval sweep` walks the §4 matrix one stage at a time.

docs/superpowers/specs/2026-09-25-model-economics.md §4 ("The matrix (staged,
cheapest first)"), §6 item 4 and §8 items 2-3 (the per-install Stage B
ceiling). The runner sequences configurations; `eval_run.run` and
`eval_review.run_reviews` run the trials and append evals.jsonl /
review_evals.jsonl as they land - this module never launches a trial itself.

Stage D is REAL, not a stub: Reviewer_Eval_Set is Done on this base
(docs/evals/reviewer_tasks + eval_review.run_reviews + the `reviewer` suite),
so the stage runs the stages A-C configs against the reviewer suite at k=1.

The runner SPENDS FOR REAL by default: `agentflow eval sweep --stage <X>`
with no flag launches real trials through eval_run.run /
eval_review.run_reviews (Devin credits, aider provider spend, Claude
usage). To see the plan without spending, pass --dry-run: it prints the
configs, done/todo counts, projected trial counts and the ceiling, and
launches nothing. Stages B and D also stop once the per-install
[economics] stage_b_ceiling_usd is reached.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from agentflow_loop import eval_cost, eval_run


#: The §4 "6 tasks (3 small, 3 medium)": the spec names none, so they are
#: picked the way the sister spec (2026-09-25-free-model-harness-eval.md)
#: picked its three - smallest / median-ranked of the *pinned* harvested
#: tasks by reference.patch line count, spread across subsystems. The 12
#: pinned tasks run 16..2500 patch lines: the smallest three (16/36/49) are
#: "small", the three straddling the median (248/269/277) are "medium". A
#: gap-contract task would be skipped by eval_run.select and silently
#: shrink the matrix, so only pinned tasks qualify.
SWEEP_TASKS: tuple[str, ...] = (
    "small-fix-install-task-fastpath-gate",   # 16 lines - install_task's fastpath gate
    "tui-b4-layout",                          # 36 - the TUI b4 layout
    "small-fix-review-clone-argv-guard",      # 49 - review-clone's argv guard
    "doctor-findings-data",                   # 248 - doctor findings as data
    "tower-audit-board-install",              # 269 - the board's install-name audit
    "overseer-signal-change-only",            # 277 - the overseer's change-only signal
)

#: §4's stage matrix as data. Each stage is a list of config-shaped entries:
#: a literal {"config", "k"} parses through eval_run.Config.parse and runs
#: the shared SWEEP_TASKS; a {"select": ...} entry is a selector resolved at
#: plan time (Stage B's catalog pick, Stage D's A-C union) - never a
#: hardcoded family list, so a catalog refresh cannot silently go stale.
#: Stage A's third aider row carries a "{free}" placeholder the plan fills
#: with the install's OpenRouter free slug ("OpenRouter free when not
#: rate-limited" is conditional on the install having one configured).
STAGES: dict[str, list[dict]] = {
    "A": [
        {"config": "devin:swe-2-high", "k": 3},
        {"config": "devin:swe-2-medium", "k": 3},
        {"config": "devin:swe-2-max", "k": 3},
        {"config": "aider:gemini/gemini-3.8-flash", "k": 3},
        {"config": "aider:groq/qwen/qwen3.8-27b", "k": 3},
        {"config": "aider:openrouter/{free}", "k": 3},
    ],
    "B": [{"select": "paid_family_representatives", "k": 1,
           "top": {"n": 3, "k": 3}}],
    "C": [
        {"config": "claude:sonnet", "k": 3},
        {"config": "claude:haiku", "k": 3},
    ],
    "D": [{"select": "stages", "stages": ("A", "B", "C"), "k": 1,
           "suite": "reviewer"}],
}

#: §8.2: "Stage B (paid Devin sweep) ceiling: $10 personal (laptop), $0
#: team (Tower) until stage A results are in." The install -> account
#: label comes from Eval_Harness_Adapter's own ACCOUNT_LABELS - imported,
#: never duplicated (the directive's rule, and the same table eval_run
#: stamps on every trial).
_CEILING_BY_ACCOUNT = {"personal": 10.0, "team": 0.0}

SWEEP_STATE_FILE = "sweep_state.json"


class _Stop(Exception):
    """Internal: a stage stop (ceiling or the eval runner's own stop)."""


def sweep_state_path(settings) -> Path:
    """<state_dir>/evals/sweep_state.json - the resume ledger. State stays
    outside the checkout like every other eval artifact."""
    base = Path(settings.state_dir) if settings is not None else eval_run._state_dir()
    return base / "evals" / SWEEP_STATE_FILE


def load_sweep_state(path: Path) -> dict:
    """The ledger or {}; a missing or malformed file reads as a fresh sweep -
    the same tolerance eval_run.recorded gives evals.jsonl."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_sweep_state(path: Path, state: dict) -> None:
    """Atomic ledger write (tmp + replace) - a kill mid-write never leaves a
    half ledger that could replay or skip spend."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n",
                   encoding="utf-8")
    os.replace(tmp, path)


def stage_b_ceiling_usd(settings, install: str | None = None) -> float:
    """§8.2's per-install Stage B ceiling, in dollars. A configured
    [economics] stage_b_ceiling_usd wins; absent, the account label
    Eval_Harness_Adapter's ACCOUNT_LABELS gives this install resolves the
    default (personal 10.0, team 0.0). An install the mapping does not
    know resolves 0.0 - the ceiling fails closed, never open."""
    economics = getattr(settings, "economics", None) or {}
    value = economics.get("stage_b_ceiling_usd")
    if value is not None:
        try:
            return float(value)
        except (TypeError, ValueError):
            raise eval_run.RunError(
                f"[economics] stage_b_ceiling_usd must be a number, got {value!r}")
    label = eval_cost.ACCOUNT_LABELS.get(install or "", "unknown")
    return _CEILING_BY_ACCOUNT.get(label, 0.0)


def _evals_dir(settings) -> Path:
    if settings is not None and getattr(settings, "state_dir", None):
        return Path(settings.state_dir) / "evals"
    return eval_run._state_dir() / "evals"


def _openrouter_free_slug(settings) -> str | None:
    """Stage A's third aider model: the install's OpenRouter free slug, from
    [free.models].openrouter (a flat slug or the per-kind table's default) or
    an openrouter/ entry in [free] code_models - the same config the free
    lane already reads. None when the install has none configured."""
    free = getattr(settings, "free", None) or {}
    models = free.get("models") or {}
    entry = models.get("openrouter") if isinstance(models, dict) else None
    if isinstance(entry, dict):
        entry = entry.get("default") or next(iter(entry.values()), None)
    if entry:
        return str(entry).strip()
    for m in free.get("code_models") or []:
        m = str(m).strip()
        if m.startswith("openrouter/"):
            return m
    return None


def _representative(family):
    """One variant for a paid family at default effort: the bare unsuffixed
    variant when it exists (the family's headline row - family ids carry dots
    the variant ids render as dashes, e.g. `swe-1.7-lightning` family ->
    `swe-1-7-lightning` variant), else a `-medium` effort (the spec's own §4
    examples all name the medium variant), else the first paid variant that
    is not a -fast/-priority leg. A family with no paid variant (SWE-2 is the
    only free one today) returns None - it is not a "paid family"."""
    paid = [v for v in family.variants if not v.free]
    if not paid:
        return None
    pool = [v for v in paid if not ({"fast", "priority"} & set(v.flags))] or paid
    bare = family.id.replace(".", "-")
    for v in pool:
        if v.id == bare:
            return v
    for v in pool:
        if v.id.endswith("-medium"):
            return v
    return pool[0]


def paid_family_representatives(catalog) -> list[str]:
    """Stage B's variant ids: one per paid family, in catalog order. Reads the
    live snapshot object, so `agentflow models refresh` changes the matrix
    without a code change; a missing/unreadable catalog sweeps nothing."""
    if catalog is None:
        return []
    out = []
    for fam in catalog.families:
        rep = _representative(fam)
        if rep is not None:
            out.append(rep.id)
    return out


def _paid_devin(cfg: eval_run.Config, catalog) -> bool:
    """A devin config is paid unless the catalog proves its variant free -
    eval_run.paid_devin's fail-closed read (a $0-ceiling install must never
    run an unpriced model)."""
    return eval_run.paid_devin(cfg, catalog)


def _resolve_entries(stage: str, settings, catalog) -> list[dict]:
    """STAGES[stage] resolved to concrete run entries:
    {"config" (ledger/report key), "cfg" (eval_run.Config|None), "k",
    "review" (stage-D reviewer cases, not eval tasks), "paid", "note"}.
    A `note` marks the entry skipped with the reason shown."""
    out = []

    def literal(text: str, k: int, *, review: bool = False) -> None:
        cfg = None
        note = None
        if "{free}" in text:                    # the OpenRouter placeholder
            slug = _openrouter_free_slug(settings)
            if slug is None:
                out.append({"config": text, "cfg": None, "k": k, "review": review,
                            "paid": False,
                            "note": "no OpenRouter free slug configured on this "
                                    "install ([free.models].openrouter / [free] "
                                    "code_models)"})
                return
            model = slug if slug.startswith("openrouter/") else f"openrouter/{slug}"
            cfg = eval_run.Config("aider", model)
        else:
            cfg = eval_run.Config.parse(text)
        if cfg.agent.startswith("aider"):
            note = eval_run.check_free_model(settings, cfg.model)
        out.append({"config": str(cfg), "cfg": cfg, "k": k, "review": review,
                    "paid": _paid_devin(cfg, catalog), "note": note})

    for spec in STAGES[stage]:
        select = spec.get("select")
        if select == "paid_family_representatives":
            reps = paid_family_representatives(catalog)
            if not reps:
                out.append({"config": "devin:<catalog>", "cfg": None,
                            "k": spec["k"], "review": False, "paid": True,
                            "note": "no model catalog snapshot on this install "
                                    "(`agentflow models refresh` first)"})
                continue
            for vid in reps:
                literal(f"devin:{vid}", spec["k"])
        elif select == "stages":
            seen: set[str] = set()
            for other in spec.get("stages", ()):
                for entry in _resolve_entries(other, settings, catalog):
                    if entry["cfg"] is None or entry["config"] in seen:
                        continue
                    seen.add(entry["config"])
                    out.append({**entry, "k": spec["k"], "review": True})
        else:
            literal(spec["config"], spec["k"])
    return out


def _spent_usd(records_file: Path, configs: set[str], tasks: set[str],
               ledger: dict, stage: str,
               paid: frozenset[str] = frozenset()) -> tuple[float, int, int]:
    """The stage's spend so far as (priced_usd, unpriced, unpriced_paid): the
    evals.jsonl sum over this stage's (config, task) records vs the ledger's
    cost_spent_usd - whichever is larger, so neither a lost ledger nor a
    hand-run trial undercounts. A record whose usd_marginal is missing/None
    is *unpriced*: its cost is unknown, never $0, and it does not add to the
    total. unpriced_paid is the unpriced subset on PAID configs - unknown
    spend on a paid model is the one case the dollar ceiling cannot verify."""
    total, unpriced, unpriced_paid = 0.0, 0, 0
    try:
        lines = Path(records_file).read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if (isinstance(rec, dict) and rec.get("config") in configs
                and rec.get("task") in tasks):
            usd = rec.get("usd_marginal")
            if isinstance(usd, (int, float)):
                total += float(usd)
            else:
                unpriced += 1
                if rec.get("config") in paid:
                    unpriced_paid += 1
    ledger_total = sum(float(e.get("cost_spent_usd") or 0.0)
                       for e in (ledger.get(stage) or {}).values()
                       if isinstance(e, dict))
    return max(total, ledger_total), unpriced, unpriced_paid


def _stage_b_winners(records_file: Path, configs: list[str],
                     task_ids: set[str], n: int) -> list[str]:
    """The top-n stage-B configs by pass@1 over this stage's own recorded
    trials (resolved / recorded, more resolutions ahead of ties, then config
    order - deterministic). A config with no recorded trial cannot be a
    winner."""
    stats: dict[str, list[int]] = {}
    try:
        lines = Path(records_file).read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not (isinstance(rec, dict) and rec.get("config") in configs
                and rec.get("task") in task_ids):
            continue
        s = stats.setdefault(rec["config"], [0, 0])
        s[0] += 1 if rec.get("resolved") else 0
        s[1] += 1
    ranked = [(s[0] / s[1], s[0], configs.index(cfg))
              for cfg, s in stats.items() if s[1]]
    ranked.sort(key=lambda r: (-r[0], -r[1], r[2]))
    return [configs[r[2]] for r in ranked[:n]]


def run_stage(stage: str, settings, seams=None, *, resume: bool = True,
              dry_run: bool = False, tasks_dir=None, workspace=None,
              out_dir=None, say=print) -> dict:
    """Walk one stage of the §4 matrix. Returns the plan/outcome dict:
    entries with per-config done/todo/projected counts, the stage's spend
    vs its ceiling, and a stop reason when it stopped early.

    Resume: evals.jsonl is authoritative (a trial's record IS proof it ran);
    sweep_state.json corroborates it (counts when the evals file is absent or
    unreadable, plus the sweep's own cost bookkeeping). A (config, task,
    trial) triple already recorded is never run again.
    """
    stage = str(stage).strip().upper()
    if stage not in STAGES:
        raise eval_run.RunError(
            f"unknown stage {stage!r} (one of {', '.join(STAGES)})")
    seams = seams or eval_run.Seams()
    install = seams.install()
    catalog = seams.catalog() if stage in ("B", "D") else None
    out_dir = Path(out_dir) if out_dir else _evals_dir(settings)
    ledger_path = sweep_state_path(settings)
    ledger = load_sweep_state(ledger_path)
    ceiling = stage_b_ceiling_usd(settings, install) if stage in ("B", "D") else None

    # The units of work: eval tasks for A/B/C, reviewer cases for D (the
    # suite Reviewer_Eval_Set built - real, not a stub).
    review = stage == "D"
    if review:
        from agentflow_loop import eval_review
        from agentflow_loop.config import REPO_ROOT
        rdir = Path(tasks_dir) if tasks_dir else Path(REPO_ROOT) / eval_review.REVIEW_TASKS_DIR
        units = eval_review.select(rdir, suite="reviewer")
        records_file = out_dir / eval_review.REVIEW_EVALS_FILE
        runner = eval_review.run_reviews
    else:
        from agentflow_loop import eval_tasks
        from agentflow_loop.config import REPO_ROOT
        tdir = Path(tasks_dir) if tasks_dir else Path(REPO_ROOT) / eval_tasks.TASKS_DIR
        units = eval_run.select(tdir, list(SWEEP_TASKS), say=say)
        records_file = out_dir / eval_run.EVALS_FILE
        runner = eval_run.run
    if not units:
        raise eval_run.RunError(f"stage {stage}: nothing to run (no units selected)")
    unit_ids = [u["id"] for u in units]

    from agentflow_loop import scorecard
    root = scorecard.workspace(workspace)
    repos = {u["repo"]: root / u["repo"] for u in units
             if u["repo"] and (root / u["repo"]).is_dir()}
    repos.setdefault("", Path(REPO_ROOT))
    from directive_queue_mcp import config as qconfig
    protected_names = {str(r).casefold() for r in qconfig.PROTECTED_REPOS}
    protected = sorted({u["repo"] for u in units
                        if str(u["repo"]).casefold() in protected_names})
    if protected:
        raise eval_run.RunError(f"protected repo(s) {protected}: never run")

    entries = _resolve_entries(stage, settings, catalog)
    evals_ok = records_file.is_file()
    runnable: list[dict] = []
    for entry in entries:
        if entry["note"] or entry["cfg"] is None:
            entry.update(done=[], todo=[], projected=0)
            runnable.append(entry)
            continue
        rec = eval_run.recorded(records_file, entry["config"]) if resume else {}
        done = {t for t, n in rec.items() if n >= entry["k"]}
        if not evals_ok:
            led = (ledger.get(stage) or {}).get(entry["config"]) or {}
            done |= set(led.get("tasks_done") or [])
        todo = [u for u in units if u["id"] not in done]
        # §8.2 on stage D: a $0-ceiling install never launches a paid Devin
        # config, whichever stage asks for it.
        if stage == "D" and entry["paid"] and ceiling <= 0 and todo:
            entry["note"] = ("paid Devin config; stage_b_ceiling_usd is $0.00 "
                             "on this install")
            todo = []
        entry.update(done=[u for u in units if u["id"] in done], todo=todo,
                     projected=len(todo) * entry["k"])
        runnable.append(entry)

    paid_configs = {e["config"] for e in runnable if e["paid"]}
    spent, unpriced, unpriced_paid = _spent_usd(
        records_file, {e["config"] for e in runnable}, set(unit_ids),
        ledger, stage, paid=paid_configs)
    # The dollar ceiling stops stages B and D alike. On stage D a $0 ceiling
    # already note-skips every paid entry (above), so only free work remains
    # and a 0 >= 0 stop would halt trials that cannot spend - it engages once
    # the ceiling is positive.
    ceiling_live = ceiling is not None and (stage != "D" or ceiling > 0)
    # An unpriced trial on a PAID config is unknown spend: with even one
    # recorded, `spent` undercounts by an unknowable amount and the ceiling
    # can no longer be verified - it fails closed rather than overshoot.
    # Unpriced on a free config spends nothing, so it never stops anything;
    # a ceiling that is not live has nothing to protect.
    stopped = None
    if ceiling_live and spent >= ceiling:
        stopped = "ceiling"
    elif ceiling_live and unpriced_paid:
        stopped = "unpriced"

    # Stage B runs a second pass after the loop: k=3 for the `top.n` configs
    # with the best pass@1 in this stage's own results. Winners are
    # unknowable before the k=1 pass runs, so a dry run projects the maximum.
    top = STAGES["B"][0].get("top") or {} if stage == "B" else {}

    def ledger_update(seen: dict, config: str, k: int, trials) -> None:
        """The ledger update lands BEFORE the next trial: tasks_done at this
        entry's k, k_done = trials on the resume point, the config's spend so
        far. evals.jsonl/review_evals.jsonl holds each (config, task, trial)
        triple; this is the sweep's index."""
        est = ledger.setdefault(stage, {}).setdefault(
            config, {"tasks_done": [], "k_done": 0, "cost_spent_usd": 0.0})
        est["cost_spent_usd"] = round(
            float(est.get("cost_spent_usd") or 0.0)
            + sum(float(getattr(t, "usd_marginal", None) or 0.0)
                  for t in trials), 6)
        est["tasks_done"] = [u["id"] for u in units if seen.get(u["id"], 0) >= k]
        partial = [u["id"] for u in units if 0 < seen.get(u["id"], 0) < k]
        est["k_done"] = seen.get(partial[0], 0) if partial else 0
        save_sweep_state(ledger_path, ledger)

    for entry in runnable:
        if entry["note"] or dry_run:
            continue            # skipped/projected - _print_plan reports them
        if stopped is not None:
            break
        seen = eval_run.recorded(records_file, entry["config"])
        for unit in entry["todo"]:
            if ceiling_live and spent >= ceiling:
                stopped = "ceiling"
                say(f"stopped: ${spent:.2f} spent, the stage-{stage} ceiling "
                    f"is ${ceiling:g} ([economics] stage_b_ceiling_usd)")
                break
            if ceiling_live and unpriced_paid:
                stopped = "unpriced"
                say(f"stopped: {unpriced_paid} paid trial(s) reported no "
                    f"usd_marginal - spend is unknowable, the stage-{stage} "
                    "ceiling fails closed")
                break
            want = entry["k"] - seen.get(unit["id"], 0)
            trials = runner([unit], entry["cfg"], k=entry["k"], max_credits=None,
                            repos=repos, out_dir=out_dir, seams=seams,
                            allowance=eval_run.Allowance.from_budget(
                                eval_run._ceilings(settings),
                                share=eval_run.eval_share(settings)),
                            say=say)
            spent += sum(float(t.usd_marginal) for t in trials
                         if getattr(t, "usd_marginal", None) is not None)
            unpriced_now = sum(1 for t in trials
                               if getattr(t, "usd_marginal", None) is None)
            unpriced += unpriced_now
            if entry["paid"]:
                unpriced_paid += unpriced_now
            seen[unit["id"]] = seen.get(unit["id"], 0) + len(trials)
            ledger_update(seen, entry["config"], entry["k"], trials)
            if len(trials) < want:
                stopped = "eval-run"
                say(f"stopped: {entry['config']} came back {len(trials)} of "
                    f"{want} trials (the eval runner's own allowance/ceiling)")
                break

    # Stage B pass 2: k=3 on the top-n winners this stage's records elect.
    winners: list[str] = []
    if stage == "B" and not dry_run and stopped is None and top:
        winners = _stage_b_winners(records_file, [e["config"] for e in runnable],
                                   set(unit_ids), int(top.get("n") or 0))
        if winners:
            say(f"stage B pass 2: top {len(winners)} by this stage's pass@1: "
                + ", ".join(winners))
            for cfg_s in winners:
                if stopped is not None:
                    break
                entry = next(e for e in runnable if e["config"] == cfg_s)
                cfg = entry["cfg"]
                seen = eval_run.recorded(records_file, cfg_s)
                todo2 = [u for u in units if seen.get(u["id"], 0) < top["k"]]
                for unit in todo2:
                    if ceiling is not None and spent >= ceiling:
                        stopped = "ceiling"
                        say(f"stopped: ${spent:.2f} spent, the stage-B ceiling "
                            f"is ${ceiling:g}")
                        break
                    if ceiling is not None and unpriced_paid:
                        stopped = "unpriced"
                        say(f"stopped: {unpriced_paid} paid trial(s) reported "
                            "no usd_marginal - spend is unknowable, the "
                            "stage-B ceiling fails closed")
                        break
                    want = top["k"] - seen.get(unit["id"], 0)
                    trials = runner([unit], cfg, k=top["k"], max_credits=None,
                                    repos=repos, out_dir=out_dir, seams=seams,
                                    allowance=eval_run.Allowance.from_budget(
                                        eval_run._ceilings(settings),
                                        share=eval_run.eval_share(settings)),
                                    say=say)
                    spent += sum(float(t.usd_marginal) for t in trials
                                 if getattr(t, "usd_marginal", None) is not None)
                    unpriced_now = sum(
                        1 for t in trials
                        if getattr(t, "usd_marginal", None) is None)
                    unpriced += unpriced_now
                    if entry["paid"]:
                        unpriced_paid += unpriced_now
                    seen[unit["id"]] = seen.get(unit["id"], 0) + len(trials)
                    ledger_update(seen, cfg_s, top["k"], trials)
                    if len(trials) < want:
                        stopped = "eval-run"
                        say(f"stopped: {cfg_s} came back {len(trials)} of "
                            f"{want} trials")
                        break

    total_done = sum(len(e["done"]) for e in runnable)
    total_projected = sum(e["projected"] for e in runnable)
    if dry_run and stage == "B" and top:
        total_projected += min(int(top.get("n") or 0),
                               sum(1 for e in runnable if e["cfg"])) \
            * len(units) * int(top.get("k") or 0)
    result = {
        "stage": stage, "install": install, "dry_run": dry_run,
        "ceiling_usd": ceiling, "spent_usd": round(spent, 6),
        "unpriced_trials": unpriced,
        "stopped": stopped, "winners": winners,
        "entries": [{"config": e["config"], "k": e["k"], "review": e["review"],
                     "paid": e["paid"], "note": e["note"],
                     "done": [u["id"] for u in e["done"]],
                     "todo": [u["id"] for u in e["todo"]],
                     "projected": e["projected"]} for e in runnable],
        "totals": {"configs": sum(1 for e in runnable if e["cfg"]),
                   "units": len(units), "tasks_done": total_done,
                   "trials_projected": total_projected},
    }
    return result


def _print_plan(result: dict, *, say=print) -> None:
    stage = result["stage"]
    head = f"stage {stage} on {result['install'] or 'unconfigured'}"
    if result["dry_run"]:
        head += " - DRY RUN, nothing launches"
    if result["ceiling_usd"] is not None:
        head += (f" - ceiling ${result['ceiling_usd']:g} "
                 f"(spent ${result['spent_usd']:.2f})")
    say(head)
    if result["unpriced_trials"]:
        say(f"{result['unpriced_trials']} trials reported no usd_marginal - "
            "their cost is unknown, not $0, and adds nothing to the total")
    for e in result["entries"]:
        if e["note"]:
            say(f"  {e['config']:<44} skipped - {e['note']}")
            continue
        done = len(e["done"])
        total = done + len(e["todo"])
        say(f"  {e['config']:<44} k={e['k']}  {done}/{total} done"
            f"  -> {e['projected']} trials")
    t = result["totals"]
    say(f"totals: {t['configs']} configs x {t['units']} "
        f"{'cases' if stage == 'D' else 'tasks'}, {t['tasks_done']} done, "
        f"{t['trials_projected']} trials projected")
    if stage == "B":
        say("pass 2: the top 3 by this stage's own pass@1 get k=3 "
            "(projected into the totals; chosen after the k=1 pass lands)")
    if result["stopped"]:
        say(f"stopped: {result['stopped']}")
    say("numbers: `agentflow eval results` / `agentflow eval economics`")


def main(args) -> int:
    settings = eval_run._settings()
    try:
        result = run_stage(args.stage, settings, None,
                           resume=getattr(args, "resume", True),
                           dry_run=getattr(args, "dry_run", False),
                           workspace=getattr(args, "workspace", None))
        _print_plan(result)
    except eval_run.RunError as exc:
        print(f"eval sweep refused: {exc}")
        return 1
    return 0
