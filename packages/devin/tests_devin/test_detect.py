import json
import os
from datetime import datetime, timedelta
from pathlib import Path

from devin_cli_mcp import detect, registry, runs

NOW = datetime(2026, 9, 19, 19, 0, 0)


def _record(**over):
    fields = dict(
        session_id="s", repo="R", directive="d.md", worktree="w", branch="b",
        model="m", pid=1, started="2026-09-19T18:00:00", state="running",
        last_activity=NOW.isoformat(), turns=5, resumes=0,
    )
    fields.update(over)
    return runs.RunRecord(**fields)


def _session(activity=None):
    ts = int((activity or NOW).timestamp())
    return registry.Session("s", "w", ts, "t", "m", 0.0, 0.0)


def test_a_refusal_wins_over_everything_else():
    verdict = detect.classify(
        _record(), _session(), [registry.ToolFailure("id", "Rejected", "cat x && find y")],
        process_alive=True, directive_status="In progress", now=NOW,
    )
    assert verdict.state == "refused"
    assert verdict.refused_command == "cat x && find y"


def test_a_reported_directive_is_reported_even_with_a_refusal_in_history():
    verdict = detect.classify(
        _record(), _session(), [registry.ToolFailure("id", "Rejected", "cat x")],
        process_alive=False, directive_status="Review", now=NOW,
    )
    assert verdict.state == "reported"


def test_progress_keeps_a_run_running():
    verdict = detect.classify(
        _record(), _session(), [], process_alive=True,
        directive_status="In progress", now=NOW,
    )
    assert verdict.state == "running"


def test_no_activity_past_the_window_is_stalled_even_while_alive():
    old = NOW - timedelta(minutes=11)
    verdict = detect.classify(
        _record(), _session(activity=old), [], process_alive=True,
        directive_status="In progress", now=NOW,
    )
    assert verdict.state == "stalled"
    assert "11" in verdict.reason or "no activity" in verdict.reason


def test_activity_just_inside_the_window_is_still_running():
    recent = NOW - timedelta(minutes=9)
    verdict = detect.classify(
        _record(), _session(activity=recent), [], process_alive=True,
        directive_status="In progress", now=NOW,
    )
    assert verdict.state == "running"


def test_a_dead_process_still_in_progress_is_exited_unreported():
    verdict = detect.classify(
        _record(), _session(), [], process_alive=False,
        directive_status="In progress", now=NOW,
    )
    assert verdict.state == "exited_unreported"


def test_a_dead_process_that_reported_is_reported():
    verdict = detect.classify(
        _record(), _session(), [], process_alive=False,
        directive_status="Review", now=NOW,
    )
    assert verdict.state == "reported"


def test_a_live_process_that_already_reported_is_reported():
    verdict = detect.classify(
        _record(), _session(), [], process_alive=True,
        directive_status="Blocked", now=NOW,
    )
    assert verdict.state == "reported"


def test_a_missing_session_does_not_crash_classification():
    verdict = detect.classify(
        _record(), None, [], process_alive=False,
        directive_status="In progress", now=NOW,
    )
    assert verdict.state == "exited_unreported"


def test_a_refused_write_produces_a_useful_verdict():
    """A refused write has no command. The verdict must still name the action, or
    recovery has nothing to quote back to the agent."""
    verdict = detect.classify(
        _record(),
        _session(),
        [registry.ToolFailure("i", "Rejected", None, tool="write", target=r"C:\Temp\x.py")],
        process_alive=True,
        directive_status="In progress",
        now=NOW,
    )
    assert verdict.state == "refused"
    assert "x.py" in verdict.reason
    assert verdict.refused_command and "x.py" in verdict.refused_command


def test_an_sse_stream_drop_is_stalled_not_refused():
    """A dropped backend permission stream makes decision=None for every exec, so
    the session shows a wall of rejections that are not a real permission refusal.
    It must reclassify to the recoverable "stalled" shape instead of the terminal
    "refused" one - and never lose the refused command from the reason."""
    verdict = detect.classify(
        _record(), _session(), [registry.ToolFailure("id", "Rejected", "cat x")],
        process_alive=True, directive_status="In progress", now=NOW,
        log_diagnosis="Devin permission stream dropped (backend transport); transient - resume",
    )
    assert verdict.state == "stalled"
    assert "cat x" in verdict.reason
    assert verdict.refused_command == "cat x"


def test_a_normal_refusal_ignores_an_unrelated_log_diagnosis():
    verdict = detect.classify(
        _record(), _session(), [registry.ToolFailure("id", "Rejected", "cat x")],
        process_alive=True, directive_status="In progress", now=NOW,
        log_diagnosis="auth: the run used an API key with no credit instead of the Max login",
    )
    assert verdict.state == "refused"


def test_a_run_waiting_on_a_git_hook_is_not_stalled_until_the_hook_ceiling():
    """2026-09-24, M2_1_House_Of_Kings: a `git push` whose pre-push hook ran the full suite
    left the session silent, the 10-minute rule called it stalled, and the work was lost."""
    in_hook = NOW - timedelta(minutes=15)
    verdict = detect.classify(
        _record(), _session(activity=in_hook), [], process_alive=True,
        directive_status="In progress", now=NOW, in_git="git.exe",
    )
    assert verdict.state == "running" and "git.exe" in verdict.reason
    stuck = NOW - timedelta(minutes=31)
    verdict = detect.classify(
        _record(), _session(activity=stuck), [], process_alive=True,
        directive_status="In progress", now=NOW, in_git="git.exe",
    )
    assert verdict.state == "stalled" and "still inside git.exe" in verdict.reason


def test_under_load_threshold_behaves_normally():
    """CPU load under LOAD_BUSY_PCT does not affect stall detection."""
    old = NOW - timedelta(minutes=11)
    verdict = detect.classify(
        _record(), _session(activity=old), [], process_alive=True,
        directive_status="In progress", now=NOW, cpu_load_pct=50.0,
    )
    assert verdict.state == "stalled"


def test_high_load_with_idle_15_min_is_running():
    """A run idle for 15 minutes under high CPU load (>= LOAD_BUSY_PCT) is not stalled
    because STALL_MINUTES (10) * LOAD_STALL_FACTOR (3) = 30 minutes is the threshold."""
    old = NOW - timedelta(minutes=15)
    verdict = detect.classify(
        _record(), _session(activity=old), [], process_alive=True,
        directive_status="In progress", now=NOW, cpu_load_pct=90.0,
    )
    assert verdict.state == "running"
    assert "slow under load" in verdict.reason
    assert "cpu 90" in verdict.reason
    assert "idle 15" in verdict.reason


def test_high_load_with_idle_31_min_is_stalled():
    """A run idle for 31 minutes under high CPU load exceeds the scaled threshold
    (10 * 3 = 30 minutes) and is stalled."""
    old = NOW - timedelta(minutes=31)
    verdict = detect.classify(
        _record(), _session(activity=old), [], process_alive=True,
        directive_status="In progress", now=NOW, cpu_load_pct=90.0,
    )
    assert verdict.state == "stalled"
    assert "31" in verdict.reason or "no activity" in verdict.reason


def test_no_cpu_load_is_unchanged():
    """When cpu_load_pct is None, behavior is unchanged from before."""
    old = NOW - timedelta(minutes=11)
    verdict = detect.classify(
        _record(), _session(activity=old), [], process_alive=True,
        directive_status="In progress", now=NOW, cpu_load_pct=None,
    )
    assert verdict.state == "stalled"


def test_read_cpu_pct_from_env_file(tmp_path, monkeypatch):
    """The reader uses DH_CPU_STATE_FILE environment variable when set."""
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"cpu": {"pct": 92.5, "at": "2026-09-25T12:00:00"}}),
                         encoding="utf-8")
    monkeypatch.setenv("DH_CPU_STATE_FILE", str(state_file))
    # Re-import config to pick up the new env var
    import importlib
    from devin_cli_mcp import config as cfg_module
    importlib.reload(cfg_module)
    try:
        from devin_cli_mcp import watch
        pct = watch._read_sustained_cpu_pct()
        assert pct == 92.5
    finally:
        importlib.reload(cfg_module)  # restore for other tests


def test_read_cpu_pct_returns_none_when_unset(monkeypatch):
    """When DH_CPU_STATE_FILE is not set, returns None."""
    monkeypatch.delenv("DH_CPU_STATE_FILE", raising=False)
    # Re-import config to pick up the no env var
    import importlib
    from devin_cli_mcp import config as cfg_module
    importlib.reload(cfg_module)
    try:
        from devin_cli_mcp import watch
        pct = watch._read_sustained_cpu_pct()
        assert pct is None
    finally:
        importlib.reload(cfg_module)  # restore for other tests


def test_read_cpu_pct_returns_none_for_missing_file(tmp_path, monkeypatch):
    """When the state file does not exist, returns None."""
    state_file = tmp_path / "nonexistent.json"
    monkeypatch.setenv("DH_CPU_STATE_FILE", str(state_file))
    # Re-import config to pick up the new env var
    import importlib
    from devin_cli_mcp import config as cfg_module
    importlib.reload(cfg_module)
    try:
        from devin_cli_mcp import watch
        pct = watch._read_sustained_cpu_pct()
        assert pct is None
    finally:
        importlib.reload(cfg_module)  # restore for other tests
