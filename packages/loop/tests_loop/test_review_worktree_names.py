"""parse(): the <Repo>--<rest> review-worktree name table - pure, no I/O."""

import pytest

from agentflow_loop.review_worktree_names import parse

#: name -> (kind, pr): every name in the 2026-10-12 disk audit that drafted the
#: directive, plus one case per declared pattern.
CASES = [
    ("AgentFlow--pr818-review", "review", 818),
    ("AgentFlow--pr818-rereview", "review", 818),
    ("AgentFlow--resolve-pr383", "fix", 383),
    ("AgentFlow--resolve-pr384", "fix", 384),
    ("AgentFlow--opm-review", "review", None),
    ("AgentFlow--hs-merge", "merge", None),
    ("AgentFlow--core-extract-premerge", "merge", None),
    ("AgentFlow--leases-premerge", "merge", None),
    ("AgentFlow--ports-premerge", "merge", None),
    ("AgentFlow--skill-premerge", "merge", None),
    ("AgentFlow--daily-resync", "resync", None),
    ("AgentFlow--gaming-resync", "resync", None),
    ("AgentFlow--refusal-resync", "resync", None),
    ("AgentFlow--resync-433", "resync", 433),
    ("AgentFlow--wip-resync", "resync", None),
    ("AgentFlow--fix-464-legacy", "fix", 464),
    ("RFDGameStudio--pr279-resolve", "fix", 279),
    ("AgentFlow--pr279-fix", "fix", 279),
    ("AgentFlow--pr279-merge", "merge", 279),
    ("AgentFlow--review-pr279", "review", 279),
]


@pytest.mark.parametrize("name,kind,pr", CASES)
def test_review_class_names_parse(name, kind, pr):
    repo, _, slug = name.partition("--")
    assert parse(name) == {"repo": repo, "kind": kind, "pr": pr, "slug": slug}


@pytest.mark.parametrize("name", [
    "AgentFlow--review-worktree-reaper-directive",   # dispatch: done_worktrees'
    "AgentFlow--thing-directive",
    "AgentFlow--pr818",                              # number, no verb/suffix
    "AgentFlow--pr818-reviewer",
    "AgentFlow--pr818-fix-me",                       # pr<N>-<verb> is exact
    "AgentFlow--fix-5",                              # fix-<N>- needs a - tail
    "AgentFlow--preview",                            # -review needs the dash
    "sa-helper-tree",
    "--pr5-review",                                  # empty repo part
    "Repo--",                                        # empty rest
    "Repo--merge",                                   # suffix needs a name part
    "Repo--resync",
])
def test_other_names_do_not_parse(name):
    assert parse(name) is None
