import re

import pytest

from directive_queue_mcp import criteria
from directive_queue_mcp import queue_block as qb

BODY = "# Demo Directive\n\n## Scope\n\nDo the thing.\n"
NOW = "2026-09-19 14:02"


def test_parse_returns_none_without_block():
    assert qb.parse(BODY) is None


def test_apply_appends_block_and_keeps_body():
    out = qb.apply(BODY, "Queued", "robert-claude", NOW, assigned_to="claude")
    assert out.startswith(BODY.rstrip("\n"))
    state = qb.parse(out)
    assert state.status == "Queued"
    assert state.assigned_to == "claude"
    assert state.log == (f"{NOW} · robert-claude · none → Queued",)


def test_render_parse_round_trip():
    state = qb.QueueState("Review", "devin", "directive/demo", "main", ("a", "b"))
    assert qb.parse(qb.render(state)) == state


def test_apply_replaces_existing_block_only():
    first = qb.apply(BODY + "\n## Tail\n", "Queued", "robert-claude", NOW)
    prefix = first.split(qb.START)[0]
    second = qb.apply(first, "Approved", "robert-claude", NOW, assigned_to="claude")
    assert second.split(qb.START)[0] == prefix
    assert second.count(qb.START) == 1
    assert qb.parse(second).status == "Approved"
    assert len(qb.parse(second).log) == 2


def test_block_in_middle_of_file_is_replaced_in_place():
    block = qb.render(qb.QueueState("Queued"))
    text = "# T\n\n" + block + "\n\n## After\nkeep me\n"
    out = qb.apply(text, "Approved", "robert-claude", NOW)
    assert out.endswith("\n\n## After\nkeep me\n")


# --- 2026-09-27: the prose-marker bug (Stale_Directive_Audit_Directive.md) -----------
#
# An unanchored `re.escape(START) + r"(.*?)" + re.escape(END)` matched the FIRST
# occurrence of the start marker's text anywhere in the file - including one quoted
# in the directive's own prose (e.g. inside backticks, describing the marker rather
# than being it). The match then ran from that prose mention to the real end marker,
# and every rewrite replaced everything in between: the directive's real body,
# silently deleted.

_PROSE = (
    "# Stale Directive Audit\n\n"
    "## Scope\n\n"
    "Some directives carry a stray `<!-- queue:start -->` marker quoted in their own\n"
    "prose (for example, when describing this very bug). This paragraph and the two\n"
    "below it must survive a status rewrite byte-for-byte.\n\n"
    "## Findings\n\n"
    "- Finding one.\n"
    "- Finding two.\n\n"
    "## Next steps\n\n"
    "Fix the anchor.\n"
)


def test_a_marker_quoted_in_prose_is_not_mistaken_for_the_real_block():
    """(a) parse finds the REAL block (not the prose mention), and a status rewrite
    preserves every prose line byte-for-byte."""
    block = qb.render(qb.QueueState("Queued", "claude"))
    text = _PROSE + "\n" + block + "\n"

    state = qb.parse(text)
    assert state.status == "Queued" and state.assigned_to == "claude"

    out = qb.apply(text, "Approved", "robert-claude", NOW, assigned_to="devin")
    assert out.startswith(_PROSE)                  # every prose line, untouched
    assert qb.parse(out).status == "Approved"
    assert qb.parse(out).assigned_to == "devin"
    # _PROSE itself quotes the start marker once (that's the bug being tested); the
    # real block is still exactly one block, i.e. exactly one END marker.
    assert out.count(qb.END) == 1


def test_an_existing_well_formed_file_is_unaffected_by_the_anchor():
    """(b) a well-formed fixture (markers already alone on their own line, the only
    shape a real directive has) rewrites byte-for-byte the same as before the anchor —
    the anchored pattern's captured span is identical to the old unanchored one here."""
    text = BODY + "\n" + qb.render(qb.QueueState("Queued", "claude")) + "\n"
    expected_block = qb.render(
        qb.QueueState("Approved", "devin", log=(f"{NOW} · robert-claude · Queued → Approved",))
    )
    out = qb.apply(text, "Approved", "robert-claude", NOW, assigned_to="devin")
    assert out == BODY.rstrip("\n") + "\n\n" + expected_block + "\n"


def test_guard_span_refuses_a_match_with_more_than_one_heading():
    """(c) the safety net: a pathological match anchoring alone doesn't rule out — the
    marker text sitting truly alone on its own line inside a fenced code example (not
    mid-line, so block_pattern's anchor still matches it as a "start") — spans real
    document structure on its way to the true end marker, and is refused rather than
    written. A corrupt match must never delete content."""
    text = (
        "# Directive\n\n"
        "## Repro\n\n"
        "```\n<!-- queue:start -->\n```\n\n"
        "## Findings\n\nSomething important lives here.\n\n"
        + qb.render(qb.QueueState("Queued")) + "\n"
    )
    with pytest.raises(qb.TransitionError, match="heading lines"):
        qb.apply(text, "Approved", "robert-claude", NOW)
    with pytest.raises(qb.TransitionError, match="heading lines"):
        qb.splice(text, qb.QueueState("Queued"))


def test_guard_span_refuses_a_match_over_the_line_limit():
    """(c) the other half of the safety net: a match that spans an implausible number
    of lines is refused even when it happens to carry only the block's own heading."""
    filler = "prose line, not a heading.\n" * (qb.MAX_BLOCK_LINES + 10)
    text = "<!-- queue:start -->\n" + filler + qb.render(qb.QueueState("Queued")) + "\n"
    with pytest.raises(qb.TransitionError, match="spans"):
        qb.apply(text, "Approved", "robert-claude", NOW)


def test_guard_span_names_the_source_when_given():
    text = (
        "# D\n\n```\n<!-- queue:start -->\n```\n\n## H\n\nx\n\n"
        + qb.render(qb.QueueState("Queued")) + "\n"
    )
    with pytest.raises(qb.TransitionError, match=r"in some/Directive\.md"):
        qb.apply(text, "Approved", "robert-claude", NOW, source="some/Directive.md")


@pytest.mark.parametrize(
    "current,new",
    [(None, "Queued"), ("Draft", "Queued"), ("In progress", "Review")],
)
def test_agent_allowed_transitions(current, new):
    qb.check_transition(current, new, "devin", branch="directive/x")


@pytest.mark.parametrize("actor", ["dispatcher", "robert-claude"])
def test_approved_to_in_progress_allowed_for_dispatcher_and_human(actor):
    qb.check_transition("Approved", "In progress", actor)


def test_approved_to_in_progress_rejects_agent():
    with pytest.raises(qb.TransitionError, match="dispatches the work"):
        qb.check_transition("Approved", "In progress", "devin")


def test_claude_cloud_starts_only_its_own_approved_row():
    assert "claude-cloud" in qb.ASSIGNEES and "claude-cloud" in qb.SELF_CLAIMING
    qb.check_transition("Approved", "In progress", "claude-cloud", assigned_to="claude-cloud")
    for row_owner in ("devin", "claude", None):               # someone else's row, or unassigned
        with pytest.raises(qb.TransitionError, match="dispatches the work"):
            qb.check_transition("Approved", "In progress", "claude-cloud", assigned_to=row_owner)
    with pytest.raises(qb.TransitionError, match="dispatches the work"):
        qb.check_transition("Approved", "In progress", "devin", assigned_to="claude-cloud")


def test_claude_cloud_cannot_approve_its_own_row():
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Queued", "Approved", "claude-cloud", assigned_to="claude-cloud")


# --- the interactive claim (Interactive_Claim_Edge_Directive) -----------------
#
# An install Claude building a Queued/Approved row by hand records In progress
# itself. The stamp needs all three: the robert-claude-* actor, a branch, and a
# note starting "interactive claim: ". Everything else is refused.

def test_the_interactive_claim_stamp_lets_an_install_claude_claim():
    for current in ("Queued", "Approved"):
        qb.check_transition(current, "In progress", "robert-claude-cloud",
                            branch="directive/r-x",
                            note="interactive claim: building by hand; no dispatch")


def test_the_stamp_covers_every_install_scoped_actor_form():
    # "robert-claude-*" is the actor-class test, not membership in HUMAN_ACTORS:
    # robert-claude-cloud is no human actor (INSTALL_SUFFIXES has no cloud row)
    # and still claims; the scoped human forms claim the same way.
    for actor in ("robert-claude-cloud", "robert-claude-tower", "robert-claude-laptop"):
        qb.check_transition("Queued", "In progress", actor,
                            branch="directive/r-x",
                            note="interactive claim: on it; no dispatch")


@pytest.mark.parametrize("actor", ["devin", "devin-overseer", "claude-cloud",
                                   "claude-dispatched", "agentflow-tick", "dispatcher",
                                   "robert-claude", "tobor-chat"])
def test_queued_to_in_progress_is_refused_without_the_stamp(actor):
    # Every non-stamp actor is refused on the Queued edge with the naming
    # refusal - the dispatcher's own edge stays Approved -> In progress only,
    # and a delegate name can never carry the stamp even when vouched.
    for delegated in (False, True):
        with pytest.raises(qb.TransitionError, match="interactive claim by an install Claude"):
            qb.check_transition("Queued", "In progress", actor,
                                branch="directive/r-x",
                                note="interactive claim: borrowed; no dispatch",
                                delegated=delegated)


def test_the_stamp_needs_the_marked_note_and_a_branch():
    actor = "robert-claude-cloud"
    for current in ("Queued", "Approved"):
        with pytest.raises(qb.TransitionError):      # no marker on the note
            qb.check_transition(current, "In progress", actor,
                                branch="directive/r-x", note="working on it")
        with pytest.raises(qb.TransitionError):      # no branch at all
            qb.check_transition(current, "In progress", actor,
                                note="interactive claim: working on it; no dispatch")


def test_the_interactive_claim_never_opens_draft_to_in_progress():
    # The edge was deliberately not added: a Draft was never promoted.
    with pytest.raises(qb.TransitionError, match="cannot move"):
        qb.check_transition("Draft", "In progress", "robert-claude-cloud",
                            branch="directive/r-x",
                            note="interactive claim: early; no dispatch")


def test_the_claim_write_marks_the_log_entry():
    text = BODY + qb.render(qb.QueueState("Queued", "devin"))
    out = qb.apply(text, "In progress", "robert-claude-cloud", NOW,
                   branch="directive/r-x",
                   note="interactive claim: building by hand; no dispatch")
    state = qb.parse(out)
    assert state.status == "In progress" and state.branch == "directive/r-x"
    assert "interactive claim:" in state.log[-1]
    assert qb.interactive_claimed(state.log)


def test_interactive_claimed_only_reads_the_newest_in_progress_entry():
    claim_log = ("2026-10-01 09:00 · robert-claude · Queued → Approved",
                 "2026-10-01 09:30 · robert-claude-cloud · Approved → In progress — "
                 "interactive claim: on it; no dispatch")
    assert qb.interactive_claimed(claim_log)
    assert not qb.interactive_claimed(())
    assert not qb.interactive_claimed(claim_log[:1])
    # A later dispatch writes its own -> In progress entry; the marker stops
    # being the newest and the row is a dispatch row again.
    assert not qb.interactive_claimed(claim_log + (
        "2026-10-02 08:00 · dispatcher · Approved → In progress — dispatched devin on tower",))


@pytest.mark.parametrize(
    "current,new",
    [("Queued", "Approved"), ("Review", "Done"), ("Blocked", "Queued"), ("Queued", "Superseded")],
)
def test_human_only_transitions_reject_agents(current, new):
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition(current, new, "claude-dispatched")


@pytest.mark.parametrize(
    "actor",
    ["robert-claude", "robert-claude-tower", "robert-claude-laptop", "tobor-chat", "robert-slack"],
)
def test_human_actors_may_approve(actor):
    qb.check_transition("Queued", "Approved", actor)


def test_install_scoped_robert_claude_is_a_full_human_actor():
    # service.current_actor() derives robert-claude-tower/-laptop on a named
    # install; both must hold every human-only grant the bare name holds, and
    # neither may leak into DELEGATE_ACTORS.
    for actor in ("robert-claude-tower", "robert-claude-laptop"):
        assert actor in qb.HUMAN_ACTORS
        assert actor in qb.DISPATCH_ACTORS
        assert actor not in qb.DELEGATE_ACTORS
        qb.check_transition("Approved", "In progress", actor)
        qb.check_transition(None, "Done", actor, note="legacy: done in abc123")
        qb.check_transition("Review", "Done", actor)
        qb.check_transition("Blocked", "Done", actor)
        qb.check_transition("Blocked", "Queued", actor)
        qb.check_transition("Queued", "Superseded", actor)
    assert "robert-claude" in qb.HUMAN_ACTORS        # unscoped fallback stays human
    assert qb.DELEGATE_ACTORS == qb.OVERSEER_ACTORS   # claude, devin, agy alike (Robert 2026-12-01)


def test_human_actors_are_pinned_not_derived_from_install_suffixes():
    # towera is in INSTALL_SUFFIXES (for agy/devin/claude claim names) but
    # must NOT silently mint robert-claude-towera as a human actor - that
    # is Robert's own decision, made by adding to HUMAN_SCOPED_SUFFIXES
    # explicitly (claude-towera-overseer review of PR #1195, 2026-12-01).
    assert qb.HUMAN_SCOPED_SUFFIXES == frozenset({"tower", "laptop", "cleanroom"})
    assert "robert-claude-towera" not in qb.HUMAN_ACTORS
    assert "towera" in qb.INSTALL_SUFFIXES.values()
    assert "agy-towera" in qb.INTERACTIVE_CLAIM_DEVIN     # claim name unaffected


@pytest.mark.parametrize("agent", ["devin", "agy", "claude"])
@pytest.mark.parametrize("suffix", ["tower", "laptop", "cleanroom", "towera"])
def test_every_install_scoped_agy_and_devin_name_can_claim(agent, suffix):
    # Robert, 2026-12-01: agy is equal footing with devin and claude. towera
    # was added to INSTALL_SUFFIXES in the same change, which also closes a
    # pre-existing gap: devin-towera(-overseer) could not claim before this.
    names = [f"{agent}-{suffix}-overseer"]
    if agent == "claude":
        # a plain Claude claims as robert-claude-<suffix> (human-grade), so
        # claude-<suffix> is deliberately not a claim name; its overseer form is
        assert f"claude-{suffix}" not in qb.INTERACTIVE_CLAIM_DEVIN
    else:
        names.append(f"{agent}-{suffix}")
    for name in names:
        assert name in qb.INTERACTIVE_CLAIM_DEVIN
        qb.check_transition("Queued", "In progress", name,
                            branch="directive/r-x",
                            note="interactive claim: on it; no dispatch")


@pytest.mark.parametrize("actor", ["agy", "agy-any", "agy-cloud", "agy-overseer"])
def test_bare_agy_pool_and_delegate_names_cannot_claim(actor):
    # "agy-overseer" is a delegate (dispatch authority), not a claim name -
    # the same refusal devin-overseer gets. "agy-any"/"agy-cloud" mirror the
    # devin-any/devin-cloud pool-alias refusals: no suffix, no claim.
    assert actor not in qb.INTERACTIVE_CLAIM_DEVIN
    with pytest.raises(qb.TransitionError, match="interactive claim by an install Claude"):
        qb.check_transition("Queued", "In progress", actor,
                            branch="directive/r-x",
                            note="interactive claim: borrowed; no dispatch")


@pytest.mark.parametrize(
    "current,new",
    [("Draft", "In progress"), ("Done", "Queued"), ("Superseded", "Draft"), (None, "Review")],
)
def test_illegal_transitions(current, new):
    with pytest.raises(qb.TransitionError, match="cannot move"):
        qb.check_transition(current, new, "robert-claude", branch="b", note="n")


def test_same_status_reassignment_with_a_different_assignee_is_allowed():
    # 2026-09-25: a Queued directive queued for the wrong devin host could not be
    # corrected without a status round-trip.
    qb.check_transition("Queued", "Queued", "robert-claude",
                        assigned_to="devin-tower", new_assigned_to="devin")


def test_same_status_reassignment_without_an_actual_change_still_refuses():
    with pytest.raises(qb.TransitionError, match="cannot move"):
        qb.check_transition("Queued", "Queued", "robert-claude",
                            assigned_to="devin", new_assigned_to="devin")


def test_same_status_write_without_a_new_assignee_still_refuses():
    with pytest.raises(qb.TransitionError, match="cannot move"):
        qb.check_transition("Queued", "Queued", "robert-claude", assigned_to="devin")


def test_review_needs_branch():
    with pytest.raises(qb.TransitionError, match="Branch"):
        qb.check_transition("In progress", "Review", "devin")


def test_blocked_needs_reason():
    with pytest.raises(qb.TransitionError, match="reason"):
        qb.check_transition("In progress", "Blocked", "devin", note="  ")


@pytest.mark.parametrize("assignee", ["devin-tower", "devin-laptop"])
def test_host_scoped_devin_assignees_are_valid(assignee):
    """Scoped names are ordinary queue values — the install check lives in
    service.py, not the parser."""
    out = qb.apply(BODY, "Queued", "robert-claude", NOW, assigned_to=assignee)
    assert qb.parse(out).assigned_to == assignee
    assert qb.HOST_SCOPED[assignee] in ("tower-b", "personal-laptop")


def test_host_scoped_is_derived_from_install_suffixes():
    """INSTALL_SUFFIXES is the single install table: HOST_SCOPED derives the
    <agent>-<suffix> names for claude, devin, aider and antigravity from it, so
    the third install (cleanroom) is covered and the original entries are
    unchanged."""
    assert qb.INSTALL_SUFFIXES == {"tower-b": "tower", "personal-laptop": "laptop",
                                 "cleanroom": "cleanroom", "towera": "towera"}
    for name, install in (
        ("claude-tower", "tower-b"), ("claude-laptop", "personal-laptop"),
        ("devin-tower", "tower-b"), ("devin-laptop", "personal-laptop"),
        ("aider-tower", "tower-b"), ("aider-laptop", "personal-laptop"),
        ("tower-d", "tower-b"), ("antigravity-laptop", "personal-laptop"),
    ):
        assert qb.HOST_SCOPED[name] == install
    for agent in ("devin", "claude", "aider", "antigravity"):
        assert qb.HOST_SCOPED[f"{agent}-cleanroom"] == "cleanroom"


def test_cleanroom_scoped_names_are_appended_to_assignees():
    """Every pre-cleanroom assignee keeps its name and place; the derived
    scoped names not already listed append after them."""
    assert qb.ASSIGNEES[:13] == ("claude", "claude-tower", "claude-laptop", "claude-cloud",
                               "devin", "devin-tower", "devin-laptop", "aider", "aider-tower",
                               "aider-laptop", "antigravity", "tobor", "robert")
    assert qb.ASSIGNEES[13:] == ("tower-d", "antigravity-laptop",
                                 "claude-cleanroom", "devin-cleanroom", "aider-cleanroom",
                                 "antigravity-cleanroom",
                                 # towera (added for agy, 2026-12-01) derives the same way
                                 "claude-towera", "devin-towera", "aider-towera",
                                 "tower-da",
                                 # the pipeline-v2 D2 capability pools, appended last
                                 "devin-any", "claude-review-any", "free-any",
                                 "antigravity-any")
    out = qb.apply(BODY, "Queued", "robert-claude", NOW, assigned_to="devin-cleanroom")
    assert qb.parse(out).assigned_to == "devin-cleanroom"


def test_antigravity_assignees_are_valid():
    """The antigravity lane's names: the unscoped pool name and every
    install-scoped form (the wrapper launches like aider's, scoped the same way)."""
    for name in ("antigravity", "tower-d", "antigravity-laptop",
                 "antigravity-cleanroom"):
        assert name in qb.ASSIGNEES
    out = qb.apply(BODY, "Queued", "robert-claude", NOW, assigned_to="antigravity-laptop")
    assert qb.parse(out).assigned_to == "antigravity-laptop"


def test_robert_claude_cleanroom_is_a_full_human_actor():
    # config.human_actor() derives robert-claude-cleanroom on install
    # 'cleanroom'; it holds the same human-only grants as -tower/-laptop and
    # must not leak into DELEGATE_ACTORS.
    actor = "robert-claude-cleanroom"
    assert actor in qb.HUMAN_ACTORS
    assert actor in qb.DISPATCH_ACTORS
    assert actor not in qb.DELEGATE_ACTORS
    qb.check_transition("Queued", "Approved", actor)
    qb.check_transition("Approved", "In progress", actor)
    qb.check_transition("Review", "Done", actor)
    qb.check_transition("Blocked", "Queued", actor)


def test_unknown_status_and_assignee_rejected():
    with pytest.raises(qb.TransitionError, match="unknown status"):
        qb.check_transition(None, "Finished", "robert-claude")
    with pytest.raises(qb.TransitionError, match="assignee"):
        qb.apply(BODY, "Queued", "robert-claude", NOW, assigned_to="gemini")


def test_legacy_close_is_human_only_and_needs_evidence():
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition(None, "Done", "devin", note="abc123")
    with pytest.raises(qb.TransitionError, match="evidence"):
        qb.check_transition(None, "Done", "robert-claude")
    qb.check_transition(None, "Done", "robert-claude", note="legacy: done in abc123")


def test_blocked_note_is_logged():
    text = qb.render(qb.QueueState("In progress", "devin", "directive/x"))
    out = qb.apply(text, "Blocked", "devin", NOW, note="tests need a DB")
    assert qb.parse(out).log[-1].endswith("In progress → Blocked — tests need a DB")


@pytest.mark.parametrize(
    "raw,bucket",
    [
        ("Ready for implementation", "Queued (legacy)"),
        ("Ready for Agent Execution", "Queued (legacy)"),
        ("Completed and deployed", "Done (legacy)"),
        ("Open | **Resolved**", "Done (legacy)"),
        ("RETROACTIVE — documents work already completed", "Done (legacy)"),
        ("Pre-refactor analysis phase", "Unknown (legacy)"),
    ],
)
def test_legacy_bucket(raw, bucket):
    assert qb.legacy_bucket(raw) == bucket


def test_multiline_note_is_flattened_not_truncated():
    text = qb.render(qb.QueueState("In progress", "devin", "directive/x"))
    out = qb.apply(text, "Blocked", "devin", NOW, note="tests need\na database")
    assert qb.parse(out).log[-1].endswith("In progress → Blocked — tests need a database")


@pytest.mark.parametrize(
    "field,value,transition_args",
    [
        ("note", "x <!-- queue:end --> y", {"note": "x <!-- queue:end --> y"}),
        ("note", "x --> y", {"note": "x --> y"}),
        ("branch", "a-->b", {"branch": "a-->b"}),
        ("base_branch", "main<!--comment", {"base_branch": "main<!--comment"}),
    ],
)
def test_comment_markers_rejected(field, value, transition_args):
    with pytest.raises(qb.TransitionError, match="HTML comment"):
        qb.apply(BODY, "Queued", "robert-claude", NOW, **transition_args)


@pytest.mark.parametrize(
    "field,value",
    [
        ("branch", "directive/x|evil"),
        ("branch", "directive/x\nStatus | Done"),
        ("base_branch", "main|evil"),
        ("base_branch", "main\nStatus | Done"),
    ],
)
def test_table_characters_rejected_in_branch_fields(field, value):
    with pytest.raises(qb.TransitionError, match="table characters"):
        qb.apply(BODY, "Queued", "robert-claude", NOW, **{field: value})


def test_robert_slack_is_a_human_actor():
    # The shared chat core (2026-09-21) maps each channel to an actor; Slack's is robert-slack.
    from directive_queue_mcp import queue_block
    assert "robert-slack" in queue_block.HUMAN_ACTORS


def test_overseer_delegate_is_its_own_class():
    # The delegate is a separate set by design: the human-only edges it may not carry
    # (legacy close, Superseded) exclude it by construction — and re-queueing and
    # the dead-merged close only carry for it under _delegate_requeue_check's /
    # _delegate_done_check's bounds. Adding it to HUMAN_ACTORS is the red flag
    # the directive warns about, so pin the separation.
    assert "devin-overseer" in qb.DELEGATE_ACTORS
    assert "devin-overseer" not in qb.HUMAN_ACTORS
    assert "devin-overseer" in qb.DISPATCH_ACTORS


def _delegates_cfg(tmp_path, monkeypatch, body):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(body, encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    return cfg


def test_configured_delegates_widen_the_built_in_set_per_call(tmp_path, monkeypatch):
    cfg = _delegates_cfg(tmp_path, monkeypatch, '[queue]\ndelegates = ["claude-cleanroom-overseer"]\n')
    assert qb.delegate_actors() == qb.DELEGATE_ACTORS | {"claude-cleanroom-overseer"}
    cfg.write_text("[queue]\n", encoding="utf-8")       # read per call: no restart needed
    assert qb.delegate_actors() == qb.DELEGATE_ACTORS
    monkeypatch.delenv("AGENTFLOW_CONFIG")
    assert qb.delegate_actors() == qb.DELEGATE_ACTORS


def test_a_human_name_in_delegates_is_refused_at_read_time(tmp_path, monkeypatch):
    _delegates_cfg(tmp_path, monkeypatch, '[queue]\ndelegates = ["robert-claude-tower"]\n')
    with pytest.raises(ValueError, match="never be a human"):
        qb.delegate_actors()


def test_a_configured_delegate_carries_the_stamp_but_not_the_human_only_edges(tmp_path, monkeypatch):
    _delegates_cfg(tmp_path, monkeypatch, '[queue]\ndelegates = ["claude-cleanroom-overseer"]\n')
    who = "claude-cleanroom-overseer"
    qb.check_transition("Review", "Done", who, delegated=True)
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition(None, "Done", who, note="legacy", delegated=True)
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Review", "Superseded", who, delegated=True)
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Review", "Done", who)        # caller did not vouch the opt-in
    assert who not in qb.HUMAN_ACTORS


def test_a_configured_delegates_requeue_takes_the_bounded_check(tmp_path, monkeypatch):
    _delegates_cfg(tmp_path, monkeypatch, '[queue]\ndelegates = ["claude-cleanroom-overseer"]\n')
    with pytest.raises(qb.TransitionError, match="cause in note"):
        qb.check_transition("Blocked", "Queued", "claude-cleanroom-overseer", delegated=True)
    qb.check_transition("Blocked", "Queued", "claude-cleanroom-overseer", delegated=True,
                        note="host rebooted mid-run", now="2026-10-01 10:00")


def test_delegated_stamp_covers_only_its_named_edges():
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Queued", "Approved", "devin-overseer")  # caller did not vouch the opt-in
    qb.check_transition("Queued", "Approved", "devin-overseer", delegated=True)
    qb.check_transition("Review", "Done", "devin-overseer", delegated=True)
    qb.check_transition("Blocked", "Done", "devin-overseer", delegated=True)
    qb.check_transition("Blocked", "Queued", "devin-overseer", delegated=True,
                        note="dead run", now=NOW)
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Review", "Done", "devin-overseer")  # opt-in not vouched
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Blocked", "Queued", "devin-overseer", note="dead run")  # not vouched
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition(None, "Done", "devin-overseer", delegated=True, note="done in abc123")
    # In progress -> Done is delegate-reachable (2026-09-28): the merged +
    # dead-run bounds are service-side (mark_done/set_status), this layer only
    # knows the edge belongs to the stamp.
    qb.check_transition("In progress", "Done", "devin-overseer", delegated=True, note="merged in PR #9")
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Queued", "Approved", "devin", delegated=True)  # not a delegate
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Review", "Done", "devin", delegated=True)  # not a delegate
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Blocked", "Queued", "devin", delegated=True, note="dead run")


def test_delegated_approval_logs_the_marker():
    text = qb.render(qb.QueueState("Queued", "claude"))
    out = qb.apply(text, "Approved", "devin-overseer", NOW, delegated=True)
    assert "devin-overseer (delegated) · Queued → Approved" in qb.parse(out).log[-1]


def test_delegated_done_logs_the_marker():
    text = qb.render(qb.QueueState("Review", "claude", "directive/x"))
    out = qb.apply(text, "Done", "devin-overseer", NOW, delegated=True)
    assert "devin-overseer (delegated) · Review → Done" in qb.parse(out).log[-1]


@pytest.mark.parametrize("actor", ["devin", "agentflow-tick", "robert-claude"])
def test_review_to_blocked_allowed_for_any_actor(actor):
    # The tick's mechanical pre-check bounces a failing branch itself; no human needed.
    qb.check_transition("Review", "Blocked", actor, note="pre-check: no commits beyond main")


def test_review_to_blocked_still_needs_a_reason():
    with pytest.raises(qb.TransitionError, match="reason"):
        qb.check_transition("Review", "Blocked", "agentflow-tick")


def test_work_merged_directly_can_be_closed_by_a_human_with_evidence():
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("In progress", "Done", "devin", note="merged in PR #8")
    with pytest.raises(qb.TransitionError, match="merge"):
        qb.check_transition("In progress", "Done", "robert-claude")
    qb.check_transition("In progress", "Done", "robert-claude", note="merged in PR #8 (30370e6)")


def test_blocked_to_done_is_human_or_delegate():
    # Merged work found stuck in Blocked (2026-09-22 sweep) needed a path to Done;
    # it is Robert's call, same as Review -> Done — and the opted-in delegate
    # carries it under the same merged-branch gate.
    qb.check_transition("Blocked", "Done", "robert-claude")
    qb.check_transition("Blocked", "Done", "devin-overseer", delegated=True)
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Blocked", "Done", "devin-overseer")
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Blocked", "Done", "devin")


def test_install_scoped_robert_claude_stamp_covers_only_the_two_done_edges():
    # robert-claude-<anything> (the mailbox's full-install form, e.g.
    # robert-claude-personal-laptop, or a future install human_actor() has no
    # suffix for) carries Done on merged Review/Blocked work - and nothing else.
    actor = "robert-claude-anything"
    qb.check_transition("Review", "Done", actor)
    qb.check_transition("Blocked", "Done", actor)
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Queued", "Approved", actor)
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition(None, "Done", actor, note="legacy: done in abc123")
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("In progress", "Done", actor, note="merged in PR #9")
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Blocked", "Queued", actor, note="dead run", now=NOW)
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Queued", "Superseded", actor)


def test_robert_claude_without_the_trailing_hyphen_is_not_matched():
    # The grant is the "robert-claude-" prefix, hyphen included.
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Review", "Done", "robert-claude2")
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Blocked", "Done", "robert-claude2")


# --- the evidenced supersede stamp (2026-10-02, Supersede_With_Evidence) ------
#
# Blocked/Review -> Superseded for an install Claude or an enabled delegate,
# with a `superseded_by: ` note. This layer checks the SHAPE only - actor,
# edge, note prefix; service verifies the evidence against git. Every other
# Superseded edge stays human-only.


def test_evidenced_supersede_covers_blocked_and_review_for_an_install_claude():
    actor = "robert-claude-cloud"          # an install Claude, not in HUMAN_ACTORS
    qb.check_transition("Blocked", "Superseded", actor, note="superseded_by: commit:abc1234")
    qb.check_transition("Review", "Superseded", actor, note="superseded_by: directive:Other.md")


def test_evidenced_supersede_needs_the_note_shape():
    actor = "robert-claude-cloud"
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Blocked", "Superseded", actor)                  # no note
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Blocked", "Superseded", actor, note="superseded by commit abc")
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Blocked", "Superseded", actor, note="superseded_by:")  # no value


@pytest.mark.parametrize("current", ["Draft", "Queued", "Approved", "In progress"])
def test_evidenced_supersede_widens_no_other_edge(current):
    # Draft/Queued/Approved/In progress -> Superseded stays human-only even
    # with a well-formed note.
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition(current, "Superseded", "robert-claude-cloud",
                            note="superseded_by: commit:abc1234")


@pytest.mark.parametrize("actor", ["devin", "dispatched", "claude-cloud", "agentflow-tick"])
def test_evidenced_supersede_never_covers_a_dispatched_actor(actor):
    # A dispatched run can never carry this stamp - not even with a valid note.
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Blocked", "Superseded", actor,
                            note="superseded_by: commit:abc1234")


def test_evidenced_supersede_covers_an_enabled_delegate():
    note = "superseded_by: directive:Other.md"
    qb.check_transition("Blocked", "Superseded", "devin-overseer", delegated=True, note=note)
    qb.check_transition("Review", "Superseded", "devin-overseer", delegated=True, note=note)
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Blocked", "Superseded", "devin-overseer", note=note)   # not vouched
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Blocked", "Superseded", "devin-overseer", delegated=True)  # no note
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Blocked", "Superseded", "devin", delegated=True, note=note)


def test_evidenced_supersede_logs_the_delegate_marker():
    text = qb.render(qb.QueueState("Blocked", "claude"))
    out = qb.apply(text, "Superseded", "devin-overseer", NOW, delegated=True,
                   note="superseded_by: directive:Other.md")
    assert "devin-overseer (delegated) · Blocked → Superseded" in qb.parse(out).log[-1]


# --- the direction-answered supersede (2026-10-10, Direction_Row_Closure) ----
#
# When a repo's interview finished, its Auto_missing-direction row is obsolete.
# The backlog pass retires it through service.set_status under the policy
# actor - exactly Queued/Approved -> Superseded, exactly the `direction-answered: `
# note. Every other shape of that edge stays human-only.

DIRECTION_NOTE = "direction-answered: all six answers recorded in docs/DIRECTION.md"


@pytest.mark.parametrize("current", ["Queued", "Approved"])
def test_the_policy_actor_may_supersede_an_answered_direction_row(current):
    qb.check_transition(current, "Superseded", qb.POLICY_ACTOR, note=DIRECTION_NOTE)


@pytest.mark.parametrize("note", [None, "superseded_by: commit:abc1234",
                                  "direction-answered:", "closed"])
def test_the_direction_answered_edge_needs_its_note(note):
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Approved", "Superseded", qb.POLICY_ACTOR, note=note)


@pytest.mark.parametrize("actor", ["devin", "agentflow-tick", "claude-cloud",
                                   "devin-overseer"])
def test_the_direction_answered_edge_is_closed_to_other_actors(actor):
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Approved", "Superseded", actor, note=DIRECTION_NOTE)
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Approved", "Superseded", actor, note=DIRECTION_NOTE,
                            delegated=True)


@pytest.mark.parametrize("current", ["Draft", "In progress", "Review", "Blocked"])
def test_the_direction_answered_edge_covers_no_other_source(current):
    # Review -> Superseded included: the grant is only Queued/Approved.
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition(current, "Superseded", qb.POLICY_ACTOR,
                            note=DIRECTION_NOTE)


@pytest.mark.parametrize("actor", ["devin", "agentflow-tick", "robert-claude"])
def test_blocked_to_review_allowed_for_any_actor(actor):
    # A run that finished while blocked can put its work back up for review.
    qb.check_transition("Blocked", "Review", actor, branch="directive/x")


def test_blocked_to_review_still_needs_a_branch():
    with pytest.raises(qb.TransitionError, match="Branch"):
        qb.check_transition("Blocked", "Review", "devin")


# --- work finished outside a dispatch: Queued/Draft -> Review, -> Done ---------
#
# A branch pushed by hand, or a merge that landed, while the row still said
# Queued or Draft has no In progress step that could have moved it through the
# usual Blocked/Review edges. Unlike Blocked -> Review (any actor: a live run
# reporting its own state), these are human-only — nothing is running to report
# it — with the same opt-in delegate carve-out mark_done already uses.


@pytest.mark.parametrize("current", ["Queued", "Draft"])
@pytest.mark.parametrize("actor", ["robert-claude", "robert-claude-tower", "robert-claude-laptop"])
def test_queued_or_draft_to_review_allowed_for_human_actors(current, actor):
    qb.check_transition(current, "Review", actor, branch="directive/x")


@pytest.mark.parametrize("current", ["Queued", "Draft"])
def test_queued_or_draft_to_review_allowed_for_the_delegate_only_when_vouched(current):
    qb.check_transition(current, "Review", "devin-overseer", branch="directive/x", delegated=True)
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition(current, "Review", "devin-overseer", branch="directive/x")


@pytest.mark.parametrize("current", ["Queued", "Draft"])
def test_queued_or_draft_to_review_refuses_a_plain_agent(current):
    # Unlike Blocked -> Review, no live run exists on a Queued/Draft row to be
    # the one reporting this — so it is not open to "any actor".
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition(current, "Review", "devin", branch="directive/x")


@pytest.mark.parametrize("current", ["Queued", "Draft"])
def test_queued_or_draft_to_review_still_needs_a_branch(current):
    with pytest.raises(qb.TransitionError, match="Branch"):
        qb.check_transition(current, "Review", "robert-claude")


@pytest.mark.parametrize("current", ["Queued", "Draft"])
def test_queued_or_draft_to_done_is_human_or_delegate(current):
    # mark_done's merged-branch gate runs before this; check_transition only
    # decides who may make the move at all.
    qb.check_transition(current, "Done", "robert-claude")
    qb.check_transition(current, "Done", "devin-overseer", delegated=True)
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition(current, "Done", "devin-overseer")
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition(current, "Done", "devin")


AUTO_RETRY_NOTE = "auto-retry 1/1: run pid 12 is gone and the directive never moved"


def test_the_tick_may_requeue_a_generic_dead_run_once():
    # The tick's one self-driven edge: Blocked -> Queued for the auto-retry.
    log = ("t · agentflow-tick · In progress → Blocked — run pid 12 is gone and the directive never moved",)
    qb.check_transition("Blocked", "Queued", "agentflow-tick", note=AUTO_RETRY_NOTE, log=log)


def test_the_tick_may_approve_only_what_it_just_requeued():
    # Queued -> Approved is allowed to agentflow-tick solely as the second half of an
    # auto-retry: the log must show the tick's own Blocked -> Queued just above.
    log = ("t · agentflow-tick · Blocked → Queued — " + AUTO_RETRY_NOTE,)
    qb.check_transition("Queued", "Approved", "agentflow-tick", note=AUTO_RETRY_NOTE, log=log)


def test_the_tick_retry_needs_the_marker_note():
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Blocked", "Queued", "agentflow-tick", note="retry")
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Blocked", "Queued", "agentflow-tick")


def test_the_tick_cannot_approve_fresh_work():
    """The marker note alone must never approve: without the requeue entry as the
    last log line the exception does not apply, so a plain Queued directive is
    still Robert's call."""
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Queued", "Approved", "agentflow-tick", note=AUTO_RETRY_NOTE, log=())
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Queued", "Approved", "agentflow-tick", note=AUTO_RETRY_NOTE,
                            log=("t · robert-claude · none → Queued",))


def test_the_tick_retry_is_closed_to_other_actors():
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Blocked", "Queued", "devin", note=AUTO_RETRY_NOTE,
                            log=("t · x · In progress → Blocked — run pid 1 is gone and the directive never moved",))
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Queued", "Approved", "devin-overseer", note=AUTO_RETRY_NOTE,
                            delegated=True,
                            log=("t · agentflow-tick · Blocked → Queued — " + AUTO_RETRY_NOTE,))


# --- the delegate's bounded requeue (Blocked -> Queued) ------------------------
#
# The overseer prompt promises the stand-in may requeue an obviously-dead run;
# the edge carries for a delegate only with the cause in the note, no same-write
# reassignment, and one requeue per directive per hour whoever moved it last.

REQUEUE_NOTE = "stand-in: run pid 12 is gone and the directive never moved"


def test_delegate_requeue_carries_with_a_cause_note():
    qb.check_transition("Blocked", "Queued", "devin-overseer", delegated=True,
                        note=REQUEUE_NOTE, now=NOW)
    out = qb.apply(qb.render(qb.QueueState("Blocked", "devin")), "Queued",
                   "devin-overseer", NOW, delegated=True, note=REQUEUE_NOTE)
    assert "devin-overseer (delegated) · Blocked → Queued" in qb.parse(out).log[-1]


def test_delegate_requeue_needs_the_cause_in_the_note():
    for note in (None, "", "   "):
        with pytest.raises(qb.TransitionError, match="cause in note"):
            qb.check_transition("Blocked", "Queued", "devin-overseer",
                                delegated=True, note=note, now=NOW)


def test_delegate_requeue_cannot_reassign_in_the_same_write():
    with pytest.raises(qb.TransitionError, match="reassign"):
        qb.check_transition("Blocked", "Queued", "devin-overseer", delegated=True,
                            note=REQUEUE_NOTE, now=NOW,
                            assigned_to="devin", new_assigned_to="devin-tower")


def test_delegate_requeue_is_once_per_directive_per_hour():
    prior = ("2026-09-19 13:20 · robert-claude-tower · Blocked → Queued — transient",)
    with pytest.raises(qb.TransitionError, match="once per directive per hour"):
        qb.check_transition("Blocked", "Queued", "devin-overseer", delegated=True,
                            note=REQUEUE_NOTE, now=NOW, log=prior)
    # An older requeue — by anyone — does not hold the delegate.
    older = ("2026-09-19 11:00 · agentflow-tick · Blocked → Queued — auto-retry 1/1: x",)
    qb.check_transition("Blocked", "Queued", "devin-overseer", delegated=True,
                        note=REQUEUE_NOTE, now=NOW, log=older)


def test_delegate_requeue_fails_closed_on_an_untimed_prior_requeue():
    # A requeue entry whose timestamp cannot be read cannot be proven outside the
    # window, so it holds the delegate (a human requeue is unaffected).
    log = ("t · robert-claude · Blocked → Queued — hand-edited",)
    with pytest.raises(qb.TransitionError, match="no timestamp"):
        qb.check_transition("Blocked", "Queued", "devin-overseer", delegated=True,
                            note=REQUEUE_NOTE, now=NOW, log=log)


def test_delegate_requeue_fails_closed_without_a_current_timestamp():
    prior = ("2026-09-19 13:20 · robert-claude-tower · Blocked → Queued — transient",)
    with pytest.raises(qb.TransitionError, match="no current timestamp"):
        qb.check_transition("Blocked", "Queued", "devin-overseer", delegated=True,
                            note=REQUEUE_NOTE, log=prior)


def test_delegate_requeue_cannot_borrow_the_ticks_marker():
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Blocked", "Queued", "devin-overseer", delegated=True,
                            note=AUTO_RETRY_NOTE, now=NOW)


def test_delegate_requeue_inside_a_dispatched_run_is_impossible():
    # The dispatched-run downgrade (service._scoped_actor) resolves the actor to
    # plain "devin" before this runs, so a run can never reach the delegate edge.
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("Blocked", "Queued", "devin", note=REQUEUE_NOTE, now=NOW)


REFUSAL_BLOCKED = ("2026-09-19 13:50 · devin · In progress → Blocked — "
                   "refused: rejected a tool call that requires confirmation")


def test_delegate_requeue_after_a_refusal_needs_a_changed_note():
    # The identical note re-dies on the identical refusal - the requeue must say
    # what changed.
    with pytest.raises(qb.TransitionError, match="a refused command repeats"):
        qb.check_transition("Blocked", "Queued", "devin-overseer", delegated=True,
                            note="refused: rejected a tool call that requires confirmation",
                            now=NOW, log=(REFUSAL_BLOCKED,))


def test_delegate_requeue_after_a_refusal_needs_the_what_changes_word():
    with pytest.raises(qb.TransitionError, match="a refused command repeats"):
        qb.check_transition("Blocked", "Queued", "devin-overseer", delegated=True,
                            note="different wording, same plan", now=NOW,
                            log=(REFUSAL_BLOCKED,))


def test_delegate_requeue_after_a_refusal_carries_when_it_says_what_changed():
    qb.check_transition("Blocked", "Queued", "devin-overseer", delegated=True,
                        note="same scope, run uv run pytest instead of bare pytest",
                        now=NOW, log=(REFUSAL_BLOCKED,))


def test_delegate_requeue_after_a_non_refusal_block_is_unaffected():
    log = ("2026-09-19 13:50 · devin · In progress → Blocked — run pid 9 is gone",)
    qb.check_transition("Blocked", "Queued", "devin-overseer", delegated=True,
                        note=REQUEUE_NOTE, now=NOW, log=log)


def test_a_human_requeue_never_reaches_the_refusal_check():
    # ("Blocked", "Queued") is human-only: a HUMAN_ACTORS actor skips the whole
    # delegate conditional, so the refusal rule cannot limit Robert's requeue.
    qb.check_transition("Blocked", "Queued", "robert-claude",
                        note="refused: rejected a tool call that requires confirmation",
                        now=NOW, log=(REFUSAL_BLOCKED,))


# --- the delegate's dead-merged close edge (In progress -> Done) -------------
#
# A run that dies after its PR merges leaves the row In progress forever: the
# branch reads zero commits beyond base by construction, so the tick can only
# ever surface it in Review, and In progress -> Done was human-only. The edge
# joins the delegate's stamp here; the bounds themselves - branch merged, last
# log entry a machinery write one beat old - live in service.py because this
# module sits one line under the architecture ratchet's ceiling.


def test_delegate_done_edge_is_in_the_stamp_set():
    qb.check_transition("In progress", "Done", "devin-overseer", delegated=True,
                        note="done: merged while In progress (run dead)", now=NOW)


def test_delegate_done_edge_needs_the_opt_in_and_the_class():
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        qb.check_transition("In progress", "Done", "devin-overseer",
                            note="done: merged while In progress (run dead)", now=NOW)
    with pytest.raises(qb.TransitionError, match="Robert's call"):
        # A dispatched run resolves to plain "devin" - never a delegate.
        qb.check_transition("In progress", "Done", "devin", delegated=True,
                            note="done: merged while In progress (run dead)", now=NOW)


def test_delegate_done_still_needs_the_evidence_note():
    with pytest.raises(qb.TransitionError, match="citing the merge"):
        qb.check_transition("In progress", "Done", "devin-overseer", delegated=True)


def test_human_in_progress_to_done_is_unchanged():
    # The human edge is unconditional today: no log read is asked of it.
    qb.check_transition("In progress", "Done", "robert-claude",
                        note="merged in PR #360", now=NOW)


# --- same-status Branch-row moves (Review/Blocked bookkeeping + corrections) ---
#
# A merged-rebuilt branch leaves the row in Review or Blocked naming a dead
# branch; the row may move only its Branch cell (store.update_status verifies
# the target is already merged for those two statuses). 2026-09-25 generalised
# the shape to every other status too, for a Branch row that was simply wrong
# from the start (store.update_status verifies the target exists on a remote,
# not that it is merged).


def test_a_review_row_may_move_only_its_branch():
    qb.check_transition("Review", "Review", "devin", branch="directive/rebuilt",
                        current_branch="directive/original")


def test_a_blocked_row_may_move_only_its_branch():
    qb.check_transition("Blocked", "Blocked", "devin", branch="directive/rebuilt",
                        note="reason", current_branch="directive/original")


def test_a_same_status_write_without_a_branch_change_still_refuses():
    with pytest.raises(qb.TransitionError, match="cannot move Review"):
        qb.check_transition("Review", "Review", "devin",
                            branch="directive/same", current_branch="directive/same")


def test_a_same_status_branch_move_is_now_open_to_every_status():
    # 2026-09-25: a wrong Branch row on a Queued/Draft/Approved/... directive had
    # no path to correction at all — store.update_status is what tells a merged
    # rebuild apart from a plain correction (by target status), not this layer.
    for current in ("Queued", "Draft", "Approved", "In progress"):
        qb.check_transition(current, current, "devin",
                            branch="directive/new", current_branch="directive/old")


# --- Depends on / Base commit rows (queue gates) ------------------------------


def test_depends_on_parses_renders_and_round_trips():
    state = qb.QueueState("Queued", "devin", depends_on=["A.md", "OtherRepo:B.md"])
    text = qb.render(state)
    assert "| Depends on | A.md, OtherRepo:B.md |" in text
    assert qb.parse(text).depends_on == ["A.md", "OtherRepo:B.md"]


def test_depends_on_is_omitted_when_empty():
    assert "Depends on" not in qb.render(qb.QueueState("Queued", "devin"))


def test_depends_on_survives_a_status_rewrite():
    text = BODY + qb.render(qb.QueueState("Queued", "devin", depends_on=["A.md"]))
    out = qb.apply(text, "Approved", "robert-claude", NOW)
    assert qb.parse(out).depends_on == ["A.md"]


def test_apply_accepts_a_depends_on_write():
    # The one path that can SET the row: a caller passing depends_on. None -
    # every existing caller - carries the current value forward verbatim.
    text = BODY + qb.render(qb.QueueState("Draft", "devin"))
    out = qb.apply(text, "Queued", "robert-claude", NOW, depends_on=["B_Directive.md"])
    assert qb.parse(out).depends_on == ["B_Directive.md"]
    carried = qb.apply(out, "Approved", "robert-claude", NOW)
    assert qb.parse(carried).depends_on == ["B_Directive.md"]


def test_apply_depends_on_replaces_and_clears_explicitly():
    text = BODY + qb.render(qb.QueueState("Draft", "devin", depends_on=["Old_Directive.md"]))
    out = qb.apply(text, "Queued", "robert-claude", NOW, depends_on=["New_Directive.md"])
    assert qb.parse(out).depends_on == ["New_Directive.md"]
    cleared = qb.apply(text, "Queued", "robert-claude", NOW, depends_on=[])
    assert qb.parse(cleared).depends_on == []
    assert "Depends on" not in cleared


def test_base_commit_parses_renders_and_round_trips():
    state = qb.QueueState("In progress", "devin", "directive/x", "main", base_commit="abc123")
    assert "| Base commit | abc123 |" in qb.render(state)
    assert qb.parse(qb.render(state)).base_commit == "abc123"
    assert "Base commit" not in qb.render(qb.QueueState("Queued", "devin"))


def test_head_commit_parses_renders_and_round_trips():
    state = qb.QueueState("Review", "devin", "directive/x", head_commit="def456")
    assert "| Head commit | def456 |" in qb.render(state)
    assert qb.parse(qb.render(state)).head_commit == "def456"
    assert "Head commit" not in qb.render(qb.QueueState("Queued", "devin"))


def test_apply_writes_and_carries_forward_head_commit():
    # A -> Review write sets it; every later write (which never passes
    # head_commit itself) must carry it forward unchanged, exactly like
    # base_commit - it is store.py's write, not a tool parameter.
    text = BODY + qb.render(qb.QueueState("In progress", "devin", "directive/x"))
    reviewed = qb.apply(text, "Review", "devin", NOW, branch="directive/x", head_commit="def456")
    assert qb.parse(reviewed).head_commit == "def456"
    closed = qb.apply(reviewed, "Done", "robert-claude", NOW)
    assert qb.parse(closed).head_commit == "def456"


def test_apply_rejects_a_head_commit_with_table_or_comment_characters():
    text = BODY + qb.render(qb.QueueState("In progress", "devin", "directive/x"))
    with pytest.raises(qb.TransitionError):
        qb.apply(text, "Review", "devin", NOW, branch="directive/x", head_commit="a|b")
    with pytest.raises(qb.TransitionError):
        qb.apply(text, "Review", "devin", NOW, branch="directive/x", head_commit="<!-- x -->")


def test_head_remote_parses_renders_and_round_trips():
    # The row carries an account/repo path, never a local remote name - the
    # `[origin]` a status note names is a different remote on every install.
    state = qb.QueueState("Review", "devin", "directive/x",
                          head_commit="def456", head_remote="rfd62794/agentflow")
    assert "| Head remote | rfd62794/agentflow |" in qb.render(state)
    assert qb.parse(qb.render(state)).head_remote == "rfd62794/agentflow"


def test_head_remote_is_absent_from_blocks_that_never_wrote_it():
    # Older rows predate the field; a block without the row round-trips byte
    # for byte and a write must never grow one on its own.
    text = BODY + qb.render(qb.QueueState("Draft", "devin", "directive/x"))
    assert "Head remote" not in text
    out = qb.apply(text, "Queued", "robert-claude", NOW)
    assert "Head remote" not in out
    assert qb.parse(out).head_remote is None


def test_apply_writes_and_carries_forward_head_remote():
    # Written beside head_commit at the -> Review write; every later write
    # carries it forward unchanged, exactly like head_commit.
    text = BODY + qb.render(qb.QueueState("In progress", "devin", "directive/x"))
    reviewed = qb.apply(text, "Review", "devin", NOW, branch="directive/x",
                        head_commit="def456", head_remote="rfd62794/agentflow")
    assert qb.parse(reviewed).head_remote == "rfd62794/agentflow"
    closed = qb.apply(reviewed, "Done", "robert-claude", NOW)
    state = qb.parse(closed)
    assert state.head_commit == "def456"
    assert state.head_remote == "rfd62794/agentflow"


def test_apply_rejects_a_head_remote_with_table_or_comment_characters():
    text = BODY + qb.render(qb.QueueState("In progress", "devin", "directive/x"))
    with pytest.raises(qb.TransitionError):
        qb.apply(text, "Review", "devin", NOW, branch="directive/x",
                 head_commit="def456", head_remote="a|b")
    with pytest.raises(qb.TransitionError):
        qb.apply(text, "Review", "devin", NOW, branch="directive/x",
                 head_commit="def456", head_remote="<!-- x -->")


# --- Parent / Depth rows (sub-tasks) ------------------------------------------


def test_parent_and_depth_parse_render_and_round_trip():
    state = qb.QueueState("Queued", "devin", parent="Parent_Directive.md", depth=1)
    text = qb.render(state)
    assert "| Parent | Parent_Directive.md |" in text
    assert "| Depth | 1 |" in text
    assert qb.parse(text) == state


def test_parent_and_depth_are_omitted_when_absent():
    # Both fields optional everywhere: no parent, depth 0 is the default and
    # renders exactly the rows a pre-sub-tasks directive already had.
    text = qb.render(qb.QueueState("Queued", "devin"))
    assert "Parent" not in text and "Depth" not in text
    state = qb.parse(text)
    assert state.parent is None and state.depth == 0


def test_a_missing_parent_file_is_not_a_parse_problem():
    # Existence is never checked at parse: a parent that does not exist (yet or
    # ever) must not break scanning.
    text = qb.render(qb.QueueState("In progress", "devin", parent="Never_Written.md", depth=1))
    assert qb.parse(text).parent == "Never_Written.md"


def test_parent_and_depth_survive_a_status_transition():
    # The fields are immutable: a status write carries them forward verbatim,
    # the same way `policy` is carried. No tool may set or alter them.
    text = BODY + qb.render(qb.QueueState("Queued", "devin", parent="P.md", depth=2))
    out = qb.apply(text, "Approved", "robert-claude", NOW)
    state = qb.parse(out)
    assert state.parent == "P.md" and state.depth == 2
    assert "| Parent | P.md |" in out and "| Depth | 2 |" in out


@pytest.mark.parametrize("bad", ["two", "-1", "1.5", "0x2"])
def test_malformed_depth_refuses_writes_like_a_bad_status(bad):
    # A malformed Depth still parses (scans survive) but every status write
    # refuses it - the same failure path a malformed Status takes.
    text = "# P\n\n" + qb.render(qb.QueueState("Queued", "devin", depth=bad)) + "\n"
    assert qb.parse(text).depth == (int(bad) if bad.lstrip("-").isdigit() else bad)
    with pytest.raises(qb.TransitionError, match="malformed Depth"):
        qb.apply(text, "Approved", "robert-claude", NOW)


@pytest.mark.parametrize("bad", ["../Other.md", "sub/dir.md", "C:\\x.md"])
def test_parent_with_a_path_separator_refuses_writes(bad):
    # Parent is a filename in the same repo's docs/directives/, never a path -
    # same write-time refusal as a malformed Depth.
    text = "# P\n\n" + qb.render(qb.QueueState("Queued", "devin", parent=bad)) + "\n"
    assert qb.parse(text).parent == bad
    with pytest.raises(qb.TransitionError, match="malformed Parent"):
        qb.apply(text, "Approved", "robert-claude", NOW)


@pytest.mark.parametrize("phase", ["033", "2.1", "sprint-4"])
def test_phase_field_parses_and_round_trips(phase):
    state = qb.QueueState("Draft", "devin", phase=phase)
    assert f"| Phase | {phase} |" in qb.render(state)
    assert qb.parse(qb.render(state)) == state


def test_phase_field_is_omitted_when_empty():
    assert "| Phase |" not in qb.render(qb.QueueState("Draft", "devin"))
    assert qb.parse(qb.render(qb.QueueState("Draft", "devin"))).phase is None


def test_phase_is_carried_through_apply():
    text = BODY + "\n" + qb.render(qb.QueueState("Draft", "devin", phase="033"))
    out = qb.apply(text, "Queued", "robert-claude", NOW)
    assert qb.parse(out).phase == "033"


# --- Priority: the manual band override -----------------------------------------


@pytest.mark.parametrize("band", ["urgent", "high", "normal", "low"])
def test_priority_field_parses_and_round_trips(band):
    state = qb.QueueState("Queued", "devin", priority=band)
    assert f"| Priority | {band} |" in qb.render(state)
    assert qb.parse(qb.render(state)) == state


def test_priority_row_is_omitted_when_empty():
    # Unset renders no row - exactly the absence a pre-priority directive has.
    assert "| Priority |" not in qb.render(qb.QueueState("Queued", "devin"))
    assert qb.parse(qb.render(qb.QueueState("Queued", "devin"))).priority is None


def test_priority_is_carried_through_apply():
    # Carried forward verbatim like `policy`, never a write parameter.
    text = BODY + qb.render(qb.QueueState("Queued", "devin", priority="high"))
    out = qb.apply(text, "Approved", "robert-claude", NOW)
    assert qb.parse(out).priority == "high"
    assert "| Priority | high |" in out


@pytest.mark.parametrize("bad", ["URGENT!", "medium", "p1"])
def test_a_non_band_priority_refuses_writes(bad):
    # A bad Priority still parses (a scan must never fail) but every status
    # write refuses it - the same failure path a malformed Depth takes.
    text = BODY + qb.render(qb.QueueState("Queued", "devin", priority=bad))
    assert qb.parse(text).priority == bad
    with pytest.raises(qb.TransitionError, match="malformed Priority"):
        qb.apply(text, "Approved", "robert-claude", NOW)


def test_apply_has_no_priority_parameter():
    # §3.3: carried-forward-only - apply() does not grow a `priority=` kwarg.
    text = BODY + qb.render(qb.QueueState("Queued", "devin", priority="high"))
    with pytest.raises(TypeError):
        qb.apply(text, "Approved", "robert-claude", NOW, priority="low")


# --- the `## Completion criteria` parsed section (directive_queue_mcp.criteria) -------
#
# The parser lives in criteria.py, not queue_block.py: queue_block.py sits at the
# 600-line architecture ratchet, so the new parsed section landed in the sibling
# module (the same reason block_anchor.py exists). The tests live here because
# this file is the directive-parsing suite the review-gate verification runs.


def test_criteria_tests_collects_the_test_tags_on_criteria_lines():
    text = ("# D\n\n## 7. Completion criteria\n\n"
            "1. Foo works. <!-- test: pkg/tests/test_foo.py::test_foo_works -->\n"
            "- [ ] Bar works. <!-- test: pkg/tests/test_bar.py -->\n\n"
            "## 8. Report\n")
    assert criteria.criteria_tests(text) == [
        "pkg/tests/test_foo.py::test_foo_works", "pkg/tests/test_bar.py"]


def test_criteria_tests_ignores_a_fenced_example():
    text = ("## Completion criteria\n\n"
            "1. Foo works. <!-- test: pkg/t.py::test_foo -->\n\n"
            "```\n- [ ] an example only <!-- test: pkg/t.py::test_fake -->\n```\n")
    assert criteria.criteria_tests(text) == ["pkg/t.py::test_foo"]


def test_criteria_tests_stops_at_the_next_h1_or_h2():
    text = ("## Completion criteria\n\n- [ ] x <!-- test: a.py::t -->\n\n"
            "### a subsection stays inside <!-- test: b.py::t -->\n\n"
            "## Report\n\n- [ ] y <!-- test: c.py::t -->\n")
    assert criteria.criteria_tests(text) == ["a.py::t", "b.py::t"]


def test_a_tag_outside_the_section_is_not_collected():
    assert criteria.criteria_tests("# D\n\n<!-- test: a.py::t -->\n") == []
    assert criteria.criteria_section("# D\n") == []


def test_criteria_items_picks_out_the_list_lines():
    text = ("## Completion criteria\n\n- [ ] a thing\n2. another\n\n"
            "a prose line is not a criterion\n")
    assert criteria.criteria_items(text) == ["- [ ] a thing", "2. another"]


def test_criteria_section_matches_a_numbered_heading_case_insensitively():
    text = "# D\n\n## 5. COMPLETION CRITERIA\n\n- [ ] x\n\n## Report\n"
    assert criteria.criteria_items(text) == ["- [ ] x"]


# --- the Status field grammar (2026-10-14, Queue_Status_Field_Grammar) --------
#
# "| Status | Review (fix round 1: ...) |" wedged Mailbox_Manager_Health: the
# annotated string is not a STATUSES member, so no _ALLOWED edge names it as a
# source and the row could not move in either direction while its merge sat
# verified on the base. check_transition already refused such a value as a
# *target*; render() - the funnel apply, splice and every direct block write
# pass through - now refuses it as a written value too, echoing it back.

_WEDGED_STATUS = "Review (fix round 1: B1 idle guard)"
_WEDGED_BLOCK = ("<!-- queue:start -->\n## Queue\n\n| Field | Value |\n|---|---|\n"
                 f"| Status | {_WEDGED_STATUS} |\n| Branch | directive/x |\n"
                 "<!-- queue:end -->\n")


@pytest.mark.parametrize("bad", [
    "Review (fix round 1: B1 idle guard)",
    "Review - fix round",
    "Review ",                          # trailing whitespace: exact match, never stripped
    "Done.", "review", "Done (legacy)",
])
def test_an_annotated_status_is_refused_on_every_write_path(bad):
    # render is the funnel: a bare render, a splice (the block-only write the
    # transition table never sees) and apply's own render all refuse, and the
    # error names the would-be value rather than silently stripping it.
    with pytest.raises(qb.TransitionError, match=re.escape(f"unknown status {bad!r}")):
        qb.render(qb.QueueState(bad))
    with pytest.raises(qb.TransitionError, match=re.escape(f"unknown status {bad!r}")):
        qb.splice("# D\n", qb.QueueState(bad))
    with pytest.raises(qb.TransitionError, match=re.escape(f"unknown status {bad!r}")):
        qb.apply(BODY, bad, "devin", NOW)


def test_every_known_status_still_writes():
    for status in qb.STATUSES:
        text = qb.render(qb.QueueState(status))
        assert f"| Status | {status} |" in text
        assert qb.parse(text).status == status


def test_parse_keeps_an_unknown_status_verbatim():
    # Reads never repair data: the wedged cell still parses, so the row scans
    # and doctor can report it.
    state = qb.parse("# D\n\n" + _WEDGED_BLOCK)
    assert state.status == _WEDGED_STATUS


def test_a_wedged_row_cannot_be_written_until_the_cell_is_fixed():
    # A status write keeps today's refusal - the annotated string is a source
    # state the transition table never names. splice's block-only rewrite
    # re-renders the cell and now refuses the same way: nothing writes the
    # `| Status |` row until a hand edit makes it a member again.
    text = "# D\n\n" + _WEDGED_BLOCK
    with pytest.raises(qb.TransitionError, match="cannot move"):
        qb.apply(text, "Done", "robert-claude", NOW)
    with pytest.raises(qb.TransitionError, match=re.escape(f"unknown status {_WEDGED_STATUS!r}")):
        qb.splice(text, qb.parse(text))


# --- Execute-On: the lane the dispatcher runs the row in (Cloud_Execute_On_Dispatch) ---


@pytest.mark.parametrize("where", ["local", "cloud-devin", "cloud-claude"])
def test_execute_on_parses_and_round_trips(where):
    state = qb.QueueState("Approved", "devin", execute_on=where)
    assert f"| Execute-On | {where} |" in qb.render(state)
    assert qb.parse(qb.render(state)) == state


def test_absent_execute_on_renders_byte_identical_block():
    # A row without the field renders exactly the block it did before the field.
    state = qb.QueueState("Queued", "devin", "-", "-", ("2026-11-12 08:00 · robert · none → Queued",))
    block = qb.render(state)
    assert "Execute-On" not in block
    assert block == "\n".join([
        qb.START, "## Queue", "", "| Field | Value |", "|---|---|",
        "| Status | Queued |", "| Assigned to | devin |", "| Branch | - |",
        "| Base branch | - |", "", "**Status log**",
        "- 2026-11-12 08:00 · robert · none → Queued", qb.END])
    assert qb.parse(block).execute_on is None


def test_execute_on_is_carried_through_apply():
    text = BODY + qb.render(qb.QueueState("Queued", "devin", execute_on="cloud-devin"))
    out = qb.apply(text, "Approved", "robert-claude", NOW)
    assert qb.parse(out).execute_on == "cloud-devin"
    assert "| Execute-On | cloud-devin |" in out


@pytest.mark.parametrize("bad", ["cloud", "Cloud-Devin", "cloud-gpt"])
def test_a_bad_execute_on_refuses_writes(bad):
    text = BODY + qb.render(qb.QueueState("Queued", "devin", execute_on=bad))
    assert qb.parse(text).execute_on == bad
    with pytest.raises(qb.TransitionError, match="malformed Execute-On"):
        qb.apply(text, "Approved", "robert-claude", NOW)
