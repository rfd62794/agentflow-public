"""Eval phase 5: the weekly transcript review, as a specialists job's command.

docs/superpowers/specs/2026-09-24-eval-framework.md, "Phase 5": "a weekly
transcript review: 5 sampled failures, each read by a Claude, with findings
filed as directives". The `[specialists.jobs]` mechanism already runs a command
on a schedule and hands its stdout to a specialist for judgement - this command
is that job's deterministic half: `agentflow transcript-review` samples up to
five failed dispatch attempts from the last week (stratified by cause, seeded
by the ISO week), prints them as redacted text blocks, and the specialist reads
the bundle and files what is worth filing. `eval_transcript_review` is the same
idea's packet variant; this one is the shape the jobs mechanism consumes.

- `NO_CANDIDATES`, exactly, when the window held no failures - the job's
  `skip_if` matches it and no specialist ask is spent.
- Egress: refuses (exit 2) unless `[free] judge_egress = true`, the same opt-in
  `eval judge` requires - transcript text leaves the machine either way.
- Every field that can carry a secret goes through `judge_redact.redact`
  before it reaches stdout. A protected repo is never sampled and its log is
  never opened.
- The command never calls a model and writes nothing: no queue writes, no
  state files. `sample`/`bundle` are pure over injected data; `attach` is the
  thin loader that reads run logs and directive heads.
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta
from pathlib import Path

from agentflow_loop import eval_judge, eval_judge_select, scorecard
from agentflow_loop.judge_redact import redact

SAMPLE_K = 5
LOOKBACK_DAYS = 7
TAIL_CHARS = 6000
NO_CANDIDATES = "NO_CANDIDATES"


def _f(item, name, default=""):
    """Field access that works on dicts and scorecard.Attempt objects alike."""
    if isinstance(item, dict):
        return item.get(name, default)
    return getattr(item, name, default)


def _started(item) -> datetime | None:
    """The attempt's start stamp ('%Y-%m-%d %H:%M'), or None when unparseable."""
    try:
        return datetime.strptime(str(_f(item, "started"))[:16], "%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return None


def _seed_for(now: datetime, seed) -> str:
    """The draw's seed: an explicit --seed wins, else the ISO week - so a
    re-run inside the same week names the same failures."""
    if seed is not None:
        return str(seed)
    iso = now.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def sample(attempts, now, *, k: int = SAMPLE_K, days: int = LOOKBACK_DAYS,
           seed=None) -> list:
    """Up to `k` failed attempts (outcome blocked/killed) started within
    `days` of `now`, stratified by cause: a round-robin over the cause groups
    means one cause never fills the sample while others exist. Deterministic
    for a given seed and week. Protected repos are never candidates."""
    from directive_queue_mcp import config as qconfig
    protected = set(getattr(qconfig, "PROTECTED_REPOS", ()) or ())
    since = now - timedelta(days=days)
    pool = [a for a in attempts
            if _f(a, "outcome") in ("blocked", "killed")
            and _f(a, "repo") not in protected
            and (_started(a) is not None and _started(a) >= since)]
    pool.sort(key=lambda a: str(_f(a, "started")), reverse=True)   # newest first
    if len(pool) <= k:
        return pool
    rng = random.Random(_seed_for(now, seed))
    by_cause: dict[str, list] = {}
    for a in pool:
        by_cause.setdefault(str(_f(a, "cause") or "other"), []).append(a)
    groups = list(by_cause.values())
    for g in groups:
        rng.shuffle(g)
    rng.shuffle(groups)
    picked = []
    while len(picked) < k and groups:
        for g in groups:
            if len(picked) >= k:
                break
            if g:
                picked.append(g.pop())
        groups = [g for g in groups if g]
    return picked


def attach(attempts, *, since: datetime, log_dir, workspace,
           protected=frozenset()) -> list[dict]:
    """The thin loader: failed attempts at or after `since`, joined to their
    run-log tail and the directive head they ran against - the eval_judge
    runs.jsonl join. A protected repo's files are never opened; an attempt
    whose transcript is unreadable drops out before sampling - the bundle
    never asks a specialist to read a file that is not there."""
    runs = eval_judge._runs_by_key(Path(log_dir))
    out = []
    for a in attempts:
        if getattr(a, "outcome", None) not in ("blocked", "killed") \
                or getattr(a, "repo", "") in protected:
            continue
        started = _started(a)
        if started is None or started < since:
            continue
        records = runs.get((a.repo.lower(), a.directive.lower()), [])
        rec = eval_judge._nearest(records, a.started)
        tail = eval_judge._tail_of((rec or {}).get("log"))
        if not tail:
            continue
        directive = Path(workspace) / a.repo / "docs" / "directives" / a.directive
        out.append({"repo": a.repo, "directive": a.directive, "agent": a.agent,
                    "install": a.install, "started": a.started,
                    "outcome": a.outcome, "cause": a.cause,
                    "note": " ".join(str(a.note).split()),
                    "directive_head": eval_judge._head_of(directive),
                    "log_tail": tail})
    out.sort(key=lambda r: r["started"], reverse=True)
    return out


def bundle(items, *, secrets_file, tail_chars: int = TAIL_CHARS) -> str:
    """One redacted text block per item - repo, directive, agent, cause, the
    directive head, the log tail - under a one-line header with the count and
    causes. Every field that can carry a secret goes through redact() before
    it reaches stdout (and from there the specialist)."""
    causes: dict[str, int] = {}
    for item in items:
        cause = str(_f(item, "cause") or "other")
        causes[cause] = causes.get(cause, 0) + 1
    top = ", ".join(f"{c} {n}" for c, n in
                    sorted(causes.items(), key=lambda kv: (-kv[1], kv[0])))
    lines = [f"transcript-review: {len(items)} sampled failure"
             f"{'s' if len(items) != 1 else ''} (causes: {top or 'none'})"]
    for i, item in enumerate(items, 1):
        head = redact(str(_f(item, "directive_head") or "(unreadable)"),
                      secrets_file)
        tail = redact(str(_f(item, "log_tail") or "(no transcript)"),
                      secrets_file)[-tail_chars:]
        note = redact(str(_f(item, "note") or ""), secrets_file)[:200]
        lines += ["",
                  f"=== transcript {i} of {len(items)}: "
                  f"{_f(item, 'repo')}/{_f(item, 'directive')} ===",
                  f"agent: {_f(item, 'agent')} on {_f(item, 'install') or '-'}   "
                  f"started: {_f(item, 'started')}   "
                  f"outcome: {_f(item, 'outcome')}   "
                  f"cause: {_f(item, 'cause') or 'other'}",
                  f"note: {note or '-'}",
                  "--- directive head ---", head,
                  "--- transcript tail ---", tail]
    return "\n".join(lines)


def main(args, *, now: datetime | None = None) -> int:
    """`agentflow transcript-review`: print the window's bundle for the
    specialists job, or exactly NO_CANDIDATES when it held no failures. Exit 2
    without the `[free] judge_egress` opt-in - transcript text leaves the
    machine."""
    from agentflow_loop import eval_run
    from directive_queue_mcp import config as qconfig
    settings = eval_run._settings()
    if not eval_judge._egress_allowed(args, settings):
        print("transcript-review sends transcript text to the specialist - it "
              "needs the same opt-in as eval judge: [free] judge_egress = "
              "true in agentflow.toml")
        return 2
    now = now or datetime.now()
    days = int(getattr(args, "days", None) or LOOKBACK_DAYS)
    workspace = scorecard.workspace(getattr(args, "workspace", None))
    protected = frozenset(getattr(qconfig, "PROTECTED_REPOS", ()) or ())
    log_dir = eval_judge_select.log_dir_for(
        settings, getattr(qconfig, "DISPATCH_LOG_DIR", None) or ".")
    items = attach(scorecard.collect(workspace, protected),
                   since=now - timedelta(days=days), log_dir=log_dir,
                   workspace=workspace, protected=protected)
    picked = sample(items, now, k=int(getattr(args, "k", None) or SAMPLE_K),
                    days=days, seed=getattr(args, "seed", None))
    if not picked:
        print(NO_CANDIDATES)
        return 0
    print(bundle(picked,
                 secrets_file=getattr(settings, "secrets_file", None)))
    return 0
