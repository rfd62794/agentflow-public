"""Dead_Run_Cause_Classifier_Directive: the SIGTERM / exit-143 cause.

The dead-run classifier learns the one cause it still lacked: a terminated
process (SIGTERM, exit code 143 or -15 - a host shutdown, janitor or operator
kill). Signature.facts is AND-only, so like silent_exit the cause occupies two
table entries - sigterm_killed_log (the tail says it) and sigterm_killed_exit
(the .exit.json says it) - sharing one bounded requeue policy that adds no new
action kind. Deaths no signature claims now read "cause: other".
"""

import json

from agentflow_loop import beat, death_classifier as dc, death_facts
from agentflow_loop import death_signals_sigterm as sigterm
from tests_loop import test_beat


def test_exit_143_and_minus_15_set_the_sigterm_fact_and_none_does_not():
    assert death_facts.from_exit({"exit_code": 143}, "anything\n")["exit_code_sigterm"]
    assert death_facts.from_exit({"exit_code": -15}, "anything\n")["exit_code_sigterm"]
    assert not death_facts.from_exit(None, "anything\n")["exit_code_sigterm"]
    assert not death_facts.from_exit({"exit_code": 0}, "anything\n")["exit_code_sigterm"]


def test_a_log_saying_exit_code_143_classifies_as_sigterm():
    tail = "the wrapper reported: exit code: 143\n"
    facts = death_facts.from_exit({"exit_code": 143}, tail)
    assert dc.classify(tail, facts).name == "sigterm_killed_log"


def test_a_143_exit_record_with_an_innocuous_log_classifies_as_sigterm():
    tail = "ran a while then stopped\n"
    facts = death_facts.from_exit({"exit_code": 143}, tail)
    assert dc.classify(tail, facts).name == "sigterm_killed_exit"


def test_a_refusal_tail_still_wins_over_sigterm():
    """The tail mentions 143 but ends in a rejection: first hit wins, and the
    refusal entries precede the SIGTERM pair."""
    tail = ("setup died: exit code: 143\n"
            "rejected a tool call that requires confirmation\n")
    facts = death_facts.from_exit({"exit_code": 143}, tail)
    assert dc.classify(tail, facts).name == "refused_confirmation"


def test_a_dirty_worktree_still_salvages_before_sigterm():
    """uncommitted_at_death precedes the SIGTERM pair: the run's work is
    salvaged rather than requeued away."""
    tail = "ran a while then stopped\n"
    facts = death_facts.from_exit({"exit_code": 143}, tail)
    facts["uncommitted"] = True
    assert dc.classify(tail, facts).name == "uncommitted_at_death"


def test_sigterm_policy_requeues_once_and_adds_no_new_action_kind():
    log_sig = next(s for s in dc.SIGNATURES if s.name == "sigterm_killed_log")
    exit_sig = next(s for s in dc.SIGNATURES if s.name == "sigterm_killed_exit")
    for sig in (log_sig, exit_sig):
        policy = dc.action_for(sig)
        assert policy.action == "requeue" and policy.max_requeues == 1
    assert dc.action_for(log_sig) is dc.action_for(exit_sig) is sigterm.POLICY
    assert {p.action for p in dc.POLICIES.values()} <= {
        "salvage_wip", "requeue", "reroute_install", "block_human"}


def test_unmatched_tail_is_labelled_cause_other(tmp_path, monkeypatch):
    """End to end through beat._dead_runs: a mid-word log with a non-zero exit
    record is no signature's death - the Judgment is cause: other."""
    st_, sm = test_beat._dead_setup(tmp_path, monkeypatch,
                                    log_text="the run just stopped mid-word\n")
    (tmp_path / "dispatch.log.exit.json").write_text(
        json.dumps({"pid": 4242, "exit_code": 1}), encoding="utf-8")
    from directive_queue_mcp import service
    for name in ("set_status", "approve", "nudge"):
        monkeypatch.setattr(service, name, lambda *a, **k: {})
    out = beat.beat(st_, test_beat.NOW, seams=sm)
    (j,) = out["needs_judgment"]
    assert j.kind == "dead_run_unclassified"
    assert j.reason.startswith("cause: other")
