"""The conflict-free resync: real temp repos behind a bare `origin` -
merge-tree/commit-tree/push, ff-only, dry-run first (Deterministic_Steward_Core
scope 2). The push target is a file-path bare repo, so ls-remote and the
ff-only push run for real.
"""

import subprocess
from pathlib import Path

from agentflow_loop import steward_resync as sr


def _run(repo: Path, *args) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t",
                           "-c", "user.email=t@e", *args],
                          check=True, capture_output=True, text=True).stdout


def _git(repo, *args, timeout=None):
    """The verify._git seam shape: (code, stdout+stderr)."""
    p = subprocess.run(["git", "-C", str(repo), *args],
                       capture_output=True, text=True, timeout=timeout or 120)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def _commit_on(repo: Path, branch: str, start: str, edits: dict) -> None:
    _run(repo, "checkout", "-q", "-b", branch, start)
    for name, content in edits.items():
        (repo / name).write_text(content, encoding="utf-8")
    _run(repo, "add", ".")
    _run(repo, "commit", "-q", "-m", f"{branch} edit")
    _run(repo, "checkout", "-q", "main")


def _fixture(tmp_path: Path) -> Path:
    """main: c0 (x.py, STATUS.md, b.py) -> c1 (main changes x.py + STATUS.md).

    Branches from c0:
    - `clean`: edits b.py only - a conflict-free resync;
    - `status`: edits STATUS.md - conflicts, but every conflicted file is a
      base-side file, so -X theirs (the base side) resolves it mechanically;
    - `real`: edits x.py - a real conflict, ticket material;
    - `old`: left at c0, already contained in main.
    """
    bare = tmp_path / "remote.git"
    bare.mkdir()
    _run(bare, "init", "-q", "--bare", "-b", "main")
    repo = tmp_path / "R"
    repo.mkdir()
    _run(repo, "init", "-q", "-b", "main")
    _run(repo, "remote", "add", "origin", str(bare))
    _run(repo, "config", "user.name", "t")
    _run(repo, "config", "user.email", "t@e")
    (repo / "x.py").write_text("x\n", encoding="utf-8")
    (repo / "STATUS.md").write_text("s0\n", encoding="utf-8")
    (repo / "b.py").write_text("b\n", encoding="utf-8")
    _run(repo, "add", ".")
    _run(repo, "commit", "-q", "-m", "c0")
    _run(repo, "branch", "old")
    (repo / "x.py").write_text("x-main\n", encoding="utf-8")
    (repo / "STATUS.md").write_text("s-main\n", encoding="utf-8")
    _run(repo, "add", ".")
    _run(repo, "commit", "-q", "-m", "c1")
    _commit_on(repo, "clean", "HEAD~1", {"b.py": "b-branch\n"})
    _commit_on(repo, "status", "HEAD~1", {"STATUS.md": "s-branch\n"})
    _commit_on(repo, "real", "HEAD~1", {"x.py": "x-branch\n"})
    _run(repo, "push", "-q", "origin", "main", "clean", "status", "real", "old")
    _run(repo, "fetch", "-q", "origin")
    return repo


def _tip(repo: Path, branch: str) -> str:
    code, out = _git(repo, "ls-remote", "origin", f"refs/heads/{branch}")
    return out.split()[0] if code == 0 and out.split() else ""


def _show(repo: Path, spec: str) -> str:
    code, out = _git(repo, "show", spec)
    return out if code == 0 else ""


# --- the verdicts ----------------------------------------------------------


def test_a_clean_branch_is_resynced_and_pushed_ff(tmp_path):
    repo = _fixture(tmp_path)
    before = _tip(repo, "clean")
    out = sr.resync_branch(repo, "clean", base="main", remote="origin",
                           apply=True, git=_git)
    assert out["result"] == "resynced", out["detail"]
    assert out["new"] and out["head"] == before
    assert _tip(repo, "clean") == out["new"]
    # the merge commit: first parent is the old head (ff), second is main
    code, meta = _git(repo, "cat-file", "-p", out["new"])
    parents = [line.split()[1] for line in meta.splitlines()
               if line.startswith("parent ")]
    assert len(parents) == 2 and parents[0] == before
    # the merged tree carries both sides
    assert _show(repo, f"{out['new']}:b.py") == "b-branch\n"
    assert _show(repo, f"{out['new']}:x.py") == "x-main\n"


def test_a_base_side_only_conflict_resolves_to_the_base(tmp_path):
    repo = _fixture(tmp_path)
    out = sr.resync_branch(repo, "status", base="main", remote="origin",
                           apply=True, git=_git)
    assert out["result"] == "resynced", out["detail"]
    # STATUS.md conflicts take the base side - verify's own --ours rule
    assert _show(repo, f"{out['new']}:STATUS.md") == "s-main\n"


def test_a_real_conflict_reports_the_file_set(tmp_path):
    repo = _fixture(tmp_path)
    before = _tip(repo, "real")
    out = sr.resync_branch(repo, "real", base="main", remote="origin",
                           apply=True, git=_git)
    assert out["result"] == "conflicting"
    assert out["files"] == ["x.py"]
    assert _tip(repo, "real") == before          # nothing pushed


def test_dry_run_builds_but_pushes_nothing(tmp_path):
    repo = _fixture(tmp_path)
    before = _tip(repo, "clean")
    out = sr.resync_branch(repo, "clean", base="main", remote="origin",
                           apply=False, git=_git)
    assert out["result"] == "would-resync"
    assert out["tree"]                            # the proof ran for real
    assert _tip(repo, "clean") == before


def test_a_moved_remote_tip_is_refused_not_forced(tmp_path):
    repo = _fixture(tmp_path)
    calls = []

    def fake_tip(r, rem, b):
        calls.append((rem, b))
        return "0" * 40                 # the remote "moved" mid-pass

    out = sr.resync_branch(repo, "clean", base="main", remote="origin",
                           apply=True, git=_git, remote_tip=fake_tip)
    assert out["result"] == "refused"
    assert "moved" in out["detail"]
    assert out["new"]                              # commit built, not pushed
    assert _tip(repo, "clean") == out["head"]


def test_resynced_branch_reports_up_to_date_next_pass(tmp_path):
    repo = _fixture(tmp_path)
    sr.resync_branch(repo, "clean", base="main", remote="origin",
                     apply=True, git=_git)
    out = sr.resync_branch(repo, "clean", base="main", remote="origin",
                           apply=True, git=_git)
    assert out["result"] == "up-to-date"


def test_a_branch_main_already_contains_is_already_merged(tmp_path):
    repo = _fixture(tmp_path)
    out = sr.resync_branch(repo, "old", base="main", remote="origin",
                           apply=True, git=_git)
    assert out["result"] == "already-merged"


def test_a_missing_branch_is_an_error_not_a_push(tmp_path):
    repo = _fixture(tmp_path)
    out = sr.resync_branch(repo, "ghost", base="main", remote="origin",
                           apply=True, git=_git)
    assert out["result"] == "error"
    assert "no origin/ghost" in out["detail"]


def test_resync_refuses_a_protected_repo_before_any_git(tmp_path, monkeypatch):
    from agentflow_loop import merge_ready
    monkeypatch.setattr(merge_ready, "PROTECTED", ("ProtectedLists",))
    calls = []
    out = sr.resync_branch(tmp_path / "ProtectedLists", "clean", base="main",
                           remote="origin", apply=True,
                           git=lambda *a, **k: calls.append(a) or (0, ""))
    assert out["result"] == "refused" and "protected: skipped" in out["detail"]
    assert calls == []
