"""The free reviewer in SHADOW mode (persona upgrade 2, item D).

For each item the caller supplies - {pr, sha, diff, normal_verdict} - the
free lane answers the same reviewer_json contract the normal reviewer
(defs/personas/change-reviewer.md) answers, and one row lands in
<state_dir>/free/reviewer_shadow.jsonl. The normal verdict is the verify
lane's: MERGE and MERGE_WITH_NITS map onto SAFE before comparison.

agreement() scores the rows; promotable() reports whether the shadow log
earns promotion at the promotion gate's own floors (n >= 100, rate >= 0.95;
config may only raise them). It only reports - nothing here gates, labels,
comments, merges or writes the queue, and nothing flips a reviewer to the
free lane. Robert reads promotable() once the log reaches n = 100.

All seams are injected: `ask` is a prompt -> text callable (item C's
free_persona_call.call_for in production, a fake in tests), so nothing here
touches the network or `gh`.
"""

from __future__ import annotations

import contextlib
import json
from datetime import datetime
from pathlib import Path

from agentflow_loop import free_persona_call, free_promotion_gate, reviewer_report

LOG_FILE = "reviewer_shadow.jsonl"
# Diff cap: the scrub runs first - a mid-token cut leaves a token prefix a
# shape no longer matches, so it is always scrub-then-truncate.
DIFF_LIMIT = 12000

PROMPT = (
    "You are the second reviewer on a pull request branch. Read the diff and "
    "answer with ONE reviewer_json object, no prose:\n"
    '{"verdict": "SAFE" or "NEEDS_CHANGES", "concerns": [{"file": "<path>", '
    '"line": <int>, "severity": "low|medium|high", '
    '"cause_class": "harness|builder|coordination|other"}]}\n'
    "Check for: a gate that passed vacuously, file overlap with In-progress "
    "rows, protected paths, secrets or tokens in the diff, and any file "
    "changed the directive's scope does not name. Advisory only - a human "
    "decides.\n\nDiff:\n")

# The verify-lane reviewer vocabulary onto reviewer_json's: a mergeable
# verdict is SAFE; anything else keeps its own name for the comparison.
_NORMAL_TO_SAFE = {"MERGE": "SAFE", "MERGE_WITH_NITS": "SAFE",
                   "SAFE": "SAFE", "NEEDS_CHANGES": "NEEDS_CHANGES"}


def _log_path(settings):
    state_dir = getattr(settings, "state_dir", None)
    return Path(state_dir) / "free" / LOG_FILE if state_dir else None


def _normal_verdict(raw) -> str:
    text = str(raw or "").strip().upper()
    return _NORMAL_TO_SAFE.get(text, text)


def _append(settings, row: dict) -> None:
    path = _log_path(settings)
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, sort_keys=True) + "\n")


def _repo_scope(repo):
    """The usage-row repo label for the shadow ask - a no-op context when
    agentflow_free is absent or the import fails."""
    try:
        from agentflow_free import call_meta
        return call_meta.repo_scope(repo)
    except Exception:                                       # noqa: BLE001
        return contextlib.nullcontext()


def run_one(settings, item, *, ask) -> dict:
    """One shadow verdict and its ledger row; returns the row.

    The diff is scrubbed through item C's guard (protected-repo and
    deny_terms refusals propagate - nothing is sent and the run ends) then
    truncated to DIFF_LIMIT. An unparsable free reply records
    free_verdict "unparsed" and counts as disagreement; a FreeCallError ends
    the run instead - one ask, no retry.
    """
    diff = free_persona_call.guard(str(item.get("diff") or ""), settings)[:DIFF_LIMIT]
    normal = _normal_verdict(item.get("normal_verdict"))
    try:
        with _repo_scope(item.get("repo")):
            free_verdict = reviewer_report.parse(ask(PROMPT + diff))["verdict"]
    except reviewer_report.ReportError:
        free_verdict = "unparsed"
    row = {"v": 1, "ts": datetime.now().isoformat(timespec="seconds"),
           "pr": item.get("pr"), "sha": item.get("sha"),
           "free_verdict": free_verdict, "normal_verdict": normal,
           "agree": free_verdict == normal}
    _append(settings, row)
    return row


def replay(settings, items, *, ask) -> list:
    """run_one over each item the caller supplies (past PRs); returns the
    rows. The first FreeCallError/FreeCallRefused ends the pass - the same
    one-ask-no-retry rule as the adapter."""
    return [run_one(settings, item, ask=ask) for item in items]


def agreement(rows) -> dict:
    """{"n", "agree", "rate"} over shadow-log rows (or run_one returns)."""
    rows = list(rows)
    n = len(rows)
    agree = sum(1 for row in rows if isinstance(row, dict) and row.get("agree"))
    return {"n": n, "agree": agree, "rate": agree / n if n else 0.0}


def promotable(rows, settings) -> tuple[bool, str]:
    """(promote, why) at the promotion gate's own floors: n >= max(100,
    MIN_SAMPLES) and agreement >= max(0.95, MIN_PRECISION), read through
    free_promotion_gate._cfg so a config may only raise them. Reports only;
    nothing is promoted by this answer."""
    cfg = free_promotion_gate._cfg(settings)
    need_n, need_rate = int(cfg["min_samples"]), float(cfg["min_precision"])
    stats = agreement(rows)
    ok = stats["n"] >= need_n and stats["rate"] >= need_rate
    why = (f"n={stats['n']} (need {need_n}), agreement {stats['rate']:.3f} "
           f"(need {need_rate:.2f})")
    return ok, why
