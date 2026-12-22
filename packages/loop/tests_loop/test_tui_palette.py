"""TUI workspace phase 1: palette, `:` jumps, `/` filter, tab/1-4, `?` help,
ctrl+r, and the shared ConfirmDialog (spec 2026-09-27-tui-workspace.md)."""

import asyncio

from textual.command import CommandList, CommandPalette
from textual.widgets import Static

from agentflow_loop import watch
from agentflow_loop.decisions import Decision
from agentflow_loop.tui_command import CommandLine
from directive_queue_mcp import config as queue_config
from tests_loop.test_watch import _alive, fleet, settings  # noqa: F401  (fixtures)


def make_app(cfg, **kw):
    """A headless WatchApp with a recording fake router and no slow timer chatter."""
    sent = []
    cl = CommandLine(handle=lambda t: sent.append(t) or f"reply to {t}",
                     classify=lambda t: ("status", ""))
    kw.setdefault("pid_alive", lambda *a: False)
    app = watch.WatchApp(cfg, command=cl, threaded=False,
                         intro=lambda s: "I am test-install.", mail=lambda since: [],
                         refresh_seconds=9999.0, prs=lambda s: (), **kw)
    return app, sent


async def _type(pilot, text):
    for ch in text:
        await pilot.press("space" if ch == " " else ch)


def feed_text(app):
    return "\n".join(str(getattr(line, "text", line))
                     for line in app.query_one("#feed").lines)


def shown_keys(app):
    """The footer's view of the world: key -> description for shown active bindings."""
    return {key: binding.description
            for key, (_ns, binding, _enabled, _tip) in app.screen.active_bindings.items()
            if binding.show}


def test_tab_cycles_the_four_panes_and_the_number_keys_jump(settings, fleet):  # noqa: F811
    app, _sent = make_app(settings, pid_alive=_alive(111))

    async def _go():
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.pause()
            runs = app.query_one("#runs")
            assert app.focused is runs
            await pilot.press("tab")
            await pilot.pause()
            assert app.focused is app.query_one("#prs")
            await pilot.press("tab")
            await pilot.pause()
            assert app.focused is app.query_one("#command")
            await pilot.press("tab")
            await pilot.pause()
            assert app.focused is app.query_one("#decisions")
            await pilot.press("tab")
            await pilot.pause()
            assert app.focused is runs                       # four stops, then it wraps
            await pilot.press("shift+tab")
            await pilot.pause()
            assert app.focused is app.query_one("#decisions")
            await pilot.press("2")
            await pilot.pause()
            assert app.focused is app.query_one("#prs")
            await pilot.press("4")
            await pilot.pause()
            assert app.focused is app.query_one("#decisions")
            await pilot.press("3")
            await pilot.pause()
            assert app.focused is app.query_one("#command")
            await pilot.press("escape")                      # leave the command line
            await pilot.pause()
            await pilot.press("1")
            await pilot.pause()
            assert app.focused is runs

    asyncio.run(_go())


def test_colon_jumps_focus_panes_and_store_the_pr_number(settings, fleet):  # noqa: F811
    app, sent = make_app(settings, pid_alive=_alive(111))

    async def _go():
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.pause()
            await pilot.press(":")
            await _type(pilot, ":queue")
            await pilot.press("enter")
            await pilot.pause()
            assert app.focused is app.query_one("#decisions")
            assert sent == []                                # the router never saw it

            await pilot.press(":")
            await _type(pilot, ":pr 191")
            await pilot.press("enter")
            await pilot.pause()
            assert app.focused is app.query_one("#prs")
            assert "no open PR with that number" in feed_text(app)

            await pilot.press(":")
            await _type(pilot, ":frobnicate")
            await pilot.press("enter")
            await pilot.pause()
            feed = feed_text(app)
            assert ":frobnicate" in feed
            for target in (":runs", ":chat", ":queue"):
                assert target in feed
            assert sent == []

            # the reply keeps the command line focused - type the next jump straight in
            await _type(pilot, ":runs")
            await pilot.press("enter")
            await pilot.pause()
            assert app.focused is app.query_one("#runs")

    asyncio.run(_go())


def test_slash_filters_the_runs_and_escape_restores_them(settings, fleet):  # noqa: F811
    app, _sent = make_app(settings, pid_alive=_alive(111))

    async def _go():
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.pause()
            runs = app.query_one("#runs")
            assert len(runs.options) == 2
            await pilot.press("slash")
            await pilot.pause()
            assert app.focused is app.query_one("#filter")
            await _type(pilot, "model")
            await pilot.pause()
            labels = [str(o.prompt) for o in runs.options]
            assert len(labels) == 1 and "Model inventory" in labels[0]
            await pilot.press("escape")
            await pilot.pause()
            assert len(runs.options) == 2
            assert app.focused is runs
            assert not app.query("#filter")

    asyncio.run(_go())


def test_slash_filters_the_decisions_too(settings, monkeypatch):  # noqa: F811
    monkeypatch.setattr(queue_config, "DISPATCH_LOG_DIR", settings.dispatch_logs)
    rows = [Decision(2, "R", "A.md", "Alpha", "Blocked"),
            Decision(5, "R", "B.md", "Beta", "Queued")]
    app, _sent = make_app(settings, decisions=lambda s: rows)

    async def _go():
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.pause()
            pane = app.query_one("#decisions")
            pane.focus()
            await pilot.pause()
            await pilot.press("slash")
            await pilot.pause()
            assert app.focused is app.query_one("#filter")
            await _type(pilot, "beta")
            await pilot.pause()
            labels = [str(o.prompt) for o in pane.options]
            assert len(labels) == 1 and "Beta" in labels[0]
            await pilot.press("escape")
            await pilot.pause()
            assert len(pane.options) == 2
            assert app.focused is pane

    asyncio.run(_go())


def test_the_palette_offers_the_pane_jumps_refresh_quit_and_row_verbs(settings, monkeypatch):  # noqa: F811
    monkeypatch.setattr(queue_config, "DISPATCH_LOG_DIR", settings.dispatch_logs)
    rows = [Decision(2, "R", "A.md", "Alpha", "Blocked")]
    app, _sent = make_app(settings, decisions=lambda s: rows)

    async def _go():
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.pause()
            pane = app.query_one("#decisions")
            pane.focus()
            pane.highlighted = 0
            await pilot.pause()
            await pilot.press("ctrl+p")
            for _ in range(40):
                await pilot.pause()
                if isinstance(app.screen, CommandPalette) and \
                        app.screen.query(CommandList) and \
                        app.screen.query_one(CommandList).option_count:
                    break
            assert isinstance(app.screen, CommandPalette)
            names = [str(o.prompt) for o in app.screen.query_one(CommandList).options]
            for start in ("runs", "pr", "chat", "queue", "refresh", "quit"):
                assert any(n.startswith(start) for n in names), start
            assert any(n.startswith("approve 2") for n in names)   # the highlighted row's verbs
            assert any(n.startswith("requeue 2") for n in names)
            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, CommandPalette)

            # and a palette hit really drives the pane jump
            app.query_one("#runs").focus()
            await pilot.pause()
            await pilot.press("ctrl+p")
            for _ in range(40):
                await pilot.pause()
                if app.screen.query(CommandList) and \
                        app.screen.query_one(CommandList).option_count:
                    break
            await _type(pilot, "queue")
            await pilot.pause()
            for _ in range(4):
                await pilot.press("enter")
                await pilot.pause()
                if not isinstance(app.screen, CommandPalette):
                    break
            assert not isinstance(app.screen, CommandPalette)
            assert app.focused is pane

    asyncio.run(_go())


def test_question_mark_opens_the_focused_panes_help_and_escape_closes(settings, fleet):  # noqa: F811
    app, _sent = make_app(settings, pid_alive=_alive(111))

    async def _go():
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.pause()
            await pilot.press("question_mark")
            await pilot.pause()
            assert isinstance(app.screen, watch.HelpScreen)
            body = str(app.screen.query_one("#help-body", Static).content)
            assert "RUNS" in body and "kill" in body and "ctrl+p" in body
            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, watch.HelpScreen)

            await pilot.press("2")                           # the PR pane's help
            await pilot.pause()
            await pilot.press("question_mark")
            await pilot.pause()
            assert isinstance(app.screen, watch.HelpScreen)
            body = str(app.screen.query_one("#help-body", Static).content)
            assert "PR / DIFF" in body and "merge" in body and "send back" in body
            await pilot.press("escape")

    asyncio.run(_go())


def test_the_footer_keys_change_with_the_focused_pane(settings, fleet):  # noqa: F811
    app, _sent = make_app(settings, pid_alive=_alive(111))

    async def _go():
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.pause()
            keys = shown_keys(app)                           # #runs focused at mount
            assert keys.get("enter") == "open"
            assert keys.get("k") == "kill run"
            assert keys.get("slash") == "filter"
            app.query_one("#command").focus()
            await pilot.pause()
            keys = shown_keys(app)
            assert keys.get("enter") == "send"
            assert keys.get("up") == "history"
            app.query_one("#decisions").focus()
            await pilot.pause()
            keys = shown_keys(app)
            assert keys.get("a") == "approve" and keys.get("question_mark") == "why"
            app.query_one("#prs").focus()
            await pilot.pause()
            keys = shown_keys(app)
            assert keys.get("m") == "merge" and keys.get("s") == "send back"

    asyncio.run(_go())


def test_ctrl_r_runs_the_same_refresh_as_the_interval(settings, fleet):  # noqa: F811
    app, _sent = make_app(settings, pid_alive=_alive(111))
    calls = []
    original = app.refresh_data

    def spy():
        calls.append(1)
        original()

    app.refresh_data = spy

    async def _go():
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.pause()
            before = len(calls)
            await pilot.press("ctrl+r")
            await pilot.pause()
            assert len(calls) > before

    asyncio.run(_go())


def test_the_confirm_dialog_reports_yes_and_no_to_its_callback(settings, fleet):  # noqa: F811
    app, _sent = make_app(settings, pid_alive=_alive(111))

    async def _go():
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.pause()
            answers = []
            app.push_screen(watch.ConfirmDialog("kill pid 111?"), answers.append)
            await pilot.pause()
            assert isinstance(app.screen, watch.ConfirmDialog)
            await pilot.press("y")
            await pilot.pause()
            assert answers == [True]
            assert not isinstance(app.screen, watch.ConfirmDialog)

            app.push_screen(watch.ConfirmDialog("merge #191?"), answers.append)
            await pilot.pause()
            await pilot.press("n")
            await pilot.pause()
            assert answers == [True, False]

            app.push_screen(watch.ConfirmDialog("send back?"), answers.append)
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
            assert answers == [True, False, False]

    asyncio.run(_go())
