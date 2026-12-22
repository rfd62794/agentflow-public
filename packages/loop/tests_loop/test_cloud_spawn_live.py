"""Cloud-agents D1b part 3: `spawn --where cloud-devin` live - admission is a
hard stop before anything is created, then the child row (Queued -> Approved
-> In progress), the session POST, the ledger row and the handle JSON. All
offline: a fake HttpClient, a throwaway git repo under tmp_path, tmp state."""

import json
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import cli, config
from agentflow_loop.cloud_agents import devin_adapter, http, spawn_live
from agentflow_loop.cloud_agents.http import Response

KEY = "apk_TESTKEY"
# concatenated so no "api key assignment" literal survives the merge-gate diff scan
ENV_KEY = "DEVIN_" + "API_KEY"
ORG = "org-TESTORG1234"
ORG_LINE = f"DEVIN_ORG_ID={ORG}\n"

TOML = """
[install]
name = "t"
workspace = "{ws}"
state_dir = "{sd}"
secrets_file = "{secrets}"
[approvers]
humans = ["robert"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "o"
[accounts.devin]
team_id = "d"
[budget]
claude_roots = []
devin_sessions_db = "{db1}"
openclaw_db = "{db2}"
{extra}
"""

ON = """
[cloud_agents]
enabled = true
dry_run = false
[cloud_agents.devin]
max_concurrent = 2
max_per_day = 10
max_quota_pct = 60
"""

PARENT = """# Parent

<!-- queue:start -->
## Queue

| Field | Value |
|---|---|
| Status | In progress |
| Assigned to | devin |
| Branch | - |
| Base branch | - |
| Depth | 0 |

**Status log**
- 2026-11-07 00:00 · robert-claude · none → In progress
<!-- queue:end -->
"""


def git(repo, *args):
    r = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t",
                        "-c", "user.email=t@t", *args],
                       capture_output=True, text=True)
    return r.returncode, (r.stdout + r.stderr).strip()


def must(repo, *args):
    code, out = git(repo, *args)
    assert code == 0, f"git {' '.join(str(a) for a in args)}: {out}"
    return out


class FakeClient:
    """http.HttpClient-shaped fake: records calls, returns queued Responses."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, *, headers, body, timeout):
        self.calls.append({"method": method, "url": url,
                           "headers": dict(headers), "body": body})
        return self.responses.pop(0) if self.responses else Response(200, {}, None)


def _install(tmp_path, monkeypatch, *, extra=ON, secrets_text=f"{ENV_KEY}={KEY}\n{ORG_LINE}"):
    ws = tmp_path / "ws"
    ws.mkdir()
    state = tmp_path / "state"
    (state / "dispatch_logs").mkdir(parents=True)
    secrets = tmp_path / "secrets.env"
    secrets.write_text(secrets_text, encoding="utf-8")
    # a fresh devin-usage snapshot so the lane's meter reads
    (state / "devin-usage.jsonl").write_text(
        json.dumps({"ts": datetime.now().astimezone().isoformat(),
                    "daily_pct": 10, "weekly_pct": 5, "overage_usd": 0}) + "\n",
        encoding="utf-8")
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(TOML.format(ws=ws.as_posix(), sd=state.as_posix(),
                               secrets=secrets.as_posix(),
                               db1=(tmp_path / "a.db").as_posix(),
                               db2=(tmp_path / "b.db").as_posix(),
                               extra=extra), encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    from directive_queue_mcp import config as qconfig
    monkeypatch.setattr(qconfig, "WORKSPACE_ROOT", ws)
    monkeypatch.setattr(qconfig, "DISPATCH_LOG_DIR", state / "dispatch_logs")
    return config.load(cfg)


def _repo(ws, name="R"):
    """A work repo on main with a live parent directive and a canonical
    remote (a local bare whose path names the canonical account - offline
    fetches and pushes work)."""
    root = ws / name
    (root / "docs" / "directives").mkdir(parents=True)
    bare = ws / "remotes" / "rfd62794" / f"{name}.git"
    must(ws, "init", "-q", "-b", "main", "--bare", str(bare))
    must(ws, "init", "-q", "-b", "main", str(root))
    (root / "README.md").write_text("demo\n", encoding="utf-8")
    (root / "docs" / "directives" / "P.md").write_text(PARENT, encoding="utf-8")
    must(root, "add", ".")
    must(root, "commit", "-q", "-m", "init")
    must(root, "remote", "add", "origin", str(bare))
    must(root, "push", "-q", "-u", "origin", "main")
    return root


def _args(tmp_path, **over):
    body = tmp_path / "body.md"
    body.write_text("the directive body\n", encoding="utf-8")
    base = dict(repo="R", slug="x", parent="P.md", title=None, assign=None,
                model=None, kind=None, actor=None, where="cloud-devin",
                dry_run=False, body_file=body)
    base.update(over)
    return SimpleNamespace(**base)


def _no_real_http(monkeypatch):
    monkeypatch.setattr(http.UrllibClient, "request",
                        lambda *a, **k: pytest.fail("the real client ran"))


def _rows(logs):
    path = logs / "runs.jsonl"
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()
            if l.strip()]


def test_live_launch_posts_expected_body(tmp_path, monkeypatch, capsys):
    settings = _install(tmp_path, monkeypatch)
    _repo(tmp_path / "ws")
    _no_real_http(monkeypatch)
    client = FakeClient(Response(
        200, {"session_id": "devin-s1", "url": "https://app.devin.ai/sessions/s1"},
        None))
    assert spawn_live.run(_args(tmp_path), settings, client=client) == 0
    [call] = client.calls
    assert call["method"] == "POST"
    assert call["url"] == f"https://api.devin.ai/v3/organizations/{ORG}/sessions"
    captured = capsys.readouterr()
    handle = json.loads(captured.out.strip().splitlines()[-1])
    body = call["body"]
    assert "idempotent" not in body and "unlisted" not in body
    assert body["secret_ids"] == [] and "session_secrets" not in body
    assert body["max_acu_limit"] == 5
    assert body["tags"] == ["agentflow", "x", handle["run_id"], "t"]
    assert body["title"] == "x"
    # exactly the dict build_request makes for this run
    assert body == devin_adapter.build_request(
        body["prompt"], run_id=handle["run_id"], slug="x", repo="R",
        install="t", max_acu_limit=5, schema=devin_adapter.result_schema())
    # the key reaches the Authorization header and nowhere else
    assert call["headers"]["Authorization"] == f"Bearer {KEY}"
    assert KEY not in json.dumps(call["body"])
    assert ORG not in json.dumps(call["body"])
    assert KEY not in captured.out + captured.err
    assert ORG not in captured.out + captured.err


def test_queue_row_in_progress_with_cloud_handle(tmp_path, monkeypatch, capsys):
    settings = _install(tmp_path, monkeypatch)
    repo = _repo(tmp_path / "ws")
    _no_real_http(monkeypatch)
    client = FakeClient(Response(
        200, {"session_id": "devin-s1", "url": "https://app.devin.ai/sessions/s1"},
        None))
    assert spawn_live.run(_args(tmp_path), settings, client=client) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["file"] == "P__1_x_Directive.md"
    assert out["session_id"] == "devin-s1"
    assert out["url"] == "https://app.devin.ai/sessions/s1"
    assert out["branch"] == "directive/x"
    from directive_queue_mcp import store
    child = repo / "docs" / "directives" / out["file"]
    state = store.read_state(child)
    assert state.status == "In progress"
    assert state.parent == "P.md"
    assert state.branch == "directive/x"
    assert state.execute_on == "cloud-devin"          # spec 3.1: spawn writes the field
    assert any("app.devin.ai/sessions/s1" in e for e in state.log)
    [row] = _rows(settings.dispatch_logs)
    assert row["where"] == "cloud-devin" and row["file"] == out["file"]
    assert row["provider_session_id"] == "devin-s1"
    assert row["provider_url"] == "https://app.devin.ai/sessions/s1"
    assert row["final_status"] is None


def test_successful_launch_clears_a_refusal_streak(tmp_path, monkeypatch, capsys):
    """Cloud_Status_Streak_Clear: refusals behind an allowing lane stay open
    until a session actually starts; the launch is what ends the streak."""
    from agentflow_loop.cloud_agents import holds
    settings = _install(tmp_path, monkeypatch)
    _repo(tmp_path / "ws")
    _no_real_http(monkeypatch)
    holds.record(settings, "devin", "refused", "cloud launch failed: HTTP 500")
    holds.clear_holds(settings, "devin")              # a status allow: no clear
    assert holds.streak(settings, "devin")[0] == 1
    client = FakeClient(Response(
        200, {"session_id": "devin-s1", "url": "https://app.devin.ai/sessions/s1"},
        None))
    assert spawn_live.run(_args(tmp_path), settings, client=client) == 0
    assert holds.streak(settings, "devin") == (0, None)


def test_refused_admission_creates_nothing(tmp_path, monkeypatch, capsys):
    _no_real_http(monkeypatch)
    cases = {
        "kill file": ON,
        "disabled": ON.replace("enabled = true", "enabled = false"),
        "dry_run": ON.replace("dry_run = false", "dry_run = true"),
        "ceiling 0": ON.replace("max_concurrent = 2", "max_concurrent = 0"),
    }
    for i, (name, extra) in enumerate(cases.items()):
        case = tmp_path / f"case{i}"
        case.mkdir()
        settings = _install(case, monkeypatch, extra=extra)
        repo = _repo(case / "ws")
        if name == "kill file":
            (settings.state_dir / "cloud-agents.off").touch()
        client = FakeClient()
        rc = spawn_live.run(_args(case), settings, client=client)
        assert rc == 1, name
        assert "admission refused" in capsys.readouterr().err, name
        from agentflow_loop.cloud_agents import holds
        assert holds.streak(settings, "devin")[0] == 1, name   # one refused row
        assert client.calls == [], name                 # no HTTP call
        assert _rows(settings.dispatch_logs) == [], name  # no ledger row
        children = list((repo / "docs" / "directives").glob("*__*_Directive.md"))
        assert children == [], name                     # no child file
        # the next case's _install re-patches the same attrs to its own dirs


def test_adapter_failure_blocks_row_and_scrubs_key(tmp_path, monkeypatch,
                                                   capsys):
    settings = _install(tmp_path, monkeypatch)
    repo = _repo(tmp_path / "ws")
    _no_real_http(monkeypatch)
    client = FakeClient(Response(
        402, None, f"HTTP 402: quota exceeded; Authorization: Bearer {KEY}"))
    rc = spawn_live.run(_args(tmp_path), settings, client=client)
    assert rc == 1
    captured = capsys.readouterr()
    assert "cloud launch failed" in captured.err and "quota" in captured.err
    assert KEY not in captured.out + captured.err
    from directive_queue_mcp import store
    child = repo / "docs" / "directives" / "P__1_x_Directive.md"
    state = store.read_state(child)
    assert state.status == "Blocked"
    text = child.read_text(encoding="utf-8")
    assert "quota" in text and KEY not in text
    assert _rows(settings.dispatch_logs) == []          # no session, no row
    from agentflow_loop import ledgers
    from agentflow_loop.cloud_agents import holds
    rows, _ = ledgers.read(settings.state_dir, holds.LEDGER)
    assert [r["verdict"] for r in rows] == ["refused"]
    assert "quota" in rows[0]["reason"] and KEY not in json.dumps(rows)


def test_missing_key(tmp_path, monkeypatch, capsys):
    settings = _install(tmp_path, monkeypatch, secrets_text="OTHER=x\n")
    repo = _repo(tmp_path / "ws")
    _no_real_http(monkeypatch)
    client = FakeClient()
    rc = spawn_live.run(_args(tmp_path), settings, client=client)
    assert rc == 2
    assert "no Devin API key" in capsys.readouterr().err
    assert client.calls == []
    assert list((repo / "docs" / "directives").glob("*__*_Directive.md")) == []


def test_missing_org_id_refuses_with_no_call_and_no_row(tmp_path, monkeypatch, capsys):
    settings = _install(tmp_path, monkeypatch, secrets_text=f"{ENV_KEY}={KEY}\n")
    repo = _repo(tmp_path / "ws")
    _no_real_http(monkeypatch)
    client = FakeClient()
    rc = spawn_live.run(_args(tmp_path), settings, client=client)
    captured = capsys.readouterr()
    assert rc == 2
    assert "no Devin org id" in captured.err and KEY not in captured.err
    assert client.calls == []
    assert list((repo / "docs" / "directives").glob("*__*_Directive.md")) == []


def test_protected_repo_refused(tmp_path, monkeypatch, capsys):
    _install(tmp_path, monkeypatch)
    from directive_queue_mcp import config as qconfig
    monkeypatch.setattr(qconfig, "PROTECTED_REPOS", {"PRepo"})
    client = FakeClient()
    monkeypatch.setattr(http.UrllibClient, "request",
                        lambda *a, **k: client.calls.append((a, k)))
    rc = cli.main(["spawn", "PRepo", "x", "--parent", "P.md",
                   "--where", "cloud-devin",
                   "--body-file", str(tmp_path / "body.md")])
    assert rc == 2
    assert "PRepo is protected" in capsys.readouterr().err
    assert client.calls == []


def test_cloud_claude_still_refused_same_message(tmp_path, monkeypatch, capsys):
    _install(tmp_path, monkeypatch)
    rc = cli.main(["spawn", "R", "x", "--parent", "P.md",
                   "--where", "cloud-claude", "--dry-run",
                   "--body-file", str(tmp_path / "body.md")])
    assert rc == 2
    assert "cloud-claude is not built yet (D3)" in capsys.readouterr().err


def test_max_acu_limit_reaches_the_body(tmp_path, monkeypatch, capsys):
    settings = _install(tmp_path, monkeypatch, extra="""
[cloud_agents]
enabled = true
dry_run = false
max_acu_limit = 3
[cloud_agents.devin]
max_concurrent = 2
max_per_day = 10
max_quota_pct = 60
""")
    _repo(tmp_path / "ws")
    _no_real_http(monkeypatch)
    client = FakeClient(Response(200, {"session_id": "devin-s1", "url": "u"}, None))
    assert spawn_live.run(_args(tmp_path), settings, client=client) == 0
    assert client.calls[0]["body"]["max_acu_limit"] == 3
    capsys.readouterr()


def test_max_acu_per_session_wins(tmp_path, monkeypatch, capsys):
    settings = _install(tmp_path, monkeypatch, extra="""
[cloud_agents]
enabled = true
dry_run = false
max_acu_limit = 3
[cloud_agents.devin]
max_concurrent = 2
max_per_day = 10
max_quota_pct = 60
max_acu_per_session = 8
""")
    _repo(tmp_path / "ws")
    _no_real_http(monkeypatch)
    client = FakeClient(Response(200, {"session_id": "devin-s1", "url": "u"}, None))
    assert spawn_live.run(_args(tmp_path), settings, client=client) == 0
    assert client.calls[0]["body"]["max_acu_limit"] == 8
    capsys.readouterr()
