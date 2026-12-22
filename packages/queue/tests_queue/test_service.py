import dataclasses
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import stale as stale_mod
from directive_queue_mcp import (admission, claim_retry, config, dispatch_txn,
                                 head_resolve, queue_block as qb, relay,
                                 runner, service, store)
from tests_queue.conftest import run_git


class FakeProc:
    """Stands in for the Popen runner.launch returns: a pid plus a pollable exit code
    (None = still running, anything else = already dead)."""
    def __init__(self, pid, exit_code=None):
        self.pid = pid
        self._exit_code = exit_code
    def poll(self):
        return self._exit_code


@pytest.fixture
def ws(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WORKSPACE_ROOT", repo.parent)
    monkeypatch.setattr(config, "WORKTREES_ROOT", tmp_path / "wt")
    monkeypatch.setattr(config, "DISPATCH_LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset())
    # An install whose agentflow.toml sets [queue] commit_status = true commits each
    # status write on the fixture repo's main mid-dispatch, moving it under the
    # base-resolution assertions. That feature has its own suite (test_commit_status.py).
    monkeypatch.setattr(config, "commit_status_enabled", lambda env=None: False)
    monkeypatch.setattr(config, "DEVIN_BASE_CONFIG", tmp_path / "no_such_devin_config.json")
    monkeypatch.setattr(runner, "resolve_cli", lambda agent: f"C:/bin/{agent}.exe")
    monkeypatch.setattr(runner, "SPAWN_CHECK_SECONDS", 0)
    launched = []
    monkeypatch.setattr(runner, "launch", lambda cmd, cwd, log, **kw: launched.append((cmd, cwd)) or FakeProc(999))
    # devin_cli_mcp is importable in the workspace env, so without these fakes a
    # devin dispatch would snapshot the real session DB and spawn a real watcher.
    try:
        from devin_cli_mcp import dispatch as devin_dispatch, registry as devin_registry
    except ImportError:
        pass
    else:
        monkeypatch.setattr(devin_registry, "sessions_for", lambda wd: [])
        monkeypatch.setattr(devin_dispatch, "supervise_launched",
                            lambda *a, **k: SimpleNamespace(note=None))
    return repo, launched


def add_directive(repo, status=None, assigned=None, name="Phase_1_Directive.md",
                  depends=None, base_commit=None, parent=None, depth=0, needs=None,
                  branch=None, base_branch=None, pipeline=None):
    path = repo / "docs" / "directives" / name
    path.parent.mkdir(parents=True, exist_ok=True)   # 'rebuild/X.md' fixtures
    body = "# Phase 1\n"
    if needs is not None:
        body += "\n## Sandbox needs\n\n" + "".join(f"- {rule}\n" for rule in needs)
    if status:
        body += "\n" + qb.render(qb.QueueState(
            status, assigned, depends_on=list(depends or ()), base_commit=base_commit,
            parent=parent, depth=depth, branch=branch, base_branch=base_branch,
            pipeline=pipeline)) + "\n"
    path.write_text(body, encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "directive")
    # The claim check reads origin's queue block, so committed fixtures push:
    # a directive origin has never seen cannot be claimed (fail-closed).
    run_git(repo, "push", "-q", "origin", "main")
    return path


def test_agent_can_queue(ws):
    repo, _ = ws
    add_directive(repo)
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Queued", None, assigned_to="claude", actor="devin")
    assert out["status"] == "Queued"


def test_set_status_backfills_a_prose_depends_on_line(ws):
    """The prose `Depends on:` line gates nothing until it reaches the row - a
    Queued write on a directive whose block has no row backfills it and says so."""
    repo, _ = ws
    path = repo / "docs" / "directives" / "Beat_Directive.md"
    path.write_text("# Beat\n\nDepends on: `Overseer_Terminal_Directive.md` merged\n\n"
                    + qb.render(qb.QueueState("Draft", "devin")) + "\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "directive")
    out = service.set_status("DemoRepo", "Beat_Directive.md", "Queued", "Draft",
                             actor="robert-claude")
    assert out["status"] == "Queued", out
    state = store.read_state(path)
    assert state.depends_on == ["Overseer_Terminal_Directive.md"]
    assert "backfilled Depends on from prose: Overseer_Terminal_Directive.md" in state.log[-1]


def test_set_status_never_overwrites_a_handwritten_depends_on_row(ws):
    repo, _ = ws
    path = repo / "docs" / "directives" / "Kept_Directive.md"
    path.write_text("# Kept\n\nDepends on: `Other_Directive.md` merged\n\n"
                    + qb.render(qb.QueueState("Draft", "devin",
                                              depends_on=["Hand_Directive.md"])) + "\n",
                    encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "directive")
    out = service.set_status("DemoRepo", "Kept_Directive.md", "Queued", "Draft",
                             actor="robert-claude")
    assert out["status"] == "Queued", out
    state = store.read_state(path)
    assert state.depends_on == ["Hand_Directive.md"]
    assert "backfilled" not in state.log[-1]


def test_set_status_does_not_backfill_on_an_approved_write(ws):
    repo, _ = ws
    path = repo / "docs" / "directives" / "Late_Directive.md"
    path.write_text("# Late\n\nDepends on: `Other_Directive.md` merged\n\n"
                    + qb.render(qb.QueueState("Queued", "devin")) + "\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "directive")
    out = service.set_status("DemoRepo", "Late_Directive.md", "Approved", "Queued",
                             actor="robert-claude")
    assert out["status"] == "Approved", out
    assert store.read_state(path).depends_on == []


def test_set_status_without_a_prose_depends_on_line_writes_no_row(ws):
    repo, _ = ws
    path = add_directive(repo, "Draft", "devin")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Queued", "Draft",
                             actor="robert-claude")
    assert out["status"] == "Queued", out
    assert store.read_state(path).depends_on == []


def test_approve_dispatches_claude_into_worktree(ws, tmp_path):
    repo, launched = ws
    path = add_directive(repo, "Queued", "claude")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert out["branch"] == "directive/demorepo-phase-1-directive"
    assert out["pid"] == 999
    cmd, cwd = launched[0]
    assert cmd[0] == "C:/bin/claude.exe" and "--strict-mcp-config" in cmd
    assert cwd == tmp_path / "wt" / "DemoRepo--demorepo-phase-1-directive"
    assert store.read_state(path).branch == "directive/demorepo-phase-1-directive"


def test_approve_dispatches_devin_with_per_run_permissions_config(ws, tmp_path):
    repo, launched = ws
    add_directive(repo, "Queued", "devin")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert out["pid"] == 999
    cmd, cwd = launched[0]
    assert cmd[0] == "C:/bin/devin.exe"
    assert "--config" in cmd
    devin_config_path = Path(cmd[cmd.index("--config") + 1])
    assert devin_config_path.name.endswith(".devin.json")
    payload = json.loads(devin_config_path.read_text(encoding="utf-8"))
    branch = "directive/demorepo-phase-1-directive"
    assert f"Exec(git push origin {branch})" in payload["permissions"]["allow"]
    assert f"Exec(git push -u origin {branch})" in payload["permissions"]["allow"]
    assert "Exec(git push)" not in payload["permissions"]["deny"]
    assert "Exec(git push origin main)" in payload["permissions"]["deny"]
    assert "Exec(git merge )" in payload["permissions"]["deny"]
    assert "mcp__directive-queue__set_directive_status" in payload["permissions"]["allow"]

    runs_path = config.DISPATCH_LOG_DIR / "runs.jsonl"
    lines = runs_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["repo"] == "DemoRepo"
    assert record["file"] == "Phase_1_Directive.md"
    assert record["agent"] == "devin"
    assert record["pid"] == 999


def test_the_dispatch_note_names_the_runs_agent_id(ws, monkeypatch):
    """The -> In progress note's `agent_id=` is the join key silver and the
    trajectory harvester use: spawn_env mints it before the claim write, so the
    same ulid lands in the launched env, runs.jsonl and the Devin run record."""
    from devin_cli_mcp import dispatch as devin_dispatch
    from agentflow_loop import silver

    repo, _ = ws
    env, adopted = {}, {}
    monkeypatch.setattr(
        runner, "launch",
        lambda cmd, cwd, log, **kw: env.update(kw.get("extra_env") or {})
        or FakeProc(999))
    monkeypatch.setattr(
        devin_dispatch, "supervise_launched",
        lambda *a, **k: adopted.update(k) or SimpleNamespace(note=None))
    path = add_directive(repo, "Queued", "devin")
    out = service.approve("DemoRepo", "Phase_1_Directive.md",
                          actor="robert-claude")
    assert out["status"] == "In progress", out

    note = next(l for l in store.read_state(path).log if "→ In progress" in l)
    m = re.search(r"; agent_id=([0-9A-HJKMNP-TV-Z]{26})\b", note)
    assert m is not None, note
    agent_id = m.group(1)
    # the same ulid on every other per-dispatch record
    assert env.get("AGENTFLOW_AGENT_ID") == agent_id
    assert adopted["agent_id"] == agent_id
    record = json.loads(
        (config.DISPATCH_LOG_DIR / "runs.jsonl").read_text(
            encoding="utf-8").splitlines()[0])
    assert record["agent_id"] == agent_id
    # and the note tail changes nothing for the workdir parser
    assert silver._worktree_of(note) == out["workdir"]


def test_approve_notes_the_manifest_files_copied_into_the_worktree(ws, tmp_path):
    """A gitignored generated file the manifest names is copied into the
    worktree, and the dispatch's status note says what was copied - the note is
    where a dead run gets diagnosed, and 'the file was never there' is exactly
    what killed the Studio auto runs on 2026-09-23."""
    repo, _ = ws
    manifest = repo / ".agentflow" / "worktree-files"
    manifest.parent.mkdir()
    manifest.write_text("gen/game.json\n", encoding="utf-8")
    path = add_directive(repo, "Queued", "claude")
    # gen/ stays untracked - gitignored in a real repo - so git alone never
    # brings it into the worktree.
    (repo / "gen").mkdir()
    (repo / "gen" / "game.json").write_text("{}\n", encoding="utf-8")

    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "In progress", out
    assert (Path(out["workdir"]) / "gen" / "game.json").exists()
    assert "copied gen/game.json" in path.read_text(encoding="utf-8")


def _focus_board(tmp_path, *, focus="Demo", repo_path=None):
    """A projects.yaml naming a focused project whose folders cover repo_path."""
    board = tmp_path / "projects.yaml"
    board.write_text(
        f"focus: {focus}\nprojects:\n  - name: {focus}\n    tier: active\n"
        f'    path: "{Path(repo_path).as_posix()}"\n', encoding="utf-8")
    return SimpleNamespace(board_file=board, board_focus_local=())


def _pack_spy(monkeypatch):
    """pack_for, watched: records the repos it is asked to pack."""
    from agentflow_loop import focus_pack
    calls = []
    monkeypatch.setattr(focus_pack, "pack_for",
                        lambda repo, root, **kw: calls.append(repo) or "PACK-BODY")
    return calls


def test_a_dispatch_into_the_focused_family_gets_the_repo_pack(ws, tmp_path, monkeypatch):
    """Focus_Pack_Context_Directive §3.4: a dispatch whose repo is in the focused
    family carries the pack in its prompt (membership-only gate until
    Focus_Levels_Admission's level state lands)."""
    repo, launched = ws
    monkeypatch.setattr(service.admission, "_load_settings",
                        lambda: _focus_board(tmp_path, repo_path=repo), raising=False)
    calls = _pack_spy(monkeypatch)
    add_directive(repo, "Queued", "claude")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert calls == ["DemoRepo"]
    cmd, _ = launched[0]
    prompt = cmd[cmd.index("-p") + 1]
    assert "Context on this repo:" in prompt and "PACK-BODY" in prompt


def test_a_dispatch_outside_the_family_never_calls_pack_for(ws, tmp_path, monkeypatch):
    repo, launched = ws
    monkeypatch.setattr(service.admission, "_load_settings",
                        lambda: _focus_board(tmp_path, focus="Other",
                                             repo_path=tmp_path / "OtherRepo"),
                        raising=False)
    calls = _pack_spy(monkeypatch)
    add_directive(repo, "Queued", "claude")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert calls == []
    cmd, _ = launched[0]
    assert "Context on this repo:" not in cmd[cmd.index("-p") + 1]


def test_a_dispatch_with_no_install_settings_never_calls_pack_for(ws, monkeypatch):
    """A settings-less install (admission._load_settings -> None) dispatches
    with no pack - the same fail-soft posture the wip holds take."""
    repo, launched = ws
    monkeypatch.setattr(service.admission, "_load_settings", lambda: None, raising=False)
    calls = _pack_spy(monkeypatch)
    add_directive(repo, "Queued", "claude")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert calls == []


def test_devin_dispatch_snapshots_before_launch_and_adopts_after(ws, monkeypatch):
    """The queue keeps launching; the harness adopts the live process after the
    spawn check, with the session set snapshotted before the process existed."""
    repo, launched = ws
    add_directive(repo, "Queued", "devin")
    from devin_cli_mcp import dispatch as devin_dispatch, registry as devin_registry

    events = []
    monkeypatch.setattr(
        devin_registry, "sessions_for",
        lambda wd: events.append("snapshot") or [SimpleNamespace(id="old-session")])
    monkeypatch.setattr(
        runner, "launch",
        lambda cmd, cwd, log, **kw: events.append("launch") or FakeProc(999))

    seen = {}

    def fake_supervise(repo_, directive_path, worktree, branch, pid, log_path,
                       *, before_sessions, model=None, devin_config=None,
                       agent_id=None):
        events.append("adopt")
        seen.update(before=before_sessions, pid=pid, branch=branch,
                    config=devin_config, agent_id=agent_id)
        return SimpleNamespace(note=None)

    monkeypatch.setattr(devin_dispatch, "supervise_launched", fake_supervise)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress" and out["pid"] == 999
    assert events == ["snapshot", "launch", "adopt"]
    assert seen["before"] == {"old-session"}
    assert seen["pid"] == 999
    assert seen["branch"] == "directive/demorepo-phase-1-directive"
    assert seen["config"] is not None and str(seen["config"]).endswith(".devin.json")   # the resume must reuse it
    assert re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{26}", seen["agent_id"])   # the note's ulid
    assert "note" not in out


def test_an_adopt_failure_still_returns_a_successful_dispatch(ws, monkeypatch):
    """Supervision is best-effort: a harness that throws notes the result and
    never fails a dispatch that already launched."""
    repo, _ = ws
    add_directive(repo, "Queued", "devin")
    from devin_cli_mcp import dispatch as devin_dispatch

    def boom(*a, **k):
        raise RuntimeError("harness blew up")

    monkeypatch.setattr(devin_dispatch, "supervise_launched", boom)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress" and out["pid"] == 999
    assert "unsupervised" in out["note"]
    assert "harness blew up" in out["note"]


def test_the_harnesses_own_unsupervised_note_reaches_the_result(ws, monkeypatch):
    repo, _ = ws
    add_directive(repo, "Queued", "devin")
    from devin_cli_mcp import dispatch as devin_dispatch
    monkeypatch.setattr(
        devin_dispatch, "supervise_launched",
        lambda *a, **k: SimpleNamespace(note="running unsupervised: supervisor could not launch (x)"))
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress"
    assert out["note"] == "running unsupervised: supervisor could not launch (x)"


def test_devin_dispatch_without_the_harness_runs_unsupervised(ws, monkeypatch):
    """An install lacking devin_cli_mcp still dispatches — unsupervised, with a
    note saying so."""
    repo, _ = ws
    add_directive(repo, "Queued", "devin")
    from devin_cli_mcp import registry as devin_registry

    def absent(wd):
        raise ImportError("No module named 'devin_cli_mcp'")

    monkeypatch.setattr(devin_registry, "sessions_for", absent)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress" and out["pid"] == 999
    assert "not installed" in out["note"]


def test_a_claude_dispatch_never_touches_the_harness(ws, monkeypatch):
    repo, launched = ws
    add_directive(repo, "Queued", "claude")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress" and "note" not in out


def capture_launch_env(monkeypatch):
    """A runner.launch fake that records the workdir and extra_env it was given."""
    seen = {}
    monkeypatch.setattr(runner, "launch",
                        lambda cmd, cwd, log, **kw: seen.update(
                            cwd=cwd, env=kw.get("extra_env") or {}) or FakeProc(999))
    return seen


def test_a_devin_dispatch_gets_in_worktree_temp_dirs(ws, tmp_path, monkeypatch):
    """%TEMP% writes from a dispatched run land in <workdir>/.devin-scratch/ -
    outside it they need a permission grant the run does not have. The pytest
    basetemp under it is forward-slash (a backslash Windows path unquoted in a
    POSIX shell has its backslashes eaten outright - live evidence: a stray
    directory with every backslash in its full path stripped, found under
    AgentFlow--agentflow-auto-untested-module-packages-loo-933408) and is created
    up front, not left for pytest to make lazily on first use."""
    repo, _ = ws
    add_directive(repo, "Queued", "devin")
    seen = capture_launch_env(monkeypatch)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    scratch = Path(seen["cwd"]) / ".devin-scratch"
    assert seen["env"]["TMP"] == str(scratch / "tmp")
    assert seen["env"]["TEMP"] == str(scratch / "tmp")
    assert seen["env"]["TMPDIR"] == str(scratch / "tmp")
    assert seen["env"]["PYTEST_ADDOPTS"] == f"--basetemp={(scratch / 'pytest').as_posix()}"
    assert "\\" not in seen["env"]["PYTEST_ADDOPTS"]
    assert (scratch / "tmp").is_dir()
    assert (scratch / "pytest").is_dir()


def test_a_claude_dispatch_gets_no_scratch_env(ws, monkeypatch):
    repo, _ = ws
    add_directive(repo, "Queued", "claude")
    seen = capture_launch_env(monkeypatch)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    for var in ("TMP", "TEMP", "TMPDIR", "PYTEST_ADDOPTS"):
        assert var not in seen["env"]
    assert not (Path(seen["cwd"]) / ".devin-scratch").exists()


def _admission_settings(monkeypatch, settings):
    """_load_settings answers `settings` on the conftest's stubbed admission
    module - the dispatch-env tests below steer worker_count through it."""
    monkeypatch.setattr(service.admission, "_load_settings",
                        lambda: settings, raising=False)


def test_a_devin_dispatch_carries_the_resolved_n_in_pytest_addopts(
        ws, tmp_path, monkeypatch):
    """worker_count() resolving N>1 puts `-n N` in the run's PYTEST_ADDOPTS -
    the same -n the verify lane computes, riding the env seam so a run's
    self-check parallelizes without the prompt ever naming the flag."""
    repo, _ = ws
    _admission_settings(monkeypatch, SimpleNamespace(verify={"workers": 4}))
    # worker_decision's item-7 reserve cap reads the host's real free RAM
    # otherwise: pin it roomy so the resolved 4 survives a starved box (and
    # the core count, whose reserve would cap a small host).
    monkeypatch.setattr("agentflow_loop.resources.free_ram_gb", lambda: 64.0)
    monkeypatch.setattr("agentflow_loop.verify_workers.os.cpu_count", lambda: 16)
    monkeypatch.setattr(service.xdist_probe, "repo_has_xdist", lambda *r: True)
    add_directive(repo, "Queued", "devin")
    seen = capture_launch_env(monkeypatch)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    scratch = Path(seen["cwd"]) / ".devin-scratch"
    assert seen["env"]["PYTEST_ADDOPTS"] == \
        f"--basetemp={(scratch / 'pytest').as_posix()} -n 4"


def test_a_devin_dispatch_inherits_the_office_hours_worker_cap(
        ws, tmp_path, monkeypatch):
    """There is no second dispatch-side worker policy: at ten in the morning the
    same worker_decision ceiling verify uses lowers the self-check fan-out in
    PYTEST_ADDOPTS (here the resolved 4 becomes the floor-2 cap)."""
    repo, _ = ws
    from agentflow_loop import office_hours
    monkeypatch.setattr(office_hours, "_local_now",
                        lambda: datetime(2026, 1, 5, 10, 0))
    _admission_settings(monkeypatch, SimpleNamespace(verify={"workers": 4}))
    monkeypatch.setattr("agentflow_loop.resources.free_ram_gb", lambda: 64.0)
    monkeypatch.setattr("agentflow_loop.verify_workers.os.cpu_count", lambda: 16)
    monkeypatch.setattr(service.xdist_probe, "repo_has_xdist", lambda *r: True)
    add_directive(repo, "Queued", "devin")
    seen = capture_launch_env(monkeypatch)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    scratch = Path(seen["cwd"]) / ".devin-scratch"
    assert seen["env"]["PYTEST_ADDOPTS"] == \
        f"--basetemp={(scratch / 'pytest').as_posix()} -n 2"


def test_a_devin_dispatch_carries_no_n_when_the_repo_lacks_xdist(
        ws, tmp_path, monkeypatch):
    """Live 2026-10-04: -n into a repo without pytest-xdist made pytest (and the
    repo's pre-push hook) exit 4. Workers resolve 4, the repo has no xdist ->
    PYTEST_ADDOPTS stays the bare basetemp pin."""
    repo, _ = ws
    _admission_settings(monkeypatch, SimpleNamespace(verify={"workers": 4}))
    # Same free-RAM pin: the premise is workers resolve 4 regardless of host.
    monkeypatch.setattr("agentflow_loop.resources.free_ram_gb", lambda: 64.0)
    monkeypatch.setattr("agentflow_loop.verify_workers.os.cpu_count", lambda: 16)
    add_directive(repo, "Queued", "devin")
    seen = capture_launch_env(monkeypatch)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    scratch = Path(seen["cwd"]) / ".devin-scratch"
    assert seen["env"]["PYTEST_ADDOPTS"] ==         f"--basetemp={(scratch / 'pytest').as_posix()}"


def test_a_devin_dispatch_carries_no_n_flag_when_workers_resolves_one(
        ws, tmp_path, monkeypatch):
    """A resolved 1 keeps PYTEST_ADDOPTS byte-for-byte what it was - `-n 1`
    would spin up a real xdist controller+worker pair for nothing."""
    repo, _ = ws
    _admission_settings(monkeypatch, SimpleNamespace(verify={"workers": 1}))
    add_directive(repo, "Queued", "devin")
    seen = capture_launch_env(monkeypatch)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    scratch = Path(seen["cwd"]) / ".devin-scratch"
    assert seen["env"]["PYTEST_ADDOPTS"] == \
        f"--basetemp={(scratch / 'pytest').as_posix()}"


def test_agentflow_suite_serial_env_suppresses_the_dispatch_n_flag(
        ws, tmp_path, monkeypatch):
    """The no-config kill switch: AGENTFLOW_SUITE_SERIAL truthy in the
    dispatcher's env means no `-n` even when worker_count would resolve >1."""
    repo, _ = ws
    _admission_settings(monkeypatch, SimpleNamespace(verify={"workers": 4}))
    # Keep the premise honest on a starved host: workers would resolve >1.
    monkeypatch.setattr("agentflow_loop.resources.free_ram_gb", lambda: 64.0)
    monkeypatch.setenv("AGENTFLOW_SUITE_SERIAL", "1")
    add_directive(repo, "Queued", "devin")
    seen = capture_launch_env(monkeypatch)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    scratch = Path(seen["cwd"]) / ".devin-scratch"
    assert seen["env"]["PYTEST_ADDOPTS"] == \
        f"--basetemp={(scratch / 'pytest').as_posix()}"


def test_dispatch_suite_workers_defaults_serial_without_an_install(monkeypatch):
    """No settings resolution (standalone queue install, stubbed admission, a
    settings probe that fails) means 1: no `-n` ever reaches the env."""
    monkeypatch.delenv("AGENTFLOW_SUITE_SERIAL", raising=False)
    assert service._dispatch_suite_workers() == 1
    monkeypatch.setenv("AGENTFLOW_SUITE_SERIAL", "1")
    assert service._dispatch_suite_workers() == 1


# --- the dispatch's --timeout (Agent_Resource_Tracking item 8) ------------------
# [verify] test_timeout_s rides the same PYTEST_ADDOPTS seam as `-n`: a run's
# own pytest gets --timeout so one hung test fails instead of holding a worker.
# Same probe rule: only into a repo whose own env carries pytest-timeout.


def test_dispatch_test_timeout_defaults_300_and_honours_the_config(monkeypatch):
    """No settings resolution means the documented default; an explicit
    [verify] test_timeout_s wins; 0 disables the flags entirely."""
    assert service._dispatch_test_timeout() == 300
    _admission_settings(monkeypatch, SimpleNamespace(verify={"test_timeout_s": 90}))
    assert service._dispatch_test_timeout() == 90
    _admission_settings(monkeypatch, SimpleNamespace(verify={"test_timeout_s": 0}))
    assert service._dispatch_test_timeout() == 0
    _admission_settings(monkeypatch, SimpleNamespace(verify={}))
    assert service._dispatch_test_timeout() == 300
    _admission_settings(monkeypatch, SimpleNamespace(verify=None))
    assert service._dispatch_test_timeout() == 300


def test_a_devin_dispatch_carries_the_timeout_flags_when_the_repo_has_the_plugin(
        ws, tmp_path, monkeypatch):
    repo, _ = ws
    _admission_settings(monkeypatch, SimpleNamespace(verify={"test_timeout_s": 90}))
    monkeypatch.setattr(service.xdist_probe, "repo_has_timeout", lambda *r: True)
    add_directive(repo, "Queued", "devin")
    seen = capture_launch_env(monkeypatch)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    addopts = seen["env"]["PYTEST_ADDOPTS"]
    assert " --timeout=90" in addopts
    assert ("--timeout-method=thread" in addopts) == (os.name == "nt")


def test_a_devin_dispatch_carries_no_timeout_without_the_plugin(
        ws, tmp_path, monkeypatch):
    """Same rule as `-n`: --timeout into a repo without pytest-timeout makes
    pytest exit 4 on the unrecognized flag."""
    repo, _ = ws
    _admission_settings(monkeypatch, SimpleNamespace(verify={"test_timeout_s": 90}))
    add_directive(repo, "Queued", "devin")
    seen = capture_launch_env(monkeypatch)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert "--timeout" not in seen["env"]["PYTEST_ADDOPTS"]


def test_a_zero_timeout_adds_no_flags(ws, tmp_path, monkeypatch):
    repo, _ = ws
    _admission_settings(monkeypatch, SimpleNamespace(verify={"test_timeout_s": 0}))
    monkeypatch.setattr(service.xdist_probe, "repo_has_timeout", lambda *r: True)
    add_directive(repo, "Queued", "devin")
    seen = capture_launch_env(monkeypatch)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert "--timeout" not in seen["env"]["PYTEST_ADDOPTS"]


def capture_launch_full(monkeypatch):
    """A runner.launch fake that records the cmd, cwd and extra_env it was given -
    capture_launch_env drops cmd, which the config-file assertions below need to
    find the run's --config path."""
    seen = {}
    def fake(cmd, cwd, log, **kw):
        seen.update(cmd=cmd, cwd=cwd, env=kw.get("extra_env") or {})
        return FakeProc(999)
    monkeypatch.setattr(runner, "launch", fake)
    return seen


def _set_state_dir_config(tmp_path, monkeypatch, state_dir):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f'[install]\nname = "t"\nstate_dir = "{state_dir.as_posix()}"\n',
                   encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))


def test_devin_dispatch_basetemp_lives_outside_the_checkout_when_state_dir_is_set(
        ws, tmp_path, monkeypatch):
    """When AGENTFLOW_CONFIG resolves an install.state_dir, a dispatched devin run's
    pytest basetemp lives under <state_dir>/pt/<10-hex>, not under the worktree - an
    in-worktree basetemp is what made every AgentFlow fixture that builds an
    install.state_dir fail agentflow_loop.config.load's outside-the-checkout guard, so
    a dispatched full-suite run died with ~174 spurious fixture errors (Small_Fixes_3,
    found live on the Tower 2026-09-26). The root is short and the run dir is a 10-hex
    hash, not the old dispatch_scratch/<descriptive-slug>/pytest shape - that shape put
    the basetemp past Windows MAX_PATH and "scratch" in the path tripped a prompt test
    (Decision_Telemetry, Smart_ID_Key, 2026-09-26)."""
    repo, _ = ws
    state_dir = tmp_path / "state"
    _set_state_dir_config(tmp_path, monkeypatch, state_dir)
    add_directive(repo, "Queued", "devin")
    seen = capture_launch_full(monkeypatch)

    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "In progress", out
    addopts = seen["env"]["PYTEST_ADDOPTS"]
    assert addopts.startswith("--basetemp=")
    basetemp = Path(addopts[len("--basetemp="):])
    assert basetemp.parent == state_dir / "pt"
    assert re.fullmatch(r"[0-9a-f]{10}", basetemp.name)
    # Outside the worktree entirely - the whole point of the fix. Compared as
    # resolved paths, not by name: pytest's own --basetemp (and so tmp_path, and
    # the state_dir under it) may legitimately contain "scratch" (C:/GitHub/_scratch).
    worktree = Path(seen["cwd"]).resolve()
    assert not basetemp.resolve().is_relative_to(worktree)
    assert not worktree.is_relative_to(basetemp.resolve())
    # %TEMP% stays in-worktree as before - only pytest's basetemp moved out.
    assert seen["env"]["TMP"] == str(Path(seen["cwd"]) / ".devin-scratch" / "tmp")
    # Created up front - pytest only makes basetemp lazily on first use, and a
    # fixture that mkdir()s a sibling of tmp_path without parents=True dies with
    # FileNotFoundError if it isn't there yet (Pulse_Never_Blocks, live, 2026-09-26:
    # every one of 1734 loop tests errored this way).
    assert basetemp.is_dir()


def test_devin_dispatch_grants_write_and_read_on_exactly_the_scratch_dir(
        ws, tmp_path, monkeypatch):
    """The run's .devin.json carries a Write() and a Read() grant for the exact
    pytest basetemp dir PYTEST_ADDOPTS points at - Write stays refused everywhere
    else outside the worktree. Both are forward-slash, matching PYTEST_ADDOPTS
    exactly as a string - not round-tripped through a Windows Path, which would
    silently reintroduce backslashes (a Windows backslash path unquoted in a POSIX
    shell has its backslashes eaten outright: a stray directory with every backslash
    in its full path stripped turned up live under
    AgentFlow--agentflow-auto-untested-module-packages-loo-933408)."""
    repo, _ = ws
    state_dir = tmp_path / "state"
    _set_state_dir_config(tmp_path, monkeypatch, state_dir)
    add_directive(repo, "Queued", "devin")
    seen = capture_launch_full(monkeypatch)

    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "In progress", out
    addopts_value = seen["env"]["PYTEST_ADDOPTS"][len("--basetemp="):]
    cmd = seen["cmd"]
    devin_config_path = Path(cmd[cmd.index("--config") + 1])
    payload = json.loads(devin_config_path.read_text(encoding="utf-8"))
    allow = payload["permissions"]["allow"]
    write_grant = f"Write({addopts_value})"
    read_grant = f"Read({addopts_value})"
    assert write_grant in allow
    assert read_grant in allow
    assert "\\" not in addopts_value
    assert "\\" not in write_grant
    assert "\\" not in read_grant


def test_devin_dispatch_prunes_scratch_dirs_older_than_two_days(ws, tmp_path, monkeypatch):
    """New runs land under state_dir/pt now, but a dispatch still prunes the old
    dispatch_scratch root too, so its pre-fix leftovers eventually clear on their own:
    a run older than 2 days is removed on the next dispatch; a fresh one and the root
    itself are left alone."""
    repo, _ = ws
    state_dir = tmp_path / "state"
    _set_state_dir_config(tmp_path, monkeypatch, state_dir)
    scratch_root = state_dir / "dispatch_scratch"
    old_run = scratch_root / "OldRepo_Old_Directive_20200101_000000" / "pytest"
    old_run.mkdir(parents=True)
    (old_run / "leftover.txt").write_text("x", encoding="utf-8")
    old_time = time.time() - 3 * 86400
    os.utime(old_run.parent, (old_time, old_time))
    fresh_run = scratch_root / "FreshRepo_Fresh_Directive_20260101_000000" / "pytest"
    fresh_run.mkdir(parents=True)

    add_directive(repo, "Queued", "devin")
    capture_launch_full(monkeypatch)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "In progress", out
    assert not old_run.parent.exists()
    assert fresh_run.exists()


def test_run_basetemp_stays_short_and_scratch_free_for_a_long_slug():
    """A long repo/directive/agent/stamp slug must not blow the basetemp past Windows
    MAX_PATH, and must never contain "scratch" - the literal substring that tripped
    test_tobor_prompt_has_neither_new_rule when the old dispatch_scratch/<slug>/pytest
    shape leaked it into a dispatched Tobor prompt (Decision_Telemetry, Smart_ID_Key,
    2026-09-26).

    The property is about what _run_basetemp ADDS under the root it is given,
    not the root itself (a state_dir may legitimately sit under, say,
    C:/GitHub/_scratch), so the check runs on the suffix, against a root with
    and without "scratch" in it."""
    long_slug = ("SomeVeryLongRepositoryNameIndeed_Some_Extremely_Long_Directive_Name_"
                 "Directive_scratch_devin_20260926_235959")
    for root in (Path("C:/Users/you/AppData/Local/AgentFlow/personal-laptop/pt"),
                 Path("C:/GitHub/_scratch/AgentFlow/state/pt")):
        basetemp = service._run_basetemp(root, long_slug)

        assert basetemp.parent == root
        suffix = str(basetemp)[len(str(root)):]
        assert "scratch" not in suffix.lower(), suffix
        assert len(suffix) < 60, suffix


def test_devin_dispatch_cleanup_never_removes_a_still_alive_runs_basetemp(
        ws, tmp_path, monkeypatch):
    """Age alone decided pruning before: a run's basetemp only gets a fresh mtime
    while pytest is actively writing into it, so a run that's stalled - alive, but
    quiet - past max_age_days had its still-in-use basetemp pulled out from under it
    on the very next dispatch. A recorded, still-alive run's basetemp must survive
    even when it looks exactly as stale as a truly dead one's."""
    repo, _ = ws
    state_dir = tmp_path / "state"
    _set_state_dir_config(tmp_path, monkeypatch, state_dir)
    basetemp_root = state_dir / "pt"
    old_time = time.time() - 3 * 86400

    live_dir = basetemp_root / "1111111111"
    live_dir.mkdir(parents=True)
    os.utime(live_dir, (old_time, old_time))
    dead_dir = basetemp_root / "2222222222"
    dead_dir.mkdir(parents=True)
    os.utime(dead_dir, (old_time, old_time))

    config.DISPATCH_LOG_DIR.mkdir(parents=True, exist_ok=True)
    runs_path = config.DISPATCH_LOG_DIR / "runs.jsonl"
    with open(runs_path, "a", encoding="utf-8") as f:
        f.write(json.dumps({
            "repo": "OtherRepo", "file": "Other_Directive.md", "agent": "devin",
            "pid": 999999, "basetemp": str(live_dir),
            "started": datetime.now().isoformat(timespec="seconds"),
        }) + "\n")
    monkeypatch.setattr(runner, "pid_alive", lambda pid, proc_started=None: pid == 999999)

    add_directive(repo, "Queued", "devin")
    capture_launch_full(monkeypatch)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "In progress", out
    assert live_dir.exists(), "a still-alive run's basetemp must never be pruned"
    assert not dead_dir.exists()


def test_devin_dispatch_scratch_cleanup_never_raises_when_root_is_missing(
        ws, tmp_path, monkeypatch):
    """No prior dispatch_scratch directory at all (a fresh install) must not make
    the cleanup step - or the dispatch - fail."""
    repo, _ = ws
    state_dir = tmp_path / "state"
    _set_state_dir_config(tmp_path, monkeypatch, state_dir)
    assert not (state_dir / "dispatch_scratch").exists()
    add_directive(repo, "Queued", "devin")
    capture_launch_full(monkeypatch)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out


def test_pytest_addopts_basetemp_wins_over_ini_addopts(tmp_path):
    """The dispatch env's PYTEST_ADDOPTS --basetemp overrides a repo's own
    pytest.ini addopts - ini addopts apply first and the env's later
    --basetemp wins, so the run's basetemp always lands under .devin-scratch.
    The probe test must use tmp_path: pytest only materializes basetemp when a
    fixture actually asks for it."""
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "pytest.ini").write_text("[pytest]\naddopts = --basetemp=ini_basetemp\n",
                                     encoding="utf-8")
    (proj / "test_x.py").write_text("def test_x(tmp_path):\n    assert tmp_path.is_dir()\n",
                                    encoding="utf-8")
    env = {**os.environ, "PYTEST_ADDOPTS": "--basetemp=env_basetemp"}
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "test_x.py"],
                       cwd=proj, capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (proj / "env_basetemp").is_dir()
    assert not (proj / "ini_basetemp").exists()


def test_lf_reruns_only_the_lastfailed_tests(tmp_path):
    """The fail-fix-recheck form TEST_RUNNER_RULE names: a run caches
    lastfailed (the templates dropped `-p no:cacheprovider` so the cache
    exists), and a `--lf` rerun collects only the failure."""
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "test_x.py").write_text(
        "def test_a():\n    assert True\n"
        "def test_b():\n    assert False\n", encoding="utf-8")
    # No inherited PYTEST_ADDOPTS: a dispatched run's --basetemp pin is a parent
    # of this mini-project's cwd, and pytest refuses a basetemp above the cwd.
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    first = subprocess.run([sys.executable, "-m", "pytest", "-q", "test_x.py"],
                           cwd=proj, capture_output=True, text=True, env=env)
    assert first.returncode != 0 and "1 failed" in first.stdout + first.stderr
    rerun = subprocess.run([sys.executable, "-m", "pytest", "-q", "--lf", "test_x.py"],
                           cwd=proj, capture_output=True, text=True, env=env)
    assert rerun.returncode != 0
    out = rerun.stdout + rerun.stderr
    assert "1 failed" in out and "1 deselected" in out   # only the failure reran


def test_a_run_inside_packages_queue_resolves_the_workspace_root():
    """The package pyprojects' stray [tool.pytest.ini_options] used to make a
    package-cwd pytest run pick the package dir as rootdir - pytest's
    confcutdir then skipped the root conftest entirely, dropping the
    _no_install_config / _no_live_fastpath_peers guards and the basetemp
    handling. With the blocks gone, a run invoked inside packages/queue
    resolves the workspace root's configfile, so the root guards always load."""
    queue_pkg = Path(__file__).resolve().parents[1]
    root = Path(__file__).resolve().parents[3]
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    r = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-p", "no:cacheprovider",
         "tests_queue/test_queue_block.py"],
        cwd=queue_pkg, capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    rootdir = next((line.split("rootdir:", 1)[1].strip()
                    for line in r.stdout.splitlines() if "rootdir:" in line), "")
    assert os.path.normcase(os.path.normpath(rootdir)) == \
        os.path.normcase(os.path.normpath(str(root)))


def test_devin_dispatch_with_malformed_base_config_blocks_and_cleans_up(ws, tmp_path, monkeypatch):
    repo, launched = ws
    bad = tmp_path / "bad_devin_config.json"
    bad.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(config, "DEVIN_BASE_CONFIG", bad)
    path = add_directive(repo, "Queued", "devin")

    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert "error" in out
    assert launched == []
    assert store.read_state(path).status == "Blocked"
    assert not (tmp_path / "wt" / "DemoRepo--demorepo-phase-1-directive").exists()
    assert not store.branch_exists(repo, "directive/demorepo-phase-1-directive")


# --- dispatcher-side provisioning (Run_Death_Classifier_Refusal (B)) ---------


def test_dispatch_provisions_the_worktree_before_launch(ws, monkeypatch):
    """The dep install runs as the dispatcher, on the worktree, BEFORE the run
    spawns - and the spawned run's env says so, so it does not repeat setup."""
    repo, _ = ws
    path = add_directive(repo, "Queued", "devin")
    order = []
    monkeypatch.setattr(runner, "provision_worktree",
                        lambda repo_root, workdir, **kw:
                        order.append(("provision", Path(workdir))) or ["uv sync --frozen"])
    seen = {}
    def fake_launch(cmd, cwd, log, **kw):
        order.append(("launch", Path(cwd)))
        seen["env"] = kw.get("extra_env") or {}
        return FakeProc(999)
    monkeypatch.setattr(runner, "launch", fake_launch)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "In progress", out
    assert [step for step, _ in order] == ["provision", "launch"]
    assert order[0][1] == order[1][1]           # provisioned the worktree it launches in
    assert seen["env"][runner.PREPROVISIONED_ENV] == "1"
    assert "provisioned: uv sync --frozen" in store.read_state(path).log[-1]


def test_a_provision_failure_blocks_before_spawn_and_cleans_up(ws, tmp_path, monkeypatch):
    """A setup step that fails is a dispatch refusal, not a dead run: nothing
    launches, the row Blocks with the failing command named, and the fresh
    worktree is removed - same cleanup contract as a launch failure."""
    repo, launched = ws
    path = add_directive(repo, "Queued", "devin")

    def fail(repo_root, workdir, **kw):
        raise runner.RunnerError("setup command 'uv sync --frozen' exited 1: network unreachable")
    monkeypatch.setattr(runner, "provision_worktree", fail)

    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert "uv sync --frozen" in out["error"]
    assert launched == []
    state = store.read_state(path)
    assert state.status == "Blocked"
    assert "setup failed before spawn" in state.log[-1]
    assert "uv sync --frozen" in state.log[-1]
    assert not (tmp_path / "wt" / "DemoRepo--demorepo-phase-1-directive").exists()
    assert not store.branch_exists(repo, "directive/demorepo-phase-1-directive")


def test_record_run_failure_does_not_break_successful_dispatch(ws, monkeypatch):
    repo, launched = ws
    add_directive(repo, "Queued", "claude")

    def raise_oserror(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(runner, "record_run", raise_oserror)

    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "In progress", out
    assert out["pid"] == 999
    assert len(launched) == 1


def test_agent_cannot_approve(ws):
    repo, launched = ws
    path = add_directive(repo, "Queued", "claude")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="claude-dispatched")
    assert "Robert's call" in out["error"]
    assert store.read_state(path).status == "Queued"
    assert launched == []


def test_overseer_delegate_cannot_approve_without_the_opt_in(ws, monkeypatch):
    """No [queue] delegate = true, no delegation — the human gate is unchanged."""
    repo, launched = ws
    monkeypatch.setattr(config, "delegate_enabled", lambda env=None: False)
    path = add_directive(repo, "Queued", "claude")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert "Robert's call" in out["error"]
    assert store.read_state(path).status == "Queued"
    assert launched == []


def test_overseer_delegate_approves_and_dispatches_when_opted_in(ws, monkeypatch):
    """Flag on: the delegate carries Robert's stamp — Queued -> Approved, the dispatch
    follows, and the log shows the approval was carried, not given in person."""
    repo, launched = ws
    monkeypatch.setattr(config, "delegate_enabled", lambda env=None: True)
    _permissive_envelope(monkeypatch)
    path = add_directive(repo, "Queued", "claude")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert out["status"] == "In progress", out
    assert len(launched) == 1
    log = store.read_state(path).log
    assert any("devin-overseer (delegated)" in entry and "Queued → Approved" in entry
               for entry in log)


def _directive_on_branch(repo, status, name="Phase_1_Directive.md", branch="directive/demo",
                         merged=False, log=(), base_commit=None, scope=None):
    """A directive whose branch holds one commit of real work, optionally merged
    into main (--no-ff: a fast-forward puts the tip on main's first-parent chain,
    which the no-work rule reads as 'the branch never committed'). Merged means
    the remote-tracking ref carries it, so the merge is pushed. `base_commit`
    records the fork point and `scope` writes the marker the scope-strict merge
    verdict reads (the work commit touches w.txt)."""
    run_git(repo, "checkout", "-q", "-b", branch)
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "w")
    run_git(repo, "checkout", "-q", "main")
    if merged:
        run_git(repo, "merge", "-q", "--no-ff", "-m", "merge demo", branch)
        run_git(repo, "push", "-q", "origin", "main")
    path = repo / "docs" / "directives" / name
    text = "# P\n\n"
    if scope:
        text += f"<!-- scope: {scope} -->\n\n"
    path.write_text(text + qb.render(qb.QueueState(
        status, "claude", branch, log=log, base_commit=base_commit)) + "\n",
                    encoding="utf-8")
    return path


def test_overseer_delegate_marks_done_on_merged_review_work(ws, monkeypatch):
    """Flag on + branch merged: the delegate carries Done, and the log shows the
    stamp was carried, not given in person."""
    repo, _ = ws
    monkeypatch.setattr(config, "delegate_enabled", lambda env=None: True)
    _permissive_envelope(monkeypatch)
    path = _directive_on_branch(repo, "Review", merged=True)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert out["status"] == "Done", out
    assert "devin-overseer (delegated) · Review → Done" in store.read_state(path).log[-1]


def test_overseer_delegate_marks_done_on_merged_blocked_work(ws, monkeypatch):
    """Blocked -> Done by the delegate follows the same rule as Review -> Done."""
    repo, _ = ws
    monkeypatch.setattr(config, "delegate_enabled", lambda env=None: True)
    _permissive_envelope(monkeypatch)
    path = _directive_on_branch(repo, "Blocked", merged=True)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert out["status"] == "Done", out
    assert "devin-overseer (delegated) · Blocked → Done" in store.read_state(path).log[-1]


def test_overseer_delegate_done_on_unmerged_work_fails_like_a_humans(ws, monkeypatch):
    """The merged-branch precondition is unchanged: a delegated Done on unmerged work
    gets the same refusal a human does, not a delegate-specific one."""
    repo, _ = ws
    monkeypatch.setattr(config, "delegate_enabled", lambda env=None: True)
    _permissive_envelope(monkeypatch)
    path = _directive_on_branch(repo, "Review", merged=False)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert "not merged" in out["error"]
    assert store.read_state(path).status == "Review"


def test_overseer_delegate_done_refused_without_the_opt_in(ws, monkeypatch):
    repo, _ = ws
    monkeypatch.setattr(config, "delegate_enabled", lambda env=None: False)
    _directive_on_branch(repo, "Review", merged=True)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert "Robert's call" in out["error"]


# --- [queue] delegates: each install names its own overseer (Queue_Done_Path) --

def _delegates_toml(tmp_path, monkeypatch, *, delegate=True,
                    names=("claude-cleanroom-overseer",), delegate_section=None):
    cfg = tmp_path / "agentflow.toml"
    listed = ", ".join(f'"{name}"' for name in names)
    text = (f"[queue]\ndelegate = {'true' if delegate else 'false'}\n"
            f"delegates = [{listed}]\n")
    # The [delegate] envelope grants the edges [queue] delegate enables:
    # absent it, every delegated edge refuses (the 2026-10-02 codification).
    # The permissive default below is what these tests exercised before the
    # envelope existed; a test passes delegate_section= to narrow it.
    if delegate_section is not None:
        text += delegate_section
    else:
        text += ('\n[delegate]\napprove_bands = ["high", "normal", "low"]\n'
                 'done_if_merged = true\n')
    cfg.write_text(text, encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    return cfg


def _permissive_envelope(monkeypatch, **over):
    """The [delegate] section for tests that patch delegate_enabled instead of
    writing a toml: every non-urgent band open, merged-evidence Done on, no
    rate limit - the shape these tests exercised before the envelope existed.
    delegate_envelope_problem is patched to match so a refusal never fabricates
    a parse problem a real envelope would not carry."""
    envelope = {
        "approve_bands": ["high", "normal", "low"], "exclude_repos": [],
        "respect_review_cap": True, "self_drafted": "allow",
        "approvals_per_hour": None, "cap_exempt_rows": [],
        "done_if_merged": True,
    }
    envelope.update(over)
    monkeypatch.setattr(config, "delegate_envelope", lambda env=None: envelope)
    monkeypatch.setattr(config, "delegate_envelope_problem", lambda env=None: None)
    return envelope


def test_configured_delegate_marks_merged_review_done(ws, tmp_path, monkeypatch):
    repo, _ = ws
    _delegates_toml(tmp_path, monkeypatch)
    path = _directive_on_branch(repo, "Review", merged=True)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="claude-cleanroom-overseer")
    assert out["status"] == "Done", out
    assert "claude-cleanroom-overseer (delegated) · Review → Done" in store.read_state(path).log[-1]


def test_configured_delegate_is_refused_on_unmerged_review(ws, tmp_path, monkeypatch):
    repo, _ = ws
    _delegates_toml(tmp_path, monkeypatch)
    path = _directive_on_branch(repo, "Review", merged=False)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="claude-cleanroom-overseer")
    assert "not merged" in out["error"]
    assert store.read_state(path).status == "Review"


def test_configured_delegate_without_the_opt_in_gets_the_three_paths(ws, tmp_path, monkeypatch):
    repo, _ = ws
    _delegates_toml(tmp_path, monkeypatch, delegate=False)
    _directive_on_branch(repo, "Review", merged=True)
    err = service.mark_done("DemoRepo", "Phase_1_Directive.md",
                            actor="claude-cleanroom-overseer")["error"]
    assert "Robert's call" in err
    assert "DQ_ACTOR=robert-claude" in err
    assert "[queue] delegates" in err and "delegate = true" in err
    assert "robert-claude-* session" in err


def test_unlisted_session_refusal_names_the_fix(ws, tmp_path, monkeypatch):
    repo, _ = ws
    _delegates_toml(tmp_path, monkeypatch)
    _directive_on_branch(repo, "Review", merged=True)
    # claude-tower-overseer is a built-in overseer since 2026-12-01 (claude, devin
    # and agy are equal), so the unlisted session must be a name outside that set
    actor = "claude-unlisted-overseer"
    assert actor not in qb.delegate_actors()
    err = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor=actor)["error"]
    assert f"'{actor}' under [queue] delegates" in err


def test_a_human_in_delegates_is_refused_not_promoted(ws, tmp_path, monkeypatch):
    repo, _ = ws
    _delegates_toml(tmp_path, monkeypatch, names=("claude-cleanroom-overseer", "robert-claude"))
    path = _directive_on_branch(repo, "Review", merged=True)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="claude-cleanroom-overseer")
    assert "human" in out["error"] and "robert-claude" in out["error"]
    assert store.read_state(path).status == "Review"


def test_configured_delegate_approves_when_opted_in(ws, tmp_path, monkeypatch):
    repo, launched = ws
    _delegates_toml(tmp_path, monkeypatch)
    path = add_directive(repo, "Queued", "claude")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="claude-cleanroom-overseer")
    assert out["status"] == "In progress", out
    assert any("claude-cleanroom-overseer (delegated)" in entry and "Queued → Approved" in entry
               for entry in store.read_state(path).log)


def test_configured_delegate_cannot_legacy_close(ws, tmp_path, monkeypatch):
    """Only the actor table widens: the human-only legacy close stays human-only."""
    repo, _ = ws
    _delegates_toml(tmp_path, monkeypatch)
    add_directive(repo)  # no queue block: closing it is the legacy None -> Done path
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Done", None,
                             note="legacy: done in abc123", actor="claude-cleanroom-overseer")
    assert "Robert's call" in out["error"]


# --- work finished outside a dispatch: mark_done on Queued/Draft rows --------
#
# 2026-09-25: a branch pushed by hand (or merged directly) while its row still
# said Queued or Draft had no path to Done at all — mark_done only ever wrote
# the Review/Blocked -> Done edges. Same merged-branch gate, human or delegate.


@pytest.mark.parametrize("status", ["Queued", "Draft"])
def test_mark_done_accepts_a_queued_or_draft_row_on_a_merged_branch(ws, status):
    repo, _ = ws
    path = _directive_on_branch(repo, status, merged=True)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "Done", out
    assert "done: merged outside a dispatch" in store.read_state(path).log[-1]


@pytest.mark.parametrize("status", ["Queued", "Draft"])
def test_mark_done_refuses_a_queued_or_draft_row_on_an_unmerged_branch(ws, status):
    repo, _ = ws
    path = _directive_on_branch(repo, status, merged=False)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "not merged" in out["error"]
    assert store.read_state(path).status == status


@pytest.mark.parametrize("status", ["Queued", "Draft"])
def test_mark_done_refuses_a_plain_agent_on_a_queued_or_draft_row(ws, status):
    repo, _ = ws
    _directive_on_branch(repo, status, merged=True)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="devin")
    assert "Robert's call" in out["error"]


@pytest.mark.parametrize("status", ["Queued", "Draft"])
def test_overseer_delegate_marks_done_on_a_merged_queued_or_draft_row(ws, monkeypatch, status):
    repo, _ = ws
    monkeypatch.setattr(config, "delegate_enabled", lambda env=None: True)
    _permissive_envelope(monkeypatch)
    path = _directive_on_branch(repo, status, merged=True)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert out["status"] == "Done", out
    assert f"devin-overseer (delegated) · {status} → Done" in store.read_state(path).log[-1]


def test_mark_done_still_refuses_an_in_progress_row(ws):
    # In progress -> Done is the human-with-evidence legacy close (a separate
    # edge with its own note requirement); mark_done itself writes it only for
    # an opted-in delegate under _delegate_done_check's bounds.
    repo, _ = ws
    path = _directive_on_branch(repo, "In progress", merged=True)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "only a Review or Blocked directive" in out["error"]
    assert store.read_state(path).status == "In progress"


# --- merged while In progress: Review interception + the delegate's close ----
#
# 2026-09-28 (MCP_Entities D3, PR #360): the run died after its branch merged
# and the row could not move - Review refused "no commits beyond main" (the
# merge folded the tip into the base, so the count is zero by construction)
# and In progress -> Done was human-only. The merge is now the Review edge's
# own evidence, and the delegate may close the row once its log shows the run
# dead.

#: The log shape a dead dispatched run leaves: the last write is the machinery's
#: own, long enough ago that a live run could not still be writing.
DEAD_RUN_LOG = (
    "2020-01-01 00:00 · robert-claude · Queued → Approved",
    "2020-01-01 00:01 · dispatcher · Approved → In progress — dispatched devin on tower",
)


def test_set_status_review_accepts_a_merged_in_progress_branch(ws):
    """The refusal a merged branch can never satisfy - commits beyond base is
    zero because the merge folded the tip in - is retried against mark_done's
    own merged gate; a merged answer lands Review with the sha as evidence."""
    repo, _ = ws
    path = _directive_on_branch(repo, "In progress", merged=True)
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Review", "In progress",
                             actor="agentflow-tick")
    assert out["status"] == "Review", out
    state = store.read_state(path)
    tip = run_git(repo, "rev-parse", "directive/demo").strip()
    assert f"review: branch already merged at {tip}" in state.log[-1]
    assert state.head_commit == tip   # survives the branch being deleted, for mark_done


def test_set_status_review_still_refuses_a_never_worked_branch(ws):
    """The interception only answers the merged case: a branch with no commits
    of its own AND no merge keeps the 'no commits beyond main' refusal."""
    repo, _ = ws
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    run_git(repo, "checkout", "-q", "main")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(
        qb.QueueState("In progress", "claude", "directive/demo")) + "\n",
        encoding="utf-8")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Review", "In progress",
                             actor="agentflow-tick")
    assert "no commits" in out["error"]
    assert store.read_state(path).status == "In progress"


def test_set_status_review_still_refuses_an_unmerged_branch_with_work(ws):
    """Work on the branch but no merge: the commits-beyond gate never refused,
    so nothing changes - the remote tip check is what keeps refusing."""
    repo, _ = ws
    _directive_on_branch(repo, "In progress", merged=False)
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Review", "In progress",
                             actor="agentflow-tick")
    assert "push it first" in out["error"] or "no commits" in out["error"], out


def test_merged_branch_sha_reports_the_merged_tip(ws):
    """The verdict's merged answer carries the branch's work commit: the
    recorded Base commit and declared scope let effective_tip measure the
    branch when no Head commit is recorded."""
    repo, _ = ws
    base = run_git(repo, "rev-parse", "main").strip()
    _directive_on_branch(repo, "In progress", merged=True,
                         base_commit=base, scope="w.txt")
    assert service.merged_branch_sha("DemoRepo", "Phase_1_Directive.md") == \
        run_git(repo, "rev-parse", "directive/demo").strip()


def test_merged_branch_sha_is_none_for_unmerged_work_or_other_statuses(ws):
    repo, _ = ws
    _directive_on_branch(repo, "In progress", merged=False)
    assert service.merged_branch_sha("DemoRepo", "Phase_1_Directive.md") is None
    _directive_on_branch(repo, "Review", name="Other_Directive.md",
                         branch="directive/other", merged=True)
    assert service.merged_branch_sha("DemoRepo", "Other_Directive.md") is None
    assert service.merged_branch_sha("DemoRepo", "No_Such.md") is None


def test_overseer_delegate_closes_a_merged_dead_run_in_progress_row(ws, monkeypatch):
    """The incident's full close path: merged branch + dead-run log evidence +
    the opt-in -> Done, logged as carried."""
    repo, _ = ws
    monkeypatch.setattr(config, "delegate_enabled", lambda env=None: True)
    _permissive_envelope(monkeypatch)
    path = _directive_on_branch(repo, "In progress", merged=True, log=DEAD_RUN_LOG)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert out["status"] == "Done", out
    last = store.read_state(path).log[-1]
    assert "devin-overseer (delegated) · In progress → Done" in last
    assert "done: merged while In progress (run dead)" in last


def test_overseer_delegate_cannot_close_an_unmerged_in_progress_row(ws, monkeypatch):
    repo, _ = ws
    monkeypatch.setattr(config, "delegate_enabled", lambda env=None: True)
    _permissive_envelope(monkeypatch)
    path = _directive_on_branch(repo, "In progress", merged=False, log=DEAD_RUN_LOG)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert "not merged" in out["error"]
    assert store.read_state(path).status == "In progress"


def test_overseer_delegate_cannot_close_a_live_run(ws, monkeypatch):
    """A machinery entry inside the beat could still be a running dispatch -
    the merge alone is never enough."""
    repo, _ = ws
    monkeypatch.setattr(config, "delegate_enabled", lambda env=None: True)
    _permissive_envelope(monkeypatch)
    fresh = datetime.now().strftime("%Y-%m-%d %H:%M")
    path = _directive_on_branch(repo, "In progress", merged=True, log=(
        f"{fresh} · dispatcher · Approved → In progress — dispatched devin on tower",))
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert "fresher than one beat" in out["error"]
    assert store.read_state(path).status == "In progress"


def test_overseer_delegate_cannot_close_after_a_human_log_entry(ws, monkeypatch):
    repo, _ = ws
    monkeypatch.setattr(config, "delegate_enabled", lambda env=None: True)
    _permissive_envelope(monkeypatch)
    path = _directive_on_branch(repo, "In progress", merged=True, log=DEAD_RUN_LOG + (
        "2020-01-01 01:00 · robert-claude · In progress → In progress — still looking",))
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert "dispatcher or agent write" in out["error"]
    assert store.read_state(path).status == "In progress"


def test_overseer_delegate_cannot_close_an_in_progress_row_without_the_opt_in(ws, monkeypatch):
    repo, _ = ws
    monkeypatch.setattr(config, "delegate_enabled", lambda env=None: False)
    path = _directive_on_branch(repo, "In progress", merged=True, log=DEAD_RUN_LOG)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert "Robert's call" in out["error"]
    assert store.read_state(path).status == "In progress"


def test_a_human_still_closes_an_in_progress_row_directly(ws):
    """The unchanged edge: a human set_status needs only the merge evidence in
    the note (the store's own merged check still runs)."""
    repo, _ = ws
    path = _directive_on_branch(repo, "In progress", merged=True)
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Done", "In progress",
                             note="merged in PR #360", actor="robert-claude")
    assert out["status"] == "Done", out
    assert "robert-claude · In progress → Done" in store.read_state(path).log[-1]


def test_overseer_delegate_cannot_legacy_close(ws, monkeypatch):
    """Done without a Review step stays human-only for the delegate, flag on or off —
    the grant covers queue-visible reviewed work, not backfilling history."""
    repo, _ = ws
    _permissive_envelope(monkeypatch)
    add_directive(repo)  # no queue block: closing it is the legacy None -> Done path
    for enabled in (False, True):
        monkeypatch.setattr(config, "delegate_enabled", lambda env=None, e=enabled: e)
        out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Done", None,
                                 actor="devin-overseer", note="legacy: done in abc123")
        assert "Robert's call" in out["error"]


def test_overseer_delegate_cannot_done_work_that_skipped_review(ws, monkeypatch):
    """In progress -> Done is the delegate's only for a dead run the log can
    prove — a log-free row still refuses, flag on and evidence note attached."""
    repo, _ = ws
    monkeypatch.setattr(config, "delegate_enabled", lambda env=None: True)
    _permissive_envelope(monkeypatch)
    add_directive(repo, "In progress", "claude")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Done", "In progress",
                             note="merged in PR #8 (30370e6)", actor="devin-overseer")
    assert "log evidence" in out["error"]


def test_overseer_delegate_dispatches_approved_work_in_any_flag_state(ws, monkeypatch):
    """Executing what is already approved is the smaller grant: DISPATCH_ACTORS
    membership alone suffices, no opt-in needed."""
    repo, launched = ws
    for i, enabled in enumerate((False, True)):
        monkeypatch.setattr(config, "delegate_enabled", lambda env=None, e=enabled: e)
        name = f"Phase_{i}.md"
        add_directive(repo, "Approved", "claude", name=name)
        out = service.redispatch("DemoRepo", name, actor="devin-overseer")
        assert out["status"] == "In progress", out
    assert len(launched) == 2


# --- already-on-main: landed work under a row that lost track of its branch ---
#
# 2026-09-30 (the Already_On_Main directive): four rows sat Blocked for a day
# although their work was on origin/main - ImportFixer_Patterns3and4,
# VerificationAuditor and BreakStreamer_Stage2Test blocked by hand or bounce,
# Demo_Importer_T5 carrying queue-only commit ee8cbe05 on top of its merged
# work. mark_done dead-ended on "never diverged from main" and the tick never
# re-examined Blocked at all. The verdict proves the landing two ways - the
# branch's real work is an ancestor of the target (merged), or the branch has
# no non-queue commit past Base but the directive's scope files moved on the
# target since Base (already_on_main).

_SCOPE_DIRECTIVE = "# P\n\n## Scope\n\n- `src/app.py`\n\n{block}\n"


def _directive_at_base(repo, status, name="Phase_1_Directive.md",
                       branch="directive/demo", land=True):
    """A row whose branch sits at the dispatch-time Base commit - never worked
    on - while the scoped file was CREATED on main under other work (the
    already-on-main shape a created scope path still proves; a shared file
    merely changed proves nothing). Returns (path, base, landed_sha)."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "branch", branch, base)
    landed = None
    if land:
        (repo / "src").mkdir(exist_ok=True)
        (repo / "src" / "app.py").write_text("v1\n", encoding="utf-8")
        run_git(repo, "add", "src/app.py")
        run_git(repo, "commit", "-q", "-m", "scope work landed elsewhere")
        run_git(repo, "push", "-q", "origin", "main")
        landed = run_git(repo, "rev-parse", "main").strip()
    path = repo / "docs" / "directives" / name
    path.write_text(_SCOPE_DIRECTIVE.format(block=qb.render(
        qb.QueueState(status, "claude", branch, base_commit=base))),
        encoding="utf-8")
    return path, base, landed


def _directive_with_trailing_queue_commit(repo, status="Blocked"):
    """Demo_Importer_T5's shape: real work committed on the branch and merged
    into main, then a docs/directives-only bookkeeping commit on top of the
    branch tip - the tip itself never merges. Returns (path, base, work_sha)."""
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "app.py").write_text("v0\n", encoding="utf-8")
    run_git(repo, "add", "src/app.py")
    run_git(repo, "commit", "-q", "-m", "seed app")
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/demo", base)
    (repo / "src" / "app.py").write_text("v1\n", encoding="utf-8")
    run_git(repo, "add", "src/app.py")
    run_git(repo, "commit", "-q", "-m", "scope work")
    work = run_git(repo, "rev-parse", "HEAD").strip()
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge demo", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "checkout", "-q", "directive/demo")
    (repo / "docs" / "directives" / "queue_note.md").write_text(
        "bookkeeping\n", encoding="utf-8")
    run_git(repo, "add", "docs/directives/queue_note.md")
    run_git(repo, "commit", "-q", "-m", "queue bookkeeping")
    run_git(repo, "checkout", "-q", "main")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    # The checkout removed the queue commit's dir - the branch tracked its
    # only file, so an empty docs/directives/ does not survive to main.
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_SCOPE_DIRECTIVE.format(block=qb.render(
        qb.QueueState(status, "claude", "directive/demo", base_commit=base))),
        encoding="utf-8")
    return path, base, work


def test_landed_sha_reports_the_landing_for_a_blocked_row(ws):
    """The tick's probe: a Blocked row whose scope landed on origin/main answers
    the newest scope-touching sha; the same row at any other status - or with
    its scope untouched - answers None."""
    repo, _ = ws
    _directive_at_base(repo, "Blocked")
    assert service.landed_sha("DemoRepo", "Phase_1_Directive.md") == \
        run_git(repo, "rev-parse", "main").strip()
    _directive_at_base(repo, "Blocked", name="Cold.md",
                       branch="directive/cold", land=False)
    assert service.landed_sha("DemoRepo", "Cold.md") is None
    _directive_on_branch(repo, "In progress", name="Live.md",
                         branch="directive/live", merged=True)
    assert service.landed_sha("DemoRepo", "Live.md") is None   # Blocked rows only
    assert service.landed_sha("DemoRepo", "No_Such.md") is None


def test_mark_done_closes_a_merged_branch_under_a_trailing_queue_commit(ws):
    """T5's dead end, closed: the tip itself never merges but the real work it
    sits on did - Done lands on the effective tip's evidence."""
    repo, _ = ws
    path, _, work = _directive_with_trailing_queue_commit(repo)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "Done", out
    assert f"done: already merged at {work}" in store.read_state(path).log[-1]


def test_mark_done_closes_a_row_whose_scope_landed_at_base(ws):
    """The never-diverged dead end, closed: the branch holds nothing of its own
    but the scope file moved on main under other work."""
    repo, _ = ws
    path, _, landed = _directive_at_base(repo, "Blocked")
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "Done", out
    assert f"done: already merged at {landed}" in store.read_state(path).log[-1]


def test_mark_done_still_refuses_a_never_diverged_branch(ws):
    """The refusal the verdict must not weaken: branch at Base, scope untouched -
    no landing happened, and 'never diverged from main' stands byte-for-byte."""
    repo, _ = ws
    path, _, _ = _directive_at_base(repo, "Blocked", land=False)
    run_git(repo, "push", "-q", "origin", "main")
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["error"] == ("branch directive/demo never diverged from main "
                            "(its tip is a main commit) - no work to mark Done")
    assert store.read_state(path).status == "Blocked"


def test_mark_done_names_the_unmatched_scope_and_touched_files(ws):
    """The 2026-11-07 PokeAgent refusal, told true: a merged branch carrying
    real work the scope literals matched nothing against gets an error that
    names the literals (the ambiguous one with its tied files) and the files
    it touched - 'never diverged' is gone."""
    repo, _ = ws
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    for p in ("src/pokeagent/viewer/health.py", "src/a/shared.py",
              "src/b/shared.py"):
        f = repo / p
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("w\n", encoding="utf-8")
        run_git(repo, "add", p)
    run_git(repo, "commit", "-q", "-m", "real work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge demo", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text(
        "# P\n\n<!-- scope: explorer/status_care.py; shared.py -->\n\n"
        + qb.render(qb.QueueState("Review", "claude", "directive/demo",
                                 base_commit=base)) + "\n",
        encoding="utf-8")
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "never diverged" not in out["error"], out
    assert out["error"].startswith("branch directive/demo"), out
    assert "explorer/status_care.py" in out["error"], out
    # The ambiguous literal names the touched files that tied.
    assert "src/a/shared.py" in out["error"], out
    assert "src/b/shared.py" in out["error"], out
    # And the files the branch did touch.
    assert "src/pokeagent/viewer/health.py" in out["error"], out
    assert store.read_state(path).status == "Review"


def test_mark_done_refuses_unmerged_work_under_a_queue_commit(ws):
    """A trailing queue commit only stops mattering when the real work under it
    actually merged; unmerged it still refuses."""
    repo, _ = ws
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "real work")
    base = run_git(repo, "rev-parse", "main~0").strip()
    (repo / "docs" / "directives" / "queue_note.md").write_text(
        "bookkeeping\n", encoding="utf-8")
    run_git(repo, "add", "docs/directives/queue_note.md")
    run_git(repo, "commit", "-q", "-m", "queue bookkeeping")
    run_git(repo, "checkout", "-q", "main")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_SCOPE_DIRECTIVE.format(block=qb.render(
        qb.QueueState("Blocked", "claude", "directive/demo",
                      base_commit=base))), encoding="utf-8")
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "not merged" in out["error"]
    assert store.read_state(path).status == "Blocked"


def _squash_merged_review_row(repo, revert=False, head="tip"):
    """A Review row whose branch carries real work merged by squash PR: main
    gets one new commit with the same change, the branch's own commits never
    become ancestors, and the recorded Head commit is the branch tip (the
    2026-10-01 shape). head="older" records the branch's first commit, which
    alone conflicts with the squash (TUI_PR_Pane's shape); head="stray" records
    an unmerged commit off the branch. Returns (path, main_tip)."""
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "app.py").write_text("v0\n", encoding="utf-8")
    run_git(repo, "add", "src/app.py")
    run_git(repo, "commit", "-q", "-m", "seed app")
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "stray", base)
    (repo / "stray.txt").write_text("s\n", encoding="utf-8")
    run_git(repo, "add", "stray.txt")
    run_git(repo, "commit", "-q", "-m", "stray work")
    stray = run_git(repo, "rev-parse", "HEAD").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/demo", base)
    (repo / "src" / "app.py").write_text("v1\n", encoding="utf-8")
    run_git(repo, "add", "src/app.py")
    run_git(repo, "commit", "-q", "-m", "scope work")
    older = run_git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "app.py").write_text("v2\n", encoding="utf-8")
    run_git(repo, "add", "src/app.py")
    run_git(repo, "commit", "-q", "-m", "scope work, revised")
    tip = {"tip": run_git(repo, "rev-parse", "HEAD").strip(),
           "older": older, "stray": stray}[head]
    run_git(repo, "push", "-q", "origin", "directive/demo")
    run_git(repo, "checkout", "-q", "main")
    (repo / "src" / "app.py").write_text("v2\n", encoding="utf-8")
    run_git(repo, "add", "src/app.py")
    run_git(repo, "commit", "-q", "-m", "scope work (#1) - squash")
    if revert:
        run_git(repo, "revert", "--no-edit", "HEAD")
    run_git(repo, "push", "-q", "origin", "main")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_SCOPE_DIRECTIVE.format(block=qb.render(
        qb.QueueState("Review", "claude", "directive/demo", base_commit=base,
                      head_commit=tip))), encoding="utf-8")
    return path, run_git(repo, "rev-parse", "main").strip()


def test_mark_done_closes_a_squash_merged_review_row(ws):
    """The squash dead end, closed through the verdict escape: the branch tip
    never becomes an ancestor, but main already contains its changes - Done
    lands with a commit on main as the proving sha."""
    repo, _ = ws
    path, main_tip = _squash_merged_review_row(repo)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "Done", out
    assert f"done: already merged at {main_tip}" in store.read_state(path).log[-1]


def test_mark_done_squash_covers_an_older_recorded_head(ws):
    """The recorded Head predates later branch work and conflicts with main by
    itself, but it is an ancestor of the tip whose containment was proven -
    the same cover ancestry gives an older head under a real merge."""
    repo, _ = ws
    path, main_tip = _squash_merged_review_row(repo, head="older")
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "Done", out
    assert f"done: already merged at {main_tip}" in store.read_state(path).log[-1]


def test_mark_done_squash_still_refuses_a_stray_recorded_head(ws):
    """A recorded Head off the proven branch carries none of this row's scope
    work - the Head-commit gate's refusal stands for a squash verdict too,
    now named for what it is: the recorded commit is not this row's tip."""
    repo, _ = ws
    path, _ = _squash_merged_review_row(repo, head="stray")
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "carries no work of its own" in out["error"], out
    assert store.read_state(path).status == "Review"


def test_mark_done_refuses_a_squash_that_main_reverted(ws):
    """A revert on main undoes the containment: the refusal stands."""
    repo, _ = ws
    path, _ = _squash_merged_review_row(repo, revert=True)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "not merged" in out["error"], out
    assert store.read_state(path).status == "Review"


def test_mark_done_outcome_superseded_closes_on_the_same_evidence(ws):
    """The honest close for a row whose work landed under other work: same
    gate, same write, Superseded instead of Done, the proving sha in the note."""
    repo, _ = ws
    path, _, landed = _directive_at_base(repo, "Blocked")
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md",
                            actor="robert-claude", outcome="Superseded")
    assert out["status"] == "Superseded", out
    assert f"superseded: work already merged at {landed}" in \
        store.read_state(path).log[-1]


def test_mark_done_outcome_superseded_is_human_only(ws, monkeypatch):
    """Actor rules do not move: a delegate may carry Done on merged work but
    Superseded is the human-only edge check_transition already declares."""
    repo, _ = ws
    monkeypatch.setattr(config, "delegate_enabled", lambda env=None: True)
    _permissive_envelope(monkeypatch)
    path, _, _ = _directive_at_base(repo, "Blocked")
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md",
                            actor="devin-overseer", outcome="Superseded")
    assert "Robert's call" in out["error"]
    assert store.read_state(path).status == "Blocked"


def test_mark_done_outcome_superseded_still_needs_the_evidence(ws):
    """Superseded is the same gate, not a looser one: nothing landed, no close."""
    repo, _ = ws
    path, _, _ = _directive_at_base(repo, "Blocked", land=False)
    run_git(repo, "push", "-q", "origin", "main")
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md",
                            actor="robert-claude", outcome="Superseded")
    assert "never diverged" in out["error"]
    assert store.read_state(path).status == "Blocked"


# --- the 2026-10-04 false positives -------------------------------------------
#
# Two Review rows closed as `Review -> Done - already merged at <sha>` where
# <sha> was a docs/coverage-only commit on main that merely mentioned the
# directive filename. Neither feature ever landed. mark_done must refuse in
# every branch shape, and a review write must never overwrite a recorded Head
# commit - or invent one - with a sha that carries none of the row's work.

_COVERAGE_SCOPE_DIRECTIVE = ("# P\n\n## Scope\n\n"
                             "- `packages/queue/directive_queue_mcp/mailbox_hub.py`\n\n"
                             "{block}\n")


def _docs_coverage_repo(repo):
    """The 2026-10-04 shape: one NON-merge commit on main adding only
    docs/coverage/queue.md whose message names Async_Mailbox_Hub_Directive.md.
    Returns (base, docs_sha)."""
    base = run_git(repo, "rev-parse", "main").strip()
    (repo / "docs" / "coverage").mkdir(parents=True, exist_ok=True)
    (repo / "docs" / "coverage" / "queue.md").write_text(
        "coverage\n", encoding="utf-8")
    run_git(repo, "add", "docs/coverage/queue.md")
    run_git(repo, "commit", "-q", "-m",
            "coverage report for Async_Mailbox_Hub_Directive.md")
    run_git(repo, "push", "-q", "origin", "main")
    return base, run_git(repo, "rev-parse", "main").strip()


def _coverage_row(repo, status, base):
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_COVERAGE_SCOPE_DIRECTIVE.format(block=qb.render(
        qb.QueueState(status, "claude", "directive/demo", base_commit=base))),
        encoding="utf-8")
    return path


def test_mark_done_refuses_docs_coverage_when_the_ref_is_gone(ws):
    """Branch ref gone + a docs/coverage-only commit naming the directive on
    main = the Async_Mailbox_Hub false close. The row stays Blocked."""
    repo, _ = ws
    base, _ = _docs_coverage_repo(repo)
    path = _coverage_row(repo, "Blocked", base)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md",
                            actor="robert-claude")
    assert "error" in out, out
    assert "base moved after merge" not in out["error"]
    assert store.read_state(path).status == "Blocked"


def test_mark_done_refuses_docs_coverage_when_the_ref_is_at_base(ws):
    repo, _ = ws
    base, _ = _docs_coverage_repo(repo)
    run_git(repo, "branch", "directive/demo", base)
    path = _coverage_row(repo, "Review", base)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md",
                            actor="robert-claude")
    assert "error" in out, out
    assert "base moved after merge" not in out["error"]
    assert store.read_state(path).status == "Review"


def test_mark_done_refuses_docs_coverage_when_the_ref_is_the_docs_commit(ws):
    """Ref parked at the docs/coverage commit itself: every commit in
    base..ref is main-side bookkeeping - 'never diverged', never Done."""
    repo, _ = ws
    base, docs = _docs_coverage_repo(repo)
    run_git(repo, "branch", "directive/demo", docs)
    path = _coverage_row(repo, "Review", base)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md",
                            actor="robert-claude")
    assert "never diverged" in out["error"], out
    assert "base moved after merge" not in out["error"]
    assert store.read_state(path).status == "Review"


def test_mark_done_never_says_base_moved_for_a_ref_at_base_off_the_chain(ws):
    """The Dispatch_Preflight false close: the row's Base commit sits on main
    only via a merge's second parent (off first-parent), and the branch tip IS
    Base. tip-is-ancestor-of-base is trivially true - the old gate closed it
    as 'base moved after merge' with zero work."""
    repo, _ = ws
    init = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "other", init)
    (repo / "o.txt").write_text("o\n", encoding="utf-8")
    run_git(repo, "add", "o.txt")
    run_git(repo, "commit", "-q", "-m", "other work")
    base = run_git(repo, "rev-parse", "other").strip()
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge other", "other")
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "branch", "directive/demo", base)   # tip == Base, off the chain
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_SCOPE_DIRECTIVE.format(block=qb.render(
        qb.QueueState("Review", "claude", "directive/demo", base_commit=base))),
        encoding="utf-8")
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md",
                            actor="robert-claude")
    assert "never diverged" in out["error"], out
    assert "base moved after merge" not in out["error"]
    assert store.read_state(path).status == "Review"


def test_landed_review_write_writes_nothing_for_a_docs_only_ref_tip(ws):
    """The Decision_Telemetry shape end to end: Blocked row, ref parked at a
    main commit whose only non-queue movement past Base is docs/notes/x.md.
    The verdict proves nothing - the write never happens and a recorded Head
    commit is left untouched."""
    repo, _ = ws
    base = run_git(repo, "rev-parse", "main").strip()
    (repo / "docs" / "notes").mkdir(parents=True, exist_ok=True)
    (repo / "docs" / "notes" / "x.md").write_text("n\n", encoding="utf-8")
    run_git(repo, "add", "docs/notes/x.md")
    run_git(repo, "commit", "-q", "-m", "note")
    run_git(repo, "push", "-q", "origin", "main")
    notes = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "branch", "directive/demo", notes)
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_SCOPE_DIRECTIVE.format(block=qb.render(
        qb.QueueState("Blocked", "claude", "directive/demo",
                      base_commit=base, head_commit=notes))),
        encoding="utf-8")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Review",
                             "Blocked", actor="agentflow-tick")
    assert "error" in out, out
    state = store.read_state(path)
    assert state.status == "Blocked"
    assert state.head_commit == notes


def test_landed_review_write_keeps_a_recorded_head_commit(ws):
    """Blocked -> Review on a proven landing: the proving sha is a main-side
    commit, never this row's work - a recorded Head commit is left alone."""
    repo, _ = ws
    path, base, landed = _directive_at_base(repo, "Blocked")
    (repo / "z.txt").write_text("z\n", encoding="utf-8")
    run_git(repo, "add", "z.txt")
    run_git(repo, "commit", "-q", "-m", "unrelated main commit")
    head = run_git(repo, "rev-parse", "main").strip()
    path.write_text(_SCOPE_DIRECTIVE.format(block=qb.render(
        qb.QueueState("Blocked", "claude", "directive/demo",
                      base_commit=base, head_commit=head))),
        encoding="utf-8")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Review",
                             "Blocked", actor="agentflow-tick",
                             note=f"already merged at {landed}")
    assert out["status"] == "Review", out
    assert store.read_state(path).head_commit == head


def test_merged_review_write_keeps_a_recorded_head_commit(ws):
    """In progress -> Review on a merged branch: the proving sha is the
    branch tip, but a recorded Head commit is never overwritten."""
    repo, _ = ws
    path = _directive_on_branch(repo, "In progress", merged=True)
    head = run_git(repo, "rev-parse", "main").strip()   # the merge commit
    path.write_text("# P\n\n" + qb.render(qb.QueueState(
        "In progress", "claude", "directive/demo", head_commit=head)) + "\n",
        encoding="utf-8")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Review",
                             "In progress", actor="agentflow-tick")
    assert out["status"] == "Review", out
    assert store.read_state(path).head_commit == head


def test_merged_review_write_records_no_head_for_a_non_work_tip(ws):
    """In progress -> Review where the merged tip's only commit past Base is
    docs/notes-only: the write still lands (the merge gate judges it work),
    but the tip carries no scope work - no Head commit is invented for it."""
    repo, _ = ws
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "docs" / "notes").mkdir(parents=True, exist_ok=True)
    (repo / "docs" / "notes" / "x.md").write_text("n\n", encoding="utf-8")
    run_git(repo, "add", "docs/notes/x.md")
    run_git(repo, "commit", "-q", "-m", "notes only")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge demo", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_SCOPE_DIRECTIVE.format(block=qb.render(
        qb.QueueState("In progress", "claude", "directive/demo",
                      base_commit=base))), encoding="utf-8")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Review",
                             "In progress", actor="agentflow-tick")
    assert out["status"] == "Review", out
    state = store.read_state(path)
    assert "branch already merged at" in state.log[-1]
    assert state.head_commit is None


def test_mark_done_rejects_an_unknown_outcome(ws):
    repo, _ = ws
    _directive_on_branch(repo, "Review", merged=True)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md",
                            actor="robert-claude", outcome="Done-ish")
    assert "unknown mark_done outcome" in out["error"]


def test_set_status_review_lands_a_blocked_row_whose_work_is_on_main(ws):
    """The tick's write path end to end: Blocked -> Review is refused by the
    commits-beyond gate on a branch at Base, then the landed verdict retried it
    - the note carries the sha the later mark_done close measures. The proving
    sha itself is a commit ON the merge target, not this row's work, so it is
    never recorded as Head commit (2026-10-04: that overwrite is what closed
    two rows on a docs/coverage commit)."""
    repo, _ = ws
    path, _, landed = _directive_at_base(repo, "Blocked")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Review", "Blocked",
                             actor="agentflow-tick", note=f"already merged at {landed}")
    assert out["status"] == "Review", out
    state = store.read_state(path)
    assert f"already merged at {landed}" in state.log[-1]
    assert state.head_commit is None


def test_set_status_review_still_refuses_a_blocked_row_with_no_landing(ws):
    """Fail closed: a Blocked row at Base whose scope never moved keeps the
    commits-beyond refusal - the verdict found nothing to retry on."""
    repo, _ = ws
    path, _, _ = _directive_at_base(repo, "Blocked", land=False)
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Review", "Blocked",
                             actor="agentflow-tick")
    assert "no commits" in out["error"]
    assert store.read_state(path).status == "Blocked"


def test_overseer_delegate_requeues_a_dead_blocked_run(ws, monkeypatch):
    """set_status computes the opt-in itself — server.py's set_directive_status
    cannot vouch it, so a delegate requeue must work through the plain call."""
    repo, _ = ws
    monkeypatch.setattr(config, "delegate_enabled", lambda env=None: True)
    _permissive_envelope(monkeypatch)
    path = add_directive(repo, "Blocked", "devin")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Queued", "Blocked",
                             actor="devin-overseer", note="stand-in: run pid gone")
    assert out["status"] == "Queued", out
    assert "devin-overseer (delegated) · Blocked → Queued" in store.read_state(path).log[-1]


def test_overseer_delegate_requeue_refused_without_the_opt_in(ws, monkeypatch):
    repo, _ = ws
    monkeypatch.setattr(config, "delegate_enabled", lambda env=None: False)
    path = add_directive(repo, "Blocked", "devin")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Queued", "Blocked",
                             actor="devin-overseer", note="stand-in: run pid gone")
    assert "Robert's call" in out["error"]
    assert store.read_state(path).status == "Blocked"


def test_overseer_delegate_requeue_holds_within_the_hour(ws, monkeypatch):
    """The window counts requeues by anyone: a human requeue minutes ago holds
    the delegate exactly like a delegated one would."""
    repo, _ = ws
    monkeypatch.setattr(config, "delegate_enabled", lambda env=None: True)
    _permissive_envelope(monkeypatch)
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    log = (f"{store.now_stamp()} · robert-claude-tower · Blocked → Queued — transient",)
    path.write_text("# Phase 1\n\n" + qb.render(qb.QueueState("Blocked", "devin", log=log)) + "\n",
                    encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "directive")
    run_git(repo, "push", "-q", "origin", "main")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Queued", "Blocked",
                             actor="devin-overseer", note="stand-in: run pid gone")
    assert "once per directive per hour" in out["error"]
    assert store.read_state(path).status == "Blocked"


def test_tobor_needs_via_chat(ws):
    repo, _ = ws
    add_directive(repo, "Queued", "robert")
    assert "error" in service.approve("DemoRepo", "Phase_1_Directive.md", actor="tobor")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="tobor", via_chat=True)
    assert out["status"] == "Approved"  # assigned to robert: approved, nothing dispatched


def test_protected_repo_refused_before_any_change(ws, monkeypatch):
    repo, launched = ws
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset({"DemoRepo"}))
    path = add_directive(repo, "Queued", "devin")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "protected" in out["error"]
    assert store.read_state(path).status == "Queued"
    assert launched == []


def test_set_status_refuses_a_protected_repo_for_a_non_robert_actor(ws, monkeypatch):
    """set_status was the one road to a status write that skipped the
    protected check (2026-09-25): a dispatched Devin run could set its own
    protected row straight to Review through set_directive_status."""
    repo, launched = ws
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset({"DemoRepo"}))
    path = add_directive(repo, "In progress", "devin")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Blocked", "In progress",
                             actor="devin", note="stalled")
    assert "protected" in out["error"]
    assert store.read_state(path).status == "In progress"


def test_set_status_still_works_for_robert_on_a_protected_repo(ws, monkeypatch):
    repo, launched = ws
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset({"DemoRepo"}))
    path = add_directive(repo, "In progress", "devin")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Blocked", "In progress",
                             actor="robert-claude", note="stalled by hand")
    assert out["status"] == "Blocked"
    assert store.read_state(path).status == "Blocked"


def test_protected_repo_refuses_every_assignee_but_robert(ws, monkeypatch):
    # tobor is not in CODE_AGENTS, so the old check let him straight through to a dispatch
    # running `openclaw agent` inside the live checkout. Every non-robert assignee refuses.
    repo, launched = ws
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset({"DemoRepo"}))
    path = add_directive(repo, "Queued", "tobor")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "protected" in out["error"]
    assert store.read_state(path).status == "Queued"
    assert launched == []

    robert = add_directive(repo, "Queued", "robert", name="Phase_2.md")
    out = service.approve("DemoRepo", "Phase_2.md", actor="robert-claude")
    assert out["status"] == "Approved"          # approved for Robert; nothing dispatched
    assert store.read_state(robert).status == "Approved"
    assert launched == []


def test_protected_repo_refuses_a_claude_dispatch(ws, monkeypatch):
    """Claude_Model_Lanes §5 case 9 / §4: the guard covers claude assignees —
    a claude directive in a production service repo refuses before any change, and a
    `Model` row does not open it either."""
    repo, launched = ws
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset({"DemoRepo"}))
    path = add_directive(repo, "Queued", "claude")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "protected" in out["error"]
    assert store.read_state(path).status == "Queued"
    assert launched == []


def test_redispatch_never_launches_on_a_protected_repo(ws, monkeypatch):
    # approve() is not the only road to _dispatch: an Approved status can arrive via
    # redispatch, a hand edit, or a synced queue block, so the guard sits at _dispatch.
    repo, launched = ws
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset({"DemoRepo"}))
    path = add_directive(repo, "Approved", "devin")
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "protected" in out["error"]
    assert store.read_state(path).status == "Approved"
    assert launched == []


def test_nudge_never_launches_on_a_protected_repo(ws, monkeypatch):
    """nudge() spawns a devin process in the run's worktree — the same launch
    surface approve()/_dispatch() refuse, so it takes the same guard."""
    repo, launched = ws
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset({"DemoRepo"}))
    add_directive(repo, "Blocked", "devin")
    out = service.nudge("DemoRepo", "Phase_1_Directive.md", "finish the verify",
                        actor="robert-claude")
    assert "protected" in out["error"]
    assert launched == []


def test_nudge_resumes_a_dead_run_in_its_worktree(ws, tmp_path, monkeypatch):
    repo, launched = ws
    branch = "directive/demorepo-phase-1-directive"
    path = add_directive(repo, "Blocked", "devin", branch=branch)
    # The dead run's record: pid -1 is never alive, and its per-run sandbox
    # config sits beside the log where the dispatch wrote it.
    config.DISPATCH_LOG_DIR.mkdir(parents=True, exist_ok=True)
    old_log = config.DISPATCH_LOG_DIR / "old.log"
    old_log.write_text("", encoding="utf-8")
    (config.DISPATCH_LOG_DIR / "old.devin.json").write_text("{}", encoding="utf-8")
    runner.record_run("DemoRepo", "Phase_1_Directive.md", "devin", -1, old_log)
    workdir = config.WORKTREES_ROOT / "DemoRepo--demorepo-phase-1-directive"
    workdir.mkdir(parents=True)
    monkeypatch.setattr(runner, "devin_sessions",
                        lambda *a, **k: [{"id": "sess-9", "last_activity_at": 1}])
    # last_runs() consults the devin_cli_mcp run store for supervisor resumes;
    # an empty one keeps this hermetic.
    try:
        from devin_cli_mcp import runs as devin_runs
    except ImportError:
        pass
    else:
        monkeypatch.setattr(devin_runs, "all_records", lambda: [])

    out = service.nudge("DemoRepo", "Phase_1_Directive.md", "finish the verify",
                        actor="robert-claude")

    assert out["status"] == "nudged", out
    assert out["pid"] == 999 and out["session"] == "sess-9"
    cmd, cwd = launched[0]
    assert cmd[:3] == ["C:/bin/devin.exe", "--resume", "sess-9"]
    assert "finish the verify" in cmd
    assert cwd == workdir
    # Recorded like a dispatch, and the queue log says who interfered and why.
    lines = (config.DISPATCH_LOG_DIR / "runs.jsonl").read_text(
        encoding="utf-8").strip().splitlines()
    assert json.loads(lines[-1])["nudge_of_pid"] == -1
    assert store.read_state(path).log[-1].endswith("nudged: finish the verify")


def test_approve_claude_tower_dispatches_on_the_tower(ws, monkeypatch):
    repo, launched = ws
    monkeypatch.setattr(config, "INSTALL_NAME", "tower-b")
    path = add_directive(repo, "Queued", "claude")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", assigned_to="claude-tower",
                          actor="robert-claude")
    assert out["status"] == "In progress", out
    assert len(launched) == 1
    assert store.read_state(path).assigned_to == "claude-tower"


def test_approve_claude_tower_defers_on_the_laptop(ws, monkeypatch):
    """The cross-install approval fix: a host-scoped approve on the wrong
    install still lands Queued -> Approved - only the LAUNCH defers to the
    named install, whose tick picks the row up after the block syncs."""
    repo, launched = ws
    monkeypatch.setattr(config, "INSTALL_NAME", "personal-laptop")
    path = add_directive(repo, "Queued", "claude-tower")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "Approved", out
    assert out["dispatch"] == "deferred"
    assert out["dispatch_on"] == "tower-b"
    assert launched == []
    state = store.read_state(path)
    assert state.status == "Approved"
    assert "dispatch deferred to tower-b" in state.log[-1]


def test_approve_claude_tower_defers_when_install_unconfigured(ws, monkeypatch):
    """An unconfigured INSTALL_NAME never matches a scope, so the approval
    lands and the dispatch stays refused (deferred) - not the other way."""
    repo, launched = ws
    monkeypatch.setattr(config, "INSTALL_NAME", "")
    path = add_directive(repo, "Queued", "claude-tower")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "Approved", out
    assert out["dispatch"] == "deferred"
    assert out["dispatch_on"] == "tower-b"
    assert launched == []
    state = store.read_state(path)
    assert state.status == "Approved"
    assert "dispatch deferred to tower-b" in state.log[-1]


def test_approve_claude_laptop_dispatches_on_the_laptop(ws, monkeypatch):
    repo, launched = ws
    monkeypatch.setattr(config, "INSTALL_NAME", "personal-laptop")
    add_directive(repo, "Queued", "claude-laptop")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert len(launched) == 1


def test_approve_claude_laptop_defers_on_the_tower(ws, monkeypatch):
    repo, launched = ws
    monkeypatch.setattr(config, "INSTALL_NAME", "tower-b")
    path = add_directive(repo, "Queued", "claude-laptop")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "Approved", out
    assert out["dispatch"] == "deferred"
    assert out["dispatch_on"] == "personal-laptop"
    assert launched == []
    state = store.read_state(path)
    assert state.status == "Approved"
    assert "dispatch deferred to personal-laptop" in state.log[-1]


def test_plain_claude_dispatches_whatever_the_install_name(ws, monkeypatch):
    repo, launched = ws
    for i, name in enumerate(("tower-b", "personal-laptop", "")):
        monkeypatch.setattr(config, "INSTALL_NAME", name)
        add_directive(repo, "Queued", "claude", name=f"Phase_{i}.md")
        out = service.approve("DemoRepo", f"Phase_{i}.md", actor="robert-claude")
        assert out["status"] == "In progress", out
    assert len(launched) == 3


# --- host-scoped devin: same defer-to-the-named-install rule as claude-* -----


def test_approve_devin_tower_dispatches_on_the_tower(ws, monkeypatch):
    repo, launched = ws
    monkeypatch.setattr(config, "INSTALL_NAME", "tower-b")
    path = add_directive(repo, "Queued", "devin-tower")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert len(launched) == 1
    assert store.read_state(path).assigned_to == "devin-tower"
    cmd, _ = launched[0]
    # resolve_cli is faked in ws; the scoped name still drives the devin command
    # shape and the per-run permissions config.
    assert "--respect-workspace-trust" in cmd and "--config" in cmd


def test_approve_devin_laptop_defers_on_the_tower(ws, monkeypatch):
    repo, launched = ws
    monkeypatch.setattr(config, "INSTALL_NAME", "tower-b")
    path = add_directive(repo, "Queued", "devin-laptop")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "Approved", out
    assert out["dispatch"] == "deferred"
    assert out["dispatch_on"] == "personal-laptop"
    assert launched == []
    state = store.read_state(path)
    assert state.status == "Approved"
    assert "dispatch deferred to personal-laptop" in state.log[-1]


def test_approve_devin_tower_defers_on_the_laptop_and_unconfigured(ws, monkeypatch):
    repo, launched = ws
    for i, install in enumerate(("personal-laptop", "")):
        monkeypatch.setattr(config, "INSTALL_NAME", install)
        # A distinct file per install: add_directive commits+pushes, and a
        # byte-identical second write has nothing to commit.
        name = f"Phase_{i}.md"
        path = add_directive(repo, "Queued", "devin-tower", name=name)
        out = service.approve("DemoRepo", name, actor="robert-claude")
        assert out["status"] == "Approved", out
        assert out["dispatch"] == "deferred"
        assert out["dispatch_on"] == "tower-b"
        assert launched == []
        state = store.read_state(path)
        assert state.status == "Approved"
        assert "dispatch deferred to tower-b" in state.log[-1]


def test_redispatch_refuses_a_sibling_scoped_devin(ws, monkeypatch):
    """The dispatch-side check: an Approved devin-laptop directive that synced to
    the tower must never launch there — approve() alone cannot guard a status
    that arrived via a pull."""
    repo, launched = ws
    monkeypatch.setattr(config, "INSTALL_NAME", "tower-b")
    path = add_directive(repo, "Approved", "devin-laptop")
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="agentflow-tick")
    assert out["error"] == ("devin-laptop must be approved from that install "
                            "(this one is tower-b)")
    assert store.read_state(path).status == "Approved"
    assert launched == []


def test_devin_tower_redispatches_on_the_tower(ws, monkeypatch):
    repo, launched = ws
    monkeypatch.setattr(config, "INSTALL_NAME", "tower-b")
    add_directive(repo, "Approved", "devin-tower")
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="agentflow-tick")
    assert out["status"] == "In progress", out
    assert len(launched) == 1


def test_plain_devin_dispatches_whatever_the_install_name(ws, monkeypatch):
    """Unscoped devin is the first-come lane: no install name ever refuses it."""
    repo, launched = ws
    for i, name in enumerate(("tower-b", "personal-laptop", "")):
        monkeypatch.setattr(config, "INSTALL_NAME", name)
        add_directive(repo, "Queued", "devin", name=f"Phase_{i}.md")
        out = service.approve("DemoRepo", f"Phase_{i}.md", actor="robert-claude")
        assert out["status"] == "In progress", out
    assert len(launched) == 3


# --- approve is idempotent: a second approve reports state, never re-dispatches


def test_approve_on_a_non_queued_directive_reports_state(ws):
    """The 2026-09-21 race: two approvers approved the same directives minutes
    apart and each produced a dispatch. A second approve is a state report — no
    transition write, no launch, no error — whatever status it finds."""
    repo, launched = ws
    for i, status in enumerate(("Approved", "Review", "Done", "Blocked", "Superseded")):
        name = f"Phase_{i}.md"
        path = add_directive(repo, status, "claude", name=name)
        out = service.approve("DemoRepo", name, actor="robert-claude")
        assert "error" not in out, out
        assert out["status"] == status
        assert out["note"] == f"already {status}; no dispatch"
        state = store.read_state(path)
        assert state.status == status
        assert state.log == ()                     # no transition write: the log gained nothing
    assert launched == []


def test_a_second_approve_after_dispatch_reports_in_progress(ws):
    """Approve -> dispatch -> approve again: the Queued happy path is unchanged
    and the repeat call reports In progress without launching a second run."""
    repo, launched = ws
    path = add_directive(repo, "Queued", "claude")
    first = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert first["status"] == "In progress" and len(launched) == 1
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "error" not in out, out
    assert out["status"] == "In progress"
    assert out["note"] == "already In progress; no dispatch"
    assert len(launched) == 1                      # no second dispatch
    assert store.read_state(path).status == "In progress"


def test_approve_on_a_directive_with_no_queue_block_reports_none(ws):
    """A directive nobody ever queued is also 'not Queued': the report says so
    instead of the old 'expected Queued' error."""
    repo, launched = ws
    add_directive(repo)                            # no queue block at all
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "error" not in out, out
    assert out["status"] is None
    assert out["note"] == "already not queued; no dispatch"
    assert launched == []


def test_an_approve_that_loses_the_write_race_still_reports_state(ws, monkeypatch):
    """Two approvers can both read Queued before either writes: the loser of the
    optimistic-concurrency write gets the same state report, not an error — and
    only one dispatch ever happened."""
    repo, launched = ws
    path = add_directive(repo, "Queued", "claude")
    real_update_status = store.update_status

    def peer_wins(path_, repo_root, new_status, expected, actor_, **kwargs):
        if new_status == "Approved":
            # The peer's identical Queued -> Approved write lands first, so this
            # caller's write is refused exactly as store refuses a stale status.
            real_update_status(path_, repo_root, new_status, expected, actor_, **kwargs)
            raise store.StoreError(
                "status changed since you read it: now Approved, expected Queued")
        return real_update_status(path_, repo_root, new_status, expected, actor_, **kwargs)

    monkeypatch.setattr(store, "update_status", peer_wins)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "error" not in out, out
    assert out["status"] == "Approved"
    assert out["note"] == "already Approved; no dispatch"
    assert launched == []
    assert store.read_state(path).status == "Approved"


def test_redispatch_refuses_anything_not_approved(ws):
    """Pin the dispatch-side guard: dispatch_directive/redispatch already refuse
    a non-Approved directive — approve()'s idempotency does not cover a status
    that never was, or is no longer, Approved."""
    repo, launched = ws
    for i, status in enumerate(("Queued", "In progress", "Review", "Done")):
        name = f"Phase_{i}.md"
        path = add_directive(repo, status, "claude", name=name)
        out = service.redispatch("DemoRepo", name, actor="robert-claude")
        assert "only an Approved directive can be dispatched" in out["error"]
        assert store.read_state(path).status == status
    assert launched == []


# --- claim against the remote, not the working tree ----------------------------


def _peer_claims(repo, name="Phase_1_Directive.md", install="tower-b", agent="devin"):
    """The sibling install's claim, pushed to the real origin: the remote queue
    block reads In progress with a 'dispatched <agent> on <install>' log entry —
    the exact shape a peer's dispatch leaves behind."""
    peer = _peer_clone(repo, name="peer-claim")
    path = peer / "docs" / "directives" / name
    note = f"dispatched {agent} on {install} in C:/peer/wt" if install \
        else f"dispatched {agent} in C:/peer/wt"
    path.write_text(
        qb.apply(path.read_text(encoding="utf-8"), "In progress", "dispatcher",
                 "2026-09-22 12:00", branch="directive/x", note=note),
        encoding="utf-8")
    run_git(peer, "add", "-A")
    run_git(peer, "commit", "-q", "-m", "claimed")
    run_git(peer, "push", "-q", "origin", "HEAD:main")


def test_a_peers_committed_claim_blocks_the_local_dispatch(ws):
    """The race this directive exists for: the peer pushed its Approved ->
    In progress seconds ago while the local checkout still reads Approved.
    The claim check reads origin, so the loser learns who took it."""
    repo, launched = ws
    path = add_directive(repo, "Approved", "devin")
    _peer_claims(repo, install="tower-b")
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="agentflow-tick")
    assert out["error"] == "claimed by tower-b"
    assert out["status"] == "In progress"
    assert store.read_state(path).status == "Approved"
    assert launched == []


def test_a_peer_claim_with_an_old_format_note_still_reports_an_owner(ws):
    """A pre-install-name dispatch note has no 'on <install>' to parse; the
    refusal still reports a claim rather than a bare remote-status mismatch."""
    repo, launched = ws
    add_directive(repo, "Approved", "devin")
    _peer_claims(repo, install=None)
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="agentflow-tick")
    assert out["error"] == "claimed by a peer install"
    assert launched == []


def test_a_remote_status_moved_past_the_claim_refuses(ws):
    """Remote moved on without a dispatch transition (Superseded): refuse with
    the remote status, not a fabricated claim owner."""
    repo, launched = ws
    add_directive(repo, "Approved", "devin")
    peer = _peer_clone(repo, name="peer-supersede")
    path = peer / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text(
        qb.apply(path.read_text(encoding="utf-8"), "Superseded", "robert-claude",
                 "2026-09-22 12:30", note="folded into another directive"),
        encoding="utf-8")
    run_git(peer, "add", "-A")
    run_git(peer, "commit", "-q", "-m", "superseded")
    run_git(peer, "push", "-q", "origin", "HEAD:main")
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="agentflow-tick")
    assert out["error"] == "remote status is Superseded; refusing to claim"
    assert launched == []


def test_a_peer_claim_on_the_other_remote_still_blocks_the_dispatch(ws):
    """Fork topology: the laptop's writable remote is upstream (rfd62794), the
    Tower's is origin (mirror-org). An origin-only claim check cannot see a
    dispatch the laptop pushed to upstream — that blind spot is how the
    2026-09-23 12:22/12:32 double-dispatch happened. Every configured remote
    gets fetched and its furthest-advanced queue status wins."""
    repo, launched = ws
    add_directive(repo, "Approved", "devin")
    bare2 = repo.parent.parent / "upstream.git"
    run_git(repo.parent.parent, "init", "-q", "--bare", "-b", "main", str(bare2))
    run_git(repo, "remote", "add", "upstream", str(bare2))
    run_git(repo, "push", "-q", "upstream", "main")
    # The peer claimed the directive on ITS remote; origin still says Approved.
    peer = repo.parent.parent / "peer-upstream"
    run_git(repo.parent.parent, "clone", "-q", str(bare2), str(peer))
    path = peer / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text(
        qb.apply(path.read_text(encoding="utf-8"), "In progress", "dispatcher",
                 "2026-09-23 12:22", branch="directive/x",
                 note="dispatched devin on personal-laptop in C:/peer/wt"),
        encoding="utf-8")
    run_git(peer, "add", "-A")
    run_git(peer, "commit", "-q", "-m", "claimed")
    run_git(peer, "push", "-q", "origin", "HEAD:main")
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="agentflow-tick")
    assert out["error"] == "claimed by personal-laptop"
    assert launched == []


def test_the_claim_check_fails_closed_when_no_remote_is_readable(ws):
    """Every remote unreachable or missing: nothing about the peers' queue
    state is known, so the row refuses rather than risk a duplicate."""
    repo, launched = ws
    add_directive(repo, "Approved", "devin")
    run_git(repo, "remote", "set-url", "origin", str(repo.parent / "gone.git"))
    run_git(repo, "remote", "add", "upstream", str(repo.parent / "gone2.git"))
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="agentflow-tick")
    assert out["error"].startswith("cannot verify the remote queue (")
    assert "refusing to claim" in out["error"]
    assert launched == []


def test_stacked_directive_reads_claim_from_default_branch(ws):
    """A stacked directive (with base_branch set) should read its claim check
    from the default branch (main), not the base branch feature branch which may
    carry a stale queue block. The base branch holds an old 'In progress' claim,
    but the default branch says Approved, so dispatch should proceed."""
    repo, launched = ws
    # Add the stacked directive with a base_branch
    path = add_directive(repo, "Approved", "devin", base_branch="feature/stack")
    # Create a feature branch and push an old "In progress" state there
    run_git(repo, "checkout", "-q", "-b", "feature/stack")
    feature_path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    feature_path.write_text(
        qb.apply(feature_path.read_text(encoding="utf-8"), "In progress",
                 "dispatcher", "2026-09-22 11:00", branch="directive/x",
                 note="dispatched devin on tower-b in C:/peer/wt"),
        encoding="utf-8")
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "old claim on feature branch")
    run_git(repo, "push", "-q", "origin", "feature/stack")
    # Switch back to main where Approved is the current state
    run_git(repo, "checkout", "-q", "main")
    # The claim check should read from main, not feature/stack, so dispatch succeeds
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="agentflow-tick")
    assert "error" not in out, out
    assert out["status"] == "In progress"
    assert len(launched) == 1


def test_stacked_directive_still_refuses_claim_on_default_branch(ws):
    """A stacked directive still refuses dispatch if the DEFAULT branch (not the
    base branch) has a genuine 'In progress' claim. This confirms the fix reads
    from the right place and still validates claims."""
    repo, launched = ws
    # Add the stacked directive with a base_branch
    path = add_directive(repo, "Approved", "devin", base_branch="feature/stack")
    # Create a peer claim on the default branch (main)
    _peer_claims(repo, install="tower-b")
    # The claim check should see the In progress claim on main and refuse
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="agentflow-tick")
    assert out["error"] == "claimed by tower-b"
    assert out["status"] == "In progress"
    assert launched == []


def test_a_hostile_base_branch_is_refused_before_the_fetch(ws):
    """A Base branch row is free text that reaches `git fetch <remote> -- <ref>`
    in worktree_refs: a refspec writes a local ref, an option shape runs a
    command. The dispatch refuses it before the claim path spends it."""
    repo, launched = ws
    add_directive(repo, "Approved", "devin",
                  base_branch="x:refs/heads/injected")
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="agentflow-tick")
    assert "invalid Base branch" in out["error"]
    assert launched == []
    assert store.git(repo, "rev-parse", "--verify", "--quiet",
                     "refs/heads/injected").returncode != 0


def _dev_checkout(repo, name="Phase_1_Directive.md"):
    """The ExampleMCP shape: the repo's queue convention lives on `dev` while
    origin/HEAD still answers `main` - the directive file exists only on dev,
    carrying `Base branch | dev`, and the live checkout sits on dev."""
    run_git(repo, "checkout", "-q", "-b", "dev")
    path = repo / "docs" / "directives" / name
    path.write_text("# Phase 1\n\n" + qb.render(
        qb.QueueState("Approved", "devin", base_branch="dev")) + "\n",
        encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "directive")
    run_git(repo, "push", "-q", "origin", "dev")
    return path


def test_dev_base_directive_claims_against_the_queue_home_branch(ws):
    """origin/HEAD answers `main` even when the queue lives on `dev`: probing
    origin/main for the block refused every Approved dev-convention row
    (ExampleMCP, 2026-10-11). The claim check reads the remote ref the claim
    itself pushes to - this checkout's own branch."""
    repo, launched = ws
    _dev_checkout(repo)
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="agentflow-tick")
    assert "error" not in out, out
    assert out["status"] == "In progress"
    assert len(launched) == 1


def test_dev_base_directive_still_refuses_a_remote_claim(ws):
    """Same shape, losing case: a peer's In progress on origin/dev still refuses
    the claim - the check moved to the right ref, it did not go away."""
    repo, launched = ws
    _dev_checkout(repo)
    peer = _peer_clone(repo, name="peer-dev")
    run_git(peer, "checkout", "-q", "-b", "dev", "origin/dev")
    path = peer / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text(
        qb.apply(path.read_text(encoding="utf-8"), "In progress", "dispatcher",
                 "2026-09-22 12:00", branch="directive/x",
                 note="dispatched devin on tower-b in C:/peer/wt"),
        encoding="utf-8")
    run_git(peer, "add", "-A")
    run_git(peer, "commit", "-q", "-m", "claimed")
    run_git(peer, "push", "-q", "origin", "HEAD:dev")
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="agentflow-tick")
    assert out["error"] == "claimed by tower-b"
    assert out["status"] == "In progress"
    assert launched == []


def test_remote_queue_state_reads_the_named_base_ref(ws):
    """_remote_queue_state probes <remote>/<base>:<rel> verbatim - `dev` finds
    the block on this fixture while `main` reports it absent on the same repo."""
    repo, _ = ws
    _dev_checkout(repo)
    rel = "docs/directives/Phase_1_Directive.md"
    state, reason = service._remote_queue_state(repo, rel, "dev")
    assert reason is None
    assert state.status == "Approved"
    state, reason = service._remote_queue_state(repo, rel, "main")
    assert state is None
    assert f"no {rel} on origin/main" in reason


# --- the non-main-checkout claim path -----------------------------------------
#
# queue_branch() answers whatever branch the live checkout sits on, not the
# queue's home convention: a `wip`/work branch left checked out on a main-home
# repo would make the remote vote read origin/<checkout-branch> and the claim
# CAS push to that ref - a claim no home-watching peer reads. The coordinator
# ruling (mail 688505): refuse before the first push unless the checkout IS
# the queue home or the row's declared Base branch (the dev-convention case).


def test_a_non_main_checkout_refuses_a_claim_its_own_ref_cannot_vouch(ws):
    """On a `wip` checkout with the directive file untracked there the claim
    is still refused, but by the checkout guard, which runs first: the remote
    vote's `cannot verify the remote queue` text is not reachable on this
    shape any more. Asserts the guard's exact message and that origin/wip is
    never created."""
    repo, launched = ws
    add_directive(repo, "Approved", "devin")
    run_git(repo, "checkout", "-q", "-b", "wip")
    run_git(repo, "rm", "-q", "--cached", "docs/directives/Phase_1_Directive.md")
    run_git(repo, "commit", "-q", "-m", "untrack the directive on wip")
    assert store.queue_branch(repo) == "wip"
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="agentflow-tick")
    assert out["error"] == ("live checkout is on 'wip', not the queue home "
                            "'main'; switch the checkout to 'main' or declare "
                            "'wip' as this row's Base branch; refusing to claim")
    assert out["status"] == "Approved"
    assert launched == []
    assert store.git(repo, "rev-parse", "--verify", "--quiet",
                     "refs/remotes/origin/wip").returncode != 0


def test_a_detached_checkout_answers_the_queue_home_branch(ws):
    """`rev-parse --abbrev-ref HEAD` prints the literal 'HEAD' on a detached
    checkout, so _current_branch used to return 'HEAD' and queue_branch
    answered 'HEAD' - the claim guard then refused every detached dispatch
    (the 007_ServiceOne stall). Detached must fall back to default_branch."""
    repo, _launched = ws
    add_directive(repo, "Approved", "devin")
    run_git(repo, "checkout", "-q", "--detach", "HEAD")
    assert store.queue_branch(repo) == "main"


def test_a_non_main_checkout_refuses_a_claim_its_own_ref_could_vouch(ws):
    """The found hazard, now refused (mail 688505): the file committed on
    `wip` used to let push_status create origin/wip carrying it, the vote
    read THAT ref, and the claim proceeded where no main-watching peer ever
    looks - the double-claim window reopened by the checkout's own HEAD. The
    checkout guard now refuses before the first push: the row stays
    Approved, nothing launches, and origin/wip is never created."""
    repo, launched = ws
    add_directive(repo, "Approved", "devin")
    run_git(repo, "checkout", "-q", "-b", "wip")
    assert store.git(repo, "rev-parse", "--verify", "--quiet",
                     "refs/remotes/origin/wip").returncode != 0
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="agentflow-tick")
    assert out["error"] == ("live checkout is on 'wip', not the queue home "
                            "'main'; switch the checkout to 'main' or declare "
                            "'wip' as this row's Base branch; refusing to claim")
    assert out["status"] == "Approved"
    assert launched == []
    # The no-push half is the point: a refused attempt never creates the ref
    # that would have vouched for the claim.
    assert store.git(repo, "rev-parse", "--verify", "--quiet",
                     "refs/remotes/origin/wip").returncode != 0
    assert store.git(repo, "ls-remote", "origin", "wip").stdout.strip() == ""


def test_a_non_main_checkout_refuses_a_pipeline_parent_claim(ws):
    """The pipeline-parent claim writes Approved -> In progress itself (and
    commit_status pushes on that transition), so the checkout guard must run
    before it: on `wip` the refusal leaves the row Approved, launches nothing
    and never creates origin/wip."""
    repo, launched = ws
    path = add_directive(repo, "Approved", "devin", pipeline="x")
    run_git(repo, "checkout", "-q", "-b", "wip")
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="agentflow-tick")
    assert out["error"] == ("live checkout is on 'wip', not the queue home "
                            "'main'; switch the checkout to 'main' or declare "
                            "'wip' as this row's Base branch; refusing to claim")
    assert out["status"] == "Approved"
    assert store.read_state(path).status == "Approved"
    assert launched == []
    assert store.git(repo, "rev-parse", "--verify", "--quiet",
                     "refs/remotes/origin/wip").returncode != 0
    assert store.git(repo, "ls-remote", "origin", "wip").stdout.strip() == ""


def test_an_admission_hold_leaves_the_directive_approved(ws, monkeypatch):
    """The 2026-09-23 pile-up: eight delegated approvals dispatched inside two
    minutes because _dispatch had no capacity gate (the gate only existed on
    the tick path). A hold must not consume the approval: the row stays
    Approved, nothing launches, the next tick picks it up when a slot frees."""
    repo, launched = ws
    path = add_directive(repo, "Queued", "devin")
    monkeypatch.setattr(service.admission, "hold",
                        lambda agent, repo=None, **kw: "1 agent(s) already running (max_concurrent_agents=1)")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["error"].startswith("held:")
    assert out["status"] == "Approved"
    assert out["held"] == ["1 agent(s) already running (max_concurrent_agents=1)"]
    assert store.read_state(path).status == "Approved"
    assert launched == []


# --- capacity balancing: an opted-in install may hand an unscoped AgentFlow ----
# --- directive to the peer with more headroom (2026-09-23 capacity-sharing) ---


@pytest.fixture
def ws_af(tmp_path, monkeypatch):
    """The ws fixture with the repo named AgentFlow - the only repo a balance
    handoff may move between installs."""
    root = tmp_path / "ws" / "AgentFlow"
    (root / "docs" / "directives").mkdir(parents=True)
    run_git(tmp_path, "init", "-q", "-b", "main", str(root))
    (root / "README.md").write_text("demo\n", encoding="utf-8")
    run_git(root, "add", ".")
    run_git(root, "commit", "-q", "-m", "init")
    bare = tmp_path / "origin.git"
    run_git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    run_git(root, "remote", "add", "origin", str(bare))
    run_git(root, "push", "-q", "-u", "origin", "main")
    monkeypatch.setattr(config, "WORKSPACE_ROOT", root.parent)
    monkeypatch.setattr(config, "WORKTREES_ROOT", tmp_path / "wt")
    monkeypatch.setattr(config, "DISPATCH_LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset())
    monkeypatch.setattr(config, "commit_status_enabled", lambda env=None: False)
    monkeypatch.setattr(config, "DEVIN_BASE_CONFIG", tmp_path / "no_such_devin_config.json")
    monkeypatch.setattr(runner, "resolve_cli", lambda agent: f"C:/bin/{agent}.exe")
    monkeypatch.setattr(runner, "SPAWN_CHECK_SECONDS", 0)
    launched = []
    monkeypatch.setattr(runner, "launch",
                        lambda cmd, cwd, log, **kw: launched.append((cmd, cwd)) or FakeProc(999))
    try:
        from devin_cli_mcp import dispatch as devin_dispatch, registry as devin_registry
    except ImportError:
        pass
    else:
        monkeypatch.setattr(devin_registry, "sessions_for", lambda wd: [])
        monkeypatch.setattr(devin_dispatch, "supervise_launched",
                            lambda *a, **k: SimpleNamespace(note=None))
    return root, launched


def _headroom(cap):
    """The spec's one formula, kept local so the fake never depends on the real
    module's internals: agents_max - agents_running, None when unmeasurable."""
    if not isinstance(cap, dict):
        return None
    try:
        return int(cap["agents_max"]) - int(cap["agents_running"])
    except (KeyError, TypeError, ValueError):
        return None


def _fake_balance(decision=None, **kw):
    """Stands in for agentflow_loop.balance: load_settings/enabled/choose/headroom."""
    base = dict(load_settings=lambda: SimpleNamespace(),
                enabled=lambda settings: True,
                choose=lambda settings, agent: decision
                       or {"peer": None, "peers": [], "local": {}},
                headroom=_headroom)
    base.update(kw)
    return SimpleNamespace(**base)


def _peer_win(label="Tower", headroom=2):
    peer = {"install": "tower-b", "label": label, "eligible": True,
            "headroom": headroom, "free_ram_mb": 18432}
    return {"peer": peer, "peers": [peer],
            "local": {"agents_running": 1, "agents_max": 1, "free_ram_mb": 4096}}


def test_balance_off_never_even_asks_the_peer(ws_af, monkeypatch):
    """Default posture: without [collective] balance = true the dispatch is
    byte-identical to before - choose() is never reached."""
    repo, launched = ws_af
    add_directive(repo, "Queued", "devin")
    asked = []
    fake = _fake_balance(enabled=lambda settings: False,
                         choose=lambda s, a: asked.append(a) or _peer_win())
    monkeypatch.setattr(service, "_balance_mod", lambda: fake)
    out = service.approve("AgentFlow", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert launched and asked == []


def test_a_peer_with_more_headroom_takes_the_handoff(ws_af, monkeypatch):
    """The handoff record is the ordinary Approved -> Blocked write with a
    'handoff:' note - the receiving install's takeover already reads it. No
    worktree, no process, no second claim path."""
    repo, launched = ws_af
    path = add_directive(repo, "Queued", "devin")
    monkeypatch.setattr(service, "_balance_mod",
                        lambda: _fake_balance(decision=_peer_win()))
    out = service.approve("AgentFlow", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "Blocked" and out["handoff"] == "Tower"
    assert launched == []
    state = store.read_state(path)
    assert state.status == "Blocked"
    assert "handoff:" in state.log[-1] and "Tower" in state.log[-1]
    assert service.BALANCE_ACTOR in state.log[-1]
    assert out["balance"]["peer"]["install"] == "tower-b"


def test_no_eligible_peer_dispatches_locally(ws_af, monkeypatch):
    """Peers all ineligible (or silent) -> the dispatch is local, exactly as
    today: fail closed, never strand the work."""
    repo, launched = ws_af
    add_directive(repo, "Queued", "devin")
    decision = {"peer": None,
                "peers": [{"install": "tower-b", "eligible": False,
                           "reason": "full: 2/2 slots"}],
                "local": {"agents_running": 0, "agents_max": 2, "free_ram_mb": 8000}}
    monkeypatch.setattr(service, "_balance_mod", lambda: _fake_balance(decision=decision))
    out = service.approve("AgentFlow", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress" and launched


def test_a_held_install_still_hands_off_to_a_peer(ws_af, monkeypatch):
    """The case balancing exists for: this install is at capacity, the peer has
    headroom - the work moves instead of waiting for a slot here."""
    repo, launched = ws_af
    path = add_directive(repo, "Queued", "devin")
    monkeypatch.setattr(service, "admission",
                        SimpleNamespace(hold=lambda agent, repo=None, **kw: "1/1 agent slots busy"))
    monkeypatch.setattr(service, "_balance_mod",
                        lambda: _fake_balance(decision=_peer_win()))
    out = service.approve("AgentFlow", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "Blocked" and out["handoff"] == "Tower"
    assert launched == []
    assert store.read_state(path).status == "Blocked"


def test_a_held_install_with_no_eligible_peer_stays_held(ws_af, monkeypatch):
    """Held here and no peer wins -> the ordinary held outcome, unchanged."""
    repo, launched = ws_af
    path = add_directive(repo, "Queued", "devin")
    monkeypatch.setattr(service, "admission",
                        SimpleNamespace(hold=lambda agent, repo=None, **kw: "1/1 agent slots busy"))
    monkeypatch.setattr(service, "_balance_mod", lambda: _fake_balance())
    out = service.approve("AgentFlow", "Phase_1_Directive.md", actor="robert-claude")
    assert out["error"].startswith("held:") and out["held"] == ["1/1 agent slots busy"]
    assert store.read_state(path).status == "Approved"
    assert launched == []


def test_a_scoped_assignee_never_balances(ws_af, monkeypatch):
    """devin-tower names its install already - no peer read, no pick, even with
    balance on."""
    repo, launched = ws_af
    add_directive(repo, "Queued", "devin-tower")
    asked = []
    monkeypatch.setattr(config, "INSTALL_NAME", "tower-b")
    fake = _fake_balance(choose=lambda s, a: asked.append(a) or _peer_win())
    monkeypatch.setattr(service, "_balance_mod", lambda: fake)
    out = service.approve("AgentFlow", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress" and launched
    assert asked == []


def test_a_non_agentflow_repo_never_balances(ws, monkeypatch):
    """handoff.py moves AgentFlow directives only (C2); a directive in any other
    repo dispatches locally even when a peer would win."""
    repo, launched = ws
    add_directive(repo, "Queued", "devin")
    asked = []
    fake = _fake_balance(choose=lambda s, a: asked.append(a) or _peer_win())
    monkeypatch.setattr(service, "_balance_mod", lambda: fake)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress" and launched
    assert asked == []


def test_a_lost_claim_race_never_reaches_the_balance_pick(ws_af, monkeypatch):
    """The peer pushed its claim seconds ago; balancing inherits the remote
    check - the loser never writes a handoff, and nothing runs twice."""
    repo, launched = ws_af
    path = add_directive(repo, "Approved", "devin")
    _peer_claims(repo, install="tower-b")
    asked = []
    fake = _fake_balance(choose=lambda s, a: asked.append(a) or _peer_win())
    monkeypatch.setattr(service, "_balance_mod", lambda: fake)
    out = service.redispatch("AgentFlow", "Phase_1_Directive.md", actor="agentflow-tick")
    assert out["error"] == "claimed by tower-b"
    assert asked == []                                     # refused before the pick
    assert store.read_state(path).status == "Approved"
    assert launched == []


def test_a_directive_with_a_branch_stays_where_the_work_is(ws_af, monkeypatch):
    """A recorded branch means a worktree exists somewhere; a plain handoff
    would strand it, so balancing skips it."""
    repo, launched = ws_af
    add_directive(repo, "Approved", "devin")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    seeded = dataclasses.replace(store.read_state(path),
                                 branch="directive/agentflow-phase-1")
    path.write_text(qb.splice(path.read_text(encoding="utf-8"), seeded),
                    encoding="utf-8")
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "branch recorded")
    run_git(repo, "push", "-q", "origin", "main")
    asked = []
    fake = _fake_balance(choose=lambda s, a: asked.append(a) or _peer_win())
    monkeypatch.setattr(service, "_balance_mod", lambda: fake)
    out = service.redispatch("AgentFlow", "Phase_1_Directive.md", actor="agentflow-tick")
    assert out["status"] == "In progress" and launched
    assert asked == []


def test_a_raced_handoff_write_fails_through_optimistic_concurrency(ws_af, monkeypatch):
    """The peer that won the claim race between our remote check and our
    handoff write turns update_status's expected-status check into the
    refusal - the existing optimistic concurrency is the whole race
    protection; balancing adds none of its own."""
    repo, launched = ws_af
    path = add_directive(repo, "Approved", "devin")
    real_update = store.update_status

    def raced(p, repo_root, new_status, expected, actor, **kw):
        if new_status == "Blocked":
            raise store.StoreError("status changed since you read it")
        return real_update(p, repo_root, new_status, expected, actor, **kw)

    monkeypatch.setattr(store, "update_status", raced)
    monkeypatch.setattr(service, "_balance_mod",
                        lambda: _fake_balance(decision=_peer_win()))
    out = service.redispatch("AgentFlow", "Phase_1_Directive.md", actor="agentflow-tick")
    assert out["error"] == "status changed since you read it"
    assert store.read_state(path).status == "Approved"
    assert launched == []


def test_a_directive_handed_off_once_never_balances_back(ws_af, monkeypatch):
    """The ping-pong guard: a peer that won the work requeues it under the
    auto-retry edge and dispatches - if the balance pick ran again and this
    install won, the work would bounce back and strand in Blocked (the
    requeue edge is once-only). A log that already carries a 'handoff:'
    write pins the directive where it landed."""
    repo, launched = ws_af
    path = add_directive(repo, "Approved", "devin")
    store.append_log(path, repo,
                     "handoff: continue on laptop-b - it has 2 free slot(s) "
                     "to this install's 0", "agentflow-balance")
    asked = []
    fake = _fake_balance(choose=lambda s, a: asked.append(a) or _peer_win())
    monkeypatch.setattr(service, "_balance_mod", lambda: fake)
    out = service.redispatch("AgentFlow", "Phase_1_Directive.md", actor="agentflow-tick")
    assert out["status"] == "In progress" and launched
    assert asked == []


def test_missing_cli_leaves_directive_approved(ws, monkeypatch):
    repo, _ = ws
    def missing(agent):
        raise runner.RunnerError("devin CLI not found at X")
    monkeypatch.setattr(runner, "resolve_cli", missing)
    path = add_directive(repo, "Queued", "devin")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "devin CLI not found" in out["error"]
    assert store.read_state(path).status == "Approved"


def test_redispatch_retries_an_approved_directive(ws, monkeypatch):
    repo, launched = ws
    add_directive(repo, "Approved", "claude")
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress"
    assert len(launched) == 1


def test_a_successful_dispatch_commits_its_marker_and_notes_the_pid(ws):
    """The happy path (Dispatch_Atomic): the pending marker opens before the
    claim, rides the stages, and commit() retires it once the run is
    recorded - and the spawned pid lands as the post-launch second write."""
    repo, launched = ws
    path = add_directive(repo, "Approved", "claude")
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress" and len(launched) == 1
    assert not list(dispatch_txn._dir(None).glob("*.json"))        # committed away
    log = [str(e) for e in store.read_state(path).log]
    claim = next(e for e in log if "→ In progress" in e)
    assert "pid=" not in claim                      # the claim precedes the spawn
    assert any("pid=999" in e for e in log)         # the second write carries it


def test_a_dispatch_rolled_back_mid_setup_never_launches(ws, monkeypatch):
    """2026-10-26: a provision past STALE_AFTER_S let the sweep roll the row to
    Approved; the dispatch then recreated its marker and launched anyway. It
    must notice the rollback and stop before runner.launch."""
    repo, launched = ws
    path = add_directive(repo, "Approved", "claude")
    real_build = runner.build_command

    def build_then_sweep(*a, **kw):
        out = real_build(*a, **kw)
        # The provision stage's own window is PROVISION_TIMEOUT * 3 now - past
        # it, the hard ceiling is what makes this rollback certain.
        later = datetime.now() + timedelta(
            seconds=dispatch_txn.STALE_HARD_CEILING_S + 1)
        assert dispatch_txn.sweep(config.DISPATCH_LOG_DIR.parent, now=later)
        return out
    monkeypatch.setattr(runner, "build_command", build_then_sweep)
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "revoked" in out["error"] and out["status"] == "Approved"
    assert launched == []
    assert not list(dispatch_txn._dir(None).glob("*.json"))
    assert not any("launched pid=" in str(e) for e in store.read_state(path).log)


def test_a_launch_after_a_mid_launch_rollback_reasserts_in_progress(ws, monkeypatch):
    """The launch window itself is a race: the pre-launch check passes, then
    the sweep's rollback lands before the pid exists. The dispatch must
    re-assert In progress through the same claim CAS before the launched-pid
    line appends - a live run is never left under an Approved row."""
    repo, launched = ws
    path = add_directive(repo, "Approved", "claude")

    def launch_then_sweep(cmd, cwd, log, **kw):
        proc = FakeProc(999)
        later = datetime.now() + timedelta(
            seconds=2 * dispatch_txn.STALE_AFTER_S)   # "launch"-stage window
        assert dispatch_txn.sweep(config.DISPATCH_LOG_DIR.parent, now=later)
        return proc
    monkeypatch.setattr(runner, "launch", launch_then_sweep)
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "error" not in out and out["status"] == "In progress"
    state = store.read_state(path)
    assert state.status == "In progress"
    log = [str(e) for e in state.log]
    rolled = next(i for i, e in enumerate(log) if "dispatch rolled back" in e)
    assert any("→ In progress" in e and "re-claimed" in e for e in log[rolled:])
    assert any("launched pid=999" in e for e in log[rolled:])


def test_a_launch_whose_reclaim_loses_dies_with_its_worktree(ws, monkeypatch):
    """A rollback followed by a peer claim: the re-claim loses, and the just
    launched run must not live under a foreign row - it is terminated, the
    worktree cleaned, the marker dropped and the row left Blocked."""
    repo, launched = ws
    path = add_directive(repo, "Approved", "claude")
    procs = []

    class TerminatableProc(FakeProc):
        def terminate(self):
            self.terminated = True

    def launch_then_sweep(cmd, cwd, log, **kw):
        proc = TerminatableProc(999)
        procs.append(proc)
        later = datetime.now() + timedelta(
            seconds=2 * dispatch_txn.STALE_AFTER_S)
        assert dispatch_txn.sweep(config.DISPATCH_LOG_DIR.parent, now=later)
        return proc
    monkeypatch.setattr(runner, "launch", launch_then_sweep)
    real_claim = claim_retry.claim_with_retry
    calls = []

    def flaky(fn, catch_up, **kw):
        calls.append(fn)
        if len(calls) == 1:
            return real_claim(fn, catch_up, **kw)   # the real claim lands
        return None, "claim lost to a peer"          # the re-claim loses
    monkeypatch.setattr(claim_retry, "claim_with_retry", flaky)
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "re-claim" in out["error"]
    assert procs and procs[0].terminated
    state = store.read_state(path)
    assert state.status == "Blocked"
    assert not any("launched pid=" in str(e) for e in state.log)


def test_the_tick_may_start_approved_work_but_an_agent_may_not(ws):
    # Every tick since the port logged its Approved directives as errors: this was refused.
    repo, launched = ws
    add_directive(repo, "Approved", "claude")
    assert "Robert's call" in service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="devin")["error"]
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="agentflow-tick")
    assert out["status"] == "In progress" and len(launched) == 1


def _peer_clone(repo, name="peer"):
    """A second clone of the fixture's real bare origin — how the other install's
    commits land. (Planting refs/remotes/origin/main by hand no longer works: the
    claim check's `git fetch origin` rewinds it to what the bare actually has.)"""
    bare = run_git(repo, "remote", "get-url", "origin").strip()
    peer = repo.parent.parent / name
    run_git(repo.parent.parent, "clone", "-q", bare, str(peer))
    return peer


def _origin_ahead(repo, filename="newer.txt"):
    """Stand in for "origin/<base> moved on": the peer clone commits and pushes,
    so the fetch inside the claim check sees a genuinely moved remote."""
    peer = _peer_clone(repo)
    (peer / filename).write_text("the fleet moved on\n", encoding="utf-8")
    run_git(peer, "add", filename)
    run_git(peer, "commit", "-q", "-m", "upstream work")
    run_git(peer, "push", "-q", "origin", "HEAD:main")


def test_approve_cuts_a_new_worktree_from_origin_main(ws, tmp_path):
    """A checkout behind upstream used to dispatch agents onto stale code (2026-09-21:
    local main 13 commits back while the directive was already Done upstream). A new
    worktree is cut from origin/<base> when that ref exists, and the status note says
    the base differed."""
    repo, _ = ws
    path = add_directive(repo, "Queued", "claude")
    _origin_ahead(repo)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    tip = run_git(repo, "rev-parse", "refs/remotes/origin/main").strip()
    assert run_git(repo, "rev-parse", "directive/demorepo-phase-1-directive").strip() == tip
    assert "base origin/main (local main differs)" in path.read_text(encoding="utf-8")


def test_approve_survives_a_fresh_base_fetch_hiccup(ws, tmp_path):
    """fresh_base's own fetch is still best-effort (the claim check already
    verified the remote answers): when origin/<base> is simply at local main,
    the worktree is cut from the local base and the note says nothing."""
    repo, _ = ws
    path = add_directive(repo, "Queued", "claude")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    main_tip = run_git(repo, "rev-parse", "main").strip()
    assert run_git(repo, "rev-parse", "directive/demorepo-phase-1-directive").strip() == main_tip
    assert "differs" not in path.read_text(encoding="utf-8")


def test_a_repo_with_no_remote_cannot_claim(ws, tmp_path):
    """The claim check fails closed: no origin means freshness cannot be
    verified, so the dispatch refuses rather than risk a double-claim."""
    repo, launched = ws
    path = add_directive(repo, "Queued", "claude")
    run_git(repo, "remote", "remove", "origin")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "cannot verify the remote queue" in out["error"]
    assert "refusing to claim" in out["error"]
    assert store.read_state(path).status == "Approved"
    assert launched == []


def test_an_up_to_date_checkout_stays_on_the_local_base(ws, tmp_path):
    """An origin ref already at the local tip changes nothing: same base, no note."""
    repo, _ = ws
    path = add_directive(repo, "Queued", "claude")
    run_git(repo, "update-ref", "refs/remotes/origin/main", "main")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert "differs" not in path.read_text(encoding="utf-8")


def test_redispatch_keeps_the_existing_branch(ws, tmp_path):
    """A retry continues prior work; it must never rebase onto a fresher base. Even
    with origin/main ahead, the directive branch keeps exactly what the first run made."""
    repo, launched = ws
    path = add_directive(repo, "Queued", "claude")
    first = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert first["status"] == "In progress", first
    wt = tmp_path / "wt" / "DemoRepo--demorepo-phase-1-directive"
    (wt / "work.txt").write_text("half done\n", encoding="utf-8")
    run_git(wt, "add", "work.txt")
    run_git(wt, "commit", "-q", "-m", "wip")
    branch_tip = run_git(repo, "rev-parse", "directive/demorepo-phase-1-directive").strip()
    _origin_ahead(repo)
    path.write_text("# Phase 1\n\n" + qb.render(qb.QueueState(
        "Approved", "claude", "directive/demorepo-phase-1-directive")) + "\n", encoding="utf-8")

    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "In progress", out
    assert run_git(repo, "rev-parse", "directive/demorepo-phase-1-directive").strip() == branch_tip
    assert (wt / "work.txt").exists()
    assert len(launched) == 2


def test_dispatch_reuses_a_base_branch_that_is_the_work_branch(ws, tmp_path):
    """The pre-built-on-its-own-branch shape (Memory_Package on Tower, 2026-09-25):
    the Base branch row names the very branch the dispatcher derives, because the
    base was built there. The first dispatch must attach to it - not refuse
    'branch already exists' on every tick - and record the pre-built tip as Base
    commit, the ruler mark_done measures the run's own commits against."""
    repo, launched = ws
    branch = "directive/demorepo-phase-1-directive"
    path = add_directive(repo, "Queued", "claude")
    run_git(repo, "checkout", "-q", "-b", branch)
    (repo / "part_a.txt").write_text("pre-built import\n", encoding="utf-8")
    run_git(repo, "add", "part_a.txt")
    run_git(repo, "commit", "-q", "-m", "pre-built base")
    run_git(repo, "checkout", "-q", "main")
    tip = run_git(repo, "rev-parse", branch).strip()
    run_git(repo, "push", "-q", "origin", branch)

    out = service.approve("DemoRepo", "Phase_1_Directive.md",
                          actor="robert-claude", base_branch=branch)

    assert out["status"] == "In progress", out
    assert out["branch"] == branch
    wt = tmp_path / "wt" / "DemoRepo--demorepo-phase-1-directive"
    assert (wt / "part_a.txt").exists()          # attached to the pre-built branch
    state = store.read_state(path)
    assert state.branch == branch
    assert state.base_commit == tip
    assert len(launched) == 1


# --- Base commit: the write paths that never recorded one ---------------------
#
# The ruler mark_done and already_on_main measure a landing against
# (Free_Model_Quota_Gate had a Head commit and no Base commit, so the verdict
# could only ever answer "none"). The write paths that reach In progress or
# Review without a fresh worktree derive it now - and only ever into an empty
# Base commit row.


def _pushed_work_branch(repo, branch="directive/demo"):
    """A work branch cut from main with one real commit, pushed to origin.
    Returns (base, tip)."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", branch)
    (repo / "work.txt").write_text("real work\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "real work")
    tip = run_git(repo, "rev-parse", branch).strip()
    run_git(repo, "push", "-q", "-u", "origin", branch)
    run_git(repo, "checkout", "-q", "main")
    return base, tip


def test_a_review_write_records_a_derived_base_commit(ws):
    """In progress -> Review by hand - no dispatch ever recorded the ruler.
    The Review edge derives it from the remote tip it just verified, against
    the merge target."""
    repo, _ = ws
    base, _ = _pushed_work_branch(repo)
    path = add_directive(repo, "In progress", "devin", branch="directive/demo")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Review",
                             "In progress", actor="devin")
    assert out["status"] == "Review", out
    state = store.read_state(path)
    assert state.base_commit == base
    assert "base commit derived:" in state.log[-1]


def test_a_review_write_never_overwrites_a_recorded_base_commit(ws):
    """The one invariant: a recorded Base commit is carried forward even when
    it differs from what the derivation would produce."""
    repo, _ = ws
    older = run_git(repo, "rev-parse", "main").strip()
    (repo / "step.txt").write_text("step\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "main advances")
    base, _ = _pushed_work_branch(repo)
    assert base != older
    path = add_directive(repo, "In progress", "devin",
                         branch="directive/demo", base_commit=older)
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Review",
                             "In progress", actor="devin")
    assert out["status"] == "Review", out
    state = store.read_state(path)
    assert state.base_commit == older
    assert "base commit derived" not in state.log[-1]


def test_a_self_claiming_assignees_claim_records_a_derived_base_commit(ws):
    """claude-cloud's own road into In progress: the row is Approved with the
    branch already pushed and no dispatch ever ran - the claim write is the
    last place the ruler can still be derived."""
    repo, _ = ws
    base, _ = _pushed_work_branch(repo)
    path = add_directive(repo, "Approved", "claude-cloud", branch="directive/demo")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "In progress",
                             "Approved", actor="claude-cloud")
    assert out["status"] == "In progress", out
    state = store.read_state(path)
    assert state.base_commit == base
    assert "base commit derived:" in state.log[-1]


def test_a_retry_dispatch_derives_a_missing_base_commit(ws):
    """A retry on an existing branch whose first dispatch predates the Base
    commit row relaunches with the fork point derived, not an empty ruler."""
    repo, launched = ws
    base, _ = _pushed_work_branch(repo)
    path = add_directive(repo, "Approved", "claude", branch="directive/demo")
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert store.read_state(path).base_commit == base
    assert len(launched) == 1


def test_a_retry_dispatch_never_overwrites_the_recorded_base_commit(ws):
    """A retry keeps the first dispatch's ruler exactly as recorded - it never
    rebases and never re-derives."""
    repo, launched = ws
    older = run_git(repo, "rev-parse", "main").strip()
    (repo / "step.txt").write_text("step\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "main advances")
    base, _ = _pushed_work_branch(repo)
    assert base != older
    path = add_directive(repo, "Approved", "claude",
                         branch="directive/demo", base_commit=older)
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert store.read_state(path).base_commit == older
    assert len(launched) == 1


# --- never write a queue block from a stale checkout --------------------------
#
# The 2026-09-23 Copier_Golden_Paths incident: the Tower's approval wrote from a
# checkout whose directive file was 4 commits behind origin, so the queue block
# it stamped over was already stale. set_status and approve now fetch every
# configured remote (best-effort) and refuse when a remote's copy of the
# directive file differs AND the local base is behind it.


def _peer_edits_directive(repo, name="Phase_1_Directive.md", marker="the peer's newer text",
                          into="main"):
    """A sibling install's newer copy of the directive file on origin: same
    queue block, different body - and local main is left a commit behind.
    `into` aims the push at another remote ref for the ruler tests."""
    peer = _peer_clone(repo, name="peer-stale")
    path = peer / "docs" / "directives" / name
    path.write_text(path.read_text(encoding="utf-8") + f"\n{marker}\n", encoding="utf-8")
    run_git(peer, "add", "-A")
    run_git(peer, "commit", "-q", "-m", "peer edit")
    run_git(peer, "push", "-q", "origin", f"HEAD:{into}")


def test_set_status_refuses_a_stale_directive_file(ws):
    """The remote holds a newer copy of the file AND local main is behind:
    writing this checkout's queue block would overwrite the peer's."""
    repo, _ = ws
    path = add_directive(repo, "Queued", "claude")
    _peer_edits_directive(repo)
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Blocked", "Queued",
                             actor="agentflow-tick", note="dead run")
    assert "error" in out
    assert "origin/main" in out["error"] and "1 commit(s) behind" in out["error"]
    assert store.read_state(path).status == "Queued"


def test_approve_refuses_a_stale_directive_file(ws):
    repo, launched = ws
    path = add_directive(repo, "Queued", "claude")
    _peer_edits_directive(repo)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "error" in out and "origin/main" in out["error"]
    assert store.read_state(path).status == "Queued"
    assert launched == []


def test_set_status_refuses_when_a_peer_moved_the_queue_block(ws):
    """The incident exactly: the peer's copy carries a newer queue block (its
    In progress claim), and this checkout's write would silently overwrite it."""
    repo, _ = ws
    path = add_directive(repo, "Approved", "devin")
    _peer_claims(repo)
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Blocked", "Approved",
                             actor="agentflow-tick", note="dead run")
    assert "error" in out and "origin/main" in out["error"]
    assert store.read_state(path).status == "Approved"


def test_set_status_succeeds_when_the_remote_cannot_be_fetched(ws):
    """Best-effort means best-effort: an unreachable remote skips the check,
    never blocks the write - same posture as fresh_base's own fetch."""
    repo, _ = ws
    add_directive(repo, "Queued", "claude")
    run_git(repo, "remote", "set-url", "origin", str(repo.parent / "gone.git"))
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Approved", "Queued",
                             actor="robert-claude")
    assert out["status"] == "Approved", out


def test_approve_writes_the_approval_when_the_remote_cannot_be_fetched(ws):
    """The stale-file check passing quietly on a dead remote does not weaken
    the claim check: it still fails closed, so nothing dispatches - but the
    Queued -> Approved write itself lands."""
    repo, launched = ws
    path = add_directive(repo, "Queued", "claude")
    run_git(repo, "remote", "set-url", "origin", str(repo.parent / "gone.git"))
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "cannot verify the remote queue" in out["error"]
    assert store.read_state(path).status == "Approved"
    assert launched == []


def test_dispatch_pushes_pending_local_commits_before_verifying_the_remote(ws):
    """2026-09-25: a commit this install had not yet pushed made
    _remote_queue_state read an older copy of the file and refuse a claim
    that had, in fact, already landed. _dispatch must publish HEAD to every
    remote before it asks the remote to vouch for this install's own claim."""
    repo, launched = ws
    path = add_directive(repo, "Approved", "devin")   # committed AND pushed once
    path.write_text(path.read_text(encoding="utf-8") + "\n<!-- local-only commit -->\n",
                    encoding="utf-8")
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "local-only, not yet on origin")
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="agentflow-tick")
    assert "error" not in out, out
    assert out["status"] == "In progress"
    assert launched


def test_a_differing_file_on_an_even_base_does_not_refuse(ws):
    """Both halves of the condition are required: a local edit whose base is
    NOT behind the remote is a normal uncommitted change, not a stale
    checkout - the write proceeds."""
    repo, _ = ws
    path = add_directive(repo, "Queued", "claude")
    path.write_text(path.read_text(encoding="utf-8") + "\nlocal note\n", encoding="utf-8")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Approved", "Queued",
                             actor="robert-claude")
    assert out["status"] == "Approved", out


def test_a_mirror_commit_on_a_different_file_does_not_refuse(ws):
    """2026-09-25: a remote that is ahead only on a DIFFERENT directive must
    never freeze a write to this one - only the remote's own history of THIS
    file counts."""
    repo, _ = ws
    path = add_directive(repo, "Queued", "claude")
    peer = _peer_clone(repo, name="peer-other-file")
    other = peer / "docs" / "directives" / "Other_Directive.md"
    other.write_text("# Other\n\n" + qb.render(qb.QueueState("Queued", "claude")) + "\n",
                     encoding="utf-8")
    run_git(peer, "add", "-A")
    run_git(peer, "commit", "-q", "-m", "unrelated mirror-only commit")
    run_git(peer, "push", "-q", "origin", "HEAD:main")
    # This checkout's own copy differs only because it is ahead on THIS file
    # (a normal not-yet-pushed local edit) - otherwise the identical-content
    # short-circuit never even reaches the behind-count check.
    path.write_text(path.read_text(encoding="utf-8") + "\nlocal note\n", encoding="utf-8")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Approved", "Queued",
                             actor="robert-claude")
    assert out["status"] == "Approved", out


def _add_mirror_remote_with_divergent_edit(repo, name="forkcopy"):
    """A mirror remote whose history of the directive file holds a commit local
    main lacks (divergent hash, different content) - the forkcopy shape."""
    bare = repo.parent.parent / f"{name}.git"
    run_git(repo.parent.parent, "clone", "-q", "--bare",
            run_git(repo, "remote", "get-url", "origin").strip(), str(bare))
    run_git(repo, "remote", "add", name, str(bare))
    peer = repo.parent.parent / f"peer-{name}"
    run_git(repo.parent.parent, "clone", "-q", str(bare), str(peer))
    path = peer / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text(path.read_text(encoding="utf-8") + "\nmirror bookkeeping\n",
                    encoding="utf-8")
    run_git(peer, "add", "-A")
    run_git(peer, "commit", "-q", "-m", "mirror bookkeeping")
    run_git(peer, "push", "-q", "origin", "HEAD:main")


def test_a_divergent_non_canonical_remote_does_not_refuse(ws):
    """forkcopy is a mirror: its newer-looking copy of the file must never
    refuse a queue write; only the canonical remote counts."""
    repo, _ = ws
    add_directive(repo, "Queued", "claude")
    _add_mirror_remote_with_divergent_edit(repo)
    assert service._stale_directive_error(
        service._find("DemoRepo", "Phase_1_Directive.md")) is None
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Approved", "Queued",
                             actor="robert-claude")
    assert out["status"] == "Approved", out


def test_the_canonical_remote_still_refuses_beside_a_mirror(ws):
    repo, _ = ws
    add_directive(repo, "Queued", "claude")
    _add_mirror_remote_with_divergent_edit(repo)
    _peer_edits_directive(repo)
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Approved", "Queued",
                             actor="robert-claude")
    assert "error" in out and "origin/main" in out["error"]
    assert "forkcopy" not in out["error"]


def test_stale_check_ignores_the_declared_base_branch_row(ws):
    """PR #797 moved the staleness ruler to store.queue_branch() - the live
    checkout's own branch - and the declared `Base branch` row is no longer
    consulted at all. A peer's newer copy of the file on origin/feature/stack
    (the very ref the row declares, and the ref the pre-#797 ruler measured)
    does not refuse a write from this main checkout."""
    repo, _ = ws
    add_directive(repo, "Queued", "claude", base_branch="feature/stack")
    run_git(repo, "branch", "feature/stack")
    _peer_edits_directive(repo, into="feature/stack")
    # The divergence really is aimed at the declared base: under the pre-#797
    # ruler (read_state().base_branch or default_branch) this behind-count is
    # exactly what refused the write.
    run_git(repo, "fetch", "-q", "origin")
    assert run_git(repo, "rev-list", "--count",
                   "feature/stack..origin/feature/stack", "--",
                   "docs/directives/Phase_1_Directive.md").strip() == "1"
    assert service._stale_directive_error(
        service._find("DemoRepo", "Phase_1_Directive.md")) is None
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Approved", "Queued",
                             actor="robert-claude")
    assert out["status"] == "Approved", out


def test_stale_check_still_refuses_a_newer_copy_on_the_queue_home(ws):
    """The regression pin for the post-#797 ruler: a row with no declared base
    on a main checkout still measures origin/main, and the peer's newer copy
    there refuses with the same text it always did."""
    repo, _ = ws
    path = add_directive(repo, "Queued", "claude")
    _peer_edits_directive(repo)
    expected = ("origin/main holds a newer Phase_1_Directive.md and local main is "
                "1 commit(s) behind it on this file - fetch and re-read before "
                "writing; a queue write from a stale checkout overwrites the newer one")
    assert service._stale_directive_error(
        service._find("DemoRepo", "Phase_1_Directive.md")) == expected
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Approved", "Queued",
                             actor="robert-claude")
    assert out["error"] == expected
    assert store.read_state(path).status == "Queued"


def test_stale_check_on_a_work_branch_checkout_is_blind_to_origin_main(ws):
    """The same ruler-follows-HEAD exposure on the stale side: on a `wip`
    checkout the comparison ref is origin/wip, so a peer's newer copy on
    origin/main - which refuses this exact write on a main checkout - no
    longer refuses at all. Pinned, not fixed."""
    repo, _ = ws
    add_directive(repo, "Queued", "claude")
    _peer_edits_directive(repo)
    run_git(repo, "checkout", "-q", "-b", "wip")
    assert service._stale_directive_error(
        service._find("DemoRepo", "Phase_1_Directive.md")) is None
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Approved", "Queued",
                             actor="robert-claude")
    assert out["status"] == "Approved", out


def test_redispatch_reports_the_reused_branchs_catch_up(ws, tmp_path):
    """A remote twin strictly ahead of the reused branch is fast-forwarded, and
    the dispatch note - where a dead run gets diagnosed - says so."""
    repo, launched = ws
    branch = "directive/demo-x"
    path = _directive_on_branch(repo, "Approved", branch=branch)
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "approved with branch")
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "push", "-q", "origin", branch)
    peer = _peer_clone(repo, name="peer-branch")
    run_git(peer, "checkout", "-q", branch)
    (peer / "peer-work.txt").write_text("the sibling install moved on\n", encoding="utf-8")
    run_git(peer, "add", "peer-work.txt")
    run_git(peer, "commit", "-q", "-m", "peer work")
    run_git(peer, "push", "-q", "origin", f"HEAD:{branch}")

    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "In progress", out
    remote_tip = run_git(repo, "rev-parse", f"origin/{branch}").strip()
    # The remote twin's tip is an ancestor of the branch: the fast-forward
    # landed, then the resync merged the base the branch sat behind (this
    # directive's own queue commit on main) on top as a merge commit.
    assert run_git(repo, "merge-base", "--is-ancestor", remote_tip, branch) == ""
    text = path.read_text(encoding="utf-8")
    assert "fast-forwarded 1 commit(s) to origin/directive/demo-x" in text
    assert "resynced: merged" in text
    assert len(launched) == 1


# --- the stale-branch gate (2026-09-25, Self_Propel_Defaults) ------------------
# A reused branch whose base has run far ahead used to be handed to the agent
# as-is; it conflicts on three files and the run drowns in merge bookkeeping.
# _dispatch now asks stale.behind_and_conflicts before reusing a branch: ok=False
# Blocks the directive with the gate's own reason and never makes a worktree.


def test_redispatch_onto_a_stale_branch_blocks_without_a_worktree(ws, tmp_path, monkeypatch):
    """The refusal path: the gate's verdict lands on the directive verbatim as a
    Block, no worktree is created and nothing launches."""
    repo, launched = ws
    branch = "directive/demo-x"
    path = _directive_on_branch(repo, "Approved", branch=branch)
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "approved with branch")
    run_git(repo, "push", "-q", "origin", "main")

    reason = "stale branch: code conflicts with main: a.py, b.py"
    monkeypatch.setattr(
        stale_mod, "behind_and_conflicts",
        lambda *a, **k: stale_mod.StaleVerdict(ok=False, behind=423, conflicts=["a.py", "b.py"], reason=reason))
    def create_worktree_would_run(*a, **k):
        raise AssertionError("create_worktree must not run for a stale reuse")
    monkeypatch.setattr(service.worktree, "create_worktree", create_worktree_would_run)

    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "Blocked"
    assert out["error"] == reason
    assert store.read_state(path).status == "Blocked"
    assert reason in path.read_text(encoding="utf-8")
    assert launched == []


def test_stale_check_block_pushes_at_once_not_left_on_local_main(ws, tmp_path, monkeypatch):
    """2026-09-27, Tower: the stale-check's own Blocked write sat on local main
    only ("Blocked" is not in store.PUSH_AT_ONCE, so on an install with a
    configured state_dir it waits for the next flow-beat flush) - and the next
    redispatch attempt on THIS install then reads that write back and refuses
    with "only an Approved directive can be dispatched", "from my own
    checkout's stale file, not the remotes". A decision this consequential -
    it just refused to launch a dispatch - cannot sit unpublished; it must
    reach origin at once, the same as a claim or a Done write."""
    repo, launched = ws
    monkeypatch.setattr(config, "commit_status_enabled", lambda env=None: True)
    sd = tmp_path / "state"
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f'[install]\nstate_dir = "{sd.as_posix()}"\n'
                  "[queue]\ncommit_status = true\n", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))

    branch = "directive/demo-x"
    _directive_on_branch(repo, "Approved", branch=branch)
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "approved with branch")
    run_git(repo, "push", "-q", "origin", "main")

    reason = "stale branch: code conflicts with main: a.py, b.py"
    monkeypatch.setattr(
        stale_mod, "behind_and_conflicts",
        lambda *a, **k: stale_mod.StaleVerdict(ok=False, behind=423, conflicts=["a.py", "b.py"], reason=reason))

    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "Blocked"
    run_git(repo, "fetch", "-q", "origin")
    assert run_git(repo, "rev-parse", "origin/main").strip() == \
        run_git(repo, "rev-parse", "main").strip(), \
        "the Blocked write must reach origin at once, not wait for a flow-beat flush"
    assert store.pending_repos() == []


def test_redispatch_refuses_from_a_stale_local_directive_file(ws, monkeypatch):
    """redispatch() used to decide "only an Approved directive can be
    dispatched" from a bare store.read_state(info.path) - a local disk read
    with no check on whether a remote's copy of the SAME file disagrees. A
    peer approved this directive and pushed; this checkout never fetched, so
    its own copy still reads Queued - and must refuse with the stale-file
    guard (fetch and re-read), never the generic "only an Approved directive
    can be dispatched" that would misdescribe a dispatchable row as not
    dispatchable (the 2026-09-27 Tower shape). A genuine peer CLAIM (this
    checkout's own copy still Approved, only the remote moved past it) is a
    different case entirely and stays on _dispatch's own remote vote - see
    test_a_peers_committed_claim_blocks_the_local_dispatch."""
    repo, launched = ws
    add_directive(repo, "Queued", "devin")

    # A peer approves the SAME file and pushes - a real second clone, so this
    # is a real disagreement, not a mock.
    peer = repo.parent / "peer-clone"
    run_git(repo.parent, "clone", "-q", str(repo.parent.parent / "origin.git"), str(peer))
    (peer / "docs" / "directives" / "Phase_1_Directive.md").write_text(
        "# Phase 1\n\n" + qb.render(qb.QueueState("Approved", "devin")) + "\n",
        encoding="utf-8")
    run_git(peer, "add", ".")
    run_git(peer, "commit", "-q", "-m", "peer approved")
    run_git(peer, "push", "-q", "origin", "main")

    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert "error" in out
    assert "behind" in out["error"] and "Phase_1_Directive.md" in out["error"]
    assert launched == []                 # never reached the dispatch decision at all


def test_redispatch_onto_a_fresh_enough_branch_proceeds_as_today(ws, monkeypatch):
    """ok=True is invisible: the gate ran, the branch was fine, and the dispatch
    is exactly what it was before the gate existed."""
    repo, launched = ws
    branch = "directive/demo-x"
    _directive_on_branch(repo, "Approved", branch=branch)
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "approved with branch")
    run_git(repo, "push", "-q", "origin", "main")

    calls = []
    real = stale_mod.behind_and_conflicts
    monkeypatch.setattr(
        stale_mod, "behind_and_conflicts",
        lambda *a, **k: calls.append(a) or real(*a, **k))

    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "In progress", out
    assert calls and calls[0][1] == branch     # the gate ran on the reused branch
    assert len(launched) == 1


def test_redispatch_onto_a_behind_branch_merges_instead_of_blocking(ws, monkeypatch):
    """The 2026-09-30 fix: distance alone no longer Blocks. A reused branch past
    max_behind gets the base merged in by the resync and the run dispatches -
    approved branches rotted faster than dispatch slots opened."""
    repo, launched = ws
    monkeypatch.setattr(config, "max_behind", lambda env=None: 1)
    branch = "directive/demo-x"
    path = _directive_on_branch(repo, "Approved", branch=branch)
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "approved with branch")
    run_git(repo, "push", "-q", "origin", "main")
    for name in ("m1.txt", "m2.txt"):
        (repo / name).write_text(name + "\n", encoding="utf-8")
        run_git(repo, "add", name)
        run_git(repo, "commit", "-q", "-m", "main moved on")

    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "In progress", out
    assert len(launched) == 1
    assert "resynced: merged main into directive/demo-x (3 commit(s), clean)" \
        in path.read_text(encoding="utf-8")
    assert run_git(repo, "merge-base", "--is-ancestor", "main", branch) == ""


def test_redispatch_auto_resolves_a_queue_only_conflict(ws, monkeypatch):
    """The branch's copy of the directive file has an older queue block; main
    rewrote it too. That conflict is bookkeeping churn: the resync takes the
    base's copy of the file and the run still dispatches."""
    repo, launched = ws
    branch = "directive/demo-x"
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState("Draft", "devin")) + "\n",
                    encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "draft directive")
    # The branch's own status write: queue block only.
    run_git(repo, "checkout", "-q", "-b", branch)
    path.write_text("# P\n\n" + qb.render(qb.QueueState(
        "Approved", "devin", branch,
        log=("t · dispatcher · Draft → Approved",))) + "\n", encoding="utf-8")
    run_git(repo, "commit", "-q", "-am", "branch-side status write")
    run_git(repo, "checkout", "-q", "main")
    # Main's copy of the same block moved differently.
    path.write_text("# P\n\n" + qb.render(qb.QueueState(
        "Approved", "devin", branch,
        log=("t · robert-claude · Draft → Approved",))) + "\n", encoding="utf-8")
    run_git(repo, "commit", "-q", "-am", "approved on main")
    run_git(repo, "push", "-q", "origin", "main")

    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "In progress", out
    assert len(launched) == 1
    assert ("queue-file conflicts auto-resolved: "
            "docs/directives/Phase_1_Directive.md") in path.read_text(encoding="utf-8")


def test_redispatch_blocks_when_the_resync_merge_conflicts_on_code(ws, monkeypatch):
    """The merge-time backstop: the verdict was ok (computed before the tip
    moved, or a conflict merge-tree could not predict) but the real merge hits
    code - the resync aborts and _dispatch lands the same pushed Blocked write
    the gate itself makes."""
    repo, launched = ws
    branch = "directive/demo-x"
    (repo / "shared.txt").write_text("base\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "seed shared")
    run_git(repo, "checkout", "-q", "-b", branch)
    (repo / "shared.txt").write_text("branch side\n", encoding="utf-8")
    run_git(repo, "commit", "-q", "-am", "branch edit")
    run_git(repo, "checkout", "-q", "main")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState("Approved", "devin", branch)) + "\n",
                    encoding="utf-8")
    (repo / "shared.txt").write_text("main side\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "approved; conflicting main edit")
    run_git(repo, "push", "-q", "origin", "main")
    monkeypatch.setattr(
        stale_mod, "behind_and_conflicts",
        lambda *a, **k: stale_mod.StaleVerdict(ok=True, behind=1, base_ref="main", tip=""))

    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "Blocked", out
    assert out["error"] == "stale branch: code conflicts with main: shared.txt"
    assert store.read_state(path).status == "Blocked"
    assert launched == []


def test_a_fresh_dispatch_never_runs_the_stale_gate(ws, monkeypatch):
    """No recorded branch, no gate: a brand-new dispatch has nothing to be stale
    against and the check must not even fire."""
    repo, launched = ws
    add_directive(repo, "Approved", "claude")
    def behind_and_conflicts_would_run(*a, **k):
        raise AssertionError("stale check must not run on a fresh dispatch")
    monkeypatch.setattr(stale_mod, "behind_and_conflicts", behind_and_conflicts_would_run)

    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "In progress", out
    assert len(launched) == 1


# --- Review means pushed work ------------------------------------------------
#
# 2026-09-22, three times in one day: a dispatched run wrote In progress ->
# Review and ended with its commits never pushed; two lost the work when the
# worktree was cleaned. set_status -> Review now verifies the branch on the
# remote first — the same seam the claim check uses (git fetch + the remote-
# tracking ref), exercised here against the fixture's real file:// origin.


def _in_progress_on_branch(repo, name="Phase_1_Directive.md", branch="directive/demo"):
    """A directive In progress on a branch holding one local work commit — the
    shape a dispatched run leaves when it finishes."""
    run_git(repo, "checkout", "-q", "-b", branch)
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "w")
    run_git(repo, "checkout", "-q", "main")
    path = repo / "docs" / "directives" / name
    path.write_text("# P\n\n" + qb.render(qb.QueueState("In progress", "claude", branch)) + "\n",
                    encoding="utf-8")
    return path


def test_review_writes_for_genuinely_pushed_work(ws):
    """The happy path is unchanged: the remote carries the branch, Review lands."""
    repo, _ = ws
    path = _in_progress_on_branch(repo)
    run_git(repo, "push", "-q", "origin", "directive/demo")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Review", "In progress",
                             actor="devin")
    assert out["status"] == "Review", out
    assert out["branch"] == "directive/demo"


def test_review_refuses_a_branch_the_remote_never_saw(ws):
    """Commits real locally but never pushed: refuse and stay In progress —
    the exact hole Resource_Aware_Gate and Sandbox_Declaration died in."""
    repo, _ = ws
    path = _in_progress_on_branch(repo)
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Review", "In progress",
                             actor="devin")
    assert out["error"] == ("Review refused: branch directive/demo has no commits "
                            "on the remote — push it first")
    assert store.read_state(path).status == "In progress"


def test_review_refuses_when_the_remote_cannot_be_reached(ws):
    """A Review claim that cannot be verified does not get written — the same
    fail-closed posture as 'cannot verify the remote queue; refusing to claim'."""
    repo, _ = ws
    path = _in_progress_on_branch(repo)
    run_git(repo, "remote", "remove", "origin")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Review", "In progress",
                             actor="devin")
    assert "cannot verify branch directive/demo" in out["error"]
    assert "refusing Review" in out["error"]
    assert store.read_state(path).status == "In progress"


def test_review_works_when_the_branch_is_its_own_recorded_base(ws):
    """A requeue onto the same branch (the Resume_Aware_Liveness shape: 'next
    run builds on that branch') records Base branch = Branch, so measuring the
    branch against it is zero by construction. The dispatch's Base commit is
    the real mark."""
    repo, _ = ws
    branch = "directive/demo"
    base_sha = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", branch)
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "w")
    run_git(repo, "checkout", "-q", "main")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState(
        "In progress", "devin", branch, base_branch=branch,
        base_commit=base_sha)) + "\n", encoding="utf-8")
    run_git(repo, "push", "-q", "origin", branch)
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Review", "In progress",
                             actor="devin")
    assert out["status"] == "Review", out


def test_review_without_a_branch_is_refused_before_any_git_check(ws):
    """Review requires a branch per the tool docs; no remote call happens at
    all when the block names none."""
    repo, _ = ws
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState("In progress", "claude")) + "\n",
                    encoding="utf-8")
    run_git(repo, "remote", "remove", "origin")       # would fail the fetch if reached
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Review", "In progress",
                             actor="devin")
    assert "Review needs a Branch" in out["error"]
    assert store.read_state(path).status == "In progress"


def test_mark_done_requires_human_and_merge(ws):
    repo, _ = ws
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "w")
    run_git(repo, "checkout", "-q", "main")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState("Review", "claude", "directive/demo")) + "\n", encoding="utf-8")
    assert "Robert's call" in service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="devin")["error"]
    assert "not merged" in service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")["error"]
    # --no-ff on purpose: a plain fast-forward puts the tip on main's first-parent
    # chain, which the no-work rule reads as "the branch never committed".
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge demo", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")   # the remote-tracking ref is the measure
    assert service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")["status"] == "Done"


def _merged_then_deleted_branch(repo, branch="directive/demo"):
    """Merged work whose branch was deleted after the PR — the shape the 2026-09-22
    sweep found stuck in Review/Blocked: nothing to be an ancestor. Returns the
    branch tip sha - the proof a recorded `Head commit` preserves once the ref
    is gone; a merge commit's message naming the branch is text, not evidence
    (the --grep fallback is gone, 2026-10-03)."""
    run_git(repo, "checkout", "-q", "-b", branch)
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "w")
    head = run_git(repo, "rev-parse", branch).strip()
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", f"Merge branch '{branch}'", branch)
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "branch", "-q", "-D", branch)
    return head


def test_mark_done_on_a_blocked_directive_with_merged_work(ws):
    """Roadmap_Drafting merged (PR #29) while its row said Blocked, and the queue
    had no path out. Blocked -> Done is Robert's, under the same merged check."""
    repo, _ = ws
    head = _merged_then_deleted_branch(repo)
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState(
        "Blocked", "claude", "directive/demo", head_commit=head)) + "\n",
                    encoding="utf-8")
    assert "Robert's call" in service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="devin")["error"]
    assert service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")["status"] == "Done"


def test_mark_done_on_a_blocked_directive_with_unmerged_work_is_refused(ws):
    repo, _ = ws
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "w")
    run_git(repo, "checkout", "-q", "main")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState("Blocked", "claude", "directive/demo")) + "\n",
                    encoding="utf-8")
    assert "not merged" in service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")["error"]
    assert store.read_state(path).status == "Blocked"


def test_mark_done_accepts_an_install_scoped_robert_claude(ws):
    """robert-claude-tower-b — the mailbox identity's full-install form — is
    not in HUMAN_ACTORS but is the same person; the merged-branch check stays
    the real gate, exactly as for the bare name."""
    repo, _ = ws
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "w")
    run_git(repo, "checkout", "-q", "main")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState("Review", "claude", "directive/demo")) + "\n", encoding="utf-8")
    assert "not merged" in service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude-tower-b")["error"]
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge demo", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")   # the remote-tracking ref is the measure
    assert service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude-tower-b")["status"] == "Done"


def test_mark_done_on_a_blocked_directive_with_merged_work_by_an_install_scoped_actor(ws):
    repo, _ = ws
    head = _merged_then_deleted_branch(repo)
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState(
        "Blocked", "claude", "directive/demo", head_commit=head)) + "\n",
                    encoding="utf-8")
    assert service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude-tower-b")["status"] == "Done"


def test_mark_done_on_a_blocked_directive_with_unmerged_work_is_refused_for_an_install_scoped_actor(ws):
    repo, _ = ws
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "w")
    run_git(repo, "checkout", "-q", "main")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState("Blocked", "claude", "directive/demo")) + "\n",
                    encoding="utf-8")
    assert "not merged" in service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude-tower-b")["error"]
    assert store.read_state(path).status == "Blocked"


def test_mark_done_rejects_a_robert_claude_lookalike_without_the_hyphen(ws):
    """The prefix is "robert-claude-" with the hyphen: a name that merely starts
    with "robert-claude" is not an install-scoped identity."""
    repo, _ = ws
    head = _merged_then_deleted_branch(repo)
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/demo", head_commit=head)) + "\n",
                    encoding="utf-8")
    assert "Robert's call" in service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude2")["error"]


def test_mark_done_on_a_deleted_but_merged_branch(ws):
    repo, _ = ws
    head = _merged_then_deleted_branch(repo)
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/demo", head_commit=head)) + "\n",
                    encoding="utf-8")
    assert service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")["status"] == "Done"


def _merge_and_delete_with_unnamed_message(repo, branch="directive/demo"):
    """Merged work whose branch was deleted after a PR whose merge commit
    message never mentions the branch (a custom PR title, exactly what
    GitHub's merge button leaves when the title was rewritten) - the shape
    that defeats is_merged's branch-name grep. Returns the branch's own tip
    sha, the one proof a recorded Head commit preserves once the ref is gone
    (2026-09-25: ExampleMCP ExampleCleanup Phases 1-4, merged into dev via PR #1,
    branches deleted on GitHub afterwards)."""
    run_git(repo, "checkout", "-q", "-b", branch)
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "w")
    tip = run_git(repo, "rev-parse", branch).strip()
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "Merge pull request #1", branch)
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "branch", "-q", "-D", branch)
    return tip


def test_mark_done_falls_back_to_the_recorded_head_commit_when_the_branch_is_gone(ws):
    """The is_merged branch-name fallback finds nothing (the merge commit never
    names the branch) - only the Head commit row store.py recorded at -> Review
    proves the work merged."""
    repo, _ = ws
    tip = _merge_and_delete_with_unnamed_message(repo)
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/demo", head_commit=tip)) + "\n", encoding="utf-8")
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "Done", out


def test_mark_done_refuses_a_deleted_branch_whose_recorded_commit_never_merged(ws):
    """The recorded Head commit is real but the branch itself was deleted
    without ever merging - the ancestor check must fail, not pass by default."""
    repo, _ = ws
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "w")
    tip = run_git(repo, "rev-parse", "directive/demo").strip()
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "branch", "-q", "-D", "directive/demo")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/demo", head_commit=tip)) + "\n", encoding="utf-8")
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "not an ancestor" in out["error"], out
    assert store.read_state(path).status == "Review"


def test_mark_done_refuses_on_an_unverifiable_merge_state(ws, monkeypatch):
    """A swapped is_commit_merged site now reads the verdict: `unknown` is
    never today's False - the write refuses naming the reason instead of the
    unmerged-work text."""
    from directive_queue_mcp import merge_evidence
    repo, _ = ws
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "w")
    tip = run_git(repo, "rev-parse", "directive/demo").strip()
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "branch", "-q", "-D", "directive/demo")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/demo", head_commit=tip)) + "\n", encoding="utf-8")
    monkeypatch.setattr(merge_evidence, "evidence", lambda *a, **k:
                        merge_evidence.MergeVerdict(
                            "unknown", reason="no remote could be measured"))
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["error"] == "cannot verify merge state: no remote could be measured", out
    assert store.read_state(path).status == "Review"


def test_mark_done_with_a_deleted_branch_and_no_recorded_commit_names_both_fixes(ws):
    """No branch ref, no merge commit naming it, and no Head commit recorded
    (an old directive, or one that skipped this fix) - refused, naming both
    ways out rather than a bare 'not merged' message."""
    repo, _ = ws
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "w")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "branch", "-q", "-D", "directive/demo")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState("Review", "claude", "directive/demo")) + "\n",
                    encoding="utf-8")
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "restore the branch ref" in out["error"], out
    assert "record its head commit" in out["error"], out
    assert store.read_state(path).status == "Review"


def test_review_transition_records_the_head_commit(ws):
    """set_status's own -> Review write is where Head commit gets recorded -
    from the same remote tip the Review push check already resolved."""
    repo, _ = ws
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "w")
    tip = run_git(repo, "rev-parse", "directive/demo").strip()
    run_git(repo, "push", "-q", "origin", "directive/demo")
    run_git(repo, "checkout", "-q", "main")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState("In progress", "claude")) + "\n",
                    encoding="utf-8")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Review", "In progress",
                             actor="devin", branch="directive/demo")
    assert out["status"] == "Review", out
    assert store.read_state(path).head_commit == tip


def test_mark_done_on_an_unreadable_directive_names_the_file(ws):
    """A stray non-UTF-8 byte in the target directive used to surface as a bare
    codec error with no file name and crash mark_done outright; now it is a
    normal {"error": ...} naming the path."""
    repo, _ = ws
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_bytes(b"# P\n\n<!-- queue:start -->\n\xff\n<!-- queue:end -->\n")
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "error" in out
    assert str(path) in out["error"] or path.name in out["error"]


def test_mark_done_skips_an_unreadable_sibling_when_checking_open_children(ws):
    """The 2026-09-25 bug: one unreadable directive anywhere in the repo used to
    crash mark_done for every OTHER directive too, via _open_children's
    repo-wide scan. It must be skipped like any other unreadable file, not
    raise past the try/except OSError that already tolerated permission
    errors."""
    repo, _ = ws
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "w")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge demo", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState("Review", "claude", "directive/demo")) + "\n",
                    encoding="utf-8")
    bad_path = repo / "docs" / "directives" / "Unreadable_Directive.md"
    bad_path.write_bytes(b"# Bad\n\n<!-- queue:start -->\n\xff\n<!-- queue:end -->\n")
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "Done", out


def test_overseer_delegate_marks_done_merged_review_work(ws, monkeypatch):
    """The widened grant: flag on and the branch merged, the delegate carries
    Robert's Done — and the log shows it was carried, not given in person."""
    repo, _ = ws
    monkeypatch.setattr(config, "delegate_enabled", lambda env=None: True)
    _permissive_envelope(monkeypatch)
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "w")
    run_git(repo, "checkout", "-q", "main")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState("Review", "claude", "directive/demo")) + "\n",
                    encoding="utf-8")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge demo", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert out["status"] == "Done", out
    log = store.read_state(path).log
    assert any("devin-overseer (delegated)" in e and "Review → Done" in e for e in log)


def test_overseer_delegate_done_on_an_unmerged_hand_built_branch_fails_like_a_humans(ws, monkeypatch):
    """The merged precondition is untouched: a delegated Done on unmerged work
    gets the same refusal a human does, and the directive stays in Review."""
    repo, _ = ws
    monkeypatch.setattr(config, "delegate_enabled", lambda env=None: True)
    _permissive_envelope(monkeypatch)
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "w")
    run_git(repo, "checkout", "-q", "main")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState("Review", "claude", "directive/demo")) + "\n",
                    encoding="utf-8")
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert "not merged" in out["error"]
    assert store.read_state(path).status == "Review"


def test_redispatch_uses_the_recorded_branch_not_a_recomputed_one(ws):
    """The queue block's Branch row is authoritative on retry: if the slug rules
    have changed since the branch was cut, recomputing would point the run at a
    different branch than the one holding the earlier attempt's work."""
    repo, launched = ws
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState(
        "Approved", "claude", "directive/demorepo-legacy-name")) + "\n", encoding="utf-8")
    # Committed and pushed, or the claim check correctly refuses an unseen directive.
    run_git(repo, "add", "docs/directives/Phase_1_Directive.md")
    run_git(repo, "commit", "-q", "-m", "directive")
    run_git(repo, "push", "-q", "origin", "main")
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert out["branch"] == "directive/demorepo-legacy-name"
    assert store.branch_exists(repo, "directive/demorepo-legacy-name")
    # The recomputed slug was never used.
    assert not store.branch_exists(repo, "directive/demorepo-phase-1-directive")


def test_a_placeholder_branch_is_treated_as_unset(ws):
    """A Branch row that is free text, not a git ref (a stalled
    queue-maintenance placeholder like "TBD - filled in after triage"), must
    not be handed to `git worktree add -b` as-is (2026-09-25)."""
    repo, launched = ws
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState(
        "Approved", "claude", "TBD - filled in after triage")) + "\n", encoding="utf-8")
    run_git(repo, "add", "docs/directives/Phase_1_Directive.md")
    run_git(repo, "commit", "-q", "-m", "directive")
    run_git(repo, "push", "-q", "origin", "main")
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert out["branch"] == "directive/demorepo-phase-1-directive"
    assert store.branch_exists(repo, "directive/demorepo-phase-1-directive")


def test_unknown_directive(ws):
    assert "No directive found" in service.set_status("DemoRepo", "nope.md", "Queued", None, actor="devin")["error"]


def test_launch_failure_blocks_and_cleans_up(ws, monkeypatch, tmp_path):
    repo, launched = ws
    path = add_directive(repo, "Queued", "claude")

    def bad_launch(cmd, cwd, log, **kw):
        raise OSError("boom")

    monkeypatch.setattr(runner, "launch", bad_launch)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "launch failed" in out["error"]
    assert launched == []
    assert store.read_state(path).status == "Blocked"
    assert not (tmp_path / "wt" / "DemoRepo--demorepo-phase-1-directive").exists()
    assert not store.branch_exists(repo, "directive/demorepo-phase-1-directive")


def test_status_race_before_launch_cleans_up_and_launches_nothing(ws, monkeypatch, tmp_path):
    repo, launched = ws
    path = add_directive(repo, "Queued", "claude")
    real_update_status = store.update_status

    def racy_update_status(*args, **kwargs):
        new_status = args[2] if len(args) > 2 else kwargs.get("new_status")
        if new_status == "In progress":
            raise store.StoreError("status changed since you read it: now Blocked, expected Approved")
        return real_update_status(*args, **kwargs)

    monkeypatch.setattr(store, "update_status", racy_update_status)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "status changed" in out["error"]
    assert launched == []
    assert not (tmp_path / "wt" / "DemoRepo--demorepo-phase-1-directive").exists()
    assert not store.branch_exists(repo, "directive/demorepo-phase-1-directive")


def test_spawn_death_blocks_with_the_log_tail(ws, monkeypatch):
    """A CLI that exits inside its first seconds used to leave the directive In progress
    forever (the Fresh_Checkout incident, 2026-09-21). Now: Blocked, log tail as the note."""
    repo, launched = ws
    path = add_directive(repo, "Queued", "claude")

    def dead_launch(cmd, cwd, log, **kw):
        launched.append((cmd, cwd))
        Path(log).parent.mkdir(parents=True, exist_ok=True)
        Path(log).write_text("error: unknown option --bogus\n", encoding="utf-8")
        return FakeProc(4321, exit_code=2)

    monkeypatch.setattr(runner, "launch", dead_launch)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["error"] == "dispatch died at spawn: error: unknown option --bogus"
    assert out["status"] == "Blocked" and out["pid"] == 4321
    state = store.read_state(path)
    assert state.status == "Blocked"
    assert state.log[-1].endswith("dispatch died at spawn: error: unknown option --bogus")
    # The dead spawn is still a recorded run — that is what makes it auditable.
    record = json.loads((config.DISPATCH_LOG_DIR / "runs.jsonl").read_text(encoding="utf-8").strip())
    assert record["pid"] == 4321


def test_spawn_death_with_no_output_says_so(ws, monkeypatch):
    repo, launched = ws
    path = add_directive(repo, "Queued", "claude")

    def dead_launch(cmd, cwd, log, **kw):
        launched.append((cmd, cwd))
        Path(log).parent.mkdir(parents=True, exist_ok=True)
        Path(log).write_text("", encoding="utf-8")
        return FakeProc(4321, exit_code=1)

    monkeypatch.setattr(runner, "launch", dead_launch)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["error"] == "dispatch died at spawn: no output"
    assert store.read_state(path).status == "Blocked"


def test_spawn_death_names_the_refused_tool_and_writes_the_ledger(ws, monkeypatch):
    """Disposable_Run (2026-10-18): a devin run refused on its first tool call
    dies inside the spawn check — before supervise_launched binds a session.
    The launch's own session diff still names the call: the death note gains
    `refused <tool>` (name only, never args) and the call lands in
    refused_calls.jsonl."""
    repo, launched = ws
    add_directive(repo, "Queued", "devin")

    from devin_cli_mcp import registry as devin_registry
    session = SimpleNamespace(id="spawn-sess")
    spawned = {"done": False}

    def sessions(wd):
        # The session exists only once the CLI has started: the pre-launch
        # snapshot sees nothing, the post-mortem scan sees the new one.
        return [session] if spawned["done"] else []

    monkeypatch.setattr(devin_registry, "sessions_for", sessions)
    monkeypatch.setattr(
        devin_registry, "refusals",
        lambda sid: [devin_registry.ToolFailure(
            tool_call_id="c1", reason="Rejected",
            command="docker compose up", tool="exec", target=None)])

    def dead_launch(cmd, cwd, log, **kw):
        launched.append((cmd, cwd))
        spawned["done"] = True
        Path(log).parent.mkdir(parents=True, exist_ok=True)
        Path(log).write_text(
            "warning: rejected a tool call that requires confirmation. "
            "Running in non-interactive mode.\n", encoding="utf-8")
        return FakeProc(4321, exit_code=1)

    monkeypatch.setattr(runner, "launch", dead_launch)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "Blocked"
    assert out["error"].endswith("; refused exec")
    assert "docker" not in out["error"]          # the tool name only, never args
    rows = [json.loads(line) for line in
            (config.DISPATCH_LOG_DIR / "refused_calls.jsonl")
            .read_text(encoding="utf-8").splitlines()]
    (row,) = rows
    assert row["tool"] == "exec" and row["command"] == "docker compose up"
    assert row["source"] == "spawn" and row["session_id"] == "spawn-sess"
    assert row["repo"] == "DemoRepo" and row["directive"] == "Phase_1_Directive.md"
    assert row["agent_id"]


def test_spawn_death_without_a_refusal_writes_no_ledger(ws, monkeypatch):
    repo, launched = ws
    add_directive(repo, "Queued", "devin")

    def dead_launch(cmd, cwd, log, **kw):
        launched.append((cmd, cwd))
        Path(log).parent.mkdir(parents=True, exist_ok=True)
        Path(log).write_text("error: unknown option --bogus\n", encoding="utf-8")
        return FakeProc(4321, exit_code=2)

    monkeypatch.setattr(runner, "launch", dead_launch)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["error"] == "dispatch died at spawn: error: unknown option --bogus"
    assert not (config.DISPATCH_LOG_DIR / "refused_calls.jsonl").exists()


def test_launch_failure_with_status_race_still_returns_error(ws, monkeypatch, tmp_path):
    repo, launched = ws
    add_directive(repo, "Queued", "claude")
    real_update_status = store.update_status

    def bad_launch(cmd, cwd, log, **kw):
        raise OSError("boom")

    def racy_update_status(*args, **kwargs):
        new_status = args[2] if len(args) > 2 else kwargs.get("new_status")
        if new_status == "Blocked":
            raise store.StoreError("status changed since you read it: now Review, expected In progress")
        return real_update_status(*args, **kwargs)

    monkeypatch.setattr(runner, "launch", bad_launch)
    monkeypatch.setattr(store, "update_status", racy_update_status)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "launch failed" in out["error"]
    assert not (tmp_path / "wt" / "DemoRepo--demorepo-phase-1-directive").exists()
    assert not store.branch_exists(repo, "directive/demorepo-phase-1-directive")


def test_work_merged_directly_closes_with_a_note_and_no_branch(ws):
    repo, _ = ws
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState("In progress", "claude")) + "\n", encoding="utf-8")
    assert "merge" in service.set_status("DemoRepo", "Phase_1_Directive.md", "Done", "In progress",
                                         actor="robert-claude")["error"]
    done = service.set_status("DemoRepo", "Phase_1_Directive.md", "Done", "In progress",
                              note="merged in PR #8 (30370e6)", actor="robert-claude")
    assert done["status"] == "Done"


def test_a_named_branch_must_still_be_merged_to_skip_review(ws):
    repo, _ = ws
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "w")
    run_git(repo, "checkout", "-q", "main")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState("In progress", "claude", "directive/demo")) + "\n",
                    encoding="utf-8")
    assert "not merged" in service.set_status("DemoRepo", "Phase_1_Directive.md", "Done", "In progress",
                                              note="done", actor="robert-claude")["error"]


def test_a_delegate_inside_a_dispatched_run_is_plain_devin(monkeypatch):
    # Devin's user-level MCP config is shared by Robert's session and every dispatched run.
    monkeypatch.setenv("DQ_ACTOR", "devin-overseer")
    monkeypatch.delenv("AGENTFLOW_DISPATCHED", raising=False)
    assert service.current_actor() == "devin-overseer"
    monkeypatch.setenv("AGENTFLOW_DISPATCHED", "1")
    assert service.current_actor() == "devin"
    monkeypatch.setenv("DQ_ACTOR", "robert-claude")
    assert service.current_actor() == "robert-claude"


def test_an_interactive_devin_actor_inside_a_dispatched_run_is_plain_devin(monkeypatch):
    # INTERACTIVE_CLAIM_DEVIN widened the claim edge to devin-<install> and
    # devin-<install>-overseer; the shared user-level MCP env leaks that same
    # DQ_ACTOR into every dispatched run exactly like devin-overseer, so it
    # must downgrade to bare devin too - else a run could take
    # Queued/Approved -> In progress with the interactive-claim stamp
    # (PR #590 review, claude-tower-overseer 2026-10-06).
    for actor in qb.INTERACTIVE_CLAIM_DEVIN:
        monkeypatch.delenv("AGENTFLOW_DISPATCHED", raising=False)
        monkeypatch.setenv("DQ_ACTOR", actor)
        assert service.current_actor() == actor
        monkeypatch.setenv("AGENTFLOW_DISPATCHED", "1")
        assert service.current_actor() == "devin"


def test_a_dispatched_run_cannot_take_the_interactive_claim_edge(ws, monkeypatch):
    """set_status level: even with the marked claim note and a branch, a
    dispatched run's devin-<install> env actor resolves to bare devin and
    check_transition refuses Queued -> In progress."""
    repo, _ = ws
    add_directive(repo, "Queued", "devin")
    monkeypatch.setenv("AGENTFLOW_DISPATCHED", "1")
    monkeypatch.setenv("DQ_ACTOR", "devin-tower")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "In progress",
                             "Queued", branch="work/by-hand",
                             note="interactive claim: a run trying the edge; no dispatch")
    assert "error" in out and "'devin'" in out["error"], out
    monkeypatch.setenv("DQ_ACTOR", "devin-tower-overseer")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "In progress",
                             "Queued", branch="work/by-hand",
                             note="interactive claim: a run trying the edge; no dispatch")
    assert "error" in out and "'devin'" in out["error"], out


def test_an_unlisted_devin_actor_cannot_claim_even_interactively(monkeypatch):
    # devin-<other> is not an install-scoped identity: outside a dispatch it
    # passes _scoped_actor untouched, and check_transition still refuses it.
    monkeypatch.delenv("AGENTFLOW_DISPATCHED", raising=False)
    monkeypatch.setenv("DQ_ACTOR", "devin-mars")
    assert service.current_actor() == "devin-mars"
    with pytest.raises(qb.TransitionError):
        qb.check_transition(
            "Queued", "In progress", actor="devin-mars", branch="work/x",
            note="interactive claim: by hand; no dispatch")


def test_the_cli_acts_as_the_agent_that_runs_it_not_as_robert(monkeypatch, tmp_path):
    # 2026-09-24: the Tower's Devin overseer ran `agentflow` CLI commands without --as and
    # its requeue/approve of SvcStandup 005 was logged as robert-claude-tower.
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[install]\nname = "tower-b"\n', encoding="utf-8")
    env = {"AGENTFLOW_CONFIG": str(cfg)}
    assert service.cli_actor(env) == "robert-claude-tower"              # Robert at a keyboard
    assert service.cli_actor({**env, "DQ_ACTOR": "devin-overseer"}) == "devin-overseer"
    assert service.cli_actor({**env, "AGENTFLOW_AGENT": "claude-cloud"}) == "claude-cloud"
    assert service.cli_actor({**env, "DQ_ACTOR": "devin-overseer",
                              "AGENTFLOW_AGENT": "someone-else"}) == "devin-overseer"
    assert service.cli_actor({**env, "DQ_ACTOR": "robert-claude"}) == "robert-claude-tower"


def test_a_dispatched_cli_call_is_never_robert_by_default(tmp_path):
    env = {"AGENTFLOW_DISPATCHED": "1"}
    assert service.cli_actor(env) == "dispatched"
    assert service.cli_actor({**env, "DQ_ACTOR": "devin-overseer"}) == "devin"   # as current_actor


def test_current_actor_scopes_robert_claude_to_the_install(monkeypatch, tmp_path):
    """Both installs carry the identical DQ_ACTOR=robert-claude; [install].name
    in their own agentflow.toml is what tells their log entries apart."""
    cfg = tmp_path / "agentflow.toml"
    monkeypatch.setenv("DQ_ACTOR", "robert-claude")
    cfg.write_text('[install]\nname = "tower-b"\n', encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    assert service.current_actor() == "robert-claude-tower"
    cfg.write_text('[install]\nname = "personal-laptop"\n', encoding="utf-8")
    assert service.current_actor() == "robert-claude-laptop"
    cfg.write_text('[install]\nname = "third-box"\n', encoding="utf-8")
    assert service.current_actor() == "robert-claude"        # unrecognised: never invent a suffix
    monkeypatch.delenv("AGENTFLOW_CONFIG")
    assert service.current_actor() == "robert-claude"        # unconfigured: plain actor stays


def test_current_actor_leaves_every_other_dq_actor_untouched(monkeypatch, tmp_path):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[install]\nname = "tower-b"\n', encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    for actor in ("tobor", "tobor-chat", "robert-slack", "devin-overseer", "claude-dispatched"):
        monkeypatch.setenv("DQ_ACTOR", actor)
        assert service.current_actor() == actor
    monkeypatch.delenv("DQ_ACTOR")
    assert service.current_actor() == "unknown"


def test_an_approval_logs_the_install_scoped_actor(ws, monkeypatch, tmp_path):
    """A Tower approval writes robert-claude-tower into the status log, not the
    bare robert-claude both installs still authenticate as."""
    repo, _ = ws
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[install]\nname = "tower-b"\n', encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    monkeypatch.setenv("DQ_ACTOR", "robert-claude")
    path = add_directive(repo, "Queued", "robert")
    out = service.approve("DemoRepo", "Phase_1_Directive.md")
    assert out["status"] == "Approved", out
    entry = store.read_state(path).log[-1]
    assert "· robert-claude-tower · Queued → Approved" in entry
    assert "· robert-claude ·" not in entry


def test_an_approval_on_an_unconfigured_install_logs_the_plain_actor(ws, monkeypatch):
    """No [install].name -> the already-recognised bare actor, never a guessed suffix."""
    repo, _ = ws
    monkeypatch.delenv("AGENTFLOW_CONFIG", raising=False)
    monkeypatch.setenv("DQ_ACTOR", "robert-claude")
    path = add_directive(repo, "Queued", "robert")
    out = service.approve("DemoRepo", "Phase_1_Directive.md")
    assert out["status"] == "Approved", out
    assert "· robert-claude · Queued → Approved" in store.read_state(path).log[-1]


def test_every_dispatch_is_marked():
    assert runner.clean_env()["AGENTFLOW_DISPATCHED"] == "1"


def test_dispatch_merges_declared_needs_into_the_devin_config(ws, monkeypatch, tmp_path):
    """A directive's `## Sandbox needs` is a per-run grant: the declared rule is
    passed to write_devin_config and lands in that run's config only — the
    global devin_rules.json is untouched."""
    repo, launched = ws
    captured = {}
    real_write = runner.write_devin_config

    def spy(path, worktree=None, extra_allow=(), branch=None, **kwargs):
        captured["extra_allow"] = list(extra_allow)
        captured["branch"] = branch
        return real_write(path, worktree, extra_allow=extra_allow, branch=branch,
                          **kwargs)

    monkeypatch.setattr(runner, "write_devin_config", spy)
    rules_before = config.DEVIN_RULES_FILE.read_text(encoding="utf-8")
    add_directive(repo, "Queued", "devin", needs=["Exec(git merge-base)"])

    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "In progress", out
    assert captured["extra_allow"] == ["Exec(git merge-base)"]
    assert captured["branch"] == "directive/demorepo-phase-1-directive"
    cmd, _ = launched[0]
    payload = json.loads(Path(cmd[cmd.index("--config") + 1]).read_text(encoding="utf-8"))
    # merge-base is not in the global allow list — its presence here is the merge.
    assert "Exec(git merge-base)" in payload["permissions"]["allow"]
    assert config.DEVIN_RULES_FILE.read_text(encoding="utf-8") == rules_before


def test_dispatch_merges_a_folded_trailing_star_grant(ws):
    """A declared `Exec(... *)` reaches the per-run config folded to the
    prefix — the starred form is a literal in Devin's vocabulary and would
    grant nothing (Model_Inventory, 2026-09-23)."""
    repo, launched = ws
    add_directive(repo, "Queued", "devin",
                  needs=["Exec(uv run agentflow models *)"])
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    payload = json.loads(Path(cmd[cmd.index("--config") + 1]).read_text(encoding="utf-8"))
    assert "Exec(uv run agentflow models)" in payload["permissions"]["allow"]
    assert "Exec(uv run agentflow models *)" not in payload["permissions"]["allow"]


def test_approve_result_lists_the_sandbox_grants(ws):
    repo, _ = ws
    add_directive(repo, "Queued", "devin",
                  needs=["Exec(git rev-parse)", "mcp__directive-queue__get_directive_status"])
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["sandbox_grants"] == ["Exec(git rev-parse)",
                                     "mcp__directive-queue__get_directive_status"]


def test_dispatch_without_needs_grants_nothing_and_runs_as_today(ws):
    repo, launched = ws
    add_directive(repo, "Queued", "devin")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert out["sandbox_grants"] == []
    assert len(launched) == 1


def test_deny_matching_needs_refuse_the_dispatch_pre_launch(ws):
    """A directive asking for a denied operation is a human decision, not a
    sandbox one — refused before the 'In progress' write, so nothing launches
    and the status is unchanged."""
    repo, launched = ws
    path = add_directive(repo, "Queued", "devin",
                         needs=["Exec(git rev-parse)", "Exec(git push)"])
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "sandbox needs refused" in out["error"]
    assert "Exec(git push)" in out["error"]
    assert launched == []
    assert store.read_state(path).status == "Approved"


def test_unsafe_needs_refuse_the_dispatch_pre_launch(ws):
    repo, launched = ws
    path = add_directive(repo, "Queued", "devin", needs=["Exec(uv run python -c)"])
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "sandbox needs refused" in out["error"]
    assert launched == []
    assert store.read_state(path).status == "Approved"


def test_malformed_needs_refuse_the_dispatch_pre_launch(ws):
    repo, launched = ws
    path = add_directive(repo, "Queued", "devin", needs=["git rev-parse"])
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "sandbox needs refused" in out["error"]
    assert "malformed" in out["error"]
    assert launched == []
    assert store.read_state(path).status == "Approved"


def test_redispatch_validates_needs_too(ws):
    """The check sits in _dispatch, not approve — a Blocked -> requeued directive
    that later gains a bad declaration is refused on the re-dispatch path."""
    repo, launched = ws
    path = add_directive(repo, "Approved", "devin", needs=["Exec(git push)"])
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "sandbox needs refused" in out["error"]
    assert launched == []
    assert store.read_state(path).status == "Approved"


# --- queue gates: `Depends on` holds an approved directive -------------------


def test_approve_holds_a_directive_whose_dependencies_are_unmet(ws):
    """Robert can approve a phased plan in one go: approve records Approved with the
    held note and does not dispatch — the tick picks it up when the gate opens."""
    repo, launched = ws
    add_directive(repo, "Queued", "devin", name="Dep.md")
    path = add_directive(repo, "Queued", "claude", depends=["Dep.md"])
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "Approved"
    assert out["held"] == ["Dep.md is Queued"]
    assert launched == []
    state = store.read_state(path)
    assert state.status == "Approved"
    assert state.log[-1].endswith("approved; held for: Dep.md is Queued")


def test_a_delegate_approves_a_gated_directive_the_same_way(ws, monkeypatch):
    """The delegate carries Robert's approval; the gate applies identically —
    that is how his approval travels through Devin."""
    repo, launched = ws
    monkeypatch.setattr(config, "delegate_enabled", lambda env=None: True)
    _permissive_envelope(monkeypatch)
    add_directive(repo, "Queued", "devin", name="Dep.md")
    path = add_directive(repo, "Queued", "claude", depends=["Dep.md"])
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="devin-overseer")
    assert out["status"] == "Approved" and out["held"] and launched == []
    log = store.read_state(path).log
    assert any("devin-overseer (delegated)" in e and "held for" in e for e in log)


def test_dispatch_is_refused_while_dependencies_are_unmet(ws):
    """The gate sits at the dispatch choke point, so every actor hits it —
    approval is not what opens a gate; the dependencies merging is."""
    repo, launched = ws
    add_directive(repo, "Queued", "devin", name="Dep.md")
    add_directive(repo, "Approved", "claude", depends=["Dep.md"])
    for actor in ("robert-claude", "agentflow-tick", "devin-overseer"):
        out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor=actor)
        assert "held" in out["error"] and "Dep.md" in out["error"], out
        assert out["status"] == "Approved"
    assert launched == []


def test_dispatch_proceeds_once_dependencies_are_done(ws):
    repo, launched = ws
    add_directive(repo, "Done", "devin", name="Dep.md")
    add_directive(repo, "Approved", "claude", depends=["Dep.md"])
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress" and len(launched) == 1


def test_dispatch_prompt_carries_the_confirmed_prerequisites(ws, monkeypatch):
    """By the time _dispatch builds the prompt, every Depends-on entry was
    already verified met - the prompt says so, so the run does not spend its
    refusal strikes re-checking with git merge-base/diff (Small_Fixes_3 died
    twice on exactly that)."""
    repo, launched = ws
    add_directive(repo, "Done", "devin", name="A_Directive.md")
    add_directive(repo, "Queued", "devin", depends=["A_Directive.md"])
    seen = {}
    real_build = runner.build_prompt

    def spy(*args, **kw):
        seen.update(kw)
        return real_build(*args, **kw)

    monkeypatch.setattr(runner, "build_prompt", spy)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert len(launched) == 1
    assert seen.get("depends_on") == ("A_Directive.md",)


def _lessons_spy(monkeypatch, block="LESSONS-BLOCK"):
    """agentflow_loop.lessons.lessons_for, watched: records each retrieval and
    returns the fixture block. (conftest stubs the real one; this replaces it.)"""
    from agentflow_loop import lessons as loop_lessons
    calls = []
    monkeypatch.setattr(loop_lessons, "lessons_for",
                        lambda repo, text, root, **kw: calls.append(repo) or block)
    return calls


def _prompt_spy(monkeypatch):
    """runner.build_prompt, watched: captures the kwargs _dispatch passes."""
    seen = {}
    real_build = runner.build_prompt

    def spy(*args, **kw):
        seen.update(kw)
        return real_build(*args, **kw)

    monkeypatch.setattr(runner, "build_prompt", spy)
    return seen


def test_a_free_lane_dispatch_passes_the_lessons_block(ws, monkeypatch):
    """§7a: an aider dispatch retrieves the silver-row lessons and build_prompt
    receives them - the feature exists for the free lane."""
    repo, launched = ws
    calls = _lessons_spy(monkeypatch)
    seen = _prompt_spy(monkeypatch)
    add_directive(repo, "Queued", "aider")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert calls == ["DemoRepo"]
    assert seen.get("lessons") == "LESSONS-BLOCK"


def test_a_swe2_dispatch_passes_the_lessons_block(ws, tmp_path, monkeypatch):
    """§7a: the resolved model decides too - a devin dispatch launching on a
    swe-2-* slug gets the same retrieval a free-lane assignee does."""
    repo, launched = ws
    _lane_install(tmp_path, monkeypatch, CHEAP_POLICY)
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(cfg.read_text(encoding="utf-8")
                   + 'default_model = "swe-2-high"\n', encoding="utf-8")
    calls = _lessons_spy(monkeypatch)
    seen = _prompt_spy(monkeypatch)
    add_directive(repo, "Queued", "devin")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert calls == ["DemoRepo"]
    assert seen.get("lessons") == "LESSONS-BLOCK"


def test_a_paid_devin_dispatch_never_computes_lessons(ws, monkeypatch):
    """A devin dispatch with no swe-2 model pays no retrieval: lessons_for is
    never invoked and build_prompt gets the empty-string default."""
    repo, launched = ws
    calls = _lessons_spy(monkeypatch)
    seen = _prompt_spy(monkeypatch)
    add_directive(repo, "Queued", "devin")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert len(launched) == 1
    assert calls == []
    assert seen.get("lessons") == ""


def test_a_claude_dispatch_never_computes_lessons(ws, monkeypatch):
    repo, launched = ws
    calls = _lessons_spy(monkeypatch)
    seen = _prompt_spy(monkeypatch)
    add_directive(repo, "Queued", "claude")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert calls == []
    assert seen.get("lessons") == ""


def _aider_marked_directive(repo, assigned):
    """A Queued directive carrying `<!-- aider: no -->` - the author saying the
    free-code lane cannot run this one (it needs MCP tools aider cannot call)."""
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# Phase 1\n\nNeeds MCP tools aider cannot call.\n\n"
                    "<!-- aider: no -->\n\n"
                    + qb.render(qb.QueueState("Queued", assigned)) + "\n",
                    encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "directive")
    run_git(repo, "push", "-q", "origin", "main")
    return path


def test_an_aider_ineligible_marker_refuses_the_free_lane(ws, monkeypatch):
    monkeypatch.setattr(config, "INSTALL_NAME", "personal-laptop")
    repo, launched = ws
    path = _aider_marked_directive(repo, "aider-laptop")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "aider-ineligible ('no')" in out["error"], out
    assert "devin or claude" in out["error"]
    assert store.read_state(path).status == "Queued"        # refused before the write
    assert launched == []


def test_the_aider_marker_never_refuses_a_devin_or_claude_target(ws, monkeypatch):
    monkeypatch.setattr(config, "INSTALL_NAME", "personal-laptop")
    repo, launched = ws
    _aider_marked_directive(repo, "devin-laptop")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert len(launched) == 1


def test_an_unmarked_directive_dispatches_to_aider_as_before(ws):
    """No marker = eligible, unchanged: the existing FREE_AGENTS dispatch path
    is unaffected."""
    repo, launched = ws
    add_directive(repo, "Queued", "aider")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert len(launched) == 1


def test_a_status_write_preserves_parent_and_depth_verbatim(ws):
    """The sub-task fields are immutable: a transition rewrites the block but
    carries both rows through untouched, exactly like `policy`."""
    repo, _ = ws
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState(
        "Draft", "devin", parent="Parent_Directive.md", depth=2)) + "\n", encoding="utf-8")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Queued", "Draft", actor="devin")
    assert out["status"] == "Queued", out
    text = path.read_text(encoding="utf-8")
    assert "| Parent | Parent_Directive.md |" in text
    assert "| Depth | 2 |" in text


def test_set_status_refuses_a_malformed_depth_row(ws):
    """A hand-edited bad Depth makes the file un-writable - the same refusal a
    malformed Status produces - while reads and scans keep working."""
    repo, _ = ws
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState("Queued", "devin", depth="two")) + "\n",
                    encoding="utf-8")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Approved", "Queued",
                             actor="robert-claude")
    assert "malformed Depth" in out["error"]
    assert store.read_state(path).status == "Queued"


# --- sub-tasks: mark_done refuses while children are open ----------------------


def test_mark_done_refuses_while_a_child_is_open(ws):
    """S6: a parent cannot close over spawned work that never landed - the
    refusal names the open child and its status."""
    repo, _ = ws
    _directive_on_branch(repo, "Review", merged=True)
    add_directive(repo, "In progress", "devin", name="Phase_1__1_part_Directive.md",
                  parent="Phase_1_Directive.md", depth=1)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["error"] == "cannot mark Done: open child Phase_1__1_part_Directive.md (In progress)"


def test_mark_done_names_every_open_child(ws):
    repo, _ = ws
    _directive_on_branch(repo, "Review", merged=True)
    add_directive(repo, "Queued", "devin", name="Phase_1__1_a_Directive.md",
                  parent="Phase_1_Directive.md", depth=1)
    add_directive(repo, "Review", "devin", name="Phase_1__2_b_Directive.md",
                  parent="Phase_1_Directive.md", depth=1)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["error"] == ("cannot mark Done: open child Phase_1__1_a_Directive.md (Queued), "
                            "Phase_1__2_b_Directive.md (Review)")


def test_mark_done_succeeds_once_children_are_terminal(ws):
    """Done and Superseded are terminal - a fully-finished tree closes normally."""
    repo, _ = ws
    path = _directive_on_branch(repo, "Review", merged=True)
    add_directive(repo, "Done", "devin", name="Phase_1__1_a_Directive.md",
                  parent="Phase_1_Directive.md", depth=1)
    add_directive(repo, "Superseded", "devin", name="Phase_1__2_b_Directive.md",
                  parent="Phase_1_Directive.md", depth=1)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "Done", out
    assert store.read_state(path).status == "Done"


def test_mark_done_unaffected_by_unrelated_and_missing_parents(ws):
    """A directive with no children behaves exactly as today: files with no
    Parent, a Parent naming some other file, and a Parent naming a file that
    does not exist at all all leave mark_done untouched."""
    repo, _ = ws
    _directive_on_branch(repo, "Review", merged=True)
    add_directive(repo, "Queued", "devin", name="Unrelated.md")
    add_directive(repo, "Queued", "devin", name="Other_Child.md", parent="Somebody_Else.md",
                  depth=1)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "Done", out


def test_mark_done_ignores_children_in_other_repos(ws):
    """Parent is same-repo only: a directive in another repo naming this file as
    its parent is not a child here."""
    repo, _ = ws
    _directive_on_branch(repo, "Review", merged=True)
    other = repo.parent / "OtherRepo" / "docs" / "directives"
    other.mkdir(parents=True)
    (other / "Foreign_Child.md").write_text(
        "# F\n\n" + qb.render(qb.QueueState("In progress", "devin",
                                            parent="Phase_1_Directive.md", depth=1)) + "\n",
        encoding="utf-8")
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "Done", out


def test_dispatch_records_the_base_commit_row(ws):
    """The worktree's starting commit is what mark_done later measures 'commits of
    its own' against — record it when the worktree is created."""
    repo, launched = ws
    path = add_directive(repo, "Queued", "claude")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    sha = run_git(repo, "rev-parse", "main").strip()
    assert store.read_state(path).base_commit == sha


# --- merged means real work merged --------------------------------------------


def test_mark_done_refuses_a_branch_that_never_committed(ws):
    """The Queue_Dependencies hole: the run moved to Review with no work, and a
    branch tip that is simply an older commit of main read as 'merged'."""
    repo, _ = ws
    run_git(repo, "checkout", "-q", "-b", "directive/demo")   # tip == main, no commits
    run_git(repo, "checkout", "-q", "main")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState("Review", "claude", "directive/demo")) + "\n",
                    encoding="utf-8")
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "never diverged from main" in out["error"]
    assert store.read_state(path).status == "Review"


def test_mark_done_with_a_base_commit_refuses_queue_only_commits(ws):
    """With the dispatch-time Base commit row, the branch must have a commit of its
    own touching something besides docs/directives/ — queue-block writes don't count."""
    repo, _ = ws
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/demo", "main", base_commit=base)) + "\n", encoding="utf-8")
    run_git(repo, "add", "docs/directives/Phase_1_Directive.md")
    run_git(repo, "commit", "-q", "-m", "queue bookkeeping")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge demo", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "never diverged from main" in out["error"]
    assert store.read_state(path).status == "Review"


def test_mark_done_names_an_unresolvable_branch_tip_instead_of_never_diverged(ws, monkeypatch):
    """The #282 discrimination path's own branch_tip resolution is the first
    place that touches the branch's tip when a Base commit row is set -
    worktree.merged's base_commit check never calls rev-parse on the branch
    itself. A tip that fails to resolve there must say so plainly, not fall
    through to the actively misleading 'never diverged from main' message
    (2026-09-26, alongside the MemoryCountDiscrepancy worktree.merged fix)."""
    repo, _ = ws
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/demo", "main", base_commit=base)) + "\n", encoding="utf-8")
    run_git(repo, "add", "docs/directives/Phase_1_Directive.md")
    run_git(repo, "commit", "-q", "-m", "queue bookkeeping")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge demo", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")
    real_git = store.git

    def flaky_git(root, *args, **kwargs):
        if args == ("rev-parse", "directive/demo"):
            return subprocess.CompletedProcess(args, 128, "", "fatal: ambiguous argument\n")
        return real_git(root, *args, **kwargs)

    monkeypatch.setattr(store, "git", flaky_git)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "cannot resolve branch" in out["error"], out
    assert store.read_state(path).status == "Review"


def test_mark_done_with_a_base_commit_accepts_real_work_even_fast_forwarded(ws):
    """The Base commit row is the precise ruler: a real commit that fast-forwarded
    counts, where the legacy first-parent heuristic would refuse it."""
    repo, _ = ws
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/demo", "main", base_commit=base)) + "\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "real work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "directive/demo")            # plain fast-forward
    run_git(repo, "push", "-q", "origin", "main")
    assert service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")["status"] == "Done"


def test_mark_done_accepts_a_fast_forwarded_merge_commit(ws):
    """A branch that merged main into itself then fast-forwarded: its tip sits on
    main's first-parent chain but IS a merge commit. The bare tip no longer
    carries the close - an unattributable merge's second parent is not this
    row's work - so the recorded Head commit (the -> Review write's own
    record) is what proves it."""
    repo, _ = ws
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "w")
    head = run_git(repo, "rev-parse", "directive/demo").strip()
    run_git(repo, "checkout", "-q", "main")
    (repo / "m.txt").write_text("y\n", encoding="utf-8")
    run_git(repo, "add", "m.txt")
    run_git(repo, "commit", "-q", "-m", "main moved")
    run_git(repo, "checkout", "-q", "directive/demo")
    run_git(repo, "merge", "-q", "--no-edit", "main")               # tip becomes a merge
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--ff-only", "directive/demo")     # main ff's onto it
    run_git(repo, "push", "-q", "origin", "main")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/demo", head_commit=head)) + "\n",
                    encoding="utf-8")
    assert service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")["status"] == "Done"


# --- the merge target: Base branch, measured on the remote-tracking ref --------
#
# 2026-09-23 on tower-b: mark_done refused verifiably-merged Review work twice
# over — `into` was origin/HEAD while the queue block's Base branch said dev
# (ExampleMCP), and the containment check read the *local* base ref on a checkout
# 126 commits behind upstream/main. Both halves are exercised here.


def _directive_on_dev_branch(repo, name="Phase_1_Directive.md", branch="directive/demo",
                             merged=False, status="Review"):
    """A directive whose queue block names Base branch dev — the ExampleMCP
    shape: origin/HEAD is main, but the repo's real line is dev."""
    run_git(repo, "checkout", "-q", "-b", "dev")
    (repo / "dev.txt").write_text("dev\n", encoding="utf-8")
    run_git(repo, "add", "dev.txt")
    run_git(repo, "commit", "-q", "-m", "dev")
    run_git(repo, "push", "-q", "-u", "origin", "dev")
    run_git(repo, "checkout", "-q", "-b", branch)
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "w")
    run_git(repo, "checkout", "-q", "dev")
    if merged:
        run_git(repo, "merge", "-q", "--no-ff", "-m", "merge demo", branch)
        run_git(repo, "push", "-q", "origin", "dev")
    run_git(repo, "checkout", "-q", "main")
    path = repo / "docs" / "directives" / name
    path.write_text("# P\n\n" + qb.render(qb.QueueState(status, "claude", branch, "dev")) + "\n",
                    encoding="utf-8")
    return path


def test_mark_done_honours_the_directives_base_branch(ws):
    """Merged into the declared dev base writes Done even though main never
    carried the work — before, this refused with 'not merged into main'
    forever."""
    repo, _ = ws
    _directive_on_dev_branch(repo, merged=True)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "Done", out


def test_mark_done_with_a_merged_base_accepts_a_recorded_head_on_main(ws):
    repo, _ = ws
    run_git(repo, "checkout", "-q", "-b", "stacked-base")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "w")
    head = run_git(repo, "rev-parse", "directive/demo").strip()
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "directive/demo")
    run_git(repo, "branch", "-q", "-f", "directive/demo", "main")
    run_git(repo, "push", "-q", "origin", "main")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/demo", "stacked-base",
        head_commit=head)) + "\n", encoding="utf-8")
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "Done", out


def test_mark_done_with_a_merged_base_refuses_unmerged_work_against_main(ws):
    repo, _ = ws
    run_git(repo, "checkout", "-q", "-b", "stacked-base")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "w")
    run_git(repo, "checkout", "-q", "main")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/demo", "stacked-base")) + "\n", encoding="utf-8")
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "not merged into main" in out["error"], out


def test_mark_done_with_a_base_branch_refuses_a_main_only_merge(ws):
    """Base branch is the target, not 'merged somewhere': a branch merged into
    main but not into the declared dev base still refuses."""
    repo, _ = ws
    run_git(repo, "checkout", "-q", "-b", "dev")
    (repo / "dev.txt").write_text("dev\n", encoding="utf-8")
    run_git(repo, "add", "dev.txt")
    run_git(repo, "commit", "-q", "-m", "dev")
    run_git(repo, "push", "-q", "-u", "origin", "dev")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "w")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge demo into main", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/demo", "dev")) + "\n", encoding="utf-8")
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "not merged into dev" in out["error"]
    assert store.read_state(path).status == "Review"


def test_mark_done_with_a_base_branch_still_refuses_unmerged_work(ws):
    repo, _ = ws
    path = _directive_on_dev_branch(repo, merged=False)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "not merged into dev" in out["error"]
    assert store.read_state(path).status == "Review"


def test_mark_done_resolves_via_the_remote_tracking_ref(ws):
    """A checkout behind its remote: the merge is on origin/main while local
    main never saw it — the remote-tracking ref is the measure, not the stale
    local ref."""
    repo, _ = ws
    _directive_on_branch(repo, "Review", merged=False)
    run_git(repo, "push", "-q", "origin", "directive/demo")
    # A peer merges the branch and pushes; this checkout only ever fetches.
    peer = _peer_clone(repo, name="peer-merge")
    run_git(peer, "merge", "-q", "--no-ff", "-m", "merge demo", "origin/directive/demo")
    run_git(peer, "push", "-q", "origin", "HEAD:main")
    run_git(repo, "fetch", "-q", "origin")
    # Sanity: local main genuinely lacks the merge — only the tracking ref has it.
    assert store.git(repo, "merge-base", "--is-ancestor",
                     "directive/demo", "main").returncode == 1
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "Done", out


def test_mark_done_says_so_when_no_remote_ref_exists_for_the_target(ws):
    """A target no remote carries (dev was never pushed): the local ref is the
    measure, and the refusal names the fallback instead of silently using it."""
    repo, _ = ws
    run_git(repo, "checkout", "-q", "-b", "dev")        # local only — never pushed
    (repo / "dev.txt").write_text("dev\n", encoding="utf-8")
    run_git(repo, "add", "dev.txt")
    run_git(repo, "commit", "-q", "-m", "dev")
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "w")
    run_git(repo, "checkout", "-q", "dev")
    run_git(repo, "checkout", "-q", "main")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/demo", "dev")) + "\n", encoding="utf-8")
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "not merged into dev" in out["error"]
    assert "no remote-tracking ref" in out["error"]
    assert store.read_state(path).status == "Review"
    # Merged into the local dev, the same fallback admits it.
    run_git(repo, "checkout", "-q", "dev")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge demo", "directive/demo")
    run_git(repo, "checkout", "-q", "main")
    assert service.mark_done("DemoRepo", "Phase_1_Directive.md",
                             actor="robert-claude")["status"] == "Done"


# --- dispatch lanes: `lane: cheap` on the authorising policy entry -------------


def add_policy_directive(repo, kind="untested-module", status="Queued", assigned="devin",
                         name="Auto_Thing.md"):
    """A directive carrying a `| Policy |` row — the row only the generator can
    write, and the only road to the cheap lane."""
    path = repo / "docs" / "directives" / name
    path.write_text("# Auto\n\n" + qb.render(
        qb.QueueState(status, assigned, policy=kind)) + "\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "policy directive")
    # Same as add_directive: the claim check reads origin's queue block.
    run_git(repo, "push", "-q", "origin", "main")
    return path


# --- the tobor specialist lane (packages/agents behind the tobor assignee) ----


def add_specialist_directive(repo, name="Spec_Run.md", section="\n## Specialist: summarizer\n\nSummarize the dead run.\n"):
    """A tobor directive that names a specialist. The claim check reads origin's
    queue block, so the fixture pushes like add_directive does."""
    path = repo / "docs" / "directives" / name
    body = "# Spec run\n" + section + "\n" + qb.render(qb.QueueState("Queued", "tobor")) + "\n"
    path.write_text(body, encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "directive")
    run_git(repo, "push", "-q", "origin", "main")
    return path


def _lane_install(tmp_path, monkeypatch, policy_text, cheap_model="swe-1"):
    """A fake install for lane tests: an agentflow.toml naming a state_dir (and
    optionally [dispatch] cheap_model), with policy_text as its
    backlog_policy.yaml."""
    sd = tmp_path / "state"
    sd.mkdir(exist_ok=True)
    (sd / "backlog_policy.yaml").write_text(policy_text, encoding="utf-8")
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f'[install]\nname = "test"\nstate_dir = "{sd.as_posix()}"\n'
                   + (f'[dispatch]\ncheap_model = "{cheap_model}"\n' if cheap_model else ""),
                   encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))


CHEAP_POLICY = ("authorised:\n"
                "  - kind: untested-module\n"
                "    repos: [DemoRepo]\n"
                "    max_files: 2\n"
                "    lane: cheap\n")


def test_a_cheap_policy_entry_dispatches_on_the_cheap_model(ws, tmp_path, monkeypatch):
    """`lane: cheap` on the authorising entry + `[dispatch] cheap_model` =
    `devin --model <slug>` at launch, and the queue log records the lane."""
    repo, launched = ws
    _lane_install(tmp_path, monkeypatch, CHEAP_POLICY)
    path = add_policy_directive(repo)
    out = service.approve("DemoRepo", "Auto_Thing.md", actor="backlog-policy")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert cmd[cmd.index("--model") + 1] == "swe-1"
    log = store.read_state(path).log
    assert any("Approved → In progress" in e and "lane=cheap" in e for e in log)


def test_a_cheap_dispatch_records_the_model_in_the_run_record(ws, tmp_path, monkeypatch):
    """The supervisor's run record carries the model, so a cheap run is
    identifiable after the fact, not only in the queue log."""
    repo, _ = ws
    _lane_install(tmp_path, monkeypatch, CHEAP_POLICY)
    add_policy_directive(repo)
    from devin_cli_mcp import dispatch as devin_dispatch
    seen = {}

    def fake_supervise(*a, model=None, **k):
        seen["model"] = model
        return SimpleNamespace(note=None)

    monkeypatch.setattr(devin_dispatch, "supervise_launched", fake_supervise)
    out = service.approve("DemoRepo", "Auto_Thing.md", actor="backlog-policy")
    assert out["status"] == "In progress", out
    assert seen["model"] == "swe-1"


@pytest.mark.parametrize("lane_line", ["", "    lane: strong\n"])
def test_an_entry_without_cheap_dispatches_identically_to_today(ws, tmp_path, monkeypatch,
                                                                lane_line):
    """No `lane` key or an explicit `lane: strong`: the launched command is
    byte-identical to today's and the log says lane=strong."""
    repo, launched = ws
    _lane_install(tmp_path, monkeypatch,
                  "authorised:\n  - kind: untested-module\n    repos: [DemoRepo]\n"
                  "    max_files: 2\n" + lane_line)
    path = add_policy_directive(repo)
    out = service.approve("DemoRepo", "Auto_Thing.md", actor="backlog-policy")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert "--model" not in cmd
    assert any("lane=strong" in e for e in store.read_state(path).log)


def test_a_cheap_entry_with_no_configured_model_stays_strong(ws, tmp_path, monkeypatch):
    """`lane: cheap` alone does nothing: absent `[dispatch] cheap_model`, every
    dispatch is the strong lane."""
    repo, launched = ws
    _lane_install(tmp_path, monkeypatch, CHEAP_POLICY, cheap_model="")
    path = add_policy_directive(repo)
    out = service.approve("DemoRepo", "Auto_Thing.md", actor="backlog-policy")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert "--model" not in cmd
    assert any("lane=strong" in e for e in store.read_state(path).log)


def test_a_directive_with_no_policy_row_is_always_strong(ws, tmp_path, monkeypatch):
    """The lane is a property of the authorised finding, not of whatever wrote
    the file: a hand-written directive can never request the cheap lane, even
    with a cheap entry and a configured model."""
    repo, launched = ws
    _lane_install(tmp_path, monkeypatch, CHEAP_POLICY)
    path = add_directive(repo, "Queued", "devin")            # no `| Policy |` row
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert "--model" not in cmd
    assert any("lane=strong" in e for e in store.read_state(path).log)


def test_a_cheap_entry_for_another_repo_stays_strong(ws, tmp_path, monkeypatch):
    """The entry must authorise THIS repo's finding, like entry_for requires:
    lane: cheap scoped to a different repo never leaks."""
    repo, launched = ws
    _lane_install(tmp_path, monkeypatch,
                  "authorised:\n  - kind: untested-module\n    repos: [OtherRepo]\n"
                  "    max_files: 2\n    lane: cheap\n")
    path = add_policy_directive(repo)
    out = service.approve("DemoRepo", "Auto_Thing.md", actor="backlog-policy")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert "--model" not in cmd
    assert any("lane=strong" in e for e in store.read_state(path).log)


def test_a_cheap_entry_on_a_non_devin_assignee_stays_on_the_claude_default(ws, tmp_path, monkeypatch):
    """The devin policy lane cannot leak into a claude dispatch: `lane: cheap`
    pointed at claude launches on the claude default lane, never `swe-1`."""
    repo, launched = ws
    _lane_install(tmp_path, monkeypatch, CHEAP_POLICY)
    path = add_policy_directive(repo, assigned="claude")
    out = service.approve("DemoRepo", "Auto_Thing.md", actor="backlog-policy")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert cmd[0] == "C:/bin/claude.exe"
    assert cmd[cmd.index("--model") + 1] == config.CLAUDE_LANES["sonnet"]
    assert "swe-1" not in cmd
    assert any("lane=sonnet" in e for e in store.read_state(path).log)


def test_an_unresolvable_policy_file_stays_strong(ws, tmp_path, monkeypatch):
    """A state_dir with no backlog_policy.yaml (or an unreadable one) cannot
    prove the entitlement, so the dispatch is the strong lane - fail closed."""
    repo, launched = ws
    sd = tmp_path / "state"
    sd.mkdir()
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f'[install]\nname = "test"\nstate_dir = "{sd.as_posix()}"\n'
                   '[dispatch]\ncheap_model = "swe-1"\n', encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    path = add_policy_directive(repo)
    out = service.approve("DemoRepo", "Auto_Thing.md", actor="backlog-policy")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert "--model" not in cmd
    assert any("lane=strong" in e for e in store.read_state(path).log)


def test_a_policy_kind_with_no_matching_entry_stays_strong(ws, tmp_path, monkeypatch):
    """A `| Policy |` row naming a kind the live policy no longer authorises:
    nothing to look the lane up in, so strong."""
    repo, launched = ws
    _lane_install(tmp_path, monkeypatch,
                  "authorised:\n  - kind: missing-readme\n    repos: [DemoRepo]\n"
                  "    max_files: 2\n    lane: cheap\n")
    path = add_policy_directive(repo, kind="untested-module")
    out = service.approve("DemoRepo", "Auto_Thing.md", actor="backlog-policy")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert "--model" not in cmd
    assert any("lane=strong" in e for e in store.read_state(path).log)


# --- paid default / free fallback ([dispatch] free_fallback_model) -------------
#
# A devin dispatch whose resolved model is paid and whose only hold is the
# devin budget pause retries once on the configured free slug; every other
# hold, an explicit Model row, or an unprovable fallback keeps the hold.


def _fallback_install(tmp_path, monkeypatch, fallback="free-1",
                      free_models=("free-1",), catalog=("free-1", "free-2", "paid-9"),
                      extra="", cheap=""):
    """An install whose [dispatch] names a paid default_model and (optionally)
    free_fallback_model, with [budget] devin_free_models as given and a models
    catalog snapshot listing `catalog` (None: no snapshot at all)."""
    sd = tmp_path / "state"
    sd.mkdir(exist_ok=True)
    if catalog is not None:
        (sd / "models").mkdir(exist_ok=True)
        (sd / "models" / "models_catalog.json").write_text(json.dumps({"families": [
            {"id": "fam", "variants": [{"id": m} for m in catalog]}]}), encoding="utf-8")
    dispatch = '[dispatch]\ndefault_model = "paid-9"\n'
    if fallback:
        dispatch += f'free_fallback_model = "{fallback}"\n'
    if cheap:
        dispatch += f'cheap_model = "{cheap}"\n'
    models = ", ".join(f'"{m}"' for m in free_models)
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f'[install]\nname = "test"\nstate_dir = "{sd.as_posix()}"\n'
                   + dispatch + f"[budget]\ndevin_free_models = [{models}]\n" + extra,
                   encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    # The budget pause itself is admission.hold's answer; the fallback's
    # free-check reads settings.budget through _load_settings.
    monkeypatch.setattr(service.admission, "_load_settings",
                        lambda: SimpleNamespace(
                            budget={"devin_free_models": list(free_models)}),
                        raising=False)


def _paid_pause_hold(monkeypatch, free_model="free-1"):
    """admission.hold answers the devin budget pause for every model but the
    free fallback - the shape _budget_hold returns on a paid-lane pause."""
    def fake_hold(agent, **kw):
        if kw.get("model") == free_model:
            return None
        return "devin budget paused: test cap"
    monkeypatch.setattr(service.admission, "hold", fake_hold)


def test_a_paid_default_falls_back_to_the_free_model_on_the_budget_pause(
        ws, tmp_path, monkeypatch):
    """default_model paid + budget pause + a configured free fallback = the
    launch goes out on the free slug and the queue log records the switch."""
    repo, launched = ws
    _fallback_install(tmp_path, monkeypatch)
    _paid_pause_hold(monkeypatch)
    path = add_directive(repo, "Queued", "devin")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert cmd[cmd.index("--model") + 1] == "free-1"
    log = store.read_state(path).log
    assert any("lane=free-fallback; model=free-1; paid lane paused (was paid-9)" in e
               for e in log)


def _real_budget_gate(tmp_path, monkeypatch, *, free_ok):
    """_fallback_install behind the real admission.hold and _budget_hold: only
    the saved spend picture (paid lane paused, free lane open or closed) and
    the box's own resource probes are faked."""
    from agentflow_loop import spend
    monkeypatch.setattr(service, "admission", admission)   # not conftest's stub
    _fallback_install(tmp_path, monkeypatch)
    real_seams = admission.default_seams

    def quiet_box():
        seams = real_seams()                  # budget_hold stays _budget_hold
        seams.resources_ok = lambda settings: (True, "")
        seams.free_ram = lambda: 64.0
        seams.disk_free_gb = None
        return seams

    monkeypatch.setattr(admission, "default_seams", quiet_box)
    row = {"agent": "devin", "ok": False, "reason": "weekly quota 100% used",
           "free_ok": free_ok,
           "free_reason": "" if free_ok else "max_runs_per_day reached (50/50)"}
    monkeypatch.setattr(spend, "latest", lambda settings, now=None: {"agents": [row]})


def test_the_real_budget_hold_falls_back_while_the_free_lane_is_open(
        ws, tmp_path, monkeypatch):
    """_budget_hold itself answers both checks: the paid default is paused and
    the free retry reads free_ok, so it launches (#1586)."""
    repo, launched = ws
    _real_budget_gate(tmp_path, monkeypatch, free_ok=True)
    path = add_directive(repo, "Queued", "devin")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert cmd[cmd.index("--model") + 1] == "free-1"
    assert any("lane=free-fallback; model=free-1; paid lane paused (was paid-9)" in e
               for e in store.read_state(path).log)


def test_the_real_budget_hold_keeps_the_row_when_the_free_lane_is_closed(
        ws, tmp_path, monkeypatch):
    """Free lane closed too: _budget_hold refuses the retry with free_reason,
    so the row stays Approved and nothing launches (#1586)."""
    repo, launched = ws
    _real_budget_gate(tmp_path, monkeypatch, free_ok=False)
    path = add_directive(repo, "Queued", "devin")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["error"] == (
        "held: devin budget paused: max_runs_per_day reached (50/50) "
        "(free fallback free-1; paid devin budget paused: weekly quota 100% used)"), out
    assert store.read_state(path).status == "Approved"
    assert not launched


def test_a_paid_pause_holds_when_no_free_fallback_is_configured(
        ws, tmp_path, monkeypatch):
    """Absent [dispatch] free_fallback_model the pause holds the row Approved
    exactly as before - the feature is opt-in."""
    repo, launched = ws
    _fallback_install(tmp_path, monkeypatch, fallback="")
    _paid_pause_hold(monkeypatch)
    path = add_directive(repo, "Queued", "devin")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["error"] == "held: devin budget paused: test cap"
    assert out["status"] == "Approved"
    assert store.read_state(path).status == "Approved"
    assert not launched


def test_a_fallback_slug_off_the_free_list_never_launches(
        ws, tmp_path, monkeypatch):
    """free_fallback_model naming a slug [budget] devin_free_models does not
    list is no fallback: the paid pause holds rather than substitute a paid
    model under a free name."""
    repo, launched = ws
    _fallback_install(tmp_path, monkeypatch, fallback="free-1",
                      free_models=("other-free",))
    _paid_pause_hold(monkeypatch)
    add_directive(repo, "Queued", "devin")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["error"] == "held: devin budget paused: test cap"
    assert not launched


def test_an_explicit_model_row_keeps_the_hold_on_a_paid_pause(
        ws, tmp_path, monkeypatch):
    """A directive's own `Model` row is the author's answer: paid + paused
    holds even with a free fallback configured - the row opted into paid."""
    repo, launched = ws
    _fallback_install(tmp_path, monkeypatch)
    _paid_pause_hold(monkeypatch)
    monkeypatch.setattr(service, "_launch_model",
                        lambda *a, **k: ("paid-9", "explicit"))
    add_directive(repo, "Queued", "devin")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["error"] == "held: devin budget paused: test cap"
    assert not launched


def test_a_free_resolved_model_is_never_the_fallbacks_current(
        ws, tmp_path, monkeypatch):
    """A pause on an already-free model is not the paid lane's pause: the
    helper refuses to "fall back" sideways, and the hold stands."""
    repo, launched = ws
    _fallback_install(tmp_path, monkeypatch, free_models=("free-1", "free-2"))
    _paid_pause_hold(monkeypatch, free_model="never")
    monkeypatch.setattr(service, "_launch_model",
                        lambda *a, **k: ("free-2", "default"))
    add_directive(repo, "Queued", "devin")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["error"] == "held: devin budget paused: test cap"
    assert not launched


def test_a_fallback_launch_note_scores_as_the_free_model_and_lane(
        ws, tmp_path, monkeypatch):
    """The dispatch log line of a fallback launch leads with the substitute:
    the scorecard's first-match lane= / model= read scores the free slug and
    the free-fallback lane, never the paused paid default."""
    from agentflow_loop import scorecard
    repo, launched = ws
    _fallback_install(tmp_path, monkeypatch)
    _paid_pause_hold(monkeypatch)
    path = add_directive(repo, "Queued", "devin")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    log = store.read_state(path).log
    line = next(e for e in log if "dispatched devin" in e)
    assert "lane=free-fallback; model=free-1; paid lane paused (was paid-9)" in line
    [attempt] = scorecard.attempts("DemoRepo", "Phase_1_Directive.md", log)
    assert (attempt.model, attempt.lane) == ("free-1", "free-fallback")


def test_a_fallback_slug_off_the_models_catalog_never_launches(
        ws, tmp_path, monkeypatch):
    """A free fallback the catalog snapshot does not list is checked the way
    _launch_model checks a Model row: devin would not accept it, so the paid
    pause holds and the hold names why the substitute was skipped."""
    repo, launched = ws
    _fallback_install(tmp_path, monkeypatch, catalog=("paid-9",))
    _paid_pause_hold(monkeypatch)
    path = add_directive(repo, "Queued", "devin")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["error"].startswith("held: devin budget paused: test cap (free fallback free-1 not used: ")
    assert "'free-1' is not in the models catalog snapshot" in out["error"]
    assert out["status"] == "Approved"
    assert store.read_state(path).status == "Approved"
    assert not launched


def test_a_fallback_with_no_catalog_snapshot_never_launches(
        ws, tmp_path, monkeypatch):
    """No readable snapshot means the fallback slug cannot be checked - the
    same refusal a Model row gets - and the paid pause holds."""
    repo, launched = ws
    _fallback_install(tmp_path, monkeypatch, catalog=None)
    _paid_pause_hold(monkeypatch)
    add_directive(repo, "Queued", "devin")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "free fallback free-1 not used: " in out["error"]
    assert "no models catalog snapshot" in out["error"]
    assert not launched


def test_a_lane_chosen_by_the_escalation_floor_keeps_the_hold(
        ws, tmp_path, monkeypatch):
    """A measured floor means "this family needs at least this model": a lane
    the escalation policy chose never falls back below it to the free slug,
    exactly as an explicit Model row keeps its hold."""
    from agentflow_loop import escalation
    repo, launched = ws
    _fallback_install(tmp_path, monkeypatch,
                      extra='[dispatch.escalation]\nenabled = true\n'
                            'families = ["small-fix"]\n')
    monkeypatch.setattr(escalation, "measured_floors",
                        lambda: {"small-fix": "devin:paid-9"})
    _paid_pause_hold(monkeypatch)
    path = add_directive(repo, "Queued", "devin", name="Small_Fix_X_Directive.md")
    out = service.approve("DemoRepo", "Small_Fix_X_Directive.md", actor="robert-claude")
    assert out["error"] == "held: devin budget paused: test cap"
    assert store.read_state(path).status == "Approved"
    assert not launched


def test_an_escalation_family_without_a_floor_still_falls_back(
        ws, tmp_path, monkeypatch):
    """The exemption is for a lane the policy chose: an allowlisted family with
    no measured floor (require_floor on) resolves to the install default as
    before, and that paid default still degrades to the free fallback."""
    from agentflow_loop import escalation
    repo, launched = ws
    _fallback_install(tmp_path, monkeypatch,
                      extra='[dispatch.escalation]\nenabled = true\n'
                            'families = ["small-fix"]\n')
    monkeypatch.setattr(escalation, "measured_floors", lambda: {})
    _paid_pause_hold(monkeypatch)
    add_directive(repo, "Queued", "devin", name="Small_Fix_X_Directive.md")
    out = service.approve("DemoRepo", "Small_Fix_X_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert cmd[cmd.index("--model") + 1] == "free-1"


def test_a_non_budget_hold_never_retries_on_the_fallback(
        ws, tmp_path, monkeypatch):
    """Only the devin budget pause degrades to the free lane: any other hold
    (here a slot gate) is answered once and stands, with no free retry."""
    repo, launched = ws
    _fallback_install(tmp_path, monkeypatch)
    calls = []

    def fake_hold(agent, **kw):
        calls.append(kw.get("model"))
        return "max_concurrent_agents reached (1/1)"
    monkeypatch.setattr(service.admission, "hold", fake_hold)
    add_directive(repo, "Queued", "devin")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["error"] == "held: max_concurrent_agents reached (1/1)"
    assert out["status"] == "Approved"
    assert "free-1" not in calls
    assert not launched


def test_a_fallback_held_by_another_gate_keeps_the_hold_and_names_it(
        ws, tmp_path, monkeypatch):
    """The free retry itself held (a slot gate on the free model): the row
    stays Approved, nothing launches, the hold leads with that gate's reason
    and still mentions the paid pause, and admission.hold runs at most twice."""
    repo, launched = ws
    _fallback_install(tmp_path, monkeypatch)
    calls = []

    def fake_hold(agent, **kw):
        calls.append(kw.get("model"))
        if kw.get("model") == "free-1":
            return "max_concurrent_agents reached (1/1)"
        return "devin budget paused: test cap"
    monkeypatch.setattr(service.admission, "hold", fake_hold)
    path = add_directive(repo, "Queued", "devin")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["error"].startswith("held: max_concurrent_agents reached (1/1)"), out
    assert "devin budget paused: test cap" in out["error"]
    assert "free fallback free-1" in out["error"]
    assert out["status"] == "Approved"
    assert store.read_state(path).status == "Approved"
    assert not launched
    assert calls == ["paid-9", "free-1"]


def test_admission_hold_runs_at_most_twice_on_a_successful_fallback(
        ws, tmp_path, monkeypatch):
    """One paid check, one free retry - the fallback never loops."""
    repo, launched = ws
    _fallback_install(tmp_path, monkeypatch)
    calls = []

    def fake_hold(agent, **kw):
        calls.append(kw.get("model"))
        return None if kw.get("model") == "free-1" else "devin budget paused: test cap"
    monkeypatch.setattr(service.admission, "hold", fake_hold)
    add_directive(repo, "Queued", "devin")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert len(calls) <= 2
    assert calls == ["paid-9", "free-1"]


def test_a_rowless_strong_dispatch_never_falls_back(ws, tmp_path, monkeypatch):
    """No Model row and no default_model resolves to strong (empty model, the
    account default): the pause holds - strong is also where an Escalated bump
    lands, and that is never quietly downgraded."""
    repo, launched = ws
    _fallback_install(tmp_path, monkeypatch)
    _paid_pause_hold(monkeypatch)
    monkeypatch.setattr(service, "_launch_model", lambda *a, **k: ("", "strong"))
    add_directive(repo, "Queued", "devin")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["error"] == "held: devin budget paused: test cap"
    assert not launched


def _backlog_lane(tmp_path, lane):
    """A backlog_policy.yaml beside _fallback_install's state, authorising
    add_policy_directive's kind on `lane`."""
    (tmp_path / "state" / "backlog_policy.yaml").write_text(
        "authorised:\n  - kind: untested-module\n    repos: [DemoRepo]\n"
        f"    max_files: 2\n    lane: {lane}\n", encoding="utf-8")


def test_a_backlog_policy_slug_keeps_the_hold_on_a_paid_pause(
        ws, tmp_path, monkeypatch):
    """`lane: <slug>` on the authorising entry names the model as a Model row
    does: paid + paused holds even with a free fallback configured (#1585)."""
    repo, launched = ws
    _fallback_install(tmp_path, monkeypatch,
                      catalog=("free-1", "paid-7", "paid-9"))
    _backlog_lane(tmp_path, "paid-7")
    _paid_pause_hold(monkeypatch)
    path = add_policy_directive(repo)
    out = service.approve("DemoRepo", "Auto_Thing.md", actor="backlog-policy")
    assert out["error"] == "held: devin budget paused: test cap", out
    assert store.read_state(path).status == "Approved"
    assert not launched


def test_a_backlog_policy_cheap_lane_still_falls_back(ws, tmp_path, monkeypatch):
    """`lane: cheap` asks for the cheap role, not a particular model, so a paid
    cheap_model still degrades to the free fallback on the pause."""
    repo, launched = ws
    _fallback_install(tmp_path, monkeypatch,
                      catalog=("free-1", "paid-7", "paid-9"), cheap="paid-7")
    _backlog_lane(tmp_path, "cheap")
    _paid_pause_hold(monkeypatch)
    path = add_policy_directive(repo)
    out = service.approve("DemoRepo", "Auto_Thing.md", actor="backlog-policy")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert cmd[cmd.index("--model") + 1] == "free-1"
    log = store.read_state(path).log
    assert any("lane=free-fallback; model=free-1; paid lane paused (was paid-7)" in e
               for e in log)


def test_tobor_with_a_specialist_section_routes_to_the_lane(ws, monkeypatch):
    """`assigned_to: tobor` + `## Specialist` hands the dispatch to
    agentflow_agents.queued — no CLI process is ever spawned."""
    repo, launched = ws
    add_specialist_directive(repo)
    from agentflow_agents import queued as agents_queued
    seen = {}
    monkeypatch.setattr(
        agents_queued, "dispatch",
        lambda info, state: seen.update(file=info.path.name, status=state.status)
        or {"status": "Review", "branch": "directive/demo", "note_path": "docs/notes/n.md"})
    out = service.approve("DemoRepo", "Spec_Run.md", actor="robert-claude")
    assert out["status"] == "Review"
    assert seen == {"file": "Spec_Run.md", "status": "Approved"}
    assert launched == []


def test_tobor_without_a_specialist_section_uses_the_openclaw_cli(ws, monkeypatch):
    repo, launched = ws
    add_directive(repo, "Queued", "tobor", name="Plain_Run.md")
    from agentflow_agents import queued as agents_queued
    monkeypatch.setattr(agents_queued, "dispatch", lambda info, state: None)
    out = service.approve("DemoRepo", "Plain_Run.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    cmd, _ = launched[0]
    assert cmd[0] == "C:/bin/tobor.exe" and "agent" in cmd


def test_tobor_specialist_falls_back_to_openclaw_when_the_package_is_absent(ws, monkeypatch):
    """An install without packages/agents keeps the legacy tobor path even when a
    directive names a specialist."""
    repo, launched = ws
    add_specialist_directive(repo)
    import sys
    import agentflow_agents
    monkeypatch.delattr(agentflow_agents, "queued", raising=False)
    monkeypatch.setitem(sys.modules, "agentflow_agents.queued", None)
    out = service.approve("DemoRepo", "Spec_Run.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert len(launched) == 1


def test_phase_row_survives_a_set_status_rewrite(ws):
    repo, _ = ws
    path = repo / "docs" / "directives" / "Phase_2_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState("Draft", "devin", phase="033")) + "\n",
                    encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "directive")
    out = service.set_status("DemoRepo", "Phase_2_Directive.md", "Queued", "Draft", actor="devin")
    assert out["status"] == "Queued"
    assert store.read_state(path).phase == "033"


def test_claude_cloud_is_approved_but_never_dispatched(ws):
    # The cloud works from a GitHub clone; no runner can launch it. Approving its row
    # is Robert's decision as for anyone, and dispatches nothing - like robert.
    repo, launched = ws
    path = add_directive(repo, "Queued", "claude-cloud")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "Approved" and "nothing dispatched" in out["note"]
    assert store.read_state(path).status == "Approved"
    assert launched == []
    # redispatch (and so the tick, dispatch_directive) refuses plainly, and still launches nothing
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "claims its own work" in out["error"]
    assert store.read_state(path).status == "Approved"
    assert launched == []
    # ...and the cloud starts it itself, which the state machine refused before.
    state = store.update_status(path, repo, "In progress", "Approved", "claude-cloud",
                                branch="directive/demo-cloud")
    assert state.status == "In progress" and state.assigned_to == "claude-cloud"


def test_claude_cloud_gets_no_protected_repo_exemption(ws, monkeypatch):
    repo, launched = ws
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset({"DemoRepo"}))
    path = add_directive(repo, "Queued", "claude-cloud")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "protected" in out["error"]
    assert store.read_state(path).status == "Queued"
    assert launched == []


def test_mark_done_accepts_work_merged_only_into_a_peer_remote_main(ws, monkeypatch, tmp_path):
    """Multi_Remote_Checks: the peer merged the branch on ITS remote after this
    checkout last fetched it; mark_done fetches every configured remote first."""
    repo, _ = ws
    root = repo.parent.parent
    bare = root / "upstream.git"
    run_git(root, "init", "-q", "--bare", "-b", "main", str(bare))
    run_git(repo, "remote", "add", "upstream", str(bare))
    run_git(repo, "push", "-q", "upstream", "main")
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f'[pulse]\npush_remotes = ["{bare.as_posix()}"]\n', encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "push", "-q", "upstream", "directive/demo")
    peer = root / "peer"
    run_git(root, "clone", "-q", str(bare), str(peer))
    run_git(peer, "-c", "user.name=p", "-c", "user.email=p@e", "merge", "-q", "--no-ff",
            "-m", "Merge directive/demo", "origin/directive/demo")
    run_git(peer, "push", "-q", "origin", "main")                      # merged on upstream only
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState("Review", "claude", "directive/demo")) + "\n",
                    encoding="utf-8")
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out.get("status") == "Done", out


def test_mark_done_ignores_a_stale_mirror_when_canonical_disagrees(ws, monkeypatch, tmp_path):
    """Canonical_Remote item (c), end to end. origin carries the branch's early
    tip merged into its main; upstream - the canonical account's remote -
    carries the real tip still unmerged. mark_done must refuse on canonical's
    evidence, and Small_Fixes_4's merge_divergence net is never consulted: with
    canonical set, the cross-remote vote has nothing to disagree about."""
    repo, _ = ws
    root = repo.parent.parent
    canon_bare = root / "rfd62794" / "DemoRepo.git"
    canon_bare.parent.mkdir(parents=True, exist_ok=True)
    run_git(root, "init", "-q", "--bare", "-b", "main", str(canon_bare))
    run_git(repo, "remote", "add", "upstream", str(canon_bare))
    run_git(repo, "push", "-q", "upstream", "main")
    calls = []
    real_divergence = store.merge_divergence
    monkeypatch.setattr(store, "merge_divergence",
                        lambda *a, **k: calls.append(1) or ("origin", "0" * 40),
                        raising=False)
    path = _directive_on_branch(repo, "Review", merged=True)   # v1 merged into origin/main
    run_git(repo, "push", "-q", "origin", "directive/demo")    # mirror's copy: v1
    run_git(repo, "checkout", "-q", "directive/demo")
    (repo / "w2.txt").write_text("y\n", encoding="utf-8")
    run_git(repo, "add", "w2.txt")
    run_git(repo, "commit", "-q", "-m", "superseding work")
    run_git(repo, "push", "-q", "upstream", "directive/demo")  # canonical: v2, unmerged
    run_git(repo, "checkout", "-q", "main")

    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "not merged" in out["error"], out
    assert "upstream/main" in out["error"]
    assert store.read_state(path).status == "Review"
    assert calls == []                                          # the safety net never ran

    # Without canonical the same fixture is Small_Fixes_4 (g)'s case: the
    # multi-remote vote accepts the mirror's stale tip, and the divergence net
    # - the real function now - refuses on upstream's unmerged copy.
    monkeypatch.setattr(store, "merge_divergence", real_divergence)
    monkeypatch.setattr(config, "canonical_remote_name", lambda *a, **k: None)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert calls == []                                          # still the real function's
    assert "diverges across remotes" in out["error"], out       # own answer, not the stub
    sha = run_git(repo, "rev-parse", "--short",
                  "refs/remotes/upstream/directive/demo").strip()
    assert "upstream" in out["error"] and sha in out["error"]
    assert store.read_state(path).status == "Review"


def test_mark_done_refuses_on_cross_remote_divergence(ws, tmp_path):
    """The Merge_Sweep_Pulse false-Done, end to end with no canonical remote:
    origin's copy of the branch is an early tip already merged into main while
    upstream's carries the real, unmerged work. The stale copy's vote used to
    pass - now the refusal names the diverging remote and its sha."""
    repo, _ = ws
    root = repo.parent.parent
    bare = root / "upstream.git"
    run_git(root, "init", "-q", "--bare", "-b", "main", str(bare))
    run_git(repo, "remote", "add", "upstream", str(bare))
    path = _directive_on_branch(repo, "Review", merged=True)   # v1 merged into main
    run_git(repo, "push", "-q", "origin", "directive/demo")    # origin's copy: v1
    run_git(repo, "push", "-q", "upstream", "main")
    run_git(repo, "push", "-q", "upstream", "directive/demo")  # upstream's copy: v1
    # The real work lands after the merge and only ever reaches upstream.
    run_git(repo, "checkout", "-q", "directive/demo")
    (repo / "w2.txt").write_text("y\n", encoding="utf-8")
    run_git(repo, "add", "w2.txt")
    run_git(repo, "commit", "-q", "-m", "superseding work")
    run_git(repo, "push", "-q", "upstream", "directive/demo")  # upstream: v2, unmerged
    run_git(repo, "checkout", "-q", "main")
    sha = run_git(repo, "rev-parse", "--short",
                  "refs/remotes/upstream/directive/demo").strip()
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "diverges across remotes" in out["error"], out
    assert "upstream" in out["error"] and sha in out["error"]
    assert store.read_state(path).status == "Review"           # refused before Done


def test_mark_done_refuses_when_the_recorded_head_commit_never_merged(ws):
    """The Head commit row is the remote tip the -> Review write verified; a
    recorded tip that is not an ancestor of the base's targets while the branch
    reads merged is the same drift, measured by sha instead of remote name."""
    repo, _ = ws
    _directive_on_branch(repo, "Review", merged=True)
    run_git(repo, "push", "-q", "origin", "directive/demo")
    run_git(repo, "checkout", "-q", "directive/demo")
    (repo / "w2.txt").write_text("y\n", encoding="utf-8")
    run_git(repo, "add", "w2.txt")
    run_git(repo, "commit", "-q", "-m", "later work")
    late_tip = run_git(repo, "rev-parse", "HEAD").strip()      # never pushed, never merged
    run_git(repo, "checkout", "-q", "main")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/demo", head_commit=late_tip)) + "\n",
        encoding="utf-8")
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "recorded Head commit" in out["error"] and late_tip in out["error"], out
    assert store.read_state(path).status == "Review"


# --- the recorded head on a remote this checkout cannot see ----------------------
#
# 2026-10-01: an org-copy publish path fast-forwarded the remote twin's
# directive/* ref to a main commit while the real head was pushed only to
# rfd62794. A checkout whose remotes cannot reach that account must refuse
# naming the account - the Head commit is unfetched, never unmerged - and a
# checkout that can reach it judges the recorded head, not the stale ref.


def _peer_head(tmp_path, repo):
    """Work the fixture checkout cannot see, pushed only to a second bare:
    returns (head sha, peer account path, peer bare)."""
    peer = tmp_path / "peer.git"
    run_git(tmp_path, "init", "-q", "--bare", "-b", "main", str(peer))
    other = tmp_path / "other"
    run_git(tmp_path, "clone", "-q", str(tmp_path / "origin.git"), str(other))
    (other / "w.txt").write_text("real work\n", encoding="utf-8")
    run_git(other, "add", ".")
    run_git(other, "commit", "-q", "-m", "work pushed only to the peer")
    run_git(other, "remote", "add", "peer", str(peer))
    # A branch, not the peer's main: is_commit_merged votes across every
    # remote's `main` tracking ref, so work on peer/main would read merged.
    run_git(other, "push", "-q", "peer", "main:refs/heads/work")
    head = run_git(other, "rev-parse", "HEAD").strip()
    return head, head_resolve.account_path(str(peer)), peer


def _review_row_with_head(repo, base, head, head_remote=None):
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/demo", base_commit=base,
        head_commit=head, head_remote=head_remote)) + "\n", encoding="utf-8")
    return path


def test_mark_done_refuses_an_unfetched_head_naming_its_account(ws, tmp_path):
    """A Head commit only on remote B, with A's ref at a main commit, while the
    checkout has only A: refuse with the 'only on <account>' message - never
    'never diverged' (the ref's tip is a publish path's stale pointer)."""
    repo, _ = ws
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "branch", "directive/demo", base)
    run_git(repo, "push", "-q", "origin", "directive/demo")
    head, account, _ = _peer_head(tmp_path, repo)
    path = _review_row_with_head(repo, base, head, account)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert f"only on {account}" in out["error"], out
    assert "fetch it" in out["error"], out
    assert "never diverged" not in out["error"], out
    assert store.read_state(path).status == "Review"


def test_mark_done_judges_the_fetched_head_not_the_ref_at_main(ws, tmp_path):
    """Same shape with the account reachable: the row is judged on the recorded
    Head commit - not merged when the recorded tip is not an ancestor."""
    repo, _ = ws
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "branch", "directive/demo", base)
    run_git(repo, "push", "-q", "origin", "directive/demo")
    head, account, peer = _peer_head(tmp_path, repo)
    run_git(repo, "remote", "add", "peer", str(peer))
    path = _review_row_with_head(repo, base, head, account)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "recorded Head commit" in out["error"] and head in out["error"], out
    assert "never diverged" not in out["error"], out
    assert store.read_state(path).status == "Review"


def test_mark_done_accepts_a_merged_head_behind_a_ref_at_main(ws, tmp_path):
    """The same row lands Done once the recorded head is an ancestor of the
    target - the ref at a main commit stops mattering entirely."""
    repo, _ = ws
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "branch", "directive/demo", base)
    run_git(repo, "push", "-q", "origin", "directive/demo")
    head, account, peer = _peer_head(tmp_path, repo)
    run_git(repo, "remote", "add", "peer", str(peer))
    # The recorded work lands on main.
    run_git(repo, "fetch", "-q", "peer")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge peer work", head)
    run_git(repo, "push", "-q", "origin", "main")
    path = _review_row_with_head(repo, base, head, account)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "Done", out


def test_mark_done_without_a_head_commit_keeps_the_never_diverged_message(ws):
    """A row with no Head commit judges the ref alone, exactly as before the
    field existed."""
    repo, _ = ws
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "branch", "directive/demo", base)
    run_git(repo, "push", "-q", "origin", "directive/demo")
    _review_row_with_head(repo, base, head=None)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "never diverged" in out["error"], out


def test_review_transition_records_the_head_remote_account(ws):
    """The -> Review write stores the answering remote's account/repo path
    beside Head commit - never the local remote name, which means a different
    account on every install."""
    repo, _ = ws
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "w")
    run_git(repo, "push", "-q", "origin", "directive/demo")
    run_git(repo, "checkout", "-q", "main")
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState("In progress", "claude")) + "\n",
                    encoding="utf-8")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Review", "In progress",
                             actor="devin", branch="directive/demo")
    assert out["status"] == "Review", out
    state = store.read_state(path)
    url = run_git(repo, "remote", "get-url", "origin").strip()
    assert state.head_remote == head_resolve.account_path(url)
    assert state.head_remote != "origin"


def test_update_status_done_gate_refuses_an_unfetched_head(ws, tmp_path):
    """update_status's own Done gate - the path every writer funnels through -
    fails closed on a sha no local remote can reach."""
    repo, _ = ws
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "branch", "directive/demo", base)
    run_git(repo, "push", "-q", "origin", "directive/demo")
    head, account, _ = _peer_head(tmp_path, repo)
    path = _review_row_with_head(repo, base, head, account)
    with pytest.raises(store.StoreError) as exc:
        store.update_status(path, repo, "Done", "Review", "robert-claude")
    assert f"only on {account}" in str(exc.value), exc.value
    assert store.read_state(path).status == "Review"


# --- the approve-time live peer check ---------------------------------------------
#
# The git-remote vote only sees what a peer pushed; a claim still uncommitted on
# the peer (the 2026-09-23 Copier orphan) shows up only in its /head view.


def head_doc(**kw):
    doc = {"install": "tower-b", "updated_at": "t",
           "runs": {"agentflow": [], "other_count": 0}, "recent_events": []}
    doc.update(kw)
    return doc


def peered(monkeypatch, doc, install="tower-b"):
    asked = []
    monkeypatch.setattr(relay, "peer_views",
                        lambda *a, **kw: asked.append(1) or ({install: doc}, []))
    return asked


def peer_claim(**kw):
    event = {"kind": "status_changed", "install": "tower-b", "repo": "DemoRepo",
             "directive": "Phase_1_Directive.md", "from": "Approved", "to": "In progress",
             "actor": "robert-claude-tower", "received_at": "2999-01-01T00:00:00"}
    event.update(kw)
    return event


def test_approve_refuses_when_the_peer_reports_a_live_run(ws, monkeypatch):
    repo, launched = ws
    path = add_directive(repo, "Queued", "claude")
    peered(monkeypatch, head_doc(runs={"agentflow": [
        {"repo": "DemoRepo", "file": "Phase_1_Directive.md", "pid": 4242}]}))
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "live run" in out["error"] and "tower-b" in out["error"] and "4242" in out["error"]
    assert store.read_state(path).status == "Queued"      # refused before any write
    assert not launched


def test_approve_refuses_a_directive_the_peer_just_claimed(ws, monkeypatch):
    repo, launched = ws
    path = add_directive(repo, "Queued", "claude")
    peered(monkeypatch, head_doc(recent_events=[peer_claim()]))
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "tower-b" in out["error"] and "newer" in out["error"]
    assert "Approved -> In progress" in out["error"]      # the peer's view, verbatim
    assert store.read_state(path).status == "Queued"
    assert not launched


def test_an_event_older_than_the_local_block_does_not_block(ws, monkeypatch):
    repo, launched = ws
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# Phase 1\n\n" + qb.render(qb.QueueState(
        "Queued", "claude", log=("2026-09-23 10:00 · robert-claude · none → Queued",))) + "\n",
        encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "directive")
    run_git(repo, "push", "-q", "origin", "main")
    peered(monkeypatch, head_doc(recent_events=[peer_claim(
        **{"from": "Draft", "to": "Queued", "received_at": "2026-09-23T09:59:00"})]))
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert launched


def test_our_own_events_echoed_back_do_not_block(ws, monkeypatch):
    repo, launched = ws
    add_directive(repo, "Queued", "claude")
    monkeypatch.setattr(config, "install_name", lambda env=None: "personal-laptop")
    peered(monkeypatch, head_doc(recent_events=[peer_claim(install="personal-laptop")]))
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out


def test_peer_runs_and_events_about_other_directives_do_not_block(ws, monkeypatch):
    repo, launched = ws
    add_directive(repo, "Queued", "claude")
    peered(monkeypatch, head_doc(
        runs={"agentflow": [{"repo": "DemoRepo", "file": "Other_Directive.md", "pid": 1},
                            {"repo": "OtherRepo", "file": "Phase_1_Directive.md", "pid": 2}]},
        recent_events=[peer_claim(directive="Other_Directive.md"),
                       peer_claim(repo="OtherRepo")]))
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out


def test_an_unreachable_peer_proceeds_on_the_git_vote_alone(ws, monkeypatch, capsys):
    repo, launched = ws
    add_directive(repo, "Queued", "claude")
    monkeypatch.setattr(relay, "peer_views", lambda *a, **kw: ({}, ["tower-b"]))
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert launched
    err = [ln for ln in capsys.readouterr().err.splitlines() if "tower-b" in ln]
    assert len(err) == 1                                  # one line, then proceeds


def test_a_peer_check_that_raises_still_proceeds(ws, monkeypatch):
    repo, launched = ws
    add_directive(repo, "Queued", "claude")
    monkeypatch.setattr(relay, "peer_views",
                        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out


def test_without_fastpath_config_approve_asks_no_peer_and_dispatches(ws):
    """The conftest scrubs AGENTFLOW_CONFIG: no peers, so today's behavior exactly."""
    repo, launched = ws
    add_directive(repo, "Queued", "claude")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out


def test_approve_asks_the_peer_once_not_again_in_dispatch(ws, monkeypatch):
    repo, _ = ws
    add_directive(repo, "Queued", "claude")
    asked = peered(monkeypatch, head_doc())
    service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert len(asked) == 1


def test_redispatch_also_refuses_on_a_peers_live_run(ws, monkeypatch):
    repo, launched = ws
    path = add_directive(repo, "Approved", "claude")
    peered(monkeypatch, head_doc(runs={"agentflow": [
        {"repo": "DemoRepo", "file": "Phase_1_Directive.md", "pid": 4242}]}))
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "live run" in out["error"]
    assert store.read_state(path).status == "Approved" and not launched


def _with_steps(path, steps):
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("# Phase 1\n", "# Phase 1\n\n" + steps + "\n", 1),
                    encoding="utf-8")
    run_git(path.parent.parent.parent, "commit", "-qam", "steps")
    run_git(path.parent.parent.parent, "push", "-q", "origin", "main")


def test_approve_refuses_a_devin_directive_whose_steps_need_a_forbidden_git_verb(ws):
    repo, launched = ws
    path = add_directive(repo, "Queued", "devin")
    _with_steps(path, "```\ngit cherry-pick 7c4a7196\n```")
    out = service.approve("DemoRepo", path.name, actor="robert-claude")
    assert "git cherry-pick 7c4a7196" in out.get("error", ""), out
    assert "Sandbox needs" in out["error"]
    assert store.read_state(path).status == "Queued" and launched == []


def test_the_git_gate_is_devin_only(ws):
    repo, launched = ws
    path = add_directive(repo, "Queued", "claude")
    _with_steps(path, "```\ngit cherry-pick 7c4a7196\n```")
    out = service.approve("DemoRepo", path.name, actor="robert-claude")
    assert out["status"] == "In progress", out


def test_approve_refuses_a_devin_directive_with_a_non_git_ungranted_command(ws):
    repo, launched = ws
    path = add_directive(repo, "Queued", "devin")
    _with_steps(path, "Run `python -c \"import pandas\"`.\n")
    out = service.approve("DemoRepo", path.name, actor="robert-claude")
    assert "python -c" in out.get("error", ""), out
    assert "Sandbox needs" in out["error"]
    assert store.read_state(path).status == "Queued" and launched == []


def test_approve_allows_the_new_uv_run_no_sync_python_version_probe(ws):
    repo, launched = ws
    path = add_directive(repo, "Queued", "devin")
    _with_steps(path, "Run `uv run --no-sync python --version`.\n")
    out = service.approve("DemoRepo", path.name, actor="robert-claude")
    assert out["status"] == "In progress", out
    assert "error" not in out


# --- the same-install advisory claim (/claim on the 'self' peer) ---------------------
#
# Claude and Devin on one machine share this MCP; the lease over the local
# fast-path endpoint is what keeps them from stepping on each other between
# fetches. relay.claim is faked here; relay.announce is captured so the
# claim_taken / claim_refused emit is asserted without a tailnet probe.


def local_claim(monkeypatch, out):
    """relay.claim's canned answer; returns the list of announce() calls."""
    monkeypatch.setattr(relay, "claim", lambda *a, **kw: out)
    sent = []
    monkeypatch.setattr(relay, "announce",
                        lambda kind, payload, **kw: sent.append((kind, payload)))
    return sent


def test_approve_refuses_on_a_foreign_local_claim(ws, monkeypatch):
    repo, launched = ws
    path = add_directive(repo, "Queued", "claude")
    sent = local_claim(monkeypatch, {"status": 409, "body": {
        "holder": "devin", "key": "Phase_1_Directive.md", "age_s": 42}})
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "devin" in out["error"] and "42" in out["error"], out
    assert store.read_state(path).status == "Queued" and not launched
    assert sent == [("claim_refused", {"repo": "DemoRepo",
                                      "directive": "Phase_1_Directive.md",
                                      "actor": "robert-claude",
                                      "holder": "devin"})]


def test_approve_takes_the_lease_and_announces_claim_taken(ws, monkeypatch):
    repo, launched = ws
    add_directive(repo, "Queued", "claude")
    sent = local_claim(monkeypatch, {"status": 201, "body": {
        "holder": "robert-claude", "ttl_s": 300, "expires_at": 1300.0}})
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert launched
    kinds = [kind for kind, _ in sent]
    assert "claim_taken" in kinds
    [payload] = [p for k, p in sent if k == "claim_taken"]
    assert payload["directive"] == "Phase_1_Directive.md"
    assert payload["actor"] == "robert-claude"


def test_approve_proceeds_when_the_claim_endpoint_is_down(ws, monkeypatch, capsys):
    """Fail-open, same posture as every other fast-path call: unreachable and
    unconfigured both mean exactly today's behavior plus one log line."""
    repo, launched = ws
    add_directive(repo, "Queued", "claude")
    sent = local_claim(monkeypatch, {"unreachable": True, "error": "timed out"})
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert launched
    # the writes still announce (status_changed x2; a main_advanced emit may
    # ride along); no claim event is emitted
    kinds = [k for k, _ in sent]
    assert kinds.count("status_changed") == 2
    assert not [k for k in kinds if k.startswith("claim_")]
    assert "claim" in capsys.readouterr().err


def test_redispatch_refuses_on_a_foreign_local_claim(ws, monkeypatch):
    repo, launched = ws
    path = add_directive(repo, "Approved", "claude")
    local_claim(monkeypatch, {"status": 409, "body": {"holder": "devin", "age_s": 5}})
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "devin" in out["error"]
    assert store.read_state(path).status == "Approved" and not launched


def test_redispatch_proceeds_when_the_claim_endpoint_is_down(ws, monkeypatch):
    repo, launched = ws
    add_directive(repo, "Approved", "claude")
    local_claim(monkeypatch, {"unconfigured": True, "error": "no token"})
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert launched


def test_mark_done_refuses_on_a_foreign_local_claim(ws, monkeypatch):
    repo, _ = ws
    path = _directive_on_branch(repo, "Review", merged=True)
    local_claim(monkeypatch, {"status": 409, "body": {"holder": "devin", "age_s": 9}})
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "devin" in out["error"]
    assert store.read_state(path).status == "Review"


def test_mark_done_proceeds_when_the_claim_endpoint_is_down(ws, monkeypatch):
    repo, _ = ws
    path = _directive_on_branch(repo, "Review", merged=True)
    local_claim(monkeypatch, {"unreachable": True, "error": "refused"})
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out.get("status") == "Done", out
    assert store.read_state(path).status == "Done"


def test_mark_done_accepts_merge_committed_branch_with_moved_base(ws):
    """A branch whose work was merged via merge commit, but was then requeued
    with a newer base that already contains the branch tip. This is the live
    case: RFD_Memory_MCP MemoryCountDiscrepancy. The tip is an ancestor of
    the base but NOT on the first-parent chain (merged via merge commit, not
    fast-forward), so mark_done should accept it."""
    repo, _ = ws
    # Create the first commit (base for the branch)
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    run_git(repo, "add", "a.txt")
    run_git(repo, "commit", "-q", "-m", "a")
    run_git(repo, "push", "-q", "origin", "main")

    # Create and work on the branch
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "b.txt").write_text("b\n", encoding="utf-8")
    run_git(repo, "add", "b.txt")
    run_git(repo, "commit", "-q", "-m", "b")
    branch_tip = run_git(repo, "rev-parse", "directive/demo").strip()

    # Merge the branch via --no-ff (creating a merge commit)
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "Merge branch 'directive/demo'", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")

    # Record the merge commit's base
    old_base = run_git(repo, "rev-parse", "main").strip()

    # Simulate moving the base after the merge by creating a new commit on main
    (repo / "c.txt").write_text("c\n", encoding="utf-8")
    run_git(repo, "add", "c.txt")
    run_git(repo, "commit", "-q", "-m", "c (after merge)")
    run_git(repo, "push", "-q", "origin", "main")

    # Now the branch_tip is an ancestor of main, but NOT on the first-parent chain
    # (it came via a merge commit). The row's base_commit was set to old_base when
    # the directive was marked Review, but now we requeue with the newer base.
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/demo", base_commit=run_git(repo, "rev-parse", "main").strip())) + "\n",
        encoding="utf-8")

    # Mark done should accept this with the note about merge commit
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out.get("status") == "Done", out
    # Check that the note was recorded in the log
    state = store.read_state(path)
    assert state.status == "Done"
    log_text = " ".join(state.log) if state.log else ""
    assert "work merged via merge commit" in log_text, f"Log: {log_text}"


def test_mark_done_refuses_never_diverged_branch_with_clearer_message(ws):
    """A branch whose tip is on the first-parent chain of main (i.e., it never
    diverged from main, just had a commit added to main after it was supposed
    to be a branch). The tip is an ancestor but IS on the first-parent chain,
    indicating no real work happened. Should refuse with the clearer message."""
    repo, _ = ws
    # Create initial commit
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    run_git(repo, "add", "a.txt")
    run_git(repo, "commit", "-q", "-m", "a")

    # Create a branch at this point
    run_git(repo, "checkout", "-q", "-b", "directive/demo")

    # Don't add any commits on the branch; instead add commits to main
    run_git(repo, "checkout", "-q", "main")
    (repo / "b.txt").write_text("b\n", encoding="utf-8")
    run_git(repo, "add", "b.txt")
    run_git(repo, "commit", "-q", "-m", "b")
    run_git(repo, "push", "-q", "origin", "main")

    # The branch tip is now on main's first-parent chain (it never diverged)
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# P\n\n" + qb.render(qb.QueueState("Review", "claude", "directive/demo")) + "\n",
                    encoding="utf-8")

    # Mark done should refuse with the clearer message
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "never diverged from main" in out.get("error", ""), out
    assert "tip is a main commit" in out.get("error", ""), out
    assert store.read_state(path).status == "Review"


# ------------------------------------------------------- the directive lint gate
#
# The conftest stub (_no_directive_lint_gate) keeps the gate off every fixture
# above — those tests never promised their minimal bodies would lint clean.
# These tests restore the real _lint_error and exercise the gate itself.
# (A directive whose `| Status |` row is malformed never reaches this gate at
# all: `state.status != "Queued"` returns early — the lint error for it is what
# `agentflow lint` and doctor surface. The gate proves itself on a Queued
# directive carrying an error-level finding.)

_REAL_LINT_ERROR = service._lint_error


# Error-level finding that robert-assigned rows are NOT exempt from (#680 exempts
# only verification-missing for human-only rows).
_MISSING_PATH = "\nThis edits `docs/directives/no_such_file.md`.\n"


def _lint_body(queued_to="robert", verification=True, extra=""):
    """A Queued directive that is lint-clean apart from what a test removes."""
    body = "# Lint gate fixture\n\n"
    if verification:
        body += "## Verification\n\nuv run pytest -q\n\n"
    return body + qb.render(qb.QueueState("Queued", queued_to)) + "\n" + extra


def _add_lint_directive(repo, body, name="Lint_Gate_Directive.md"):
    path = repo / "docs" / "directives" / name
    path.write_text(body, encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "directive")
    run_git(repo, "push", "-q", "origin", "main")
    return path


def test_approve_refuses_a_directive_with_a_lint_error(ws, monkeypatch):
    """A cited path missing from the base is an error-level finding (robert-assigned rows
    are exempt only from verification-missing, #680): the approval refuses,
    the directive stays Queued, and nothing is written to its status log."""
    repo, launched = ws
    monkeypatch.setattr(service, "_lint_error", _REAL_LINT_ERROR)
    path = _add_lint_directive(repo, _lint_body(extra=_MISSING_PATH))
    out = service.approve("DemoRepo", "Lint_Gate_Directive.md", actor="robert-claude")
    assert "directive lint failed" in out["error"], out
    assert "dispatch-path-missing" in out["error"]
    assert store.read_state(path).status == "Queued"
    assert launched == []


def test_approve_with_a_lint_override_proceeds_and_logs_the_reason(ws, monkeypatch):
    """The override is a reason string, threaded into the status-log note the
    same way held_note already is — visible in the log forever, never silent."""
    repo, launched = ws
    monkeypatch.setattr(service, "_lint_error", _REAL_LINT_ERROR)
    path = _add_lint_directive(repo, _lint_body(extra=_MISSING_PATH))
    out = service.approve("DemoRepo", "Lint_Gate_Directive.md", actor="robert-claude",
                          lint_override="Robert reviewed by hand")
    assert out["status"] == "Approved", out
    assert "nothing dispatched" in out["note"]
    assert "lint override: Robert reviewed by hand" in store.read_state(path).log[-1]


def test_approve_a_lint_clean_directive_dispatches_as_before(ws, monkeypatch):
    """Regression: a directive with no error-level findings takes the exact same
    path it always did — warnings (missing Model row, missing sections) do not
    gate."""
    repo, launched = ws
    monkeypatch.setattr(service, "_lint_error", _REAL_LINT_ERROR)
    _add_lint_directive(repo, _lint_body("claude"))
    out = service.approve("DemoRepo", "Lint_Gate_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert launched


def test_approve_is_ungated_when_the_linter_cannot_be_imported(ws, monkeypatch):
    """Fail-soft: an install without agentflow_loop on its path must not have
    its dispatches refused by a linter it cannot even import."""
    repo, launched = ws
    monkeypatch.setattr(service, "_lint_error", _REAL_LINT_ERROR)
    import agentflow_loop
    monkeypatch.delattr(agentflow_loop, "directive_lint", raising=False)
    monkeypatch.setitem(sys.modules, "agentflow_loop.directive_lint", None)
    _add_lint_directive(repo, _lint_body("claude"))
    out = service.approve("DemoRepo", "Lint_Gate_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out


def test_approve_refuses_a_dispatch_path_lint_error(ws, monkeypatch):
    """A directive citing a path missing from the base is refused exactly like
    any other error-level lint finding — dispatch=True reaches _lint_error."""
    repo, launched = ws
    monkeypatch.setattr(service, "_lint_error", _REAL_LINT_ERROR)
    body = (_lint_body("devin")
            + "\nThis edits `docs/directives/no_such_file.md`.\n")
    path = _add_lint_directive(repo, body)
    out = service.approve("DemoRepo", "Lint_Gate_Directive.md", actor="robert-claude")
    assert "directive lint failed" in out["error"], out
    assert "dispatch-path-missing" in out["error"]
    assert store.read_state(path).status == "Queued"
    assert launched == []


def test_approve_with_lint_override_still_overrides_dispatch_errors(ws, monkeypatch):
    """lint_override is unchanged: it also covers the dispatch dry-run errors."""
    repo, launched = ws
    monkeypatch.setattr(service, "_lint_error", _REAL_LINT_ERROR)
    body = (_lint_body("devin")
            + "\nThis edits `docs/directives/no_such_file.md`.\n")
    path = _add_lint_directive(repo, body)
    out = service.approve("DemoRepo", "Lint_Gate_Directive.md", actor="robert-claude",
                          lint_override="Robert checked the paths himself")
    assert out["status"] == "In progress", out
    log = "\n".join(store.read_state(path).log)
    assert "lint override: Robert checked the paths himself" in log


def test_approve_lint_never_runs_the_base_check_command(ws, monkeypatch):
    """dispatch=True reaches _lint_error, but running the directive's check
    command in a scratch worktree stays out of approve() while [dispatch]
    lint_run_check is false (the 2026-09-27 cleanroom send-back — the run
    inside approve() reintroduced tick.lock stalls and concurrent suites);
    `agentflow lint --dispatch` is the only default trigger."""
    repo, launched = ws
    monkeypatch.setattr(service, "_lint_error", _REAL_LINT_ERROR)
    import agentflow_loop.directive_lint as dl
    calls = []
    real = dl.default_seams()
    def spy_run(cmd, cwd, timeout):
        calls.append(cmd)
        return (0, "")
    monkeypatch.setattr(dl, "default_seams",
                        lambda: SimpleNamespace(**{**vars(real), "run": spy_run}))
    body = (_lint_body("devin")
            + "\n<!-- check: uv run pytest -q --definitely-not-run -->\n")
    _add_lint_directive(repo, body)
    out = service.approve("DemoRepo", "Lint_Gate_Directive.md", actor="robert-claude")
    assert calls == []
    assert out.get("error") is None, out
    assert launched


# --- per-repo WIP holds (agentflow_loop.wip via service's own helpers) ---------
#
# The helpers stay fail-soft by design: with no agentflow.toml on the box they
# return None, which is why these tests patch the helpers themselves rather than
# a live [wip] config - the same seam style test_admission uses.


def test_approve_refuses_while_the_repos_review_pile_is_over_cap(ws, monkeypatch):
    repo, launched = ws
    path = add_directive(repo, "Queued", "claude")
    monkeypatch.setattr(service, "_wip_review_hold", lambda info:
                        "DemoRepo's Review pile is 4 (cap 3); clear Reviews or "
                        "approve with --force and a reason")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["error"] == ("DemoRepo's Review pile is 4 (cap 3); clear Reviews or "
                            "approve with --force and a reason")
    assert store.read_state(path).status == "Queued"     # nothing was written
    assert not launched


def test_approve_force_overrides_the_review_pile_hold_and_logs_verbatim(ws, monkeypatch):
    repo, launched = ws
    path = add_directive(repo, "Queued", "claude")
    consulted = []
    monkeypatch.setattr(service, "_wip_review_hold",
                        lambda info: consulted.append(info) or "over cap")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude",
                          force="Robert: these Reviews are already handled")
    assert out["status"] == "In progress", out
    assert consulted == []                               # the hold was never consulted
    assert launched
    log = "\n".join(store.read_state(path).log)
    assert "force: Robert: these Reviews are already handled" in log


def test_dispatch_holds_while_the_repo_runs_its_in_progress_cap(ws, monkeypatch):
    repo, launched = ws
    path = add_directive(repo, "Queued", "claude")
    monkeypatch.setattr(service, "_wip_in_progress_hold", lambda info:
                        "DemoRepo already runs 3 directive(s) (cap 3); wait for one to "
                        "close or approve with --force and a reason")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "Approved"                   # the write happened; dispatch held
    assert out["error"].startswith("held: DemoRepo already runs 3")
    assert store.read_state(path).status == "Approved"
    assert not launched


def test_dispatch_force_overrides_the_in_progress_hold(ws, monkeypatch):
    repo, launched = ws
    add_directive(repo, "Queued", "claude")
    consulted = []
    monkeypatch.setattr(service, "_wip_in_progress_hold",
                        lambda info: consulted.append(info) or "at cap")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude",
                          force="Robert: stack them")
    assert out["status"] == "In progress", out
    assert consulted == []
    assert launched


def test_pytest_addopts_basetemp_survives_shlex_on_windows_paths():
    """pytest shlex-splits PYTEST_ADDOPTS in POSIX mode, which eats backslashes: a
    backslashed C:/GitHub/... basetemp became a junk 'GitHub.worktrees...' dir inside the worktree
    (Pulse_Never_Blocks, 2026-09-26). The value must be forward-slashed."""
    import shlex
    from pathlib import PureWindowsPath
    raw = PureWindowsPath(r"C:\GitHub\.worktrees\AgentFlow--x\.devin-scratch\pytest")
    value = f"--basetemp={raw.as_posix()}"
    assert shlex.split(value) == [value]
    assert "\\" not in value


# --- inbox staging of declared Copy()/Download() needs -------------------------
# (safe-inbound-files spec S3/S6: the harness stages vetted declarations into
# <worktree>/.agentflow/inbox/ before launch; a staging failure refuses the
# dispatch and leaves the directive Approved)


def _sandbox_settings(monkeypatch, copy_roots, download_hosts, inbox_max_mb=200):
    monkeypatch.setattr(config, "sandbox_settings",
                        lambda env=None: (copy_roots, download_hosts, inbox_max_mb))


def test_dispatch_stages_a_declared_copy_into_the_worktree_inbox(ws, tmp_path, monkeypatch):
    """A vetted Copy() need lands in <worktree>/.agentflow/inbox/ before launch,
    hashed and sized into the dispatch note, with the inbox gitignored so the
    run's own `git add .` never commits it."""
    repo, launched = ws
    source_dir = tmp_path / "intake"
    source_dir.mkdir()
    source = source_dir / "payload.bin"
    payload = b"inbound bytes\x00\x01"
    source.write_bytes(payload)
    _sandbox_settings(monkeypatch, [str(source_dir)], [])
    path = add_directive(repo, "Queued", "claude",
                         needs=[f"Copy({source.as_posix()})"])

    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "In progress", out
    workdir = Path(out["workdir"])
    staged = workdir / ".agentflow" / "inbox" / "payload.bin"
    assert staged.read_bytes() == payload
    assert source.read_bytes() == payload          # the source was read, never touched
    digest = hashlib.sha256(payload).hexdigest()
    note = "\n".join(store.read_state(path).log)
    assert f"inbox: payload.bin {len(payload)} sha256 {digest} from {source}" in note
    assert ".agentflow/inbox/" in (workdir / ".gitignore").read_text(encoding="utf-8").splitlines()
    prompt = launched[0][0][launched[0][0].index("-p") + 1]
    assert ".agentflow/inbox/<name>" in prompt and "payload.bin" in prompt


def test_dispatch_appends_the_inbox_ignore_to_an_existing_gitignore(ws, tmp_path, monkeypatch):
    repo, _ = ws
    (repo / ".gitignore").write_text("node_modules\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "gitignore")
    source_dir = tmp_path / "intake"
    source_dir.mkdir()
    source = source_dir / "a.bin"
    source.write_bytes(b"aa")
    _sandbox_settings(monkeypatch, [str(source_dir)], [])
    add_directive(repo, "Queued", "claude", needs=[f"Copy({source.as_posix()})"])

    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "In progress", out
    lines = (Path(out["workdir"]) / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "node_modules" in lines and ".agentflow/inbox/" in lines


def test_dispatch_refuses_when_a_declared_copy_source_is_missing(ws, tmp_path, monkeypatch):
    """Grantable but unstageable: the file is under a configured root but does
    not exist. The dispatch refuses before the "In progress" write - the
    directive stays Approved, nothing launches, and the worktree/branch this
    attempt created is cleaned up."""
    repo, launched = ws
    source_dir = tmp_path / "intake"
    source_dir.mkdir()
    missing = source_dir / "nope.bin"
    _sandbox_settings(monkeypatch, [str(source_dir)], [])
    path = add_directive(repo, "Queued", "claude",
                         needs=[f"Copy({missing.as_posix()})"])

    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "Approved"
    assert "inbox staging refused" in out["error"]
    assert store.read_state(path).status == "Approved"
    assert not launched
    worktrees_root = tmp_path / "wt"
    assert not worktrees_root.exists() or not list(worktrees_root.iterdir())
    assert "directive/demorepo-phase-1-directive" not in run_git(repo, "branch", "--list")


def test_dispatch_refuses_a_declared_copy_over_inbox_max_mb(ws, tmp_path, monkeypatch):
    """The cap is enforced per file and refuses, never truncates."""
    repo, launched = ws
    source_dir = tmp_path / "intake"
    source_dir.mkdir()
    big = source_dir / "big.bin"
    big.write_bytes(b"x" * (2 * 1024 * 1024 + 1))
    _sandbox_settings(monkeypatch, [str(source_dir)], [], inbox_max_mb=2)
    path = add_directive(repo, "Queued", "claude",
                         needs=[f"Copy({big.as_posix()})"])

    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "Approved"
    assert "inbox_max_mb" in out["error"]
    assert store.read_state(path).status == "Approved"
    assert not launched


def test_dispatch_refuses_when_a_declared_download_fails(ws, tmp_path, monkeypatch):
    """A vetted Download() that errors at fetch time refuses the dispatch the
    same way: Approved stays, nothing launches."""
    repo, launched = ws
    _sandbox_settings(monkeypatch, [], ["github.com"])
    dead = SimpleNamespace(
        open=lambda req, timeout=None: (_ for _ in ()).throw(
            urllib.error.URLError("offline")))
    monkeypatch.setattr(urllib.request, "build_opener", lambda *h: dead)
    path = add_directive(repo, "Queued", "claude",
                         needs=["Download(https://github.com/org/asset.zip)"])

    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "Approved"
    assert "inbox staging refused" in out["error"]
    assert "download failed" in out["error"]
    assert store.read_state(path).status == "Approved"
    assert not launched


def test_a_dispatch_without_inbound_needs_creates_no_inbox(ws):
    """No Copy/Download declaration: no inbox, no .gitignore touch - the
    dispatch is byte-identical to before."""
    repo, _ = ws
    add_directive(repo, "Queued", "claude")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    workdir = Path(out["workdir"])
    assert not (workdir / ".agentflow" / "inbox").exists()
    assert not (workdir / ".gitignore").exists()


class _FakeResponse:
    """A urlopen stand-in for _stage_inbox's urlopen seam: a context manager
    whose read() streams bytes."""

    def __init__(self, body: bytes):
        self._buf = io.BytesIO(body)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, n=-1):
        return self._buf.read(n)


def test_stage_inbox_downloads_and_revets_each_redirect_hop(tmp_path, monkeypatch):
    """A redirect to another allow-listed host is followed - each hop re-runs
    the https + host check (spec S3) - and the staged name comes from the
    declared URL's basename."""
    _sandbox_settings(monkeypatch, [], ["github.com", "objects.githubusercontent.com"])
    payload = b"downloaded bytes"
    calls = []

    def fake_open(req, timeout=None):
        calls.append(req.full_url)
        if req.full_url == "https://github.com/a/b.zip":
            raise urllib.error.HTTPError(
                req.full_url, 302, "Found",
                {"Location": "https://objects.githubusercontent.com/c.zip"}, None)
        return _FakeResponse(payload)

    workdir = tmp_path / "wt"
    workdir.mkdir()
    names = []
    lines = service._stage_inbox(["Download(https://github.com/a/b.zip)"], workdir,
                                 names_out=names, urlopen=fake_open)

    staged = workdir / ".agentflow" / "inbox" / "b.zip"
    assert staged.read_bytes() == payload
    digest = hashlib.sha256(payload).hexdigest()
    assert lines == [f"inbox: b.zip {len(payload)} sha256 {digest} "
                     "from https://github.com/a/b.zip"]
    assert names == ["b.zip"]
    assert calls == ["https://github.com/a/b.zip",
                     "https://objects.githubusercontent.com/c.zip"]


def test_stage_inbox_refuses_a_redirect_to_an_unlisted_host(tmp_path, monkeypatch):
    """The origin being allowed never carries the redirect target: a hop to a
    host outside download_hosts refuses instead of following."""
    _sandbox_settings(monkeypatch, [], ["github.com"])

    def fake_open(req, timeout=None):
        raise urllib.error.HTTPError(
            req.full_url, 302, "Found",
            {"Location": "https://evil.example/x.zip"}, None)

    with pytest.raises(service._StagingError, match="download_hosts"):
        service._stage_inbox(["Download(https://github.com/a/b.zip)"], tmp_path,
                             urlopen=fake_open)


def test_stage_inbox_refuses_a_download_over_inbox_max_mb(tmp_path, monkeypatch):
    _sandbox_settings(monkeypatch, [], ["github.com"], inbox_max_mb=1)
    payload = b"x" * (1024 * 1024 + 1)

    def fake_open(req, timeout=None):
        return _FakeResponse(payload)

    with pytest.raises(service._StagingError, match="inbox_max_mb"):
        service._stage_inbox(["Download(https://github.com/big.zip)"], tmp_path,
                             urlopen=fake_open)
    # over-cap refuses the file, never truncates - nothing staged stays behind
    assert not (tmp_path / ".agentflow" / "inbox" / "big.zip").exists()


# --- the dispatch preflight (2026-09-30) -------------------------------------
# A directive whose own text proves the run's sandbox will refuse it is
# knowable before a worktree exists: _dispatch Blocks the row with
# `preflight: needs: <what to declare or rewrite>` instead of letting the run
# die mid-flight (Core_Extract, Demo_Importer_T5, PlanetOfGreed_StyleSplit).


def _approved_directive(repo, body, assigned="devin", name="Phase_1_Directive.md"):
    """An Approved directive with a caller-written body, committed and pushed
    so _dispatch's remote claim check can see its queue block."""
    path = repo / "docs" / "directives" / name
    path.write_text(body + "\n" + qb.render(qb.QueueState("Approved", assigned)) + "\n",
                    encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "directive")
    run_git(repo, "push", "-q", "origin", "main")
    return path


def test_preflight_blocks_an_unlisted_command_in_the_verification_fence(ws, tmp_path):
    """An untagged Verification fence is invisible to approve()'s
    _command_gate_error (untagged blocks are output, not commands) - the run
    would still die on it at the end of the job. The dispatch preflight
    catches it first."""
    repo, launched = ws
    path = _approved_directive(
        repo, "# P\n\n## Verification\n\n```\nvagrant up dev\n```\n")

    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "Blocked"
    assert "preflight: needs:" in out["error"]
    assert "`vagrant up dev` is not on the Devin allow list" in out["error"]
    assert store.read_state(path).status == "Blocked"
    assert "preflight: needs:" in path.read_text(encoding="utf-8")
    assert launched == []                          # nothing launched
    assert not (tmp_path / "wt").exists()          # and no worktree was cut


def test_preflight_blocks_an_undeclared_cross_repo_read(ws, tmp_path):
    """A directive telling the run to read a sibling repo's checkout needs a
    declared Read(...) - without one the first such tool call dies refused."""
    repo, launched = ws
    _approved_directive(
        repo, "# P\n\nDiff the fix against C:/Github/OtherRepo/docs/spec.md first.\n")

    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "Blocked"
    assert "preflight: needs:" in out["error"]
    assert "Read(C:/Github/OtherRepo/**)" in out["error"]
    assert launched == []
    assert not (tmp_path / "wt").exists()


def test_preflight_passes_a_cross_repo_read_with_a_declared_grant(ws):
    """With the matching `## Sandbox needs` entry the same directive
    dispatches exactly as before."""
    repo, launched = ws
    _approved_directive(
        repo, "# P\n\n## Sandbox needs\n\n- Read(C:/Github/OtherRepo/**)\n\n"
              "Diff the fix against C:/Github/OtherRepo/docs/spec.md first.\n")

    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "In progress", out
    assert len(launched) == 1


def test_preflight_never_runs_for_a_claude_or_robert_target(ws, monkeypatch):
    """Only Devin and free-lane runs are preflighted - the same guard
    _command_gate_error draws. A claude dispatch proceeds untouched; a robert
    row (no runner at all) is refused for its own reason, never preflight's."""
    repo, launched = ws
    def would_raise(*a, **k):
        raise AssertionError("preflight ran for a non-Devin target")
    monkeypatch.setattr(service.preflight, "needs", would_raise)
    _approved_directive(repo, "# P\n\n## Verification\n\n```\nvagrant up dev\n```\n",
                        assigned="claude")
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert len(launched) == 1

    _approved_directive(repo, "# P\n\n## Verification\n\n```\nvagrant up dev\n```\n",
                        assigned="robert", name="Robert_Task.md")
    out = service.redispatch("DemoRepo", "Robert_Task.md", actor="robert-claude")
    assert "preflight" not in out.get("error", "")


def test_a_preflight_crash_fails_open_and_dispatches(ws, monkeypatch):
    """A bug in the check itself must never strand an Approved directive:
    preflight raises, the dispatch proceeds exactly as without it."""
    repo, launched = ws
    def boom(*a, **k):
        raise RuntimeError("preflight bug")
    monkeypatch.setattr(service.preflight, "needs", boom)
    _approved_directive(repo, "# P\n")

    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "In progress", out
    assert len(launched) == 1


def test_preflight_block_pushes_at_once_not_left_on_local_main(ws, tmp_path, monkeypatch):
    """Same publish rule as the stale-branch gate (2026-09-27, Tower): the
    Blocked refusal cannot sit unpublished - it reaches origin at once, not at
    the next flow-beat flush."""
    repo, launched = ws
    monkeypatch.setattr(config, "commit_status_enabled", lambda env=None: True)
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f'[install]\nstate_dir = "{(tmp_path / "state").as_posix()}"\n'
                   "[queue]\ncommit_status = true\n", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    _approved_directive(repo, "# P\n\n## Verification\n\n```\nvagrant up dev\n```\n")

    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "Blocked"
    run_git(repo, "fetch", "-q", "origin")
    assert run_git(repo, "rev-parse", "origin/main").strip() == \
        run_git(repo, "rev-parse", "main").strip(), \
        "the Blocked write must reach origin at once, not wait for a flow-beat flush"
    assert store.pending_repos() == []
    assert launched == []


# --- set_priority: the death-class sweep's narrow stamp ----------------------


def _priority_directive(repo, name, status, *, priority=None, **kw):
    """add_directive, with the rows set_priority must preserve set explicitly."""
    path = repo / "docs" / "directives" / name
    path.write_text("# Fix\n\n" + qb.render(qb.QueueState(
        status, "devin", priority=priority, branch="directive/x",
        base_branch="main", policy="fix", **kw)) + "\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "priority fixture")
    run_git(repo, "push", "-q", "origin", "main")
    return path


def test_set_priority_stamps_only_the_priority_row(ws):
    repo, _ = ws
    path = _priority_directive(repo, "Phase_2_Directive.md", "Queued")
    out = service.set_priority(
        "DemoRepo", "Phase_2_Directive.md", "high", expected_status="Queued",
        actor="agentflow-tick",
        note="death-class escalation: refused_confirmation seen on 2 directives in 24h")
    assert "error" not in out, out
    assert out["status"] == "Queued"
    state = store.read_state(path)
    assert state.priority == "high"
    assert "Priority → high" in state.log[-1]
    assert "death-class escalation" in state.log[-1]


def test_set_priority_preserves_the_other_block_rows(ws):
    repo, _ = ws
    path = _priority_directive(repo, "Phase_3_Directive.md", "Approved",
                               base_commit="abc123", depends_on=["Other.md"])
    out = service.set_priority("DemoRepo", "Phase_3_Directive.md", "high",
                               actor="agentflow-tick", note="escalation")
    assert "error" not in out, out
    state = store.read_state(path)
    assert state.status == "Approved"
    assert state.assigned_to == "devin"
    assert state.branch == "directive/x"
    assert state.base_branch == "main"
    assert state.policy == "fix"
    assert state.base_commit == "abc123"
    assert list(state.depends_on) == ["Other.md"]


def test_set_priority_refuses_a_bad_band(ws):
    repo, _ = ws
    path = _priority_directive(repo, "Phase_4_Directive.md", "Queued")
    out = service.set_priority("DemoRepo", "Phase_4_Directive.md", "critical",
                               actor="agentflow-tick")
    assert "error" in out
    assert store.read_state(path).priority is None


def test_set_priority_honours_expected_status(ws):
    repo, _ = ws
    path = _priority_directive(repo, "Phase_5_Directive.md", "Queued")
    out = service.set_priority("DemoRepo", "Phase_5_Directive.md", "high",
                               expected_status="Blocked",
                               actor="agentflow-tick", note="escalation")
    assert "error" in out
    assert "status changed" in out["error"]
    assert store.read_state(path).priority is None


def test_set_priority_is_a_noop_when_already_at_the_band(ws):
    repo, _ = ws
    path = _priority_directive(repo, "Phase_6_Directive.md", "Queued",
                               priority="high")
    before = store.read_state(path)
    out = service.set_priority("DemoRepo", "Phase_6_Directive.md", "high",
                               actor="agentflow-tick", note="escalation")
    assert "error" not in out, out
    after = store.read_state(path)
    assert after.priority == "high"
    assert after.log == before.log                     # no second stamp line


# --- subdirectory twins: the rebuild/ basename collision ---------------------
#
# docs/directives/rebuild/Foo.md and docs/directives/Foo.md are two real queue
# rows sharing a basename (ExampleScraper, 2026-10-14: rebuild/ kept copies of
# landed top-level directives). The scan recurses, a bare basename that names
# both fails closed with every candidate listed, and every path-carrying form
# addresses exactly one file.


def test_two_same_named_directives_are_both_scanned(ws):
    repo, _ = ws
    add_directive(repo, "Done", name="Twin_Directive.md")
    add_directive(repo, "Queued", name="rebuild/Twin_Directive.md")
    found = service._matching("DemoRepo", "Twin_Directive.md")
    assert {info.queue_name for info in found} == {
        "Twin_Directive.md", "rebuild/Twin_Directive.md"}


def test_an_ambiguous_bare_basename_refuses_with_every_candidate(ws):
    repo, _ = ws
    add_directive(repo, "Done", name="Twin_Directive.md")
    add_directive(repo, "Queued", name="rebuild/Twin_Directive.md")
    out = service.status("DemoRepo", "Twin_Directive.md")
    assert "error" in out
    assert "matches 2 directives" in out["error"]
    assert "docs/directives/Twin_Directive.md" in out["error"]
    assert "docs/directives/rebuild/Twin_Directive.md" in out["error"]
    # A mutating call refuses the same way - never a silent first-match write.
    out = service.set_status("DemoRepo", "Twin_Directive.md", "Review", "Queued",
                             actor="robert-claude")
    assert "matches 2 directives" in out["error"]


def test_a_relative_path_addresses_the_subdirectory_row(ws):
    repo, _ = ws
    add_directive(repo, "Done", name="Twin_Directive.md")
    add_directive(repo, "Queued", name="rebuild/Twin_Directive.md")
    out = service.status("DemoRepo", "rebuild/Twin_Directive.md")
    assert out["status"] == "Queued" and out["rel"] == "rebuild/Twin_Directive.md"


def test_the_docs_directives_prefix_resolves_the_same_row(ws):
    repo, _ = ws
    add_directive(repo, "Done", name="Twin_Directive.md")
    add_directive(repo, "Queued", name="rebuild/Twin_Directive.md")
    out = service.status("DemoRepo", "docs/directives/rebuild/Twin_Directive.md")
    assert out["status"] == "Queued" and out["rel"] == "rebuild/Twin_Directive.md"


def test_a_bare_basename_unique_to_the_subdirectory_still_resolves(ws):
    """Compatibility: a name only the subdir carries is unambiguous - callers
    that only know basenames keep working when the basename is unique."""
    repo, _ = ws
    add_directive(repo, "Queued", name="rebuild/Only_Sub.md")
    out = service.status("DemoRepo", "Only_Sub.md")
    assert out["status"] == "Queued" and out["rel"] == "rebuild/Only_Sub.md"


def test_set_status_on_a_relative_path_writes_only_the_subdir_file(ws):
    repo, _ = ws
    top = add_directive(repo, "Done", name="Twin_Directive.md")
    sub = add_directive(repo, "Draft", name="rebuild/Twin_Directive.md")
    out = service.set_status("DemoRepo", "rebuild/Twin_Directive.md",
                             "Queued", "Draft", actor="robert-claude")
    assert out["status"] == "Queued", out
    assert store.read_state(sub).status == "Queued"
    assert store.read_state(top).status == "Done"     # the twin is untouched


def test_the_subdir_twin_gets_its_own_branch_and_pending_marker(ws, tmp_path,
                                                                monkeypatch):
    """Dispatch identity for rebuild/Foo.md is queue_name-keyed end to end:
    the branch slug and the dispatch-pending marker file both differ from the
    top-level twin's, so one's marker can never reap the other's run."""
    repo, _ = ws
    add_directive(repo, "Done", name="Twin_Directive.md")
    add_directive(repo, "Approved", "claude", name="rebuild/Twin_Directive.md")
    from directive_queue_mcp import scanner, worktree
    top_path = repo / "docs" / "directives" / "Twin_Directive.md"
    sub_path = repo / "docs" / "directives" / "rebuild" / "Twin_Directive.md"
    assert worktree.branch_name(
        "DemoRepo", scanner.queue_name(sub_path)) == \
        "directive/demorepo-rebuild-twin-directive"
    assert worktree.branch_name(
        "DemoRepo", scanner.queue_name(top_path)) == \
        "directive/demorepo-twin-directive"
    info = service._find("DemoRepo", "rebuild/Twin_Directive.md")
    assert info is not None
    monkeypatch.setattr(dispatch_txn, "_dir", lambda sd: tmp_path / "state")
    txn = dispatch_txn.begin(info, repo, "test")
    assert txn._m["file"] == "rebuild/Twin_Directive.md"
    assert "rebuild" in txn._m["_path"].name.lower()
    txn.discard()


def test_a_subdir_rows_lease_key_is_its_queue_name(ws, monkeypatch):
    """relay.claim takes the queue name: a lease on rebuild/Foo.md never
    covers Foo.md, and a lease on Foo.md never blocks the rebuild/ twin."""
    repo, _ = ws
    add_directive(repo, "Done", name="Twin_Directive.md")
    add_directive(repo, "Queued", "claude", name="rebuild/Twin_Directive.md")
    keys = []
    monkeypatch.setattr(relay, "claim",
                        lambda key, actor, **kw: keys.append(key)
                        or {"status": 201, "body": {"holder": actor}})
    monkeypatch.setattr(relay, "announce", lambda *a, **kw: None)
    info = service._find("DemoRepo", "rebuild/Twin_Directive.md")
    assert service._local_claim_error(info, "devin") is None
    assert keys == ["rebuild/Twin_Directive.md"]
    # And a foreign claim on the twin names the twin in the refusal.
    monkeypatch.setattr(relay, "claim", lambda *a, **kw: {
        "status": 409, "body": {"holder": "robert-claude", "age_s": 3}})
    err = service._local_claim_error(info, "devin")
    assert "rebuild/Twin_Directive.md is claimed by robert-claude" in err


# --- the Status field grammar: an annotated cell can never be written -------
#
# Mailbox_Manager_Health's "| Status | Review (fix round 1: ...) |" wedged the
# row (2026-10-14): the string is no STATUSES member, so no _ALLOWED edge names
# it as a source and queue done/set could not move it while its merge sat
# verified. render() - the funnel every block write passes through - refuses
# such a value outright now, echoing it; a stored one keeps refusing as a
# source state until a human normalizes the cell and moves the note into the
# status log. The wedged fixtures below are hand-written: no write path can
# produce one anymore, which is the point.

_WEDGED_STATUS = "Review (fix round 1: B1 idle guard)"


def _wedged_directive(repo, name="Phase_1_Directive.md"):
    """A directive whose Status cell carries an annotation, written by hand -
    the only way the shape can exist once render() enforces the grammar."""
    path = repo / "docs" / "directives" / name
    path.write_text("# P\n\n<!-- queue:start -->\n## Queue\n\n| Field | Value |\n"
                    "|---|---|\n"
                    f"| Status | {_WEDGED_STATUS} |\n"
                    "| Branch | directive/demo |\n"
                    "| Base branch | main |\n"
                    "<!-- queue:end -->\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "directive")
    run_git(repo, "push", "-q", "origin", "main")
    return path


def test_set_status_refuses_an_annotated_value_before_the_transition_table(ws):
    repo, _ = ws
    path = add_directive(repo, "In progress", "devin")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", _WEDGED_STATUS,
                             "In progress", actor="devin", note="fix round 1")
    assert "unknown status" in out["error"]
    assert _WEDGED_STATUS in out["error"]             # the would-be value is echoed
    assert "cannot move" not in out["error"]          # the table was never consulted
    assert store.read_state(path).status == "In progress"


def test_a_wedged_row_keeps_refusing_in_both_directions(ws):
    """The stored annotation is a source state no edge names: set_status
    reports 'cannot move <raw cell> -> ...' and mark_done the same raw cell.
    The wedge shape itself is unchanged - what changed is that no write path
    can produce it."""
    repo, _ = ws
    path = _wedged_directive(repo)
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Done",
                             _WEDGED_STATUS, actor="robert-claude")
    assert "cannot move" in out["error"] and _WEDGED_STATUS in out["error"]
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "only a Review or Blocked directive can be marked Done" in out["error"]
    assert _WEDGED_STATUS in out["error"]
    assert store.read_state(path).status == _WEDGED_STATUS


def test_a_wedged_row_refuses_even_a_block_only_log_append(ws):
    # append_log rewrites the whole block - the Status cell included - so a
    # wedged cell fails render()'s grammar check on that path too. The row
    # stays verbatim on disk; repair is a hand edit (doctor reports it).
    repo, _ = ws
    path = _wedged_directive(repo)
    with pytest.raises(store.StoreError, match="unknown status"):
        store.append_log(path, repo, "spawned Child_Directive.md", "devin")
    assert store.read_state(path).status == _WEDGED_STATUS


class FakeClock:
    """A monotonic clock that only moves when the test says so (or `step` per read):
    unlike an iterator it never raises when the code reads it more often."""

    def __init__(self, step=0.0):
        self.now, self.step, self.reads = 0.0, step, 0

    def __call__(self):
        self.reads += 1
        self.now += self.step
        return self.now


def _scratch_run(root, name, files, age_days=3):
    run = root / name
    for i in range(files):
        sub = run / f"test_{i}"
        sub.mkdir(parents=True)
        (sub / "f.txt").write_text("x", encoding="utf-8")
    old = time.time() - age_days * 86400
    os.utime(run, (old, old))
    return run


def _make_dir_link(link, target):
    """A directory junction on Windows (`_winapi.CreateJunction`: no privilege
    needed), a symlink elsewhere. A link that cannot be created FAILS the test with
    the reason - the never-follow-a-link guarantee is not allowed to go unchecked."""
    try:
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(target), str(link))
        else:
            os.symlink(target, link, target_is_directory=True)
    except (OSError, ImportError, AttributeError) as exc:
        pytest.fail(f"could not create the test link {link} -> {target}: {exc!r}")


def test_scratch_cleanup_stops_at_its_budget_and_reports_it(tmp_path):
    """The dispatch row step must not sit in one unbounded rmtree: past its budget
    the pass stops, says it is unfinished, and leaves the rest."""
    root = tmp_path / "pt"
    runs = [_scratch_run(root, f"run{i}", 6) for i in range(3)]
    clock = FakeClock(step=5.0)                         # every read costs 5 "seconds"
    assert service._cleanup_dispatch_scratch(root, budget_s=12, clock=clock) is False
    assert any(r.exists() or Path(str(r) + service.REAPING_SUFFIX).exists() for r in runs)


def test_one_huge_entry_still_yields_inside_the_budget(tmp_path, monkeypatch):
    """A single scratch dir with many files is deleted in slices: the deadline is
    read every CLEANUP_CHECK_EVERY entries, not once per entry."""
    monkeypatch.setattr(service, "CLEANUP_CHECK_EVERY", 5)
    root = tmp_path / "pt"
    huge = root / "huge"
    huge.mkdir(parents=True)
    for i in range(60):
        (huge / f"f{i}.txt").write_text("x", encoding="utf-8")
    os.utime(huge, (time.time() - 3 * 86400,) * 2)
    clock = FakeClock()
    clock.step = 0.0

    reads = {"n": 0}

    def ticking():
        reads["n"] += 1
        return 0.0 if reads["n"] <= 4 else 100.0        # budget runs out mid-entry
    assert service._cleanup_dispatch_scratch(root, budget_s=10, clock=ticking) is False
    left = Path(str(huge) + service.REAPING_SUFFIX)
    assert left.is_dir() and 0 < len(list(left.iterdir())) < 60
    assert service._cleanup_dispatch_scratch(root) is True      # the next pass finishes
    assert not left.exists()


def test_scratch_cleanup_resumes_a_half_reaped_dir_even_though_it_now_looks_fresh(tmp_path,
                                                                                  monkeypatch):
    monkeypatch.setattr(service, "CLEANUP_CHECK_EVERY", 2)
    root = tmp_path / "pt"
    run = _scratch_run(root, "run0", 6)
    reads = {"n": 0}

    def ticking():
        reads["n"] += 1
        return 0.0 if reads["n"] <= 3 else 100.0
    assert service._cleanup_dispatch_scratch(root, budget_s=10, clock=ticking) is False
    claimed = Path(str(run) + service.REAPING_SUFFIX)
    assert claimed.is_dir() and not run.exists()
    fresh = time.time()
    os.utime(claimed, (fresh, fresh))                   # deleting entries bumped its mtime
    assert service._cleanup_dispatch_scratch(root) is True
    assert not claimed.exists()


def test_scratch_cleanup_resumes_reaping_dirs_before_starting_new_ones(tmp_path, monkeypatch):
    root = tmp_path / "pt"
    _scratch_run(root, "newer_old", 2)
    reaping = _scratch_run(root, "half" + service.REAPING_SUFFIX, 2, age_days=0)
    order = []
    real = service._remove_tree_bounded

    def spy(path, deadline, clock):
        order.append(path.name)
        return real(path, deadline, clock)
    monkeypatch.setattr(service, "_remove_tree_bounded", spy)
    assert service._cleanup_dispatch_scratch(root) is True
    assert order[0] == reaping.name


def test_scratch_cleanup_keeps_protected_and_fresh_dirs_and_finishes(tmp_path):
    root = tmp_path / "pt"
    live = _scratch_run(root, "live", 2)
    fresh = _scratch_run(root, "fresh", 2, age_days=0)
    dead = _scratch_run(root, "dead", 2)
    assert service._cleanup_dispatch_scratch(root, protect={live.resolve()}) is True
    assert live.exists() and fresh.exists() and not dead.exists()
    assert not Path(str(dead) + service.REAPING_SUFFIX).exists()


def test_scratch_cleanup_on_a_missing_root_is_done(tmp_path):
    assert service._cleanup_dispatch_scratch(tmp_path / "nope") is True


def test_a_top_level_link_is_left_alone_and_its_target_untouched(tmp_path):
    root = tmp_path / "pt"
    root.mkdir()
    target = tmp_path / "precious"
    target.mkdir()
    (target / "keep.txt").write_text("keep", encoding="utf-8")
    link = root / "old_link"
    _make_dir_link(link, target)
    os.utime(target, (time.time() - 5 * 86400,) * 2)    # looks old through the link too
    assert service._cleanup_dispatch_scratch(root) is True
    assert (target / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert link.exists() and not Path(str(link) + service.REAPING_SUFFIX).exists()


def test_a_link_inside_a_scratch_dir_is_unlinked_not_followed(tmp_path):
    root = tmp_path / "pt"
    run = _scratch_run(root, "run0", 2)
    target = tmp_path / "precious"
    target.mkdir()
    (target / "keep.txt").write_text("keep", encoding="utf-8")
    _make_dir_link(run / "linked", target)
    os.utime(run, (time.time() - 3 * 86400,) * 2)       # adding the link refreshed it
    assert service._cleanup_dispatch_scratch(root) is True
    assert (target / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert not run.exists()


def test_a_dir_that_cannot_be_renamed_is_retried_then_parked_and_reported_once(
        tmp_path, monkeypatch):
    """A dir held open (rename refused) must not sort first and be retried forever."""
    root = tmp_path / "pt"
    stuck = _scratch_run(root, "stuck", 1)
    other = _scratch_run(root, "other", 1)
    real_rename = Path.rename

    def rename(self, target):
        if self.name == "stuck":
            raise PermissionError("held open by another process")
        return real_rename(self, target)
    monkeypatch.setattr(Path, "rename", rename)
    for _ in range(service.CLEANUP_MAX_ATTEMPTS + 2):
        assert service._cleanup_dispatch_scratch(root) is True
    assert stuck.exists() and not other.exists()
    state = json.loads((tmp_path / service.CLEANUP_STATE_FILE).read_text(encoding="utf-8"))
    assert state["stuck"]["attempts"] >= service.CLEANUP_MAX_ATTEMPTS
    log = (tmp_path / service.CLEANUP_LOG_FILE).read_text(encoding="utf-8")
    assert log.count("unremovable scratch dir: stuck (held open by another process)") == 1


def test_a_parked_dir_goes_to_the_back_of_the_queue(tmp_path, monkeypatch):
    root = tmp_path / "pt"
    stuck = _scratch_run(root, "stuck", 1)
    _scratch_run(root, "other", 1)
    (tmp_path / service.CLEANUP_STATE_FILE).write_text(
        json.dumps({"stuck": {"attempts": service.CLEANUP_MAX_ATTEMPTS}}), encoding="utf-8")
    order = []
    real = service._remove_tree_bounded

    def spy(path, deadline, clock):
        order.append(path.name)
        return real(path, deadline, clock)
    monkeypatch.setattr(service, "_remove_tree_bounded", spy)
    service._cleanup_dispatch_scratch(root)
    assert order[0].startswith("other")
    assert not stuck.exists()                           # still retried, just last


def test_a_successful_removal_clears_the_failure_record(tmp_path):
    root = tmp_path / "pt"
    _scratch_run(root, "run0", 1)
    (tmp_path / service.CLEANUP_STATE_FILE).write_text(
        json.dumps({"run0": {"attempts": 2}}), encoding="utf-8")
    assert service._cleanup_dispatch_scratch(root) is True
    state = json.loads((tmp_path / service.CLEANUP_STATE_FILE).read_text(encoding="utf-8"))
    assert "run0" not in state


def test_the_deferral_line_is_throttled_and_the_log_is_capped(tmp_path, monkeypatch):
    root = tmp_path / "pt"
    root.mkdir()
    log = tmp_path / service.CLEANUP_LOG_FILE
    service._note_cleanup_deferred(root)
    service._note_cleanup_deferred(root)                # same hour: no second line
    lines = log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and "hit its" in lines[0] and "resume on the next dispatch" in lines[0]
    monkeypatch.setattr(service, "CLEANUP_LOG_MAX_BYTES", 200)
    monkeypatch.setattr(service, "CLEANUP_LOG_KEEP_LINES", 3)
    for i in range(20):
        service._append_cleanup_log(root, f"line {i} " + "x" * 40)
    kept = log.read_text(encoding="utf-8").splitlines()
    assert len(kept) <= 5 and kept[-1].endswith("x" * 40) and "line 19" in kept[-1]
