"""
Refuse a claim the live checkout would land on a ref no peer reads.

Status writes commit on the live checkout's HEAD (store.commit_status) and
publish with `push <remote> HEAD` (store.push_status), so a dispatch driven
from a checkout sitting on a work branch lands the row's transitions on
`origin/<that branch>` — a ref no home-branch-watching peer ever reads —
while every sibling install still sees the row Approved and free on the
queue's home branch. That is the same double-claim window the remote vote
exists to close, reopened by the checkout's own HEAD (coordinator ruling,
mail 688505).

The one exception is a row whose declared `Base branch` names the checkout
branch — the dev-convention case (a repo whose checkout lives on `dev`
while `origin/HEAD` says `main`, its rows declaring `dev`; PR #797,
Remote_Check_Base_Branch_Directive).

No git I/O lives here: the caller supplies the three branch names, so the
decision stays pure and the claim path's call site stays one line — the
same small-guard-module pattern worktree_guard.py sets.
"""

from __future__ import annotations


def claim_checkout_error(
    checkout_branch: str, default_branch: str, declared_base: str | None
) -> str | None:
    """The refusal message for a claim from a non-home checkout, or None.

    Proceeds iff the live checkout IS the queue's home branch, or it matches
    the row's declared `Base branch` — exact string equality in both cases,
    never a prefix or "any declared base" check. `store.queue_branch` already
    falls back to `default_branch` on a detached HEAD, so a detached checkout
    answers the home branch and passes with no special-casing here.

    The refusal names the actual branches and the remedy — switch the live
    checkout back to the queue home, or declare the checkout branch as this
    row's `Base branch` — on one line, in the shape _dispatch's other
    refusal dicts carry.
    """
    if checkout_branch == default_branch or checkout_branch == declared_base:
        return None
    declared = f" or declared Base branch {declared_base!r}" if declared_base else ""
    return (f"live checkout is on {checkout_branch!r}, not the queue home "
            f"{default_branch!r}{declared}; switch the checkout to "
            f"{default_branch!r} or declare {checkout_branch!r} as this "
            "row's Base branch; refusing to claim")
