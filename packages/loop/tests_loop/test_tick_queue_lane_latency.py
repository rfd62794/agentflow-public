"""Tick_Queue_Row_Step_Latency: the full tick's dispatch lane is lane-first and
its queue rows run inside the same bounded/cursor-resumed slice machinery the
flow level already uses. Every worker is a seam; nothing sleeps or launches."""

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import state as st
from agentflow_loop.config import Limits, Pulse
from agentflow_loop.pulse_steps import pacing, queue as queue_steps

NOW = datetime(2026, 12, 3, 12, 0)


def _settings(tmp_path):
    sd = tmp_path / "state"
    return SimpleNamespace(
        name="t", workspace=tmp_path / "ws", state_dir=sd, protected=frozenset(),
        limits=Limits(max_concurrent_agents=5, max_wakes_per_day=2, min_free_ram_gb=1),
        memory_triage=False, approvers=("robert",),
        inbox=sd / "inbox", processing=sd / "processing", done=sd / "done",
        outbox=sd / "outbox", state_file=sd / "state.json",
        lock_file=sd / "tick.lock", log_file=sd / "agentflow.log",
        reviews=sd / "reviews", digest=sd / "digest.md",
        backlog_policy=sd / "backlog_policy.yaml",
        backlog_state=sd / "backlog.json", decisions_file=sd / "decisions.json",
        decisions_sent=sd / "decisions.sent", alive_file=sd / "resident.alive",
        claude_cli="claude", pulse=Pulse(), board_file=None,
        dispatch_logs=sd / "dispatch_logs")


def _d(repo, name, label="Approved"):
    return SimpleNamespace(
        repo=repo, path=Path(f"C:/ws/{repo}/docs/directives/{name}"),
        queue_label=label, explicit_status=label, has_queue_block=True,
        branch="b", base_branch="main", title=name,
        last_modified=NOW.timestamp(), assigned_to="devin")


def _deps(directives, redispatch=None):
    return SimpleNamespace(
        directives=lambda: directives, last_runs=lambda: {},
        pid_alive=lambda pid, s=None: False,
        set_status=lambda *a, **k: {}, redispatch=redispatch or (lambda repo, file: {}),
        approve=lambda repo, file: {}, diagnose_run=lambda repo, file, path: None)


def _stop_tail(monkeypatch):
    """The lane ordering tests end at wake admission: make every later cheap pass a seam."""
    from agentflow_loop.pulse_steps import backlog as backlog_steps
    monkeypatch.setattr(backlog_steps, "backlog_pass", lambda *a, **k: {})
    monkeypatch.setattr(queue_steps, "detect_triggers", lambda *a, **k: [])
    monkeypatch.setattr(pacing, "wake_gate", lambda *a, **k: {})
    monkeypatch.setattr(pacing, "admit_wakes", lambda *a, **k: 0)


def test_lane_sweeps_run_before_bounded_live_queue_maintenance(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    state = st.State()
    order, seen = [], {}

    monkeypatch.setattr(queue_steps, "lane_sweeps",
                        lambda *a, **k: order.append("lane sweeps"))
    monkeypatch.setattr(queue_steps, "dispatch_context",
                        lambda *a, **k: (0, frozenset()))

    def maintenance(*a, **k):
        order.append("queue maintenance")
        seen.update(k)
        return {"dispatched": [], "blocked": [], "deferred": [], "deferred_rows": [],
                "requeued": [], "retried": [], "errors": [], "bookkeeping": {},
                "maintenance_deferred": []}

    monkeypatch.setattr(queue_steps, "queue_maintenance", maintenance)
    monkeypatch.setattr(queue_steps, "report_maintenance", lambda *a, **k: None)
    monkeypatch.setattr(pacing, "dispatch_feedback", lambda *a, **k: True)
    _stop_tail(monkeypatch)

    pacing.dispatch_lane(settings, _deps([]), state, NOW,
                         devin_ok=True, claude_ok=True, notify_fn=lambda *a, **k: None)

    assert order[:2] == ["lane sweeps", "queue maintenance"]
    assert seen["budget_s"] == pacing.TICK_QUEUE_BUDGET_S
    assert seen["slices"]["mode"] == "live"
    assert seen["slices"]["state"]["flow_budget"] is state.flow_budget
    assert seen["dispatch_first"] is True


def test_dispatch_first_puts_approved_launch_rows_before_bulk_maintenance_rows(
        tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    rows = []

    def row_spy(ctx, d, out, rc, deps):
        rows.append(d.path.name)

    monkeypatch.setattr(queue_steps, "work_row", row_spy)
    deps = _deps([_d("R", "Bulk.md", "In progress"), _d("R", "Launch.md", "Approved")])
    queue_steps.queue_maintenance(settings, deps, NOW, 0, dispatch_first=True)
    assert rows[:2] == ["Launch.md", "Bulk.md"]


def test_a_spent_queue_share_resumes_at_the_persistent_cursor_next_pass(
        tmp_path, monkeypatch):
    """Cursor proof on the full tick's row path: one over-budget pass completes one
    row and stops; the next pass starts with the next row instead of re-walking A."""
    from agentflow_loop.pulse_steps.queue_cursor import _load_cursor

    settings = _settings(tmp_path)
    rows = []

    class Clock:
        t = 0.0

        def __call__(self):
            return self.t

    clock = Clock()

    def row_spy(ctx, d, out, rc, deps):
        rows.append(d.path.name)
        clock.t += 10.0

    monkeypatch.setattr(queue_steps, "work_row", row_spy)
    deps = _deps([_d("R", "A.md"), _d("R", "B.md")])
    queue_steps.queue_maintenance(settings, deps, NOW, 0, budget_s=5.0, clock=clock)
    assert rows == ["A.md"]
    assert _load_cursor(settings) == "row:R/A.md"

    rows.clear()
    clock.t = 0.0
    queue_steps.queue_maintenance(settings, deps, NOW, 0, budget_s=5.0, clock=clock)
    assert rows == ["B.md"]


class _Waiter:
    """hard_stop spawn seam: run the body inline, then answer wait() as asked."""

    def __init__(self, target, done):
        target()
        self._done = done

    def wait(self, timeout_s):
        return self._done


@pytest.fixture(autouse=True)
def _no_live_workers():
    for reg in (queue_steps._ORPHANS, queue_steps._LATE_DISPATCHED):
        reg.clear()
    yield
    for reg in (queue_steps._ORPHANS, queue_steps._LATE_DISPATCHED):
        reg.clear()


def test_a_stalled_row_rolls_back_within_the_lane_deadline_after_the_lane_launch(
        tmp_path, monkeypatch):
    """The dry-run shape the directive asks for: the detached lane is launched first;
    one Approved row's redispatch never finishes inside its unit budget, so its
    pending claim is rolled back and the row is deferred instead of holding the tick."""
    from agentflow_loop import hard_stop, levels
    from directive_queue_mcp import dispatch_txn

    settings = _settings(tmp_path)
    state = st.State()
    events, rolled = [], []
    levels._LIVE_STEPS.clear()
    levels._LIVE_WORKERS.clear()
    monkeypatch.setattr(queue_steps, "lane_sweeps",
                        lambda *a, **k: events.append("lane sweep launch"))

    class RunClock:
        """The row worker's run clock: 1 s per read, and the stalled redispatch
        holds it for 100 s, so the journal sees a row that sat in one step (the
        real monotonic clock made the step spans platform noise)."""
        t = 0.0

        def __call__(self):
            self.t += 1.0
            return self.t

    run_clock = RunClock()

    def redispatch(repo, file):
        events.append(f"row {file}")
        run_clock.t += 100.0
        return {}

    real_run_level = hard_stop.run_level
    monkeypatch.setattr(hard_stop, "run_level",
                        lambda fn, **k: real_run_level(fn, **{**k, "clock": run_clock}))
    monkeypatch.setattr(hard_stop, "_spawn", lambda target: _Waiter(target, False))
    monkeypatch.setattr(dispatch_txn, "rollback_if_pending",
                        lambda sd, file, reason="": rolled.append((file, reason)) or [])
    monkeypatch.setattr(pacing, "dispatch_feedback", lambda *a, **k: True)
    monkeypatch.setattr(queue_steps, "report_maintenance", lambda *a, **k: None)
    _stop_tail(monkeypatch)

    deps = _deps([_d("R", "A.md")], redispatch)
    pacing.dispatch_lane(settings, deps, state, NOW,
                         devin_ok=True, claude_ok=True, notify_fn=lambda *a, **k: None)

    assert events[:2] == ["lane sweep launch", "row A.md"]
    assert rolled == [("A.md", "flow row over budget")]
    log_text = settings.log_file.read_text(encoding="utf-8")
    assert "queue row A.md over its" in log_text and "deferred, tail continues" in log_text
    rows = state.flow_budget["units"]["row:approved"]
    # A row that timed out still inside the one step it entered made no progress:
    # flow_slices records that as STUCK (STARVED is a row still crossing steps).
    assert [r["outcome"] for r in rows] == ["stuck"]
    st.save(state, settings.state_file)
    assert st.load(settings.state_file).flow_budget == state.flow_budget
    levels._LIVE_STEPS.clear()
    levels._LIVE_WORKERS.clear()
