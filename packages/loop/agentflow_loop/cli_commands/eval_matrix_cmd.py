"""`agentflow eval matrix` - the model x role report: pass@1/pass^3 [Wilson
95%] per cell, infra-lost counts, median minutes, marginal cost and the
free_ramp stage recommendation.

docs/superpowers/specs/2026-10-04-eval-matrix.md sections 4-5 and the
Eval_Matrix_Report directive. Reads evals.jsonl and free_outcomes.jsonl plus
the ramp state; launches nothing, and the only file it may write is --write's
own markdown target - never ramp.json or a policy file.
"""

from __future__ import annotations

import json
from pathlib import Path

#: bare `--write` lands here (relative to the repo root).
DEFAULT_WRITE = "docs/state/Eval_Matrix.md"


def add_arguments(p) -> None:
    """The `eval matrix` flags on its subparser in cli_commands/eval.py."""
    p.add_argument("--file", default=None,
                   help="evals.jsonl (default <state_dir>/evals)")
    p.add_argument("--outcomes", default=None,
                   help="free_outcomes.jsonl (default <state_dir>/free)")
    p.add_argument("--k", type=int, default=3,
                   help="trials per task for the pass^k column (default 3)")
    p.add_argument("--json", action="store_true")
    p.add_argument("--write", nargs="?", const=DEFAULT_WRITE, default=None,
                   help="also write the markdown report here (bare flag: "
                        f"{DEFAULT_WRITE}); refuses to overwrite a file this "
                        "command did not produce")


def _load_inputs(args) -> tuple:
    """(evals_rows, outcome_rows, ramp) - the two ledgers plus the ramp state
    and its [free.ramp] cfg. A missing settings or ledger degrades to empty,
    never raises: the report still renders over eval trials alone."""
    from agentflow_free import outcomes as free_outcomes
    from agentflow_loop import eval_run, eval_stats, free_ramp
    evals_rows = eval_stats.load(eval_stats._evals_file(args))
    outcome_rows, ramp = [], {}
    explicit = getattr(args, "outcomes", None)
    settings = None if explicit else eval_run._settings()
    if explicit:
        outcome_rows = free_outcomes.rows(Path(explicit))
    elif settings is not None:
        try:
            path = free_ramp._outcomes_path(settings)
            outcome_rows = free_outcomes.rows(path) if path else []
        except Exception:                                            # noqa: BLE001
            outcome_rows = []
    try:
        ramp = dict(free_ramp._load_state(settings) or {}) if settings else {}
        ramp["cfg"] = free_ramp.ramp_cfg(settings) if settings else {}
    except Exception:                                                # noqa: BLE001
        ramp = {}
    return evals_rows, outcome_rows, ramp


def _write(text: str, target: Path, say=print) -> int:
    """Write the report, refusing to overwrite a file whose first line is not
    this command's mark (review_scorecard.cli's convention)."""
    from agentflow_loop import eval_matrix
    first = ""
    try:
        first = target.read_text(encoding="utf-8").splitlines()[0]
    except (OSError, IndexError):
        pass
    if target.exists() and not first.startswith(eval_matrix.HEAD_MARK):
        say(f"refused: {target} exists and was not produced by this command")
        return 1
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text + "\n", encoding="utf-8", newline="\n")
    except OSError as exc:
        say(f"could not write {target}: {exc}")
        return 1
    say(f"wrote {target}")
    return 0


def main(args, *, say=print) -> int:
    from agentflow_loop import eval_matrix
    evals_rows, outcome_rows, ramp = _load_inputs(args)
    matrix = eval_matrix.build_matrix(evals_rows, outcome_rows, ramp)
    try:
        matrix.k = max(1, int(getattr(args, "k", 3) or 3))
    except (TypeError, ValueError):
        pass
    if getattr(args, "json", False):
        window = int(matrix.cfg.get("window") or 30)
        print(json.dumps(
            {"floors": matrix.cfg,
             "controls": matrix.controls,
             "cells": [c.as_dict(window, matrix.k)
                       for c in sorted(matrix.cells,
                                       key=lambda c: (c.model, c.role))],
             "recommendations": eval_matrix.recommend(matrix)},
            indent=2))
        return 0
    text = eval_matrix.render_markdown(matrix)
    write = getattr(args, "write", None)
    if write:
        target = Path(write)
        if not target.is_absolute():
            from agentflow_loop.config import REPO_ROOT
            target = Path(REPO_ROOT) / target
        if _write(text, target, say):
            return 1
    say(text)
    return 0
