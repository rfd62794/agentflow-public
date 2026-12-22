"""shadow-review-ac's emit half: the shadow reviewer fed the criteria.

A prompt variant of free_shadow_review (Free_Shadow_Prompt_Variant_Directive):
where shadow-review reads only the diff, this prompt also embeds the
directive's own completion/acceptance criteria - the "what this change was
supposed to do" a maintainer judges by and a diff-only verdict cannot see.
Its predictions are graded by free_shadow_joiner under the same truth rules,
so one ledger measures both prompts and says which earns adoption. Adoption
is a later decision; this module only adds the variant and its measurement.

The module imports nothing from free_fill: items() takes its seams
(label_of, diff_of, head_sha_of, criteria_of) injected so tests pass fakes
and the emit side never acquires free_fill's import graph.
"""

from __future__ import annotations

import re
from pathlib import Path

WORKLOAD = "shadow-review-ac"

AC_PROMPT = (
    "You are the second reviewer on a pull request branch. Read the diff and "
    "the directive's own acceptance criteria, then decide what a careful "
    "maintainer would do with it. Answer on the LAST line with exactly one "
    "of: VERDICT: MERGE (correct and complete against the criteria, safe to "
    "merge as is), VERDICT: FIX (a concrete defect, an unmet criterion or a "
    "missing test a small change would fix), VERDICT: HOLD (the direction is "
    "wrong, risky, or needs a human decision). Before the verdict give at "
    "most five lines of reasons. Advisory only - a human decides.\n\n"
    "Criteria:\n{criteria}\n\nDiff:\n{diff}")

#: The cap on the criteria text one prompt carries - the section is context
#: for the verdict, not the whole directive body.
CRITERIA_CHARS = 1500

_CRITERIA_HEAD = re.compile(
    r"^#{1,6}\s+\d*\.?\s*(completion criteria|acceptance)\b", re.I)
_HEAD = re.compile(r"^#{1,6}\s")


def criteria_of(d) -> str:
    """The real `criteria_of` seam: the directive file's
    completion-criteria/acceptance section, capped at CRITERIA_CHARS. Empty
    when the file cannot be read or names no criteria section."""
    try:
        text = Path(str(getattr(d, "path", "") or "")).read_text(
            encoding="utf-8", errors="replace")
    except Exception:                                   # noqa: BLE001
        return ""
    lines = text.splitlines()
    start = next((i + 1 for i, ln in enumerate(lines)
                  if _CRITERIA_HEAD.match(ln)), None)
    if start is None:
        return ""
    body = []
    for ln in lines[start:]:
        if _HEAD.match(ln) or ln.lstrip().startswith("<!--"):
            break
        body.append(ln)
    return "\n".join(body).strip()[:CRITERIA_CHARS]


def items(settings, directives, *, label_of, diff_of, head_sha_of,
          criteria_of) -> list:
    """One tagged item per Review row with a diff, a head sha and criteria -
    the sha is what the join anchors on, so a row without one never gets an
    item. A row in a protected repo never gets one either; a row whose
    directive names no criteria gets none here, shadow-review's diff-only
    read already covers it. A raising seam callable skips its row, never
    kills the pass."""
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
            criteria = criteria_of(d)
            if not criteria:
                continue
            file = Path(str(getattr(d, "path", "") or "")).name
        except Exception:                               # noqa: BLE001
            continue
        branch = getattr(d, "branch", None) or ""
        out.append({"key": f"shadow-ac:{d.repo}/{file}:{branch}@{str(sha)[:12]}",
                    "kind": "review", "repo": d.repo, "file": file,
                    "prompt": AC_PROMPT.format(criteria=criteria, diff=diff),
                    "sha": sha, "workload": WORKLOAD,
                    "id": f"{WORKLOAD}:{d.repo}/{file}:{sha}"})
    return out
