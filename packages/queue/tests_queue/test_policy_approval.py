"""The one non-human approval edge, and everything it must NOT reach.

`Queued -> Approved` decides what work actually gets done, so it was human-only from
the start. The backlog generator needs it in order to keep the queue fed while Robert
is away, and these tests exist to prove that what was added is one narrow edge rather
than a general loosening.

Most of this file is negative: the valuable assertions are the ones showing the policy
actor still cannot do the other three human-only transitions, and that a dispatched
agent cannot write itself the row that would authorise it.
"""

from __future__ import annotations

import pytest

from directive_queue_mcp import queue_block as qb

NOW = "2026-09-20 11:00"
POLICY = qb.POLICY_ACTOR


def block(status: str, *, policy: str | None = None, branch: str | None = None) -> str:
    return "# D\n\n" + qb.render(
        qb.QueueState(status, "devin", branch, None, (), policy)
    ) + "\n"


# --------------------------------------------------------------- the edge that opened


def test_policy_actor_approves_a_directive_that_cites_a_policy():
    out = qb.apply(block("Queued", policy="untested-module"), "Approved", POLICY, NOW)
    assert qb.parse(out).status == "Approved"


def test_the_policy_row_names_the_authorising_category_in_the_file():
    """The audit trail matters as much as the permission: a reader must be able to see
    which line of backlog_policy.yaml allowed this without consulting another system."""
    out = qb.apply(block("Queued", policy="untested-module"), "Approved", POLICY, NOW)
    assert "| Policy | untested-module |" in out
    assert f"{POLICY} · Queued → Approved" in out


# ------------------------------------------------------- the edge stays closed without
#                                                          the directive's own evidence


def test_policy_actor_cannot_approve_a_directive_with_no_policy_row():
    """A directive Robert wrote by hand has no Policy row, so the generator's actor
    cannot approve it. The permission belongs to the directive, not to the actor."""
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.apply(block("Queued"), "Approved", POLICY, NOW)


@pytest.mark.parametrize("bogus", ["", "-", "Not A Kind", "kind with spaces", "x", "a" * 60])
def test_a_policy_value_that_is_not_a_category_name_authorises_nothing(bogus):
    assert not qb._policy_approval("Queued", "Approved", POLICY, bogus)


def test_another_actor_cannot_ride_a_policy_row():
    """The row is necessary, not sufficient. Devin working inside a policy-generated
    directive still cannot approve anything."""
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.apply(block("Queued", policy="untested-module"), "Approved", "devin", NOW)


# ------------------------------------------------- the other human-only edges hold for
#                                                    the policy actor, with or without a row


@pytest.mark.parametrize("policy", [None, "untested-module"])
def test_policy_actor_cannot_mark_done(policy):
    """The gate that actually protects main. Auto-dispatched work still ends at Review
    and waits for Robert, which is what makes a bad run cost a branch and nothing more."""
    text = block("Review", policy=policy, branch="directive/x")
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.apply(text, "Done", POLICY, NOW)


@pytest.mark.parametrize("policy", [None, "untested-module"])
def test_policy_actor_cannot_requeue_blocked_work(policy):
    """Blocked -> Queued is how a human decides a failure is worth retrying. If the
    generator could make it, a directive that fails forever would retry forever."""
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.apply(block("Blocked", policy=policy), "Queued", POLICY, NOW)


@pytest.mark.parametrize("policy", [None, "untested-module"])
def test_policy_actor_cannot_supersede(policy):
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.apply(block("Review", policy=policy, branch="directive/x"), "Superseded", POLICY, NOW)


def test_policy_actor_cannot_perform_the_legacy_close():
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.apply("# D\n", "Done", POLICY, NOW, note="evidence")


# ------------------------------------------------------ an agent cannot forge the row


def test_apply_offers_no_way_to_set_policy():
    """The signature is the security boundary. A dispatched agent edits its own queue
    block by design, so if `apply` took a policy argument, an agent could write itself
    the row and then approve its own next directive."""
    import inspect

    assert "policy" not in inspect.signature(qb.apply).parameters


def test_a_transition_cannot_introduce_a_policy_row():
    """Devin moving its own directive forward must not be able to add the row, whatever
    it puts in the fields it CAN set."""
    out = qb.apply(block("Approved"), "In progress", "dispatcher", NOW)
    assert qb.parse(out).policy is None
    assert "| Policy |" not in out


def test_policy_survives_the_transitions_it_should():
    """It has to persist, or a directive would lose its provenance the moment it was
    dispatched and no one could later tell which policy line produced the work."""
    text = qb.apply(block("Queued", policy="orphan"), "Approved", POLICY, NOW)
    text = qb.apply(text, "In progress", "dispatcher", NOW)
    text = qb.apply(text, "Review", "devin", NOW, branch="directive/x")
    assert qb.parse(text).policy == "orphan"


def test_a_policy_directive_still_ends_at_review_for_robert():
    """The whole design in one assertion: the generator can start the work and cannot
    finish it."""
    text = qb.apply(block("Queued", policy="orphan"), "Approved", POLICY, NOW)
    text = qb.apply(text, "In progress", "dispatcher", NOW)
    text = qb.apply(text, "Review", "devin", NOW, branch="directive/x")
    with pytest.raises(qb.TransitionError):
        qb.apply(text, "Done", POLICY, NOW)
    assert qb.parse(qb.apply(text, "Done", "robert-claude", NOW)).status == "Done"


# ------------------------------------------------ the subtask stamp (sub-tasks S8)


def test_the_tick_approves_a_subtask_stamped_child():
    """S8's whole point: a declared child waits on the policy file, not on Robert."""
    out = qb.apply(block("Queued", policy="subtask:tests"), "Approved", "agentflow-tick", NOW)
    assert qb.parse(out).status == "Approved"


def test_the_tick_approves_a_bare_subtask_stamp():
    """`kind: -` lines stamp `subtask`; whether the tick CALLS on it is the
    policy file's kind list, not this edge's business."""
    out = qb.apply(block("Queued", policy="subtask"), "Approved", "agentflow-tick", NOW)
    assert qb.parse(out).status == "Approved"


def test_the_tick_cannot_ride_a_generator_policy_row():
    """`roadmap-step` and the backlog kinds stay backlog-policy's: the tick's
    grant is the subtask stamp and nothing else."""
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.apply(block("Queued", policy="untested-module"), "Approved", "agentflow-tick", NOW)


def test_the_tick_cannot_use_a_subtask_stamp_on_the_done_edge():
    """Same protection as the generator: the tick can start declared work and
    can never close it."""
    text = block("Review", policy="subtask:tests", branch="directive/x")
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.apply(text, "Done", "agentflow-tick", NOW)


def test_the_policy_actor_can_still_approve_a_subtask_row():
    """`subtask:<kind>` is a well-formed policy value — the generator's actor
    may carry it too (the install's kind check lives in the policy file)."""
    out = qb.apply(block("Queued", policy="subtask:fix"), "Approved", POLICY, NOW)
    assert qb.parse(out).status == "Approved"


@pytest.mark.parametrize("bogus", ["subtask:", "subtask:UPPER", "subtask: tests", "subtask:x"])
def test_a_malformed_subtask_stamp_authorises_nothing(bogus):
    assert not qb._policy_approval("Queued", "Approved", "agentflow-tick", bogus)
