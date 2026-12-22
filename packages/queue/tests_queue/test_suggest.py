"""suggest_grant: one vetted draft per refused call — a rule the sandbox
validator accepts, or the not-grantable finding. allow/deny/copy_roots/
download_hosts are injected empty so the answer never depends on the
install's live devin_rules.json."""

import pytest

from directive_queue_mcp import sandbox, suggest

EMPTY = dict(allow=[], deny=[], copy_roots=[], download_hosts=[])


def test_the_not_grantable_text_is_exact():
    assert suggest.NOT_GRANTABLE == "not grantable - rewrite the step or reassign"


def test_a_grantable_exec_drafts_an_exec_rule_the_validator_accepts():
    draft = suggest.suggest_grant({"command": "uv run pytest -q"}, **EMPTY)
    assert draft == "Exec(uv run pytest -q)"
    assert sandbox.validate([draft], **EMPTY) == []


def test_commands_are_whitespace_collapsed_into_the_rule():
    assert suggest.suggest_grant(
        {"command": "uv   run   pytest\n\t-q"}, **EMPTY) == "Exec(uv run pytest -q)"


def test_a_tool_failure_object_reads_like_a_row_dict():
    class Failure:                                   # registry.ToolFailure-like
        command = "uv run pytest -q"
        target = None
    assert suggest.suggest_grant(Failure(), **EMPTY) == "Exec(uv run pytest -q)"


def test_python_dash_c_is_never_a_grant():
    assert suggest.suggest_grant(
        {"command": 'python -c "print(1)"'}, **EMPTY) == suggest.NOT_GRANTABLE


def test_a_bare_interpreter_is_never_a_grant():
    for cmd in ("python", "python3", "node"):
        assert suggest.suggest_grant({"command": cmd}, **EMPTY) == suggest.NOT_GRANTABLE


def test_git_push_is_never_a_grant():
    for cmd in ("git push", "git push -u origin b", "git --git-dir=.git push"):
        assert suggest.suggest_grant({"command": cmd}, **EMPTY) == suggest.NOT_GRANTABLE


def test_a_shell_call_is_never_a_grant():
    assert suggest.suggest_grant(
        {"command": "bash -c 'rm -rf x'"}, **EMPTY) == suggest.NOT_GRANTABLE


def test_a_write_outside_the_worktree_drafts_a_read_rule(tmp_path):
    target = str(tmp_path / "helper.py")
    draft = suggest.suggest_grant(
        {"command": None, "target": target}, worktree="C:/wt", **EMPTY)
    assert draft == f"Read({target})"
    assert sandbox.validate([draft], **EMPTY) == []


def test_any_absolute_target_drafts_a_read_rule_without_a_worktree(tmp_path):
    target = str(tmp_path / "helper.py")
    assert suggest.suggest_grant(
        {"command": None, "target": target}, worktree=None, **EMPTY) == f"Read({target})"


def test_an_inside_worktree_or_relative_target_drafts_nothing(tmp_path):
    assert suggest.suggest_grant(
        {"command": None, "target": str(tmp_path / "in.py")},
        worktree=str(tmp_path), **EMPTY) == suggest.NOT_GRANTABLE
    assert suggest.suggest_grant(
        {"command": None, "target": "docs/x.md"}, **EMPTY) == suggest.NOT_GRANTABLE


def test_no_command_and_no_target_is_not_grantable():
    assert suggest.suggest_grant({"command": None, "target": None}, **EMPTY) == \
        suggest.NOT_GRANTABLE
    assert suggest.suggest_grant({}, **EMPTY) == suggest.NOT_GRANTABLE


def test_a_validator_refusal_means_not_grantable(monkeypatch):
    monkeypatch.setattr(sandbox, "validate", lambda rules, **kw: ["refused: x"])
    assert suggest.suggest_grant({"command": "uv run pytest"}, **EMPTY) == \
        suggest.NOT_GRANTABLE


def test_a_validator_exception_means_not_grantable(monkeypatch):
    def boom(*a, **k):
        raise OSError("rules file gone")
    monkeypatch.setattr(sandbox, "validate", boom)
    assert suggest.suggest_grant({"command": "uv run pytest"}, **EMPTY) == \
        suggest.NOT_GRANTABLE


def test_nothing_is_written_anywhere(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    suggest.suggest_grant({"command": "uv run pytest"}, **EMPTY)
    suggest.suggest_grant({"command": "git push"}, **EMPTY)
    assert list(tmp_path.iterdir()) == []
