"""Repo Onboarder phase 1: the briefing reference checker.

A briefing is markdown where every claim line - ``- ``, ``* `` or ``N. `` -
must end with exactly one evidence tag, or begin with ``Unknown``:

- ``[found: <path>]`` / ``[found: <path>:<line>]`` / ``[found: <hash>]`` -
  resolved against the repo through the GitReader seam (tree, blobs, log).
- ``[inferred: <non-empty basis>]`` - the reasoning, checked only for a
  non-blank basis.

Headings, blank lines and lines inside a fenced code block are not claims.
One problem of any kind rejects the draft; there is no severity tier. The
module does no I/O besides the seam and calls no model.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from agentflow_agents.onboarder_facts import FactsReport
from agentflow_agents.onboarder_git import GitReader, skip_reason

PROBLEM_KINDS = (
    "untagged", "unresolved_path", "unresolved_line", "unresolved_hash",
    "skipped_path", "empty_inferred", "malformed_tag",
)

_CLAIM = re.compile(r"^\s*(?:[-*]|\d+\.)\s")
_FENCE = re.compile(r"^\s*(```|~~~)")
_END_TAG = re.compile(r"(\[\s*(?:found|inferred)[^\]]*\])\s*$", re.I)
_TAGISH = re.compile(r"\[\s*(?:found|inferred)", re.I)
_UNKNOWN = re.compile(r"^Unknown\b")
_FOUND = re.compile(r"^\[found:\s*(.*?)\s*\]$")
_INFERRED = re.compile(r"^\[inferred:\s*(.*?)\s*\]$")
_HEX = re.compile(r"^[0-9a-fA-F]+$")
_PATH_LINE = re.compile(r"^(.*?):([0-9]+)$")
MIN_HASH_PREFIX = 7
MAX_HASH_LEN = 40


@dataclass(frozen=True)
class Problem:
    line_no: int
    kind: str
    text: str


@dataclass(frozen=True)
class CheckResult:
    problems: list[Problem]

    @property
    def ok(self) -> bool:
        return not self.problems


def check(briefing_text: str, facts: FactsReport | None, git: GitReader,
          ref: str) -> CheckResult:
    """Resolve every claim tag in the briefing; collect problems, never guess.

    ``facts`` contributes its skip list: a found ref that points at a
    skip-list path is a ``skipped_path`` problem - the briefing may not cite
    what the scanner did not read - and is rejected before any blob read.
    """
    tree = set(git.ls_tree(ref))
    hashes = [c.hash for c in git.log(ref)]
    skipped = {p for p in tree if skip_reason(p)}
    if facts is not None:
        skipped |= {s.path for s in facts.skipped}

    def bad_path(path: str, line: int | None) -> str | None:
        if skip_reason(path) or path in skipped:
            return "skipped_path"
        if path not in tree:
            return "unresolved_path"
        if line is None:
            return None
        try:
            count = len(git.show(ref, path).splitlines())
        except Exception:
            return "unresolved_line"
        return "unresolved_line" if line < 1 or line > count else None

    def resolve(ref_text: str) -> str | None:
        if _HEX.fullmatch(ref_text):
            ok = (MIN_HASH_PREFIX <= len(ref_text) <= MAX_HASH_LEN
                  and any(h.startswith(ref_text) for h in hashes))
            return None if ok else "unresolved_hash"
        m = _PATH_LINE.match(ref_text)
        if m:
            return bad_path(m.group(1).strip(), int(m.group(2)))
        return bad_path(ref_text.strip(), None)

    problems: list[Problem] = []
    in_fence = False
    for n, raw in enumerate(briefing_text.splitlines(), 1):
        if _FENCE.match(raw):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        claim = _CLAIM.match(raw)
        if not claim:
            continue
        body = raw[claim.end():].strip()
        if _UNKNOWN.match(body) and not _TAGISH.search(body):
            continue
        end = _END_TAG.search(body)
        if end is None:
            kind = "malformed_tag" if _TAGISH.search(body) else "untagged"
            problems.append(Problem(n, kind, body))
            continue
        if _TAGISH.search(body[:end.start(1)]):
            problems.append(Problem(n, "malformed_tag", body))
            continue
        tag = end.group(1)
        fm = _FOUND.fullmatch(tag)
        im = _INFERRED.fullmatch(tag)
        if fm:
            ref_text = fm.group(1)
            if not ref_text:
                problems.append(Problem(n, "malformed_tag", body))
            else:
                kind = resolve(ref_text)
                if kind:
                    problems.append(Problem(n, kind, body))
        elif im:
            if not im.group(1):
                problems.append(Problem(n, "empty_inferred", body))
        else:
            problems.append(Problem(n, "malformed_tag", body))
    return CheckResult(problems=problems)


def format_result(result: CheckResult) -> str:
    """One problem per line, ``line N: kind: text``, for a redraft prompt."""
    return "\n".join(
        f"line {p.line_no}: {p.kind}: {p.text}" for p in result.problems
    )
