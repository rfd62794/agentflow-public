"""Core_Merge_Closes_Row WP1: the reserved `agentflow-core` actor.

It may write Review -> Done and Review -> Superseded, each only with a
merge-gate note, and nothing else; it is in no human, delegate, dispatch or
policy set. Pure queue_block tests - no queue or loop package behind them.
"""

import pytest

from agentflow_core.domain import queue_block as qb

H = "a" * 40
M = "b" * 40
NOTE = f"merge-gate: pr=#7 head={H} merge={M} evidence=/s/merge_log.jsonl@2026-12-03T10:00:00-05:00; path=merge; closed by agentflow-core"
SUPERSEDE = f"superseded_by: commit:{M} (verified: {M} on origin/main) - note: {NOTE}"


def _never():
    raise AssertionError("the core actor must not read the delegate set")


def check(current, new, note, actor=qb.CORE_ACTOR, **kw):
    qb.check_transition(current, new, actor, note=note, delegates=_never, **kw)


def test_core_actor_review_to_done_needs_merge_gate_note():
    check("Review", "Done", NOTE)
    # the service prefixes its own boilerplate; the fragment rides after ` - note: `
    check("Review", "Done", f"done: branch tip is a main commit - note: {NOTE}")
    for bad in (None, "", "done: merged", "merge-gate: pr=#7", NOTE.replace(H, "a" * 39),
                NOTE.replace(f"merge={M}", "merge=zz"), NOTE.replace("evidence=/s/merge_log.jsonl@2026-12-03T10:00:00-05:00;", "evidence= ;")):
        with pytest.raises(qb.TransitionError):
            check("Review", "Done", bad)


def test_core_actor_review_to_superseded_needs_commit_evidence_and_gate_fragment():
    check("Review", "Superseded", SUPERSEDE)
    for bad in (NOTE,                                                    # no superseded_by lead
                f"superseded_by: directive:Other.md - note: {NOTE}",     # not commit evidence
                f"superseded_by: commit:{M}",                            # no gate fragment
                "superseded_by: commit:zzzz - note: " + NOTE):
        with pytest.raises(qb.TransitionError):
            check("Review", "Superseded", bad)


EDGES = [(cur, new) for cur, news in qb._ALLOWED.items() for new in sorted(news)
         if (cur, new) not in {("Review", "Done"), ("Review", "Superseded")}]


@pytest.mark.parametrize("current,new", EDGES)
def test_core_actor_refused_on_every_other_edge(current, new):
    # even with a perfectly shaped note: the actor, not the note, is the limit
    for note in (NOTE, SUPERSEDE):
        with pytest.raises(qb.TransitionError):
            check(current, new, note, branch="b")


def test_core_actor_refused_on_a_same_status_move_and_unlisted_edges():
    with pytest.raises(qb.TransitionError):
        check("Review", "Review", NOTE, branch="b")
    with pytest.raises(qb.TransitionError):
        check("Done", "Done", NOTE)


def test_core_actor_is_not_human_delegate_or_dispatch():
    assert qb.CORE_ACTOR == "agentflow-core"
    for group in (qb.HUMAN_ACTORS, qb.DELEGATE_ACTORS, qb.DISPATCH_ACTORS,
                  qb.INTERACTIVE_CLAIM_DEVIN, qb.SELF_CLAIMING, {qb.POLICY_ACTOR}):
        assert qb.CORE_ACTOR not in group
    assert not qb.CORE_ACTOR.startswith("robert-claude")


def test_the_merge_gate_note_does_not_carry_other_actors_past_the_human_only_edge():
    # the note is shape evidence for the core actor alone
    with pytest.raises(qb.TransitionError):
        check("Review", "Done", NOTE, actor="devin")
    with pytest.raises(qb.TransitionError):
        check("Review", "Done", NOTE, actor="agentflow-tick")


def test_apply_writes_the_core_close_with_its_actor_and_note():
    text = qb.apply("# D\n", "Queued", "robert-claude", "2026-12-03 10:00", delegates=_never)
    text = qb.apply(text, "Review", "robert-claude", "2026-12-03 10:01", branch="b", delegates=_never)
    done = qb.apply(text, "Done", qb.CORE_ACTOR, "2026-12-03 10:02", note=NOTE, delegates=_never)
    assert qb.parse(done).status == "Done"
    assert f"agentflow-core · Review → Done — {NOTE}" in qb.parse(done).log[-1]
