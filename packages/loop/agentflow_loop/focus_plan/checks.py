"""focus --plan phase 2, part 3: the in-process gate before anything is written.

Three checks per generated directive, each one a listed reason rather than a
silent drop:

- `directive_lint.lint` - the single-file API - on the text (0 errors
  required; warnings are listed on the kept set, never fatal);
- overlap: a target filename already on disk refuses the overwrite, and
  `_in_progress_overlap` itself flags a generated file citing paths an
  In-progress directive also cites;
- Sandbox-needs completeness: every fenced command under `## Verification`
  must be covered by an `Exec(...)` grant under `## Sandbox needs` - the same
  slice preflight would re-check at dispatch.

A failing directive leaves the in-memory set, is never written, and is listed
under `rejected:` with its finding codes.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from agentflow_loop import directive_lint
from agentflow_loop.directive_lint import LintContext
from agentflow_loop.directive_lint_checks import _in_progress_overlap
from directive_queue_mcp import preflight, queue_block, sandbox


def sandbox_gaps(text: str) -> list[str]:
    """Verification-section commands with no covering `Exec(...)` grant."""
    body = queue_block.block_pattern(queue_block.START, queue_block.END).sub("", text)
    commands = [c.strip() for c in preflight._verification_lines(body) if c.strip()]
    grants = [r[5:-1].strip().lower() for r in sandbox.parse_needs(text).rules
              if r.startswith("Exec(") and r.endswith(")")]
    return [c for c in commands
            if not any(c.lower().startswith(g) for g in grants)]


def lint_text(text: str, *, repo: str, workspace_root, lint_fn=None) -> directive_lint.LintResult:
    """The single-file API on in-memory text, via a scratch file."""
    lint_fn = lint_fn or directive_lint.lint
    fd, tmp = tempfile.mkstemp(prefix="focus-plan-", suffix=".md")
    os.close(fd)
    Path(tmp).write_text(text, encoding="utf-8")
    try:
        return lint_fn(Path(tmp), workspace_root=workspace_root, repo=repo)
    finally:
        try:
            Path(tmp).unlink()
        except OSError:
            pass


def overlap_findings(text: str, filename: str, *, repo: str, workspace_root, seams):
    """`_in_progress_overlap` itself: shared cited paths with In-progress work."""
    ctx = LintContext(workspace_root=Path(workspace_root), repo=repo,
                      state=queue_block.parse(text), seams=seams)
    path = Path(workspace_root) / repo / "docs" / "directives" / filename
    try:
        return _in_progress_overlap(text, path, ctx)
    except Exception:                                                # noqa: BLE001
        return []


def _default_seams():
    """The lint seams; tests inject a SimpleNamespace with fakes."""
    return directive_lint.default_seams()


def gate(candidates, repo_root, *, repo: str, workspace_root, seams=None,
         lint_fn=None) -> tuple[list, list]:
    """(kept, rejected): rejected is [(candidate, [reason strings])]."""
    seams = seams or _default_seams()
    kept, rejected = [], []
    ddir = Path(repo_root) / "docs" / "directives"
    for cand in candidates:
        reasons = []
        if (ddir / cand.filename).is_file():
            reasons.append(f"exists: {cand.filename} - refusing to overwrite")
        result = lint_text(cand.text, repo=repo, workspace_root=workspace_root,
                           lint_fn=lint_fn)
        reasons += [f"{f.code}: {f.message}" for f in result.errors]
        cand.warnings = [f"{f.code}: {f.message}" for f in result.findings
                         if f.level != "error"]
        reasons += [f"sandbox-needs: no Exec grant for `{cmd}`"
                    for cmd in sandbox_gaps(cand.text)]
        reasons += [f"overlap: {f.message}"
                    for f in overlap_findings(cand.text, cand.filename, repo=repo,
                                              workspace_root=workspace_root, seams=seams)]
        if reasons:
            rejected.append((cand, reasons))
        else:
            kept.append(cand)
    return kept, rejected
