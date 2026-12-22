"""The `sandbox-needs-preflight` check for the directive linter.

service._dispatch's preflight (preflight.needs) is the last line of defence
against a run dying on a refusal knowable from the directive's own text - but
it only fires at dispatch time, after approval. On 2026-10-10
Janitor_Reaps_Done_Worktrees was approved clean at 15:04 and then blocked at
preflight twice in an hour: the missing `Read(<drive>:/Github/.worktrees/**)`
grant was knowable at approve time, and approve() - which lints with
dispatch=True - had no check that asked the question.

This check asks it: same function, same input (the directive text and its
repo), same Devin/free-lane scope as _dispatch's own call site. Every need it
names is one error-level finding, so approve() refuses the row until the grant
is declared or the path rewritten. Its own module for the same size-ratchet
reason the other check modules exist; the whole evaluation is guarded so a
preflight bug degrades to one warning, never a lint failure.
"""

from __future__ import annotations

import re
from pathlib import Path

from agentflow_loop.directive_lint import Finding, LintContext, check

_NEEDS_HEADING_RE = re.compile(r"^##\s+sandbox\s+needs\s*$", re.IGNORECASE)


def _needs_heading_line(text: str) -> int | None:
    """The 1-based line of the `## Sandbox needs` heading; None when absent."""
    for n, line in enumerate(text.splitlines(), 1):
        if _NEEDS_HEADING_RE.match(line.strip()):
            return n
    return None


@check
def sandbox_needs_preflight(text: str, path: Path, ctx: LintContext) -> list[Finding]:
    """One error per need service._dispatch's preflight would block the row on.

    Dispatch-mode only (approve() and `lint --dispatch`), and only for the
    assignees _dispatch runs preflight for - the same gate
    _dispatch_command_refused applies."""
    if not ctx.dispatch:
        return []
    if ctx.state is None or ctx.state.assigned_to is None:
        return []
    from directive_queue_mcp import runner

    if ctx.state.assigned_to not in runner.DEVIN_AGENTS + runner.FREE_AGENTS:
        return []
    try:
        from directive_queue_mcp import preflight
        needs = preflight.needs(text, repo=ctx.repo)
    except Exception as exc:                                        # noqa: BLE001
        return [Finding(path, None, "sandbox-needs-preflight",
                        f"sandbox-needs-preflight: could not evaluate: {exc}",
                        "warning")]
    line = _needs_heading_line(text)
    return [Finding(path, line, "sandbox-needs-preflight",
                    f"preflight would block: {need}")
            for need in needs]


def _register_preflight_checks() -> None:
    """Register the 2026-10-11 preflight check modules on the shared registry.

    Function-level imports, never module-level: the new modules import
    `check`/`Finding` back from directive_lint (and `_needs_heading_line` from
    this module), while directive_lint imports THIS module on its tail - a
    top-level edge back would close an import cycle. Registering here keeps
    `directive_lint.py` untouched and its size unchanged."""
    from agentflow_loop import directive_lint_grant_gap_checks, directive_lint_broad_need_checks, directive_lint_scope_size_checks  # noqa: F401


_register_preflight_checks()
