"""The optional `## Touches` declaration — the files a directive says it will
touch (Touches_And_Size_Lint_Directive).

Same pure-text discipline as subtasks.py/decompose.py: the heading is
`## Touches` (case-insensitive), the section ends at the next h1/h2 or at a
machine block's `<!-- queue:start -->`-style anchor — the same convention
criteria/sandbox/decompose share. One repo-relative path or glob per line;
blank lines, `#` comments and bullet markers are skipped, backslashes are
normalised to forward slashes, and a fenced block inside the section is
example text, never a declaration. Absent section -> None, so a caller can
tell "no declaration" apart from "declared nothing" — only `parse` returning
not-None replaces the prose inference (overlap_hold.cited_files).
"""

from __future__ import annotations

import re
from fnmatch import fnmatch

_HEADING_RE = re.compile(r"^##\s+touches\s*$", re.IGNORECASE)
_SECTION_END_RE = re.compile(r"^#{1,2}(?:\s|$)")
#: A machine block's opening anchor — `<!-- queue:start -->` etc. The block is
#: metadata, not body text, so the section never runs into its table rows.
_BLOCK_START_RE = re.compile(r"^<!--\s*\w+:start\s*-->")
_BULLET_RE = re.compile(r"^[-*+]\s+")
_FENCE_RE = re.compile(r"^```")


def parse(text: str) -> list[str] | None:
    """The paths/globs declared under `## Touches`, or None when there is none.

    Entries keep declaration order; backslashes are normalised and a wrapping
    pair of backticks is stripped. A line starting with `#` (a `###` heading
    inside the section, an indented comment) and blank lines are skipped.
    """
    lines = (text or "").splitlines()
    start = next((i for i, line in enumerate(lines)
                  if _HEADING_RE.match(line.strip())), None)
    if start is None:
        return None
    out: list[str] = []
    in_fence = False
    for line in lines[start + 1:]:
        stripped = line.strip()
        if _FENCE_RE.match(stripped):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if stripped.startswith("#") and not stripped.startswith("##"):
            continue                    # a `#` comment line, not a heading
        if _SECTION_END_RE.match(line) or _BLOCK_START_RE.match(stripped):
            break
        entry = _BULLET_RE.sub("", stripped).strip("`").strip()
        if not entry or entry.startswith(("#", "<", "|")):
            continue
        out.append(entry.replace("\\", "/"))
    return out


def covers(touches, path: str) -> bool:
    """Does `path` match any declared entry? fnmatch on repo-relative,
    forward-slashed paths — `*`/`**` alike cross directory separators, so
    `packages/queue/**` covers `packages/queue/a/b.py`; a bare file entry
    matches only itself."""
    path = str(path).replace("\\", "/")
    return any(fnmatch(path, str(entry).replace("\\", "/"))
             for entry in touches or ())
