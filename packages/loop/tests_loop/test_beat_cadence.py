"""`beat_cadence.next_wait` + its ledger reader + the `beat-next` verb
(Adaptive_Overseer_Beat_Cadence_Directive).

The pure function is pinned on tier transitions, snap-back, floor, cap,
unknown-as-active and determinism - no clock, no randomness, so two equal
calls must produce two equal Waits. The CLI test drives `beat_next.run`
against a tmp state dir with a SimpleNamespace settings; no gh, no mailbox,
no real cadence files.
"""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import math

from agentflow_loop import beat_cadence, beat_ledger_summary
from agentflow_loop.cli_commands import beat_next

NOW = datetime(2026, 10, 14, 12, 0, 0).astimezone()


def wait(base=5, streak=0, outcome="quiet", digest=None, since=None, **kw):
    return beat_cadence.next_wait(base, streak, outcome, digest, since, **kw)


def _settings(tmp_path):
    return SimpleNamespace(state_dir=tmp_path, workspace=tmp_path / "ws")


# --- tiers -----------------------------------------------------------------


def test_tiers_follow_the_new_streak():
    # new streak 0-1 -> the base; 2-3 -> 8m; 4+ -> 10m
    assert wait(streak=0, outcome="active").streak == 0
    assert wait(streak=0, outcome="active").minutes == 5
    assert wait(streak=0).streak == 1 and wait(streak=0).minutes == 5
    assert wait(streak=1).streak == 2 and wait(streak=1).minutes == 8
    assert wait(streak=2).streak == 3 and wait(streak=2).minutes == 8
    assert wait(streak=3).streak == 4 and wait(streak=3).minutes == 10
    assert wait(streak=8).streak == 9 and wait(streak=8).minutes == 10
    # base 3 sees the same table
    assert wait(base=3, streak=0, outcome="active").minutes == 3
    assert wait(base=3, streak=1).minutes == 8
    assert wait(base=3, streak=3).minutes == 10
    # ...but a rung never undercuts the base
    assert wait(base=9, streak=1).minutes == 9
    assert wait(base=9, streak=1).tier == "quiet"


def test_snap_back_on_active():
    got = wait(streak=6, outcome="active")
    assert (got.streak, got.minutes, got.tier) == (0, 5, "base")
    assert got.reason == "base 5m"


def test_unknown_and_garbage_outcomes_are_active():
    for outcome in ("unknown", "garbage", "", None):
        got = wait(streak=4, outcome=outcome)
        assert got.streak == 0 and got.minutes == 5, outcome


# --- floor and cap ----------------------------------------------------------


def test_a_slow_digest_raises_the_floor():
    got = wait(digest=240)                    # 1.5 * 240s = 6m over base 5m
    assert got.minutes == 6 and "floor 6m (digest 240s x1.5)" in got.reason


def test_a_fast_digest_leaves_only_the_hard_floor():
    got = wait(digest=30)                     # 0.75m -> hard floor 2m, base wins
    assert got.minutes == 5 and "digest" not in got.reason
    got = wait(digest=None)
    assert got.minutes == 5 and "digest" not in got.reason
    got = wait(digest=-4)
    assert got.minutes == 5


def test_the_cap_wins_even_over_the_floor():
    got = wait(digest=900, streak=4)          # 22.5m floor, capped at 10m
    assert got.minutes == 10
    assert "cap 10m" in got.reason and "digest 900s" in got.reason
    got = wait(base=12, streak=0, outcome="active")   # a base over cap stays capped
    assert got.minutes == 10 and "cap 10m" in got.reason


def test_the_floor_rounds_up_to_the_half_minute():
    got = wait(digest=150, base=2, streak=0, outcome="active")
    assert got.minutes == 4.0                 # 1.5*150s = 3.75 -> 4.0


# --- report_due --------------------------------------------------------------


def test_report_due_never_changes_minutes():
    assert wait(since=14.9).report_due is False
    assert wait(since=15.0).report_due is True
    assert wait(since=None).report_due is True
    for since in (14.9, 15.0, None):
        assert wait(since=since).minutes == 5


def test_determinism():
    args = dict(base=5, streak=3, outcome="quiet", digest=90, since=4)
    assert wait(**args) == wait(**args)


# --- ledger_state ------------------------------------------------------------


def test_ledger_state_empty_and_corrupt(tmp_path):
    assert beat_cadence.ledger_state([]) == {
        "streak": 0, "digest_s": None, "reported_at": None}
    assert beat_cadence.ledger_state(None)["streak"] == 0
    recs = ["not a dict", {"no": "cadence"}, {"cadence": "junk"}]
    assert beat_cadence.ledger_state(recs)["streak"] == 0


def test_ledger_state_newest_wins_and_reported_survives(tmp_path):
    old = {"ts": (NOW - timedelta(minutes=40)).isoformat(),
           "cadence": {"streak": 1, "wait_min": 5, "digest_s": 7,
                       "reported": True}}
    mid = {"ts": (NOW - timedelta(minutes=10)).isoformat(),
           "kind": "mail", "source": "beat"}               # no cadence: skipped
    new = {"ts": (NOW - timedelta(minutes=2)).isoformat(),
           "cadence": {"streak": 4, "wait_min": 10, "digest_s": 240}}
    state = beat_cadence.ledger_state([old, mid, new])
    assert state["streak"] == 4 and state["digest_s"] == 240
    assert state["reported_at"] is not None
    assert beat_cadence.minutes_since(state["reported_at"], NOW) == 40


# --- the verb ---------------------------------------------------------------


def test_beat_next_prints_one_line_and_records(tmp_path):
    st = _settings(tmp_path)
    lines = []
    code = beat_next.run(st, outcome="quiet", digest_seconds=30, now=NOW,
                         out=lines.append)
    assert code == 0 and len(lines) == 1
    assert lines[0].startswith("5m ") and "report-due" in lines[0]
    # the recorded line carries the new streak; the next call climbs a rung
    lines = []
    assert beat_next.run(st, outcome="quiet", digest_seconds=30, now=NOW,
                         out=lines.append) == 0
    assert lines[0].startswith("8m ") and "quiet x2" in lines[0]
    # --reported clears report-due
    lines = []
    beat_next.run(st, outcome="quiet", digest_seconds=30, reported=True,
                  now=NOW + timedelta(minutes=1), out=lines.append)
    lines = []
    beat_next.run(st, outcome="quiet", digest_seconds=30,
                  now=NOW + timedelta(minutes=2), out=lines.append)
    assert "report-due" not in lines[0]


def test_beat_next_json_round_trips(tmp_path):
    st = _settings(tmp_path)
    lines = []
    beat_next.run(st, outcome="active", now=NOW, json_output=True,
                  out=lines.append)
    blob = json.loads("\n".join(lines))
    assert set(blob) == {"minutes", "tier", "reason", "report_due", "streak"}
    assert blob["minutes"] == 5 and blob["tier"] == "base"
    assert blob["streak"] == 0 and blob["report_due"] is True


# --- totality: hostile numeric input never raises -----------------------------------

_HOSTILE = [None, float("nan"), float("inf"), float("-inf"), "abc", "", "3",
            -5, -1e308, 1e308, [], {}, True]


def test_next_wait_is_total_over_hostile_inputs():
    for bad in _HOSTILE:
        for w in (wait(base=bad), wait(streak=bad), wait(digest=bad),
                  wait(since=bad), wait(base=bad, streak=bad, digest=bad,
                                        since=bad)):
            assert 0 <= w.minutes <= beat_cadence.CAP_MIN
            assert isinstance(w.streak, int) and w.streak >= 0
            assert isinstance(w.report_due, bool)


def test_non_finite_inputs_take_the_safe_defaults():
    inf, nan = float("inf"), float("nan")
    # streak inf/nan/str -> 0, so one quiet beat is streak 1 (base tier)
    for bad in (inf, nan, "x", -3):
        assert wait(streak=bad).streak == 1
    # digest inf/nan/str -> no digest time: only the hard floor applies
    for bad in (inf, nan, "x", -7):
        assert wait(digest=bad).minutes == 5
    # minutes_since_report inf/nan/str -> report due
    for bad in (inf, nan, "x"):
        assert wait(since=bad).report_due is True
    # base inf/nan/str -> the 5m default; negative base never undercuts floor
    for bad in (inf, nan, "x"):
        assert wait(base=bad).minutes == 5
    assert wait(base=-4).minutes == beat_cadence.HARD_FLOOR_MIN


def test_beat_next_survives_a_digest_seconds_inf(tmp_path):
    st = _settings(tmp_path)
    lines = []
    assert beat_next.run(st, outcome="quiet", digest_seconds=float("inf"),
                         now=NOW, out=lines.append) == 0
    assert lines[0].startswith("5m ")
    # nothing non-finite was recorded: the next beat still computes normally
    recs = beat_ledger_summary.read(tmp_path)
    assert all(math.isfinite(r["cadence"]["digest_s"] or 0) for r in recs
               if "cadence" in r)
    lines = []
    assert beat_next.run(st, outcome="quiet", now=NOW, out=lines.append) == 0
    assert lines[0].startswith("8m ")


def test_argparse_rejects_non_finite_digest_seconds():
    import argparse
    ap = argparse.ArgumentParser()
    beat_next.add_parser(ap.add_subparsers())
    import pytest
    for bad in ("inf", "nan", "-inf"):
        with pytest.raises(SystemExit):
            ap.parse_args(["beat-next", "--digest-seconds", bad])
    assert ap.parse_args(["beat-next", "--digest-seconds", "12"]
                         ).digest_seconds == 12


def test_ledger_state_ignores_non_finite_stored_values():
    recs = [{"ts": NOW.isoformat(),
             "cadence": {"streak": float("inf"), "digest_s": float("inf")}},
            {"ts": NOW.isoformat(),
             "cadence": {"streak": "x", "digest_s": float("nan")}}]
    state = beat_cadence.ledger_state(recs)
    assert state["streak"] == 0 and state["digest_s"] is None
    # ...and the verb fed such a ledger still answers a sane wait
    assert wait(streak=state["streak"], digest=state["digest_s"]).minutes == 5


def test_beat_next_never_raises_and_prints_a_fallback(tmp_path, monkeypatch, capsys):
    st = _settings(tmp_path)
    def boom(*a, **k):
        raise RuntimeError("ledger exploded")
    monkeypatch.setattr(beat_cadence, "next_wait", boom)
    lines = []
    assert beat_next.run(st, outcome="quiet", now=NOW, out=lines.append) == 0
    assert lines == ["5m error-fallback"]
    assert "ledger exploded" in capsys.readouterr().err
    # a ledger that cannot be written still yields the line and exit 0
    from agentflow_loop import beat_ledger
    monkeypatch.setattr(beat_ledger, "record", boom)
    lines = []
    assert beat_next.run(st, outcome="active", now=NOW, out=lines.append) == 0
    assert lines == ["5m error-fallback"]
