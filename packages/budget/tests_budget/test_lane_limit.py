"""Lane limit classifier (LIM-1): pure, `now` injected.

The `fixtures/lane_limit/*.txt` files are the error block copied byte-for-byte
from real Tower dispatch logs (trace ids zeroed). No real Claude dispatch log
carrying a limit was found, so every Claude fixture here is synthetic and says
so in its test name. REAL_CLAUDE_TEXT is the provider's own sentence as seen on
2026-11-30 (API error, type rate_limit, HTTP 429); how a dispatch log wraps it
is still the synthetic part.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agentflow_budget import lane_limit
from agentflow_budget.lane_limit import classify_spawn_death

FIXTURES = Path(__file__).parent / "fixtures" / "lane_limit"
EST = timezone(timedelta(hours=-5))
EDT = timezone(timedelta(hours=-4))


def real(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def devin_error(message: str, kind: str = "unavailable") -> str:
    return (f"Error: Agent error: {message}: {{\n"
            f'  "cognition.ai/errorKind": "{kind}",\n'
            f'  "cognition.ai/retryable": true\n}}\n')


FREE = "Reached free model rate limit. Your limit will reset"


@pytest.mark.parametrize("name, now, reset, source", [
    # 2026-11-24 17:46 local death
    ("devin_free_9min.txt", datetime(2026, 11, 24, 17, 46, 0, tzinfo=EST),
     datetime(2026, 11, 24, 17, 56, tzinfo=EST), "absolute"),
    # 19:32 death (its .exit.json says 19:32:20)
    ("devin_free_2min.txt", datetime(2026, 11, 24, 19, 32, 20, tzinfo=EST),
     datetime(2026, 11, 24, 19, 36, tzinfo=EST), "absolute"),
    ("devin_free_50s.txt", datetime(2026, 11, 24, 21, 35, 20, tzinfo=EST),
     datetime(2026, 11, 24, 21, 36, tzinfo=EST), "absolute"),
    ("devin_free_3h12m.txt", datetime(2026, 11, 25, 6, 49, 0, tzinfo=EST),
     datetime(2026, 11, 25, 10, 1, tzinfo=EST), "absolute"),
    ("devin_free_trace_id.txt", datetime(2026, 10, 15, 20, 3, 36, tzinfo=EDT),
     datetime(2026, 10, 15, 22, 1, tzinfo=EDT), "absolute"),
])
def test_real_strings_table(name, now, reset, source):
    event = classify_spawn_death(real(name), now)
    assert (event.provider, event.kind) == ("devin", "free_model_rate_limit")
    assert event.reset_at == reset and event.reset_source == source
    assert event.reset_at.utcoffset() == now.utcoffset()      # converted to local


NOW = datetime(2026, 11, 25, 10, 0, 0, tzinfo=EST)            # 15:00 UTC


def test_agent_prose_before_the_error_block_still_classifies():
    text = "Let me read the file.\n" * 300 + real("devin_free_2min.txt")
    assert classify_spawn_death(text, NOW).kind == "free_model_rate_limit"


def test_transport_noise_and_crlf_after_the_block_still_classify():
    text = real("devin_free_9min.txt") + "\nsse stream error: reset\n\n"
    assert classify_spawn_death(text.replace("\n", "\r\n"), NOW) is not None


def test_prose_slack_rate_limit_is_none():
    for text in (
        "I hit Slack's rate limit on the third call, so I added a retry.",
        "Done. The quota exceeded path now returns 429 (rate limit).",
        "Error: Agent error: Reached free model rate limit.",            # no structure
    ):
        assert classify_spawn_death(text, NOW) is None


def test_quoted_sentence_without_the_structured_tail_is_none():
    quoted = ("Report. The five deaths said: Reached free model rate limit. "
              "Your limit will reset in 3 hours (at 18:00 UTC).\n")
    assert classify_spawn_death(quoted, NOW) is None


def test_quoted_block_followed_by_report_prose_is_none():
    text = real("devin_free_3h12m.txt") + "That was the old death; it is fixed now.\n"
    assert classify_spawn_death(text, NOW) is None


def test_indented_or_quoted_error_line_is_none():
    text = "".join("> " + line for line in real("devin_free_9min.txt").splitlines(True))
    assert classify_spawn_death(text, NOW) is None


def test_non_limit_agent_errors_are_none():
    assert classify_spawn_death(real("devin_capacity_not_a_limit.txt"), NOW) is None
    assert classify_spawn_death(
        devin_error("Connection error, send a message to continue retrying"), NOW) is None
    assert classify_spawn_death(
        devin_error("Slack rate limit hit", kind="internal"), NOW) is None
    bare = "Error: Agent error: Reached free model rate limit.: {\n}\n"
    assert classify_spawn_death(bare, NOW) is None


@pytest.mark.parametrize("message, kind, expected", [
    ("Your rate limit was reached", "rate_limited", "rate_limit"),
    ("Monthly quota is used up", "resource_exhausted", "quota"),
])
def test_conservative_limit_family(message, kind, expected):
    assert classify_spawn_death(devin_error(message, kind), NOW).kind == expected


def test_absolute_only():
    event = classify_spawn_death(devin_error(f"{FREE} (at 16:30 UTC)."), NOW)
    assert event.reset_source == "absolute"
    assert event.reset_at == datetime(2026, 11, 25, 11, 30, tzinfo=EST)


def test_absolute_without_a_date_rolls_to_the_next_day():
    now = datetime(2026, 11, 25, 18, 50, tzinfo=EST)          # 23:50 UTC
    event = classify_spawn_death(devin_error(f"{FREE} (at 00:20 UTC)."), now)
    assert event.reset_at == datetime(2026, 11, 25, 19, 20, tzinfo=EST)


def test_absolute_in_the_current_minute_is_not_rolled_a_day():
    now = NOW.replace(second=40)
    event = classify_spawn_death(devin_error(f"{FREE} (at 15:00 UTC)."), now)
    assert event.reset_at <= now


def test_relative_only():
    event = classify_spawn_death(devin_error(f"{FREE} in 1 hour 27 minutes."), NOW)
    assert event.reset_source == "relative"
    assert event.reset_at == NOW + timedelta(hours=1, minutes=27)


def test_disagreement_over_five_minutes_takes_the_relative():
    text = devin_error(f"{FREE} in 10 minutes (at 18:00 UTC).")
    event = classify_spawn_death(text, NOW)
    assert event.reset_source == "relative"
    assert event.reset_at == NOW + timedelta(minutes=10)


@pytest.mark.parametrize("tail", [" soon.", " at 3pm EST.", " (at 99:99 UTC).",
                                  " in a while.", " (at 15:00 CET)."])
def test_unparseable_reset_is_bounded_default(tail):
    event = classify_spawn_death(devin_error(FREE + tail), NOW)
    assert event.reset_at is None and event.reset_source == "default"


def test_parsed_reset_is_clamped_to_the_cap():
    text = devin_error(f"{FREE} in 900000 hours.")
    assert classify_spawn_death(text, NOW).reset_at == NOW + timedelta(minutes=360)
    assert classify_spawn_death(text, NOW, cap_min=60).reset_at == NOW + timedelta(minutes=60)


CLAUDE_LINE = "You've hit your session limit · resets 2:20pm (America/New_York)"


def test_claude_hit_line_synthetic():
    event = classify_spawn_death(f"Working on it.\n{CLAUDE_LINE}\n", NOW)
    assert (event.provider, event.kind) == ("claude", "session")
    assert event.reset_source == "provider"
    assert event.reset_at == datetime(2026, 11, 25, 14, 20, tzinfo=EST)


def test_claude_session_json_rate_limit_synthetic():
    line = json.dumps({"type": "assistant", "error": "rate_limit",
                       "message": {"content": [{"type": "text", "text": CLAUDE_LINE}]}})
    event = classify_spawn_death(line + "\n", NOW)
    assert (event.provider, event.kind, event.reset_source) == ("claude", "session", "provider")


def test_claude_session_json_without_text_takes_the_default_synthetic():
    event = classify_spawn_death(json.dumps({"error": "rate_limit"}), NOW)
    assert (event.provider, event.kind) == ("claude", "rate_limit")
    assert event.reset_at is None and event.reset_source == "default"


REAL_CLAUDE_TEXT = "You've hit your 5-hour limit · resets 2:30pm (America/New_York)"


@pytest.mark.parametrize("text", [
    REAL_CLAUDE_TEXT + "\n",
    json.dumps({"type": "assistant", "error": "rate_limit", "isApiErrorMessage": True,
                "message": {"content": [{"type": "text", "text": REAL_CLAUDE_TEXT}]}}),
], ids=["bare-line", "session-json"])
def test_claude_real_five_hour_text_synthetic_log_shape(text):
    event = classify_spawn_death(text, NOW)
    assert (event.provider, event.kind, event.reset_source) == ("claude", "5-hour", "provider")
    assert event.reset_at == datetime(2026, 11, 25, 14, 30, tzinfo=EST)
    assert event.matched == REAL_CLAUDE_TEXT


def test_claude_death_in_the_resets_own_minute_is_not_rolled_a_day_synthetic():
    now = datetime(2026, 11, 25, 14, 30, 20, tzinfo=EST)
    event = classify_spawn_death(REAL_CLAUDE_TEXT, now)
    assert event.reset_at == datetime(2026, 11, 25, 14, 30, tzinfo=EST)


def test_claude_weekly_reset_is_clamped_synthetic():
    text = "You've hit your weekly limit · resets Dec 2, 8am"
    assert classify_spawn_death(text, NOW).reset_at == NOW + timedelta(minutes=360)


@pytest.mark.parametrize("text", [
    f"The log said:\n{CLAUDE_LINE}\nI then retried and it passed.",   # not the end
    f"The user saw \"{CLAUDE_LINE}\"",                                # not line start
    "You've hit your stride.",                                        # no limit
    '{"error": "overloaded"}',
    "{not json",
    "",
])
def test_claude_prose_is_none_synthetic(text):
    assert classify_spawn_death(text, NOW) is None


def test_naive_now_is_read_as_local():
    event = classify_spawn_death(real("devin_free_9min.txt"), datetime(2026, 11, 24, 12, 0))
    assert event.reset_at.tzinfo is not None


def test_limit_patterns_are_untouched():
    from agentflow_budget import devin
    assert "reached free model rate limit" not in devin.LIMIT_PATTERNS
    assert "rate limit" not in devin.LIMIT_PATTERNS
    assert lane_limit.DEFAULT_CAP_MIN == 360
