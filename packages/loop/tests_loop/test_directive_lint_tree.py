"""directive_lint_tree tests: which tree a cited path is judged against.

Throwaway git repos under tmp_path (live checkout on one tree, the directive's
branch tree on another, a bare "origin" ahead of a stale local main) — the
failures Lint_Cited_Path_Root exists for: a cited file that only exists on the
branch, on the fetched origin/<base>, or uncommitted in the worktree was flagged
missing. The git seam is the real `directive_lint._git`; the count/degrade tests
inject fakes.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

# directive_lint first, same load-order convention as the other lint tests.
from agentflow_loop import directive_lint
from agentflow_loop import directive_lint_checks as dlc
from agentflow_loop import directive_lint_tree as dlt
from directive_queue_mcp import queue_block as qb


def _seams(git=None, states=None, texts=None, files=None, default_branch="main"):
    return SimpleNamespace(
        gates=SimpleNamespace(
            read_state=lambda p: (states or {}).get(str(Path(p))),
            default_branch=lambda repo_root: default_branch,
            merged=lambda repo_root, branch, into: False,
        ),
        git=git or (lambda repo, *a: (0, "")),
        read_state=lambda p: (states or {}).get(str(Path(p))),
        read_text=lambda p: (texts or {}).get(str(Path(p))),
        directive_files=lambda ws, protected: list(files or []),
    )


def _ctx(*, state=None, seams=None, repo="DemoRepo", workspace):
    return dlc.LintContext(
        workspace_root=Path(workspace), repo=repo, state=state,
        seams=seams or _seams(), protected=frozenset(), max_behind=200)


@pytest.fixture(autouse=True)
def _clear_tree_cache():
    """_citations bypasses lint()'s cache reset when called directly."""
    dlt.clear_tree_cache()
    yield


def _sh(repo: Path | None, *args: str) -> str:
    cmd = ["git"] + (["-C", str(repo)] if repo else []) + list(args)
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, f"{cmd}: {r.stderr}"
    return r.stdout


def _commit(repo: Path, msg: str) -> None:
    flags = ["-c", "user.email=t@t", "-c", "user.name=t"]
    _sh(repo, *flags, "add", "-A")
    _sh(repo, *flags, "commit", "-m", msg)


def _make_repo(tmp_path: Path) -> Path:
    """A live checkout at tmp_path/ws/DemoRepo, main carrying pkg/a.py."""
    live = tmp_path / "ws" / "DemoRepo"
    _sh(None, "init", "-b", "main", str(live))
    (live / "pkg").mkdir(parents=True)
    (live / "pkg" / "a.py").write_text("def a():\n    pass\n", encoding="utf-8")
    _commit(live, "seed")
    return live


def _add_worktree(live: Path, wt: Path, branch="directive/x") -> Path:
    _sh(live, "worktree", "add", "-b", branch, str(wt), "main")
    return wt


def _write_directive(root: Path, text: str, name="D.md") -> Path:
    d = root / "docs" / "directives" / name
    d.parent.mkdir(parents=True, exist_ok=True)
    d.write_text(text, encoding="utf-8")
    return d


_STATE = qb.QueueState("In progress", "devin")


class TestTreeResolution:
    """Real repos: the lookup order the live checkout's own refs could not see."""

    def test_a_file_on_the_branch_tree_is_not_missing(self, tmp_path):
        live = _make_repo(tmp_path)
        wt = _add_worktree(live, tmp_path / "wt")
        (wt / "pkg" / "b.py").write_text("def b():\n    pass\n", encoding="utf-8")
        _commit(wt, "add b on the branch")
        (wt / "pkg" / "b.py").unlink()   # HEAD's tree must carry it, not the disk
        d = _write_directive(wt, "edits `pkg/b.py`\n")
        ctx = _ctx(state=_STATE, seams=_seams(git=directive_lint._git),
                   workspace=tmp_path / "ws")
        findings = dlc._citations("edits `pkg/b.py`\n", d, ctx)
        assert "cited-path" not in {f.code for f in findings}

    def test_a_fetched_origin_base_beats_a_stale_local_main(self, tmp_path):
        live = _make_repo(tmp_path)
        remote = tmp_path / "remote.git"
        _sh(None, "init", "--bare", "-b", "main", str(remote))
        _sh(live, "remote", "add", "origin", str(remote))
        _sh(live, "push", "-u", "origin", "main")
        other = tmp_path / "other"
        _sh(None, "clone", str(remote), str(other))
        (other / "pkg" / "b.py").write_text("def b():\n    pass\n", encoding="utf-8")
        _commit(other, "add b upstream")
        _sh(other, "push", "origin", "main")
        _sh(live, "fetch", "origin")     # origin/main has b.py; local main is stale
        d = _write_directive(live, "edits `pkg/b.py`\n")
        ctx = _ctx(state=_STATE, seams=_seams(git=directive_lint._git),
                   workspace=tmp_path / "ws")
        findings = dlc._citations("edits `pkg/b.py`\n", d, ctx)
        assert "cited-path" not in {f.code for f in findings}

    def test_an_uncommitted_worktree_file_resolves_first(self, tmp_path):
        live = _make_repo(tmp_path)
        wt = _add_worktree(live, tmp_path / "wt")
        (wt / "pkg" / "w.py").write_text("x = 1\n", encoding="utf-8")  # uncommitted
        d = _write_directive(wt, "edits `pkg/w.py`\n")
        ctx = _ctx(state=_STATE, seams=_seams(git=directive_lint._git),
                   workspace=tmp_path / "ws")
        findings = dlc._citations("edits `pkg/w.py`\n", d, ctx)
        assert "cited-path" not in {f.code for f in findings}

    def test_a_path_missing_everywhere_still_warns(self, tmp_path):
        live = _make_repo(tmp_path)
        d = _write_directive(live, "edits `pkg/gone.py`\n")
        ctx = _ctx(state=_STATE, seams=_seams(git=directive_lint._git),
                   workspace=tmp_path / "ws")
        hit = [f for f in dlc._citations("edits `pkg/gone.py`\n", d, ctx)
               if f.code == "cited-path"]
        assert hit and "at main" in hit[0].message


class TestDeclaredNew:
    """Every "this directive creates it" spelling exempts the citation."""

    @pytest.mark.parametrize("text", [
        "<!-- new: pkg/n1.py -->\ncreates `pkg/n1.py`\n",
        "New file `pkg/n2.py` handles it\n",
        "the new module `pkg/n3.py` lives here\n",
        "a new test `pkg/n4.py` covers it\n",
        "`pkg/n5.py` (new) is created here\n",
        "## Scope\n- New: `pkg/n6.py`\n",
    ])
    def test_declared_new_paths_are_not_flagged(self, tmp_path, text):
        nothing_resolves = lambda repo, *a: (128, "")
        ctx = _ctx(state=_STATE, seams=_seams(git=nothing_resolves),
                   workspace=tmp_path)
        findings = dlc._citations(text, Path("D.md"), ctx)
        assert "cited-path" not in {f.code for f in findings}

    def test_a_new_tag_for_a_different_path_does_not_exempt(self, tmp_path):
        nothing_resolves = lambda repo, *a: (128, "")
        ctx = _ctx(state=_STATE, seams=_seams(git=nothing_resolves),
                   workspace=tmp_path)
        findings = dlc._citations(
            "<!-- new: pkg/n1.py -->\nedits `pkg/other.py`\n", Path("D.md"), ctx)
        assert "cited-path" in {f.code for f in findings}

    def test_a_create_lead_in_declares_its_listed_paths(self):
        text = ("**Create:**\n"
                "- `pkg/c1.py` — the module\n"
                "- `pkg/c2.py` — its tests\n")
        assert dlt.declared_new_paths(text) == {"pkg/c1.py", "pkg/c2.py"}

    def test_a_new_files_fenced_block_is_declared(self):
        text = ("New files:\n"
                "```\n"
                "pkg/f1.py\n"
                "pkg/f2.py\n"
                "```\n")
        assert dlt.declared_new_paths(text) == {"pkg/f1.py", "pkg/f2.py"}

    def test_a_bullet_after_the_block_ends_is_not_declared(self):
        text = ("**Create:**\n"
                "- `pkg/c1.py`\n"
                "\n"
                "Some prose between the lists.\n"
                "\n"
                "- `pkg/later.py`\n")
        assert dlt.declared_new_paths(text) == {"pkg/c1.py"}


class TestCacheAndDegradation:
    def test_ls_tree_runs_once_per_ref_per_run(self, tmp_path):
        live = _make_repo(tmp_path)
        calls: list[tuple] = []

        def counting_git(repo, *a):
            calls.append(a)
            return directive_lint._git(repo, *a)

        d = _write_directive(live, "x\n")
        ctx = _ctx(state=_STATE, seams=_seams(git=counting_git),
                   workspace=tmp_path / "ws")
        text = "edits " + " ".join(f"`pkg/m{i}.py`" for i in range(6)) + "\n"
        findings = dlc._citations(text, d, ctx)
        assert sum(1 for f in findings if f.code == "cited-path") == 6
        assert sum(1 for a in calls if "ls-tree" in a) == 1

    def test_a_failing_git_seam_degrades_to_disk_without_raising(self, tmp_path):
        (tmp_path / "ws" / "DemoRepo" / "pkg").mkdir(parents=True)
        (tmp_path / "ws" / "DemoRepo" / "pkg" / "a.py").write_text("x = 1\n")

        def boom(repo, *a):
            raise RuntimeError("git is gone")

        ctx = _ctx(state=_STATE, seams=_seams(git=boom),
                   workspace=tmp_path / "ws")
        ok = dlc._citations("edits `pkg/a.py`\n", Path("D.md"), ctx)
        assert "cited-path" not in {f.code for f in ok}
        miss = dlc._citations("edits `pkg/gone.py`\n", Path("D.md"), ctx)
        assert "cited-path" in {f.code for f in miss}


class TestOverlapExemption:
    def test_two_directives_declaring_the_same_new_file_do_not_collide(
            self, tmp_path):
        other = tmp_path / "Other.md"
        seams = _seams(
            states={str(other): qb.QueueState("In progress", "devin")},
            texts={str(other): "<!-- new: pkg/n.py -->\ncreates `pkg/n.py`\n"},
            files=[("DemoRepo", other)])
        ctx = _ctx(state=_STATE, seams=seams, workspace=tmp_path)
        mine = "<!-- new: pkg/n.py -->\ncreates `pkg/n.py`\n"
        assert dlc._in_progress_overlap(mine, Path("Mine.md"), ctx) == []

    def test_a_real_shared_path_still_overlaps(self, tmp_path):
        other = tmp_path / "Other.md"
        seams = _seams(
            states={str(other): qb.QueueState("In progress", "devin")},
            texts={str(other): "<!-- new: pkg/n.py -->\nedits `pkg/real.py`\n"},
            files=[("DemoRepo", other)])
        ctx = _ctx(state=_STATE, seams=seams, workspace=tmp_path)
        mine = "<!-- new: pkg/n.py -->\nedits `pkg/real.py`\n"
        hit = [f for f in dlc._in_progress_overlap(mine, Path("Mine.md"), ctx)
               if f.code == "overlap"]
        assert hit and "pkg/real.py" in hit[0].message
