import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from agentflow_loop import devin_meter, power, spend, state as st, tick
from tests_loop.test_tick import NOW, OK, Notes, d, fake_deps, settings


@pytest.fixture(autouse=True)
def _no_live_meter_reads(monkeypatch):
    """Budget tests use in-memory meter seams; never the network or the real CLI db."""
    monkeypatch.setattr(devin_meter, "quota",
                        lambda _b: {"available": False, "error": "test seam"})
    monkeypatch.setattr(devin_meter, "sessions_db", lambda _b: None)


def picture(claude=True, devin=True, back="2026-09-21T18:20:00-04:00"):
    return {"generated_at": "2026-09-21T10:00:00-04:00", "agents": [
        {"agent": "claude", "ok": claude, "reason": "session limit hit", "back_at": None if claude else back},
        {"agent": "devin", "ok": devin, "reason": "20 runs today", "back_at": None}]}


def budgeted(tmp_path):
    s = settings(tmp_path)
    s.budget = {"max_runs_per_day": 20,
                "claude_roots": [str(tmp_path / "no-claude-transcripts")]}
    return s


def test_no_budget_section_means_no_gate(tmp_path):
    s = settings(tmp_path)
    assert tick.budget_gates(s, NOW, Notes().notify, check_budget=lambda *a: 1 / 0) == (True, True)


def test_an_unreadable_budget_never_pauses_the_loop(tmp_path):
    s = budgeted(tmp_path)
    s.state_dir.mkdir(parents=True)
    assert tick.budget_gates(s, NOW, Notes().notify, check_budget=lambda *a: 1 / 0) == (True, True)


def test_claude_paused_writes_no_triggers_and_runs_nothing_headless(tmp_path):
    s, notes, calls = budgeted(tmp_path), Notes(), []
    tick.run(s, NOW, deps=fake_deps([d("R", "A.md", "Review")], calls), notifier=notes, check_accounts=OK,
             check_ram=lambda s: (True, ""), check_budget=lambda s, now: picture(claude=False))
    assert not any(isinstance(c, dict) for c in calls)
    assert any("Claude paused" in line and "18:20" in line for line in notes.lines)


def test_devin_paused_dispatches_nothing(tmp_path):
    s, notes, calls = budgeted(tmp_path), Notes(), []
    tick.run(s, NOW, deps=fake_deps([d("R", "A.md", "Approved")], calls), notifier=notes, check_accounts=OK,
             check_ram=lambda s: (True, ""), check_budget=lambda s, now: picture(devin=False))
    assert not any(c[0] == "redispatch" for c in calls if isinstance(c, tuple))


def test_pause_and_return_are_each_announced_once(tmp_path):
    s, notes = budgeted(tmp_path), Notes()
    s.state_dir.mkdir(parents=True)
    spend.announce(s, picture(), notes.notify)                 # all well, first sighting: silent
    spend.announce(s, picture(claude=False), notes.notify)
    spend.announce(s, picture(claude=False), notes.notify)     # still paused: nothing new
    spend.announce(s, picture(), notes.notify)
    assert len(notes.lines) == 2
    assert "Claude paused" in notes.lines[0] and "Claude is back" in notes.lines[1]


def test_a_pause_seen_first_is_still_news(tmp_path):
    s, notes = budgeted(tmp_path), Notes()
    s.state_dir.mkdir(parents=True)
    spend.announce(s, picture(devin=False), notes.notify)
    assert "Devin paused: 20 runs today" in notes.lines[0]


def test_an_unknown_agent_is_allowed():
    assert spend.verdict({"agents": []}, "claude")["ok"] is True


# --- self-calibration: a real devin limit becomes the measured capacity -------


def _observed(s, at, minutes=300.0, runs=5, source="error"):
    st.save(st.State(observed_capacity={"at": at.isoformat(), "minutes": minutes,
                                        "runs": runs, "source": source}), s.state_file)


def test_no_observation_means_configured_ceilings(tmp_path):
    s = budgeted(tmp_path)
    s.dispatch_logs = s.state_dir / "dispatch_logs"
    assert spend.observed_capacity(s, NOW) is None
    assert spend.cfg(s)["devin_ceilings"]["max_runs_per_day"] == 20


def test_a_fresh_observation_tightens_ceilings(tmp_path):
    s = budgeted(tmp_path)
    s.budget = {"max_minutes_per_day": 600, "max_runs_per_day": 20}
    s.dispatch_logs = s.state_dir / "dispatch_logs"
    # `at` must be fresh against the REAL clock: cfg() re-reads the observation
    # with datetime.now() and a stamp at the frozen NOW expires once the wall
    # calendar passes NOW + OBSERVED_CAPACITY_TTL.
    _observed(s, datetime.now().astimezone(), minutes=300.0, runs=5)
    obs = spend.observed_capacity(s, NOW.astimezone())
    assert obs["minutes"] == 300.0
    ceilings = spend.cfg(s)["devin_ceilings"]
    assert ceilings["max_minutes_per_day"] == 300.0 and ceilings["max_runs_per_day"] == 5


def test_an_observation_never_loosens_past_config(tmp_path):
    s = budgeted(tmp_path)
    s.budget = {"max_minutes_per_day": 600}
    s.dispatch_logs = s.state_dir / "dispatch_logs"
    _observed(s, NOW, minutes=900.0)
    assert spend.cfg(s)["devin_ceilings"]["max_minutes_per_day"] == 600


def test_an_observation_fills_an_unconfigured_ceiling(tmp_path):
    s = budgeted(tmp_path)                                   # only runs configured
    s.dispatch_logs = s.state_dir / "dispatch_logs"
    _observed(s, datetime.now().astimezone(), minutes=300.0)
    assert spend.cfg(s)["devin_ceilings"]["max_minutes_per_day"] == 300.0


def test_the_observation_decays_after_a_clean_week(tmp_path):
    s = budgeted(tmp_path)
    s.budget = {"max_minutes_per_day": 600}
    s.dispatch_logs = s.state_dir / "dispatch_logs"
    _observed(s, NOW - timedelta(days=8), minutes=300.0)
    assert spend.observed_capacity(s, NOW.astimezone()) is None
    assert spend.cfg(s)["devin_ceilings"]["max_minutes_per_day"] == 600


def test_an_ungenuine_observation_never_tightens_ceilings(tmp_path):
    s = budgeted(tmp_path)
    s.budget = {"max_minutes_per_day": 600, "max_runs_per_day": 20}
    s.dispatch_logs = s.state_dir / "dispatch_logs"
    _observed(s, NOW, minutes=300.0, runs=5, source="")     # no source: not calibration-eligible
    cfg = spend.cfg(s)
    assert cfg["devin_ceilings"]["max_runs_per_day"] == 20
    assert cfg["devin_ceilings"]["max_minutes_per_day"] == 600
    assert cfg["devin_calibrated"] is False


def test_a_genuine_observation_marks_calibrated(tmp_path):
    s = budgeted(tmp_path)
    s.budget = {"max_runs_per_day": 20}
    s.dispatch_logs = s.state_dir / "dispatch_logs"
    _observed(s, datetime.now().astimezone(), runs=5)        # default source="error"
    assert spend.cfg(s)["devin_calibrated"] is True


def test_clear_observed_removes_the_key_and_logs(tmp_path):
    s = budgeted(tmp_path)
    s.dispatch_logs = s.state_dir / "dispatch_logs"
    _observed(s, NOW, minutes=300.0, runs=5)
    line = spend.clear_observed(s)
    assert "cleared observed_capacity" in line
    assert st.load(s.state_file).observed_capacity == {}
    assert "cleared observed_capacity" in s.log_file.read_text(encoding="utf-8")


def test_clear_observed_on_an_empty_state_says_so(tmp_path):
    s = budgeted(tmp_path)
    assert spend.clear_observed(s) == "budget: no observed_capacity to clear"


def test_the_claude_pool_observation_is_separate_and_clears(tmp_path):
    """wake_pool="claude" reads the claude slot; clear-observed drops it too."""
    s = budgeted(tmp_path)
    st.save(st.State(observed_capacity_claude={"at": NOW.isoformat(),
                                               "minutes": 200.0,
                                               "source": "wake-ledger"}), s.state_file)
    assert spend.observed_capacity(s, NOW.astimezone(), "claude")["minutes"] == 200.0
    assert spend.observed_capacity(s, NOW.astimezone()) is None    # devin slot stays empty
    spend.clear_observed(s)
    assert spend.observed_capacity(s, NOW.astimezone(), "claude") is None


# --- plan-limit notices + config keys (spec L8/L9) --------------------------------

def _week_pic(pct=None, resets="2026-09-25T15:00:00-04:00", tops=None):
    return {"generated_at": NOW.isoformat(),
            "agents": [{"agent": "claude", "ok": True, "reason": "ok",
                        "back_at": None,
                        "ledgers": {"seven_day": {"pct": pct, "resets_at": resets,
                                                 "top_sessions": tops or []}}}]}


def test_plan_notices_fire_once_each_per_window(tmp_path):
    s = budgeted(tmp_path)
    s.state_dir.mkdir(parents=True)
    notes = Notes()
    sent = spend.plan_notices(s, _week_pic(55), notes.notify)
    assert len(sent) == 1 and "55%" in sent[0] and "resets" in sent[0]
    assert spend.plan_notices(s, _week_pic(62), notes.notify) == []      # same window: no repeat
    assert len(spend.plan_notices(s, _week_pic(85), notes.notify)) == 1  # the 80 mark fires once
    assert spend.plan_notices(s, _week_pic(90), notes.notify) == []
    # a rolled-over window may notify again
    assert len(spend.plan_notices(s, _week_pic(55, resets="2026-10-02T15:00:00-04:00"),
                                  notes.notify)) == 1
    assert len(notes.lines) == 3


def test_plan_notices_name_the_top_sessions(tmp_path):
    s = budgeted(tmp_path)
    s.state_dir.mkdir(parents=True)
    notes = Notes()
    [line] = spend.plan_notices(
        s, _week_pic(55, tops=[{"session_id": "abcdef123456", "share": 0.4}]),
        notes.notify)
    assert "top sessions: abcdef12 40%" in line


def test_plan_notices_silent_without_a_pct(tmp_path):
    s = budgeted(tmp_path)
    s.state_dir.mkdir(parents=True)
    notes = Notes()
    assert spend.plan_notices(s, _week_pic(None), notes.notify) == []
    assert notes.lines == []


def test_cfg_carries_the_plan_keys(tmp_path):
    s = budgeted(tmp_path)
    s.dispatch_logs = s.state_dir / "dispatch_logs"
    c = spend.cfg(s)
    assert c["weekly_reserve"] == 0.8 and c["opus_ceiling"] == 0.6
    assert c["claude_reserve"] == 0.7
    assert c["plan_usage_file"] == s.state_dir / "plan-usage.jsonl"
    s.budget.update({"weekly_reserve": 0.9, "opus_ceiling": 0.5})
    c = spend.cfg(s)
    assert c["weekly_reserve"] == 0.9 and c["opus_ceiling"] == 0.5


# --- devin spend snapshot poll + credit ceilings (Spend_Ceiling) --------------

def test_cfg_carries_the_spend_keys(tmp_path):
    s = budgeted(tmp_path)
    s.dispatch_logs = s.state_dir / "dispatch_logs"
    s.budget.update({"max_credits_per_day": 20, "max_credits_per_week": 100,
                     "devin_quota_reserve": 0.9})
    c = spend.cfg(s)
    assert c["devin_ceilings"]["max_credits_per_day"] == 20
    assert c["devin_ceilings"]["max_credits_per_week"] == 100
    assert c["devin_quota_reserve"] == 0.9
    assert c["devin_usage_file"] == s.state_dir / "devin-usage.jsonl"


def test_cfg_spend_keys_default_unset_and_off_when_disabled(tmp_path):
    s = budgeted(tmp_path)
    s.dispatch_logs = s.state_dir / "dispatch_logs"
    c = spend.cfg(s)
    assert c["devin_ceilings"]["max_credits_per_day"] is None
    assert c["devin_ceilings"]["max_credits_per_week"] is None
    assert c["devin_quota_reserve"] == 0.8                  # Robert's S1 default
    s.budget = {"enabled": False, "devin_quota_reserve": 0.9}
    c = spend.cfg(s)
    assert c["devin_ceilings"]["max_credits_per_day"] is None
    assert c["devin_quota_reserve"] == 1.0


# --- the free SWE-2 lane (Free_Model_Quota_Gate) ------------------------------

def test_cfg_carries_devin_free_models(tmp_path):
    s = budgeted(tmp_path)
    s.dispatch_logs = s.state_dir / "dispatch_logs"
    assert spend.cfg(s)["devin_free_models"] == ("swe-2-*",)
    s.budget["devin_free_models"] = ["swe-2-max", "swe-2-high"]
    assert spend.cfg(s)["devin_free_models"] == ("swe-2-max", "swe-2-high")
    s.budget["devin_free_models"] = []
    assert spend.cfg(s)["devin_free_models"] == ()


def test_devin_paid_pause_with_free_lane_open_announces_both(tmp_path):
    s, notes = budgeted(tmp_path), Notes()
    s.state_dir.mkdir(parents=True)
    pic = picture(devin=False)
    next(r for r in pic["agents"] if r["agent"] == "devin").update(
        {"free_ok": True, "free_models": ["swe-2-*"]})
    spend.announce(s, pic, notes.notify)
    assert "Devin paid lane paused" in notes.lines[0]
    assert "free SWE-2 dispatches continue" in notes.lines[0]


def test_devin_free_ok_keeps_the_tick_dispatch_lane_open(tmp_path):
    s = budgeted(tmp_path)
    s.state_dir.mkdir(parents=True)
    pic = picture(devin=False)
    next(r for r in pic["agents"] if r["agent"] == "devin")["free_ok"] = True
    assert tick.budget_gates(s, NOW, Notes().notify,
                           check_budget=lambda *a: pic) == (True, True)
    # both lanes closed reads as before
    assert tick.budget_gates(s, NOW, Notes().notify,
                           check_budget=lambda *a: picture(devin=False)) == (True, False)


def test_devin_snapshot_writes_only_when_stale(tmp_path, monkeypatch):
    from agentflow_budget import devin_track
    s = budgeted(tmp_path)
    s.state_dir.mkdir(parents=True)
    calls = []
    monkeypatch.setattr(devin_track, "evaluate",
                        lambda *a, **k: calls.append(k) or {"ok": True})
    quota_calls = []
    seams = SimpleNamespace(devin_quota=lambda b: quota_calls.append(b)
                          or {"available": True, "daily_pct": 10})
    now = NOW.astimezone()
    devin_meter.snapshot(s, now, seams)
    assert len(calls) == 1 and len(quota_calls) == 1      # no log: collect
    assert calls[0]["snap_path"] == s.state_dir / "devin-usage.jsonl"
    assert calls[0]["heartbeat"] == devin_track.POLL_AFTER
    snap = s.state_dir / "devin-usage.jsonl"
    snap.write_text(json.dumps({"ts": now.isoformat()}) + "\n",
                    encoding="utf-8")
    devin_meter.snapshot(s, now + timedelta(minutes=10), seams)
    assert len(calls) == 1                                # inside POLL_AFTER: skip
    devin_meter.snapshot(s, now + timedelta(minutes=16), seams)
    assert len(calls) == 2                                # stale: re-collect


def test_devin_snapshot_without_a_quota_seam_still_records(tmp_path, monkeypatch):
    from agentflow_budget import devin_track
    s = budgeted(tmp_path)
    s.state_dir.mkdir(parents=True)
    calls = []
    monkeypatch.setattr(devin_track, "evaluate",
                        lambda *a, **k: calls.append(k) or {"ok": True})
    devin_meter.snapshot(s, NOW.astimezone(),
                         SimpleNamespace())             # a test seam, no network
    assert len(calls) == 1 and calls[0]["reserve"] == 0.8
    devin_meter.snapshot(s, NOW.astimezone())           # no seams at all
    assert len(calls) == 2


def test_devin_meter_text_names_the_lanes_at_quota_reserve(tmp_path, monkeypatch):
    """`agentflow budget devin` appends the lane read only when a quota percent
    is at/over the reserve - free SWE-2 stays open while paid is paused."""
    from agentflow_budget import devin_track
    s = budgeted(tmp_path)
    s.state_dir.mkdir(parents=True)
    result = {"quota": {"available": True, "weekly_pct": 100},
              "warnings": ["weekly quota at 100% used (reserve 80%)"]}
    monkeypatch.setattr(devin_meter, "quota", lambda b: {"available": False})
    monkeypatch.setattr(devin_track, "evaluate", lambda *a, **k: dict(result))
    monkeypatch.setattr(devin_track, "render_text", lambda r: "Devin quota: week 100%")
    out = devin_meter.text(s)
    assert "lanes: paid PAUSED at quota reserve" in out
    assert "weekly quota at 100% used (reserve 80%)" in out
    assert "free SWE-2 lane open (swe-2-*)" in out
    result["warnings"] = []
    assert "lanes:" not in devin_meter.text(s)


def test_sessions_text_rolls_sessions_up(tmp_path):
    import json as _json
    s = budgeted(tmp_path)
    s.dispatch_logs = s.state_dir / "dispatch_logs"
    s.state_dir.mkdir(parents=True)
    root = tmp_path / "claude"
    (root / "proj").mkdir(parents=True)
    line = _json.dumps({
        "type": "assistant", "timestamp": "2026-09-21T09:00:00Z", "sessionId": "sess-a",
        "message": {"id": "m1", "model": "claude-sonnet-4",
                    "usage": {"input_tokens": 100, "output_tokens": 10}}})
    (root / "proj" / "s.jsonl").write_text(line + "\n", encoding="utf-8")
    s.budget["claude_roots"] = [str(root)]
    text = spend.sessions_text(s, "24h", now=NOW.astimezone())
    assert "Claude sessions, last 24h" in text and "sess-a" in text


# --- the power overlay: a mode tightens the budget without editing config -----


def _mode(s, mode, now=NOW):
    s.state_dir.mkdir(parents=True, exist_ok=True)
    power.set_mode(s, mode, now=now.astimezone() if now.tzinfo is None else now)
    return s


def test_normal_preserves_the_configured_budget(tmp_path):
    s = budgeted(tmp_path)
    s.budget = {"max_runs_per_day": 400, "claude_reserve": 0.7}
    s.dispatch_logs = s.state_dir / "dispatch_logs"
    cfg = spend.cfg(s)                                  # no power.json: normal
    assert cfg["devin_ceilings"]["max_runs_per_day"] == 400
    assert cfg["claude_reserve"] == 0.7


def test_low_zeroes_dispatch_and_the_claude_reserve(tmp_path):
    s = budgeted(tmp_path)
    s.budget = {"max_runs_per_day": 400, "claude_reserve": 0.7}
    s.dispatch_logs = s.state_dir / "dispatch_logs"
    cfg = spend.cfg(_mode(s, "low"))
    assert cfg["devin_ceilings"]["max_runs_per_day"] == 0
    assert cfg["claude_reserve"] == 0.0


def test_paused_zeroes_dispatch_too(tmp_path):
    s = budgeted(tmp_path)
    s.budget = {"max_runs_per_day": 400}
    s.dispatch_logs = s.state_dir / "dispatch_logs"
    assert spend.cfg(_mode(s, "paused"))["devin_ceilings"]["max_runs_per_day"] == 0


def test_overseer_zeroes_dispatch_too(tmp_path):
    """No code change in spend.cfg(): the overseer overlay's max_runs_per_day=0
    tightens the Devin ceiling through the same generic read `paused` uses."""
    s = budgeted(tmp_path)
    s.budget = {"max_runs_per_day": 50}
    s.dispatch_logs = s.state_dir / "dispatch_logs"
    assert spend.cfg(_mode(s, "overseer"))["devin_ceilings"]["max_runs_per_day"] == 0


def test_the_overlay_never_loosens_a_tighter_config(tmp_path):
    s = budgeted(tmp_path)                               # runs ceiling already 0 by config
    s.budget = {"max_runs_per_day": 0}
    s.dispatch_logs = s.state_dir / "dispatch_logs"
    _mode(s, "normal")
    assert spend.cfg(s)["devin_ceilings"]["max_runs_per_day"] == 0
    # and an expired mode applies nothing at all
    power.set_mode(s, "low", for_=timedelta(minutes=5),
                   now=NOW - timedelta(hours=1))
    s.budget = {"max_runs_per_day": 400}
    assert spend.cfg(s)["devin_ceilings"]["max_runs_per_day"] == 400


def test_adaptive_low_band_attributes_the_ceiling_to_adaptive_low(tmp_path):
    """The pause reason names the band in force: power mode 'adaptive(low)'."""
    s = budgeted(tmp_path)
    s.budget = {"max_runs_per_day": 400}
    s.dispatch_logs = s.state_dir / "dispatch_logs"
    s.state_dir.mkdir(parents=True, exist_ok=True)
    (s.state_dir / "power.json").write_text(
        '{"mode": "adaptive", "effective": "low"}', encoding="utf-8")
    cfg = spend.cfg(s)
    assert cfg["devin_ceilings"]["max_runs_per_day"] == 0
    assert cfg["devin_ceiling_sources"]["max_runs_per_day"] == "adaptive(low)"


# --- the free lane's own counters (Small_Fixes_7, item 2) ----------------------


def test_refresh_adds_a_free_lane_row_from_its_own_usage_store(tmp_path):
    """[free] providers counted against the lane's own ledger (usage.jsonl under
    state_dir), rendered as a separate row - never merged into tobor's pools."""
    from agentflow_free import usage as free_usage
    s = budgeted(tmp_path)
    s.dispatch_logs = s.state_dir / "dispatch_logs"
    s.state_dir.mkdir(parents=True)
    s.free = {"providers": ["openrouter"],
              "limits": {"openrouter_requests_per_day": 1088}}
    for _ in range(3):
        free_usage.record(s.state_dir, {"ts": datetime.now().isoformat(),
                                        "provider": "openrouter", "model": "m",
                                        "kind": "ask", "tokens_in": 10,
                                        "tokens_out": 5, "ok": True})
    pic = spend.refresh(s, NOW.astimezone())
    row = next(r for r in pic["agents"] if r["agent"] == "free lane")
    assert row["ok"] is True and row["back_at"] is None
    assert "openrouter 3/1088 requests" in row["reason"]
    assert any(r["agent"] == "tobor" for r in pic["agents"])   # the tobor row is untouched


def test_refresh_has_no_free_lane_row_without_free_providers(tmp_path):
    s = budgeted(tmp_path)
    s.dispatch_logs = s.state_dir / "dispatch_logs"
    s.state_dir.mkdir(parents=True)
    pic = spend.refresh(s, NOW.astimezone())
    assert not any(r["agent"] == "free lane" for r in pic["agents"])


# --- the resources sidecar (Agent_Resource_Tracking item 4) ---------------------
#
# refresh() carries the sampler's publish_block beside the budget rows, so the
# spend picture answers "what does an agent actually cost here" without a second
# read. It is additive: no ledger means an empty block, and a broken ledger must
# never cost the pause picture.


def _seed_runs(state_dir, n, kind="devin", peak_mb=2000.0):
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / "resource-runs.jsonl"
    with open(path, "a", encoding="utf-8") as handle:
        for i in range(n):
            handle.write(json.dumps(
                {"at": "2026-09-21T11:00:00", "agent_kind": kind, "repo": "R",
                 "file": "d.md", "pid": 900 + i, "peak_mb": peak_mb,
                 "peak_cpu": 30.0, "exit": 0}) + "\n")


def test_refresh_carries_the_resources_block(tmp_path):
    s = budgeted(tmp_path)
    s.dispatch_logs = s.state_dir / "dispatch_logs"
    _seed_runs(s.state_dir, 6)                              # past the sample floor
    pic = spend.refresh(s, NOW.astimezone())
    res = pic["resources"]
    assert res["typical"]["devin"]["n"] == 6
    assert res["typical"]["devin"]["peak_mb"] == 2000.0
    assert res["agents"] == {}                              # nothing live mid-sample
    assert any(r["agent"] == "tobor" for r in pic["agents"])  # the rows are untouched


def test_refresh_without_a_ledger_carries_an_empty_resources_block(tmp_path):
    s = budgeted(tmp_path)
    s.dispatch_logs = s.state_dir / "dispatch_logs"
    s.state_dir.mkdir(parents=True)
    pic = spend.refresh(s, NOW.astimezone())
    assert pic["resources"] == {"agents": {}, "typical": {}}


# --- current(): a picture older CODE wrote is recomputed (2026-12-03) -------------


def _old_code_pause(s, now, code=None):
    """What a pre-#1248 writer left: PAUSED on the units estimate right beside an
    official 5h reading under the reserve."""
    s.state_dir.mkdir(parents=True, exist_ok=True)
    pic = {"generated_at": now.isoformat(),
           "agents": [{"agent": "claude", "ok": False, "reason": "window ~238% used",
                       "back_at": None,
                       "ledgers": {"five_hour": {"pct": 28.0, "official": True}}}]}
    if code is not None:
        pic["code"] = code
    spend.status_file(s).write_text(json.dumps(pic), encoding="utf-8")


def test_refresh_stamps_the_pause_rule_code_that_made_the_picture(tmp_path):
    from agentflow_budget import code_version
    s = budgeted(tmp_path)
    s.dispatch_logs = s.state_dir / "dispatch_logs"
    s.state_dir.mkdir(parents=True)
    pic = spend.refresh(s, NOW.astimezone())
    assert pic["code"] == code_version.LOADED == code_version.on_disk()
    saved = json.loads(spend.status_file(s).read_text(encoding="utf-8"))
    assert saved["code"] == code_version.LOADED


def test_current_recomputes_a_fresh_picture_written_by_older_code(tmp_path, monkeypatch):
    """11:57: `agentflow budget` served 'Claude: PAUSED - window ~238% used'
    from a picture a long-running process wrote with pre-#1248 policy in
    memory. Fresh by age is not enough: a different (or missing) code stamp
    means another rule made the verdict, so current() rebuilds it."""
    now = NOW.astimezone()
    s = settings(tmp_path)
    rebuilt = {"generated_at": now.isoformat(), "code": "new", "agents": []}
    calls = []
    monkeypatch.setattr(spend, "refresh",
                        lambda s_, n_, seams=None: calls.append(n_) or rebuilt)
    _old_code_pause(s, now)                                   # unstamped: older code
    assert spend.current(s, now) is rebuilt and len(calls) == 1
    _old_code_pause(s, now, code="0123456789ab")             # stamped, but not ours
    assert spend.current(s, now) is rebuilt and len(calls) == 2


def test_current_serves_a_fresh_picture_this_code_wrote(tmp_path, monkeypatch):
    from agentflow_budget import code_version
    now = NOW.astimezone()
    s = settings(tmp_path)
    monkeypatch.setattr(spend, "refresh", lambda *a, **k: pytest.fail("no rescan"))
    _old_code_pause(s, now, code=code_version.on_disk())
    assert spend.current(s, now)["agents"][0]["reason"] == "window ~238% used"


def test_an_old_process_accepts_its_own_pictures_instead_of_rescanning(tmp_path, monkeypatch):
    """A process still running older code recomputes nothing new by refreshing
    again - it serves the picture its own code wrote (no rescan on every call)."""
    from agentflow_budget import code_version
    now = NOW.astimezone()
    s = settings(tmp_path)
    monkeypatch.setattr(code_version, "LOADED", "oldoldoldold")
    monkeypatch.setattr(spend, "refresh", lambda *a, **k: pytest.fail("no rescan"))
    _old_code_pause(s, now, code="oldoldoldold")
    assert spend.current(s, now)["code"] == "oldoldoldold"


def test_code_fingerprint_tracks_the_deciding_sources(tmp_path, monkeypatch):
    from agentflow_budget import code_version
    for name in code_version.DECIDING:
        (tmp_path / name).write_text(f"# {name}\n", encoding="utf-8")
    monkeypatch.setattr(code_version, "_HERE", tmp_path)
    first = code_version.on_disk()
    (tmp_path / "policy.py").write_text("# policy, five_hour decides\n", encoding="utf-8")
    assert code_version.on_disk() != first


# --- latest(): the dispatch path's stale-ok picture read (Dispatch_Per_Row_Cost) ----


def _write_picture(s, generated_at, agents=None):
    s.state_dir.mkdir(parents=True, exist_ok=True)
    row = [{"agent": "devin", "ok": True, "reason": "", "back_at": None}]
    spend.status_file(s).write_text(json.dumps(
        {"generated_at": generated_at.isoformat(),
         "agents": agents if agents is not None else row}), encoding="utf-8")


def test_latest_returns_a_picture_inside_the_bound(tmp_path):
    s = settings(tmp_path)
    _write_picture(s, NOW - timedelta(minutes=10))
    assert spend.latest(s, NOW)["generated_at"]


def test_latest_is_none_on_a_missing_or_bound_expired_picture(tmp_path):
    """Missing, unreadable or older-than-max_age are all 'no measurement' -
    the callers' shared answer, degraded to allowed. Never silently trusted."""
    s = settings(tmp_path)
    assert spend.latest(s, NOW) is None                       # no picture at all
    _write_picture(s, NOW - timedelta(minutes=20))
    assert spend.latest(s, NOW) is None                       # past the 15-min bound
    assert spend.latest(s, NOW, max_age=timedelta(minutes=30)) is not None


def test_latest_honors_the_configured_bound(tmp_path):
    """[budget] dispatch_picture_max_age_minutes widens or narrows the bound."""
    s = settings(tmp_path)
    s.budget = {"dispatch_picture_max_age_minutes": 45}
    _write_picture(s, NOW - timedelta(minutes=30))
    assert spend.latest(s, NOW) is not None
    s.budget = {"dispatch_picture_max_age_minutes": 15}
    assert spend.latest(s, NOW) is None


def test_latest_never_reaches_refresh(tmp_path, monkeypatch):
    """The whole point of the dispatch path: a stale or missing picture is 'no
    measurement', not an inline rescan - refresh stays the pulse's alone."""
    s = settings(tmp_path)

    def boom(*a, **kw):
        raise AssertionError("latest() must never refresh")

    monkeypatch.setattr(spend, "refresh", boom)
    _write_picture(s, NOW - timedelta(minutes=20))
    assert spend.latest(s, NOW) is None
    _write_picture(s, NOW - timedelta(minutes=1))
    assert spend.latest(s, NOW) is not None


def test_latest_marks_a_post_picture_limit_hit_a_hold(tmp_path):
    """The stale-picture safety rule: a limit the pulse recorded after the
    picture was generated overrides the stale ok row into a hold."""
    s = settings(tmp_path)
    _write_picture(s, NOW - timedelta(minutes=10))
    st.save(st.State(observed_capacity={
        "at": (NOW - timedelta(minutes=5)).isoformat(),
        "minutes": 300.0, "runs": 5, "source": "error"}), s.state_file)
    row = spend.verdict(spend.latest(s, NOW), "devin")
    assert row["ok"] is False
    assert "limit hit recorded after this picture was generated" in row["reason"]


def test_a_hit_older_than_the_picture_leaves_the_row_alone(tmp_path):
    s = settings(tmp_path)
    _write_picture(s, NOW - timedelta(minutes=10))
    st.save(st.State(observed_capacity={
        "at": (NOW - timedelta(minutes=30)).isoformat(),
        "minutes": 300.0, "runs": 5, "source": "error"}), s.state_file)
    assert spend.verdict(spend.latest(s, NOW), "devin")["ok"] is True


def test_the_claude_pool_hit_marks_only_the_claude_row(tmp_path):
    s = settings(tmp_path)
    _write_picture(s, NOW - timedelta(minutes=10))
    st.save(st.State(observed_capacity_claude={
        "at": (NOW - timedelta(minutes=5)).isoformat(),
        "minutes": 200.0, "source": "wake-ledger"}), s.state_file)
    picture = spend.latest(s, NOW)
    assert spend.verdict(picture, "claude")["ok"] is False
    assert spend.verdict(picture, "devin")["ok"] is True
