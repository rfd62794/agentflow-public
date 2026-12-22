"""Cloud-agents spec D1: `agentflow spawn --where` - the dry-run prints the
exact session request and sends nothing; live, cloud-claude and protected
repos refuse; the local path is unchanged. All offline."""

import json

from agentflow_loop import cli


def write_config(tmp_path, monkeypatch):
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
devin_sessions_db = "{(tmp_path / 'no-such-sessions.db').as_posix()}"
openclaw_db = "{(tmp_path / 'no-such-modelcatalog.db').as_posix()}"
""", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    return tmp_path / "state"


def _body(tmp_path, text="the directive body\n"):
    f = tmp_path / "body.md"
    f.write_text(text, encoding="utf-8")
    return f


def _forbid_create(monkeypatch):
    """queue_service.create must never fire on a cloud path; return a spy."""
    from directive_queue_mcp import service as queue_service
    seen = []
    monkeypatch.setattr(queue_service, "create",
                        lambda *a, **k: seen.append((a, k)) or {"status": "Queued"})
    return seen


def test_dry_run_sends_nothing(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    created = _forbid_create(monkeypatch)
    from agentflow_loop.cloud_agents import http as cloud_http
    sent = []
    monkeypatch.setattr(cloud_http.UrllibClient, "request",
                        lambda *a, **k: sent.append((a, k)))
    assert cli.main(["spawn", "R", "x", "--parent", "P.md",
                     "--where", "cloud-devin", "--dry-run",
                     "--body-file", str(_body(tmp_path))]) == 0
    capsys.readouterr()
    assert created == [] and sent == []           # no row, no request


def test_dry_run_prints_exact_request_and_masks_auth(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    _forbid_create(monkeypatch)
    assert cli.main(["spawn", "R", "my_slug", "--parent", "P.md",
                     "--where", "cloud-devin", "--dry-run",
                     "--body-file", str(_body(tmp_path))]) == 0
    out = capsys.readouterr().out
    assert "DRY RUN - nothing sent" in out
    assert "POST https://api.devin.ai/v3/organizations/<org id>/sessions" in out
    assert "Authorization: Bearer ***" in out
    assert "admission: not evaluated (D2)" in out
    request = json.loads(out[out.index("{"):out.rindex("}") + 1])
    assert "idempotent" not in request and "unlisted" not in request
    assert request["secret_ids"] == [] and "session_secrets" not in request
    assert request["max_acu_limit"] > 0
    assert request["tags"][0] == "agentflow" and "my_slug" in request["tags"]
    assert request["title"] == "my_slug"
    assert request["prompt"].startswith("Run id: ")
    assert "directive/my_slug" in request["prompt"]
    assert "the directive body" in request["prompt"]
    from agentflow_loop.cloud_agents import prompt as cloud_prompt
    assert cloud_prompt.find_secret_like(out) == []   # no key, token or path printed


def test_protected_repo_refused(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    from directive_queue_mcp import config as qconfig
    monkeypatch.setattr(qconfig, "PROTECTED_REPOS", {"ProtectedApp"})
    created = _forbid_create(monkeypatch)
    rc = cli.main(["spawn", "ProtectedApp", "x", "--parent", "P.md",
                   "--where", "cloud-devin", "--dry-run",
                   "--body-file", str(_body(tmp_path))])
    assert rc == 2
    assert "ProtectedApp is protected" in capsys.readouterr().err
    assert created == []


def test_live_without_dry_run_refused(tmp_path, monkeypatch, capsys):
    """No --dry-run: the router hands the call to spawn_live, which refuses on
    admission under the default all-off config - no row, no request."""
    write_config(tmp_path, monkeypatch)
    created = _forbid_create(monkeypatch)
    from agentflow_loop.cloud_agents import http as cloud_http
    sent = []
    monkeypatch.setattr(cloud_http.UrllibClient, "request",
                        lambda *a, **k: sent.append((a, k)))
    rc = cli.main(["spawn", "R", "x", "--parent", "P.md",
                   "--where", "cloud-devin",
                   "--body-file", str(_body(tmp_path))])
    assert rc == 1
    assert "admission refused" in capsys.readouterr().err
    assert created == [] and sent == []


def test_cloud_claude_not_built(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    created = _forbid_create(monkeypatch)
    rc = cli.main(["spawn", "R", "x", "--parent", "P.md",
                   "--where", "cloud-claude",
                   "--body-file", str(_body(tmp_path))])
    assert rc == 2
    assert "cloud-claude is not built yet (D3)" in capsys.readouterr().err
    assert created == []


def test_local_spawn_unchanged(tmp_path, monkeypatch, capsys):
    """--where defaults to local and the existing create path is identical."""
    write_config(tmp_path, monkeypatch)
    from directive_queue_mcp import service as queue_service
    seen = {}
    monkeypatch.setattr(queue_service, "create", lambda repo, filename, **kw:
                        seen.update(repo=repo, filename=filename, kw=kw)
                        or {"status": "Queued"})
    assert cli.main(["spawn", "R", "fix_thing", "--parent", "P.md"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "Queued"
    assert seen["repo"] == "R" and seen["kw"]["parent"] == "P.md"
    seen.clear()
    assert cli.main(["spawn", "R", "fix_thing", "--parent", "P.md",
                     "--where", "local"]) == 0
    assert seen["repo"] == "R"
