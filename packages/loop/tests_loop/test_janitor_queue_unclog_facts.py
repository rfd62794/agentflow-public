"""janitor_queue_unclog_facts: the pure classifier inputs - no files, no seams."""

from datetime import datetime

from agentflow_loop import janitor_queue_unclog_facts as facts

LOG_BLOCKED = ("2026-10-15 11:00 · dispatcher · Approved → In progress — dispatched devin on tower-b",
               "2026-10-15 12:00 · devin · In progress → Blocked — setup failed before spawn: x")


def test_block_reason_reads_the_newest_blocked_note():
    assert facts.block_reason(LOG_BLOCKED) == "setup failed before spawn: x"
    assert facts.block_reason(()) == ""
    assert facts.block_reason(("2026-10-15 12:00 · devin · Queued → Approved",)) == ""


def test_last_actor_parses_the_actor_field_and_strips_the_delegated_tag():
    assert facts.last_actor(LOG_BLOCKED) == "devin"
    assert facts.last_actor(("2026-10-15 12:00 · devin-tower-overseer (delegated) "
                             "· Queued → Approved — under delegate.band-normal",)) \
        == "devin-tower-overseer"
    assert facts.last_actor(()) == ""


def test_peer_owned_names_a_peer_suffix_actor_or_install():
    log = ("2026-10-15 12:00 · devin-laptop-overseer (delegated) · In progress "
           "→ Blocked — died",)
    assert facts.peer_owned(log, peer_suffixes=("laptop", "cleanroom"),
                            peer_installs=("personal-laptop", "cleanroom")) \
        == "devin-laptop-overseer"
    own = ("2026-10-15 12:00 · devin-tower-overseer (delegated) · In progress "
           "→ Blocked — died",)
    assert facts.peer_owned(own, peer_suffixes=("laptop", "cleanroom"),
                            peer_installs=("personal-laptop", "cleanroom")) is None
    note = ("2026-10-15 12:00 · dispatcher · Approved → In progress — "
            "dispatched devin on personal-laptop in C:/x",)
    assert facts.peer_owned(note, peer_suffixes=("laptop", "cleanroom"),
                            peer_installs=("personal-laptop", "cleanroom")) \
        == "personal-laptop"


def test_refusal_terminal_anchors_on_the_last_act():
    assert facts.refusal_terminal("work happened\nrejected a tool call that requires confirmation\n")
    assert facts.refusal_terminal("rejected a tool call\nrejected a tool call\n")
    assert not facts.refusal_terminal("rejected a tool call\nran pytest after it\n")
    assert not facts.refusal_terminal("nothing refused here\n")


def test_refusal_signature_prefers_the_postmortem_call():
    tail = ("rejected a tool call that requires confirmation\n"
            "postmortem: rejected a tool call was: Exec(gcloud auth list)\n")
    assert facts.refusal_signature(tail) == "refused: Exec(gcloud auth list)"
    assert facts.refusal_signature("rejected a tool call\n") == "refused: rejected a tool call"
    assert facts.refusal_signature("no refusal\n") == ""


def test_self_blocked_report_detects_the_committed_heading():
    assert facts.self_blocked_report("...\n## Blocked\ndeploy needs an operator\n")
    assert not facts.self_blocked_report("## Review\nall green\n")


def test_provision_failed_matches_setup_notes_and_setup_log_lines():
    assert facts.provision_failed("setup failed before spawn: uv sync --frozen exited 1", "")
    assert facts.provision_failed("", "setup command 'uv sync --frozen' exited 1")
    assert facts.provision_failed("worktree failed: branch exists", "")
    assert not facts.provision_failed("the agent exited mid-suite", "all tests passed")


def test_dep_wording_and_artifacts():
    assert facts.dep_wording("blocked on mailbox_manager.py not landed")
    assert not facts.dep_wording("run died on a refused call")
    # bare 'needs'/'requires' is human phrasing, never dep evidence
    assert not facts.dep_wording("Needs Robert to update agentflow.toml")
    assert not facts.dep_wording("requires a config change first")
    # a depends_on entry only counts when the reason itself names the dep
    arts = facts.dep_artifacts("blocked on mailbox_manager.py; Dep not landed",
                             ["Other.md", "OtherRepo:Dep.md"])
    assert ("OtherRepo", "docs/directives/Dep.md") in arts
    assert (None, "docs/directives/Other.md") not in arts     # unnamed dep
    assert (None, "mailbox_manager.py") in arts


def test_blocked_actor_and_machine_written_gate():
    log = ("2026-10-15 10:00 · dispatcher · Approved → In progress — x",
           "2026-10-15 12:00 · dispatcher · In progress → Blocked — dep gone")
    assert facts.blocked_actor(log) == "dispatcher"
    assert facts.dep_block_machine_written(log)
    # a human or agent triage write flips the gate off
    human = log + ("2026-10-15 13:00 · robert · Queued → Blocked — hold",)
    assert facts.blocked_actor(human) == "robert"
    assert not facts.dep_block_machine_written(human)
    agent = log[:-1] + ("2026-10-15 13:00 · devin · Queued → Blocked — "
                      "blocked on mailbox_manager.py not landed",)
    assert not facts.dep_block_machine_written(agent)
    assert facts.block_stamp(log) == datetime(2026, 10, 15, 12, 0)


def test_transient_cause_covers_the_three_signals():
    assert "exit 0" in facts.transient_cause({"exit_code": 0}, 300, "x" * 300, 4096)
    assert "refusal" in facts.transient_cause(None, 90000, "rejected a tool call\n", 4096)
    assert "quota" in facts.transient_cause({"exit_code": 1}, 90000, "daily quota exhausted\n", 4096)
    assert facts.transient_cause({"exit_code": 1}, 90000, "assertion failed\n", 4096) is None


def test_requeued_after_compares_minute_stamps():
    log = ("2026-10-15 10:00 · devin · In progress → Blocked — died",
           "2026-10-15 11:30 · devin-overseer · Blocked → Queued — requeue")
    assert facts.requeued_after(log, datetime(2026, 10, 15, 11, 0))
    assert not facts.requeued_after(log, datetime(2026, 10, 15, 12, 0))
    assert not facts.requeued_after((), datetime(2026, 10, 15, 11, 0))
