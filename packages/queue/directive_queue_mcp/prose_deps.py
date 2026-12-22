"""Dependencies a directive names only in prose — the `Depends on` gate's blind spot.

Ordering used to live in sentences — "HOLD until X merges", "depends on
`X.md`", "Lands SECOND: ..." — that only a human read, so the row gate in
gates.unmet never saw them: Remote_Spawn_Verb approved and dispatched on
2026-10-18 while Remote_Verbs sat in Review. This module is the one detector
every surface reads: the dispatch refusal in service._dispatch, the scanner's
holds_without_depends flag (the doctor's informational row) and the
prose-dep-no-row lint check.

prose_deps and uncovered are pure text; status_of is the one filesystem read
(a dep's queue Status).
"""

from __future__ import annotations

import re
from pathlib import Path

from directive_queue_mcp import queue_block as qb

# A dependency token as prose carries it: `Foo.md`, `rebuild/Foo.md` or
# `OtherRepo:Foo.md` — the Depends on row's own shapes — backticks optional.
_NAME = r"[A-Za-z0-9_][A-Za-z0-9_.:/-]*\.md"
_NAME_RE = re.compile(_NAME)
# `, and`-joined continuations belong to the same clause: "depends on `A.md`
# and `B.md`" names both.
_CONT = r"(?:\s*(?:,|;|&|\+|\band\b)\s*`?" + _NAME + r"`?)*"
_TRIGGERS = (
    # "HOLD until `X.md` merges" / "HOLD after `X.md`" — the original wording
    # scanner.holds_without_depends already flagged, plus the "after" twin.
    re.compile(r"\bhold\s+(?:until|after)\b[\s:*,]*`?" + _NAME + r"`?" + _CONT,
               re.IGNORECASE),
    # "depends on `X.md`", "Depends on: `X.md`", "**Depends on:** `X.md`" —
    # a bare "Depends on: none" names nothing (none is not a filename).
    re.compile(r"\bdepends\s+on\b[\s:*,]*`?" + _NAME + r"`?" + _CONT,
               re.IGNORECASE),
    # "Lands SECOND ... `X.md`" / "Lands FIRST of two: `X.md`" — the ordering
    # claim names the file it lands relative to, anywhere to end of line.
    re.compile(r"\blands\s+(?:first|second)\b[^\n]*?`?" + _NAME + r"`?" + _CONT,
               re.IGNORECASE),
)
_FENCE_RE = re.compile(r"^\s*```")


def _prose_lines(text: str) -> list[str]:
    """The directive's own prose lines: the machine-managed queue block and
    fenced code removed (a fenced example or a `Depends on` row is not a
    prose claim). Marker lines must BE the marker — is_marker_line, not a
    substring — so quoting `<!-- queue:start -->` mid-line changes nothing."""
    in_queue = in_fence = False
    out: list[str] = []
    for line in (text or "").splitlines():
        if qb.is_marker_line(line, qb.START):
            in_queue = True
            continue
        if qb.is_marker_line(line, qb.END):
            in_queue = False
            continue
        if in_queue:
            continue
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if not in_fence:
            out.append(line)
    return out


def prose_deps(text: str) -> list[str]:
    """The directive filenames prose names as ordering constraints, in
    first-mention order with duplicates removed.

    Detects `HOLD until|after <Name>`, `depends on <Name>` (the `Depends on:`
    header form included — it is prose the row gate cannot read) and `Lands
    FIRST|SECOND ... <Name>`; `, and`-joined names on the same clause each
    count."""
    out: list[str] = []
    for line in _prose_lines(text):
        hits = sorted(
            (match.start() + m.start(), m.group(0))
            for pat in _TRIGGERS
            for match in pat.finditer(line)
            for m in _NAME_RE.finditer(match.group(0)))
        for _pos, name in hits:
            if name not in out:
                out.append(name)
    return out


def uncovered(text: str, state) -> list[str]:
    """prose_deps the queue block's `Depends on` row does not carry.

    `state` is the parsed queue block (queue_state.QueueState) or None; a
    directive with no block has no row, so every prose-named dep is
    uncovered."""
    row = getattr(state, "depends_on", None) or []
    return [name for name in prose_deps(text) if name not in row]


def uncovered_in(path, state) -> list[str]:
    """`uncovered` for a directive file; an unreadable file has no prose deps
    (the dispatch gate must not crash where the other gates tolerate it)."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return uncovered(text, state)


def status_of(dep: str, repo: str, workspace) -> str:
    """The named directive's queue Status — "not found" when no such file,
    "not queued" when the file has no queue block or no Status row.

    `dep` is a docs/directives/ name in `repo` ("Foo.md", "rebuild/Foo.md")
    or `OtherRepo:file.md` — the Depends on row's own shapes."""
    dep_repo, sep, dep_file = dep.partition(":")
    if not sep:
        dep_repo, dep_file = repo, dep_repo
    path = Path(workspace) / dep_repo / "docs" / "directives" / dep_file
    try:
        state = qb.parse(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return "not found"
    return (state.status or "not queued") if state else "not queued"


def hold(info, state, root: Path) -> dict | None:
    """service._dispatch's refusal for prose-only dependencies, or None."""
    if not (prose := uncovered_in(info.path, state)):
        return None
    held = [f"{d} named only in prose (status: {status_of(d, info.repo, root)})" for d in prose]
    return {"error": f"held: {'; '.join(held)} - add a Depends on row, or pass force=<reason>",
            "status": state.status, "held": held}
