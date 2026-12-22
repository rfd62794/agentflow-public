"""directive_lint_ratchet_checks tests: the ratchet-headroom check's branches —
base line counts from injected git fakes, the grow:/baseline-ok: markers, and
the new-file/tests_*/baselined/non-.py skips.

Same seam convention as test_directive_lint_checks.py: git probes and the
gates seams are injected fakes, so no test touches a live queue or a real repo.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

# directive_lint must be imported first: it defines check/Finding/LintContext/
# CHECKS, then imports the checks modules on its tail — importing a checks
# module first hits a partially-initialised circular import by design.
from agentflow_loop import directive_lint
from agentflow_loop import directive_lint_ratchet_checks as dlr
from directive_queue_mcp import queue_block as qb

_P = Path("D.md")


def _seams(git=None, default_branch="main"):
    """A fake seam bundle; each entry defaults to the harmless answer."""
    return SimpleNamespace(
        gates=SimpleNamespace(
            read_state=lambda p: None,
            default_branch=lambda repo_root: default_branch,
            merged=lambda repo_root, branch, into: False,
        ),
        git=git or (lambda repo, *a: (0, "")),
        read_state=lambda p: None,
        read_text=lambda p: None,
        directive_files=lambda ws, protected: [],
    )


def _ctx(*, state=None, seams=None, repo="DemoRepo", workspace=None) -> dlr.LintContext:
    return dlr.LintContext(
        workspace_root=Path(workspace) if workspace is not None else Path("ws"),
        repo=repo, state=state, seams=seams or _seams())


def _git_at_base(files, base="main"):
    """rev-parse resolves `base` (only it); `git show <base>:<path>` serves `files`."""
    def git(repo, *args):
        if args[0] == "rev-parse":
            return (0, "a000\n") if args[-1] == base else (128, "")
        if args[0] == "show":
            ref, _, token = args[-1].partition(":")
            if ref == base and token in files:
                return (0, files[token])
            return (128, "fatal: path does not exist\n")
        return (0, "")
    return git


def _directive(scope_body: str, extra: str = "") -> str:
    return ("# Demo\n\n## Why this exists\n\nx\n\n## Scope\n\n"
            + scope_body
            + "\n## Verification\n\nuv run pytest -q\n\n" + extra)


def _run(text, git, **kw):
    return dlr._ratchet_headroom(text, _P, _ctx(seams=_seams(git=git), **kw))


def test_the_check_registers_on_the_shared_registry():
    assert dlr._ratchet_headroom in directive_lint.CHECKS


class TestScopeAndMeasure:
    def test_a_file_one_line_under_the_cap_warns(self):
        git = _git_at_base({"pkg/a.py": "x = 1\n" * 599})
        hits = _run(_directive("1. Edit `pkg/a.py`.\n"), git)
        assert [f.code for f in hits] == ["ratchet-headroom"]
        assert "599" in hits[0].message and "+30" in hits[0].message
        assert "629" in hits[0].message

    def test_a_comfortable_file_stays_quiet(self):
        git = _git_at_base({"pkg/a.py": "x = 1\n" * 500})
        assert _run(_directive("1. Edit `pkg/a.py`.\n"), git) == []

    def test_a_path_cited_twice_warns_once(self):
        git = _git_at_base({"pkg/a.py": "x = 1\n" * 599})
        hits = _run(_directive("1. Edit `pkg/a.py` and `pkg/a.py` again.\n"), git)
        assert len(hits) == 1

    def test_paths_cited_outside_the_scope_section_do_not_count(self):
        text = ("# D\n\n## Why this exists\n\n`pkg/huge.py` sits near the cap.\n\n"
                "## Scope\n\n1. Edit `pkg/calm.py`.\n\n## Verification\n\nx\n")
        git = _git_at_base({"pkg/huge.py": "x\n" * 599, "pkg/calm.py": "x\n" * 100})
        assert _run(text, git) == []

    def test_the_base_branch_row_chooses_the_ref(self):
        git = _git_at_base({"pkg/a.py": "x\n" * 599}, base="release/1.0")
        state = qb.QueueState("Queued", "devin", base_branch="release/1.0")
        hits = _run(_directive("1. Edit `pkg/a.py`.\n"), git, state=state)
        assert [f.code for f in hits] == ["ratchet-headroom"]
        assert "at release/1.0" in hits[0].message


class TestMarkers:
    def test_a_grow_marker_raises_the_estimate(self):
        text = _directive("1. Edit `pkg/a.py`.\n",
                          extra="Growth is declared: <!-- grow: pkg/a.py +120 -->\n")
        git = _git_at_base({"pkg/a.py": "x = 1\n" * 500})
        hits = _run(text, git)
        assert [f.code for f in hits] == ["ratchet-headroom"]
        assert "+120" in hits[0].message and "620" in hits[0].message

    def test_baseline_ok_silences_that_file(self):
        text = _directive("1. Edit `pkg/a.py`.\n",
                          extra="<!-- baseline-ok: pkg/a.py -->\n")
        git = _git_at_base({"pkg/a.py": "x = 1\n" * 599})
        assert _run(text, git) == []

    def test_baseline_ok_for_another_file_does_not_silence(self):
        text = _directive("1. Edit `pkg/a.py` and `pkg/b.py`.\n",
                          extra="<!-- baseline-ok: pkg/b.py -->\n")
        git = _git_at_base({"pkg/a.py": "x\n" * 599, "pkg/b.py": "x\n" * 599})
        hits = _run(text, git)
        assert [f.code for f in hits] == ["ratchet-headroom"]
        assert "pkg/a.py" in hits[0].message and "pkg/b.py" not in hits[0].message


class TestSkips:
    def test_a_new_file_missing_at_base_produces_nothing(self):
        git = _git_at_base({})
        assert _run(_directive("1. Add `pkg/new.py`.\n"), git) == []

    def test_a_tests_dir_path_produces_nothing(self):
        git = _git_at_base({"pkg/tests_loop/test_a.py": "x\n" * 599})
        assert _run(_directive("1. Edit `pkg/tests_loop/test_a.py`.\n"), git) == []

    def test_an_already_baselined_path_produces_nothing(self):
        files = {"pkg/a.py": "x\n" * 599,
                 dlr._BASELINE: "# frozen\nsize: pkg/a.py\n"}
        assert _run(_directive("1. Edit `pkg/a.py`.\n"), _git_at_base(files)) == []

    def test_a_markdown_path_produces_nothing(self):
        git = _git_at_base({"docs/a.md": "x\n" * 700})
        assert _run(_directive("1. Edit `docs/a.md`.\n"), git) == []


class TestFindingShape:
    def test_the_finding_is_a_warning_naming_both_remedies(self):
        git = _git_at_base({"pkg/a.py": "x\n" * 599})
        (hit,) = _run(_directive("1. Edit `pkg/a.py`.\n"), git)
        assert hit.level == "warning" and hit.code == "ratchet-headroom"
        assert "new module" in hit.message
        assert "size: pkg/a.py" in hit.message
        assert "violations-baseline.txt" in hit.message


class TestSeamFailures:
    def test_an_erroring_git_seam_produces_no_finding_and_no_crash(self):
        def boom(repo, *a):
            raise RuntimeError("git is down")
        assert _run(_directive("1. Edit `pkg/a.py`.\n"), boom) == []

    def test_no_resolvable_base_measures_the_checkout(self, tmp_path):
        target = tmp_path / "DemoRepo" / "pkg" / "a.py"
        target.parent.mkdir(parents=True)
        target.write_text("x\n" * 599, encoding="utf-8")
        nothing_resolves = lambda repo, *a: (128, "")
        ctx = _ctx(seams=_seams(git=nothing_resolves), workspace=tmp_path)
        hits = dlr._ratchet_headroom(_directive("1. Edit `pkg/a.py`.\n"), _P, ctx)
        assert [f.code for f in hits] == ["ratchet-headroom"]
        assert "in the checkout" in hits[0].message
