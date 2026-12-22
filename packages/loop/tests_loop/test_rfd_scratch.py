"""rfd_scratch.scratch_objects_env - the merge-tree scratch dir removed on exit.

The 2026-10-15 audit counted 174 leaked rfd-merge-* dirs beside the Tower's
checkouts: rfd_publish._scratch_objects_env mkdtemp'd one per dry-run
merge-tree and nothing ever removed it. The env factory is unchanged (the
same GIT_OBJECT_DIRECTORY redirect); the context manager's finally is the
fix. Hermetic: a fake git answers rev-parse, or a real `git init` under
tmp_path - never the real workspace.
"""

import os
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import (
    config, janitor_winrm, pushing, rfd_publish, rfd_scratch, stale,
)

NOW = datetime(2026, 10, 18, 12, 0)


def _fake_git(gitdir):
    """The (code, output) git seam: rev-parse --absolute-git-dir answers
    `gitdir`, everything else is a clean no-op."""
    def git(repo, *args, env=None):
        if args == ("rev-parse", "--absolute-git-dir"):
            return 0, str(gitdir)
        return 0, ""
    return git


def _repo(tmp_path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".git" / "objects").mkdir(parents=True)
    return repo


def _scratch_dirs(parent: Path) -> list[Path]:
    return list(parent.glob(f"{rfd_scratch.SCRATCH_PREFIX}*"))


def test_dir_is_removed_after_a_clean_with_block(tmp_path):
    repo = _repo(tmp_path)
    with rfd_scratch.scratch_objects_env(repo, _fake_git(repo / ".git")) as env:
        scratch = Path(env["GIT_OBJECT_DIRECTORY"])
        assert scratch.is_dir()
        assert scratch.parent == repo.resolve().parent
        assert scratch.name.startswith(rfd_scratch.SCRATCH_PREFIX)
        assert env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] == str(repo / ".git" / "objects")
    assert not scratch.exists()
    assert _scratch_dirs(repo.parent) == []


def test_dir_is_removed_when_merge_tree_reports_a_conflict(tmp_path):
    repo = _repo(tmp_path)
    with rfd_scratch.scratch_objects_env(repo, _fake_git(repo / ".git")) as env:
        scratch = Path(env["GIT_OBJECT_DIRECTORY"])
        code, _ = rfd_publish._merge_tree(repo, "org", "rfd",
                                          lambda r, *a, env=None: (1, "CONFLICT"),
                                          env=env)
        assert code == 1
    assert not scratch.exists()
    assert _scratch_dirs(repo.parent) == []


def test_dir_is_removed_when_the_body_raises(tmp_path):
    repo = _repo(tmp_path)
    boom = RuntimeError("boom")
    scratch = None
    with pytest.raises(RuntimeError) as exc:
        with rfd_scratch.scratch_objects_env(repo, _fake_git(repo / ".git")) as env:
            scratch = Path(env["GIT_OBJECT_DIRECTORY"])
            raise boom
    assert exc.value is boom                      # the original exception, unchanged
    assert scratch is not None and not scratch.exists()


def test_read_only_object_files_do_not_block_removal(tmp_path):
    repo = _repo(tmp_path)
    with rfd_scratch.scratch_objects_env(repo, _fake_git(repo / ".git")) as env:
        scratch = Path(env["GIT_OBJECT_DIRECTORY"])
        fan = scratch / "ab"
        fan.mkdir()
        obj = fan / ("c" * 38)
        obj.write_bytes(b"obj")
        os.chmod(obj, 0o444)                      # git object files land read-only
    assert not scratch.exists()


def test_removal_failure_never_replaces_the_result(tmp_path, monkeypatch):
    repo = _repo(tmp_path)

    def boom(_path):
        raise OSError("stuck")

    monkeypatch.setattr(janitor_winrm, "rmtree", boom)

    def caller():
        with rfd_scratch.scratch_objects_env(repo, _fake_git(repo / ".git")) as env:
            return env

    env = caller()                                # exits normally, value returned
    assert env["GIT_OBJECT_DIRECTORY"]            # the caller's result survives


def test_failure_after_mkdtemp_before_yield_still_removes_the_dir(tmp_path, monkeypatch):
    repo = _repo(tmp_path)

    def boom(_repo):
        raise RuntimeError("env build failed")

    monkeypatch.setattr(rfd_scratch.repo_env, "clean_env", boom)
    with pytest.raises(RuntimeError, match="env build failed"):
        with rfd_scratch.scratch_objects_env(repo, _fake_git(repo / ".git")):
            pytest.fail("the body must not run")
    assert _scratch_dirs(repo.parent) == []


def test_rev_parse_failure_yields_none_and_creates_no_dir(tmp_path):
    repo = _repo(tmp_path)

    def git(r, *args, env=None):
        return 1, "fatal: not a git repository"

    with rfd_scratch.scratch_objects_env(repo, git) as env:
        assert env is None
    assert _scratch_dirs(repo.parent) == []


# --- the real callers: stale.behind_and_conflicts and reconcile --dry-run ---------


def run_git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=test",
         "-c", "user.email=test@example.com", *args],
        check=True, capture_output=True, text=True)
    return result.stdout


def _git(repo, *args, env=None):
    """The (code, output) seam shape stale.behind_and_conflicts expects."""
    try:
        r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                           text=True, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return r.returncode, (r.stdout + r.stderr).strip()


@pytest.fixture
def repo(tmp_path):
    """The test_stale.py fixture: a repo on main with a bare origin."""
    root = tmp_path / "ws" / "DemoRepo"
    root.mkdir(parents=True)
    run_git(tmp_path, "init", "-q", "-b", "main", str(root))
    (root / "README.md").write_text("demo\n", encoding="utf-8")
    (root / "shared.txt").write_text("original\n", encoding="utf-8")
    run_git(root, "add", ".")
    run_git(root, "commit", "-q", "-m", "init")
    bare = tmp_path / "origin.git"
    run_git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    run_git(root, "remote", "add", "origin", str(bare))
    run_git(root, "push", "-q", "-u", "origin", "main")
    return root


def _branch_with_commit(repo: Path, branch: str) -> None:
    """A directive branch with one commit of its own, via a throwaway worktree."""
    run_git(repo, "branch", branch, "main")
    wt = repo.parent / "wt"
    run_git(repo, "worktree", "add", "-q", str(wt), branch)
    try:
        (wt / "branch-work.txt").write_text("work\n", encoding="utf-8")
        run_git(wt, "add", "branch-work.txt")
        run_git(wt, "commit", "-q", "-m", "branch work")
    finally:
        run_git(repo, "worktree", "remove", "--force", str(wt))


def test_stale_check_leaves_no_scratch_dir(repo):
    """Both merge-tree outcomes - clean and conflicting - leave no rfd-merge-*."""
    parent = repo.resolve().parent
    seams = SimpleNamespace(git=_git)
    _branch_with_commit(repo, "directive/clean")
    verdict = stale.behind_and_conflicts(repo, "directive/clean", "main", seams=seams)
    assert verdict.ok
    run_git(repo, "checkout", "-q", "-b", "directive/conflict")
    (repo / "shared.txt").write_text("branch side\n", encoding="utf-8")
    run_git(repo, "commit", "-q", "-am", "branch edit")
    run_git(repo, "checkout", "-q", "main")
    (repo / "shared.txt").write_text("main side\n", encoding="utf-8")
    run_git(repo, "commit", "-q", "-am", "main edit")
    verdict = stale.behind_and_conflicts(repo, "directive/conflict", "main",
                                         seams=seams)
    assert not verdict.ok                             # a real conflict ran merge-tree
    assert _scratch_dirs(parent) == []


# --- reconcile --dry-run, fakes shaped like test_rfd_publish.py --------------------


def live_git(repo, *args, env=None):
    r = subprocess.run(["git", "-C", str(repo), "-c", "user.name=test",
                        "-c", "user.email=test@example.com", *map(str, args)],
                       capture_output=True, text=True, env=env)
    return r.returncode, (r.stdout + r.stderr).strip()


def must_git(repo, *args):
    code, out = live_git(repo, *args)
    assert code == 0, f"git {' '.join(map(str, args))}: {out}"
    return out.strip()


def push_recorder(calls):
    def push(repo, url, refspec, gh_user=None, env_extra=None):
        calls.append({"url": str(url), "refspec": refspec})
        return pushing.push(repo, url, refspec, gh_user, env_extra=env_extra)
    return push


def make_repos(tmp_path):
    """origin.git + rfd62794.git bare, work `repo`, rfd-side pusher `other` -
    the test_rfd_publish.py layout."""
    origin, rfd = tmp_path / "origin.git", tmp_path / "rfd62794.git"
    repo_, other = tmp_path / "repo", tmp_path / "other"
    must_git(tmp_path, "init", "-q", "-b", "main", "--bare", str(origin))
    must_git(tmp_path, "init", "-q", "-b", "main", "--bare", str(rfd))
    must_git(tmp_path, "init", "-q", "-b", "main", str(repo_))
    (repo_ / "README.md").write_text("demo\n", encoding="utf-8")
    must_git(repo_, "add", ".")
    must_git(repo_, "commit", "-q", "-m", "init")
    must_git(repo_, "remote", "add", "origin", str(origin))
    must_git(repo_, "push", "-q", "-u", "origin", "main")
    must_git(repo_, "push", "-q", str(rfd), "main:main")
    must_git(repo_, "remote", "add", "upstream", str(rfd))
    must_git(repo_, "remote", "set-url", "--push", "upstream", "DISABLED")
    must_git(repo_, "fetch", "-q", "upstream")
    must_git(tmp_path, "clone", "-q", str(rfd), str(other))
    return origin, rfd, repo_, other


def s(tmp_path, url, remote="upstream"):
    sd = tmp_path / "state"
    return SimpleNamespace(name="test-tower", state_dir=sd,
                           log_file=sd / "agentflow.log",
                           publish={"url": url, "remote": remote},
                           source=None,
                           pulse=config.Pulse(tasks=(), auto_update="main"))


def commit_file(repo_, name, text, msg):
    (repo_ / name).write_text(text, encoding="utf-8")
    must_git(repo_, "add", ".")
    must_git(repo_, "commit", "-q", "-m", msg)


def rfd_commit(other, name="rfd-side.txt", text="from the laptop's merges\n"):
    commit_file(other, name, text, "rfd-side work")
    must_git(other, "push", "-q", "origin", "main")


def org_commit(repo_, name="org-side.txt", text="from the tower's queue\n"):
    commit_file(repo_, name, text, "org-side work")
    must_git(repo_, "push", "-q", "origin", "main")


def test_reconcile_dry_run_leaves_no_scratch_dir(tmp_path):
    """A dry-run reconcile runs merge-tree in the scratch env on both a clean
    and a conflicting pair; neither leaves an rfd-merge-* behind."""
    _, rfd, repo_, other = make_repos(tmp_path)
    parent = repo_.resolve().parent
    st = s(tmp_path, str(rfd))

    org_commit(repo_)                                 # diverged 1/1, different files
    rfd_commit(other)
    must_git(repo_, "fetch", "-q", "upstream")        # dry-run never fetches itself
    out = rfd_publish.reconcile_main(repo_, st, dry_run=True, git=live_git,
                                     push=push_recorder([]))
    assert out["result"] == "dry-run" and "would merge" in out["detail"]
    assert _scratch_dirs(parent) == []

    org_commit(repo_, "README.md", "org version\n")   # both sides edit the same file
    rfd_commit(other, "README.md", "rfd version\n")
    must_git(repo_, "fetch", "-q", "upstream")
    out = rfd_publish.reconcile_main(repo_, st, dry_run=True, git=live_git,
                                     push=push_recorder([]))
    assert out["result"] == "dry-run" and "merge conflict" in out["detail"]
    assert _scratch_dirs(parent) == []


def test_a_linked_worktree_points_the_alternates_at_the_common_store(tmp_path):
    """A worktree's git dir (.git/worktrees/<name>) has no objects dir; its
    `commondir` file names the main git dir that holds the store."""
    repo = _repo(tmp_path)
    wt_gitdir = repo / ".git" / "worktrees" / "wt"
    wt_gitdir.mkdir(parents=True)
    (wt_gitdir / "commondir").write_text("../..\n", encoding="utf-8")
    with rfd_scratch.scratch_objects_env(tmp_path / "wt", _fake_git(wt_gitdir)) as env:
        assert env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] == \
            str((repo / ".git").resolve() / "objects")
