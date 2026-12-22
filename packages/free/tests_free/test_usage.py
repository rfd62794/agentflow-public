import json
from datetime import datetime

from agentflow_free import usage


def test_record_appends_one_jsonl_line_and_creates_the_folder(tmp_path):
    state = tmp_path / "state"
    event = {"ts": "2026-09-25T10:00:00", "provider": "groq", "model": "m",
             "kind": "ask", "tokens_in": 3, "tokens_out": 7, "ok": True}
    usage.record(state, event)
    usage.record(state, dict(event, tokens_out=9))
    lines = (state / "free" / "usage.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(l)["tokens_out"] for l in lines] == [7, 9]


def test_daily_counts_sums_only_this_provider_on_today(tmp_path):
    state = tmp_path / "state"
    for ev in ({"ts": "2026-09-25T09:00:00", "provider": "groq", "tokens_in": 1, "tokens_out": 2},
               {"ts": "2026-09-25T23:00:00", "provider": "groq", "tokens_in": 3, "tokens_out": 4},
               {"ts": "2026-09-25T10:00:00", "provider": "gemini", "tokens_in": 5, "tokens_out": 6},
               {"ts": "2026-09-24T23:59:59", "provider": "groq", "tokens_in": 7, "tokens_out": 8}):
        usage.record(state, ev)
    assert usage.daily_counts(state, "groq", datetime(2026, 9, 25)) == {
        "requests": 2, "tokens_in": 4, "tokens_out": 6}


def test_daily_counts_missing_file_is_zeros(tmp_path):
    assert usage.daily_counts(tmp_path / "nope", "groq", datetime(2026, 9, 25)) == {
        "requests": 0, "tokens_in": 0, "tokens_out": 0}
    assert usage.daily_counts(None, "groq", datetime(2026, 9, 25)) == {
        "requests": 0, "tokens_in": 0, "tokens_out": 0}


def test_daily_counts_skips_malformed_rows_and_bad_token_counts(tmp_path):
    state = tmp_path / "state"
    usage.record(state, {"ts": "2026-09-25T08:00:00", "provider": "groq",
                         "tokens_in": 1, "tokens_out": 1})
    path = state / "free" / "usage.jsonl"
    path.write_text(path.read_text(encoding="utf-8")
                    + "not json\n"
                    + json.dumps({"ts": "2026-09-25T09:00:00", "provider": "groq",
                                  "tokens_in": "oops", "tokens_out": None}) + "\n",
                    encoding="utf-8")
    counts = usage.daily_counts(state, "groq", datetime(2026, 9, 25))
    # the malformed-token row still counts as a request; its tokens are skipped
    assert counts == {"requests": 2, "tokens_in": 1, "tokens_out": 1}


def test_credits_rows_round_trip_and_never_count_as_calls(tmp_path):
    state = tmp_path / "state"
    usage.record_credits(state, "vercel", {"balance": "5", "total_used": "1.25"})
    usage.record_credits(state, "vercel", {"balance": "5", "total_used": "2.00"})
    usage.record_credits(None, "vercel", {"balance": "5", "total_used": "9"})  # no state_dir
    assert usage.latest_credits(state, "vercel")["total_used"] == "2.00"
    assert usage.latest_credits(state, "groq") is None
    assert usage.daily_counts(state, "vercel", datetime.now())["requests"] == 0
