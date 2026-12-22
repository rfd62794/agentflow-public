"""repo_env.clean_env - the scrub every repo-facing lane child gets.

The 2026-10-12 leak: `uv run agentflow verify|merge|dispatch` sets VIRTUAL_ENV
and prepends this install's `.venv/Scripts` to PATH; a target repo's bare
`pytest`/`python` - or a hook its push/merge/commit fires - then resolved
AgentFlow's interpreter and failed on repo-local imports (Svc_Dashboard's
google.cloud.firestore). These tests pin the env a child gets instead.
"""

import os
import subprocess

import pytest

from agentflow_loop import repo_env


def _script_dir(venv):
    return venv / ("Scripts" if os.name == "nt" else "bin")


def _foreign_venv(tmp_path):
    """A fake caller venv - `uv run agentflow`'s, standing in for it."""
    venv = tmp_path / "lane" / ".venv"
    _script_dir(venv).mkdir(parents=True)
    return venv


def test_the_callers_venv_is_scrubbed_for_a_repo_child(tmp_path, monkeypatch):
    foreign = _foreign_venv(tmp_path)
    keep = tmp_path / "tools"
    keep.mkdir()
    monkeypatch.setenv("VIRTUAL_ENV", str(foreign))
    monkeypatch.setenv("PYTHONHOME", str(tmp_path / "ph"))
    monkeypatch.setenv("PYTHONSTARTUP", str(tmp_path / "x.py"))
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "pp"))
    monkeypatch.setenv("PATH",
                       os.pathsep.join([str(_script_dir(foreign)), str(keep)]))
    env = repo_env.clean_env(tmp_path / "repo")
    for var in ("VIRTUAL_ENV", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONPATH"):
        assert var not in env
    assert env["PATH"] == str(keep)


def test_the_repos_own_venv_survives(tmp_path, monkeypatch):
    """A caller who activated the TARGET repo's .venv hands it its own env -
    keeping it is not a leak."""
    repo = tmp_path / "repo"
    own = repo / ".venv"
    own_scripts = _script_dir(own)
    own_scripts.mkdir(parents=True)
    foreign_scripts = _script_dir(_foreign_venv(tmp_path))
    keep = tmp_path / "tools"
    monkeypatch.setenv("VIRTUAL_ENV", str(own))
    monkeypatch.setenv("PATH", os.pathsep.join(
        [str(own_scripts), str(foreign_scripts), str(keep)]))
    env = repo_env.clean_env(repo)
    assert env["VIRTUAL_ENV"] == str(own)
    assert env["PATH"].split(os.pathsep) == [str(own_scripts), str(keep)]


def test_a_posix_style_dotvenv_entry_is_scrubbed_too(tmp_path, monkeypatch):
    """`.venv` is matched as a path segment: an entry under it goes, a lookalike
    name (.venv2, .venv-backup) stays."""
    foreign_bin = tmp_path / "lane" / ".venv" / "bin"
    lookalike = tmp_path / "repo" / ".venv2" / "bin"
    keep = tmp_path / "tools"
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.setenv("PATH", os.pathsep.join(
        [str(foreign_bin), str(lookalike), str(keep)]))
    env = repo_env.clean_env(tmp_path / "repo")
    parts = env["PATH"].split(os.pathsep)
    assert str(foreign_bin) not in parts
    assert parts == [str(lookalike), str(keep)]


def test_a_virtualenv_dir_not_named_dotvenv_is_still_scrubbed(tmp_path, monkeypatch):
    """VIRTUAL_ENV need not be called .venv - entries under it are foreign."""
    active = tmp_path / "envs" / "lane-env"
    bindir = active / "bin"
    keep = tmp_path / "tools"
    monkeypatch.setenv("VIRTUAL_ENV", str(active))
    monkeypatch.setenv("PATH", os.pathsep.join([str(bindir), str(keep)]))
    env = repo_env.clean_env(tmp_path / "repo")
    assert "VIRTUAL_ENV" not in env
    assert env["PATH"] == str(keep)


def test_no_cwd_anchor_scrubs_every_venv_entry(tmp_path, monkeypatch):
    foreign_scripts = _script_dir(_foreign_venv(tmp_path))
    keep = tmp_path / "tools"
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "lane" / ".venv"))
    monkeypatch.setenv("PATH", os.pathsep.join([str(foreign_scripts), str(keep)]))
    env = repo_env.clean_env()
    assert "VIRTUAL_ENV" not in env
    assert env["PATH"] == str(keep)


def test_a_clean_caller_env_passes_through(tmp_path, monkeypatch):
    """No venv active: nothing is dropped - only PATH separators normalize."""
    keep = tmp_path / "tools"
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.delenv("PYTHONHOME", raising=False)
    monkeypatch.delenv("PYTHONSTARTUP", raising=False)
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.setenv("PATH", str(keep))
    monkeypatch.setenv("KEEP_ME", "yes")
    env = repo_env.clean_env(tmp_path / "repo")
    assert env["PATH"] == str(keep)
    assert env["KEEP_ME"] == "yes"


def test_empty_path_entries_are_not_kept(tmp_path, monkeypatch):
    keep = tmp_path / "tools"
    monkeypatch.setenv("PATH", os.pathsep.join([str(keep), "", ""]))
    env = repo_env.clean_env(tmp_path / "repo")
    assert env["PATH"] == str(keep)


# --- bounded_ssh: bound the network legs, never over the user's own ssh -------
# (PR #1069 review 2026-12-06: overwriting GIT_SSH_COMMAND dropped a user's `-i key`)


@pytest.fixture
def no_user_ssh(tmp_path, monkeypatch):
    """A git repo with no ssh configured anywhere git would look."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    monkeypatch.delenv("GIT_SSH", raising=False)
    repo = tmp_path / "r"
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    return repo


@pytest.mark.parametrize("args", [("fetch", "origin"), ("push", "origin", "x"),
                                   ("ls-remote", "u"), ("-c", "credential.helper=", "fetch", "u")])
def test_a_network_verb_gets_bounded_ssh_when_the_user_set_none(no_user_ssh, args):
    env = dict(os.environ)
    out = repo_env.bounded_ssh(env, args, no_user_ssh)
    assert out == {**env, "GIT_SSH_COMMAND": repo_env.BOUNDED_SSH}
    assert "ConnectTimeout=10" in out["GIT_SSH_COMMAND"] and "BatchMode=yes" in out["GIT_SSH_COMMAND"]


def test_a_local_verb_is_left_alone(no_user_ssh):
    env = {"PATH": "p"}
    assert repo_env.bounded_ssh(env, ("show", "HEAD"), no_user_ssh) is env
    assert repo_env.bounded_ssh(env, ("-C", "fetch", "log"), no_user_ssh) is env


@pytest.mark.parametrize("var", ["GIT_SSH_COMMAND", "GIT_SSH"])
def test_the_users_own_ssh_env_wins(no_user_ssh, var):
    env = {var: "ssh -i ~/.ssh/deploy_key"}
    assert repo_env.bounded_ssh(env, ("fetch", "origin"), no_user_ssh) == env


def test_a_configured_core_ssh_command_wins(no_user_ssh):
    subprocess.run(["git", "-C", str(no_user_ssh), "config", "core.sshCommand", "ssh -i k"],
                   check=True)
    env = dict(os.environ)
    assert repo_env.bounded_ssh(env, ("push", "origin"), no_user_ssh) == env


def test_a_per_call_core_ssh_command_wins(no_user_ssh):
    env = {"PATH": "p"}
    args = ("-c", "core.sshCommand=ssh -i k", "fetch", "origin")
    assert repo_env.bounded_ssh(env, args, no_user_ssh) == env


def test_an_unreadable_config_is_left_alone(monkeypatch, tmp_path):
    def boom(*a, **k):
        raise OSError("no git")
    from agentflow_loop import hard_stop
    monkeypatch.setattr(hard_stop, "run_process", boom)
    env = {"PATH": "p"}
    assert repo_env.bounded_ssh(env, ("fetch", "o"), tmp_path) == env
