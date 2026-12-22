"""The `-rN` revision lint check — a `Branch` row ending in `-r<N>` is a branch
someone re-cut from main after the original went stale, and nothing else
checked that the revision carries the original's real commits. The shape that
motivated it (Decision_Telemetry, 2026-09-30): an `-r2` cut from main held only
queue bookkeeping while the actual work sat on the un-suffixed branch.

`branch-revision-empty` is an error when `base..branch` has no commit touching
a non-queue path AND the un-suffixed sibling holds non-queue commits the
revision lacks — the message names the sibling and the shas to carry over. A
revision with no real diff and a sibling that has none either is only a
warning: a freshly cut -r2 is legitimately empty before its run. A branch that
does not resolve, has no `-r<N>` suffix, or carries real work is skipped
silently, the same posture `_branch_staleness` takes.

Split from directive_lint_checks.py the way that module was split from
directive_lint.py: imported at directive_lint's tail so `@check` registers onto
the shared CHECKS list.
"""

from __future__ import annotations

import re
from pathlib import Path

from agentflow_loop.directive_lint import Finding, LintContext, check
from agentflow_loop.directive_lint_checks import _ref_sha, _resolved_ref, _row_line

#: Queue bookkeeping lives here; a commit changing only these paths is not work.
QUEUE_DIR = "docs/directives/"
_RN_RE = re.compile(r"-r(\d+)$")


def _touches_non_queue(git, repo_root: Path, sha: str) -> bool:
    """True when commit `sha` changes any path outside docs/directives/ — the
    same diff-tree shape worktree.merged's own-work test uses."""
    code, out = git(repo_root, "diff-tree", "--no-commit-id", "--name-only", "-r", sha)
    return code == 0 and any(p.strip() and not p.startswith(QUEUE_DIR)
                             for p in out.splitlines())


@check
def _branch_revision_empty(text: str, path: Path, ctx: LintContext) -> list[Finding]:
    """`Branch` ends in `-r<N>` and resolves: an error when the revision has no
    non-queue commits of its own while the un-suffixed sibling still holds real
    commits the revision lacks (carry over: <shas>); a warning when the sibling
    has no real commits either — a fresh -rN is legitimately empty."""
    state = ctx.state
    if state is None or not state.branch:
        return []
    m = _RN_RE.search(state.branch)
    if not m:
        return []
    git = ctx.seams.git
    repo_root = ctx.workspace_root / ctx.repo if ctx.repo else ctx.workspace_root
    branch = _resolved_ref(git, repo_root, state.branch)
    if branch is None:
        return []                            # not yet cut — nothing to measure
    base = state.base_branch or ctx.seams.gates.default_branch(repo_root)
    base_ref = _resolved_ref(git, repo_root, base) or base
    code, out = git(repo_root, "rev-list", f"{base_ref}..{branch}")
    if code != 0:
        return []                            # cannot prove emptiness — stay silent
    if any(_touches_non_queue(git, repo_root, sha) for sha in out.split()):
        return []                            # the revision carries real work
    sibling = state.branch[:m.start()]
    sib_ref = _resolved_ref(git, repo_root, sibling)
    missing: list[str] = []
    if sib_ref is not None:
        code, out = git(repo_root, "rev-list", sib_ref, f"^{branch}", f"^{base_ref}")
        if code == 0:
            missing = [s for s in out.split()
                       if _touches_non_queue(git, repo_root, s)]
    if missing:
        return [Finding(path, _row_line(text, "Branch"), "branch-revision-empty",
                        f"{state.branch} has no non-queue commits of its own and "
                        f"{sibling} still holds work it lacks — carry over: "
                        + ", ".join(missing))]
    return [Finding(path, _row_line(text, "Branch"), "branch-revision-empty",
                    f"{state.branch} has no non-queue diff yet — expected for a "
                    "fresh revision before its run", "warning")]
