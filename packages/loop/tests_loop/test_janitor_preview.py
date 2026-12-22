"""Bounded/streaming dry-run preview behavior."""

import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from agentflow_loop import janitor
from agentflow_loop.cli_commands import janitor as janitor_cli
from directive_queue_mcp.worktree_owner import mark_owned

NOW = datetime(2026, 10, 10, 15, 0, 0, tzinfo=timezone.utc)


def settings(tmp_path, cfg=None):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return SimpleNamespace(state_dir=tmp_path / "sd", workspace=ws,
                           protected=frozenset(), janitor=cfg or {})


class Clock:
    def __init__(self):
        self.value = 0.0

    def __call__(self):
        return self.value


class AdvancingGit:
    """A clean/pushed answer that spends the preview clock inside the first row."""

    def __init__(self, clock):
        self.clock = clock

    def __call__(self, repo, *args):
        if args[0] == "status":
            self.clock.value = 10.0
            return (0, "## x...origin/x")
        return (0, "")


def directive_text(status, branch):
    return ("# Thing Directive\n\n<!-- queue:start -->\n## Queue\n\n"
            "| Field | Value |\n|---|---|\n"
            f"| Status | {status} |\n"
            f"| Branch | {branch} |\n\n"
            "**Status log**\n- created\n<!-- queue:end -->\n")


def make_rows(tmp_path, count=3):
    root = tmp_path / "wt"
    root.mkdir(exist_ok=True)
    proc = {"pid": 1, "ppid": 0, "name": "System", "created": NOW.timestamp(),
            "cmdline": "system idle"}
    clock = Clock()
    git = AdvancingGit(clock)
    for i in range(count):
        stem = f"Thing_{i}_Directive"
        branch = f"directive/repo-thing-{i}-directive"
        slug = f"repo-thing-{i}-directive"
        name = f"Repo--{slug}"
        repo = tmp_path / "ws" / "Repo"
        directive = repo / "docs" / "directives" / f"{stem}.md"
        directive.parent.mkdir(parents=True, exist_ok=True)
        directive.write_text(directive_text("Done", branch), encoding="utf-8")
        path = root / name
        path.mkdir(parents=True)
        admin = repo / ".git" / "worktrees" / name
        admin.mkdir(parents=True, exist_ok=True)
        (path / ".git").write_text(f"gitdir: {admin}\n", encoding="utf-8")
        mark_owned(path, branch)                 # the queue made it (service._dispatch)
        old = (NOW - timedelta(hours=3)).timestamp()
        os.utime(path, (old, old))
    sm = SimpleNamespace(worktrees_root=lambda: root, git=git,
                         pid_alive=lambda pid: False,
                         list_processes=lambda: [proc],
                         is_protected=lambda r: False,
                         repos=lambda: [], temp_root=lambda: tmp_path / "temp")
    return sm, clock


def test_preview_stops_at_budget_names_the_row_and_writes_no_cursor_state(tmp_path):
    st = settings(tmp_path)
    sm, clock = make_rows(tmp_path)
    events = []
    out = janitor.janitor_pass(
        st, NOW, dry_run=True, kinds={"done_worktrees"}, seams=sm, clock=clock,
        budget_s=1.0,
        kind_done=lambda name, counts, secs: events.append((name, counts, secs)))
    assert out["deferred"] == [
        "done_worktrees: preview budget spent at row 1 of 3"]
    assert events and events[0][0] == "done_worktrees"
    assert events[0][1] == (0, 0, 1)
    state = tmp_path / "sd" / "janitor"
    assert not (state / "cursors.json").exists()
    assert not (state / "done_worktrees_skips.json").exists()
    assert not (state / "dir_sizes.json").exists()
    assert not (tmp_path / "sd" / "janitor.jsonl").exists()


def test_full_preview_preserves_the_old_unbounded_contract(tmp_path):
    st = settings(tmp_path)
    sm, clock = make_rows(tmp_path)
    out = janitor.janitor_pass(st, NOW, dry_run=True,
                               kinds={"done_worktrees"}, seams=sm, clock=clock,
                               budget_s=1.0, preview_full=True)
    assert len(out["reaped"]) == 3
    assert not out.get("deferred")


def test_kind_done_streams_in_kind_order(tmp_path):
    st = settings(tmp_path)
    root = tmp_path / "wt"
    root.mkdir()
    proc = {"pid": 1, "ppid": 0, "name": "System", "created": NOW.timestamp(),
            "cmdline": ""}
    sm = SimpleNamespace(worktrees_root=lambda: root,
                         git=lambda repo, *a: (0, ""),
                         pid_alive=lambda pid: False,
                         list_processes=lambda: [proc],
                         is_protected=lambda r: False,
                         repos=lambda: [], temp_root=lambda: tmp_path / "temp")
    events = []
    janitor.janitor_pass(
        st, NOW, dry_run=True, kinds={"ledgers", "done_worktrees"}, seams=sm,
        clock=lambda: 0.0, budget_s=10.0,
        kind_done=lambda name, counts, secs: events.append(name))
    assert events == ["ledgers", "done_worktrees"]


def test_budget_zero_requires_full(tmp_path, monkeypatch, capsys):
    st = settings(tmp_path)
    monkeypatch.setattr(janitor_cli, "load_settings", lambda: st)
    args = SimpleNamespace(report=False, json=False, dry_run=True, apply=False,
                           kind="done_worktrees", budget_s=0.0, full=False)
    assert janitor_cli.dispatch(args) == 2
    assert "--full" in capsys.readouterr().err
