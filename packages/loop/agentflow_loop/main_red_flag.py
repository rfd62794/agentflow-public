"""The `fixes-main-red:` marker (Main_Red_Fast_Lane directive, item 2).

A directive opts its PR into the main-red verify path with one line in its
body: `fixes-main-red: <failing test node or "all">`. The flag narrows
nothing - it only changes what verify compares against (main_red_verify);
the target text is informational for the fixer and the report. A malformed
marker (an empty target, two flag lines, a bare `fixes-main-red` with no
colon) is never a flag: the PR verifies exactly like an unflagged one.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

MARK = "fixes-main-red"

_LINE_RE = re.compile(r"^\s*fixes-main-red\s*:\s*(\S.*)?$")
_BARE_RE = re.compile(r"^\s*fixes-main-red(?:\s.*)?$")


@dataclass(frozen=True)
class Flag:
    """The parsed marker: `present` any flag-shaped line was seen,
    `malformed` it could not be read as exactly one `key: value` line, and
    `target` the test node or "all" when well-formed."""
    present: bool = False
    malformed: bool = False
    target: str = ""


def flag(text: str) -> Flag:
    """The fixes-main-red marker parsed from a directive body."""
    hits, bare = [], False
    for line in str(text).splitlines():
        match = _LINE_RE.match(line)
        if match:
            hits.append((match.group(1) or "").strip())
        elif _BARE_RE.match(line):
            bare = True
    if len(hits) == 1 and hits[0]:
        return Flag(present=True, target=hits[0])
    if hits or bare:
        return Flag(present=True, malformed=True)
    return Flag()


def flagged(text: str) -> bool:
    """True only for a single well-formed marker line."""
    f = flag(text)
    return f.present and not f.malformed
