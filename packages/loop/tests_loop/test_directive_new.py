"""directive_new tests: `agentflow directive new` renders a formulaic directive
from templates/<kind>.md - every kind carries the eight named sections (including
the new `Forbidden Actions`/`Required from User` headings), judgment fields stay
`<!-- FILL: ... -->` unless supplied, and a rendered file parses as a real queue
row and lints clean of the two named-field warnings.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import cli, directive_lint, directive_new
from directive_queue_mcp import queue_block as qb


# --- fixtures ------------------------------------------------------------------

_KINDS = directive_new.KINDS

_EIGHT_SECTIONS = (
    "Why this exists",
    "Scope",
    "The work",
    "What NOT to do",
    "Forbidden Actions",
    "Required from User",
    "Verification",
    "Completion criteria",
)


def write_config(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f"""
[install]
name = "t"
workspace = "{ws.as_posix()}"
state_dir = "{(tmp_path / 'state').as_posix()}"
[approvers]
humans = ["robert"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "o"
[accounts.devin]
team_id = "d"
""", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    return ws


def _seams():
    """The lint seams faked to harmless answers, same convention as
    test_directive_lint.py's own fixture."""
    return SimpleNamespace(
        gates=SimpleNamespace(
            read_state=lambda p: None,
            default_branch=lambda repo_root: "main",
            merged=lambda repo_root, branch, into: False,
        ),
        git=lambda repo, *a: (0, ""),
        read_state=lambda p: None,
        read_text=lambda p: None,
        directive_files=lambda ws, protected: [],
    )


def _full_fields() -> dict:
    return {
        "title": "A fully filled demo directive",
        "why_this_exists": "Because the demo's run died and needs a verdict.",
        "scope": "The demo branch and nothing else.",
        "the_work": "1. Do the demo thing.\n2. Prove it with its test.",
        "what_not_to_do": "Don't widen the demo's scope.",
        "forbidden_actions": "- Never touch the demo's sibling branch.",
        "required_from_user": "Approve or reject; nothing else.",
        "verification": "uv run pytest -q",
        # a fully-filled criterion carries the review gate's <!-- test: --> tag -
        # untagged criteria now draw the criteria-tests lint warning
        "completion_criteria": "2. The demo thing is done. <!-- test: tests/test_demo.py::test_demo -->",
        "assigned_to": "devin",
        "model": "swe-2-high",
        "date": "2026-09-26",
        "actor": "test-actor",
        "repo": "DemoRepo",
        "from_ref": "directive/demo",
    }


# --- render() --------------------------------------------------------------------


@pytest.mark.parametrize("kind", _KINDS)
def test_every_kind_renders_all_eight_named_sections(kind):
    text = directive_new.render(kind)
    for section in _EIGHT_SECTIONS:
        assert section in text, f"{kind}: missing {section!r}"


@pytest.mark.parametrize("kind", _KINDS)
def test_judgment_fields_stay_fill_markers_when_unsupplied(kind):
    text = directive_new.render(kind)
    assert "<!-- FILL: why_this_exists -->" in text
    assert "<!-- FILL: the_work -->" in text


@pytest.mark.parametrize("kind", _KINDS)
def test_supplied_fields_render_verbatim(kind):
    text = directive_new.render(kind, why_this_exists="the why, verbatim",
                                the_work="1. the work, verbatim")
    assert "the why, verbatim" in text
    assert "1. the work, verbatim" in text
    assert "<!-- FILL: why_this_exists -->" not in text
    assert "<!-- FILL: the_work -->" not in text


@pytest.mark.parametrize("kind", _KINDS)
def test_every_kind_renders_a_parseable_draft_queue_block(kind):
    state = qb.parse(directive_new.render(kind))
    assert state is not None
    assert state.status == "Draft"
    assert state.model == "swe-2-high"


def test_an_unknown_kind_is_a_value_error():
    with pytest.raises(ValueError):
        directive_new.render("no-such-kind")


def test_mechanical_fields_default_to_real_values():
    text = directive_new.render("salvage")
    assert "<!-- FILL: model -->" not in text
    assert "<!-- FILL: assigned_to -->" not in text
    assert "| Model | swe-2-high |" in text


# --- filename --------------------------------------------------------------------


def test_filename_prefers_file_then_title_then_from(tmp_path):
    assert directive_new.filename_for("salvage", file_arg="Named_Directive.md") \
        == "Named_Directive.md"
    assert directive_new.filename_for("salvage", title="salvage the demo") \
        == "Salvage_The_Demo_Directive.md"
    assert directive_new.filename_for("salvage", from_ref="directive/demo-branch") \
        == "Salvage_Demo_Branch_Directive.md"
    with pytest.raises(ValueError):
        directive_new.filename_for("salvage", file_arg="nested/name.md")


# --- the CLI command ---------------------------------------------------------------


def test_directive_new_writes_a_draft_under_the_repo(tmp_path, monkeypatch, capsys):
    ws = write_config(tmp_path, monkeypatch)
    (ws / "DemoRepo").mkdir()
    rc = cli.main(["directive", "new", "--kind", "salvage",
                   "--from", "directive/stalled-demo", "--repo", "DemoRepo"])
    assert rc == 0
    [path] = list((ws / "DemoRepo" / "docs" / "directives").glob("*.md"))
    assert path.name == "Salvage_Stalled_Demo_Directive.md"
    text = path.read_text(encoding="utf-8")
    for section in _EIGHT_SECTIONS:
        assert section in text, f"missing {section!r}"
    state = qb.parse(text)
    assert state is not None and state.status == "Draft"
    assert "directive/stalled-demo" in text
    assert "<!-- FILL: why_this_exists -->" in text
    assert "<!-- FILL: the_work -->" in text


def test_directive_new_refuses_an_unknown_repo(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    rc = cli.main(["directive", "new", "--kind", "salvage", "--repo", "Nowhere"])
    assert rc == 2
    assert "Nowhere" in capsys.readouterr().err


def test_directive_new_refuses_to_fill_judgment_fields(tmp_path, monkeypatch, capsys):
    ws = write_config(tmp_path, monkeypatch)
    (ws / "DemoRepo").mkdir()
    for field in directive_new.JUDGMENT_FIELDS:
        rc = cli.main(["directive", "new", "--kind", "salvage", "--repo", "DemoRepo",
                       "--set", f"{field}=written by a flag"])
        assert rc == 2
        assert field in capsys.readouterr().err
    assert not (ws / "DemoRepo" / "docs").exists() or \
        not list((ws / "DemoRepo" / "docs" / "directives").glob("*.md"))


def test_directive_new_refuses_to_overwrite(tmp_path, monkeypatch, capsys):
    ws = write_config(tmp_path, monkeypatch)
    (ws / "DemoRepo").mkdir()
    argv = ["directive", "new", "--kind", "requeue", "--repo", "DemoRepo",
            "--title", "same"]
    assert cli.main(argv) == 0
    assert cli.main(argv) == 2
    assert "already exists" in capsys.readouterr().err


def test_directive_new_refuses_an_unknown_assignee(tmp_path, monkeypatch, capsys):
    ws = write_config(tmp_path, monkeypatch)
    (ws / "DemoRepo").mkdir()
    rc = cli.main(["directive", "new", "--kind", "salvage", "--repo", "DemoRepo",
                   "--assignee", "nobody-real"])
    assert rc == 2
    assert "nobody-real" in capsys.readouterr().err


def test_directive_new_set_fills_a_named_field(tmp_path, monkeypatch):
    ws = write_config(tmp_path, monkeypatch)
    (ws / "DemoRepo").mkdir()
    rc = cli.main(["directive", "new", "--kind", "review", "--repo", "DemoRepo",
                   "--set", "scope=just the demo diff"])
    assert rc == 0
    [path] = list((ws / "DemoRepo" / "docs" / "directives").glob("*.md"))
    assert "just the demo diff" in path.read_text(encoding="utf-8")


# --- the rendered file lints clean on the named fields -------------------------------


@pytest.mark.parametrize("kind", _KINDS)
def test_a_fully_filled_render_lints_without_named_field_warnings(
        tmp_path, monkeypatch, kind):
    import directive_queue_mcp.service as qservice
    # the catalog snapshot is install state, not the render's property
    monkeypatch.setattr(qservice, "_model_row_error", lambda state: None)
    ws = tmp_path / "ws"
    path = ws / "DemoRepo" / "docs" / "directives" / "Demo_Directive.md"
    path.parent.mkdir(parents=True)
    # the criteria line's <!-- test: --> tag names this file; the citations
    # check resolves it against the checkout
    test_file = ws / "DemoRepo" / "tests" / "test_demo.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_demo():\n    pass\n", encoding="utf-8")
    path.write_text(directive_new.render(kind, **_full_fields()), encoding="utf-8")
    result = directive_lint.lint(path, workspace_root=ws, repo="DemoRepo",
                               seams=_seams())
    assert result.findings == []


@pytest.mark.parametrize("kind", _KINDS)
def test_an_unfilled_render_still_carries_both_named_sections(tmp_path, kind):
    text = directive_new.render(kind)
    assert "## Forbidden Actions" in text
    assert "## Required from User" in text


# --- the devin assignee default (Default_Assignee_Devin) -----------------------


def test_no_assignee_defaults_to_devin(tmp_path, monkeypatch, capsys):
    ws = write_config(tmp_path, monkeypatch)
    (ws / "DemoRepo").mkdir()
    rc = cli.main(["directive", "new", "--kind", "salvage", "--repo", "DemoRepo"])
    assert rc == 0
    [path] = list((ws / "DemoRepo" / "docs" / "directives").glob("*.md"))
    assert "| Assigned to | devin |" in path.read_text(encoding="utf-8")
    assert "assignee defaulted to devin" in capsys.readouterr().out


@pytest.mark.parametrize("who", ["robert", "claude-cloud", "devin"])
def test_an_explicit_assignee_is_kept(tmp_path, monkeypatch, capsys, who):
    ws = write_config(tmp_path, monkeypatch)
    (ws / "DemoRepo").mkdir()
    rc = cli.main(["directive", "new", "--kind", "salvage", "--repo", "DemoRepo",
                   "--title", f"keep {who}", "--assignee", who])
    assert rc == 0
    [path] = list((ws / "DemoRepo" / "docs" / "directives").glob("*.md"))
    assert f"| Assigned to | {who} |" in path.read_text(encoding="utf-8")
    assert "defaulted" not in capsys.readouterr().out


def test_fields_from_args_defaults_assignee_to_devin():
    assert directive_new._fields_from_args(SimpleNamespace())["assigned_to"] == "devin"
    assert directive_new._fields_from_args(
        SimpleNamespace(assignee="robert"))["assigned_to"] == "robert"
    assert directive_new._fields_from_args(
        SimpleNamespace(assignee="claude-cloud"))["assigned_to"] == "claude-cloud"
