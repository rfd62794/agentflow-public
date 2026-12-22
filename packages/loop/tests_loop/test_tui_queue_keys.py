"""TUI phase B2: the numbered "waiting on you" pane and the key table (B4: keys are sugar)."""

import asyncio
import json

from agentflow_loop import watch
from agentflow_loop.decisions import Decision
from agentflow_loop.tui_command import CommandLine
from directive_queue_mcp import config as queue_config
from tests_loop.test_watch import _directive, _repo, settings  # noqa: F401  (fixture)


def test_the_key_table_types_the_same_commands_as_chat():
    assert watch.key_command("a", 5) == "approve 5"
    assert watch.key_command("d", 2) == "done 2"
    assert watch.key_command("r", 7) == "requeue 7"
    assert watch.key_command("question_mark", 8) == "? 8"
    assert watch.key_command("x", 1) is None


def test_a_row_reads_its_number_status_and_title():
    d = Decision(3, "R", "X.md", "Chat buttons", "Queued")
    assert watch.decision_label(d) == " 3 ▶ Queued   Chat buttons"
    held = Decision(4, "R", "Y.md", "Model inventory", "Approved", waiting_on=("A.md",))
    assert watch.decision_label(held).endswith("Model inventory - waiting on A.md")


def test_a_on_row_5_submits_approve_5(settings, monkeypatch):  # noqa: F811
    monkeypatch.setattr(queue_config, "DISPATCH_LOG_DIR", settings.dispatch_logs)
    sent = []
    cl = CommandLine(handle=lambda t: sent.append(t) or "ok",
                     classify=lambda t: ("queue_action", t))
    rows = [Decision(2, "R", "A.md", "Alpha", "Blocked"), Decision(5, "R", "B.md", "Beta", "Queued")]
    app = watch.WatchApp(settings, pid_alive=lambda *a: False, command=cl, threaded=False,
                         decisions=lambda s: rows)

    async def _go():
        async with app.run_test(size=(140, 44)) as pilot:
            await pilot.pause()
            pane = app.query_one("#decisions")
            pane.focus()
            pane.highlighted = 1
            await pilot.press("a")
            await pilot.pause()
            assert sent == ["approve 5"]
            pane.highlighted = 0
            await pilot.press("question_mark")
            await pilot.pause()
            assert sent == ["approve 5", "? 2"]

    asyncio.run(_go())


def test_the_numbers_on_screen_are_the_decisions_file(settings, monkeypatch):  # noqa: F811
    monkeypatch.setattr(queue_config, "DISPATCH_LOG_DIR", settings.dispatch_logs)
    repo = _repo(settings.workspace, "Demo")
    _directive(repo, "Queued_Directive.md", "Queued work", status="Queued")
    _directive(repo, "Review_Directive.md", "Reviewed work", status="Review")
    snap = watch.collect(settings, pid_alive=lambda *a: False)
    saved = json.loads(settings.decisions_file.read_text(encoding="utf-8"))
    on_screen = {f"{d.repo}/{d.file}": d.n for d in snap.decisions}
    assert on_screen == {key: int(n) for n, key in saved.items()}
    assert {d.status for d in snap.decisions} == {"Queued", "Review"}
