"""The hidden Claude controller beat (Headless Overseers directive §2.2).

`claude -p` is faked - the run_claude seam returns a CompletedProcess-shaped
object - and the lease is the real claims.json, so the yield/overlap tests read
the same file an interactive overseer_terminal.ps1 writes.
"""

import json
import os
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from agentflow_loop import controller_beat, leases

_NOW = datetime.now().astimezone()


@pytest.fixture
def settings(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    return SimpleNamespace(state_dir=state, name="tower-b",
                           workspace=tmp_path / "ws", source=tmp_path / "agentflow.toml",
                           protected=frozenset(), claude_cli="claude",
                           log_file=state / "agentflow.log")


def _done(rc=0, stdout="", stderr=""):
    return SimpleNamespace(returncode=rc, stdout=stdout, stderr=stderr)


def _seams(**kw):
    base = dict(mail_peek=lambda since: [], needs=lambda: [],
                pid_alive=lambda pid: False, claude_ok=lambda: True,
                run_claude=lambda argv, cwd, env: _done(stdout="did work"),
                spawn_beat=lambda: SimpleNamespace(pid=4242))
    base.update(kw)
    return SimpleNamespace(**base)


def _save_state(settings, **fields):
    controller_beat.state_path(settings).write_text(json.dumps(fields), encoding="utf-8")


def _events(settings):
    path = controller_beat.events_path(settings)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


# ---- triggers ----------------------------------------------------------------


def test_check_is_quiet_with_nothing_pending_and_a_fresh_beat(settings):
    _save_state(settings, last_beat=_NOW.isoformat())
    assert controller_beat.check(settings, _NOW, seams=_seams()) == []


def test_check_fires_on_judgment_mail_and_the_idle_ceiling(settings):
    _save_state(settings, last_beat=(_NOW - timedelta(minutes=controller_beat.IDLE_MINUTES + 1))
                .isoformat())
    reasons = controller_beat.check(
        settings, _NOW,
        seams=_seams(mail_peek=lambda since: [{"id": 9, "from": "x", "text": "hi"}],
                     needs=lambda: ["decision"]))
    assert any("message" in r for r in reasons)
    assert any("decision" in r for r in reasons)
    assert any("idle ceiling" in r for r in reasons)


def test_check_fires_on_the_idle_ceiling_with_no_prior_beat(settings):
    reasons = controller_beat.check(settings, _NOW, seams=_seams())
    assert reasons == [f"idle ceiling ({controller_beat.IDLE_MINUTES}m)"]


def test_beat_without_a_reason_never_runs_claude(settings):
    _save_state(settings, last_beat=_NOW.isoformat())
    calls = []
    out = controller_beat.beat(
        settings, _NOW,
        seams=_seams(run_claude=lambda *a: calls.append(a) or _done()))
    assert out["ran"] is False and out["reason"] == "quiet" and calls == []


# ---- the lease ---------------------------------------------------------------


def _claim_file(settings, entry):
    raw = {controller_beat.CLAIM: entry}
    (settings.state_dir / leases.CLAIMS_FILE).write_text(json.dumps(raw), encoding="utf-8")


def test_a_live_holder_pid_holds_the_lease_past_its_ttl(settings):
    """The interactive session's claim outlives its nominal ttl while its pid
    lives - a long /loop evening must not be interrupted by a hidden beat."""
    _claim_file(settings, {"holder": "interactive:77", "pid": 77,
                           "expires_at": 1})  # long expired
    held = controller_beat.controller_held(settings.state_dir, pid_alive=lambda pid: True)
    assert held == "interactive:77"


def test_a_dead_holder_pid_frees_the_lease(settings):
    _claim_file(settings, {"holder": "interactive:77", "pid": 77,
                           "expires_at": 1})
    assert controller_beat.controller_held(settings.state_dir,
                                           pid_alive=lambda pid: False) is None


def test_a_pidless_claim_holds_until_it_expires(settings):
    import time
    _claim_file(settings, {"holder": "beat:x", "expires_at": time.time() + 60})
    assert controller_beat.controller_held(settings.state_dir,
                                           pid_alive=lambda pid: False) == "beat:x"


def test_beat_yields_while_the_lease_is_held(settings):
    _claim_file(settings, {"holder": "interactive:77", "pid": 77, "expires_at": 1})
    calls = []
    out = controller_beat.beat(
        settings, _NOW, force=True,
        seams=_seams(pid_alive=lambda pid: True,
                     run_claude=lambda *a: calls.append(a) or _done()))
    assert out["ran"] is False and "interactive:77" in out["reason"] and calls == []


def test_beat_claims_and_releases_around_the_run(settings):
    held_during = []

    def claude(argv, cwd, env):
        held_during.append(controller_beat.controller_held(settings.state_dir,
                                                         lambda pid: True))
        return _done(stdout='{"result": "did work", "session_id": "s1"}')

    out = controller_beat.beat(settings, _NOW, force=True,
                               seams=_seams(run_claude=claude))
    assert out["ran"] and out["ok"]
    assert held_during == [f"beat:{os.getpid()}"]
    assert controller_beat.controller_held(settings.state_dir, lambda pid: True) is None


def test_claim_and_release_round_trip(settings):
    entry = controller_beat.claim(settings.state_dir, "interactive:5", pid=5, ttl_s=60)
    assert entry["kind"] == controller_beat.CLAIM_KIND and entry["pid"] == 5
    assert controller_beat.release(settings.state_dir, pid=5) is True
    assert controller_beat.controller_held(settings.state_dir, lambda p: True) is None
    assert controller_beat.release(settings.state_dir, pid=5) is False


def test_release_refuses_a_different_pid(settings):
    controller_beat.claim(settings.state_dir, "interactive:5", pid=5)
    assert controller_beat.release(settings.state_dir, pid=6) is False
    assert controller_beat.controller_held(settings.state_dir, lambda p: True) == "interactive:5"


# ---- the run -----------------------------------------------------------------


def test_beat_runs_claude_hidden_saves_the_session_and_logs(settings, monkeypatch):
    monkeypatch.setattr(controller_beat.shutil, "which", lambda c: c)
    seen = {}

    def claude(argv, cwd, env):
        seen["argv"] = argv
        return _done(stdout='noise\n{"result": "all handled", "session_id": "sess-1"}')

    out = controller_beat.beat(settings, _NOW, force=True, seams=_seams(run_claude=claude))
    assert out["ran"] and out["ok"]
    argv = seen["argv"]
    assert argv[0] == "claude" and "-p" in argv and "--model" in argv
    assert "opus" in argv and "--output-format" in argv and "json" in argv
    state = json.loads(controller_beat.state_path(settings).read_text(encoding="utf-8"))
    assert state["session_id"] == "sess-1" and state["last_beat"]
    kinds = [e["kind"] for e in _events(settings)]
    assert "beat" in kinds and "result" in kinds
    assert all(e["worker"] == "claude-controller" for e in _events(settings))


def test_beat_resumes_the_saved_session_and_recovers_a_stale_one(settings, monkeypatch):
    monkeypatch.setattr(controller_beat.shutil, "which", lambda c: c)
    _save_state(settings, session_id="stale-1", last_beat=_NOW.isoformat())
    argvs = []

    def claude(argv, cwd, env):
        argvs.append(list(argv))
        if "--resume" in argv:
            return _done(rc=1, stderr="no such session")
        return _done(stdout='{"result": "fresh", "session_id": "sess-2"}')

    out = controller_beat.beat(settings, _NOW, force=True, seams=_seams(run_claude=claude))
    assert out["ok"]
    assert argvs[0][argvs[0].index("--resume") + 1] == "stale-1"
    assert "--resume" not in argvs[1]
    state = json.loads(controller_beat.state_path(settings).read_text(encoding="utf-8"))
    assert state["session_id"] == "sess-2"


def test_a_failing_beat_is_an_error_event_not_a_crash(settings, monkeypatch):
    monkeypatch.setattr(controller_beat.shutil, "which", lambda c: c)
    out = controller_beat.beat(
        settings, _NOW, force=True,
        seams=_seams(run_claude=lambda *a: _done(rc=2, stderr="boom")))
    assert out["ran"] and not out["ok"]
    assert any(e["level"] == "error" and "boom" in e["text"] for e in _events(settings))


def test_the_budget_gate_blocks_the_beat(settings):
    calls = []
    out = controller_beat.beat(
        settings, _NOW, force=True,
        seams=_seams(claude_ok=lambda: False,
                     run_claude=lambda *a: calls.append(a) or _done()))
    assert out["ran"] is False and "budget" in out["reason"] and calls == []


def test_mail_lands_in_the_prompt_and_advances_the_cursor(settings, monkeypatch):
    monkeypatch.setattr(controller_beat.shutil, "which", lambda c: c)
    mail = [{"id": 7, "from": "devin-overseer", "text": "run 12 looks dead"}]
    prompts = []

    def claude(argv, cwd, env):
        prompts.append(argv[argv.index("-p") + 1])
        return _done(stdout='{"result": "replied", "session_id": "s"}')

    out = controller_beat.beat(settings, _NOW,
                               seams=_seams(mail_peek=lambda since: mail,
                                            run_claude=claude),
                               force=False)
    assert out["ran"] and out["ok"]
    assert "run 12 looks dead" in prompts[0]
    state = json.loads(controller_beat.state_path(settings).read_text(encoding="utf-8"))
    assert state["mail_since"] == 7


# ---- the level ---------------------------------------------------------------


def test_level_spawns_one_detached_beat_on_a_trigger(settings):
    spawned = []
    seams = _seams(needs=lambda: ["a decision waits"],
                   spawn_beat=lambda: spawned.append(1) or SimpleNamespace(pid=55))
    out = controller_beat.level(settings, {}, _NOW, seams)
    assert out["spawned"] is True and spawned == [1]


def test_level_is_quiet_and_spawns_nothing_without_a_trigger(settings):
    _save_state(settings, last_beat=_NOW.isoformat())
    out = controller_beat.level(settings, {}, _NOW, _seams())
    assert out["skipped"] == "quiet"


def test_level_skips_while_the_lease_is_held(settings):
    _claim_file(settings, {"holder": "interactive:77", "pid": 77, "expires_at": 1})
    spawned = []
    out = controller_beat.level(
        settings, {}, _NOW,
        _seams(needs=lambda: ["x"], pid_alive=lambda pid: True,
               spawn_beat=lambda: spawned.append(1)))
    assert "lease held" in out["skipped"] and spawned == []
