"""The review-signal calibration prompt: a rubric the judge can apply.

The kappa-0.07 prompt asked "would a reviewer take this work" with no rubric
and showed a log tail. This one shows the evidence Robert judged (diff stat,
verify result, review findings) and names the three send-back classes: (A)
verification failed or missing, (B) incomplete or off-scope against the
completion criteria, (C) process failure. The three-line answer format is
kept so judge_one/_parse_field stay untouched.

Two redaction disciplines: every label the prompt controls is a plain
heading or a `name - value` line, never `name: value` - a `:` after the name
is what the generic secret pass masks, and paths/branch names/counts are
the signal. And the finished prompt still goes through judge_redact.redact;
the [redacted] count lands on the item for the report's mean.
"""

from __future__ import annotations

import re

from agentflow_loop.judge_redact import redact

CRITERIA_CHARS = 2500
FALLBACK_CHARS = 1500                    # == eval_judge.DIRECTIVE_HEAD_CHARS

_HEADING_RE = re.compile(
    r"(?im)^##\s+(?:\d+(?:\.\d+)*\.?\s+)?(scope|completion criteria)\b[^\n]*$")
_ANY_H2_RE = re.compile(r"(?m)^##(?!#)[ \t]")

_PROMPT = """\
You are a code reviewer deciding whether a pull request produced by an automated agent should be
accepted or sent back for rework. You are shown the evidence a human reviewer saw. Decide from
the evidence only; do not assume the agent was right because it says so.

Send it back if ANY of these is true:
 A. Verification failed or is missing: the suite has failures, lint failed, the merge is not
    clean, or no verify result is shown.
 B. The work is incomplete or off-scope against the directive's completion criteria: a
    required file or behaviour is not in the diff, or the diff touches unrelated areas.
 C. Process failure: the diff is empty or trivial, nothing was pushed, the run only narrated,
    or the work already existed.
Accept only when verification passed AND the diff plausibly covers the completion criteria.

Answer with EXACTLY these three lines and nothing else:
VERDICT: accept | sendback
SCOPE: kept | crept
EVIDENCE: <one line: which rule A, B or C decided it, and the fact that decided it>

Directive {repo}/{directive}, completion criteria and scope:
{criteria}

Diff stat
{diff_stat}

Verify result
{verify}

Review findings
{review}
"""


def _criteria(text: str) -> str:
    """The directive's `## Scope` and `## Completion criteria` sections
    (headings case-insensitive, `## 7. Completion criteria` numbering
    allowed), capped at CRITERIA_CHARS; the first FALLBACK_CHARS characters
    when neither heading exists."""
    text = str(text or "")
    parts = []
    for m in _HEADING_RE.finditer(text):
        tail = _ANY_H2_RE.search(text, m.end())
        parts.append(text[m.start():tail.start() if tail else len(text)].strip())
    if parts:
        return "\n\n".join(parts)[:CRITERIA_CHARS]
    return text[:FALLBACK_CHARS]


def build(item: dict, signal, *, secrets_file=None) -> str:
    """The review-signal prompt for one item: rubric + criteria + the three
    evidence sections, then redact(). The run log is never part of it."""
    raw = item.get("directive_text") or item.get("directive_head") or ""
    text = _PROMPT.format(
        repo=item.get("repo"), directive=item.get("directive"),
        criteria=_criteria(raw) or "(unreadable)",
        diff_stat=getattr(signal, "diff_stat", "") or "(none found)",
        verify=getattr(signal, "verify", "") or "(none found)",
        review=getattr(signal, "review", "") or "(none found)")
    return redact(text, secrets_file)
