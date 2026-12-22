"""The shared session brief: the one context the PowerShell CLI and the Telegram thread agree on.

Two Claude Code processes cannot share a session - each appends to its own <id>.jsonl and
concurrent resumes corrupt the thread - so consistency between Robert's CLI work and his
Telegram chat is carried by this file instead: both sides read it before answering and
append to it after.

The cap is the point, not a detail. Tobor's SWARM.md is 6806 chars against a 4000-char
bootstrap limit, so the swarm's own rules land in the truncated tail and never reach it.
A brief is the same shape of artifact, so it drops OLDEST-first, tested, rather than
letting someone else's truncation eat the newest entry.
"""

import sys
from datetime import datetime
from pathlib import Path


from agentflow_loop import brief as sb


def test_missing_file_reads_as_empty(tmp_path):
    # Every turn reads the brief; a first run must not be an error path.
    assert sb.render(tmp_path / "nope.md") == ""


def test_appended_entry_comes_back_in_the_render(tmp_path):
    path = tmp_path / "session.md"
    sb.append(path, "cli", "wrote the audit tests", now=datetime(2026, 9, 20, 17, 45))
    assert "wrote the audit tests" in sb.render(path)


def test_entry_records_which_side_wrote_it(tmp_path):
    path = tmp_path / "session.md"
    sb.append(path, "telegram", "asked about the swarm", now=datetime(2026, 9, 20, 17, 45))
    rendered = sb.render(path)
    assert "telegram" in rendered
    assert "17:45" in rendered


def test_entries_render_oldest_first_so_the_newest_reads_last(tmp_path):
    path = tmp_path / "session.md"
    sb.append(path, "cli", "FIRST", now=datetime(2026, 9, 20, 10, 0))
    sb.append(path, "telegram", "SECOND", now=datetime(2026, 9, 20, 11, 0))
    rendered = sb.render(path)
    assert rendered.index("FIRST") < rendered.index("SECOND")


def test_multiline_text_is_collapsed_to_one_entry(tmp_path):
    # One entry must be one line, or the cap cannot count entries and a pasted
    # traceback would silently push out every other entry.
    path = tmp_path / "session.md"
    sb.append(path, "cli", "line one\nline two\n\nline three", now=datetime(2026, 9, 20, 12, 0))
    assert len([ln for ln in sb.render(path).splitlines() if ln.strip()]) == 1


def test_cap_drops_the_oldest_entries_not_the_newest(tmp_path):
    path = tmp_path / "session.md"
    for i in range(40):
        sb.append(path, "cli", f"entry-{i:02d}", now=datetime(2026, 9, 20, 12, 0))
    rendered = sb.render(path, max_chars=200)
    assert "entry-39" in rendered
    assert "entry-00" not in rendered
    assert len(rendered) <= 200


def test_a_single_oversized_entry_is_truncated_rather_than_dropped(tmp_path):
    # Dropping it would render an empty brief, which reads as "nothing happened".
    path = tmp_path / "session.md"
    sb.append(path, "cli", "X" * 5000, now=datetime(2026, 9, 20, 12, 0))
    rendered = sb.render(path, max_chars=200)
    assert 0 < len(rendered) <= 200


def test_unreadable_file_reads_as_empty_instead_of_raising(tmp_path):
    # A corrupt brief must not take the Telegram thread down with it.
    path = tmp_path / "session.md"
    path.mkdir()
    assert sb.render(path) == ""


def test_empty_text_is_not_recorded(tmp_path):
    path = tmp_path / "session.md"
    sb.append(path, "cli", "   ", now=datetime(2026, 9, 20, 12, 0))
    assert sb.render(path) == ""


def test_for_prompt_is_empty_when_there_is_no_brief(tmp_path):
    # No brief must add NOTHING to the prompt - not a header saying there is nothing.
    assert sb.for_prompt(tmp_path / "nope.md") == ""


def test_for_prompt_labels_the_brief_so_the_model_knows_what_it_is(tmp_path):
    path = tmp_path / "session.md"
    sb.append(path, "cli", "wrote the audit tests", now=datetime(2026, 9, 20, 17, 45))
    prompt = sb.for_prompt(path)
    assert "wrote the audit tests" in prompt
    assert "shared session" in prompt.lower()


# --- what a Telegram turn contributes ----------------------------------------------
# Built from text already in hand rather than by asking a model to summarise: the brief
# must not add a second model call (and a cost) to every message Robert sends.


def test_turn_entry_pairs_the_question_with_the_answer():
    entry = sb.turn_entry("should I merge the audit branch?", "Not yet - two tests fail.")
    assert "should I merge the audit branch?" in entry
    assert "Not yet" in entry


def test_turn_entry_stays_within_one_entrys_budget():
    entry = sb.turn_entry("q" * 500, "a" * 5000)
    assert len(entry) <= 400


def test_turn_entry_is_empty_when_there_was_no_answer():
    # A failed turn records nothing: "asked X -> (nothing)" spends the cap to say so.
    assert sb.turn_entry("a question", "") == ""


# --- the SessionStart hook envelope -------------------------------------------------
# A SessionStart hook injects context through hookSpecificOutput.additionalContext;
# text printed bare is not added to the session. Getting this wrong fails silently -
# the hook runs, exits 0, and the brief simply never arrives.


def test_hook_payload_puts_the_brief_where_the_session_will_read_it():
    payload = sb.hook_payload("- [2026-09-20 17:45] cli: wrote the audit tests")
    assert payload["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "wrote the audit tests" in payload["hookSpecificOutput"]["additionalContext"]


def test_hook_payload_is_none_when_there_is_nothing_to_inject():
    # Nothing printed at all, rather than an empty context block: a session should not
    # spend its first tokens being told there is no shared context.
    assert sb.hook_payload("") is None


def test_the_header_names_the_channels_not_one_of_them():
    # The brief is shared by the CLI and every chat channel; naming only Telegram rots
    # the moment another adapter joins.
    assert "chat channels" in sb.HEADER
    assert "telegram" not in sb.HEADER.lower()
