"""Judgment_Rows_Ask_Claude_Directive: `agentflow ask-claude` files one bounded
Judgment row and exits; the bounds exit 2, never a half-written row."""
from types import SimpleNamespace

import pytest

from agentflow_loop.cli_commands import ask_claude
from agentflow_loop import judgment_rows
from directive_queue_mcp import queue_block as qb, store


def _settings(tmp_path):
    return SimpleNamespace(workspace=tmp_path / "ws",
                           source=tmp_path / "agentflow.toml")


def _args(tmp_path, **kw):
    args = dict(repo="DemoRepo", slug="lane-pick", question="Which lane?",
                evidence_file=None, options=["Haiku", "Sonnet"], lane=None,
                asked_by="devin-overseer-tower")
    args.update(kw)
    return SimpleNamespace(**args)


@pytest.fixture(autouse=True)
def _settings_and_commits(tmp_path, monkeypatch):
    monkeypatch.setattr(ask_claude, "load_settings", lambda: _settings(tmp_path))
    commits = []
    monkeypatch.setattr(store, "commit_status",
                        lambda *a, **k: commits.append(a) or None)
    yield commits


def test_files_the_row_and_commits_it(tmp_path, _settings_and_commits):
    assert ask_claude.dispatch(_args(tmp_path)) == 0
    path = tmp_path / "ws" / "DemoRepo" / "docs" / "directives" / \
        "Judgment_lane-pick_Directive.md"
    state = qb.parse(path.read_text(encoding="utf-8"))
    assert (state.status, state.assigned_to, state.policy) == \
        ("Queued", "claude", "judgment")
    # The small two-option question takes the haiku lane per the lane rule.
    assert state.model == "haiku"
    assert _settings_and_commits == [
        (tmp_path / "ws" / "DemoRepo", path, None, "Queued", "devin-overseer-tower")]


def test_asked_by_falls_back_to_the_actor_env(tmp_path, _settings_and_commits,
                                            monkeypatch):
    monkeypatch.setenv("DQ_ACTOR", "devin-overseer-laptop")
    assert ask_claude.dispatch(_args(tmp_path, asked_by=None)) == 0
    j = judgment_rows.parse(
        (tmp_path / "ws" / "DemoRepo" / "docs" / "directives"
         / "Judgment_lane-pick_Directive.md").read_text(encoding="utf-8"))
    assert j.asked_by == "devin-overseer-laptop"


def test_no_asker_is_a_two_not_a_row(tmp_path, _settings_and_commits, monkeypatch):
    for name in ("DQ_ACTOR", "AGENTFLOW_AGENT"):
        monkeypatch.delenv(name, raising=False)
    assert ask_claude.dispatch(_args(tmp_path, asked_by=None)) == 2
    assert not (tmp_path / "ws").exists()


def test_the_bounds_exit_two_with_no_row(tmp_path, _settings_and_commits):
    for bad in (dict(slug="bad slug"), dict(options=["one"]),
                dict(options=["a", "b", "c", "d", "e"])):
        assert ask_claude.dispatch(_args(tmp_path, **bad)) == 2
        assert not (tmp_path / "ws").exists(), bad


def test_an_oversized_evidence_file_is_a_two(tmp_path, _settings_and_commits):
    big = tmp_path / "evidence.txt"
    big.write_text("x" * 6145, encoding="utf-8")
    assert ask_claude.dispatch(_args(tmp_path, evidence_file=big)) == 2
    assert not (tmp_path / "ws").exists()


def test_a_hand_lane_picks_only_the_two_lanes(tmp_path, _settings_and_commits):
    # argparse choices already refuse opus/fable at the command line; a direct
    # call asking for one collapses to sonnet, never lifting the lane.
    assert ask_claude.dispatch(_args(tmp_path, lane="opus")) == 0
    state = qb.parse(
        (tmp_path / "ws" / "DemoRepo" / "docs" / "directives"
         / "Judgment_lane-pick_Directive.md").read_text(encoding="utf-8"))
    assert state.model == "sonnet"


def test_a_protected_repo_is_refused_and_nothing_is_written(
        tmp_path, _settings_and_commits, monkeypatch, capsys):
    from directive_queue_mcp import config as queue_config
    monkeypatch.setattr(queue_config, "PROTECTED_REPOS", frozenset({"Prot"}))
    for name in ("Prot", "prot"):
        assert ask_claude.dispatch(_args(tmp_path, repo=name)) == 2
    assert "protected" in capsys.readouterr().err
    assert not (tmp_path / "ws").exists()
    assert _settings_and_commits == []


def test_the_install_protected_list_is_refused_too(
        tmp_path, _settings_and_commits, monkeypatch):
    monkeypatch.setattr(ask_claude, "load_settings", lambda: SimpleNamespace(
        workspace=tmp_path / "ws", source=tmp_path / "agentflow.toml",
        protected=("InstallProt",)))
    assert ask_claude.dispatch(_args(tmp_path, repo="InstallProt")) == 2
    assert not (tmp_path / "ws").exists()
    assert _settings_and_commits == []


def test_a_repo_with_a_separator_or_dotdot_is_rejected(
        tmp_path, _settings_and_commits):
    for bad in ("a/b", "a" + chr(92) + "b", "..", "../x", "x..y", " "):
        assert ask_claude.dispatch(_args(tmp_path, repo=bad)) == 2, bad
    assert not (tmp_path / "ws").exists()
    assert _settings_and_commits == []
