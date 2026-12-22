"""test_digest_gate.py - the digest-gated overseer driver (roadmap P2).

`decide` is pure; `run_once` drives everything through an injected seams
namespace, so no test touches a real state dir beyond tmp_path, launches no
process, and the launch seam is always a fake.
"""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import beat_digest, controller_beat, digest_gate, leases

T0 = datetime(2026, 10, 6, 12, 0, 0, tzinfo=timezone.utc)


def _settings(tmp_path, wake_cfg=None):
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    (tmp_path / "ws").mkdir(exist_ok=True)
    return SimpleNamespace(state_dir=state, name="tower-b",
                           workspace=tmp_path / "ws",
                           source=tmp_path / "agentflow.toml",
                           protected=frozenset(), claude_cli="claude",
                           wake=wake_cfg or {}, tick_minutes=5,
                           log_file=state / "agentflow.log")


def _changed(**kw):
    """A seam kwarg that makes the digest report a change - a waking tick."""
    return {"digest": lambda: {"lines": ["prs: AgentFlow#2 new"],
                               "nothing_new": False}, **kw}


def _seams(tmp_path, **kw):
    """The fake namespace: every seam records its calls into `calls`."""
    calls = {k: [] for k in ("clock", "log", "held", "digest", "wake_check",
                             "last_wake", "record_wake", "session_id",
                             "prompt", "brief", "env", "launch", "claude_ok",
                             "claim", "release")}
    base = dict(
        clock=lambda: calls["clock"].append(None) or T0,
        log=lambda line: calls["log"].append(line),
        held=lambda: calls["held"].append(None) or None,
        claude_ok=lambda: calls["claude_ok"].append(None) or True,
        claim=lambda: calls["claim"].append(None),
        release=lambda: calls["release"].append(None),
        digest=lambda: calls["digest"].append(None) or
        {"lines": [beat_digest.NOTHING_NEW], "nothing_new": True},
        wake_check=lambda verdict, now: calls["wake_check"].append(verdict) or False,
        last_wake=lambda: calls["last_wake"].append(None) or T0,
        record_wake=lambda at: calls["record_wake"].append(at),
        session_id=lambda: calls["session_id"].append(None) or "sess-1",
        prompt=lambda: calls["prompt"].append(None) or "BEAT CONTRACT",
        brief=lambda: calls["brief"].append(None) or "RESUME BRIEF",
        env=lambda: calls["env"].append(None) or {"X": "1"},
        launch=lambda argv, cwd, env: calls["launch"].append((argv, cwd, env))
        or SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    base.update(kw)
    return SimpleNamespace(**base), calls


def _log_lines(tmp_path):
    path = tmp_path / "state" / digest_gate.LOG_FILE
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8")
            .splitlines() if line.strip()]


# ---- decide(): the pure rules, in order ----------------------------------------


def test_a_changed_digest_wakes_with_its_first_line():
    d = digest_gate.decide(False, "mail #9 x: hi\nprs: AgentFlow#2 moved",
                           T0, T0, 60)
    assert d.wake and d.reason == "digest: mail #9 x: hi"


def test_the_digest_rule_beats_the_wake_file_rule():
    d = digest_gate.decide(True, "prs: AgentFlow#2 new", T0, T0, 60)
    assert d.wake and d.reason == "digest: prs: AgentFlow#2 new"


def test_a_wake_file_reason_wakes_when_the_digest_is_quiet():
    d = digest_gate.decide(True, beat_digest.NOTHING_NEW, T0, T0, 60)
    assert d.wake and d.reason == "wake file"


def test_a_quiet_digest_and_a_recent_wake_is_quiet():
    d = digest_gate.decide(False, "  NOTHING NEW  ",
                           T0 - timedelta(minutes=10), T0, 60)
    assert not d.wake and d.reason == "quiet"


def test_no_recorded_wake_fires_the_safety_timer():
    d = digest_gate.decide(False, beat_digest.NOTHING_NEW, None, T0, 60)
    assert d.wake and d.reason == "safety timer"


def test_the_60_minute_boundary_59_quiet_60_wakes():
    quiet = digest_gate.decide(False, beat_digest.NOTHING_NEW,
                               T0 - timedelta(minutes=59), T0, 60)
    fires = digest_gate.decide(False, beat_digest.NOTHING_NEW,
                               T0 - timedelta(minutes=60), T0, 60)
    assert not quiet.wake and quiet.reason == "quiet"
    assert fires.wake and fires.reason == "safety timer"


def test_a_failed_check_wakes_never_sleeps_through_it():
    d = digest_gate.decide(False, None, T0, T0, 60)
    assert d.wake and d.reason == digest_gate.CHECK_FAILED


def test_a_failed_check_wakes_despite_a_wake_file_reason():
    d = digest_gate.decide(True, None, T0, T0, 60)
    assert d.wake and "check failed" in d.reason


# ---- run_once(): the tick -------------------------------------------------------


def test_gate_off_makes_zero_seam_calls(tmp_path, capsys):
    settings = _settings(tmp_path)                      # gate_enabled defaults off
    seams, calls = _seams(tmp_path)
    out = digest_gate.run_once(settings, seams=seams)
    assert out["wake"] is False and out["reason"] == "off"
    assert all(seen == [] for seen in calls.values())
    assert "overseer-gate: off" in capsys.readouterr().out


def test_a_quiet_tick_writes_one_log_line_and_never_launches(tmp_path):
    settings = _settings(tmp_path, {"gate_enabled": True, "gate_dry_run": False})
    seams, calls = _seams(tmp_path)
    out = digest_gate.run_once(settings, seams=seams)
    assert out["wake"] is False and calls["launch"] == []
    rec = _log_lines(tmp_path)
    assert len(rec) == 1
    assert rec[0]["decision"] == "quiet" and rec[0]["reason"] == "quiet"
    assert rec[0]["mode"] == "handoff" and rec[0]["dry_run"] is False


def test_dry_run_logs_would_wake_and_never_calls_launch(tmp_path):
    settings = _settings(tmp_path, {"gate_enabled": True})  # dry_run defaults true
    seams, calls = _seams(tmp_path, **_changed())
    out = digest_gate.run_once(settings, seams=seams)
    assert out["wake"] is True and calls["launch"] == []
    assert any("would wake: digest: prs: AgentFlow#2 new" in line
               for line in calls["log"])
    assert calls["record_wake"] == []
    rec = _log_lines(tmp_path)
    assert rec[0]["decision"] == "wake" and rec[0]["dry_run"] is True


def test_a_held_controller_lease_blocks_the_launch(tmp_path):
    settings = _settings(tmp_path, {"gate_enabled": True, "gate_dry_run": False})
    claims = {controller_beat.CLAIM: {"holder": "interactive:77", "pid": 77,
                                    "expires_at": 1}}
    (settings.state_dir / leases.CLAIMS_FILE).write_text(
        json.dumps(claims), encoding="utf-8")
    seams, calls = _seams(
        tmp_path,
        held=lambda: controller_beat.controller_held(settings.state_dir,
                                                     lambda pid: True))
    out = digest_gate.run_once(settings, seams=seams)
    assert out["wake"] is False and "interactive:77" in out["reason"]
    assert calls["launch"] == []
    assert any("lease held by interactive:77" in line for line in calls["log"])
    # the lease check runs before the cheap checks - no digest, no wake check
    assert calls["digest"] == [] and calls["wake_check"] == []
    assert _log_lines(tmp_path)[0]["decision"] == "hold"


def _live(tmp_path, **kw):
    """A gate that is armed and not dry-run, with a waking digest."""
    settings = _settings(tmp_path, {"gate_enabled": True, "gate_dry_run": False})
    seams, calls = _seams(tmp_path, **_changed(**kw))
    return settings, seams, calls


def _boom(*_a, **_k):
    raise RuntimeError("boom")


def _assert_held_back(tmp_path, out, calls, reason_prefix):
    assert out["launched"] is False and out["reason"].startswith(reason_prefix)
    assert calls["launch"] == [] and calls["record_wake"] == []
    rec = _log_lines(tmp_path)
    assert len(rec) == 1 and rec[0]["decision"] == "hold"
    assert rec[0]["launched"] is False and rec[0]["reason"].startswith(reason_prefix)
    assert set(rec[0]) == {"ts", "decision", "reason", "mode", "dry_run", "launched"}


def test_a_closed_budget_gate_holds_and_never_launches(tmp_path):
    settings, seams, calls = _live(tmp_path, claude_ok=lambda: False)
    out = digest_gate.run_once(settings, seams=seams)
    _assert_held_back(tmp_path, out, calls, "budget: ")
    assert calls["claim"] == [] and calls["release"] == []


def test_a_lease_held_at_launch_time_holds_and_never_launches(tmp_path):
    held = iter([None, "interactive:77"])          # free at tick start, taken since
    settings, seams, calls = _live(tmp_path, held=lambda: next(held))
    out = digest_gate.run_once(settings, seams=seams)
    _assert_held_back(tmp_path, out, calls, "lease held by interactive:77")
    assert calls["claim"] == []


def test_a_claim_that_raises_means_no_launch(tmp_path):
    settings, seams, calls = _live(tmp_path, claim=_boom)
    out = digest_gate.run_once(settings, seams=seams)
    _assert_held_back(tmp_path, out, calls, "lease held by")


def test_a_budget_gate_that_raises_means_no_launch(tmp_path):
    settings, seams, calls = _live(tmp_path, claude_ok=_boom)
    out = digest_gate.run_once(settings, seams=seams)
    _assert_held_back(tmp_path, out, calls, "budget: ")
    assert calls["claim"] == []


def test_both_guards_passing_launches_once_and_releases_the_lease(tmp_path):
    settings, seams, calls = _live(tmp_path)
    out = digest_gate.run_once(settings, seams=seams)
    assert out["launched"] is True
    assert len(calls["launch"]) == 1
    assert len(calls["claude_ok"]) == 1 and len(calls["claim"]) == 1
    assert len(calls["release"]) == 1 and len(calls["record_wake"]) == 1
    assert _log_lines(tmp_path)[0]["launched"] is True


def test_the_lease_is_released_when_the_launch_fails(tmp_path):
    settings, seams, calls = _live(tmp_path, launch=_boom)
    out = digest_gate.run_once(settings, seams=seams)
    assert out["launched"] is False and len(calls["claim"]) == 1
    assert len(calls["release"]) == 1 and calls["record_wake"] == []


def test_a_release_error_never_fails_the_tick(tmp_path):
    settings, seams, calls = _live(tmp_path, release=_boom)
    assert digest_gate.run_once(settings, seams=seams)["launched"] is True


def test_dry_run_never_checks_the_budget_nor_claims(tmp_path):
    settings = _settings(tmp_path, {"gate_enabled": True})
    seams, calls = _seams(tmp_path, **_changed())
    digest_gate.run_once(settings, seams=seams)
    assert calls["launch"] == [] and calls["claude_ok"] == []
    assert calls["claim"] == [] and calls["release"] == []


def test_a_real_claim_and_release_round_trip_the_controller_lease(tmp_path):
    settings = _settings(tmp_path, {"gate_enabled": True, "gate_dry_run": False})
    seen = {}
    def launch(argv, cwd, env):
        seen["held"] = controller_beat.controller_held(settings.state_dir,
                                                      lambda pid: True)
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    seams, _calls = _seams(
        tmp_path, **_changed(
            launch=launch,
            claim=lambda: controller_beat.claim(settings.state_dir,
                                                "overseer-gate:1", pid=1),
            release=lambda: controller_beat.release(settings.state_dir, pid=1)))
    digest_gate.run_once(settings, seams=seams)
    assert seen["held"] == "overseer-gate:1"                 # held during the run
    assert controller_beat.controller_held(settings.state_dir,
                                           lambda pid: True) is None


def test_handoff_mode_builds_argv_without_resume(tmp_path, monkeypatch):
    monkeypatch.setattr(controller_beat.shutil, "which", lambda c: c)
    settings = _settings(tmp_path, {"gate_enabled": True, "gate_dry_run": False})
    seams, calls = _seams(tmp_path, **_changed())
    out = digest_gate.run_once(settings, seams=seams)
    assert out["launched"] is True
    argv, cwd, env = calls["launch"][0]
    assert "--resume" not in argv
    assert argv[argv.index("-p") + 1] == "RESUME BRIEF"
    assert cwd == Path(settings.workspace) and env == {"X": "1"}


def test_resume_mode_builds_argv_with_the_stored_session(tmp_path, monkeypatch):
    monkeypatch.setattr(controller_beat.shutil, "which", lambda c: c)
    settings = _settings(tmp_path, {"gate_enabled": True, "gate_dry_run": False,
                                  "gate_mode": "resume"})
    seams, calls = _seams(tmp_path, **_changed())
    digest_gate.run_once(settings, seams=seams)
    argv, _cwd, _env = calls["launch"][0]
    assert argv[argv.index("--resume") + 1] == "sess-1"
    assert argv[argv.index("-p") + 1] == "BEAT CONTRACT"


def test_the_wake_time_is_recorded_only_when_launch_started(tmp_path):
    settings = _settings(tmp_path, {"gate_enabled": True, "gate_dry_run": False})
    seams, calls = _seams(tmp_path, **_changed())
    digest_gate.run_once(settings, seams=seams)
    assert calls["record_wake"] == [T0]

    seams, calls = _seams(tmp_path, **_changed(
        launch=lambda *a: (_ for _ in ()).throw(OSError("spawn failed"))))
    out = digest_gate.run_once(settings, seams=seams)
    assert out["wake"] is True and out["launched"] is False
    assert calls["record_wake"] == []


def test_a_launch_returning_nothing_records_no_wake(tmp_path):
    settings = _settings(tmp_path, {"gate_enabled": True, "gate_dry_run": False})
    seams, calls = _seams(tmp_path, **_changed(launch=lambda *a: None))
    out = digest_gate.run_once(settings, seams=seams)
    assert out["launched"] is False and calls["record_wake"] == []


def test_a_check_error_wakes_and_stamps_the_failure_reason(tmp_path):
    settings = _settings(tmp_path, {"gate_enabled": True})
    def boom():
        raise OSError("hub unreachable")
    seams, calls = _seams(tmp_path, digest=boom)
    out = digest_gate.run_once(settings, seams=seams)
    assert out["wake"] and "check failed" in out["reason"]
    assert any("would wake" in line and "check failed" in line
               for line in calls["log"])


def test_an_unknown_mode_falls_back_to_handoff(tmp_path, monkeypatch):
    monkeypatch.setattr(controller_beat.shutil, "which", lambda c: c)
    settings = _settings(tmp_path, {"gate_enabled": True, "gate_dry_run": False,
                                  "gate_mode": "bogus"})
    seams, calls = _seams(tmp_path, **_changed())
    digest_gate.run_once(settings, seams=seams)
    assert "--resume" not in calls["launch"][0][0]
    assert _log_lines(tmp_path)[0]["mode"] == "handoff"


# ---- install-task overseer-gate: printed, not applied ---------------------------


def test_install_task_overseer_gate_prints_and_registers_nothing(tmp_path, monkeypatch):
    from agentflow_loop import doctor, install_task
    ran = []
    monkeypatch.setattr(install_task.subprocess, "run", lambda *a, **k: ran.append(a))
    monkeypatch.setattr(doctor, "checks",
                        lambda st: [(False, "doctor would block a real apply")])
    rc = install_task.main(_settings(tmp_path), "overseer-gate")
    assert rc == 0 and ran == []                       # printed even past a doctor fail


def test_overseer_gate_command_is_pulse_shaped_and_disabled(tmp_path):
    from agentflow_loop import install_task
    cmd = install_task.overseer_gate_command(_settings(tmp_path))
    assert "AgentFlow Overseer Gate" in cmd and "overseer-gate" in cmd
    assert "RepetitionInterval" in cmd and "Minutes 5" in cmd
    assert "MultipleInstances IgnoreNew" in cmd
    assert "Disable-ScheduledTask" in cmd
    assert "Disable-ScheduledTask" not in install_task.overseer_gate_command(
        _settings(tmp_path), enable=True)


def test_install_task_overseer_gate_apply_runs_the_registration(tmp_path, monkeypatch):
    from agentflow_loop import doctor, install_task
    monkeypatch.setattr(doctor, "checks", lambda st: [(True, "ok")])
    ran = {}
    def fake_run(argv, **kw):
        ran["argv"] = argv
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(install_task.subprocess, "run", fake_run)
    rc = install_task.main(_settings(tmp_path), "overseer-gate", apply=True)
    assert rc == 0 and "Register-ScheduledTask" in ran["argv"][-1]
    assert "Disable-ScheduledTask" in ran["argv"][-1]


def test_cli_dispatches_overseer_gate():
    from agentflow_loop import cli
    assert "overseer-gate" in cli.COMMANDS


def test_overseer_gate_is_a_registered_periodic_entry():
    from agentflow_loop import install_task
    task, args, minutes = install_task.PERIODIC["overseer-gate"]
    assert (task, args, minutes) == ("AgentFlow Overseer Gate", "overseer-gate", 5)
