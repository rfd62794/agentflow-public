"""Eval phase 4: metrics over evals.jsonl, paired comparison, and the regression gate.

docs/superpowers/specs/2026-09-24-eval-framework.md, "Phase 4". Read-only; spends nothing.

- **pass@1, pass@k, pass^k** per configuration, with the unbiased estimators: for a task with
  n trials and c resolved, pass@k = 1 - C(n-c, k)/C(n, k) (at least one of k succeeds) and
  pass^k = C(c, k)/C(n, k) (all k succeed; tau-bench, Yao et al. 2024). pass^k is the number
  that matters for unattended runs.
- **Intervals**: pass@1 carries a Wilson 95% interval over trials (small-n honest); a paired
  comparison carries a bootstrap 95% interval over TASKS, resampling tasks not trials, which
  is the clustered standard error Miller (2024) recommends when trials share a task.
- **Paired, task by task**: only tasks both configurations ran are compared - the variance
  reduction Miller calls "free".
- **The gate** (advisory until Robert's D4): the candidate fails when the paired interval's
  upper bound is below zero (a real drop), or when any task the baseline resolved on every
  trial is now failed on at least 2 of 3 of the candidate's trials (a broken capability
  hides in an average).
- **Cost**: credits per resolved trial, and median minutes.
- **Context** (Context_Budget_Directive 3.6): `ctx/merge` is context tokens per resolved
  trial, through the same join `budget types` uses (spend_scorecard.tokens_fn over the
  ledger's tokens_by_work); a trial counts when its record names the chargeback key it
  ran under (`work_id`) and the ledger has context for that key, else the column is `-`.

Eval-signal (2026-09-27, ledger diagnosis: evals.jsonl, 15 trials, 0% pass@1 on the old
all-trials view - 12 of them died from infrastructure, not a capability miss, and the old
view folded every refused/died/timed-out trial into "unresolved" so the headline hid it):

- **Five outcomes**, not two: `resolved`, `unresolved` (a real attempt the grader failed),
  `infra` (refused, timed out, died, produced no diff, or the trial log shows a provider
  quota/billing wall - the harness's or provider's fault, not the model's), `suspect`
  (exit 0 in under 3 minutes with f2p 0 and no diff - flagged by the Eval_Pinned_Audit
  pass, never counted unresolved), and `unknown` (the record predates refusal-tracking,
  so there is no signal to call it either way - never guessed into "unresolved"; see
  `classify`).
- **Fair pass@1**: resolved / (resolved + unresolved), Wilson 95% over that same
  denominator. Infra-lost and unknown trials are reported alongside, never averaged in.
- The old all-trials numbers (pass@1 over every trial, pass@k, pass^k, credits, minutes)
  are unchanged and still in `Summary.as_dict()`/`legacy_report_text`; `agentflow eval
  results --legacy` prints them the way it always did.
"""

from __future__ import annotations

import json
import random
import statistics
from dataclasses import dataclass, field
from math import comb
from pathlib import Path

from agentflow_budget.context import fmt_tokens

from agentflow_loop import eval_audit
from agentflow_loop.scorecard import wilson


def load(path: Path) -> list[dict]:
    """The trial records of an evals.jsonl ledger - dicts carrying task and
    config. Missing file -> []; more than eval_run.LEDGER_MALFORMED_MAX
    malformed lines raises (the ledger is corrupt, not noisy)."""
    from agentflow_loop import eval_run
    return [rec for rec in eval_run.read_ledger(path)
            if isinstance(rec, dict) and rec.get("task") and rec.get("config")]


def pass_at(n: int, c: int, k: int) -> float:
    """At least one of k draws resolved (Chen et al. 2021's unbiased estimator)."""
    if n - c < k:
        return 1.0
    return 1.0 - comb(n - c, k) / comb(n, k)


def pass_hat(n: int, c: int, k: int) -> float:
    """All k draws resolved: tau-bench's pass^k."""
    if k > n:
        return float("nan")
    return comb(c, k) / comb(n, k)


# Outcomes a trial can land in: "resolved" and "infra" are self-explanatory; "unresolved"
# is a real attempt the hidden grader failed; "suspect" is the audit's flag for an
# exit-0 run under 3 minutes with f2p 0 and no diff - counted outside fair trials;
# "unknown" means the record itself cannot say either way - never guessed into
# "unresolved" (Eval_Signal directive, 2026-09-27; suspect added by Eval_Pinned_Audit).
OUTCOMES = ("resolved", "unresolved", "infra", "suspect", "unknown")

# Text markers `classify` matches in a trial's "note" (case-insensitive), in the order
# `run_trial`/`grade` actually write them (eval_run.py): a refusal note wins over a timeout
# note (see the docstring on the `refused` field in Eval_Trial_Rules_And_Refusals_Directive
# §3.3 - "the refusal is the root cause"), so ordering here mirrors that precedence.
# "billing:" rides the same idea: run_trial stamps it ahead of every other note when an
# aider trial's log shows a provider billing/quota error, so the note alone classifies
# the trial as infra even where the refused count is absent.
_INFRA_NOTE_MARKERS = (
    ("refused:", "refused"),
    ("billing:", "billing"),
    ("timed out", "timeout"),
    ("no diff", "no_diff"),
    ("nothing to commit", "no_diff"),
)


def classify(record: dict) -> tuple[str, str]:
    """(outcome, reason) for one evals.jsonl record - `OUTCOMES` plus a short reason
    ("" for resolved/unresolved). Resolved trials never look past `resolved`. Otherwise:

    - `refused` > 0, or the note names a refusal/timeout/no-diff -> "infra".
    - a nonzero exit code the harness never explained -> "infra", reason "died".
    - the audit pass (eval_audit.classify_trial over the record plus its trial log)
      catches what the note alone missed -> "infra" for a provider/harness wall,
      "suspect" for the exit-0/fast/f2p-0/no-diff shape.
    - the record predates refusal-tracking (Eval_Trial_Rules_And_Refusals_Directive,
      2026-09-25 added the `refused` field; `evals.jsonl` lines before that have no such
      key) -> "unknown": the harness had no way to notice a refusal on that trial, so an
      unmarked one is not evidence it ran clean.
    - otherwise the harness checked and found nothing wrong -> "unresolved": a real
      attempt, graded, that the hidden check failed.
    """
    if record.get("resolved"):
        return "resolved", ""
    note = str(record.get("note") or "").lower()
    if "refused" in record and int(record.get("refused") or 0) > 0:
        return "infra", "refused"
    for marker, reason in _INFRA_NOTE_MARKERS:
        if marker in note:
            return "infra", reason
    exit_code = record.get("exit")
    if exit_code is not None:
        try:
            if int(exit_code) != 0:
                return "infra", "died"
        except (TypeError, ValueError):
            pass
    # The audit pass (Eval_Pinned_Audit, 2026-10-04): a record that looks clean
    # can still hide a provider quota wall in its log (2026-09-29: 23 aider
    # trials scored "unresolved" on Gemini 402 retry loops), and an exit-0 run
    # under 3 minutes with f2p 0 and no diff is "suspect" - neither may land in
    # "unresolved".
    log_text = _trial_log_text(record)
    verdict = eval_audit.classify_trial(record, log_text)
    if verdict == "infra-lost":
        return "infra", eval_audit.infra_reason(record, log_text) or "audit"
    if verdict == "suspect":
        return "suspect", "exit 0 under 3 min, f2p 0, no diff"
    if "refused" not in record:
        return "unknown", "no refused/note signal recorded (pre-refusal-tracking trial)"
    return "unresolved", ""


def _trial_log_text(record: dict) -> str:
    """The trial log's text for the audit pass, or "" when the record names no
    readable log - a missing log proves nothing either way."""
    try:
        return Path(record.get("log") or "").read_text(
            encoding="utf-8", errors="replace")
    except OSError:
        return ""


def infra_reasons(records: list[dict]) -> dict[str, int]:
    """Count of infra-classified trials by reason, across every config in `records`."""
    out: dict[str, int] = {}
    for r in records:
        outcome, reason = classify(r)
        if outcome == "infra":
            out[reason] = out.get(reason, 0) + 1
    return out


@dataclass
class Summary:
    config: str
    tasks: int = 0
    trials: int = 0
    resolved: int = 0
    unresolved: int = 0
    infra: int = 0
    suspect: int = 0
    unknown: int = 0
    refused: int = 0            # legacy: trials with >=1 refused tool call (may overlap infra)
    pass_at_k: float = 0.0
    pass_hat_k: float = 0.0
    k: int = 0
    credits: float = 0.0
    minutes: list = field(default_factory=list)
    usd_marginal_total: float | None = None   # stays None when no trial reported a cost
    tokens_total: int = 0                     # in+out summed over trials that reported usage
    tokens_resolved_measured: int = 0         # resolved trials that reported usage -
                                            # the tokens/success denominator: a resolved
                                            # trial with no usage data is not a zero
    per_task: dict = field(default_factory=dict)       # task -> [resolved, trials]
    ctx_tokens: int = 0         # ledger context over the resolved trials it could join
    ctx_count: int = 0

    @property
    def tokens_per_merge(self) -> int | None:
        return self.ctx_tokens // self.ctx_count if self.ctx_count else None

    @property
    def fair(self) -> int:
        """resolved + unresolved: trials a real attempt was graded on. pass@1 and its CI
        are computed over this, not `trials` - infra-lost and unknown trials are shown
        alongside, never averaged in."""
        return self.resolved + self.unresolved

    def as_dict(self) -> dict:
        ci = wilson(self.resolved, self.trials)                  # legacy: over every trial
        fair_ci = wilson(self.resolved, self.fair)                # over fair trials only
        return {"config": self.config, "tasks": self.tasks, "trials": self.trials,
                "refused_trials": self.refused,
                "pass@1": round(self.resolved / self.trials, 3) if self.trials else None,
                "pass@1_ci95": [round(ci[0], 3), round(ci[1], 3)] if ci else None,
                f"pass@{self.k}": round(self.pass_at_k, 3),
                f"pass^{self.k}": round(self.pass_hat_k, 3),
                "credits_per_resolved": (round(self.credits / self.resolved, 2)
                                         if self.resolved else None),
                "median_minutes": (round(statistics.median(self.minutes), 1)
                                   if self.minutes else None),
                # eval-signal (2026-09-27): the fair-trial view - infra/unknown trials
                # excluded from the denominator instead of folded into "unresolved".
                "fair_trials": self.fair,
                "infra_lost": self.infra,
                "suspect": self.suspect,
                "unknown": self.unknown,
                "fair_pass@1": (round(self.resolved / self.fair, 3) if self.fair else None),
                "fair_pass@1_ci95": ([round(fair_ci[0], 3), round(fair_ci[1], 3)]
                                    if fair_ci else None),
                "cost_per_success": (round(self.usd_marginal_total / self.resolved, 6)
                                     if self.resolved and self.usd_marginal_total is not None
                                     else None),
                "tokens_per_success": (round(self.tokens_total / self.tokens_resolved_measured, 0)
                                       if self.tokens_resolved_measured else None),
                "ctx_per_merge": self.tokens_per_merge}


def per_task(records: list[dict], config: str) -> dict[str, list[int]]:
    out: dict[str, list[int]] = {}
    for r in records:
        if r["config"] != config:
            continue
        row = out.setdefault(r["task"], [0, 0])
        row[0] += int(bool(r.get("resolved")))
        row[1] += 1
    return out


def summarize(records: list[dict], k: int = 3, tokens=None) -> list[Summary]:
    """`tokens(work_id)` is a key's ledger context tokens, or None when it has none
    (spend_scorecard.tokens_fn); without it ctx/merge stays empty."""
    out = []
    for config in sorted({r["config"] for r in records}):
        s = Summary(config=config, k=k)
        s.per_task = per_task(records, config)
        rows = [r for r in records if r["config"] == config]
        s.tasks, s.trials = len(s.per_task), len(rows)
        s.resolved = sum(int(bool(r.get("resolved"))) for r in rows)
        s.refused = sum(int(r.get("refused") or 0) > 0 for r in rows)
        for r in rows:
            outcome, _ = classify(r)
            if outcome == "unresolved":
                s.unresolved += 1
            elif outcome == "infra":
                s.infra += 1
            elif outcome == "suspect":
                s.suspect += 1
            elif outcome == "unknown":
                s.unknown += 1
        s.credits = sum(float(r.get("credits") or 0) for r in rows)
        s.minutes = [float(r["minutes"]) for r in rows if r.get("minutes") is not None]
        priced = [float(r["usd_marginal"]) for r in rows
                  if r.get("usd_marginal") is not None]
        s.usd_marginal_total = sum(priced) if priced else None
        measured = [r for r in rows
                    if r.get("tokens_in") is not None or r.get("tokens_out") is not None]
        s.tokens_total = sum(int(r.get("tokens_in") or 0) + int(r.get("tokens_out") or 0)
                             for r in measured)
        s.tokens_resolved_measured = sum(1 for r in measured if r.get("resolved"))
        for r in rows:
            tok = (tokens(str(r["work_id"])) if tokens is not None and r.get("resolved")
                   and r.get("work_id") else None)
            if tok is not None:
                s.ctx_tokens += int(tok)
                s.ctx_count += 1
        eligible = [(c, n) for c, n in s.per_task.values() if n >= k]
        if eligible:
            s.pass_at_k = sum(pass_at(n, c, k) for c, n in eligible) / len(eligible)
            s.pass_hat_k = sum(pass_hat(n, c, k) for c, n in eligible) / len(eligible)
        out.append(s)
    return out


def summarize_by_role(records: list[dict], k: int = 3) -> list[Summary]:
    """Like `summarize`, but grouped by (role, config) - a task's `role` (default "feature",
    stamped onto its trials at eval-run time; see eval_tasks.load and eval_run.run_trial's
    Trial.role) rather than config alone. `Summary.config` on each row is written as
    "<role>/<config>" so `report_text`'s renderer needs no separate role column plumbed
    through - it is already part of the label reported."""
    out = []
    for role in sorted({r.get("role") or "feature" for r in records}):
        role_records = [r for r in records if (r.get("role") or "feature") == role]
        for s in summarize(role_records, k):
            s.config = f"{role}/{s.config}"
            out.append(s)
    return out


def paired(records: list[dict], baseline: str, candidate: str, *, draws: int = 2000,
           seed: int = 0) -> dict:
    """Per-task success-rate difference (candidate - baseline) over the tasks both ran, with
    a bootstrap 95% interval that resamples tasks."""
    a, b = per_task(records, baseline), per_task(records, candidate)
    common = sorted(set(a) & set(b))
    diffs = [b[t][0] / b[t][1] - a[t][0] / a[t][1] for t in common]
    if not diffs:
        return {"tasks": 0, "mean_diff": None, "ci95": None}
    rng = random.Random(seed)
    means = sorted(statistics.fmean(rng.choices(diffs, k=len(diffs))) for _ in range(draws))
    lo, hi = means[int(0.025 * draws)], means[int(0.975 * draws) - 1]
    return {"tasks": len(common), "mean_diff": round(statistics.fmean(diffs), 3),
            "ci95": [round(lo, 3), round(hi, 3)]}


def gate(records: list[dict], baseline: str, candidate: str) -> tuple[bool, list[str]]:
    """(passes, reasons). Advisory until Robert makes it required (D4)."""
    reasons = []
    cmp = paired(records, baseline, candidate)
    if cmp["tasks"] == 0:
        return False, ["no task was run by both configurations"]
    if cmp["ci95"][1] < 0:
        reasons.append(f"pass rate dropped {cmp['mean_diff']:+.0%} over {cmp['tasks']} tasks "
                       f"(95% CI {cmp['ci95'][0]:+.0%} to {cmp['ci95'][1]:+.0%})")
    a, b = per_task(records, baseline), per_task(records, candidate)
    for t in sorted(set(a) & set(b)):
        (ca, na), (cb, nb) = a[t], b[t]
        if ca == na and na > 0 and (nb - cb) >= max(2, (2 * nb + 2) // 3):
            reasons.append(f"{t}: baseline resolved {ca}/{na}, candidate failed {nb - cb}/{nb}")
    return not reasons, reasons


def report_text(summaries: list[Summary]) -> str:
    """The default `agentflow eval results` view (eval-signal, 2026-09-27): fair pass@1
    over resolved+unresolved trials only, with infra-lost and unknown shown next to it
    instead of folded into the rate. `legacy_report_text` is the pre-2026-09-27 view."""
    if not summaries:
        return "no eval trials yet - `agentflow eval run`"
    lines = [f"{'config':28} {'tasks':>5} {'fair trials':>11} {'pass@1 [95% CI]':22} "
             f"{'infra-lost':>10} {'suspect':>7} {'unknown':>7} {'ctx/merge':>9}"]
    for s in summaries:
        d = s.as_dict()
        p1 = ("-" if d["fair_pass@1"] is None else
              f"{d['fair_pass@1']:.0%} "
              f"[{d['fair_pass@1_ci95'][0]:.0%}-{d['fair_pass@1_ci95'][1]:.0%}]")
        ctx = "-" if s.tokens_per_merge is None else fmt_tokens(s.tokens_per_merge)
        lines.append(f"{s.config[:28]:28} {s.tasks:>5} {d['fair_trials']:>11} {p1:22} "
                     f"{d['infra_lost']:>10} {d['suspect']:>7} {d['unknown']:>7} {ctx:>9}")
    lines.append("fair trials = resolved + unresolved (a real attempt the grader judged); "
                 "Wilson 95% over fair trials. infra-lost = refused/timed out/died/"
                 "quota wall/no diff before grading - the log is audited, not just the "
                 "note. suspect = exit 0 under 3 min with f2p 0 and no diff - never "
                 "counted as unresolved. unknown = no refused/note signal recorded (a "
                 "pre-refusal-tracking trial) - never counted as unresolved. "
                 "ctx/merge = ledger context tokens per resolved trial (- when none joins). "
                 "`--legacy` prints the old all-trials pass@1/pass@k/pass^k/cost view.")
    return "\n".join(lines)


def report_text_by_role(summaries: list[Summary]) -> str:
    """`agentflow eval results --by-role`: the fair view grouped by (role, config), with
    tokens/success and cost/success beside pass@1 - the columns a cheaper-model
    promotion decision needs (the candidate's pass@1 CI overlapping the incumbent's
    AND a lower cost per success) at a glance."""
    if not summaries:
        return "no eval trials yet - `agentflow eval run`"
    lines = [f"{'role/config':28} {'tasks':>5} {'fair trials':>11} {'pass@1 [95% CI]':22} "
             f"{'tokens/success':>14} {'cost/success':>12} {'infra-lost':>10} {'unknown':>7}"]
    for s in summaries:
        d = s.as_dict()
        p1 = ("-" if d["fair_pass@1"] is None else
              f"{d['fair_pass@1']:.0%} "
              f"[{d['fair_pass@1_ci95'][0]:.0%}-{d['fair_pass@1_ci95'][1]:.0%}]")
        tok = "-" if d["tokens_per_success"] is None else f"{d['tokens_per_success']:g}"
        cost = "-" if d["cost_per_success"] is None else f"{d['cost_per_success']:g}"
        lines.append(f"{s.config[:28]:28} {s.tasks:>5} {d['fair_trials']:>11} {p1:22} "
                     f"{tok:>14} {cost:>12} {d['infra_lost']:>10} {d['unknown']:>7}")
    lines.append("grouped by task role x config (role comes from task.toml, default "
                 "'feature'). tokens/success divides measured tokens by the resolved "
                 "trials that reported usage - a resolved trial with no usage data is "
                 "not silently a zero; '-' means nothing measured. cost/success is "
                 "usd_marginal per resolved trial. Other columns match the default view.")
    return "\n".join(lines)


def legacy_report_text(summaries: list[Summary]) -> str:
    """The pre-2026-09-27 `agentflow eval results` view: pass@1 (and its Wilson CI) over
    every trial, refused/infra trials folded into "unresolved" - kept reachable behind
    `--legacy` for anything that still wants the all-trials numbers."""
    if not summaries:
        return "no eval trials yet - `agentflow eval run`"
    k = summaries[0].k
    lines = [f"{'config':28} {'tasks':>5} {'trials':>6} {'refused':>7}  {'pass@1 [95% CI]':22} "
             f"{'pass@' + str(k):>7} {'pass^' + str(k):>7} {'cr/resolved':>11} {'med min':>7}"]
    for s in summaries:
        d = s.as_dict()
        p1 = ("-" if d["pass@1"] is None else
              f"{d['pass@1']:.0%} [{d['pass@1_ci95'][0]:.0%}-{d['pass@1_ci95'][1]:.0%}]")
        cr = "-" if d["credits_per_resolved"] is None else f"{d['credits_per_resolved']:.2f}"
        med = "-" if d["median_minutes"] is None else f"{d['median_minutes']:g}"
        lines.append(f"{s.config[:28]:28} {s.tasks:>5} {s.trials:>6} {s.refused:>7}  {p1:22} "
                     f"{d[f'pass@{k}']:>7.0%} {d[f'pass^{k}']:>7.0%} {cr:>11} {med:>7}")
    lines.append(f"pass@{k}/pass^{k} over tasks with at least {k} trials. Wilson 95% on pass@1. "
                 "refused = trials that died on a rejected tool call (still counted as "
                 "unresolved).")
    return "\n".join(lines)


def _evals_file(args) -> Path:
    if getattr(args, "file", None):
        return Path(args.file)
    from agentflow_loop.eval_run import EVALS_FILE, _state_dir
    return _state_dir() / "evals" / EVALS_FILE


def _ledger_tokens():
    """The `budget types` join (spend_scorecard.tokens_fn) over this install's ledger,
    or None when there is no settings/ledger to read - ctx/merge then shows `-`."""
    try:
        from agentflow_loop import eval_run, spend, spend_scorecard
        settings = eval_run._settings()
        if settings is None:
            return None
        return spend_scorecard.tokens_fn(settings, {}, spend._agent_registry(settings))
    except Exception:                                                    # noqa: BLE001
        return None


def main(args) -> int:
    records = load(_evals_file(args))
    if args.eval_cmd == "results":
        by_role = getattr(args, "by_role", False)
        rows = (summarize_by_role(records, args.k) if by_role
                else summarize(records, args.k, tokens=_ledger_tokens()))
        if args.json:
            print(json.dumps([s.as_dict() for s in rows], indent=2))
        else:
            render = (report_text_by_role if by_role
                      else legacy_report_text if getattr(args, "legacy", False)
                      else report_text)
            print(render(rows))
        return 0
    ok, reasons = gate(records, args.baseline, args.candidate)
    cmp = paired(records, args.baseline, args.candidate)
    if cmp["tasks"]:
        print(f"{args.candidate} vs {args.baseline}: {cmp['mean_diff']:+.0%} over "
              f"{cmp['tasks']} tasks (95% CI {cmp['ci95'][0]:+.0%} to {cmp['ci95'][1]:+.0%})")
    print("gate: PASS" if ok else "gate: FAIL - " + "; ".join(reasons))
    return 0 if ok else 1
