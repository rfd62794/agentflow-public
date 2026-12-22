"""TUI phase B3: the intro header, mail in the feed (once), the read-only session pane."""

import asyncio
import json

from textual.widgets import Log, Static

from agentflow_loop import watch
from agentflow_loop.decisions import Decision
from agentflow_loop.tui_command import CommandLine
from directive_queue_mcp import mailbox_client
from tests_loop.test_watch import _alive, fleet, settings  # noqa: F401  (fixtures)

INTRO = "I am test-install, an AgentFlow install on Linux. Right now: 1 run live."
MAIL = [{"id": 4, "at": "2026-09-24T16:30:00+00:00", "from": "claude-cloud",
         "to": "robert-claude", "text": "PR #141 is merged"},
        {"id": 5, "at": "2026-09-24T16:31:00+00:00", "from": "robert-claude-tower",
         "to": "all", "text": "Tower status: quiet"}]


def app_for(settings, reads, **kw):
    cl = CommandLine(handle=lambda t: "ok", classify=lambda t: ("status", ""))

    def mail(since):
        reads.append(since)
        return [m for m in MAIL if mailbox_client.is_new(m, since)]

    return watch.WatchApp(settings, pid_alive=_alive(111), command=cl, threaded=False,
                          intro=lambda s: INTRO, mail=mail, **kw)


def feed_text(app):
    return "\n".join(str(getattr(line, "text", line))
                     for line in app.query_one("#feed").lines)


def test_the_header_is_the_intro_and_mail_appears_once(settings, fleet):  # noqa: F811
    reads = []
    app = app_for(settings, reads)

    async def _go():
        async with app.run_test(size=(140, 44)) as pilot:
            await pilot.pause()
            assert str(app.query_one("#intro", Static).content) == INTRO
            text = feed_text(app)
            assert "16:31 mail robert-claude-tower: Tower status: quiet" in text
            assert text.index("robert-claude-tower") < text.index("claude-cloud: PR #141")
            app._slow_refresh()                              # the next mail poll
            await pilot.pause()
            assert feed_text(app).count("PR #141 is merged") == 1
            assert reads == [(0, ""), (5, "")]               # its own cursor moved past #5

    asyncio.run(_go())
    saved = json.loads((settings.state_dir / watch.MAIL_STATE).read_text(encoding="utf-8"))
    assert saved == {"since": {"seq": 5, "key": ""}}


def test_enter_on_a_run_opens_its_session_and_decisions_never_steal_it(settings, fleet):  # noqa: F811
    rows = [Decision(3, "AgentFlow", "Queued_One_Directive.md", "Queued work", "Queued")]
    app = app_for(settings, [], decisions=lambda s: rows)

    async def _go():
        async with app.run_test(size=(140, 44)) as pilot:
            await pilot.pause()
            runs = app.query_one("#runs")
            runs.focus()
            await pilot.press("enter")
            await pilot.pause()
            assert app.focused is app.query_one("#detail")
            detail = "\n".join(str(line) for line in app.query_one("#detail", Log).lines)
            assert "Chat buttons" in detail and "working line two" in detail
            pane = app.query_one("#decisions")
            pane.focus()
            pane.highlighted = 0                             # a decision, not a run
            await pilot.pause()
            detail = "\n".join(str(line) for line in app.query_one("#detail", Log).lines)
            assert "working line two" in detail              # the session stays on the run

    asyncio.run(_go())


def test_no_mailbox_means_no_mail_lines(settings, fleet):  # noqa: F811
    app = watch.WatchApp(settings, pid_alive=_alive(111), threaded=False,
                         command=CommandLine(handle=lambda t: "", classify=lambda t: ("status", "")),
                         intro=lambda s: INTRO, mail=None)

    async def _go():
        async with app.run_test(size=(140, 44)) as pilot:
            await pilot.pause()
            assert " mail " not in feed_text(app)

    asyncio.run(_go())
