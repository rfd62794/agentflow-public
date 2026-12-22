"""Smart loop timers (agentflow_loop.pacing): levels due when what they wait on should be done."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from agentflow_loop import config, levels, pacing
from agentflow_loop import verify as verify_mod

NOW = datetime(2026, 9, 24, 15, 0, tzinfo=timezone.utc)
FIXED = lambda lo, hi: hi                                                # noqa: E731


def st(tmp_path, **pulse):
    pulse.setdefault("levels", ("liveness", "flow", "full", "overseer"))
    pulse.setdefault("flow_minutes", (5, 5))
    return SimpleNamespace(state_dir=tmp_path / "state", pulse=config.Pulse(**pulse), name="t",
                           protected=frozenset())


def paced(tmp_path, **pulse):
    return st(tmp_path, pace=True, **pulse)


def at(state, level):
    return datetime.fromisoformat(state["next"][level])


def test_pacing_off_is_exactly_the_fixed_interval(tmp_path):
    """A config with only the old <level>_minutes keys: same draw, same next time, whatever
    is in flight - and the reason says so."""
    s = st(tmp_path, flow_minutes=(3, 5))
    pacing.start(s.state_dir, "verify", "claude/x", NOW - timedelta(minutes=1))
    draws = iter([4.25, 4.25])
    state = {}
    levels.schedule(s, state, "flow", NOW, rand=lambda lo, hi: next(draws))
    assert at(state, "flow") == NOW + timedelta(minutes=4.25)
    assert state["why"]["flow"] == "every 3-5 min"
    seen = pacing.observe(s, {}, NOW, SimpleNamespace())
    levels.schedule(s, state, "flow", NOW, rand=lambda lo, hi: next(draws), seen=None)
    assert at(state, "flow") == NOW + timedelta(minutes=4.25)
    state["next"]["flow"] = (NOW + timedelta(minutes=3)).isoformat()
    state["last"] = {"flow": (NOW - timedelta(minutes=1)).isoformat()}
    assert "flow" not in levels.due(s, state, NOW, seen)            # events never force it
    assert config.Pulse().pace is False


def test_a_running_verify_makes_the_level_due_at_its_expected_end(tmp_path):
    s = paced(tmp_path)
    pacing.start(s.state_dir, "verify", "claude/x", NOW - timedelta(minutes=4))
    state = {}
    seen = pacing.observe(s, state, NOW, SimpleNamespace())
    levels.schedule(s, state, "flow", NOW, rand=FIXED, seen=seen)
    assert at(state, "flow") == NOW + timedelta(minutes=6)           # 600 s default - 4 min
    assert state["why"]["flow"].startswith("verify claude/x expected to end")
    assert "no history" in state["why"]["flow"]


def test_no_history_uses_the_stated_defaults_then_the_median_of_the_last_20(tmp_path):
    assert pacing.expected_seconds([], "verify", "b") == (600.0, "no history")
    assert pacing.expected_seconds([], "dispatch", "AgentFlow")[0] == 1800.0
    assert pacing.expected_seconds([], "mailbox", "claude-cloud")[0] == 300.0
    sd = tmp_path / "state"
    for secs in (100, 900):                                         # two: still the default
        pacing.record(sd, "verify", "a", NOW, NOW + timedelta(seconds=secs))
    assert pacing.expected_seconds(pacing.history(sd), "verify", "a")[0] == 600.0
    pacing.record(sd, "verify", "b", NOW, NOW + timedelta(seconds=500))
    got = pacing.expected_seconds(pacing.history(sd), "verify", "a")
    assert got == (500.0, "p50 of verify")                          # the kind's three
    for _ in range(25):
        pacing.record(sd, "verify", "a", NOW, NOW + timedelta(seconds=720))
    assert pacing.expected_seconds(pacing.history(sd), "verify", "a") == (720.0, "p50 of verify a")


def test_a_fast_path_announce_makes_a_paced_level_due_now(tmp_path):
    s = paced(tmp_path)
    s.state_dir.mkdir(parents=True)
    state = {"next": {"flow": (NOW + timedelta(minutes=20)).isoformat(),
                      "full": (NOW + timedelta(minutes=20)).isoformat()},
             "last": {"flow": (NOW - timedelta(minutes=5)).isoformat(),
                      "full": (NOW - timedelta(minutes=5)).isoformat()}}
    assert levels.due(s, state, NOW, pacing.observe(s, dict(state), NOW, SimpleNamespace())) \
        == ["liveness", "overseer"]                                  # never run: due anyway
    (s.state_dir / "peer-events.jsonl").write_text(json.dumps(
        {"received_at": (NOW - timedelta(minutes=1)).isoformat(), "kind": "announce"}) + "\n")
    seen = pacing.observe(s, dict(state), NOW, SimpleNamespace())
    assert {"flow", "full"} <= set(levels.due(s, state, NOW, seen))


def test_back_off_climbs_to_the_ceiling_and_any_event_resets_it(tmp_path):
    s = paced(tmp_path, max_minutes=30)
    state, waits = {}, []
    t = NOW
    for _ in range(4):
        seen = pacing.observe(s, state, t, SimpleNamespace())
        levels.schedule(s, state, "flow", t, rand=FIXED, seen=seen)
        waits.append((at(state, "flow") - t).total_seconds() / 60)
        state.setdefault("last", {})["flow"] = t.isoformat()
        t = at(state, "flow")
    assert waits == [5, 10, 20, 30]
    assert "backed off to 30 min" in state["why"]["flow"]
    pacing.record(s.state_dir, "dispatch", "AgentFlow", t - timedelta(minutes=40),
                  t - timedelta(seconds=30))                          # an event since flow ran
    seen = pacing.observe(s, state, t, SimpleNamespace())
    levels.schedule(s, state, "flow", t, rand=FIXED, seen=seen)
    assert at(state, "flow") - t == timedelta(minutes=5)


def test_the_floor_holds_when_something_is_about_to_end(tmp_path):
    s = paced(tmp_path, min_minutes=2)
    pacing.start(s.state_dir, "verify", "b", NOW - timedelta(seconds=590))
    state = {}
    seen = pacing.observe(s, state, NOW, SimpleNamespace())
    levels.schedule(s, state, "flow", NOW, rand=FIXED, seen=seen)
    assert at(state, "flow") == NOW + timedelta(minutes=2)


def test_a_dispatch_run_is_timed_from_seen_live_to_seen_gone(tmp_path):
    s = paced(tmp_path)
    live = {("agentflow", "x_directive.md"): {"pid": 7, "started": (NOW - timedelta(minutes=10)).isoformat()}}
    seams = SimpleNamespace(last_runs=lambda: live, pid_alive=lambda pid, started=None: True)
    state = {}
    seen = pacing.observe(s, state, NOW, seams)
    assert seen["last_event"] == NOW                                 # a run appeared
    assert "agentflow run expected to end 15:20" in seen["inflight"][0].label.replace(
        seen["inflight"][0].at.astimezone(NOW.tzinfo).strftime("%H:%M"), "15:20")
    seams.pid_alive = lambda pid, started=None: False
    pacing.observe(s, state, NOW + timedelta(minutes=5), seams)
    rec = [r for r in pacing.history(s.state_dir) if r["kind"] == "dispatch"]
    assert rec and rec[0]["key"] == "agentflow" and rec[0]["seconds"] == 900.0


def test_the_overseer_is_paced_by_the_same_computation(tmp_path):
    s = paced(tmp_path)
    pacing.start(s.state_dir, "mailbox", "claude-cloud", NOW - timedelta(minutes=1))
    state = {}
    seen = pacing.observe(s, state, NOW, SimpleNamespace())
    levels.schedule(s, state, "overseer", NOW, rand=FIXED, seen=seen)
    assert at(state, "overseer") == NOW + timedelta(minutes=4)       # mailbox default 300 s
    assert state["why"]["overseer"].startswith("mailbox claude-cloud expected")
    unpaced = st(tmp_path / "u")
    state = {}
    levels.schedule(unpaced, state, "overseer", NOW, rand=FIXED)
    assert at(state, "overseer") == NOW + timedelta(minutes=30)      # cadence() baseline


def test_liveness_is_never_paced(tmp_path):
    s = paced(tmp_path, liveness_minutes=(2, 2))
    pacing.start(s.state_dir, "verify", "b", NOW)
    state = {}
    levels.schedule(s, state, "liveness", NOW, rand=FIXED,
                    seen=pacing.observe(s, state, NOW, SimpleNamespace()))
    assert at(state, "liveness") == NOW + timedelta(minutes=2)


def test_verify_reports_its_timing_without_changing_its_report(tmp_path):
    heard = []
    seams = SimpleNamespace(git=lambda repo, *a: (1, "no remote"))
    # An explicit suite: without one, verify's no-declared-suite refusal
    # (merge gate fork-safe resolution) answers before the fetch is ever
    # attempted, and this test is about the fetch-failure report's timing.
    rep = verify_mod.verify(tmp_path, "b", suite="pytest -q", seams=seams,
                            timing=lambda e, s, en: heard.append((e, en is None)))
    assert not rep.safe and "git fetch origin failed" in rep.reasons[0]
    assert heard == [("start", True), ("end", False)]
    boom = lambda *a: 1 / 0                                           # noqa: E731
    again = verify_mod.verify(tmp_path, "b", suite="pytest -q", seams=seams, timing=boom)
    assert again.reasons == rep.reasons
    rec = pacing.recorder(tmp_path / "s", "verify", "b")
    rec("start", NOW)
    rec("end", NOW, NOW + timedelta(seconds=42))
    assert pacing.history(tmp_path / "s")[-1]["seconds"] == 42.0
    assert pacing.open_starts(pacing.history(tmp_path / "s")) == []


def test_a_mailbox_question_is_answered_by_the_next_message_from_its_addressee(tmp_path):
    from agentflow_loop import mailbox
    sd = tmp_path / "s"
    pacing.start(sd, "mailbox", "claude-cloud", NOW)
    pacing.start(sd, "mailbox", "devin-laptop", NOW)
    mailbox._answered(sd, [{"from": "claude-cloud", "text": "yes"}], NOW + timedelta(seconds=90))
    left = pacing.open_starts(pacing.history(sd))
    assert [r["key"] for r in left] == ["devin-laptop"]
    done = [r for r in pacing.history(sd) if "seconds" in r]
    assert done[0]["kind"] == "mailbox" and done[0]["seconds"] == 90.0


def test_pulse_why_reads_as_plain_english_and_writes_nothing(tmp_path):
    s = paced(tmp_path, levels=("flow", "full"))
    s.state_dir.mkdir(parents=True)
    state = {"next": {"flow": (NOW + timedelta(minutes=10)).isoformat()},
             "last": {"flow": NOW.isoformat()},
             "why": {"flow": "nothing in flight, backed off to 10 min (base 5, ceiling 30)"}}
    (s.state_dir / levels.STATE_FILE).write_text(json.dumps(state))
    out = levels.why(s, NOW, seams=SimpleNamespace())
    assert out.splitlines() == [
        f"flow: {(NOW + timedelta(minutes=10)).astimezone(NOW.tzinfo):%H:%M} "
        "(nothing in flight, backed off to 10 min (base 5, ceiling 30))",
        "full: due now (never run)",
        "in flight: nothing"]
    pacing.start(s.state_dir, "verify", "claude/x", NOW + timedelta(seconds=30))
    out = levels.why(s, NOW + timedelta(minutes=1), seams=SimpleNamespace())
    assert "flow: due now (something happened since it last ran)" in out
    assert "in flight: verify claude/x expected to end" in out
    assert json.loads((s.state_dir / levels.STATE_FILE).read_text()) == state
    off = st(tmp_path / "off", levels=("flow",))
    assert "pacing is off" in levels.why(off, NOW, seams=SimpleNamespace())


def test_the_new_keys_and_the_five_overseer_keys_pass_strict_validation(tmp_path):
    body = ('[pulse]\nlevels = ["flow", "overseer"]\npace = true\nmin_minutes = 3\nmax_minutes = 45\n'
            'overseer_escalate_minutes = 4\noverseer_quiet_minutes = 90\noverseer_quiet_threshold = 2\n'
            'overseer_max_beats_per_day = 20\noverseer_max_beats_per_hour = 3\n')
    raw = __import__("tomllib").loads(body)
    config._validate_strict(raw)                                     # raised "unknown key" before
    p = config._pulse(raw["pulse"])
    assert (p.pace, p.min_minutes, p.max_minutes) == (True, 3, 45)
    assert p.overseer_escalate_minutes == 4 and p.overseer_max_beats_per_hour == 3
    import pytest
    with pytest.raises(config.ConfigError, match="pace"):
        config._pulse({"pace": "yes"})


def test_unverified_records_past_age_bound_are_not_live(tmp_path):
    """Reused pids should not be considered live forever. A record with pid alive,
    proc_started None, and started timestamp older than UNVERIFIED_MAX_HOURS should
    not be live; same record started recently should be live; a record with
    proc_started set should be live regardless of age."""
    # Record started 20h ago (way past the 6h bound)
    old_rec = {
        "pid": 1234,
        "proc_started": None,
        "started": (NOW - timedelta(hours=20)).isoformat(),
        "repo": "TestRepo",
    }
    # Record started 1h ago (within the 6h bound)
    recent_rec = {
        "pid": 1234,
        "proc_started": None,
        "started": (NOW - timedelta(hours=1)).isoformat(),
        "repo": "TestRepo",
    }
    # Record with proc_started set (always live if pid alive, regardless of age)
    verified_old_rec = {
        "pid": 1234,
        "proc_started": (NOW - timedelta(hours=20)).isoformat(),
        "started": (NOW - timedelta(hours=20)).isoformat(),
        "repo": "TestRepo",
    }

    # All pids are alive in this test
    seams = SimpleNamespace(
        last_runs=lambda: {("TestRepo", "old"): old_rec,
                          ("TestRepo", "recent"): recent_rec,
                          ("TestRepo", "verified"): verified_old_rec},
        pid_alive=lambda pid, started=None: True
    )

    # Only recent (within bound) and verified (has proc_started) should be live
    live = pacing._live_runs(seams, NOW)
    assert "TestRepo/old" not in live, "Old unverified record should not be live"
    assert "TestRepo/recent" in live, "Recent unverified record should be live"
    assert "TestRepo/verified" in live, "Verified record should be live regardless of age"
