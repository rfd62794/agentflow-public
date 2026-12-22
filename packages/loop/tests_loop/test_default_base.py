"""default_base: real git in tmp_path - the repo's own default branch, no network."""

import subprocess
from types import SimpleNamespace

from agentflow_loop import default_base


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t",
                           "-c", "user.email=t@e", *args], check=True,
                          capture_output=True, text=True).stdout


def repo(path, branch):
    """A git repo at `path` on `branch` with one commit - enough for
    store.default_branch's local-ref fallback to name the default."""
    subprocess.run(["git", "init", "-q", "-b", branch, str(path)], check=True)
    (path / "a.txt").write_text("x\n", encoding="utf-8")
    git(path, "add", "a.txt")
    git(path, "commit", "-q", "-m", "init")
    return path


def test_a_master_repo_resolves_to_master(tmp_path):
    r = repo(tmp_path / "MasterRepo", "master")
    assert default_base.resolve_base(r) == "master"


def test_a_main_repo_resolves_to_main(tmp_path):
    r = repo(tmp_path / "MainRepo", "main")
    assert default_base.resolve_base(r) == "main"


def test_an_explicit_base_always_wins(tmp_path):
    r = repo(tmp_path / "MasterRepo", "master")
    assert default_base.resolve_base(r, "develop") == "develop"


def test_a_path_that_is_not_a_git_repo_falls_back_to_main(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert default_base.resolve_base(plain) == "main"


def test_non_main_repos_lists_only_the_master_repo(tmp_path):
    ws = tmp_path / "ws"
    repo(ws / "Alpha", "main")
    repo(ws / "Beta", "master")
    assert default_base.non_main_repos(ws) == [("Beta", "master")]


def test_default_branch_checks_reports_all_main_and_the_mixed_list(tmp_path):
    ws = tmp_path / "ws"
    repo(ws / "Alpha", "main")
    repo(ws / "Beta", "main")
    settings = SimpleNamespace(workspace=ws)
    assert default_base.default_branch_checks(settings) == [
        (True, "default branch: all 2 repos on main")]
    repo(ws / "Gamma", "master")
    assert default_base.default_branch_checks(settings) == [
        (True, "default branch: not main - Gamma=master")]
