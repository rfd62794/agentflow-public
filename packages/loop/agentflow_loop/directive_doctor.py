"""`agentflow directive doctor`: auto-fix the mechanical directive defects
that keep blocking Devin dispatches.

Four dispatch blockers were each a mechanical text defect found only after an
approval attempt - a path citation the dispatch lint resolves from the repo
root that the author wrote starting at the package directory, a bare
`Exec(git)` need that hands the run the whole binary, a runtime-state path
cited in backticks like a repo path, and a scan-generated directive whose
check command never became a `## Verification` section. The doctor finds each
from the directive's text plus the `git ls-files` list of the repo holding the
file, rewrites what it can prove, and reports the rest for a human - nothing
is guessed.

SRP split like the other directive_* modules: `diagnose`/`apply` are pure
text in / text out - no I/O, no git - so the unit tests need neither; `main`
does all the file and git work. A defect the doctor cannot fix lands in the
same list with `after=None`: "needs a human", listed with the candidates.

A fifth defect is reported but never rewritten: a `| Status |` cell holding
anything but an exact `queue_block.STATUSES` member (the "Review (fix round
1: ...)" wedge of 2026-10-14 - unmovable in both directions while its merge
sat verified). The annotation may be the only record of what the write meant,
so repair stays a human call: normalize the cell, move the note to the log.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Iterable, NamedTuple

# Import order matters: directive_lint's own tail imports finish loading the
# checks modules, so it must be pulled in first - importing
# directive_lint_checks first deadlocks the deliberate registration cycle.
from agentflow_loop import directive_lint  # noqa: F401
from agentflow_loop.directive_lint_checks import (
    _content_lines,
    _SECTION_HEAD_RE,
    _VERIF_WORDS,
)
from agentflow_loop.directive_lint_dispatch_checks import (
    _HEADING_MARK_RE,
    _NEEDS_END_RE,
    _NEEDS_HEADING_RE,
    _dispatch_path_tokens,
)


class Fix(NamedTuple):
    """One repair for a directive line - or one report, when `after` is None.

    `after=None` means "needs a human": the defect is real but the rewrite is
    not provable, so `note` carries what the human needs (the candidates, or
    why no rewrite was made). `after=""` on a `bare-exec-git` fix drops the
    whole line. `insert_before` is the 1-based line a multi-line insertion
    goes ahead of; ordinary fixes leave it None and edit their own line.
    """
    line: int
    kind: str            # bare-citation | bare-exec-git | state-path | queue-status |
                         # verification-missing
    before: str
    after: str | None
    note: str
    insert_before: int | None = None


# The `## Sandbox needs` bullet grammar is sandbox.py's; only the bullet shape
# is needed here (the section's own heading/end patterns are the dispatch
# lint's, imported above).
_BULLET_RE = re.compile(r"^\s*[-*+]\s+(?P<body>.*?)\s*$")
_CODE_SPAN_RE = re.compile(r"`([^`\n]+)`")
_STATUS_ROW_RE = re.compile(r"^\|\s*Status\s*\|")

#: Backticked tokens carrying either placeholder read as repo paths to the
#: dispatch lint. Only a token in this table is rewritten - each maps to prose
#: naming the location (the Small_Fixes_7 hand reword); anything else is
#: reported for a human, never guessed.
_STATE_PATH_PROSE = {
    "<state_dir>/free/usage.jsonl": "the free-usage ledger under the install state dir",
}
_STATE_PLACEHOLDER_RE = re.compile(r"<state_dir>|%LOCALAPPDATA%", re.IGNORECASE)

_GENERATED_SCAN_MARK = "generated from a workspace scan"
_INLINE_VERIFICATION_RE = re.compile(r"^\s*Verification:\s*`([^`\n]+)`")
_VERIFICATION_INSERT_RE = re.compile(r"^##\s+[567]\.")
_SECTION_ONE_RE = re.compile(r"^##\s+1\.")
_ANY_H2_RE = re.compile(r"^##\s+")

# _PATH_TOKEN_RE's own boundaries: a token may not be preceded by [\w./\\-]
# and may not be followed by [\w/\\-] - a replace that respects them can never
# rewrite inside a longer path or word.
_TOKEN_LEFT = frozenset("./\\-_")
_TOKEN_RIGHT = frozenset("/\\-_")


def _edge_char(ch: str, extra: frozenset) -> bool:
    return ch.isalnum() or ch in extra


def _find_token(line: str, token: str, start: int) -> int:
    """`token`'s offset in `line` at/after `start`, on the same boundaries
    _PATH_TOKEN_RE required - never a substring inside a longer path or word.
    -1 when no bounded occurrence exists."""
    i = line.find(token, start)
    while i >= 0:
        end = i + len(token)
        if ((i == 0 or not _edge_char(line[i - 1], _TOKEN_LEFT))
                and (end >= len(line) or not _edge_char(line[end], _TOKEN_RIGHT))):
            return i
        i = line.find(token, i + 1)
    return -1


def _section_flags(text: str) -> list[tuple[int, str, bool, bool]]:
    """(line_no, line, in_needs, in_fence) per prose line - the same
    `## Sandbox needs` section tracking the dispatch lint's token walk uses,
    on top of _content_lines' queue-block and fence exclusion."""
    out: list[tuple[int, str, bool, bool]] = []
    in_needs = False
    for n, line, in_fence in _content_lines(text):
        if not in_fence and _HEADING_MARK_RE.match(line):
            if _NEEDS_HEADING_RE.match(line.strip()):
                in_needs = True
            elif _NEEDS_END_RE.match(line):
                in_needs = False
        out.append((n, line, in_needs, in_fence))
    return out


def _state_spans(text: str) -> dict[int, list[tuple[int, int, str]]]:
    """line -> (start, end, content) of each backticked span holding a
    runtime-state placeholder, on prose lines only (never the needs section,
    where `Read(<state_dir>/...)` is a legitimate grant, never a citation)."""
    spans: dict[int, list[tuple[int, int, str]]] = {}
    for n, line, in_needs, in_fence in _section_flags(text):
        if in_needs or in_fence:
            continue
        for m in _CODE_SPAN_RE.finditer(line):
            if _STATE_PLACEHOLDER_RE.search(m.group(1)):
                spans.setdefault(n, []).append((m.start(1), m.end(1), m.group(1)))
    return spans


def _bare_citation_fixes(text: str, repo_files: set[str],
                         state_spans: dict[int, list]) -> list[Fix]:
    """A cited path that is not in the repo but suffix-matches exactly one
    `git ls-files` entry was written starting at its package directory -
    rewrite it to the repo-root path. Zero matches or two or more is a human
    call, reported with the candidates."""
    out: list[Fix] = []
    for n, token, col, is_abs in _dispatch_path_tokens(text):
        if is_abs or token in repo_files:
            continue
        if any(lo <= col < hi for lo, hi, _c in state_spans.get(n, ())):
            continue                                # the state-path pass owns this span
        # A path the directive itself declares `<!-- new: ... -->` is missing
        # by design - the lint already treats it so, the doctor must too.
        if re.search(r"<!--\s*new:\s*" + re.escape(token) + r"\s*-->", text):
            continue
        matches = sorted(f for f in repo_files if f.endswith("/" + token))
        if len(matches) == 1:
            out.append(Fix(n, "bare-citation", token, matches[0],
                           "rewritten to the repo-root path - the only repo "
                           "file ending with this citation"))
        elif matches:
            out.append(Fix(n, "bare-citation", token, None,
                           "ambiguous - candidates: " + ", ".join(matches)))
        else:
            out.append(Fix(n, "bare-citation", token, None,
                           "no repo file ends with this citation"))
    return out


def _exec_git_fixes(text: str) -> list[Fix]:
    """A `## Sandbox needs` bullet that is exactly `Exec(git)` drops - the
    prefix hands the run the whole binary, and the git verbs a run needs
    (add/commit/status/diff/log) are already on the allow list. A scoped need
    like `Exec(git log)` is left alone."""
    out: list[Fix] = []
    for n, line, in_needs, in_fence in _section_flags(text):
        if not in_needs or in_fence:
            continue
        bullet = _BULLET_RE.match(line)
        if bullet is None:
            continue
        if bullet.group("body").strip("`").strip() == "Exec(git)":
            out.append(Fix(n, "bare-exec-git", line.strip(), "",
                           "dropped - git add/commit/status/diff/log are "
                           "already allowed; a bare Exec(git) grants the whole binary"))
    return out


def _state_path_fixes(state_spans: dict[int, list]) -> list[Fix]:
    """A backticked runtime-state path is reworded to prose naming the
    location when it is in _STATE_PATH_PROSE; anything else is reported."""
    out: list[Fix] = []
    for n in sorted(state_spans):
        for _lo, _hi, content in state_spans[n]:
            # `before` is the raw span content so apply() can find the exact
            # backticked text; the table lookup keys on it stripped.
            prose = _STATE_PATH_PROSE.get(content.strip().replace("\\", "/"))
            if prose is not None:
                out.append(Fix(n, "state-path", content, prose,
                               "a backticked runtime-state path reads as a repo "
                               "path to the dispatch lint - reworded to name "
                               "the location"))
            else:
                out.append(Fix(n, "state-path", content, None,
                               "backticked runtime-state path - reword by hand to "
                               "name the location instead of a path token"))
    return out


def _verification_section_fixes(text: str) -> list[Fix]:
    """Promote a generated directive's inline Verification command into the
    fenced `## Verification` section the lint and dispatch extractor read.
    The rewrite is allowed only when the scan-generated marker, the inline
    command, and a `## 5.`/`## 6.`/`## 7.` insertion point are all present;
    anything less certain is a human report, never a guess."""
    rows = [(n, line) for n, line, in_fence in _content_lines(text) if not in_fence]
    has_section = any(
        (m := _SECTION_HEAD_RE.match(line)) is not None
        and any(word in m.group(1).lower() for word in _VERIF_WORDS)
        for _n, line in rows)
    if has_section:
        return []

    generated_at = None
    in_section_one = False
    for n, line in rows:
        if _SECTION_ONE_RE.match(line):
            in_section_one = True
        elif _ANY_H2_RE.match(line):
            in_section_one = False
        elif in_section_one and _GENERATED_SCAN_MARK in line:
            generated_at = n
            break

    inline = next(((n, line.strip(), m.group(1).strip())
                   for n, line in rows
                   if (m := _INLINE_VERIFICATION_RE.match(line)) is not None), None)
    if inline is None:
        if generated_at is None:
            return []
        return [Fix(generated_at, "verification-missing", _GENERATED_SCAN_MARK, None,
                    "generated directive has no inline Verification command to "
                    "fence - needs a human")]

    line_no, line_text, command = inline
    if not command:
        return [Fix(line_no, "verification-missing", line_text, None,
                    "inline Verification command is empty - needs a human")]
    if generated_at is None:
        return [Fix(line_no, "verification-missing", line_text, None,
                    "inline Verification command is not in the generated-directive "
                    "shape - needs a human")]
    insert_before = next((n for n, line in rows
                          if _VERIFICATION_INSERT_RE.match(line)), None)
    if insert_before is None:
        return [Fix(line_no, "verification-missing", line_text, None,
                    "no ## 5./## 6./## 7. heading to insert the section before - "
                    "needs a human")]
    return [Fix(line_no, "verification-missing", line_text, command,
                "inserted as a fenced ## Verification section before the first "
                "## 5./## 6./## 7. heading",
                insert_before=insert_before)]


def _queue_status_fixes(text: str) -> list[Fix]:
    """A `| Status |` cell that is not exactly a STATUSES member wedges the
    directive: every verb refuses the annotated string as a source state - the
    "Review (fix round 1: ...)" row of 2026-10-14, unmovable in both directions
    while its merge sat verified. Report-only (after=None): the annotation may
    be the only record of what the write meant, so a human normalizes the cell
    and moves the note into the status log.

    parse() itself stays verbatim on purpose - reads never repair data. The
    row's line number is located inside the markers by hand: _content_lines
    excludes the block, and _row_line's bare `| Status |` match would also
    fire on an unrelated prose table (the scanner's read-only regex bug).
    """
    from directive_queue_mcp import queue_block   # lazy, like directive_lint_checks
    state = queue_block.parse(text)
    if state is None or state.status is None or state.status in queue_block.STATUSES:
        return []
    in_block = False
    for n, line in enumerate((text or "").splitlines(), 1):
        if queue_block.is_marker_line(line, queue_block.START):
            in_block = True
        elif queue_block.is_marker_line(line, queue_block.END):
            in_block = False
        elif in_block and _STATUS_ROW_RE.match(line):
            return [Fix(n, "queue-status", state.status, None,
                        f"not one of {queue_block.STATUSES} - the row is wedged "
                        "for every queue verb; write a bare status and move the "
                        "annotation into the status log")]
    return []


def diagnose(text: str, repo_files: Iterable[str]) -> list[Fix]:
    """The fixes (and needs-a-human reports) for a directive's text.

    `repo_files` is the repo-root-relative `git ls-files` list of the checkout
    holding the file - passed in so diagnosis is pure text, no git."""
    files = {str(f).replace("\\", "/") for f in repo_files}
    spans = _state_spans(text)
    fixes = (_bare_citation_fixes(text, files, spans)
             + _exec_git_fixes(text)
             + _state_path_fixes(spans)
             + _verification_section_fixes(text)
             + _queue_status_fixes(text))
    return sorted(fixes, key=lambda f: f.line)


def _verification_insert(command: str, ending: str) -> str:
    return (f"## Verification{ending}{ending}```{ending}{command}{ending}"
            f"```{ending}{ending}")


def apply(text: str, fixes: Iterable[Fix]) -> str:
    """The directive text with every `after`-bearing fix applied.

    A `bare-exec-git` fix drops its whole line, a `state-path` fix replaces
    the backticked span (backticks included) with prose, a `bare-citation`
    fix replaces just the token, and a `verification-missing` fix inserts its
    generated section ahead of `insert_before`. Lines are handled by number
    against the original text, so nothing inside the queue block - which
    diagnose never emits a *rewritable* fix for (the queue-status report is
    `after=None`, a human's row to fix) - can change. Line endings are
    preserved verbatim."""
    fixes = list(fixes)
    lines = (text or "").splitlines(keepends=True)
    drops = {f.line for f in fixes
             if f.after is not None and f.kind == "bare-exec-git"}
    edits: dict[int, list[Fix]] = {}
    inserts: dict[int, list[Fix]] = {}
    for f in fixes:
        if f.after is None or f.kind == "bare-exec-git":
            continue
        if f.kind == "verification-missing":
            if f.insert_before is not None:
                inserts.setdefault(f.insert_before, []).append(f)
            continue
        edits.setdefault(f.line, []).append(f)
    out: list[str] = []
    for n, line in enumerate(lines, 1):
        if n in inserts:
            ending = "\r\n" if line.endswith("\r\n") else "\n"
            for f in inserts[n]:
                out.append(_verification_insert(f.after or "", ending))
        if n in drops:
            continue
        plans: list[tuple[int, int, str]] = []
        seen_target: dict[str, int] = {}
        for f in edits.get(n, ()):
            # The fix applies to the nth occurrence of its target on the
            # line - nth counts the identical fixes diagnosed before it.
            target = f"`{f.before}`" if f.kind == "state-path" else f.before
            nth = seen_target.get(target, 0)
            seen_target[target] = nth + 1
            pos = idx = 0
            for _ in range(nth + 1):
                idx = (line.find(target, pos) if f.kind == "state-path"
                       else _find_token(line, target, pos))
                if idx < 0:
                    break
                pos = idx + 1
            if idx >= 0:
                plans.append((idx, len(target), f.after))
        for idx, length, after in sorted(plans, reverse=True):
            line = line[:idx] + after + line[idx + length:]
        out.append(line)
    return "".join(out)


def _git(repo_path: Path, *args: str) -> tuple[int, str]:
    """The lint's own git seam: (exit code, stdout+stderr)."""
    from agentflow_loop import directive_lint
    return directive_lint._git(repo_path, *args)


def _repo_files(path: Path) -> list[str] | None:
    """`git ls-files` of the checkout holding `path`; None when git cannot say."""
    code, out = _git(path.parent, "rev-parse", "--show-toplevel")
    top = out.strip().splitlines()[0] if out.strip() else ""
    if code != 0 or not top:
        return None
    code, out = _git(Path(top), "ls-files")
    return out.split() if code == 0 else None


def main(settings, args, out=None) -> int:
    """`agentflow directive doctor <file> [--apply]` - dry-run by default:
    prints `line N  kind  before -> after` per fix plus the "needs a human"
    list, exits 1 when diagnose reports anything and 0 on a clean file.
    `--apply` writes the fixed text back to the same file."""
    out = out or sys.stdout
    target = Path(args.file)
    try:
        # newline="" keeps CRLF endings verbatim so --apply preserves them.
        with target.open("r", encoding="utf-8", newline="") as fh:
            text = fh.read()
    except OSError as exc:
        print(f"directive doctor: could not read {target}: {exc}", file=sys.stderr)
        return 2
    repo_files = _repo_files(target)
    if repo_files is None:
        print(f"directive doctor: {target} is not inside a git checkout "
              "(`git rev-parse --show-toplevel` or `git ls-files` failed)",
              file=sys.stderr)
        return 2
    fixes = diagnose(text, repo_files)
    applicable = [f for f in fixes if f.after is not None]
    for f in applicable:
        shown = f.after if f.after else "(dropped)"
        print(f"line {f.line}  {f.kind}  {f.before} -> {shown}", file=out)
    human = [f for f in fixes if f.after is None]
    if human:
        print("needs a human:", file=out)
        for f in human:
            print(f"line {f.line}  {f.kind}  {f.before}  - {f.note}", file=out)
    if applicable and getattr(args, "apply", False):
        with target.open("w", encoding="utf-8", newline="") as fh:
            fh.write(apply(text, fixes))
        print(f"{target.name}: applied {len(applicable)} fix(es)", file=out)
    elif not fixes:
        print(f"{target.name}: nothing to fix", file=out)
    return 1 if fixes else 0
