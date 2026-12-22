"""`agentflow watch` — the phase-A read-only HUD (spec 2026-09-23-tui-command-point)."""

import asyncio
import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from textual.widgets import OptionList, Tree

from agentflow_loop import config, watch
from directive_queue_mcp import config as queue_config

GOOD = """
[install]
name = "test-install"
workspace = "{ws}"
state_dir = "{sd}"
[approvers]
humans = ["robert"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "org-1"
[accounts.devin]
team_id = "team-1"
"""


@pytest.fixture
def settings(tmp_path):
    ws = tmp_path / "ws"
    sd = tmp_path / "state"
    ws.mkdir()
    sd.mkdir()
    toml = tmp_path / "agentflow.toml"
    toml.write_text(GOOD.format(ws=ws.as_posix(), sd=sd.as_posix()), encoding="utf-8")
    return config.load(toml)


def _repo(workspace: Path, name: str) -> Path:
    repo = workspace / name
    (repo / "docs" / "directives").mkdir(parents=True, exist_ok=True)
    (repo / ".git").mkdir(exist_ok=True)
    return repo


def _directive(repo: Path, filename: str, title: str, status: str = "In progress",
               log: tuple = ()) -> Path:
    lines = [f"# {title}", "", "<!-- queue:start -->", "## Queue", "",
             "| Field | Value |", "|---|---|", f"| Status | {status} |", "",
             "**Status log**"]
    lines += [f"- {entry}" for entry in log]
    lines += ["<!-- queue:end -->", ""]
    path = repo / "docs" / "directives" / filename
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _record(log_dir: Path, repo: str, file: str, pid: int, started: str,
            log_name: str, log_text: str, agent: str = "devin-laptop") -> dict:
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / log_name
    log_path.write_text(log_text, encoding="utf-8")
    return {"repo": repo, "file": file, "agent": agent, "pid": pid,
            "proc_started": datetime.fromisoformat(started).timestamp(),
            "started": started, "log": str(log_path)}


def _runs_jsonl(log_dir: Path, *records: dict) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "runs.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def _alive(*pids: int):
    live = set(pids)
    return lambda pid, s=None: pid in live


def _touch(path: Path, when: datetime) -> None:
    os.utime(path, (when.timestamp(), when.timestamp()))


@pytest.fixture
def fleet(settings, monkeypatch):
    """Two runs on AgentFlow — one live pid, one dead — plus queue and feed fixtures."""
    repo = _repo(settings.workspace, "AgentFlow")
    _directive(repo, "Chat_Buttons_Directive.md", "Chat buttons",
               log=("2026-09-23 15:34 · robert · Queued → Approved — d354fc1",))
    _directive(repo, "Model_Inventory_Directive.md", "Model inventory")
    _directive(repo, "Queued_One_Directive.md", "Queued work", status="Queued",
               log=("2026-09-23 15:45 · robert · none → Queued",))
    now = datetime.now().astimezone()
    logs = settings.dispatch_logs
    alive = _record(logs, "AgentFlow", "Chat_Buttons_Directive.md", 111,
                    (now - timedelta(minutes=41)).isoformat(timespec="seconds"),
                    "a.log", "working line one\nworking line two\n")
    dead = _record(logs, "AgentFlow", "Model_Inventory_Directive.md", 222,
                   (now - timedelta(minutes=55)).isoformat(timespec="seconds"),
                   "b.log", "last gasp\n")
    _runs_jsonl(logs, alive, dead)
    _touch(logs / "b.log", now - timedelta(minutes=9))
    monkeypatch.setattr(queue_config, "DISPATCH_LOG_DIR", logs)
    return now


def screen_text(app) -> str:
    """The HUD as plain text — App.export_text() where the installed Textual has it,
    else the same zones walked off the widgets (textual 8.2 has no export_text)."""
    export = getattr(app, "export_text", None)
    if callable(export):
        return export()
    lines = ["WORKERS"]
    lines += [str(o.prompt) for o in app.query_one("#workers", OptionList).options]
    lines.append("RUNS")
    lines += [str(o.prompt) for o in app.query_one("#runs", OptionList).options]
    lines.append("QUEUE")

    def walk(node) -> None:
        for child in node.children:
            lines.append(str(child.label))
            walk(child)

    walk(app.query_one("#queue", Tree).root)
    for wid in ("#feed", "#detail"):
        lines.append(wid.lstrip("#").upper())
        # Log keeps plain strings; RichLog keeps Strips - .text covers both.
        lines += [str(getattr(line, "text", line))
                  for line in getattr(app.query_one(wid), "lines", [])]
    return "\n".join(lines)


def _drive(app, body):
    """Run the app headless under run_test and hand its pilot to `body`."""
    async def _go():
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            return body(pilot)
    return asyncio.run(_go())


def test_collect_marks_live_and_dead_runs(settings, fleet):
    snap = watch.collect(settings, pid_alive=_alive(111))
    assert [r.state for r in snap.runs] == ["alive", "dead"]
    alive, dead = snap.runs
    assert alive.title == "Chat buttons" and alive.elapsed_s >= 41 * 60
    assert dead.title == "Model inventory" and dead.note == "dead 9m"


def test_run_titles_come_from_the_h1_not_the_filename(settings, fleet):
    snap = watch.collect(settings, pid_alive=_alive(111))
    titles = [r.title for r in snap.runs]
    assert "Chat buttons" in titles and "Model inventory" in titles
    assert not any("Directive" in t or "_" in t for t in titles)


def test_a_dead_run_on_finished_work_drops_off(settings, monkeypatch):
    repo = _repo(settings.workspace, "AgentFlow")
    _directive(repo, "Done_One_Directive.md", "Done work", status="Done")
    logs = settings.dispatch_logs
    rec = _record(logs, "AgentFlow", "Done_One_Directive.md", 222,
                  datetime.now().astimezone().isoformat(timespec="seconds"), "b.log", "x\n")
    _runs_jsonl(logs, rec)
    monkeypatch.setattr(queue_config, "DISPATCH_LOG_DIR", logs)
    assert watch.collect(settings, pid_alive=_alive()).runs == ()


def test_a_live_pid_with_a_silent_log_reads_as_stale(settings, monkeypatch):
    repo = _repo(settings.workspace, "AgentFlow")
    _directive(repo, "Stale_Directive.md", "Stale run")
    logs = settings.dispatch_logs
    now = datetime.now().astimezone()
    rec = _record(logs, "AgentFlow", "Stale_Directive.md", 333,
                  (now - timedelta(hours=3)).isoformat(timespec="seconds"), "s.log", "x\n")
    _runs_jsonl(logs, rec)
    _touch(logs / "s.log", now - timedelta(hours=2))
    monkeypatch.setattr(queue_config, "DISPATCH_LOG_DIR", logs)
    row = watch.collect(settings, pid_alive=_alive(333)).runs[0]
    assert row.state == "stale" and row.note == "quiet 2h00m"


def test_queue_groups_count_by_status_with_titles(settings, fleet):
    repo = _repo(settings.workspace, "AgentFlow")
    _directive(repo, "Blocked_One_Directive.md", "Blocked work", status="Blocked")
    snap = watch.collect(settings, pid_alive=_alive())
    assert [(g.status, g.titles) for g in snap.queue] == [
        ("Queued", ("Queued work",)),
        ("In progress", ("Chat buttons", "Model inventory")),
        ("Blocked", ("Blocked work",)),
    ]


def test_queue_never_lists_a_protected_repo(settings, monkeypatch):
    import dataclasses
    settings = dataclasses.replace(
        settings, protected=frozenset({"ProtectedApp"}))
    prot = _repo(settings.workspace, "ProtectedApp")
    _directive(prot, "Service_Directive.md", "Service thing", status="Queued")
    logs = settings.dispatch_logs
    rec = _record(logs, "ProtectedApp", "Service_Directive.md", 444,
                  datetime.now().astimezone().isoformat(timespec="seconds"), "p.log", "x\n")
    _runs_jsonl(logs, rec)
    monkeypatch.setattr(queue_config, "DISPATCH_LOG_DIR", logs)
    snap = watch.collect(settings, pid_alive=_alive(444))
    assert snap.runs == () and snap.queue == ()


def test_feed_is_status_transitions_newest_first(settings, fleet):
    snap = watch.collect(settings, pid_alive=_alive())
    assert snap.feed == (
        "15:45 Queued work: robert · none → Queued",
        "15:34 Chat buttons: robert · Queued → Approved — d354fc1",
    )


def test_the_hud_renders_the_three_zones(settings, fleet):
    app = watch.WatchApp(settings, pid_alive=_alive(111))

    def check(pilot):
        text = screen_text(app)
        assert "● Chat buttons" in text                          # alive run
        assert "◌ Model inventory" in text and "dead 9m" in text  # dead pid, with age
        assert "1 Queued" in text and "Queued work" in text       # queue row, expanded titles
        assert "none → Queued" in text                            # the feed
        assert "working line two" in text                         # detail tails the selected run

    _drive(app, check)


def test_empty_zones_say_so_in_words(settings, monkeypatch):
    monkeypatch.setattr(queue_config, "DISPATCH_LOG_DIR", settings.dispatch_logs)
    app = watch.WatchApp(settings, pid_alive=_alive())

    def check(pilot):
        text = screen_text(app)
        assert "no dispatch runs recorded" in text
        assert "nothing on the queue" in text
        assert "no status transitions yet" in text
        assert "select a run to tail its dispatch log" in text

    _drive(app, check)


def test_q_quits(settings, monkeypatch):
    monkeypatch.setattr(queue_config, "DISPATCH_LOG_DIR", settings.dispatch_logs)
    app = watch.WatchApp(settings, pid_alive=_alive())

    async def _go():
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            assert app.is_running
            await pilot.press("q")
            await pilot.pause()
            assert not app.is_running

    asyncio.run(_go())


def test_hud_snapshot(settings, fleet, capsys):
    """The text snapshot §3 asks for: two fixture runs, one alive and one dead."""
    app = watch.WatchApp(settings, pid_alive=_alive(111))
    text = _drive(app, lambda pilot: screen_text(app))
    assert "● Chat buttons" in text and "◌ Model inventory" in text
    # The console is cp1252 and can't print ●/◌ — raw utf-8 to the fd, plus a copy
    # under .devin-scratch/ (gitignored scratch) so the snapshot survives the run.
    scratch = config.REPO_ROOT / ".devin-scratch" / "watch-hud.txt"
    scratch.parent.mkdir(exist_ok=True)
    scratch.write_text(text, encoding="utf-8")
    with capsys.disabled():
        sys.stdout.buffer.write(text.encode("utf-8", "replace") + b"\n")


# ---- hidden workers (Headless Overseers directive) --------------------------------


def _worker_events_file(settings, name="overseer_events.jsonl", *recs):
    path = settings.state_dir / name
    path.write_text("".join(json.dumps(r) + "\n" for r in recs), encoding="utf-8")
    return path


def _event(worker, text, level="info", kind="message", ts=None):
    return {"ts": ts or datetime.now().astimezone().isoformat(timespec="seconds"),
            "worker": worker, "level": level, "kind": kind, "text": text}


def test_hidden_workers_are_listed_with_alive_state(settings, fleet):
    snap = watch.collect(settings, pid_alive=_alive(111))
    workers = {w.key: w for w in snap.workers}
    assert "devin-overseer" in workers and "claude-controller" in workers
    assert workers["devin-overseer"].alive is False       # no driver lock file
    assert workers["claude-controller"].alive is False    # nobody holds the lease
    run = workers.get("run:AgentFlow/Chat_Buttons_Directive.md")
    assert run is not None and run.alive is True
    assert "Model_Inventory" not in str(workers.keys())   # dead runs are not workers


def test_the_driver_lock_marks_the_overseer_alive(settings, fleet):
    (settings.state_dir / "overseer-driver.lock").write_text("777", encoding="utf-8")
    snap = watch.collect(settings, pid_alive=_alive(111, 777))
    workers = {w.key: w for w in snap.workers}
    assert workers["devin-overseer"].alive is True


def test_worker_events_merge_into_the_snapshot_newest_first(settings, fleet):
    now = datetime.now().astimezone()
    _worker_events_file(settings, "overseer_events.jsonl",
                        _event("devin-overseer", "beat: 1 waiting", kind="beat",
                               ts=(now - timedelta(minutes=1)).isoformat(timespec="seconds")),
                        _event("devin-overseer", "quota hit", level="alert", kind="quota",
                               ts=now.isoformat(timespec="seconds")))
    _worker_events_file(settings, "controller_events.jsonl",
                        _event("claude-controller", "beat ran", kind="result",
                               ts=(now - timedelta(seconds=30)).isoformat(timespec="seconds")))
    snap = watch.collect(settings, pid_alive=_alive(111))
    assert [e.worker for e in snap.events] == ["devin-overseer", "claude-controller",
                                             "devin-overseer"]
    assert snap.events[0].level == "alert"


def test_worker_events_render_in_the_feed(settings, fleet):
    _worker_events_file(settings, "overseer_events.jsonl",
                        _event("devin-overseer", "checking the queue"))
    _worker_events_file(settings, "controller_events.jsonl",
                        _event("claude-controller", "beat triggered: mail"))
    app = watch.WatchApp(settings, pid_alive=_alive(111))

    def check(pilot):
        text = screen_text(app)
        assert "devin-overseer: checking the queue" in text
        assert "claude-controller: beat triggered: mail" in text
        assert "devin-overseer" in text.split("RUNS")[0]   # the workers pane shows them

    _drive(app, check)


def test_o_opens_the_highlighted_workers_event_log(settings, fleet):
    _worker_events_file(settings, "overseer_events.jsonl",
                        _event("devin-overseer", "beat: 1 waiting", kind="beat"))
    app = watch.WatchApp(settings, pid_alive=_alive(111))

    async def _go():
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await pilot.press("o")
            await pilot.pause()
            detail = "\n".join(str(getattr(l, "text", l))
                               for l in app.query_one("#detail").lines)
            assert "devin-overseer" in detail
            assert "beat: 1 waiting" in detail
            assert app._detail == ("worker", "devin-overseer")

    asyncio.run(_go())


def test_enter_on_a_worker_opens_its_log_too(settings, fleet):
    _worker_events_file(settings, "controller_events.jsonl",
                        _event("claude-controller", "session abc123 result"))
    app = watch.WatchApp(settings, pid_alive=_alive(111))

    async def _go():
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            workers = app.query_one("#workers", OptionList)
            workers.focus()
            workers.highlighted = 1            # claude-controller
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            detail = "\n".join(str(getattr(l, "text", l))
                               for l in app.query_one("#detail").lines)
            assert "claude-controller" in detail and "session abc123 result" in detail

    asyncio.run(_go())


def test_worker_events_survive_a_missing_overseer_events_file(settings):
    """The watch pane reads through the rotation gap: once the janitor
    quarantines overseer_events.jsonl the driver's next emit recreates it, so
    a missing file yields no rows - not an error - and the surviving
    controller stream still merges in."""
    from agentflow_loop import tui_workers
    _worker_events_file(settings, "controller_events.jsonl",
                        _event("claude-controller", "beat ran"))
    events = tui_workers.worker_events(settings)
    assert [e.worker for e in events] == ["claude-controller"]
    assert tui_workers.worker_events(settings, limit=0) == ()
