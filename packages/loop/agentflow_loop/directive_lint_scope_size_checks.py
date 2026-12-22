"""`scope-file-near-limit`: warn when the work grows a file near the ratchet.

`test_architecture.SIZE_LIMIT` (600) went red several times on 2026-10-11:
verify.py 602, verify_lane.py 617, directive_lint.py 602, daily_report.py
604 - each directive grew a file already near the cap and carried no split
step. This check reads the `## Scope` section's backticked repo-relative
`*.py` paths and warns - never errors - when one already sits at NEAR_LIMIT
lines and the directive neither names `split` in `## Scope`/`## The work`
nor lists the file under `## What NOT to do` as untouched.

Its own module for the size ratchet; registered from
directive_lint_sandbox_checks._register_preflight_checks (function-level
import) so directive_lint.py stays untouched and the edge stays acyclic.
"""

from __future__ import annotations

import re
from pathlib import Path

from agentflow_loop.directive_lint import Finding, LintContext, check
from agentflow_loop.directive_lint_checks import _ABSOLUTE_RE, _content_lines
from agentflow_loop.directive_lint_scope_files import checkout_root

#: 40 under test_architecture.SIZE_LIMIT (600): close enough that a directive
#: growing the file will likely push it over.
NEAR_LIMIT = 560

_SCOPE_HEAD_RE = re.compile(r"^##\s+scope\b", re.IGNORECASE)
_WORK_HEAD_RE = re.compile(r"^##\s+the\s+work\b", re.IGNORECASE)
_NOTDO_HEAD_RE = re.compile(r"^##\s+what\s+not\s+to\s+do\b", re.IGNORECASE)
_SECTION_END_RE = re.compile(r"^#{1,2}(?:\s|$)")
_HEADING_MARK_RE = re.compile(r"^#{1,6}\s")
_CODE_SPAN_RE = re.compile(r"`([^`\n]+)`")
_LINE_REF_RE = re.compile(r":\d+(?:-\d+)?$")
_SPLIT_RE = re.compile(r"\bsplit\b", re.IGNORECASE)


def _section_lines(lines, head_re: re.Pattern) -> list[str]:
    """The lines inside the first section whose heading matches `head_re`;
    the section ends at the next h1/h2. Heading lines are not yielded."""
    out: list[str] = []
    inside = False
    for _n, line, in_fence in lines:
        if not in_fence and _HEADING_MARK_RE.match(line):
            if inside and _SECTION_END_RE.match(line):
                break
            if head_re.match(line.strip()):
                inside = True
                continue
        if inside:
            out.append(line)
    return out


def _scope_py_paths(scope_lines: list[str]) -> list[str]:
    """Backticked repo-relative `*.py` paths named in the Scope lines."""
    out: list[str] = []
    for line in scope_lines:
        for m in _CODE_SPAN_RE.finditer(line):
            token = _LINE_REF_RE.sub("", m.group(1).strip())
            if not token.endswith(".py") or _ABSOLUTE_RE.match(token):
                continue
            out.append(token.replace("\\", "/"))
    return out


@check
def scope_file_near_limit(text: str, path: Path, ctx: LintContext) -> list[Finding]:
    """One warning per Scope-named `*.py` at NEAR_LIMIT lines the directive
    grows anyway: no `split` step in `## Scope`/`## The work` and the file not
    excused under `## What NOT to do`. Missing or unreadable files skip
    silently; an unresolvable checkout skips the check (never an error)."""
    root = checkout_root(path, ctx)
    if root is None:
        return []
    lines = _content_lines(text)
    scope_paths = _scope_py_paths(_section_lines(lines, _SCOPE_HEAD_RE))
    if not scope_paths:
        return []
    work_text = "\n".join(_section_lines(lines, _SCOPE_HEAD_RE)
                          + _section_lines(lines, _WORK_HEAD_RE))
    has_split = _SPLIT_RE.search(work_text) is not None
    notdo_text = "\n".join(_section_lines(lines, _NOTDO_HEAD_RE))
    findings: list[Finding] = []
    for rel in dict.fromkeys(scope_paths):
        try:
            count = len((root / rel).read_text(
                encoding="utf-8", errors="replace").splitlines())
        except OSError:
            continue                            # missing or unreadable: silent
        if count < NEAR_LIMIT or has_split:
            continue
        if re.search(r"(?<![\w./\\-])" + re.escape(rel) + r"(?![\w/\\-])",
                     notdo_text):
            continue                            # named as untouched
        findings.append(Finding(
            path, None, "scope-file-near-limit",
            f"scope-file-near-limit: {rel} is {count} lines (limit 600); "
            "this work will grow it - add a split step or put new behaviour "
            "in a NEW module", "warning"))
    return findings
