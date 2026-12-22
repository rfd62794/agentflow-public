"""Adaptive per-model output/time limits: the pure classifier, store and AIMD update."""

import json
import socket
import urllib.error
from datetime import datetime, timedelta, timezone

import pytest

from agentflow_free import model_limits

NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
KEY = "openrouter|test/model:free|review"


class FakeRng:
    def __init__(self, values):
        self.values = list(values)

    def uniform(self, low, high):
        assert (low, high) == (0.75, 1.25)
        return self.values.pop(0) if self.values else 1.0


def outcome(kind="ok", tokens=1500, seconds=10.0, reasoning=False, retry_after=None):
    return model_limits.Outcome(kind=kind, completion_tokens=tokens, seconds=seconds,
                                reasoning_present=reasoning, retry_after=retry_after)


def response(content="answer", finish="stop", reasoning=None, completion_tokens=25):
    message = {"content": content}
    if reasoning is not None:
        message["reasoning"] = reasoning
    return {"choices": [{"message": message, "finish_reason": finish}],
            "usage": {"completion_tokens": completion_tokens}}


def entry(**over):
    base = model_limits.default_entry()
    base.update(over)
    return base


def test_classify_stop_with_real_content_is_ok():
    out = model_limits.classify(response("answer", "stop"), 200, 3.5, False)
    assert out.kind == "ok"
    assert out.completion_tokens == 25
    assert out.seconds == 3.5
    assert out.reasoning_present is False


def test_classify_length_is_truncated_even_with_content():
    out = model_limits.classify(response("partial", "length"), 200, 4, False)
    assert out.kind == "truncated"


def test_classify_null_content_with_reasoning_is_null_content():
    out = model_limits.classify(response(None, "stop", reasoning="hidden"), 200, 4, False)
    assert out.kind == "null_content"
    assert out.reasoning_present is True


def test_classify_blank_content_without_reasoning_is_empty():
    assert model_limits.classify(response("  \n", "stop"), 200, 4, False).kind == "empty"
    assert model_limits.classify(response(None, "stop"), 200, 4, False).kind == "empty"


def test_classify_429_carries_retry_after_and_503_is_unavailable():
    payload = {"headers": {"Retry-After": "25"}}
    out = model_limits.classify(payload, 429, 1.0, False)
    assert out.kind == "rate_limited"
    assert out.retry_after == 25.0
    assert model_limits.classify({}, 503, 1.0, False).kind == "unavailable"


def test_classify_unknown_finish_reason_and_malformed_payload_are_error():
    assert model_limits.classify(response("answer", "unknown"), 200, 1, False).kind == "error"
    assert model_limits.classify({"unexpected": True}, 200, 1, False).kind == "error"
    assert model_limits.classify(None, 200, 1, False).kind == "error"


def test_classify_timed_out_wins_over_everything_else():
    out = model_limits.classify(response(), 200, 60, True)
    assert out.kind == "timeout"


def test_truncation_raises_by_one_half_to_the_catalog_cap():
    current = entry(max_tokens=1400)
    first = model_limits.next_limits(current, outcome("truncated"), {}, now=NOW)
    assert first["max_tokens"] == 2100
    second = model_limits.next_limits(first, outcome("truncated"), {}, now=NOW)
    assert second["max_tokens"] == 3150
    capped = model_limits.next_limits(second, outcome("truncated"),
                                    {"max_output": 4000}, now=NOW)
    assert capped["max_tokens"] == 4000
    at_cap = model_limits.next_limits(capped, outcome("truncated"),
                                      {"max_output": 4000}, now=NOW)
    assert at_cap["max_tokens"] == 4000
    assert at_cap["reasoning_model"] is True


def test_truncation_never_raises_past_the_hard_ceiling():
    current = entry(max_tokens=12000)
    raised = model_limits.next_limits(current, outcome("truncated"), {}, now=NOW)
    assert raised["max_tokens"] == model_limits.HARD_CEILING
    again = model_limits.next_limits(raised, outcome("truncated"), {}, now=NOW)
    assert again["max_tokens"] == model_limits.HARD_CEILING


def test_reasoning_effort_steps_one_level_lower_when_the_catalog_supports_it():
    caps = {"reasoning_effort_levels": ["low", "medium", "high"]}
    first = model_limits.next_limits(entry(), outcome("truncated"), caps, now=NOW)
    assert first["reasoning_effort"] == "medium"
    second = model_limits.next_limits(first, outcome("truncated"), caps, now=NOW)
    assert second["reasoning_effort"] == "low"
    third = model_limits.next_limits(second, outcome("truncated"), caps, now=NOW)
    assert third["reasoning_effort"] == "low"


def test_twenty_underused_ok_calls_lower_max_tokens_to_a_floor():
    current = entry(max_tokens=2000)
    for _ in range(19):
        current = model_limits.next_limits(current, outcome(tokens=100), {}, now=NOW)
        assert current["max_tokens"] == 2000
    current = model_limits.next_limits(current, outcome(tokens=100), {}, now=NOW)
    assert current["max_tokens"] == 1600
    for _ in range(20 * 20):
        current = model_limits.next_limits(current, outcome(tokens=100), {}, now=NOW)
    assert current["max_tokens"] == model_limits.FLOOR


def test_a_non_ok_outcome_resets_the_underuse_streak():
    current = entry(max_tokens=2000)
    for _ in range(19):
        current = model_limits.next_limits(current, outcome(tokens=100), {}, now=NOW)
    current = model_limits.next_limits(current, outcome("empty", tokens=0), {}, now=NOW)
    for _ in range(19):
        current = model_limits.next_limits(current, outcome(tokens=100), {}, now=NOW)
    assert current["max_tokens"] == 2000


def test_timeout_follows_ok_p95_times_two_inside_the_clamp():
    current = entry()
    for seconds in (10, 20, 30, 40):
        current = model_limits.next_limits(current, outcome(seconds=seconds), {}, now=NOW)
    assert current["timeout_s"] == 60
    current = model_limits.next_limits(current, outcome(seconds=50), {}, now=NOW)
    assert current["timeout_s"] == pytest.approx(96)
    current = model_limits.next_limits(current, outcome("timeout", tokens=0, seconds=96), {}, now=NOW)
    assert current["timeout_s"] == pytest.approx(144)
    for _ in range(4):
        current = model_limits.next_limits(current, outcome("timeout", tokens=0, seconds=144), {}, now=NOW)
    assert current["timeout_s"] == 300


def test_timeouts_and_errors_do_not_feed_the_ok_seconds_percentile():
    current = entry()
    for seconds in (10, 10, 10, 10, 10):
        current = model_limits.next_limits(current, outcome(seconds=seconds), {}, now=NOW)
    assert current["p95_s"] == pytest.approx(10)
    current = model_limits.next_limits(current, outcome("timeout", tokens=0, seconds=200), {}, now=NOW)
    current = model_limits.next_limits(current, outcome("error", tokens=0, seconds=200), {}, now=NOW)
    assert current["p95_s"] == pytest.approx(10)


def test_rate_limit_backoff_grows_with_jitter_and_uses_a_larger_retry_after():
    current = entry()
    rng = FakeRng([1.0, 1.0, 1.0])
    first = model_limits.next_limits(current, outcome("rate_limited"), {}, rng=rng, now=NOW)
    until = datetime.fromisoformat(first["backoff_until"])
    assert until - NOW == timedelta(seconds=5)
    second = model_limits.next_limits(first, outcome("rate_limited"), {}, rng=rng, now=NOW)
    until = datetime.fromisoformat(second["backoff_until"])
    assert until - NOW == timedelta(seconds=10)
    third = model_limits.next_limits(second, outcome("rate_limited"), {}, rng=rng, now=NOW)
    until = datetime.fromisoformat(third["backoff_until"])
    assert until - NOW == timedelta(seconds=20)
    retry = model_limits.next_limits(entry(), outcome("rate_limited", retry_after=25), {},
                                     rng=FakeRng([1.0]), now=NOW)
    until = datetime.fromisoformat(retry["backoff_until"])
    assert until - NOW == timedelta(seconds=25)


def test_rate_limits_learn_a_min_interval_and_clean_calls_cool_it():
    current = entry()
    for _ in range(3):
        current = model_limits.next_limits(current, outcome("rate_limited"), {},
                                           rng=FakeRng([1.0]), now=NOW)
    assert current["min_interval_s"] == 5
    for _ in range(3):
        current = model_limits.next_limits(current, outcome("rate_limited"), {},
                                           rng=FakeRng([1.0]), now=NOW)
    assert current["min_interval_s"] == pytest.approx(7.5)
    current["min_interval_s"] = 10
    for _ in range(20):
        current = model_limits.next_limits(current, outcome(), {}, now=NOW)
    assert current["min_interval_s"] == pytest.approx(8.0)


def test_an_ok_resets_the_consecutive_rate_limit_count():
    current = entry()
    for _ in range(2):
        current = model_limits.next_limits(current, outcome("rate_limited"), {},
                                           rng=FakeRng([1.0]), now=NOW)
    current = model_limits.next_limits(current, outcome(), {}, now=NOW)
    for _ in range(2):
        current = model_limits.next_limits(current, outcome("rate_limited"), {},
                                           rng=FakeRng([1.0]), now=NOW)
    assert current["min_interval_s"] == 0
    current = model_limits.next_limits(current, outcome("rate_limited"), {},
                                       rng=FakeRng([1.0]), now=NOW)
    assert current["min_interval_s"] == 5


def test_counters_and_percentiles_update_and_keep_the_newest_fifty_samples():
    current = entry()
    for index in range(60):
        current = model_limits.next_limits(
            current, outcome(tokens=index + 1000, seconds=float(index + 1)), {}, now=NOW)
    assert current["calls"] == 60
    assert len(current["_token_samples"]) == 50
    assert len(current["_second_samples"]) == 50
    assert current["_token_samples"][0] == 1010
    assert current["last_update"]


def test_a_corrupt_store_reads_as_empty(tmp_path):
    folder = tmp_path / "free"
    folder.mkdir()
    (folder / "model_limits.json").write_text("not json", encoding="utf-8")
    assert model_limits.load_store(tmp_path) == {}
    (folder / "model_limits.json").write_text(json.dumps(["not", "a", "dict"]), encoding="utf-8")
    assert model_limits.load_store(tmp_path) == {}


def test_record_writes_the_store_atomically_and_appends_a_fixed_reason_ledger_row(tmp_path):
    updated = model_limits.record(tmp_path, KEY, entry(max_tokens=1400), outcome("truncated"),
                                  {}, now=NOW)
    assert updated["max_tokens"] == 2100
    stored = model_limits.load_store(tmp_path)[KEY]
    assert stored["max_tokens"] == 2100
    rows = [json.loads(line) for line in
            (tmp_path / "free" / "model_limits.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1
    assert rows[0]["key"] == KEY
    assert rows[0]["field"] == "max_tokens"
    assert rows[0]["from"] == 1400
    assert rows[0]["to"] == 2100
    assert rows[0]["reason"] == "truncated"
    assert rows[0]["reason"] in model_limits.LEDGER_REASONS


def test_a_pinned_max_tokens_never_changes_but_counters_and_a_pinned_ledger_row_do(tmp_path):
    updated = model_limits.record(tmp_path, KEY, entry(max_tokens=1400), outcome("truncated"),
                                  {}, pins={"max_tokens": 1500}, now=NOW)
    assert updated["max_tokens"] == 1500
    assert updated["calls"] == 1
    rows = [json.loads(line) for line in
            (tmp_path / "free" / "model_limits.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1
    assert rows[0]["field"] == "max_tokens" and rows[0]["reason"] == "pinned"


def test_pins_for_reads_the_nested_owner_table_defensively():
    lane = {"limits": {"models": {"test/model:free": {"max_tokens": 3000, "timeout_s": 90}}}}
    assert model_limits.pins_for(lane, "test/model:free") == {"max_tokens": 3000, "timeout_s": 90}
    assert model_limits.pins_for({"limits": {"models": "bad"}}, "m") == {}
    assert model_limits.pins_for({"limits": None}, "m") == {}


def test_timeout_exception_shapes_the_caller_must_recognise():
    assert model_limits.is_timeout_exc(TimeoutError())
    assert model_limits.is_timeout_exc(socket.timeout())
    assert model_limits.is_timeout_exc(urllib.error.URLError(socket.timeout()))
    assert not model_limits.is_timeout_exc(urllib.error.URLError("down"))


def test_backoff_caps_at_900_seconds_and_jitter_comes_from_the_injected_rng():
    current = entry(_backoff_step=20)
    out = model_limits.next_limits(current, outcome("unavailable"), {},
                                   rng=FakeRng([1.25]), now=NOW)
    assert datetime.fromisoformat(out["backoff_until"]) - NOW == timedelta(seconds=900)
    low = model_limits.next_limits(entry(), outcome("unavailable"), {},
                                   rng=FakeRng([0.75]), now=NOW)
    assert datetime.fromisoformat(low["backoff_until"]) - NOW == timedelta(seconds=3.75)
    assert low["calls"] == 1


def test_an_ok_resets_the_backoff_step_but_another_failure_leaves_it():
    current = entry()
    for _ in range(3):
        current = model_limits.next_limits(current, outcome("rate_limited"), {},
                                           rng=FakeRng([1.0]), now=NOW)
    assert current["_backoff_step"] == 3
    current = model_limits.next_limits(current, outcome("timeout", tokens=0), {}, now=NOW)
    assert current["_backoff_step"] == 3 and current["_rate_limited_streak"] == 3
    current = model_limits.next_limits(current, outcome(), {}, now=NOW)
    assert current["_backoff_step"] == 0 and current["_rate_limited_streak"] == 0


def test_min_interval_is_capped_at_120_seconds():
    current = entry(min_interval_s=100, _rate_limited_streak=2)
    out = model_limits.next_limits(current, outcome("rate_limited"), {},
                                   rng=FakeRng([1.0]), now=NOW)
    assert out["min_interval_s"] == 120


def test_cooling_never_goes_below_zero():
    current = entry()
    for _ in range(20):
        current = model_limits.next_limits(current, outcome(), {}, now=NOW)
    assert current["min_interval_s"] == 0


def test_null_content_with_reasoning_raises_like_truncation():
    out = model_limits.next_limits(entry(max_tokens=1400),
                                   outcome("null_content", tokens=1400, reasoning=True),
                                   {}, now=NOW)
    assert out["max_tokens"] == 2100
    assert out["reasoning_model"] is True
    assert out["null_content"] == 1


def test_an_empty_outcome_counts_but_never_raises_the_cap():
    out = model_limits.next_limits(entry(max_tokens=1400), outcome("empty", tokens=0), {}, now=NOW)
    assert out["max_tokens"] == 1400 and out["empties"] == 1


def test_a_pinned_timeout_wins_and_a_pinned_underuse_never_lowers(tmp_path):
    current = entry(max_tokens=2000, timeout_s=90)
    for _ in range(20):
        current = model_limits.record(tmp_path, KEY, current, outcome(tokens=10, seconds=1.0),
                                      {}, pins={"max_tokens": 2000, "timeout_s": 90}, now=NOW)
    assert current["max_tokens"] == 2000 and current["timeout_s"] == 90
    assert current["calls"] == 20
    rows = [json.loads(line) for line in
            (tmp_path / "free" / "model_limits.jsonl").read_text(encoding="utf-8").splitlines()]
    assert {row["reason"] for row in rows} == {"pinned"}
    assert {row["field"] for row in rows} == {"max_tokens", "timeout_s"}


def test_every_ledger_line_uses_a_fixed_reason_and_no_provider_text(tmp_path):
    current = entry(max_tokens=2000)
    for result in (outcome("truncated"), outcome("timeout", tokens=0),
                   outcome("rate_limited", tokens=0)):
        current = model_limits.record(tmp_path, KEY, current, result, {},
                                      rng=FakeRng([1.0]), now=NOW)
    rows = [json.loads(line) for line in
            (tmp_path / "free" / "model_limits.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [row["reason"] for row in rows] == ["truncated", "timeout"]
    assert all(set(row) == {"at", "key", "field", "from", "to", "reason"} for row in rows)
    assert all(row["reason"] in model_limits.LEDGER_REASONS for row in rows)


def test_a_store_that_cannot_be_written_never_raises_into_the_caller(tmp_path):
    blocker = tmp_path / "state"
    blocker.write_text("a file, not a directory", encoding="utf-8")
    updated = model_limits.record(blocker, KEY, entry(), outcome(), {}, now=NOW)
    assert updated["calls"] == 1


def test_an_error_outcome_bumps_the_errors_counter():
    out = model_limits.next_limits(entry(), outcome("error", tokens=0), {}, now=NOW)
    assert out["errors"] == 1 and out["calls"] == 1
    assert model_limits.next_limits(out, outcome(), {}, now=NOW)["errors"] == 1


def test_stored_values_are_clamped_and_samples_filtered_on_read():
    raw = {"max_tokens": 10 ** 9, "timeout_s": 5000, "min_interval_s": 999,
           "_token_samples": ["x", None, 5, True, float("inf"), 7],
           "_second_samples": [1.5, "y"]}
    out = model_limits.next_limits(raw, outcome("empty", tokens=0), {}, now=NOW)
    assert out["max_tokens"] == model_limits.HARD_CEILING
    assert out["timeout_s"] == 300 and out["min_interval_s"] == 120
    assert out["_token_samples"] == [5, 7, 0]
    assert out["_second_samples"] == [1.5]
    low = model_limits.next_limits({"max_tokens": 5, "timeout_s": 1}, outcome("empty", tokens=0),
                                   {}, now=NOW)
    assert low["max_tokens"] == model_limits.FLOOR and low["timeout_s"] == 20


def test_concurrent_writers_do_not_lose_updates(tmp_path):
    import subprocess
    import sys
    code = (
        "import sys\n"
        "from agentflow_free import model_limits as m\n"
        "for _ in range(15):\n"
        "    m.record(sys.argv[1], 'k|m|w', m.default_entry(), m.Outcome('ok', 10, 1.0), {})\n")
    procs = [subprocess.Popen([sys.executable, "-c", code, str(tmp_path)]) for _ in range(4)]
    assert [p.wait(timeout=120) for p in procs] == [0, 0, 0, 0]
    assert model_limits.load_store(tmp_path)["k|m|w"]["calls"] == 60
    assert not (tmp_path / "free" / model_limits.LOCK_FILE).exists()


def test_a_failed_replace_leaves_no_tmp_file_and_a_flaky_one_is_retried(tmp_path, monkeypatch):
    real = model_limits.os.replace

    def always_fail(src, dst):
        raise PermissionError("held")

    monkeypatch.setattr(model_limits.os, "replace", always_fail)
    monkeypatch.setattr(model_limits.time, "sleep", lambda s: None)
    with pytest.raises(OSError):
        model_limits.save_store(tmp_path, {"a": {}})
    assert list((tmp_path / "free").glob("*.tmp")) == []

    calls = {"n": 0}

    def flaky(src, dst):
        calls["n"] += 1
        if calls["n"] < 3:
            raise PermissionError("held")
        return real(src, dst)

    monkeypatch.setattr(model_limits.os, "replace", flaky)
    model_limits.save_store(tmp_path, {"a": {}})
    assert calls["n"] == 3
    assert list((tmp_path / "free").glob("*.tmp")) == []
    assert model_limits.load_store(tmp_path) == {"a": {}}
