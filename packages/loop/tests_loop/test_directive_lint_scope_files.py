"""checkout_root / scope_files: lint scopes to the directive's own checkout."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

from agentflow_loop import directive_lint_scope_files as sf


def _ctx(ws, repo=""):
    return SimpleNamespace(workspace_root=ws, repo=repo)


def test_checkout_root_finds_worktree_shaped_dir(tmp_path):
    wt = tmp_path / ".worktrees" / "Repo--x"
    d = wt / "docs" / "directives"
    d.mkdir(parents=True)
    f = d / "Foo.md"
    f.write_text("x")
    assert sf.checkout_root(f, _ctx(tmp_path)) == wt.resolve()


def test_checkout_root_none_without_ancestor_or_repo(tmp_path):
    f = tmp_path / "a" / "Foo.md"
    f.parent.mkdir()
    f.write_text("x")
    assert sf.checkout_root(f, _ctx(tmp_path)) is None


def test_checkout_root_falls_back_to_workspace_repo(tmp_path):
    f = tmp_path / "a" / "Foo.md"
    f.parent.mkdir()
    f.write_text("x")
    assert sf.checkout_root(f, _ctx(tmp_path, "Repo")) == tmp_path / "Repo"


def test_scope_files_uses_git_tracked_only(tmp_path):
    (tmp_path / "keep.py").write_text("x")
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "x").write_text("x")
    for cmd in (["init"], ["add", "keep.py"],
                ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "m"]):
        subprocess.run(["git", "-C", str(tmp_path), *cmd], check=True,
                       capture_output=True)
    assert sf.scope_files(tmp_path) == ["keep.py"]


def test_scope_files_fallback_prunes_heavy_dirs(tmp_path, monkeypatch):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x")
    for d in (".venv", "node_modules", ".worktrees", ".git"):
        (tmp_path / d).mkdir()
        (tmp_path / d / "z").write_text("x")

    def boom(*a, **k):
        raise OSError("no git")

    monkeypatch.setattr(sf.subprocess, "run", boom)
    assert sf.scope_files(tmp_path) == ["src/a.py"]
