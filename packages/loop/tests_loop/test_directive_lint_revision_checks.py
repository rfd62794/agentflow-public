"""directive_lint_revision_checks tests: the -rN carry-over check's branches.

A `Branch` row ending in `-r<N>` means someone re-cut the branch from main and
the revision must carry the original's real commits (Decision_Telemetry's -r2
held only queue bookkeeping while the work sat on the un-suffixed branch).
The error/warning split: a sibling still holding real commits the revision
lacks is an error naming the shas to carry over; a revision with no real diff
and a clean-or-absent sibling is only a warning (a fresh -r2 is legitimately
empty before its run).

Same seam convention as test_directive_lint_checks.py: git probes and the gates
seams are injected fakes, so no test touches a live queue or a real repo.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

# directive_lint must be imported first: it defines check/Finding/LintContext/
# CHECKS, then imports the check modules on its tail — importing the checks
# module first hits a partially-initialised circular import by design.
from agentflow_loop import directive_lint
from agentflow_loop import directive_lint_revision_checks as dlr
from directive_queue_mcp import queue_block as qb

_P = Path("D.md")


def _seams(git=None):
    """A fake seam bundle; each entry defaults to the harmless answer."""
    return SimpleNamespace(
        gates=SimpleNamespace(
            read_state=lambda p: None,
            default_branch=lambda repo_root: "main",
            merged=lambda repo_root, branch, into: False,
        ),
        git=git or (lambda repo, *a: (0, "")),
        read_state=lambda p: None,
        read_text=lambda p: None,
        directive_files=lambda ws, protected: [],
    )


def _ctx(*, state=None, seams=None) -> directive_lint.LintContext:
    return directive_lint.LintContext(
        workspace_root=Path("ws"), repo="DemoRepo", state=state,
        seams=seams or _seams())


def _git(*, resolves=(), rev_list=None, diff_tree=None):
    """rev-parse resolves refs in `resolves`; rev-list answers by arg tuple;
    diff-tree answers touched paths by sha."""
    rev_list = rev_list or {}
    diff_tree = diff_tree or {}

    def git(repo, *args):
        if args[0] == "rev-parse":
            return (0, f"sha-{args[-1]}\n") if args[-1] in resolves else (128, "")
        if args[0] == "rev-list":
            return (0, "\n".join(rev_list.get(tuple(args[1:]), ())))
        if args[0] == "diff-tree":
            return (0, diff_tree.get(args[-1], ""))
        return (0, "")

    return git


def _state(branch="directive/demo-x-r2", **kw):
    return qb.QueueState("In progress", "devin", branch, **kw)


class TestSkipCases:
    def test_no_state_or_no_branch_is_silent(self):
        assert dlr._branch_revision_empty("", _P, _ctx()) == []
        ctx = _ctx(state=qb.QueueState("In progress", "devin"))
        assert dlr._branch_revision_empty("", _P, ctx) == []

    def test_a_branch_without_the_rN_suffix_is_silent(self):
        ctx = _ctx(state=_state(branch="directive/demo-x"))
        assert dlr._branch_revision_empty("", _P, ctx) == []

    def test_an_unresolvable_branch_is_silent(self):
        ctx = _ctx(state=_state(), seams=_seams(git=_git()))
        assert dlr._branch_revision_empty("", _P, ctx) == []

    def test_a_revision_carrying_real_work_is_clean(self):
        git = _git(resolves={"directive/demo-x-r2", "main"},
                   rev_list={("main..directive/demo-x-r2",): ["c1"]},
                   diff_tree={"c1": "pkg/real.py\n"})
        ctx = _ctx(state=_state(), seams=_seams(git=git))
        assert dlr._branch_revision_empty("", _P, ctx) == []


class TestErrorAndWarning:
    def test_a_sibling_holding_real_work_the_revision_lacks_is_an_error(self):
        git = _git(resolves={"directive/demo-x-r2", "directive/demo-x", "main"},
                   rev_list={("main..directive/demo-x-r2",): ["c1"],
                             ("directive/demo-x", "^directive/demo-x-r2", "^main"):
                                 ["s1", "s2"]},
                   diff_tree={"c1": "docs/directives/D.md\n",
                              "s1": "pkg/real.py\n",
                              "s2": "docs/directives/D.md\n"})
        hits = dlr._branch_revision_empty("", _P,
                                          _ctx(state=_state(), seams=_seams(git=git)))
        assert [f.level for f in hits] == ["error"]
        assert hits[0].code == "branch-revision-empty"
        assert "directive/demo-x" in hits[0].message
        assert "carry over: s1" in hits[0].message

    def test_sibling_commits_already_on_the_base_do_not_error(self):
        """The sibling's real commits are all reachable from the base already -
        nothing is stranded, so only the empty-revision warning applies."""
        git = _git(resolves={"directive/demo-x-r2", "directive/demo-x", "main"},
                   rev_list={("main..directive/demo-x-r2",): [],
                             ("directive/demo-x", "^directive/demo-x-r2", "^main"):
                                 ["s1"]},
                   diff_tree={"s1": "docs/directives/D.md\n"})
        hits = dlr._branch_revision_empty("", _P,
                                          _ctx(state=_state(), seams=_seams(git=git)))
        assert [f.level for f in hits] == ["warning"]
        assert hits[0].code == "branch-revision-empty"
        assert "no non-queue diff yet" in hits[0].message

    def test_an_absent_sibling_warns(self):
        """A fresh -r2 before its run is legitimately empty: warning, not error."""
        git = _git(resolves={"directive/demo-x-r2", "main"},
                   rev_list={("main..directive/demo-x-r2",): []})
        hits = dlr._branch_revision_empty("", _P,
                                          _ctx(state=_state(), seams=_seams(git=git)))
        assert [f.level for f in hits] == ["warning"]
        assert "no non-queue diff yet" in hits[0].message


def test_the_check_is_registered_and_runs_through_lint(tmp_path):
    """The module registered itself onto directive_lint.CHECKS at import, and
    lint() surfaces the finding for an -rN directive."""
    assert dlr._branch_revision_empty in directive_lint.CHECKS
    ws = tmp_path / "ws"
    path = ws / "DemoRepo" / "docs" / "directives" / "D.md"
    path.parent.mkdir(parents=True)
    path.write_text("# D\n\n" + qb.render(_state()) + "\n", encoding="utf-8")
    git = _git(resolves={"directive/demo-x-r2", "directive/demo-x", "main"},
               rev_list={("main..directive/demo-x-r2",): [],
                         ("directive/demo-x", "^directive/demo-x-r2", "^main"): ["s1"]},
               diff_tree={"s1": "pkg/real.py\n"})
    result = directive_lint.lint(path, workspace_root=ws, repo="DemoRepo",
                               seams=_seams(git=git))
    hits = [f for f in result.findings if f.code == "branch-revision-empty"]
    assert [f.level for f in hits] == ["error"] and "carry over: s1" in hits[0].message
