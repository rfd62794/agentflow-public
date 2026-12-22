"""shadow-review's emit half: a second, sharper read beside review-triage.

Where review-triage asks PASS/FLAG, the shadow reviewer answers what a
careful maintainer would do with the diff: MERGE, FIX or HOLD. The verdict
is recorded as a prediction row the sweep's joiner later grades against the
row's real fate - advisory only, never an approval, label or merge. Its
ledger rows are the evidence the promotion gate reads.

The module imports nothing from free_fill: items() takes its seams
(label_of, diff_of, head_sha_of) injected so tests pass fakes and the emit
side never acquires free_fill's import graph.
"""

from __future__ import annotations

import re
from pathlib import Path

WORKLOAD = "shadow-review"

VERDICT_RE = re.compile(r"VERDICT:\s*(MERGE|FIX|HOLD)", re.I)

SHADOW_PROMPT = (
    "You are the second reviewer on a pull request branch. Read the diff and "
    "decide what a careful maintainer would do with it. Answer on the LAST "
    "line with exactly one of: VERDICT: MERGE (correct and complete, safe to "
    "merge as is), VERDICT: FIX (a concrete defect or missing test a small "
    "change would fix), VERDICT: HOLD (the direction is wrong, risky, or "
    "needs a human decision). Before the verdict give at most five lines of "
    "reasons. Advisory only - a human decides.\n\nDiff:\n{diff}")


def claim(text) -> str:
    """The structured claim a shadow-review prediction row carries: the LAST
    VERDICT: line, upper-cased, so a quoted example earlier in the answer
    never wins over the real verdict. Anything else is "other"."""
    verdict = None
    for m in VERDICT_RE.finditer(str(text or "")):
        verdict = m.group(1).upper()
    return verdict or "other"


def items(settings, directives, *, label_of, diff_of, head_sha_of) -> list:
    """One tagged item per Review row with a diff and a head sha - the sha is
    what the join anchors on, so a row without one never gets an item. A row
    in a protected repo never gets one either. A raising seam callable skips
    its row, never kills the pass."""
    protected = getattr(settings, "protected", frozenset()) or frozenset()
    out = []
    for d in directives:
        try:
            if getattr(d, "repo", None) in protected:
                continue
            if label_of(d) != "Review":
                continue
            diff = diff_of(d)
            if not diff:
                continue
            sha = head_sha_of(d)
            if not sha:
                continue
            file = Path(str(getattr(d, "path", "") or "")).name
        except Exception:                               # noqa: BLE001
            continue
        branch = getattr(d, "branch", None) or ""
        out.append({"key": f"shadow:{d.repo}/{file}:{branch}@{str(sha)[:12]}",
                    "kind": "review", "repo": d.repo, "file": file,
                    "prompt": SHADOW_PROMPT.format(diff=diff),
                    "sha": sha, "workload": WORKLOAD,
                    "id": f"{WORKLOAD}:{d.repo}/{file}:{sha}"})
    return out
