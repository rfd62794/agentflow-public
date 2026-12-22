"""canonical_account/canonical_remote_name - Canonical_Remote_Directive item (a).

Remote URLs in these fixtures never get fetched (the lookup is `git remote -v`
only), so they can carry real GitHub shapes: `git@github.com-personal:rfd62794/x`
for SSH, `https://github.com/mirror-org/x` for the mirror copy, a remote URL for
the team-repo no-op.
"""

import pytest

from directive_queue_mcp import config
from tests_queue.conftest import run_git


def _override(tmp_path, monkeypatch, repo, account):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f'[repos.canonical_overrides]\n{repo} = "{account}"\n',
                   encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    return cfg


def test_canonical_account_defaults_to_rfd62794():
    """Every personal repo's copy of record (Robert, 2026-09-25 21:55)."""
    assert config.canonical_account("AgentFlow") == "rfd62794"
    assert config.canonical_account("AgentFlow", env={}) == "rfd62794"


def test_canonical_account_honors_the_override(tmp_path, monkeypatch):
    _override(tmp_path, monkeypatch, "SomeRepo", "some-team")
    assert config.canonical_account("SomeRepo") == "some-team"
    assert config.canonical_account("AgentFlow") == "rfd62794"   # others unaffected


def test_canonical_account_on_unreadable_or_malformed_config(tmp_path, monkeypatch):
    bad = tmp_path / "agentflow.toml"
    bad.write_text("{not toml", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(bad))
    assert config.canonical_account("AgentFlow") == "rfd62794"
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(tmp_path / "missing.toml"))
    assert config.canonical_account("AgentFlow") == "rfd62794"


def test_canonical_remote_name_picks_the_account_not_the_local_name(repo):
    """The Tower's shape: origin is the mirror (mirror-org), canonical is
    reached under another local name - and the answer must be that name, never
    the assumption that origin is canonical."""
    run_git(repo, "remote", "set-url", "origin",
            "https://github.com/mirror-org/DemoRepo.git")
    run_git(repo, "remote", "add", "upstream",
            "git@github.com-personal:rfd62794/DemoRepo.git")
    assert config.canonical_remote_name(repo, "DemoRepo") == "upstream"


def test_canonical_remote_name_is_origin_when_origin_is_canonical(repo):
    """The laptop's shape - the common, correct case."""
    run_git(repo, "remote", "set-url", "origin",
            "git@github.com-personal:rfd62794/DemoRepo.git")
    assert config.canonical_remote_name(repo, "DemoRepo") == "origin"


def test_canonical_remote_name_is_none_without_the_account(repo):
    """Item (f): a team/external repo with no rfd62794 remote at all has
    nothing to check - None, silently, not an error."""
    run_git(repo, "remote", "set-url", "origin",
            "git@github.com:SomeTeam/DemoRepo.git")
    assert config.canonical_remote_name(repo, "DemoRepo") is None


def test_canonical_remote_name_is_none_on_a_remoteless_checkout(tmp_path):
    """A fresh worktree between `worktree add` and its first remote - also None."""
    root = tmp_path / "fresh"
    root.mkdir()
    run_git(root, "init", "-q", "-b", "main")
    assert config.canonical_remote_name(root, "fresh") is None


def test_canonical_remote_name_follows_the_override_account(repo, tmp_path, monkeypatch):
    """An override naming a different account resolves the remote carrying THAT
    account - the rfd62794 remote is then just another remote."""
    _override(tmp_path, monkeypatch, "DemoRepo", "some-team")
    run_git(repo, "remote", "set-url", "origin",
            "git@github.com-personal:rfd62794/DemoRepo.git")
    run_git(repo, "remote", "add", "corp", "https://github.com/some-team/DemoRepo.git")
    assert config.canonical_remote_name(repo, "DemoRepo") == "corp"


def test_canonical_remote_name_matches_https_and_scp_urls_alike(repo):
    """The account segment follows `:` in scp-style SSH and `/` in https - both
    must resolve (the install's own [publish] url is scp-shaped)."""
    run_git(repo, "remote", "set-url", "origin",
            "https://github.com/mirror-org/DemoRepo.git")
    run_git(repo, "remote", "add", "canon", "git@github.com:rfd62794/DemoRepo.git")
    assert config.canonical_remote_name(repo, "DemoRepo") == "canon"


def test_canonical_remote_name_none_when_git_cannot_run(tmp_path, monkeypatch):
    """A repo_root that is not a checkout (or a dead git) answers None, not an
    exception - callers treat 'unanswerable' exactly like 'nothing configured'."""
    root = tmp_path / "not-a-repo"
    root.mkdir()
    assert config.canonical_remote_name(root, "x") is None


# ---- workspace_root: env, then [install] workspace, then C:\Github ----------------

def _toml(tmp_path, text):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(text, encoding="utf-8")
    return str(cfg)


def test_workspace_root_env_var_wins_over_config(tmp_path):
    cfg = _toml(tmp_path, '[install]\nworkspace = "/from/toml"\n')
    env = {"WORKSPACE_ROOT": "/from/env", "AGENTFLOW_CONFIG": cfg}
    assert config.workspace_root(env) == config.Path("/from/env")


def test_workspace_root_empty_env_var_falls_to_toml_workspace(tmp_path):
    cfg = _toml(tmp_path, '[install]\nworkspace = "/from/toml"\n')
    env = {"WORKSPACE_ROOT": "", "AGENTFLOW_CONFIG": cfg}
    assert config.workspace_root(env) == config.Path("/from/toml")


def test_workspace_root_defaults_without_env_or_config():
    assert config.workspace_root({}) == config.Path(r"C:\Github")


def test_workspace_root_config_without_install_section(tmp_path):
    cfg = _toml(tmp_path, '[queue]\ncommit_status = true\n')
    assert config.workspace_root({"AGENTFLOW_CONFIG": cfg}) == config.Path(r"C:\Github")


def test_workspace_root_unreadable_config_never_raises(tmp_path):
    missing = str(tmp_path / "missing.toml")
    assert config.workspace_root({"AGENTFLOW_CONFIG": missing}) == config.Path(r"C:\Github")
    bad = _toml(tmp_path, "{not toml")
    assert config.workspace_root({"AGENTFLOW_CONFIG": bad}) == config.Path(r"C:\Github")


def test_workspace_root_expands_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    cfg = _toml(tmp_path, '[install]\nworkspace = "~/ws"\n')
    assert config.workspace_root({"AGENTFLOW_CONFIG": cfg}) == tmp_path / "ws"


def test_conftest_points_workspace_root_under_tmp_path(tmp_path):
    """Canary for the autouse fixture: the import-time binding (which may hold a real
    install's workspace) never reaches a test."""
    assert config.WORKSPACE_ROOT.is_relative_to(tmp_path)
    assert config.WORKTREES_ROOT.is_relative_to(tmp_path)


def test_resources_and_server_read_workspace_root_at_call_time(tmp_path, monkeypatch):
    from directive_queue_mcp import resources, server
    ws = tmp_path / "ws"
    (ws / "DemoRepo" / ".git").mkdir(parents=True)
    (ws / "DemoRepo" / "docs" / "directives").mkdir(parents=True)
    (ws / "DemoRepo" / "docs" / "directives" / "d.md").write_text("# D\n", encoding="utf-8")
    monkeypatch.setattr(config, "WORKSPACE_ROOT", ws)
    assert server.scan_workspace_directives()["workspace_root"] == str(ws)
    assert server.get_directive_status("DemoRepo", "d.md")["file"] == "d.md"
    assert '"count": 1' in resources.queue_resource("DemoRepo")
    assert resources._queue_mtime("DemoRepo") is not None
