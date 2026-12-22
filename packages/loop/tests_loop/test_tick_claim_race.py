"""The circuit breaker and refusal lines - including the remote-race refusal.

A claim push that lost a plain fetch-to-push race still logs a
"dispatch refused" line in queue_maintenance - and so does every other
admission refusal: the row never launched on this install, so no refusal
line may advance fail_streak. Only a dead launched run (a maint["blocked"]
entry) counts. (2026-10-13: counting refusal lines re-armed the 3-strike
breaker every pass while nothing had died.)
"""

from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_loop import tick
from directive_queue_mcp import claim_retry

NOW = datetime(2026, 9, 21, 10, 0)


def _state() -> SimpleNamespace:
    """The minimal tick state _run_outcome and _halve_rate touch."""
    return SimpleNamespace(fail_streak=0, cooldown_until="", rate_factor=1.0,
                           wake_bucket=0.0)


def _settings(tmp_path) -> SimpleNamespace:
    return SimpleNamespace(state_dir=tmp_path,
                           log_file=tmp_path / "agentflow.log")


def _maint(errors=(), blocked=(), dispatched=(), surfaced=()):
    return {"errors": list(errors), "blocked": list(blocked),
            "dispatched": list(dispatched), "surfaced": list(surfaced)}


def test_no_refusal_line_is_a_run_failure():
    errors = [
        f"R/A.md: dispatch refused: {claim_retry.RACE_REASON} after 2 retries",
        "R/B.md: dispatch refused: claim lost to tower",
        "R/C.md: dispatch refused: only an Approved directive can be dispatched; "
        "it is Review",
    ]
    assert tick._blocked_run_failures(_maint(errors=errors)) == 0


def test_a_pass_of_refusals_leaves_the_breaker_closed(tmp_path):
    state = _state()
    maint = _maint(errors=[
        f"R/{c}.md: dispatch refused: claim lost to tower" for c in "ABC"])
    for _ in range(3):
        assert tick.dispatch_feedback(state, maint, NOW, _settings(tmp_path))
    assert state.fail_streak == 0
    assert not state.cooldown_until
    assert state.rate_factor == 1.0


def test_three_dead_launched_runs_still_open_the_breaker(tmp_path):
    state = _state()
    maint = _maint(blocked=["R/A.md"])
    for _ in range(3):
        assert not tick.dispatch_feedback(state, maint, NOW,
                                          _settings(tmp_path))
    assert datetime.fromisoformat(state.cooldown_until) == \
        NOW + timedelta(minutes=tick.COOLDOWN_MINUTES)
    assert state.fail_streak == 0            # consumed by the breaker
    assert state.rate_factor == 0.5
