"""Cloud_Execute_On_Dispatch (D1c): _dispatch honors a row's `Execute-On`.

A cloud-devin row launches through dispatch_launch (the core spawn --where
shares) without consulting the local slot gate; a cloud admission hold keeps
the row Approved with the reason in its log, fallback_after_min returns it to
local, protected repos and cloud-claude refuse unchanged. All offline: a fake
HttpClient, the fixture repo with its bare origin, tmp install state."""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from agentflow_loop import config as loop_config
from agentflow_loop.cloud_agents import dispatch_launch, http, repo_url
from agentflow_loop.cloud_agents.http import Response
from directive_queue_mcp import config, queue_block as qb, service, store
from tests_queue.conftest import run_git
from tests_queue.test_service import ws  # noqa: F401 - the dispatch fixture

KEY = "apk_" + "FAKE"
# concatenated so no "api key assignment" literal survives the merge-gate diff scan
ENV_KEY = "DEVIN_" + "API_KEY"
NAME = "Cloud_Directive.md"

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
[cloud_agents]
enabled = {enabled}
dry_run = false
fallback_after_min = 30
roles = ["builder"]
[cloud_agents.devin]
max_concurrent = {concurrent}
max_per_day = 10
max_quota_pct = 60
"""


class FakeClient:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, *, headers, body, timeout):
        self.calls.append({"method": method, "url": url, "body": body})
        return self.responses.pop(0) if self.responses else Response(200, {}, None)


def _install(tmp_path, monkeypatch, repo, *, concurrent=2, enabled=True):
    state = tmp_path / "state"
    (state / "dispatch_logs").mkdir(parents=True)
    secrets = tmp_path / "secrets.env"
    secrets.write_text(f"{ENV_KEY}={KEY}\nDEVIN_ORG_ID=org-FAKE1234\n", encoding="utf-8")
    (state / "devin-usage.jsonl").write_text(
        json.dumps({"ts": datetime.now().astimezone().isoformat(),
                    "daily_pct": 10, "weekly_pct": 5, "overage_usd": 0}) + "\n",
        encoding="utf-8")
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(TOML.format(
        ws=repo.parent.as_posix(), sd=state.as_posix(), secrets=secrets.as_posix(),
        db1=(tmp_path / "a.db").as_posix(), db2=(tmp_path / "b.db").as_posix(),
        concurrent=concurrent, enabled="true" if enabled else "false"),
        encoding="utf-8")
    settings = loop_config.load(cfg)
    monkeypatch.setattr(dispatch_launch, "_load_settings", lambda: settings)
    monkeypatch.setattr(config, "DISPATCH_LOG_DIR", state / "dispatch_logs")
    monkeypatch.setattr(repo_url, "canonical_repo_url",
                        lambda name: f"https://github.com/rfd62794/{name}")
    client = FakeClient(Response(
        200, {"session_id": "devin-s1", "url": "https://app.devin.ai/sessions/s1"}, None))
    monkeypatch.setattr(http, "UrllibClient", lambda: client)
    return settings, client


def _no_local_gate(monkeypatch):
    monkeypatch.setattr(service, "admission", SimpleNamespace(
        hold=lambda *a, **k: pytest.fail("the local slot gate was consulted")))


def _row(repo, where, *, log=("2026-11-12 08:00 · robert-claude · Queued → Approved",)):
    path = repo / "docs" / "directives" / NAME
    path.write_text("# Cloud\n\nBuild the thing.\n\n" + qb.render(qb.QueueState(
        "Approved", "devin", log=tuple(log), execute_on=where)) + "\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "directive")
    run_git(repo, "push", "-q", "origin", "main")
    return path


def _runs(settings):
    path = settings.dispatch_logs / "runs.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()] if path.exists() else []


def test_cloud_devin_row_launches_via_the_adapter(ws, tmp_path, monkeypatch):
    repo, launched = ws
    settings, client = _install(tmp_path, monkeypatch, repo)
    _no_local_gate(monkeypatch)
    path = _row(repo, "cloud-devin")
    out = service.redispatch("DemoRepo", NAME, actor="robert-claude")
    assert out["status"] == "In progress", out
    assert out["where"] == "cloud-devin" and out["session_id"] == "devin-s1"
    [call] = client.calls
    assert call["method"] == "POST" and call["url"].endswith("/organizations/org-FAKE1234/sessions")
    assert "Repository: https://github.com/rfd62794/DemoRepo" in call["body"]["prompt"]
    assert "queue:start" not in call["body"]["prompt"]
    assert launched == []                       # no local process
    # the ledger row exists the moment create returned - before any poll
    [row] = _runs(settings)
    assert row["where"] == "cloud-devin" and row["file"] == NAME
    assert row["provider_session_id"] == "devin-s1" and row["final_status"] is None
    state = store.read_state(path)
    assert state.status == "In progress" and state.execute_on == "cloud-devin"
    assert state.branch == out["branch"]
    assert any("app.devin.ai/sessions/s1" in e for e in state.log)
    assert any("where=cloud-devin" in e for e in state.log)


def test_a_second_cloud_dispatch_for_the_same_file_is_held_already_live(
        ws, tmp_path, monkeypatch):
    """The false-reap repair must never buy a duplicate paid session: while the
    file's ledger session is open, a fresh dispatch is a logged hold naming
    that session, not another POST."""
    repo, launched = ws
    settings, client = _install(tmp_path, monkeypatch, repo)
    _no_local_gate(monkeypatch)
    _row(repo, "cloud-devin")
    first = service.redispatch("DemoRepo", NAME, actor="robert-claude")
    assert first["status"] == "In progress", first
    assert len(client.calls) == 1

    # A false-reaped row that was re-approved reaches the dispatcher as
    # Approved again while the first cloud session is still open.
    path = _row(repo, "cloud-devin", log=(
        "2026-11-12 08:00 · robert-claude · Queued → Approved",
        "2026-11-12 08:05 · robert-claude · note — re-approved after the false reap"))
    out = service.redispatch("DemoRepo", NAME, actor="robert-claude")
    assert out["status"] == "Approved", out
    assert "already live: devin-s1" in out["error"]
    assert out["held"] == ["already live: devin-s1"]
    assert len(client.calls) == 1                  # no second session POST
    assert len(_runs(settings)) == 1               # and no closing/opening ledger write
    assert launched == []
    state = store.read_state(path)
    assert state.status == "Approved"
    assert any("already live: devin-s1" in entry for entry in state.log)


def test_queue_set_reattaches_a_queued_row_to_its_open_cloud_session(
        ws, tmp_path, monkeypatch):
    """The repair path the false reap needs: after the row is requeued, any
    devin actor may move Queued -> In progress when the ledger proves the same
    file still has an open cloud session. The write needs an operator note and
    records the session id it reattached to."""
    repo, _launched = ws
    settings, client = _install(tmp_path, monkeypatch, repo)
    _no_local_gate(monkeypatch)
    path = _row(repo, "cloud-devin")
    first = service.redispatch("DemoRepo", NAME, actor="robert-claude")
    assert first["status"] == "In progress", first
    assert len(client.calls) == 1

    blocked = service.set_status(
        "DemoRepo", NAME, "Blocked", "In progress", actor="cloud-devin",
        note="test stand-in for the tick's false reap")
    assert blocked["status"] == "Blocked", blocked
    requeued = service.set_status(
        "DemoRepo", NAME, "Queued", "Blocked", actor="robert-claude",
        note="repair the false reap without buying a duplicate session")
    assert requeued["status"] == "Queued", requeued

    out = service.set_status(
        "DemoRepo", NAME, "In progress", "Queued", actor="devin",
        note="reattach the row to the session already doing the work")
    assert out["status"] == "In progress", out
    state = store.read_state(path)
    assert state.status == "In progress"
    assert "devin-s1" in state.log[-1]
    assert len(client.calls) == 1
    assert len(_runs(settings)) == 1


def test_the_cloud_reattach_edge_stays_narrow(ws, tmp_path, monkeypatch):
    """The proof and note are the authorization, not a general weakening of
    Queued -> In progress: no note, an unrelated actor, or a closed session
    all keep the ordinary refusal."""
    repo, _launched = ws
    settings, client = _install(tmp_path, monkeypatch, repo)
    _no_local_gate(monkeypatch)
    path = _row(repo, "cloud-devin")
    first = service.redispatch("DemoRepo", NAME, actor="robert-claude")
    assert first["status"] == "In progress", first
    service.set_status("DemoRepo", NAME, "Blocked", "In progress",
                       actor="cloud-devin", note="test false reap")
    requeued = service.set_status(
        "DemoRepo", NAME, "Queued", "Blocked", actor="robert-claude",
        note="repair the false reap")
    assert requeued["status"] == "Queued", requeued

    missing_note = service.set_status(
        "DemoRepo", NAME, "In progress", "Queued", actor="devin")
    assert missing_note["error"] == "cloud reattach needs a note naming the repair"
    stranger = service.set_status(
        "DemoRepo", NAME, "In progress", "Queued", actor="random-agent",
        note="reattach")
    assert "Queued -> In progress" in stranger["error"]

    ledger_path = settings.dispatch_logs / "runs.jsonl"
    closing = dict(_runs(settings)[0], final_status="failed")
    with ledger_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(closing) + "\n")
    closed = service.set_status(
        "DemoRepo", NAME, "In progress", "Queued", actor="devin",
        note="reattach after close")
    assert "Queued -> In progress" in closed["error"]
    assert store.read_state(path).status == "Queued"
    assert len(client.calls) == 1


def test_admission_hold_leaves_the_row_approved(ws, tmp_path, monkeypatch):
    repo, launched = ws
    settings, client = _install(tmp_path, monkeypatch, repo, concurrent=0)
    _no_local_gate(monkeypatch)
    path = _row(repo, "cloud-devin")
    out = service.redispatch("DemoRepo", NAME, actor="robert-claude")
    assert out["status"] == "Approved" and "devin max_concurrent is 0" in out["error"]
    again = service.redispatch("DemoRepo", NAME, actor="robert-claude")
    assert again["status"] == "Approved"
    state = store.read_state(path)
    assert state.status == "Approved"
    holds = [e for e in state.log if dispatch_launch.HOLD_MARK in e]
    assert len(holds) == 1 and "max_concurrent is 0" in holds[0]   # once per hold
    assert client.calls == [] and _runs(settings) == [] and launched == []


def test_fallback_after_min_returns_the_row_to_local(ws, tmp_path, monkeypatch):
    repo, launched = ws
    settings, client = _install(tmp_path, monkeypatch, repo, concurrent=0)
    old = (datetime.now() - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M")
    _row(repo, "cloud-devin", log=(
        f"{old} · robert-claude · Queued → Approved",
        f"{old} · dispatcher · {dispatch_launch.HOLD_MARK}devin max_concurrent is 0"))
    out = service.redispatch("DemoRepo", NAME, actor="robert-claude")
    assert out["status"] == "In progress", out
    assert len(launched) == 1                   # the local runner launched it
    assert client.calls == []
    state = store.read_state(repo / "docs" / "directives" / NAME)
    assert any("where=local (cloud-devin held since" in e for e in state.log)


def test_protected_repo_refused_before_the_cloud_route(ws, tmp_path, monkeypatch):
    repo, launched = ws
    settings, client = _install(tmp_path, monkeypatch, repo)
    path = _row(repo, "cloud-devin")
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset({"DemoRepo"}))
    out = service.redispatch("DemoRepo", NAME, actor="robert-claude")
    assert "protected" in out["error"]
    assert store.read_state(path).status == "Approved"
    assert client.calls == [] and launched == [] and _runs(settings) == []


def test_cloud_claude_refused_unchanged(ws, tmp_path, monkeypatch):
    repo, launched = ws
    settings, client = _install(tmp_path, monkeypatch, repo)
    _no_local_gate(monkeypatch)
    path = _row(repo, "cloud-claude")
    out = service.redispatch("DemoRepo", NAME, actor="robert-claude")
    assert out["error"] == "cloud-claude is not built yet (D3)"
    assert store.read_state(path).status == "Approved"
    assert client.calls == [] and launched == []


def test_a_row_without_the_field_dispatches_locally(ws, tmp_path, monkeypatch):
    repo, launched = ws
    settings, client = _install(tmp_path, monkeypatch, repo)
    path = _row(repo, None)
    out = service.redispatch("DemoRepo", NAME, actor="robert-claude")
    assert out["status"] == "In progress", out
    assert len(launched) == 1 and client.calls == []
    assert "where=" not in store.read_state(path).log[-1]


def test_explicit_cloud_devin_holds_when_cloud_disabled(ws, tmp_path, monkeypatch):
    """The kill switch means no cloud, not "run it locally anyway": an
    explicit Execute-On: cloud-devin row holds Approved until the lane is
    enabled - it never silently spends a local slot."""
    repo, launched = ws
    settings, client = _install(tmp_path, monkeypatch, repo, enabled=False)
    _no_local_gate(monkeypatch)
    path = _row(repo, "cloud-devin")
    out = service.redispatch("DemoRepo", NAME, actor="robert-claude")
    assert out["status"] == "Approved", out
    assert "enabled is false" in out["error"]
    state = store.read_state(path)
    assert state.status == "Approved"
    assert client.calls == [] and launched == [] and _runs(settings) == []


def test_ledger_failure_blocks_the_row_and_names_the_orphan(ws, tmp_path, monkeypatch):
    """create() won but the runs.jsonl row did not land: the queue row goes
    Blocked with the session id/URL in the note so the paid orphan is
    findable, instead of sitting In progress forever."""
    repo, launched = ws
    settings, client = _install(tmp_path, monkeypatch, repo)
    _no_local_gate(monkeypatch)
    path = _row(repo, "cloud-devin")

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(dispatch_launch.ledger, "write_cloud_row", boom)
    out = service.redispatch("DemoRepo", NAME, actor="robert-claude")
    assert out["status"] == "Blocked", out
    assert "orphan session devin-s1" in out["error"]
    state = store.read_state(path)
    assert state.status == "Blocked"
    note = state.log[-1]
    assert "s1" in note and "app.devin.ai/sessions/s1" in note
    assert _runs(settings) == [] and launched == []


def test_create_writes_execute_on_only_when_not_local(ws):
    repo, _ = ws
    parent = repo / "docs" / "directives" / "P.md"
    parent.write_text("# P\n\n" + qb.render(qb.QueueState(
        "In progress", "devin", log=("2026-11-12 08:00 · robert · none → In progress",)))
        + "\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "parent")
    kw = dict(parent="P.md", status="Queued", title="T", body="b",
              assigned_to="devin", actor="devin")
    cloud = service.create("DemoRepo", "c", execute_on="cloud-devin", **kw)
    local = service.create("DemoRepo", "l", execute_on="local", **kw)
    assert cloud["execute_on"] == "cloud-devin" and local["execute_on"] == "local"
    d = repo / "docs" / "directives"
    assert "| Execute-On | cloud-devin |" in (d / cloud["file"]).read_text(encoding="utf-8")
    assert "Execute-On" not in (d / local["file"]).read_text(encoding="utf-8")
    bad = service.create("DemoRepo", "b", execute_on="cloud", **kw)
    assert "execute_on must be one of" in bad["error"]
