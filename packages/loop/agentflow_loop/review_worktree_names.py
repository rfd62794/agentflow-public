"""PURE: `<Repo>--<rest>` worktree folder names that are review-class trees.

`parse` recognises the hand-made review/fix/resync/premerge names interactive
sessions and subagents use (docs/review-worktrees.md) - the trees the queue-row
kinds can never reach because no directive file owns them. Everything else
returns None and the review_worktrees janitor kind ignores it: dispatch
worktrees are done_worktrees' territory.

No I/O anywhere in this module - the kind's proofs live in
janitor_review_worktrees.py.
"""

from __future__ import annotations

import re

#: pr<N>-<verb>; "rereview" before "review" so the alternation cannot shadow it.
_PR_VERB = re.compile(r"^pr(\d+)-(rereview|review|fix|merge|resolve)$")
_RESOLVE_PR = re.compile(r"^resolve-pr(\d+)$")
_REVIEW_PR = re.compile(r"^review-pr(\d+)$")
_FIX_N = re.compile(r"^fix-(\d+)-.+$")
_RESYNC_N = re.compile(r"^resync-(\d+)$")
#: Branch-tied forms - no PR number; "-premerge" contains "-merge" as a suffix
#: lookalike only through the alternation order, so premerge is tried first.
_SUFFIX = re.compile(r"^.+-(premerge|merge|resync|review)$")

_PR_VERB_KIND = {"review": "review", "rereview": "review", "fix": "fix",
                 "resolve": "fix", "merge": "merge"}
_SUFFIX_KIND = {"premerge": "merge", "merge": "merge", "resync": "resync",
                "review": "review"}


def parse(name: str) -> dict | None:
    """``{repo, kind, pr, slug}`` for a review-class worktree name, else None.

    kind is one of review|fix|merge|resync; pr is the int the name carries, or
    None for the branch-tied suffix forms (-premerge, -merge, -resync,
    -review). `slug` is the `<rest>` part after `<Repo>--`.
    """
    repo, _, rest = str(name).partition("--")
    if not repo or not rest:
        return None
    m = _PR_VERB.match(rest)
    if m:
        return {"repo": repo, "kind": _PR_VERB_KIND[m.group(2)],
                "pr": int(m.group(1)), "slug": rest}
    m = _RESOLVE_PR.match(rest)
    if m:
        return {"repo": repo, "kind": "fix", "pr": int(m.group(1)), "slug": rest}
    m = _REVIEW_PR.match(rest)
    if m:
        return {"repo": repo, "kind": "review", "pr": int(m.group(1)), "slug": rest}
    m = _FIX_N.match(rest)
    if m:
        return {"repo": repo, "kind": "fix", "pr": int(m.group(1)), "slug": rest}
    m = _RESYNC_N.match(rest)
    if m:
        return {"repo": repo, "kind": "resync", "pr": int(m.group(1)), "slug": rest}
    m = _SUFFIX.match(rest)
    if m:
        return {"repo": repo, "kind": _SUFFIX_KIND[m.group(1)],
                "pr": None, "slug": rest}
    return None
