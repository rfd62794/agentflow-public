"""The prose-dependency lint check (Depends_On_Enforcement_Directive).

`prose-dep-no-row` is an error while a directive's queue Status is Draft,
Queued or Approved and its prose names an ordering dependency (HOLD
until/after, depends on, Lands FIRST/SECOND) the queue block's `Depends on`
row does not carry — the hole that let Remote_Spawn_Verb approve and dispatch
on 2026-10-18 while Remote_Verbs sat in Review. A directive already in Review
or Done is not retroactively failed. approve() already refuses a lint error
unless lint_override gives a reason, which the existing approval note logs —
that is the override path; nothing new is invented.

Split from directive_lint_checks.py the way the sibling checks modules were:
imported at directive_lint's tail so `@check` registers onto the shared
CHECKS list.
"""

from __future__ import annotations

from pathlib import Path

from agentflow_loop.directive_lint import Finding, LintContext, check

#: The statuses whose row can still be fixed before it costs a dispatch.
_LIVE_STATUSES = frozenset({"Draft", "Queued", "Approved"})


@check
def _prose_dep_no_row(text: str, path: Path, ctx: LintContext) -> list[Finding]:
    """A dependency named only in prose, with no `Depends on` row, is an
    error while the directive can still be fixed cheaply — Draft, Queued or
    Approved. The message names each uncovered dependency and its current
    queue status."""
    if ctx.state is None or ctx.state.status not in _LIVE_STATUSES:
        return []
    from directive_queue_mcp import prose_deps
    uncovered = prose_deps.uncovered(text, ctx.state)
    if not uncovered:
        return []
    named = "; ".join(
        f"{dep} (status: {prose_deps.status_of(dep, ctx.repo, ctx.workspace_root)})"
        for dep in uncovered)
    return [Finding(path, None, "prose-dep-no-row",
                    f"dependency named only in prose: {named} - add a Depends "
                    "on row, or approve with a lint override")]
