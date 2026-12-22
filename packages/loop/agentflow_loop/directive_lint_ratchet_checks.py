"""The `ratchet-headroom` lint check: warn at authoring time when a
`## Scope`-cited source file sits close enough to the architecture ratchet's
600-line cap that the run's own edits could push it over.

test_architecture.py's SIZE_LIMIT fails any source file whose
`len(text.splitlines())` reaches 600 unless the file is listed as a `size:`
line in docs/architecture/violations-baseline.txt. Directives kept scoping
files one line under the cap — queue_block.py, sandbox.py and worktree.py all
sat at 599 lines on main (2026-09-30) — and the run only found out when its
own suite went red at the very end. This check re-measures the same rule at
lint time against the directive's base ref — the row's Base branch, else the
default branch — with the checkout as fallback only where _citations falls
back (no resolvable base ref).

Which files: the repo-relative `.py` paths cited under the directive's
`## Scope` heading (from the heading to the next `##` heading, outside fences
and the queue block), de-duplicated. Paths under a `tests_*` directory and
non-`.py` paths are skipped — the ratchet measures source files only. A path
absent at base is a new file; a path already `size:`-listed in
violations-baseline.txt at base is already over the cap and baselined.
Neither warns.

Markers (HTML comments anywhere in the prose, outside fences):

- `<!-- grow: <path> +<N> -->` declares expected growth for one file, once per
  file. Without one the check assumes DEFAULT_GROWTH lines.
- `<!-- baseline-ok: <path> -->` is the author's explicit opt-out for one
  file; the check emits nothing for it and never second-guesses it.

When base lines + growth >= SIZE_LIMIT the finding is a warning — never an
error, an author may know better — and its message names both remedies: put
the new code in a new module and import it, leaving this file's size
unchanged; or the pre-authorized option — the run may append exactly one line
`size: <path>` to docs/architecture/violations-baseline.txt (pre-authorized
for directive runs on 2026-09-30; the only edit to that file a run may make,
and only for a file the directive scopes).

Registered like directive_lint_checks.py: directive_lint imports this module
on its tail, after `check`/`Finding`/`LintContext`/`CHECKS` are defined, so
this module can import them back without a circular-import error and each
`@check` registers itself at import time.
"""

from __future__ import annotations

import re
from pathlib import Path

from agentflow_loop.directive_lint import Finding, LintContext, check
from agentflow_loop.directive_lint_checks import (
    _HEADING_RE,
    _SECTION_END_RE,
    _content_lines,
    _path_tokens,
    _resolved_ref,
)

# The architecture ratchet's own numbers — test_architecture.SIZE_LIMIT and
# the growth assumed for a scoped file with no <!-- grow: --> marker.
SIZE_LIMIT = 600
DEFAULT_GROWTH = 30

_BASELINE = "docs/architecture/violations-baseline.txt"
_GROW_RE = re.compile(r"<!--\s*grow:\s*(\S+)\s*\+(\d+)\s*-->")
_BASELINE_OK_RE = re.compile(r"<!--\s*baseline-ok:\s*(\S+?)\s*-->")


def _scope_section_lines(text: str) -> list[str]:
    """Raw lines from the `## Scope` heading to the next `#`/`##` heading.

    Line numbers come from _content_lines (queue block excluded, fenced
    headings ignored); the slice is taken on the raw text so _path_tokens
    re-reads fence markers correctly."""
    lines = _content_lines(text)
    start = next((i for i, (_n, line, f) in enumerate(lines)
                  if not f and (m := _HEADING_RE.match(line))
                  and "scope" in m.group(1).lower()), None)
    if start is None:
        return []
    start_n = lines[start][0]
    end_n = next((n for n, line, f in lines[start + 1:]
                  if not f and _SECTION_END_RE.match(line)), None)
    raw = (text or "").splitlines()
    return raw[start_n - 1:end_n - 1 if end_n is not None else len(raw)]


def _scoped_py_paths(text: str) -> list[str]:
    """The de-duplicated `.py` path tokens cited under `## Scope`; `tests_*`
    directories and non-`.py` paths are skipped (the ratchet measures source
    files only)."""
    out, seen = [], set()
    for _n, token, _c in _path_tokens("\n".join(_scope_section_lines(text))):
        if not token.endswith(".py"):
            continue
        if any(part.startswith("tests_") for part in token.split("/")):
            continue
        if token not in seen:
            seen.add(token)
            out.append(token)
    return out


def _prose_markers(text: str, pattern: re.Pattern):
    """Marker matches in prose lines only — an example inside a fence declares
    nothing (the marker-in-fence rule)."""
    for _n, line, f in _content_lines(text):
        if not f:
            yield from pattern.finditer(line)


@check
def _ratchet_headroom(text: str, path: Path, ctx: LintContext) -> list[Finding]:
    """Warn when a scoped source file's base line count plus its declared (or
    default) growth reaches the architecture ratchet's cap — the failure mode
    Queue_Done_Path_Interactive_Claude and Priority_Bands_Core hit only at
    suite time, Blocked on scope rather than code."""
    tokens = _scoped_py_paths(text)
    if not tokens:
        return []
    git = ctx.seams.git
    repo_root = ctx.workspace_root / ctx.repo if ctx.repo else ctx.workspace_root
    try:
        base = (ctx.state.base_branch if ctx.state else None) \
            or ctx.seams.gates.default_branch(repo_root)
        base_ref = _resolved_ref(git, repo_root, base)
    except Exception:                                    # noqa: BLE001 - an erroring seam answers nothing
        base_ref = None

    def at_base(token: str) -> str | None:
        """The file's text at the base ref, None when it is not there (a new
        file). The checkout is the fallback when no base ref resolves — the
        same rule _citations' resolve() uses."""
        try:
            if base_ref is not None:
                code, out = git(repo_root, "show", f"{base_ref}:{token}")
                return out if code == 0 else None
            disk = repo_root / token
            return disk.read_text(encoding="utf-8", errors="replace") if disk.is_file() else None
        except Exception:                                # noqa: BLE001 - seam errors mean no finding
            return None

    baseline = at_base(_BASELINE) or ""
    baselined = {line.split(": ", 1)[1] for line in baseline.splitlines()
                 if line.startswith("size: ")}
    growth = {m.group(1).replace("\\", "/"): int(m.group(2))
              for m in _prose_markers(text, _GROW_RE)}
    silent = {m.group(1).replace("\\", "/")
              for m in _prose_markers(text, _BASELINE_OK_RE)}
    where = f"at {base_ref}" if base_ref is not None else "in the checkout"
    findings: list[Finding] = []
    for token in tokens:
        if token in silent or token in baselined:
            continue
        content = at_base(token)
        if content is None:
            continue                                     # new file — nothing to measure
        lines_at_base = len(content.splitlines())
        grow = growth.get(token, DEFAULT_GROWTH)
        if lines_at_base + grow >= SIZE_LIMIT:
            findings.append(Finding(
                path, None, "ratchet-headroom",
                f"{token} is {lines_at_base} lines {where}; +{grow} would reach "
                f"{lines_at_base + grow} (>= {SIZE_LIMIT}, the architecture "
                "ratchet) — remedies: put the new code in a new module and "
                "import it, leaving this file's size unchanged; or append "
                f"exactly one line `size: {token}` to {_BASELINE} "
                "(pre-authorized for directive runs)", "warning"))
    return findings
