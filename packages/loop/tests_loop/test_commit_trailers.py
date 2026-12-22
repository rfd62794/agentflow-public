"""The commit-trailer library (Commit_And_Timestamp_Standards_Directive):
missing_trailer_message keeps the `MISSING Unsigned-Reason: trailer` marker
the merge-ready regression greps and adds the fix and the allowed reasons;
check_message names each required trailer a commit message lacks. Pure text
checks - no git, no fixtures."""

from agentflow_loop import commit_trailers


def test_missing_trailer_message_keeps_the_marker_and_names_the_fix():
    line = commit_trailers.missing_trailer_message("0123456789abcdef" * 3)
    assert line.startswith("0123456 MISSING Unsigned-Reason: trailer")
    assert "Unsigned-Reason: <reason>; <who approved>" in line
    for reason in commit_trailers.ALLOWED_UNSIGNED_REASONS:
        assert reason in line
    assert "docs/STANDARDS.md" in line


def test_allowed_reasons_are_the_documented_three():
    assert commit_trailers.ALLOWED_UNSIGNED_REASONS == (
        "signing-helper outage",
        "no signing key on this install",
        "automation without a key",
    )


def test_check_message_names_every_missing_trailer():
    missing = commit_trailers.check_message("subject only\n", unsigned=True)
    assert missing == ["Co-Authored-By", "Claude-Session", "Unsigned-Reason"]


def test_check_message_needs_unsigned_reason_only_when_unsigned():
    body = ("subject\n\nCo-Authored-By: Devin <d@d>\n"
            "Claude-Session: https://claude.ai/code/session_x\n")
    assert commit_trailers.check_message(body, unsigned=False) == []
    assert commit_trailers.check_message(body, unsigned=True) == ["Unsigned-Reason"]


def test_check_message_a_full_message_is_clean():
    body = ("subject\n\n"
            "Unsigned-Reason: no signing key on this install; approved robert\n"
            "Co-Authored-By: Devin <d@d>\n"
            "Claude-Session: https://claude.ai/code/session_x\n")
    assert commit_trailers.check_message(body, unsigned=True) == []


def test_check_message_an_empty_trailer_value_still_counts_missing():
    body = "subject\n\nCo-Authored-By:\nClaude-Session: s\n"
    assert commit_trailers.check_message(body, unsigned=False) == ["Co-Authored-By"]
