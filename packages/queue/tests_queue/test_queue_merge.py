"""queue_merge.merge_directive - the reconcile conflict rule for one directive
file whose two sides diverged: C's body wins, the queue block merges as the
sorted union of both status logs, and the table fields come from the side whose
last log line sorts later (tie: C). Pure strings in, string-or-None out.
"""

from directive_queue_mcp import queue_block as qb
from directive_queue_mcp import queue_merge

BODY_C = "# Demo Directive\n\n## Scope\n\nDo the canonical thing.\n"
BODY_O = "# Demo Directive\n\n## Scope\n\nDo the OTHER thing - diverged body.\n"


def directive(body: str, state: qb.QueueState) -> str:
    """A canonical-shaped directive file: body, then the rendered queue block."""
    return body + "\n" + qb.render(state) + "\n"


def lines(*entries: str) -> tuple[str, ...]:
    return entries


# --- the happy path ---------------------------------------------------------


def test_identical_inputs_return_the_input_unchanged():
    state = qb.QueueState("Queued", "devin", "directive/demo", "main",
                          lines("2026-10-04 10:00 · robert-claude-laptop · none → Queued"))
    text = directive(BODY_C, state)
    assert queue_merge.merge_directive(text, text) == text


def test_differing_body_keeps_cs_body_byte_for_byte():
    state = qb.QueueState("Queued", "devin", "directive/demo", "main",
                          lines("2026-10-04 10:00 · robert-claude-laptop · none → Queued"))
    out = queue_merge.merge_directive(directive(BODY_C, state), directive(BODY_O, state))
    assert out is not None
    assert out.split(qb.START)[0] == BODY_C + "\n"


def test_diverged_logs_merge_sorted_and_deduplicated():
    c_state = qb.QueueState("Queued", "devin", log=lines(
        "2026-10-04 10:00 · a · none → Queued",
        "2026-10-04 10:30 · a · Queued → Approved",
    ))
    o_state = qb.QueueState("Approved", "devin", log=lines(
        "2026-10-04 10:00 · a · none → Queued",   # shared line: lands once
        "2026-10-04 10:15 · b · Queued → Blocked",
    ))
    out = queue_merge.merge_directive(directive(BODY_C, c_state), directive(BODY_O, o_state))
    assert qb.parse(out).log == (
        "2026-10-04 10:00 · a · none → Queued",
        "2026-10-04 10:15 · b · Queued → Blocked",
        "2026-10-04 10:30 · a · Queued → Approved",
    )


def test_later_last_log_line_wins_the_table_fields():
    c_state = qb.QueueState("Queued", "claude", "directive/c", "main", lines(
        "2026-10-04 10:00 · a · none → Queued",
    ))
    o_state = qb.QueueState("In progress", "devin", "directive/o", "main", lines(
        "2026-10-04 09:00 · b · none → Queued",
        "2026-10-04 11:00 · b · Approved → In progress",
    ))
    out = queue_merge.merge_directive(directive(BODY_C, c_state), directive(BODY_O, o_state))
    state = qb.parse(out)
    assert state.status == "In progress"
    assert state.assigned_to == "devin"
    assert state.branch == "directive/o"


def test_earlier_last_log_line_keeps_cs_table_fields():
    c_state = qb.QueueState("Review", "devin", "directive/c", "main", lines(
        "2026-10-04 12:00 · a · In progress → Review",
    ))
    o_state = qb.QueueState("Queued", "claude", "directive/o", "main", lines(
        "2026-10-04 10:00 · b · none → Queued",
    ))
    out = queue_merge.merge_directive(directive(BODY_C, c_state), directive(BODY_O, o_state))
    state = qb.parse(out)
    assert state.status == "Review"
    assert state.assigned_to == "devin"
    assert state.branch == "directive/c"


def test_a_tie_on_the_last_log_line_gives_cs_table_fields():
    last = "2026-10-04 10:00 · a · none → Queued"
    c_state = qb.QueueState("Queued", "claude", "directive/c", "main", lines(last))
    o_state = qb.QueueState("Queued", "devin", "directive/o", "main", lines(last))
    out = queue_merge.merge_directive(directive(BODY_C, c_state), directive(BODY_O, o_state))
    state = qb.parse(out)
    assert state.assigned_to == "claude"
    assert state.branch == "directive/c"


def test_both_logs_empty_gives_cs_table_fields():
    c_state = qb.QueueState("Draft", "claude")
    o_state = qb.QueueState("Draft", "devin")
    out = queue_merge.merge_directive(directive(BODY_C, c_state), directive(BODY_O, o_state))
    assert qb.parse(out).assigned_to == "claude"


def test_an_other_side_line_older_than_cs_last_is_still_kept():
    c_state = qb.QueueState("In progress", "devin", log=lines(
        "2026-10-04 10:00 · a · none → Queued",
        "2026-10-04 12:00 · a · Approved → In progress",
    ))
    o_state = qb.QueueState("Blocked", "devin", log=lines(
        "2026-10-04 11:00 · b · In progress → Blocked",   # older than C's last, still kept
    ))
    out = queue_merge.merge_directive(directive(BODY_C, c_state), directive(BODY_O, o_state))
    state = qb.parse(out)
    assert "2026-10-04 11:00 · b · In progress → Blocked" in state.log
    assert len(state.log) == 3
    # C still wins the fields: its last line sorts later.
    assert state.status == "In progress"


# --- the 2026-10-04 shape ----------------------------------------------------
#
# The add/add conflict that motivated the rule: the same directive on both
# remotes, bodies diverged, one side logged `Approved -> Blocked`, the other
# `Blocked -> Queued -> Approved -> In progress`.

C_20261004 = qb.QueueState("Blocked", "devin-tower", "directive/demo", "main", lines(
    "2026-10-04 19:47 · robert-claude-laptop · none → Queued",
    "2026-10-04 19:48 · robert-claude-laptop · Queued → Approved",
    "2026-10-04 20:10 · dispatcher · Approved → Blocked — dispatch refused",
))
O_20261004 = qb.QueueState("In progress", "devin-tower", "directive/demo", "main", lines(
    "2026-10-04 19:47 · robert-claude-laptop · none → Queued",
    "2026-10-04 20:30 · robert-claude-laptop · Blocked → Queued",
    "2026-10-04 20:31 · robert-claude-laptop · Queued → Approved",
    "2026-10-04 20:35 · dispatcher · Approved → In progress — dispatched",
))


def test_the_2026_10_04_conflict_merges_to_union_later_status_and_cs_body():
    out = queue_merge.merge_directive(directive(BODY_C, C_20261004), directive(BODY_O, O_20261004))
    assert out is not None
    assert out.split(qb.START)[0] == BODY_C + "\n"
    state = qb.parse(out)
    # All six distinct lines survive, sorted; the shared none -> Queued lands once.
    assert state.log == (
        "2026-10-04 19:47 · robert-claude-laptop · none → Queued",
        "2026-10-04 19:48 · robert-claude-laptop · Queued → Approved",
        "2026-10-04 20:10 · dispatcher · Approved → Blocked — dispatch refused",
        "2026-10-04 20:30 · robert-claude-laptop · Blocked → Queued",
        "2026-10-04 20:31 · robert-claude-laptop · Queued → Approved",
        "2026-10-04 20:35 · dispatcher · Approved → In progress — dispatched",
    )
    assert state.status == "In progress"


# --- refusals: None, never a guess -------------------------------------------


def test_no_queue_block_on_either_side_returns_none():
    assert queue_merge.merge_directive(BODY_C, BODY_O) is None


def test_no_queue_block_on_c_returns_none():
    assert queue_merge.merge_directive(BODY_C, directive(BODY_O, C_20261004)) is None


def test_no_queue_block_on_other_returns_none():
    assert queue_merge.merge_directive(directive(BODY_C, C_20261004), BODY_O) is None


def test_garbage_input_returns_none_and_never_raises():
    for garbage in ("", "not a directive", "<!-- queue:start -->", "\x00\xff\n\r\n"):
        assert queue_merge.merge_directive(garbage, garbage) is None
        assert queue_merge.merge_directive(directive(BODY_C, C_20261004), garbage) is None
        assert queue_merge.merge_directive(garbage, directive(BODY_O, O_20261004)) is None


def test_a_corrupt_block_splice_refuses_returns_none():
    # guard_span refuses a located block that swallowed real document structure
    # (more than one heading line inside the markers); the merge aborts instead
    # of writing it back.
    corrupt = (BODY_C + "\n" + qb.START + "\n## Queue\n\n## Second heading\n\n"
               "**Status log**\n- 2026-10-04 10:00 · a · none → Queued\n" + qb.END + "\n")
    assert qb.parse(corrupt) is not None
    assert queue_merge.merge_directive(corrupt, directive(BODY_O, O_20261004)) is None


# --- line endings and idempotence --------------------------------------------


def test_crlf_input_produces_a_crlf_result():
    c_crlf = directive(BODY_C, C_20261004).replace("\n", "\r\n")
    o_crlf = directive(BODY_O, O_20261004)
    out = queue_merge.merge_directive(c_crlf, o_crlf)
    assert out is not None
    assert "\r\n" in out
    assert out.replace("\r\n", "\n") == queue_merge.merge_directive(
        c_crlf.replace("\r\n", "\n"), o_crlf)


def test_lf_input_produces_an_lf_result_even_when_other_is_crlf():
    out = queue_merge.merge_directive(
        directive(BODY_C, C_20261004), directive(BODY_O, O_20261004).replace("\n", "\r\n"))
    assert out is not None
    assert "\r\n" not in out


def test_merging_is_idempotent():
    c_text = directive(BODY_C, C_20261004)
    o_text = directive(BODY_O, O_20261004)
    once = queue_merge.merge_directive(c_text, o_text)
    assert queue_merge.merge_directive(once, o_text) == once
    # And C's side of a second conflict (the merged file vs C again) is stable too.
    assert queue_merge.merge_directive(once, c_text) == once
