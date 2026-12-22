"""Pose the missing PR for every Review directive whose branch is pushed.

Measured failure 2026-09-28 ~22:40 EDT: eleven directives sat in Review with
branches pushed to origin while `agentflow merge-ready` printed nothing,
because the sweep verifies open PRs and nothing in the system created them.
Review -> PR was a manual step in a lane designed to be mechanical. This pass
walks the queue - docs/directives/*.md parsed by the queue block - and for each
Review row whose directive/ branch is on origin but has no open PR, runs
`gh pr create`. It is also step 0 of merge_ready.sweep, reusing the open-PR
list the sweep already fetched, so one `merge-ready --apply` ensures, verifies
and merges.

Held rather than posed (unusual enough to want eyes): a Review row with no
Branch or a non-directive/ Branch, a branch not on origin, and a branch whose
remote head equals its base's (it carries nothing new). Dry run unless
apply=True; a failed `gh pr create` is recorded and the pass moves on - one
bad row never stops it.
"""

from __future__ import annotations

import json
from pathlib import Path

from agentflow_loop import merge_ready
from agentflow_loop.merge_ready import Outcome
from directive_queue_mcp import queue_block as dq_queue_block


def _repo_base(repo_root, seams) -> str:
    """The repo's default branch, asked of seams.default_branch(repo_root) -
    the queue store's default_branch in production (review_pr's seams wire it),
    injected by tests. merge_ready.default_seams' older zero-argument
    default_branch still answers; no seam at all means main."""
    db = getattr(seams, "default_branch", None)
    if db is None:
        return "main"
    try:
        return db(repo_root) or "main"
    except TypeError:
        return db() or "main"


def ensure(repo_root, *, slug: str, open_branches, apply: bool, seams,
           base: str | None = None) -> list[Outcome]:
    """One Outcome per Review directive row that needs looking at, in filename
    order: "posed"/"would pose" for a pushed directive/ branch with no open PR,
    "pose held" when the row is not safe to auto-pose, "pose error" when gh
    fails. A row whose branch already has an open PR is skipped silently - the
    verify loop sees the PR itself. Branch comes from the queue block's own
    | Branch | field, which can carry -r2-style suffixes. The PR's base is the
    forced `base` when given, else the row's own | Base branch |, else the
    repo's default branch resolved once per call through the seams."""
    outcomes: list[Outcome] = []
    repo_base = None
    directives = Path(repo_root) / "docs" / "directives"
    for path in sorted(directives.rglob("*.md")):
        try:
            state = dq_queue_block.parse(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        if state is None or state.status != "Review":
            continue
        # The row's name beneath docs/directives/ - 'rebuild/Foo' - so two
        # same-named rows never collapse to one stem in the outcome list.
        stem = path.relative_to(directives).with_suffix("").as_posix()
        branch = state.branch or ""
        if not branch:
            outcomes.append(Outcome(0, stem, "pose held", "queue row has no Branch"))
            continue
        if not branch.startswith("directive/"):
            outcomes.append(Outcome(0, stem, "pose held",
                                    f"branch {branch!r} is not directive/*"))
            continue
        if branch in open_branches:
            continue
        head = seams.remote_head(branch)
        if head is None:
            outcomes.append(Outcome(0, stem, "pose held", "branch not on origin"))
            continue
        if base is not None:
            row_base = base
        else:
            if repo_base is None:
                repo_base = _repo_base(repo_root, seams)
            row_base = state.base_branch or repo_base
        if head == seams.remote_head(row_base):
            outcomes.append(Outcome(0, stem, "pose held", f"no commits vs {row_base}"))
            continue
        if not apply:
            outcomes.append(Outcome(0, stem, "would pose", branch))
            continue
        body = (f"Directive: docs/directives/{stem}.md (queue: Review). "
                "Verification via the verify lane; opened by the pulse review-pr step.")
        out = seams.gh("pr", "create", "--repo", slug, "--head", branch,
                       "--base", row_base, "--title", stem, "--body", body)
        if out:
            outcomes.append(Outcome(0, stem, "posed", branch))
        else:
            outcomes.append(Outcome(0, stem, "pose error", "gh pr create failed"))
    return outcomes


def render(outcomes: list[Outcome], apply: bool) -> str:
    lines = [f"prs-ensure ({'apply' if apply else 'dry run'})"]
    for o in outcomes:
        lines.append(f"  {o.action}: {o.title[:60]}" + (f" - {o.detail}" if o.detail else ""))
    return "\n".join(lines)


def main(args) -> int:
    repo_root = Path(args.repo)
    seams = merge_ready.default_seams(repo_root)
    slug = args.slug or merge_ready.slug_of(repo_root)
    if not slug:
        print(render([Outcome(0, "", "pose error",
                              "no github origin to pose PRs on")], args.apply))
        return 1
    listed = seams.gh("pr", "list", "--repo", slug, "--state", "open", "--json",
                      "number,title,headRefName,headRefOid,baseRefName,isDraft", "--limit",
                      str(merge_ready.PR_LIST_LIMIT))
    if listed is None:
        print(render([Outcome(0, "", "pose error",
                              "gh pr list failed (is gh installed and logged in?)")], args.apply))
        return 1
    open_branches = {p.get("headRefName", "") for p in json.loads(listed or "[]")}
    outcomes = ensure(repo_root, slug=slug, open_branches=open_branches,
                      apply=args.apply, seams=seams)
    print(render(outcomes, args.apply))
    return 1 if any(o.action == "pose error" for o in outcomes) else 0
