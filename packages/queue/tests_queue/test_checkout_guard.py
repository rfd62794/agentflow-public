"""checkout_guard.claim_checkout_error — the pure decision behind the
non-home-checkout claim refusal (coordinator ruling, mail 688505): a claim
driven from a checkout sitting on a work branch would land the row's
transitions on `origin/<checkout>`, a ref no home-branch-watching peer
reads, while every sibling still sees the row Approved — the double-claim
window the remote vote exists to close. The one exception is a row whose
declared `Base branch` names the checkout branch (the dev-convention case
PR #797 was built for). No repos here — the function is pure.
"""

from directive_queue_mcp import checkout_guard


def test_home_checkout_proceeds():
    assert checkout_guard.claim_checkout_error("main", "main", None) is None


def test_home_checkout_proceeds_even_with_another_declared_base():
    """The checkout IS the queue home; a declared base only stacks the
    worktree the dispatch is cut from, it never relocates the claim."""
    assert checkout_guard.claim_checkout_error("main", "main", "feature/x") is None


def test_declared_base_matching_the_checkout_proceeds():
    """The dev-convention exception: the checkout lives on `dev`, origin/HEAD
    says `main`, and the row declares `dev`."""
    assert checkout_guard.claim_checkout_error("dev", "main", "dev") is None


def test_work_branch_checkout_refuses():
    assert checkout_guard.claim_checkout_error("wip", "main", None) == (
        "live checkout is on 'wip', not the queue home 'main'; switch the "
        "checkout to 'main' or declare 'wip' as this row's Base branch; "
        "refusing to claim")


def test_a_mismatched_declared_base_names_all_three():
    assert checkout_guard.claim_checkout_error("wip", "main", "dev") == (
        "live checkout is on 'wip', not the queue home 'main' or declared "
        "Base branch 'dev'; switch the checkout to 'main' or declare 'wip' "
        "as this row's Base branch; refusing to claim")


def test_matching_is_exact_never_a_prefix():
    """Declaring `dev` does not rescue a `dev-topic` checkout — exact
    string equality, not a prefix or "any declared base" check."""
    assert checkout_guard.claim_checkout_error("dev-topic", "main", "dev") is not None
