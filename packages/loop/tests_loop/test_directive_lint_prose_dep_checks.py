"""directive_lint_prose_dep_checks tests: the prose-dep-no-row check's branches.

A dependency named only in prose (HOLD until/after, depends on, Lands
FIRST/SECOND) with no `Depends on` row is an error while the directive is
Draft, Queued or Approved - still cheap to fix - and silent on Review/Done
(not retroactively failed) and when the row already carries the name.

Same seam convention as test_directive_lint_checks.py: git probes and the
gates seams are injected fakes; only prose_deps.status_of touches the
filesystem, against tmp_path fixture directives - no live queue.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

# directive_lint must be imported first: it defines check/Finding/LintContext/
# CHECKS, then imports the check modules on its tail - importing the checks
# module first hits a partially-initialised circular import by design.
from agentflow_loop import directive_lint
from agentflow_loop import directive_lint_prose_dep_checks as dlp
from directive_queue_mcp import queue_block as qb

_P = Path("D.md")


def _seams():
    """A fake seam bundle; each entry defaults to the harmless answer."""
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


def _ctx(*, state=None, seams=None, workspace=None) -> directive_lint.LintContext:
    return directive_lint.LintContext(
        workspace_root=Path(workspace) if workspace is not None else Path("ws"),
        repo="DemoRepo", state=state, seams=seams or _seams())


def _state(status="Queued", depends_on=()):
    return qb.QueueState(status, "devin", depends_on=list(depends_on))


def _write_dep(tmp_path, name, status="Review", repo="DemoRepo"):
    dep = tmp_path / repo / "docs" / "directives" / name
    dep.parent.mkdir(parents=True, exist_ok=True)
    dep.write_text("# Dep\n\n" + qb.render(qb.QueueState(status, "devin")) + "\n",
                   encoding="utf-8")
    return dep


class TestSilentCases:
    def test_no_queue_block_is_silent(self):
        assert dlp._prose_dep_no_row("depends on `A.md`", _P, _ctx()) == []

    def test_no_dependency_wording_is_silent(self):
        text = "**Assignee:** devin. **Depends on:** none.\nBuild the thing.\n"
        assert dlp._prose_dep_no_row(text, _P, _ctx(state=_state("Queued"))) == []

    def test_the_row_carrying_the_name_is_silent(self):
        ctx = _ctx(state=_state("Queued", depends_on=["A.md"]))
        assert dlp._prose_dep_no_row("depends on `A.md`\n", _P, ctx) == []

    def test_a_fenced_example_is_silent(self):
        text = "```\ndepends on `A.md`\n```\n"
        assert dlp._prose_dep_no_row(text, _P, _ctx(state=_state("Approved"))) == []

    @pytest.mark.parametrize(
        "status", ["In progress", "Review", "Done", "Blocked", "Superseded"])
    def test_statuses_past_the_fix_window_are_silent(self, status):
        """Review/Done are not retroactively failed; In progress/Blocked runs
        already exist, so the row question is moot there too."""
        assert dlp._prose_dep_no_row("depends on `A.md`\n", _P,
                                     _ctx(state=_state(status))) == []


class TestErrorCases:
    @pytest.mark.parametrize("status", ["Draft", "Queued", "Approved"])
    def test_a_prose_dep_with_no_row_is_an_error(self, status, tmp_path):
        _write_dep(tmp_path, "A.md", "Review")
        hits = dlp._prose_dep_no_row("depends on `A.md`\n", _P,
                                     _ctx(state=_state(status),
                                          workspace=tmp_path))
        assert [f.level for f in hits] == ["error"]
        assert hits[0].code == "prose-dep-no-row"
        assert "A.md" in hits[0].message and "Review" in hits[0].message

    def test_the_hold_until_form_is_an_error(self, tmp_path):
        _write_dep(tmp_path, "A.md", "Queued")
        hits = dlp._prose_dep_no_row("HOLD until `A.md` merges.\n", _P,
                                     _ctx(state=_state("Draft"),
                                          workspace=tmp_path))
        assert [f.code for f in hits] == ["prose-dep-no-row"]

    def test_each_uncovered_dep_is_named_with_its_status(self, tmp_path):
        _write_dep(tmp_path, "A.md", "Review")
        hits = dlp._prose_dep_no_row(
            "depends on `A.md` and `Gone.md`\n", _P,
            _ctx(state=_state("Queued"), workspace=tmp_path))
        assert len(hits) == 1
        assert "A.md (status: Review)" in hits[0].message
        assert "Gone.md (status: not found)" in hits[0].message


def test_the_check_is_registered_and_runs_through_lint(tmp_path):
    """The module registered itself onto directive_lint.CHECKS at import, and
    lint() surfaces the finding for a Queued directive naming a dep in prose."""
    assert dlp._prose_dep_no_row in directive_lint.CHECKS
    ws = tmp_path / "ws"
    path = ws / "DemoRepo" / "docs" / "directives" / "D.md"
    path.parent.mkdir(parents=True)
    _write_dep(ws, "A.md", "Review")
    path.write_text("# D\n\ndepends on `A.md`\n\n"
                    + qb.render(_state("Queued")) + "\n", encoding="utf-8")
    result = directive_lint.lint(path, workspace_root=ws, repo="DemoRepo",
                               seams=_seams())
    hits = [f for f in result.findings if f.code == "prose-dep-no-row"]
    assert [f.level for f in hits] == ["error"]
    assert "A.md (status: Review)" in hits[0].message
