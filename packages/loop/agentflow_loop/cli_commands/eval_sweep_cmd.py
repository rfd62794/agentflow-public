"""`agentflow eval sweep --providers ...` - the guarded, provider-by-provider
sweep over the free lanes (docs/superpowers/specs/2026-10-04-eval-matrix.md
section 4, Eval_Provider_Sweep_Runner directive).

This module owns only the provider path's arguments and dispatch. The shared
`eval sweep` subparser and the staged economics matrix (`--stage A|B|C|D`,
model_sweep) live in cli_commands/eval.py - argparse cannot make the two
paths mutually exclusive, so dispatch routes on --providers.

DRY-RUN IS THE DEFAULT: without --live this prints the plan and the budget
math (one line per cell: trials, expected requests/tokens, the 20% sweep
share it would use) and launches nothing.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path


def add_arguments(p) -> None:
    """The provider sweep's flags on the shared `eval sweep` subparser."""
    p.add_argument("--providers", nargs="+", default=None,
                   help="free providers to sweep, one at a time "
                        "(e.g. openrouter gemini groq); each resolves to "
                        "aider:<provider>/<[free.models] slug>")
    p.add_argument("--suite", default="role-pinned",
                   help="eval suite (docs/evals/suites/<name>.txt or a "
                        "task.toml suite tag; default role-pinned)")
    p.add_argument("--k", type=int, default=3,
                   help="trials per task on role cells (the two grader "
                        "controls keep their own task k)")
    p.add_argument("--live", action="store_true",
                   help="actually launch through eval_run; the default is a "
                        "dry-run that prints the plan and spends nothing")
    p.add_argument("--tasks", default=None,
                   help="tasks folder (default docs/evals/tasks)")
    p.add_argument("--out", default=None,
                   help="where evals.jsonl goes (default state_dir/evals)")
    p.add_argument("--timeout", type=float, default=60.0,
                   help="minutes per trial")


def _summary(cells, say) -> None:
    counts: dict[str, int] = {}
    for c in cells:
        counts[c.status] = counts.get(c.status, 0) + 1
    say("sweep finished: " + ", ".join(f"{n} {s}" for s, n in sorted(counts.items())))


def main(args, *, say=print) -> int:
    from agentflow_loop import eval_run, eval_sweep, eval_tasks, power, \
        resources, scorecard
    from agentflow_loop.config import REPO_ROOT

    settings = eval_run._settings()
    try:
        providers = eval_sweep.provider_names(args.providers)
        if not providers:
            raise eval_run.RunError("--providers needs at least one name")
        tasks_dir = (Path(args.tasks) if getattr(args, "tasks", None)
                     else Path(REPO_ROOT) / eval_tasks.TASKS_DIR)
        tasks = eval_run.select(
            tasks_dir, suite=getattr(args, "suite", None) or None,
            include_contract_gaps=getattr(args, "include_contract_gaps", False),
            say=say)
        if not tasks:
            raise eval_run.RunError(f"no tasks selected (suite {args.suite!r})")
        # --k retunes the role cells only; the control pair keeps the task k
        # the suite declares (5, per the spec's "5 for the two controls once").
        for t in tasks:
            if t.get("role") != "control" and t["id"] not in eval_sweep.CONTROL_IDS:
                t["k"] = args.k
        usage = eval_sweep.load_usage(settings, providers)
        cells = eval_sweep.plan_sweep(providers, tasks, settings, usage)
        eval_sweep.print_plan(cells, dry_run=not args.live, say=say)
        if not args.live:
            say("(a dry-run spends nothing; --live launches the guarded sweep)")
            return 0
        if settings is not None and power.current(settings) == "gaming":
            say("eval sweep skipped: gaming mode is on - evals wait")
            return 0
        root = scorecard.workspace(getattr(args, "workspace", None))
        repos = {t["repo"]: root / t["repo"] for t in tasks
                 if t["repo"] and (root / t["repo"]).is_dir()}
        repos.setdefault("", Path(REPO_ROOT))
        from directive_queue_mcp import config as qconfig
        protected = sorted({str(t["repo"]) for t in tasks}
                           & {str(r) for r in qconfig.PROTECTED_REPOS})
        if protected:
            raise eval_run.RunError(f"protected repo(s) {protected}: never run")
        out_dir = (Path(args.out) if getattr(args, "out", None)
                   else eval_run._state_dir() / "evals")
        launcher = eval_sweep.eval_run_launcher(
            repos=repos, out_dir=out_dir,
            timeout_minutes=getattr(args, "timeout", 60.0), say=say)
        cells = eval_sweep.run_sweep(
            cells, launcher, datetime.now().astimezone(), settings=settings,
            free_ram=resources.free_ram_gb, say=say)
        _summary(cells, say)
        say("numbers: `agentflow eval results` / `agentflow eval economics`")
    except eval_run.RunError as exc:
        print(f"eval sweep refused: {exc}")
        return 1
    return 0
