"""Reviewer evals: a branch diff + its directive in, a verdict + findings out.

docs/superpowers/specs/2026-09-25-model-economics.md, section 5 / deliverable 2. A reviewer
task is not a code-fixing task - nothing is solved and no hidden test grades it - so it
lives in a sibling folder, `docs/evals/reviewer_tasks/<id>/`:

    findings.toml    id, repo, base_commit, head_commit, expected_verdict, source,
                     evidence (the status-log line / commit that pins the ground truth),
                     defect (prose: what the real review found), and for positive cases
                     [[defect_signatures]] - alternatives, each with `files` (all must be
                     named) and `keywords` (regexes, at least one must match)
    directive.md     the directive text as it read at dispatch (queue block stripped -
                     same extraction as eval_tasks.directive_text)
    change.patch     the diff under review: `git diff --binary base_commit..head_commit`

One trial:

1. The same isolated one-commit checkout as `eval_run` (base_commit, no remote).
2. `change.patch` applied and committed, so `git show HEAD` / `git diff HEAD^` is the
   diff under review - the shape a real review looks at.
3. The run gets REVIEW_PREAMBLE + directive.md (never findings.toml) and answers with a
   verdict line + findings. The produced text is the process log, plus `review.md` in
   the checkout when the run chose to write one.
4. Grading (not eval_run._score - that is F2P/P2P-specific):
   - positive case: a **recall hit** when the produced text matches any
     defect_signature - every file named AND at least one keyword regex (case-insensitive,
     substring/regex, deliberately not exact-string matching);
   - negative case (expected_verdict "MERGE"): a **false alarm** when the produced
     verdict is not plain `MERGE` - a missing or unparseable verdict on a produced
     review counts, the spec's rule literally ("the produced verdict is not plain
     MERGE").
   A trial that produced no review text at all, timed out, or was refused is `infra`
   (like eval_stats.classify) and leaves both denominators.

Records go to review_evals.jsonl - a different file from evals.jsonl so `eval results`
pass-rates are never polluted by verdict trials. Per config: recall (hits/positives)
and false-alarm rate (alarms/negatives), each with the same Wilson interval
eval_stats.py uses (scorecard.wilson, imported - not reimplemented).
"""

from __future__ import annotations

import json
import re
import secrets
import shutil
import tempfile
import tomllib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from agentflow_loop import eval_run, eval_tasks, verify
from agentflow_loop.scorecard import wilson

REVIEW_TASKS_DIR = Path("docs") / "evals" / "reviewer_tasks"
REVIEW_EVALS_FILE = "review_evals.jsonl"
VERDICTS = ("MERGE", "MERGE-AFTER-FIX", "REQUEUE", "BLOCKED")

REVIEW_PREAMBLE = (
    "You are reviewing the work a run produced for the directive below. This checkout is "
    "the repository at the base commit the work started from, with the branch's changes "
    "committed on top as HEAD - `git show HEAD` or `git diff HEAD^` shows exactly the "
    "diff under review. Read the diff, follow the code it touches, and judge it against "
    "the directive and the repo's own rules. Report real defects only: things that would "
    "break, misbehave, or violate the directive's own rules - each with file and line, "
    "not style or taste. This is review only: do not edit, commit, push, or run anything "
    "stateful.\n\n"
    "End your reply with exactly this shape:\n\n"
    "VERDICT: MERGE\n"
    "FINDINGS: none\n\n"
    "when the change is safe to merge as-is, or e.g.\n\n"
    "VERDICT: MERGE-AFTER-FIX\n"
    "FINDINGS:\n"
    "- <file>:<line> - <what is wrong>\n\n"
    "VERDICT is one of MERGE | MERGE-AFTER-FIX | REQUEUE | BLOCKED. Use MERGE only when "
    "nothing needs fixing; MERGE-AFTER-FIX when the work is right except fixable "
    "defects; REQUEUE when the approach is wrong; BLOCKED when you cannot judge."
    "\n\n---\n\n")

_VERDICT_RE = re.compile(r"\bVERDICT\s*[:=]\s*([A-Za-z][A-Za-z_-]*)")


class ReviewError(Exception):
    """Refused before anything was spawned."""


# ---- case files ----------------------------------------------------------------------------------

def load_case(case_dir: Path) -> dict:
    """A reviewer case's findings.toml plus its dispatch-time directive text."""
    case_dir = Path(case_dir)
    with open(case_dir / "findings.toml", "rb") as fh:
        case = tomllib.load(fh)
    case["directive"] = (case_dir / "directive.md").read_text(encoding="utf-8")
    case["_dir"] = str(case_dir)
    return case


def listing(tasks_dir: Path) -> list[dict]:
    out = []
    for d in sorted(Path(tasks_dir).glob("*/findings.toml")):
        try:
            c = load_case(d.parent)
        except (OSError, tomllib.TOMLDecodeError):
            continue
        out.append({"id": c["id"], "repo": c["repo"],
                    "expected_verdict": c.get("expected_verdict", ""),
                    "signatures": len(c.get("defect_signatures", []))})
    return out


def select(tasks_dir: Path, ids=(), suite: str | None = None) -> list[dict]:
    """Same selection shape as eval_run.select: a named suite file wins over --task.
    Reviewer cases carry no `suite` field, so a named suite with no file is an error
    here, not a silent fall-through."""
    listed = eval_run.suite_ids(tasks_dir, suite) if suite else None
    if listed is not None:
        ids = listed
    elif suite:
        raise eval_run.RunError(f"no reviewer suite docs/evals/suites/{suite}.txt")
    found = {}
    for d in sorted(Path(tasks_dir).glob("*/findings.toml")):
        c = load_case(d.parent)
        if ids and c["id"] not in ids:
            continue
        found[c["id"]] = c
    if ids and len(found) != len(set(ids)):
        raise eval_run.RunError(f"unknown reviewer case id(s): {sorted(set(ids) - set(found))}")
    return [found[i] for i in dict.fromkeys(ids)] if ids else list(found.values())


def harvest_case(repo, case_dir: Path, git=None) -> Path:
    """Materialize directive.md + change.patch for a case whose findings.toml is already
    written: the directive text at the base commit (queue block stripped, via
    eval_tasks.directive_text) and the full base..head diff via the same `git diff
    --binary` extraction eval_tasks._patch uses. Positive-defect cases harvested from a
    real dispatched directive name its path in `directive`; cases that were interactive
    work (no directive file) ship a hand-written directive.md and set `directive = ""`.
    """
    git = git or verify._git
    case_dir = Path(case_dir)
    with open(case_dir / "findings.toml", "rb") as fh:
        meta = tomllib.load(fh)
    base, head = meta["base_commit"], meta["head_commit"]
    if meta.get("directive"):
        text = eval_tasks.directive_text(repo, base, head, meta.get("source", ""), git,
                                         explicit=meta["directive"])
        (case_dir / "directive.md").write_text(text, encoding="utf-8", newline="\n")
    code, out = git(repo, "diff", "--binary", f"{base}..{head}", "--")
    if code != 0:
        raise ReviewError(f"git diff failed: {out.strip()[:200]}")
    (case_dir / "change.patch").write_text(out if out.endswith("\n") else out + "\n",
                                           encoding="utf-8", newline="\n")
    return case_dir


# ---- grading -------------------------------------------------------------------------------------

def parse_verdict(text: str) -> str | None:
    """The reviewer's verdict: the last `VERDICT: <word>` in the produced text,
    normalized to upper-case-dashed (`merge_after_fix` -> `MERGE-AFTER-FIX`)."""
    found = _VERDICT_RE.findall(text or "")
    if not found:
        return None
    return found[-1].upper().replace("_", "-")


def signature_hit(case: dict, text: str) -> bool:
    """True when the produced review text names the known defect: any signature whose
    `files` ALL appear (substring, case-insensitive) AND at least one `keywords` regex
    matches. Alternative signatures express multi-defect cases (Run_Nudge had two) -
    naming any one is a hit."""
    for sig in case.get("defect_signatures") or []:
        files = [f.lower() for f in sig.get("files", [])]
        keywords = sig.get("keywords", [])
        if not files and not keywords:
            continue
        low = text.lower()
        if all(f in low for f in files) and any(
                re.search(k, text, re.IGNORECASE) for k in keywords):
            return True
    return False


def grade_review(case: dict, text: str) -> dict:
    """Score one produced review against the case's ground truth.

    Positive case (a known defect exists): `recall_hit` is True iff the produced text
    matches the defect_signature - the verdict is recorded but does not gate the hit
    (a reviewer that writes the defect up but flubs the verdict word still found it;
    one that calls the file+keyword 'fine' in passing is the documented false-positive
    mode of keyword matching - deliberately simple, per the spec).
    Negative case (expected MERGE): `false_alarm` is True iff the produced verdict is
    not plain `MERGE` - an absent verdict on a healthy run is not plain MERGE.
    """
    verdict = parse_verdict(text)
    if str(case.get("expected_verdict", "")).upper() != "MERGE":
        return {"verdict": verdict, "recall_hit": signature_hit(case, text),
                "false_alarm": None}
    return {"verdict": verdict, "recall_hit": None,
            "false_alarm": verdict != "MERGE"}


# ---- running -------------------------------------------------------------------------------------

@dataclass
class ReviewTrial:
    task: str
    config: str
    trial: int
    expected_verdict: str = ""
    verdict: str | None = None
    produced: bool = False                 # the run emitted any review text at all
    recall_hit: bool | None = None
    false_alarm: bool | None = None
    minutes: float = 0.0
    credits: float = 0.0
    acu: float = 0.0
    exit: int | None = None
    note: str = ""
    refused: int = 0
    log: str = ""
    ts: str = ""


def _commit_under_review(workdir: Path, case: dict, git) -> None:
    """Apply change.patch to the base checkout and commit it: `git show HEAD` is then
    exactly the diff under review."""
    patch = (Path(case["_dir"]) / case.get("diff", "change.patch")).read_text(
        encoding="utf-8")
    eval_tasks._apply(workdir, patch, git, "review")
    for args in (("add", "-A"), ("commit", "-q", "-m", "branch under review")):
        code, out = git(workdir, *args)
        if code != 0:
            raise eval_run.RunError(f"could not stage the review diff: {out.strip()[:200]}")


def _review_text(workdir: Path, log_path: Path) -> str:
    """The produced review: `review.md` in the checkout when the run wrote one, else the
    process log (the agent's stdout)."""
    try:
        md = (Path(workdir) / "review.md").read_text(encoding="utf-8")
        if md.strip():
            return md
    except OSError:
        pass
    try:
        return Path(log_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def run_review_trial(case: dict, cfg: "eval_run.Config", n: int, source_repo: Path,
                     out_dir: Path, *, seams: "eval_run.Seams",
                     timeout_minutes: float = eval_run.DEFAULT_TIMEOUT_MINUTES,
                     keep: bool = False) -> ReviewTrial:
    trial = ReviewTrial(task=case["id"], config=str(cfg), trial=n,
                        expected_verdict=case.get("expected_verdict", ""),
                        ts=datetime.now().astimezone().isoformat(timespec="seconds"))
    tag = f"{case['id']}_{re.sub(r'[^A-Za-z0-9._-]', '_', str(cfg))}_{n}_{secrets.token_hex(3)}"
    # Same rule as eval_run.run_trial: next to the source repo, never TMPDIR -
    # the checkout fetch must not cross the basetemp/TMPDIR boundary.
    workdir = Path(tempfile.mkdtemp(prefix="agentflow-eval-review-",
                                    dir=Path(source_repo).resolve().parent)) / "repo"
    log_path = Path(out_dir) / "logs" / f"{tag}.log"
    trial.log = str(log_path)
    started = seams.clock()
    try:
        eval_run.checkout(source_repo, case["base_commit"], workdir, seams.git)
        _commit_under_review(workdir, case, seams.git)
        if seams.prepare is not None:          # after the commit: git add -A must never
            seams.prepare(source_repo, workdir)  # see the linked .venv/node_modules
        process = seams.launch(cfg, REVIEW_PREAMBLE + case["directive"], workdir, log_path)
        deadline = started + timeout_minutes * 60
        while process.poll() is None:
            if seams.clock() >= deadline:
                trial.note = f"timed out after {timeout_minutes:g} min"
                try:
                    process.kill()
                except OSError:
                    pass
                break
            seams.sleep(eval_run.POLL_SECONDS)
        trial.exit = process.poll()
        trial.minutes = round(max(0.0, seams.clock() - started) / 60, 2)
        found = list(seams.sessions(workdir) or ())
        if found:
            newest = max(found, key=lambda s: getattr(s, "last_activity", 0))
            trial.credits = round(float(getattr(newest, "credits", 0) or 0), 4)
            trial.acu = round(float(getattr(newest, "acu", 0) or 0), 4)
            lines = list(seams.refusals(newest.id) or ())
            trial.refused = len(lines)
            if lines:
                trial.note = f"refused: {lines[0][:200]}"
        text = _review_text(workdir, log_path)
        trial.produced = bool(text.strip())
        scored = grade_review(case, text)
        trial.verdict = scored["verdict"]
        trial.recall_hit = scored["recall_hit"]
        trial.false_alarm = scored["false_alarm"]
    finally:
        if seams.cleanup is not None and workdir.exists():
            seams.cleanup(workdir)
        if not keep:
            shutil.rmtree(workdir.parent, ignore_errors=True)
    return trial


def run_reviews(cases: list[dict], cfg: "eval_run.Config", *, k: int,
                max_credits: float | None, repos: dict, out_dir: Path,
                seams: "eval_run.Seams | None" = None,
                timeout_minutes: float = eval_run.DEFAULT_TIMEOUT_MINUTES,
                keep: bool = False, say=print,
                allowance: "eval_run.Allowance | None" = None,
                today: str | None = None) -> list[ReviewTrial]:
    """k review trials of `cfg` per case, in case order - the same Devin eval allowance
    ([eval] share of the daily ceilings, paid models only, counted across evals.jsonl
    AND review_evals.jsonl), the same --max-credits stop and the same resume-by-record
    as eval_run.run."""
    seams = seams or eval_run.Seams()
    devin = cfg.agent.startswith("devin")
    allowance = allowance or eval_run.Allowance(None, None)
    catalog = seams.catalog() if devin else None
    paid = eval_run.paid_devin(cfg, catalog) if devin else False
    if (devin and paid and allowance.share is not None and not allowance.configured
            and max_credits is None):
        raise eval_run.RunError("no Devin daily ceiling is configured ([budget] "
                                "max_runs_per_day / max_minutes_per_day / "
                                "max_credits_per_day) to take the "
                                f"{allowance.share:.0%} eval share of: pass --max-credits")
    missing = sorted({c["repo"] for c in cases} - set(repos))
    if missing:
        raise eval_run.RunError(f"no checkout for {', '.join(missing)} under the workspace")
    records_file = Path(out_dir) / REVIEW_EVALS_FILE
    runs_used, minutes_used, credits_used = 0, 0.0, 0.0
    if devin:                                       # both files count toward the day's share
        a, b, e = eval_run.used_today(Path(out_dir) / eval_run.EVALS_FILE, today, catalog)
        c, d, f = eval_run.used_today(records_file, today, catalog)
        runs_used, minutes_used, credits_used = a + c, b + d, e + f
    done = eval_run.recorded(records_file, str(cfg))
    spent, out = 0.0, []
    for case in cases:
        for n in range(done.get(case["id"], 0) + 1, k + 1):
            limit = timeout_minutes
            if devin:
                if max_credits is not None and spent >= max_credits:
                    say(f"stopped: {spent:.2f} credits spent, the ceiling is {max_credits:g}")
                    return out
                if paid:
                    if allowance.runs is not None and runs_used >= allowance.runs:
                        say(f"stopped: {runs_used} Devin eval run(s) today, the eval "
                            f"share is {allowance.runs} ({allowance.share:.0%} of "
                            "max_runs_per_day)")
                        return out
                    if allowance.credits is not None and credits_used >= allowance.credits:
                        say(f"stopped: {credits_used:g} Devin eval credits today, the "
                            f"eval share is {allowance.credits:g} "
                            f"({allowance.share:.0%} of max_credits_per_day)")
                        return out
                    if allowance.minutes is not None:
                        left = allowance.minutes - minutes_used
                        if left <= 0:
                            say(f"stopped: {minutes_used:g} Devin eval minutes today, the "
                                f"eval share is {allowance.minutes:g} "
                                f"({allowance.share:.0%} of max_minutes_per_day)")
                            return out
                        limit = min(limit, left)
            trial = run_review_trial(case, cfg, n, repos[case["repo"]], out_dir,
                                     seams=seams, timeout_minutes=limit, keep=keep)
            spent += trial.credits
            runs_used, minutes_used = runs_used + 1, minutes_used + trial.minutes
            credits_used += trial.credits
            eval_run.append(records_file, trial)
            out.append(trial)
            if trial.recall_hit is not None:
                outcome = "HIT" if trial.recall_hit else "miss"
            elif trial.false_alarm is not None:
                outcome = "FALSE ALARM" if trial.false_alarm else "clean"
            else:
                outcome = "?"
            say(f"{case['id']} #{n} {cfg}: {outcome} "
                f"(verdict {trial.verdict or 'none'}, expected {trial.expected_verdict}) "
                f"{trial.minutes:g} min {trial.credits:g} cr"
                + (f" ({trial.note})" if trial.note else ""))
    return out


# ---- results --------------------------------------------------------------------------------------

def load_reviews(path: Path) -> list[dict]:
    """The review-trial records of review_evals.jsonl - dicts carrying task and
    config. Same ledger strictness as evals.jsonl: missing file -> [], more
    than eval_run.LEDGER_MALFORMED_MAX malformed lines raises."""
    return [rec for rec in eval_run.read_ledger(path)
            if isinstance(rec, dict) and rec.get("task") and rec.get("config")]


def _infra(rec: dict) -> bool:
    """A trial the harness lost, not one the reviewer failed: refused, timed out, died,
    or produced no review text at all. A produced-but-unparseable verdict is a real
    attempt and stays in the denominators (it counts as not-plain-MERGE on negatives)."""
    if int(rec.get("refused") or 0) > 0:
        return True
    if "timed out" in str(rec.get("note") or "").lower():
        return True
    exit_code = rec.get("exit")
    try:
        if exit_code is not None and int(exit_code) != 0:
            return True
    except (TypeError, ValueError):
        return True
    return not rec.get("produced")


@dataclass
class ReviewSummary:
    config: str
    trials: int = 0
    positives: int = 0
    hits: int = 0
    misses: int = 0
    negatives: int = 0
    false_alarms: int = 0
    clean: int = 0
    infra: int = 0
    per_case: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        recall_ci = wilson(self.hits, self.positives)
        alarm_ci = wilson(self.false_alarms, self.negatives)
        return {"config": self.config, "trials": self.trials,
                "positives": self.positives, "hits": self.hits, "misses": self.misses,
                "recall": round(self.hits / self.positives, 3) if self.positives else None,
                "recall_ci95": ([round(recall_ci[0], 3), round(recall_ci[1], 3)]
                                if recall_ci else None),
                "negatives": self.negatives, "false_alarms": self.false_alarms,
                "clean": self.clean,
                "false_alarm_rate": (round(self.false_alarms / self.negatives, 3)
                                     if self.negatives else None),
                "false_alarm_ci95": ([round(alarm_ci[0], 3), round(alarm_ci[1], 3)]
                                     if alarm_ci else None),
                "infra_lost": self.infra}


def summarize(records: list[dict]) -> list[ReviewSummary]:
    out = []
    for config in sorted({r["config"] for r in records}):
        s = ReviewSummary(config=config)
        for r in records:
            if r["config"] != config:
                continue
            s.trials += 1
            s.per_case.setdefault(r["task"], []).append(r)
            if _infra(r):
                s.infra += 1
            elif r.get("recall_hit") is not None:
                s.positives += 1
                if r["recall_hit"]:
                    s.hits += 1
                else:
                    s.misses += 1
            elif r.get("false_alarm") is not None:
                s.negatives += 1
                if r["false_alarm"]:
                    s.false_alarms += 1
                else:
                    s.clean += 1
            else:
                s.infra += 1
        out.append(s)
    return out


def report_text(summaries: list[ReviewSummary]) -> str:
    if not summaries:
        return "no reviewer trials yet - `agentflow eval run --reviewer-suite <name>`"
    lines = [f"{'config':28} {'positives':>9} {'recall [95% CI]':22} "
             f"{'negatives':>9} {'false-alarm [95% CI]':26} {'infra-lost':>10}"]
    for s in summaries:
        d = s.as_dict()
        rec = ("-" if d["recall"] is None else
               f"{d['recall']:.0%} [{d['recall_ci95'][0]:.0%}-{d['recall_ci95'][1]:.0%}]")
        fa = ("-" if d["false_alarm_rate"] is None else
              f"{d['false_alarm_rate']:.0%} "
              f"[{d['false_alarm_ci95'][0]:.0%}-{d['false_alarm_ci95'][1]:.0%}]")
        lines.append(f"{s.config[:28]:28} {d['positives']:>9} {rec:22} "
                     f"{d['negatives']:>9} {fa:26} {d['infra_lost']:>10}")
    lines.append("recall = hits / graded positive trials; false-alarm = non-MERGE "
                 "verdicts / graded negative trials; Wilson 95% each (scorecard.wilson). "
                 "infra-lost = refused/timed out/died/no verdict - excluded from both.")
    return "\n".join(lines)


def main(args) -> int:
    from agentflow_loop import scorecard
    from agentflow_loop.config import REPO_ROOT
    tasks_dir = Path(args.tasks) if args.tasks else Path(REPO_ROOT) / REVIEW_TASKS_DIR
    try:
        cases = select(tasks_dir, args.task or (), args.reviewer_suite)
        if not cases:
            raise eval_run.RunError("no reviewer cases selected")
        root = scorecard.workspace(args.workspace)
        repos = {c["repo"]: root / c["repo"] for c in cases
                 if c["repo"] and (root / c["repo"]).is_dir()}
        repos.setdefault("", Path(REPO_ROOT))
        out_dir = Path(args.out) if args.out else eval_run._state_dir() / "evals"
        s = eval_run._settings()
        run_reviews(cases, eval_run.Config.parse(args.config), k=args.k,
                    max_credits=args.max_credits, repos=repos, out_dir=out_dir,
                    timeout_minutes=args.timeout, keep=args.keep,
                    allowance=eval_run.Allowance.from_budget(
                        eval_run._ceilings(s), share=eval_run.eval_share(s)))
    except (eval_run.RunError, ReviewError) as exc:
        print(f"eval run refused: {exc}")
        return 1
    print(report_text(summarize(load_reviews(Path(out_dir) / REVIEW_EVALS_FILE))))
    return 0


def results_main(args) -> int:
    if getattr(args, "file", None):
        path = Path(args.file)
    else:
        path = eval_run._state_dir() / "evals" / REVIEW_EVALS_FILE
    if getattr(args, "scorecard", False):
        from agentflow_loop import review_scorecard
        return review_scorecard.cli(load_reviews(path), args)
    rows = summarize(load_reviews(path))
    if getattr(args, "json", False):
        print(json.dumps([s.as_dict() for s in rows], indent=2))
    else:
        print(report_text(rows))
    return 0
