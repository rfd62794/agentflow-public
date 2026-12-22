"""Cloud-agents D1b part 5: `agentflow cloud poll` - one beat over the open
cloud-devin rows: finished ingests to Review on a probe-confirmed branch,
dead causes mark_dead + Block the row, an open session is left alone, and a
closing row (same provider_session_id, a final_status) retires the session
from lane._live/_today. All offline: fake HttpClient, a local-path canonical
remote, tmp state."""

import json
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop.cloud_agents import http, lane, session_watch
from agentflow_loop.cloud_agents.http import Response

VERDICT = {"summary": "s", "verdict": "v", "details_md": "d",
           "status_change": None}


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
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, *, headers, body, timeout):
        self.calls.append({"method": method, "url": url,
                           "headers": dict(headers), "body": body})
        return self.responses.pop(0) if self.responses else Response(200, {}, None)


CHILD = """# Child

<!-- queue:start -->
## Queue

| Field | Value |
|---|---|
| Status | In progress |
| Assigned to | devin |
| Branch | directive/x |
| Base branch | - |
| Parent | P.md |
| Depth | 1 |

**Status log**
- 2026-11-07 00:00 · robert-claude · Approved → In progress — cloud-devin session pending
<!-- queue:end -->
"""


def _install(tmp_path, monkeypatch):
    """A work repo whose canonical remote is a local bare (its path names the
    canonical account so offline fetches work), the cloud child row In
    progress on branch directive/x pushed one commit past main."""
    ws = tmp_path / "ws"
    ws.mkdir()
    state = tmp_path / "state"
    logs = state / "dispatch_logs"
    logs.mkdir(parents=True)
    root = ws / "R"
    (root / "docs" / "directives").mkdir(parents=True)
    bare = ws / "remotes" / "rfd62794" / "R.git"
    must(ws, "init", "-q", "-b", "main", "--bare", str(bare))
    must(ws, "init", "-q", "-b", "main", str(root))
    (root / "README.md").write_text("demo\n", encoding="utf-8")
    (root / "docs" / "directives" / "P__1_x_Directive.md").write_text(
        CHILD, encoding="utf-8")
    must(root, "add", ".")
    must(root, "commit", "-q", "-m", "init")
    must(root, "remote", "add", "origin", str(bare))
    must(root, "push", "-q", "-u", "origin", "main")
    # the cloud run's work: one commit on directive/x only, pushed
    must(root, "checkout", "-q", "-b", "directive/x")
    (root / "work.txt").write_text("work\n", encoding="utf-8")
    must(root, "add", ".")
    must(root, "commit", "-q", "-m", "work")
    must(root, "push", "-q", "-u", "origin", "directive/x")
    must(root, "checkout", "-q", "main")
    from directive_queue_mcp import config as qconfig
    monkeypatch.setattr(qconfig, "WORKSPACE_ROOT", ws)
    monkeypatch.setattr(qconfig, "DISPATCH_LOG_DIR", logs)
    monkeypatch.setattr(qconfig, "PROTECTED_REPOS", frozenset())
    monkeypatch.setattr(qconfig, "commit_status_enabled",
                        lambda env=None: False)
    settings = SimpleNamespace(
        name="t", workspace=ws, state_dir=state, secrets_file=None,
        dispatch_logs=logs, source=None)
    return settings, root, logs


def _open_row(settings, logs, *, session="s1", started=None):
    started = started or datetime.now().astimezone().isoformat()
    row = {"repo": "R", "file": "P__1_x_Directive.md", "agent": "cloud-devin",
           "pid": 0, "proc_started": None, "started": started,
           "log": str(logs / "cloud.log"), "where": "cloud-devin",
           "provider": "devin", "provider_session_id": session,
           "provider_url": f"https://app.devin.ai/sessions/{session}",
           "acus": None, "cost_usd": None, "cost_estimated": False,
           "final_status": None}
    with open(logs / "runs.jsonl", "a", encoding="utf-8") as out:
        out.write(json.dumps(row) + "\n")
    return row


def _rows(logs):
    path = logs / "runs.jsonl"
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()
            if l.strip()]


def _status(settings):
    return {"session_id": "s1"}


def _state(root):
    from directive_queue_mcp import store
    return store.read_state(root / "docs" / "directives"
                            / "P__1_x_Directive.md")


def test_finished_session_moves_row_to_review(tmp_path, monkeypatch, capsys):
    settings, root, logs = _install(tmp_path, monkeypatch)
    _open_row(settings, logs)
    client = FakeClient(Response(
        200, {"status": "running", "status_detail": "finished", "structured_output": VERDICT}, None))
    assert session_watch.run(settings, client=client) == 0
    assert _state(root).status == "Review"
    rows = _rows(logs)
    assert len(rows) == 2
    assert rows[1]["provider_session_id"] == "s1"
    assert rows[1]["final_status"] == "finished"
    # lane._live no longer counts the closed session; _today still counts it once
    assert lane._live(rows, "devin") == 0
    assert lane._today(rows, "devin", datetime.now().astimezone()) == 1
    out = capsys.readouterr().out
    assert "finished -> review" in out


def test_expired_session_marks_dead_and_blocks(tmp_path, monkeypatch, capsys):
    settings, root, logs = _install(tmp_path, monkeypatch)
    _open_row(settings, logs)
    client = FakeClient(Response(200, {"status": "error"}, None))
    assert session_watch.run(settings, client=client) == 0
    assert _state(root).status == "Blocked"
    rows = _rows(logs)
    assert len(rows) == 2 and rows[1]["final_status"] == "expired"
    assert lane._live(rows, "devin") == 0
    tail = (logs / "cloud.log").read_text(encoding="utf-8")
    assert "[cloud_expired]" in tail
    record = json.loads(Path(f"{logs / 'cloud.log'}.exit.json")
                      .read_text(encoding="utf-8"))
    assert record["cause"] == "cloud_expired" and record["pid"] == 0


def test_quota_answer_marks_dead_and_blocks(tmp_path, monkeypatch, capsys):
    settings, root, logs = _install(tmp_path, monkeypatch)
    _open_row(settings, logs)
    client = FakeClient(Response(402, None, "HTTP 402: quota exceeded"))
    assert session_watch.run(settings, client=client) == 0
    assert _state(root).status == "Blocked"
    rows = _rows(logs)
    assert len(rows) == 2 and rows[1]["final_status"] == "cloud_quota"
    tail = (logs / "cloud.log").read_text(encoding="utf-8")
    assert "[cloud_quota]" in tail


def test_open_session_left_alone(tmp_path, monkeypatch, capsys):
    settings, root, logs = _install(tmp_path, monkeypatch)
    _open_row(settings, logs)
    client = FakeClient(Response(200, {"status": "running", "status_detail": "working"}, None))
    assert session_watch.run(settings, client=client) == 0
    assert _state(root).status == "In progress"
    assert len(_rows(logs)) == 1                      # no closing row
    assert lane._live(_rows(logs), "devin") == 1
    assert "still running" in capsys.readouterr().out


def test_no_open_sessions(tmp_path, monkeypatch, capsys):
    settings, _root, _logs = _install(tmp_path, monkeypatch)
    client = FakeClient()
    assert session_watch.run(settings, client=client) == 0
    assert "no open cloud-devin sessions" in capsys.readouterr().out
    assert client.calls == []


def test_dry_run_changes_nothing(tmp_path, monkeypatch, capsys):
    settings, root, logs = _install(tmp_path, monkeypatch)
    _open_row(settings, logs)
    client = FakeClient(Response(
        200, {"status": "running", "status_detail": "finished", "structured_output": VERDICT}, None))
    assert session_watch.run(settings, client=client, dry_run=True) == 0
    assert "would ingest" in capsys.readouterr().out
    assert _state(root).status == "In progress"       # no write
    assert len(_rows(logs)) == 1                      # no closing row


def test_blocked_twice_blocks_row(tmp_path, monkeypatch, capsys):
    settings, root, logs = _install(tmp_path, monkeypatch)
    _open_row(settings, logs)
    client = FakeClient(Response(200, {"status": "running", "status_detail": "waiting_for_user"}, None),
                        Response(200, {"status": "running", "status_detail": "waiting_for_user"}, None))
    assert session_watch.run(settings, client=client) == 0
    assert _state(root).status == "In progress"       # first block: canned reply
    assert (logs / "cloud.log.canned.json").is_file()
    assert session_watch.run(settings, client=client) == 0
    assert _state(root).status == "Blocked"           # second block: row blocks
    rows = _rows(logs)
    assert rows[-1]["final_status"] == "blocked"
    assert lane._live(rows, "devin") == 0


def test_closing_row_records_the_providers_acus_or_none(tmp_path, monkeypatch, capsys):
    settings, root, logs = _install(tmp_path, monkeypatch)
    _open_row(settings, logs)
    client = FakeClient(Response(200, {
        "status": "running", "status_detail": "finished", "acus_consumed": 1.25,
        "structured_output": VERDICT}, None))
    assert session_watch.run(settings, client=client) == 0
    assert _rows(logs)[1]["acus"] == 1.25
    (tmp_path / "b").mkdir()
    settings2, root2, logs2 = _install(tmp_path / "b", monkeypatch)
    _open_row(settings2, logs2)
    client = FakeClient(Response(200, {"status": "error"}, None))   # no figure
    assert session_watch.run(settings2, client=client) == 0
    assert _rows(logs2)[1]["acus"] is None


def test_missing_org_id_refuses_the_real_client_without_a_call(tmp_path, monkeypatch,
                                                               capsys):
    settings, root, logs = _install(tmp_path, monkeypatch)
    _open_row(settings, logs)
    secrets = tmp_path / "secrets.env"
    secrets.write_text("DEVIN_API_KEY=cog_ONLYKEY99\n", encoding="utf-8")
    settings.secrets_file = secrets
    monkeypatch.setattr(http.UrllibClient, "request",
                        lambda *a, **k: pytest.fail("the real client ran"))
    assert session_watch.run(settings) == 2
    out = capsys.readouterr().out
    assert "cannot be polled" in out and "cog_ONLYKEY99" not in out
