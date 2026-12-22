"""peer_seen.remote_directory's git seam: bounded fetch ssh that never overrides the
user's own, and a journalled sub-step per git phase (PR #1069)."""

import subprocess
from types import SimpleNamespace

import pytest

from directive_queue_mcp import config, peer_seen, store


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    monkeypatch.delenv("GIT_SSH", raising=False)
    path = tmp_path / "r"
    subprocess.run(["git", "init", "-q", str(path)], check=True, capture_output=True)
    return path


def test_fetch_env_bounds_ssh_when_the_user_set_none(repo):
    assert peer_seen._fetch_env(repo) == peer_seen._FETCH_SSH_ENV


@pytest.mark.parametrize("var", ["GIT_SSH_COMMAND", "GIT_SSH"])
def test_the_fetch_never_overrides_the_users_ssh_env(repo, monkeypatch, var):
    """PR #1069 review: the user's `-i key` must survive the identity fetch."""
    monkeypatch.setenv(var, "ssh -i ~/.ssh/mine")
    calls = []
    monkeypatch.setattr(store, "git", lambda root, *args, timeout=None, env=None:
                        calls.append((args, env)) or SimpleNamespace(returncode=0, stdout=""))
    peer_seen._git(repo, "fetch", "-q", "origin")
    assert calls == [(("fetch", "-q", "origin"), None)]


def test_fetch_env_never_overrides_a_configured_core_ssh_command(repo):
    subprocess.run(["git", "-C", str(repo), "config", "core.sshCommand", "ssh -i k"],
                   check=True)
    assert peer_seen._fetch_env(repo) is None


def test_only_the_fetch_gets_the_fetch_env(repo, monkeypatch):
    calls = []
    real = store.git

    def spy(root, *args, timeout=None, env=None):
        calls.append((args, env))
        if args[0] == "config":
            return real(root, *args, timeout=timeout, env=env)
        return SimpleNamespace(returncode=0, stdout="")
    monkeypatch.setattr(store, "git", spy)
    peer_seen._git(repo, "fetch", "-q", "origin")
    peer_seen._git(repo, "ls-tree", "HEAD")
    envs = {a[0]: e for a, e in calls if a[0] != "config"}
    assert envs == {"fetch": peer_seen._FETCH_SSH_ENV, "ls-tree": None}


def test_remote_directory_journals_each_git_phase(tmp_path, monkeypatch):
    notes = []
    monkeypatch.setattr(peer_seen, "_note", notes.append)
    monkeypatch.setattr(config, "canonical_remote_name", lambda repo, name: "origin")

    def git(repo, *args):
        if args[0] == "rev-parse":
            return 0, "abc\n"
        if args[0] == "ls-tree":
            return 0, "docs/identity/a.json\n"
        if args[0] == "show":
            return 0, "{}"
        return 0, ""
    assert peer_seen.remote_directory(tmp_path, git=git) is not None
    assert notes == ["identity fetch origin", "identity remote-head origin",
                     "identity ls-tree origin", "identity materialize origin (1 files)"]
