"""Cloud-agents D1b part 1: the repo URL comes from the checkout's canonical
remote - credentials stripped, scp/ssh forms normalised, [repos] overrides
honored, missing pieces -> None so the live spawn refuses. All offline:
get-url is a local config read, never a fetch."""

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import cli, config
from agentflow_loop.cloud_agents import repo_url


def git(repo, *args):
    r = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t",
                        "-c", "user.email=t@t", *args],
                       capture_output=True, text=True)
    return r.returncode, (r.stdout + r.stderr).strip()


def must(repo, *args):
    code, out = git(repo, *args)
    assert code == 0, f"git {' '.join(str(a) for a in args)}: {out}"
    return out


def _ws(tmp_path, monkeypatch, extra_toml=""):
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f"""
[install]
name = "t"
workspace = "{ws.as_posix()}"
state_dir = "{(tmp_path / 'state').as_posix()}"
[approvers]
humans = ["robert"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "o"
[accounts.devin]
team_id = "d"
[budget]
claude_roots = []
devin_sessions_db = "{(tmp_path / 'no-sessions.db').as_posix()}"
openclaw_db = "{(tmp_path / 'no-catalog.db').as_posix()}"
{extra_toml}
""", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    from directive_queue_mcp import config as qconfig
    monkeypatch.setattr(qconfig, "WORKSPACE_ROOT", ws)
    monkeypatch.setattr(qconfig, "DISPATCH_LOG_DIR", tmp_path / "state"
                        / "dispatch_logs")
    return ws


def _checkout(ws, name, remote=None):
    root = ws / name
    (root / "docs" / "directives").mkdir(parents=True)
    must(ws, "init", "-q", "-b", "main", str(root))
    (root / "README.md").write_text("demo\n", encoding="utf-8")
    must(root, "add", ".")
    must(root, "commit", "-q", "-m", "init")
    if remote is not None:
        must(root, "remote", "add", "origin", remote)
    return root


def _body(tmp_path):
    f = tmp_path / "body.md"
    f.write_text("the directive body\n", encoding="utf-8")
    return f


def test_repo_url_from_origin_remote(tmp_path, monkeypatch, capsys):
    """PokeAgent's origin is rfd62794/Trailswarm under credentials - the prompt
    names the real repo with neither `user` nor `tok` anywhere."""
    ws = _ws(tmp_path, monkeypatch)
    _checkout(ws, "PokeAgent",
              remote="https://user:tok@github.com/rfd62794/Trailswarm.git")
    assert repo_url.canonical_repo_url("PokeAgent") == \
        "https://github.com/rfd62794/Trailswarm"
    rc = cli.main(["spawn", "PokeAgent", "x", "--parent", "P.md",
                   "--where", "cloud-devin", "--dry-run",
                   "--body-file", str(_body(tmp_path))])
    assert rc == 0
    captured = capsys.readouterr()
    assert "Repository: https://github.com/rfd62794/Trailswarm" in captured.out
    assert "user" not in captured.out and "tok" not in captured.out
    assert "user" not in captured.err and "tok" not in captured.err
    request = json.loads(captured.out[captured.out.index("{"):
                                      captured.out.rindex("}") + 1])
    assert "user" not in json.dumps(request)
    assert "tok" not in json.dumps(request)


def test_repo_url_from_scp_style_remote(tmp_path, monkeypatch):
    ws = _ws(tmp_path, monkeypatch)
    _checkout(ws, "PokeAgent",
              remote="git@github.com:rfd62794/Trailswarm.git")
    assert repo_url.canonical_repo_url("PokeAgent") == \
        "https://github.com/rfd62794/Trailswarm"


def test_repo_url_missing_checkout_and_remote(tmp_path, monkeypatch):
    ws = _ws(tmp_path, monkeypatch)
    assert repo_url.canonical_repo_url("NoSuchRepo") is None
    _checkout(ws, "Bare")                       # a checkout with no remote
    assert repo_url.canonical_repo_url("Bare") is None


def test_repo_url_canonical_overrides(tmp_path, monkeypatch):
    ws = _ws(tmp_path, monkeypatch, extra_toml="""
[repos.canonical_overrides]
X = "other-acct"
""")
    _checkout(ws, "X", remote="https://github.com/other-acct/X.git")
    assert repo_url.canonical_repo_url("X") == "https://github.com/other-acct/X"


def test_live_refuses_without_canonical_remote(tmp_path, monkeypatch, capsys):
    """A checkout with no canonical remote: exit 2, no row, no request - the
    live path never guesses a URL."""
    from agentflow_loop.cloud_agents import spawn_live
    from agentflow_loop.cloud_agents import http as cloud_http
    ws = _ws(tmp_path, monkeypatch, extra_toml="""
[cloud_agents]
enabled = true
dry_run = false
[cloud_agents.devin]
max_concurrent = 2
max_per_day = 10
max_quota_pct = 60
""")
    _checkout(ws, "Bare")
    state = tmp_path / "state"
    (state / "dispatch_logs").mkdir(parents=True)
    secrets = tmp_path / "secrets.env"
    secrets.write_text("DEVIN_API_" + "KEY=apk_TESTKEY\n", encoding="utf-8")
    sent = []
    monkeypatch.setattr(cloud_http.UrllibClient, "request",
                        lambda *a, **k: sent.append((a, k)))
    settings = SimpleNamespace(
        name="t", workspace=ws, state_dir=state, secrets_file=secrets,
        dispatch_logs=state / "dispatch_logs",
        source=tmp_path / "agentflow.toml")
    # a fresh devin-usage snapshot so the lane's meter reads
    (state / "devin-usage.jsonl").write_text(
        json.dumps({"ts": "2999-01-01T00:00:00+00:00",
                    "daily_pct": 10, "weekly_pct": 5, "overage_usd": 0}) + "\n",
        encoding="utf-8")
    args = SimpleNamespace(repo="Bare", slug="x", parent="P.md", title=None,
                           assign=None, model=None, kind=None, actor=None,
                           where="cloud-devin", dry_run=False,
                           body_file=_body(tmp_path))
    assert spawn_live.run(args, settings) == 2
    err = capsys.readouterr().err
    assert "no canonical remote for Bare" in err
    assert sent == []
    assert not (state / "dispatch_logs" / "runs.jsonl").exists()
    assert list((ws / "Bare" / "docs" / "directives").glob("*__*_Directive.md")) \
        == []


def test_repo_url_ignores_insteadof_rewrites(tmp_path, monkeypatch):
    """A host-level url.<base>.insteadOf (the Devin cloud VM maps github.com
    onto a git-manager proxy) must not leak into the prompt URL: the raw
    configured remote is what the session clones."""
    ws = _ws(tmp_path, monkeypatch)
    rewrite = tmp_path / "rewrite.gitconfig"
    rewrite.write_text('[url "https://proxy.example/github.com/"]\n'
                       "\tinsteadOf = https://github.com/\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(rewrite))
    root = _checkout(ws, "PokeAgent",
                     remote="https://github.com/rfd62794/Trailswarm.git")
    assert "proxy.example" in must(root, "remote", "get-url", "origin")
    assert repo_url.canonical_repo_url("PokeAgent") == \
        "https://github.com/rfd62794/Trailswarm"
