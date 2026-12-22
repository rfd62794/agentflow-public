"""Exemptions for the dispatch `path-missing` citation check.

`_dispatch_paths_exist` flags every repo-relative citation absent from the
base tip. Some citations are missing by design — the run creates them, the
dispatcher copies them in from the main checkout, or they were never meant
to resolve against the tree — and this module is the one place that decides
which. Each class is a small private function; `exemption_reason` tries
them in order and returns a short reason string (`"worktree-files"`,
`"new-file"`, `"fragment"`, `"guardrail"`) or `None` for a citation that
really is a dead read dependency.
"""

from __future__ import annotations

import re
from fnmatch import fnmatch

__all__ = ["exemption_reason"]

# Class 2 — the run creates the file. `New` must sit immediately before the
# backticked path ("New `x.py`"), or the citation is a list item under a
# "Files to create" / "New:" lead-in.
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*]|\d+\.)\s")
_LEAD_IN_RE = re.compile(r"files to create|\bnew\s*:", re.IGNORECASE)

# Class 4 — a guardrail mention, not a read dependency. Line-scoped phrases,
# or any citation under a "What NOT to do" heading (scope ends at the next
# heading).
_GUARD_LINE_RE = re.compile(r"do not edit|do not touch|unchanged", re.IGNORECASE)
_HEADING_RE = re.compile(r"^#{1,6}\s")
_GUARD_HEAD_RE = re.compile(r"what\s+not\s+to\s+do", re.IGNORECASE)


def _manifest_entry(token: str, manifest: set[str]) -> bool:
    """Class 1: listed in the target repo's `.agentflow/worktree-files` —
    gitignored, but `copy_worktree_files` copies it into every dispatch
    worktree, so the run sees it even though the base tip does not."""
    return token.replace("\\", "/") in manifest


def _fragment(token: str) -> bool:
    """Class 3: a fragment that cannot resolve against the tree — a path
    starting `...` or `../`, or hashed/truncated build output
    (`assets/index-*`)."""
    return token.startswith(("...", "../")) or fnmatch(token, "assets/index-*")


def _new_file(lines: list[str], line_no: int, token: str) -> bool:
    """Class 2: the directive says the run creates the file — `New` directly
    before the backticked token, or a list item under a "Files to create" /
    "New:" lead-in."""
    line = lines[line_no - 1] if 0 < line_no <= len(lines) else ""
    if re.search(r"\bnew\s*`" + re.escape(token) + r"`", line, re.IGNORECASE):
        return True
    if not _LIST_ITEM_RE.match(line):
        return False
    for prev in range(line_no - 2, -1, -1):
        lead = lines[prev]
        if not lead.strip() or _LIST_ITEM_RE.match(lead):
            continue
        return bool(_LEAD_IN_RE.search(lead))
    return False


def _guardrail(lines: list[str], line_no: int) -> bool:
    """Class 4: the citation forbids touching the path — the line itself says
    "do not edit" / "do not touch" / "unchanged", or it sits under the
    nearest preceding heading being a "What NOT to do" section."""
    line = lines[line_no - 1] if 0 < line_no <= len(lines) else ""
    if _GUARD_LINE_RE.search(line):
        return True
    for prev in range(line_no - 2, -1, -1):
        if _HEADING_RE.match(lines[prev]):
            return bool(_GUARD_HEAD_RE.search(lines[prev]))
    return False


def exemption_reason(text: str, line_no: int, token: str,
                     manifest: set[str]) -> str | None:
    """Why a missing-at-base citation is not a dead read dependency, or None.

    `line_no` is the 1-based line the token was cited on; `manifest` is the
    target repo's worktree-files set (empty when the repo has none).
    """
    lines = text.splitlines()
    if _manifest_entry(token, manifest):
        return "worktree-files"
    if _fragment(token):
        return "fragment"
    if _new_file(lines, line_no, token):
        return "new-file"
    if _guardrail(lines, line_no):
        return "guardrail"
    return None
