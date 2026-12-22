"""TUI workspace phase 2: the runs pane's auto-tail, machine filter and `k` kill.

`k` opens the shared ConfirmDialog only while the runs list itself is focused and
a live, In progress run is highlighted; confirming drives kill.manual_kill — the
sweep's own autosave -> terminate -> audit sequence, never a second path.
"""

import asyncio
import json
from datetime import datetime, timedelta

import pytest
from textual.widgets import Log, OptionList, Static

from agentflow_loop import watch
from directive_queue_mcp import config as queue_config
from tests_loop.test_tui_palette import _type, feed_text, make_app
from tests_loop.test_watch import (_alive, _directive, _record, _repo, _runs_jsonl,
                                   fleet, settings)  # noqa: F401  (fixtures)


def detail_text(app) -> str:
    return "\n".join(str(line) for line in app.query_one("#detail", Log).lines)


@pytest.fixture
def two_machines(settings, monkeypatch):  # noqa: F811
    """One live run each on two different agents — the machine filter's fixture."""
    repo = _repo(settings.workspace, "AgentFlow")
    _directive(repo, "Tower_Run_Directive.md", "Tower work")
    _directive(repo, "Laptop_Run_Directive.md", "Laptop work")
    now = datetime.now().astimezone()
    logs = settings.dispatch_logs
    tower = _record(logs, "AgentFlow", "Tower_Run_Directive.md", 111,
                    (now - timedelta(minutes=30)).isoformat(timespec="seconds"),
                    "t.log", "tower line\n", agent="devin-tower")
    laptop = _record(logs, "AgentFlow", "Laptop_Run_Directive.md", 222,
                     (now - timedelta(minutes=40)).isoformat(timespec="seconds"),
                     "l.log", "laptop line\n", agent="claude-laptop")
    _runs_jsonl(logs, tower, laptop)
    monkeypatch.setattr(queue_config, "DISPATCH_LOG_DIR", logs)
    return now


def test_the_detail_pane_retails_the_log_on_every_refresh(settings, fleet):  # noqa: F811
    """Auto-tail: a line appended to the highlighted run's log lands in #detail on
    the next refresh_data() — the same call the refresh interval makes."""
    logs = settings.dispatch_logs
    app, _sent = make_app(settings, pid_alive=_alive(111))

    async def _go():
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.pause()
            assert "working line two" in detail_text(app)
            with open(logs / "a.log", "a", encoding="utf-8") as handle:
                handle.write("fresh tail line\n")
            app.refresh_data()
            await pilot.pause()
            assert "fresh tail line" in detail_text(app)

    asyncio.run(_go())


def test_a_reader_scrolled_up_in_the_tail_keeps_their_place(settings, monkeypatch):  # noqa: F811
    """The tail still grows on refresh, but a reader up in the history is not
    dragged back to the bottom every cycle."""
    repo = _repo(settings.workspace, "AgentFlow")
    _directive(repo, "Long_Run_Directive.md", "Long run")
    logs = settings.dispatch_logs
    now = datetime.now().astimezone()
    rec = _record(logs, "AgentFlow", "Long_Run_Directive.md", 111,
                  now.isoformat(timespec="seconds"), "long.log",
                  "".join(f"log line {i}\n" for i in range(400)))
    _runs_jsonl(logs, rec)
    monkeypatch.setattr(queue_config, "DISPATCH_LOG_DIR", logs)
    app, _sent = make_app(settings, pid_alive=_alive(111))

    async def _go():
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.pause()
            detail = app.query_one("#detail", Log)
            assert detail.max_scroll_y > 0                  # enough lines to scroll
            detail.scroll_to(y=0, animate=False)            # the reader scrolls up
            await pilot.pause()
            with open(logs / "long.log", "a", encoding="utf-8") as handle:
                handle.write("newest line\n")
            app.refresh_data()
            await pilot.pause()
            assert detail.scroll_offset.y == 0              # still where they left it
            assert "newest line" in detail_text(app)        # the tail still grew

    asyncio.run(_go())


def test_the_slash_filter_narrows_the_runs_by_agent(settings, two_machines):  # noqa: F811
    """No second filter mechanism: the existing / substring filter already matches
    the agent name the row label renders — 'tower' keeps the tower run only."""
    app, _sent = make_app(settings, pid_alive=_alive(111, 222))

    async def _go():
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.pause()
            runs = app.query_one("#runs", OptionList)
            assert len(runs.options) == 2
            await pilot.press("slash")
            await pilot.pause()
            await _type(pilot, "tower")
            await pilot.pause()
            labels = [str(o.prompt) for o in runs.options]
            assert len(labels) == 1
            assert "Tower work" in labels[0] and "devin-tower" in labels[0]
            await pilot.press("escape")
            await pilot.pause()
            assert len(runs.options) == 2

    asyncio.run(_go())


def test_k_on_a_live_run_opens_a_confirm_naming_title_agent_and_pid(settings, fleet):  # noqa: F811
    kills = []
    app, _sent = make_app(settings, pid_alive=_alive(111),
                          kill=lambda run: kills.append(run) or "killed")

    async def _go():
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.pause()
            await pilot.press("k")
            await pilot.pause()
            assert isinstance(app.screen, watch.ConfirmDialog)
            message = str(app.screen.query_one("#confirm-message", Static).content)
            assert "Chat buttons" in message          # the run's title
            assert "devin-laptop" in message          # its agent/machine
            assert "111" in message                   # its pid
            await pilot.press("n")                    # cancelling does nothing
            await pilot.pause()
            assert not isinstance(app.screen, watch.ConfirmDialog)
            assert kills == []
            await pilot.press("k")                    # escape is the same refusal
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
            assert kills == []

    asyncio.run(_go())


def test_confirming_k_runs_the_kill_and_the_row_flips_at_once(settings, fleet):  # noqa: F811
    """Yes -> the kill callable gets the highlighted run's record, and the forced
    refresh shows the row dead this cycle — a marker in runs.jsonl and a dead pid,
    exactly what a real kill leaves behind."""
    live = {111}
    calls = []
    logs = settings.dispatch_logs

    def fake_kill(run):
        calls.append(run)
        live.discard(int(run["pid"]))
        # The marker _mark_run appends: latest record wins, and the pid is gone.
        marker = {"repo": run["repo"], "file": run["file"], "agent": run["agent"],
                  "pid": run["pid"], "log": run["log"],
                  "ended": datetime.now().isoformat(timespec="seconds"),
                  "smart_kill": "tier M", "evidence": "test kill"}
        with open(logs / "runs.jsonl", "a", encoding="utf-8") as handle:
            handle.write(json.dumps(marker) + "\n")
        return f"{run['repo']}/{run['file']}: killed pid {run['pid']}"

    app, _sent = make_app(settings, pid_alive=lambda pid, *a: pid in live, kill=fake_kill)

    async def _go():
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.pause()
            await pilot.press("k")
            await pilot.pause()
            await pilot.press("y")
            await pilot.pause()
            assert len(calls) == 1
            run = calls[0]
            assert run["repo"] == "AgentFlow"
            assert run["file"] == "Chat_Buttons_Directive.md"
            assert run["pid"] == 111 and run["agent"] == "devin-laptop"
            labels = [str(o.prompt) for o in app.query_one("#runs", OptionList).options]
            assert any(label.startswith("◌ Chat buttons") and "dead" in label
                       for label in labels)
            assert "killed pid 111" in feed_text(app)

    asyncio.run(_go())


def test_k_on_a_dead_run_explains_instead_of_confirming(settings, fleet):  # noqa: F811
    kills = []
    app, _sent = make_app(settings, pid_alive=_alive(111),
                          kill=lambda run: kills.append(run) or "killed")

    async def _go():
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.pause()
            runs = app.query_one("#runs", OptionList)
            runs.highlighted = 1                        # Model inventory — pid 222, dead
            await pilot.pause()
            await pilot.press("k")
            await pilot.pause()
            assert not isinstance(app.screen, watch.ConfirmDialog)
            feed = feed_text(app)
            assert "already dead" in feed and kills == []

    asyncio.run(_go())


def test_k_on_a_run_whose_directive_moved_on_explains_instead(settings, monkeypatch):  # noqa: F811
    """A live pid on a directive no longer In progress is the sweep's own Tier A
    orphan case — `k` says so rather than offering a confirm for it."""
    repo = _repo(settings.workspace, "AgentFlow")
    _directive(repo, "Reviewed_Directive.md", "Reviewed work", status="Review")
    logs = settings.dispatch_logs
    now = datetime.now().astimezone()
    rec = _record(logs, "AgentFlow", "Reviewed_Directive.md", 333,
                  (now - timedelta(minutes=20)).isoformat(timespec="seconds"),
                  "r.log", "working\n")
    _runs_jsonl(logs, rec)
    monkeypatch.setattr(queue_config, "DISPATCH_LOG_DIR", logs)
    kills = []
    app, _sent = make_app(settings, pid_alive=_alive(333),
                          kill=lambda run: kills.append(run) or "killed")

    async def _go():
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.pause()
            await pilot.press("k")
            await pilot.pause()
            assert not isinstance(app.screen, watch.ConfirmDialog)
            feed = feed_text(app)
            assert "Review" in feed and "not" in feed
            assert kills == []

    asyncio.run(_go())


def test_k_fires_only_while_the_runs_list_itself_is_focused(settings, fleet):  # noqa: F811
    """Opening a run's session tail moves focus to #detail; `k` there explains
    where the key lives and never opens a confirm or calls the kill."""
    kills = []
    app, _sent = make_app(settings, pid_alive=_alive(111),
                          kill=lambda run: kills.append(run) or "killed")

    async def _go():
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.pause()
            await pilot.press("enter")                    # open the tail -> #detail focus
            await pilot.pause()
            assert app.focused is app.query_one("#detail", Log)
            await pilot.press("k")
            await pilot.pause()
            assert not isinstance(app.screen, watch.ConfirmDialog)
            assert kills == []
            assert "focus the runs list" in feed_text(app)
            app.query_one("#runs", OptionList).focus()    # back on the list, it arms again
            await pilot.pause()
            await pilot.press("k")
            await pilot.pause()
            assert isinstance(app.screen, watch.ConfirmDialog)

    asyncio.run(_go())
