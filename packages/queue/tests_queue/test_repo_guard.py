"""directive_queue_mcp.repo_guard (Strict Pools part 1): [install] exclude_repos
enforced at every entry point that acts on a row - check() refuses loudly
(stderr + repo_exclusion.jsonl + RepoExcluded), offerable() drops quietly, and
each of _dispatch, approve, redispatch, set_status, mark_done, the interactive
claim and _peer_claim_conflict consults it before any fetch, worktree, lease
or status write."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from directive_queue_mcp import (config, interactive_claim, repo_guard, runner,
                                 service, store, worktree)
from directive_queue_mcp.repo_guard import RepoExcluded
from tests_queue.test_service import add_directive, ws  # noqa: F401 - fixture


def _excl_toml(tmp_path, monkeypatch, body='exclude_repos = ["DemoRepo"]'):
    """A hermetic agentflow.toml copy: install tower-b, a state_dir under
    tmp_path, and the given extra [install] line ("" = key absent)."""
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[install]\nname = "tower-b"\n'
                   f'state_dir = "{(tmp_path / "st").as_posix()}"\n{body}\n',
                   encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    monkeypatch.setattr(config, "INSTALL_NAME", "tower-b")
    return cfg


def _forbid(monkeypatch):
    """Any fetch, worktree, lease, launch or status write after a refusal is a
    bug: these seams must never be reached on an excluded repo."""
    monkeypatch.setattr(store, "git",
                        lambda *a, **k: pytest.fail("store.git reached"))
    monkeypatch.setattr(store, "update_status",
                        lambda *a, **k: pytest.fail("update_status reached"))
    monkeypatch.setattr(worktree, "create_worktree",
                        lambda *a, **k: pytest.fail("worktree reached"))
    monkeypatch.setattr(runner, "launch",
                        lambda *a, **k: pytest.fail("launch reached"))


# --- check(): the loud refusal ------------------------------------------------


def test_check_refuses_an_excluded_repo_loudly(tmp_path, monkeypatch, capsys):
    _excl_toml(tmp_path, monkeypatch)
    with pytest.raises(RepoExcluded) as hit:
        repo_guard.check("DemoRepo", action="dispatch", actor="devin")
    err = capsys.readouterr().err
    assert err.count("queue: EXCLUDED") == 1
    assert "queue: EXCLUDED dispatch of DemoRepo on tower-b by devin:" in err
    assert "exclusion rule" in str(hit.value)
    lines = (tmp_path / "st" / "repo_exclusion.jsonl").read_text().splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["action"] == "dispatch" and rec["repo"] == "DemoRepo"
    assert rec["install"] == "tower-b" and rec["actor"] == "devin"
    assert "exclusion rule" in rec["reason"]
    assert set(rec) == {"at", "action", "repo", "install", "actor", "reason"}


def test_check_allows_everything_when_the_key_is_absent(tmp_path, monkeypatch, capsys):
    _excl_toml(tmp_path, monkeypatch, body="")
    repo_guard.check("DemoRepo", action="dispatch", actor="devin")   # no raise
    assert "EXCLUDED" not in capsys.readouterr().err
    assert not (tmp_path / "st" / "repo_exclusion.jsonl").exists()


def test_check_refuses_every_repo_when_the_key_is_malformed(tmp_path, monkeypatch):
    """A string, not a list: present-but-unreadable means nothing is provably
    allowed, so even a repo no list would name refuses (fail closed)."""
    _excl_toml(tmp_path, monkeypatch, body='exclude_repos = "DemoRepo"')
    with pytest.raises(RepoExcluded, match="malformed"):
        repo_guard.check("AgentFlow", action="dispatch")


def test_the_jsonl_append_never_turns_a_refusal_into_an_allow(tmp_path, monkeypatch, capsys):
    """An unresolvable state dir still leaves the stderr line and the raise."""
    _excl_toml(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "_state_dir", lambda env=None: None)
    with pytest.raises(RepoExcluded):
        repo_guard.check("DemoRepo", action="dispatch")
    assert "queue: EXCLUDED" in capsys.readouterr().err


def test_check_honours_injected_install_and_exclusion(capsys):
    with pytest.raises(RepoExcluded):
        repo_guard.check("rfd62794/DemoRepo", action="approve", actor="robert",
                         install="tower-b", excluded=("demorepo",))
    assert "exclusion rule" in capsys.readouterr().err
    repo_guard.check("AgentFlow", action="approve", install="tower-b",
                     excluded=("demorepo",))                      # allowed: no raise


def test_refusal_dict_is_the_error_form(capsys):
    with pytest.raises(RepoExcluded) as hit:
        repo_guard.check("DemoRepo", action="done", install="tower-b",
                         excluded=("DemoRepo",))
    out = repo_guard.refusal_dict(hit.value)
    assert out["status"] is None and "exclusion rule" in out["error"]
    assert "DemoRepo" in out["error"]


# --- offerable(): the quiet drop ----------------------------------------------


def _row(repo, assigned_to="devin"):
    return SimpleNamespace(repo=repo, path=Path(f"C:/ws/{repo}/docs/directives/D.md"),
                           assigned_to=assigned_to)


def test_offerable_drops_pooled_rows_for_an_excluded_repo(capsys):
    """devin and devin-any are first-come pool names - the check is on the
    repo, so both vanish; the same pools on an allowed repo are kept."""
    rows = [_row("RFD_YT_Engine", "devin-any"), _row("RFD_YT_Engine", "devin"),
            _row("AgentFlow", "devin-any"), _row("AgentFlow", "devin")]
    kept = repo_guard.offerable(rows, install="tower-b",
                                excluded=("RFD_YT_Engine",))
    assert [r.repo for r in kept] == ["AgentFlow", "AgentFlow"]
    assert capsys.readouterr().err.count(
        "queue: EXCLUDED offer of RFD_YT_Engine") == 2


def test_offerable_keeps_everything_without_an_exclusion(capsys):
    rows = [_row("A"), _row("B")]
    assert repo_guard.offerable(rows, install="tower-b", excluded=()) == rows
    assert "EXCLUDED" not in capsys.readouterr().err


# --- the call sites -----------------------------------------------------------


def test_approve_refuses_before_any_side_effect(ws, tmp_path, monkeypatch, capsys):
    repo, launched = ws
    _excl_toml(tmp_path, monkeypatch)
    _forbid(monkeypatch)
    path = add_directive(repo, "Queued", "devin")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "exclusion rule" in out["error"]
    assert store.read_state(path).status == "Queued"
    assert launched == []
    assert "queue: EXCLUDED approve of DemoRepo" in capsys.readouterr().err


def test_dispatch_refuses_before_any_side_effect(ws, tmp_path, monkeypatch):
    """_dispatch is the choke point approve/redispatch/the tick all reach."""
    repo, launched = ws
    _excl_toml(tmp_path, monkeypatch)
    _forbid(monkeypatch)
    path = add_directive(repo, "Approved", "devin")
    info = service._find("DemoRepo", "Phase_1_Directive.md")
    out = service._dispatch(info, store.read_state(info.path))
    assert "exclusion rule" in out["error"]
    assert store.read_state(path).status == "Approved"
    assert launched == []


def test_redispatch_refuses_before_any_side_effect(ws, tmp_path, monkeypatch):
    repo, launched = ws
    _excl_toml(tmp_path, monkeypatch)
    _forbid(monkeypatch)
    path = add_directive(repo, "Approved", "devin")
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md",
                             actor="robert-claude")
    assert "exclusion rule" in out["error"]
    assert store.read_state(path).status == "Approved"
    assert launched == []


def test_set_status_covers_requeue_and_review_transitions(ws, tmp_path, monkeypatch):
    """set_status is the one function behind the Queued (requeue) and Review
    writes - both refuse on an excluded repo."""
    repo, _ = ws
    _excl_toml(tmp_path, monkeypatch)
    _forbid(monkeypatch)
    path = add_directive(repo, "Blocked", "devin")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Queued", "Blocked",
                             actor="robert-claude", note="retry the dead run")
    assert "exclusion rule" in out["error"]
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Review", "Blocked",
                             actor="robert-claude")
    assert "exclusion rule" in out["error"]
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Approved", "Queued",
                             actor="robert-claude")
    assert "exclusion rule" in out["error"]
    assert store.read_state(path).status == "Blocked"


def test_mark_done_refuses_before_any_side_effect(ws, tmp_path, monkeypatch):
    repo, _ = ws
    _excl_toml(tmp_path, monkeypatch)
    _forbid(monkeypatch)
    path = add_directive(repo, "Review", "devin")
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md",
                            actor="robert-claude")
    assert "exclusion rule" in out["error"]
    assert store.read_state(path).status == "Review"


def test_interactive_claim_refuses_before_any_side_effect(ws, tmp_path, monkeypatch):
    repo, _ = ws
    _excl_toml(tmp_path, monkeypatch)
    _forbid(monkeypatch)
    path = add_directive(repo, "Queued", "devin")
    out = interactive_claim.claim("DemoRepo", "Phase_1_Directive.md",
                                  "directive/x", "building it by hand",
                                  actor="robert-claude-tower")
    assert "exclusion rule" in out["error"]
    assert store.read_state(path).status == "Queued"


def test_peer_claim_conflict_returns_no_conflict_on_an_excluded_repo(tmp_path, monkeypatch):
    """_dispatch's earlier check already refused; asked directly, the peer
    consult must not even run - an excluded repo is never 'in conflict'."""
    from directive_queue_mcp import relay
    _excl_toml(tmp_path, monkeypatch)
    monkeypatch.setattr(relay, "peer_views",
                        lambda *a, **k: pytest.fail("peer consult reached"))
    info = SimpleNamespace(repo="DemoRepo", path=Path("x/D.md"), queue_name="D.md")
    assert service._peer_claim_conflict(info) is None


def test_an_unexcluded_repo_still_flows_through_the_guard(ws, tmp_path, monkeypatch):
    """The same toml on a repo the list does not name changes nothing: the
    row approves and dispatches exactly as today."""
    repo, launched = ws
    _excl_toml(tmp_path, monkeypatch, body='exclude_repos = ["RFD_YT_Engine"]')
    add_directive(repo, "Queued", "devin")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert len(launched) == 1
