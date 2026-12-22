"""Inbox intake + stale-trigger janitor (Inbox_Drain_Starvation directive, 2026-11-16).

Two defects fixed together: the flow level's expensive steps could hard-stop
before `drain_inbox` ever ran (starvation - 21 unclaimed triggers ~14 h), and
nothing reaped triggers whose queue row was gone (staleness - 4 triage
triggers pointed at deleted/block-less files). Tests cover the janitor's
stale classes, live-row preservation, no-regeneration, and that flow's
intake runs before the watch step that hard-stopped it in production.
"""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from agentflow_loop import config, inbox, inbox_janitor, levels, state as st

NOW = datetime(2026, 11, 16, 12, 0)
OLD = NOW - timedelta(minutes=40)


def _settings(tmp_path):
    sd = tmp_path / "state"
    return SimpleNamespace(
        workspace=tmp_path / "ws", state_dir=sd, log_file=sd / "agentflow.log",
        lock_file=sd / "tick.lock", state_file=sd / "state.json",
        inbox=sd / "inbox", processing=sd / "processing", done=sd / "done",
        reviews=sd / "reviews", alive_file=sd / "resident.alive",
        pulse=config.Pulse(), budget=None, protected=frozenset())


def _trigger(settings, kind, key, when=OLD, **fields):
    trig = inbox.new_trigger(kind, when, key, True, **fields)
    return inbox.write(trig, settings.inbox)


def _directive(repo, qname, tmp_path, *, status="Review", block=True):
    path = tmp_path / "ws" / repo / "docs" / "directives" / qname
    path.parent.mkdir(parents=True, exist_ok=True)
    body = f"# {qname}\n\n<!-- queue:start -->\nstatus: {status}\n<!-- queue:end -->\n"
    path.write_text(body if block else f"# {qname}\n", encoding="utf-8")
    return SimpleNamespace(repo=repo, queue_name=qname, path=path,
                           has_queue_block=block, explicit_status=status,
                           queue_label=status)


# --- stale classification -----------------------------------------------------


def test_missing_directive_file_is_stale(tmp_path):
    st_ = _settings(tmp_path)
    _trigger(st_, "review", "review:Repo/Gone.md@abc1234",
             repo="Repo", file="Gone.md", path=str(tmp_path / "ws" / "Repo" / "Gone.md"))
    out = inbox_janitor.sweep(st_, [], st.State(), NOW)
    assert out and "directive file missing" in out[0]
    assert inbox.pending(st_.inbox) == []
    done = inbox.read(inbox.pending(st_.done)[0])
    assert done["result"]["outcome"] == "ok"
    assert done["result"]["summary"].startswith("stale:")


def test_row_without_queue_block_is_stale(tmp_path):
    st_ = _settings(tmp_path)
    d = _directive("Repo", "NoBlock.md", tmp_path, block=False)
    _trigger(st_, "triage", "triage:Repo/NoBlock.md@111",
             repo="Repo", file="NoBlock.md", path=str(d.path))
    out = inbox_janitor.sweep(st_, [d], st.State(), NOW)
    assert out and "no queue block" in out[0]
    assert inbox.pending(st_.inbox) == []


@pytest.mark.parametrize("status", ["Done", "Superseded"])
def test_terminal_row_is_stale(tmp_path, status):
    st_ = _settings(tmp_path)
    d = _directive("Repo", "Merged.md", tmp_path, status=status)
    _trigger(st_, "review", "review:Repo/Merged.md@abc",
             repo="Repo", file="Merged.md", path=str(d.path))
    out = inbox_janitor.sweep(st_, [d], st.State(), NOW)
    assert out and f"row is {status}" in out[0]


def test_triage_for_a_file_that_gained_a_block_is_stale(tmp_path):
    """detect.triage only fires for block-less files; a block that appeared
    after detection voids the trigger's premise."""
    st_ = _settings(tmp_path)
    d = _directive("Repo", "NowBlocked.md", tmp_path, status="Draft")
    _trigger(st_, "triage", "triage:Repo/NowBlocked.md@222",
             repo="Repo", file="NowBlocked.md", path=str(d.path))
    out = inbox_janitor.sweep(st_, [d], st.State(), NOW)
    assert out and "gained a queue block" in out[0]


# --- live work is never touched ------------------------------------------------


@pytest.mark.parametrize("status", ["Draft", "Queued", "Approved", "In progress", "Review", "Blocked"])
def test_a_live_row_is_never_finished(tmp_path, status):
    st_ = _settings(tmp_path)
    d = _directive("Repo", "Live.md", tmp_path, status=status)
    _trigger(st_, "review", "review:Repo/Live.md@abc",
             repo="Repo", file="Live.md", path=str(d.path))
    assert inbox_janitor.sweep(st_, [d], st.State(), NOW) == []
    assert len(inbox.pending(st_.inbox)) == 1


def test_non_queue_kinds_and_young_triggers_are_untouched(tmp_path):
    st_ = _settings(tmp_path)
    _trigger(st_, "question", "question:hello", when=OLD)
    _trigger(st_, "memory", "memory:2026-11-16", when=OLD)
    _trigger(st_, "exited", "exited:Repo/x@1", when=OLD)
    _trigger(st_, "review", "review:Repo/Gone.md@abc", when=NOW,   # too young
             repo="Repo", file="Gone.md", path=str(tmp_path / "none.md"))
    assert inbox_janitor.sweep(st_, [], st.State(), NOW) == []
    assert len(inbox.pending(st_.inbox)) == 4


def test_a_stale_trigger_is_not_regenerated(tmp_path):
    """The finished key stays in state.handled and out of failed_keys, so a
    block-less file that keeps its fresh mtime is not re-detected as triage."""
    st_ = _settings(tmp_path)
    d = _directive("Repo", "NoBlock.md", tmp_path, block=False)
    _trigger(st_, "triage", "triage:Repo/NoBlock.md@111",
             repo="Repo", file="NoBlock.md", path=str(d.path))
    state = st.State()
    inbox_janitor.sweep(st_, [d], state, NOW)
    assert "triage:Repo/NoBlock.md@111" in state.handled
    assert "triage:Repo/NoBlock.md@111" not in inbox.failed_keys(st_.done)


# --- the intake pass ------------------------------------------------------------


def _deps(directives, results=None):
    return SimpleNamespace(
        directives=lambda: list(directives),
        run_headless=lambda trig: (results or {"summary": "done", "details_md": ""}, "raw"),
        set_status=lambda *a, **k: {})


def test_intake_budget_leaves_room_for_watch_and_push_under_the_flow_stop():
    """2026-11-16 22:39-22:57: a 240 s drain budget (3 inline reviews) + watch
    + push hard-stopped flow at 300 s three beats running. The drain only stops
    STARTING reviews past the budget, so worst case is budget + one ~95 s review."""
    from agentflow_loop import hard_stop
    one_review_s = 95.0
    assert levels.INBOX_INTAKE_BUDGET_S <= 60.0          # at most one review starts
    worst_intake = levels.INBOX_INTAKE_BUDGET_S + one_review_s
    assert worst_intake <= hard_stop.DEFAULT_HARD_STOP_S["flow"] / 2


def test_intake_passes_the_capped_budget_to_the_drain(tmp_path, monkeypatch):
    st_ = _settings(tmp_path)
    live = _directive("Repo", "Live.md", tmp_path)
    _trigger(st_, "review", "review:Repo/Live.md@abc",
             repo="Repo", file="Live.md", path=str(live.path),
             branch="directive/live", sha="abc1234")
    seen = {}
    real = levels.tick.run_step

    def spy(name, *a, **kw):
        seen[name] = kw.get("budget_s")
        return real(name, *a, **kw)
    monkeypatch.setattr(levels.tick, "run_step", spy)
    levels._inbox_intake(st_, NOW, SimpleNamespace(deps=lambda s: _deps([live])),
                         lambda *a, **k: "sent")
    assert seen["drain_inbox"] == levels.INBOX_INTAKE_BUDGET_S


def test_intake_skips_an_empty_inbox(tmp_path):
    st_ = _settings(tmp_path)
    out = levels._inbox_intake(st_, NOW, SimpleNamespace(), lambda *a, **k: "sent")
    assert out == {"pending": 0}


def test_intake_yields_to_a_live_lock_holder(tmp_path):
    st_ = _settings(tmp_path)
    st_.inbox.mkdir(parents=True)
    _trigger(st_, "review", "review:Repo/x@abc", repo="Repo", file="x.md")
    st_.lock_file.parent.mkdir(parents=True, exist_ok=True)
    st_.lock_file.write_text("{}", encoding="utf-8")   # fresh lock, no usable pid
    out = levels._inbox_intake(st_, NOW, SimpleNamespace(pid_alive=lambda p: True),
                               lambda *a, **k: "sent")
    assert out == {"skipped": "another tick is running"}


def test_intake_finishes_stale_and_drains_live(tmp_path):
    st_ = _settings(tmp_path)
    live = _directive("Repo", "Live.md", tmp_path)
    _trigger(st_, "review", "review:Repo/Live.md@abc",
             repo="Repo", file="Live.md", path=str(live.path),
             branch="directive/live", sha="abc1234")
    _trigger(st_, "review", "review:Repo/Gone.md@def",
             repo="Repo", file="Gone.md", path=str(tmp_path / "ws" / "Repo" / "Gone.md"))
    out = levels._inbox_intake(st_, NOW, SimpleNamespace(deps=lambda s: _deps([live])),
                               lambda *a, **k: "sent")
    assert len(out["stale"]) == 1 and "missing" in out["stale"][0]
    assert out["headless"] == 1                       # the live trigger ran
    assert inbox.pending(st_.inbox) == []
    assert len(inbox.pending(st_.done)) == 2          # janitor + headless finishes
    assert not st_.lock_file.exists()                 # the lock was released


def test_intake_runs_even_when_the_watch_step_dies(tmp_path):
    """The tiered case: flow's watch (where stale_worktrees hung 2026-11-16)
    dies after intake already ran - the inbox was still drained, the dead
    tier-2 step is recorded on the level result, and the queue lane fails
    closed rather than dispatching on no behind count."""
    st_ = _settings(tmp_path)
    _trigger(st_, "review", "review:Repo/Gone.md@def",
             repo="Repo", file="Gone.md", path=str(tmp_path / "ws" / "Repo" / "Gone.md"))
    sm = SimpleNamespace(
        notifier=lambda s: SimpleNamespace(notify=lambda *a, **k: "sent"),
        deps=lambda s: _deps([]),
        watch=lambda s, n: (_ for _ in ()).throw(RuntimeError("hung step")),
        pid_alive=lambda p: False)
    out = levels.flow(st_, {}, NOW, sm)
    assert inbox.pending(st_.inbox) == []             # intake ran before watch
    assert len(inbox.pending(st_.done)) == 1
    assert out["watch"] == {"error": "hung step"}
    assert "did not complete" in out["skipped"]       # the lane closes, honestly
