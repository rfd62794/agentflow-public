"""Cloud-agents: the Devin v3 session adapter - all offline.

A fake HttpClient records every call; tmp_path holds the ledger state; no real
key, org id, secrets file or server is ever touched. Facts behind the v3 shapes:
docs/notes/cloud-devin-v3-facts.md.
"""

import json
from types import SimpleNamespace

import pytest

from agentflow_loop.cloud_agents import (
    adapter as cloud, dead, devin_adapter, http, ledger, prompt)

KEY = "cog_TESTKEY9"
ORG = "org-TESTORG1234"
BASE = "https://api.devin.ai/v3"
SESS = f"{BASE}/organizations/{ORG}/sessions"


class FakeClient:
    """http.HttpClient-shaped fake: records calls, returns queued Responses."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, *, headers, body, timeout):
        self.calls.append({"method": method, "url": url,
                           "headers": dict(headers), "body": body})
        return self.responses.pop(0) if self.responses else http.Response(200, {}, None)


def ok(body):
    return http.Response(200, body, None)


def handle(**over):
    fields = dict(where="cloud-devin", session_id="devin-s1",
                  url="https://app.devin.ai/sessions/s1", run_id="run-1",
                  slug="x", repo="R", branch="directive/x",
                  created_at="2026-10-10T12:00:00")
    fields.update(over)
    return cloud.CloudHandle(**fields)


def make_request(directive_text="do the thing", *, run_id="run-1", slug="x",
                 repo="R", install="t", max_acu_limit=5):
    prompt_text = prompt.build_prompt(
        directive_text=directive_text, persona_text="a persona",
        repo_url="https://github.com/rfd62794/R", base_branch="main",
        branch=f"directive/{slug}", run_id=run_id)
    return devin_adapter.DevinRequest(
        body=devin_adapter.build_request(
            prompt_text, run_id=run_id, slug=slug, repo=repo, install=install,
            max_acu_limit=max_acu_limit, schema=devin_adapter.result_schema()),
        run_id=run_id, slug=slug, repo=repo, branch=f"directive/{slug}")


def adapter_with(client, key=KEY, org=ORG):
    return devin_adapter.DevinAdapter(client, key, org)


CREATED = {"session_id": "devin-s1", "url": "https://app.devin.ai/sessions/s1",
           "status": "new", "acus_consumed": 0, "tags": [], "pull_requests": []}


# --- create -------------------------------------------------------------------


def test_create_posts_to_the_v3_org_path_with_bearer_auth():
    client = FakeClient(ok(CREATED))
    h = adapter_with(client).create(make_request())
    [call] = client.calls
    assert call["method"] == "POST" and call["url"] == SESS
    assert call["headers"]["Authorization"] == f"Bearer {KEY}"
    assert "/v1" not in call["url"]
    assert h.session_id == "devin-s1" and h.where == "cloud-devin"
    assert h.url == "https://app.devin.ai/sessions/s1"


def test_create_body_lists_only_v3_fields_and_no_secret_values():
    client = FakeClient(ok(CREATED))
    adapter_with(client).create(make_request(max_acu_limit=7))
    body = client.calls[0]["body"]
    assert set(body) == {"prompt", "max_acu_limit", "tags", "title", "secret_ids",
                         "structured_output_schema", "structured_output_required"}
    assert "idempotent" not in body and "unlisted" not in body      # v1-only
    assert "create_as_user_id" not in body and "session_secrets" not in body
    assert body["max_acu_limit"] == 7 and body["secret_ids"] == []
    assert body["tags"] == ["agentflow", "x", "run-1", "t"]
    assert body["title"] == "x" and body["prompt"].startswith("Run id: run-1")
    assert len(json.dumps(devin_adapter.result_schema())) < 64 * 1024
    blob = json.dumps(body)
    assert prompt.find_secret_like(blob) == []      # body, prompt and tags clean
    assert KEY not in blob and ORG not in blob


def test_planted_secret_in_the_directive_refuses_the_build():
    with pytest.raises(ValueError) as excinfo:
        prompt.build_prompt(directive_text="the key is apk_PLANTED123 use it",
                            persona_text="", repo_url="https://github.com/rfd62794/R",
                            base_branch="main", branch="directive/x", run_id="r")
    assert "apk_" in str(excinfo.value)
    assert "apk_PLANTED123" not in str(excinfo.value)
    assert http._scrub("Bearer apk_XYZ failed", ["Bearer apk_XYZ"]) == "*** failed"


@pytest.mark.parametrize("sent,want", [
    ("devin-abc", "devin-abc"), ("abc", "devin-abc"), ("", "")])
def test_handle_keeps_the_devin_id(sent, want):
    assert devin_adapter.devin_id(sent) == want
    client = FakeClient(ok({**CREATED, "session_id": sent or None,
                            "devin_id": None}))
    if not want:
        with pytest.raises(cloud.AdapterError):
            adapter_with(client).create(make_request())
    else:
        assert adapter_with(client).create(make_request()).session_id == want


def test_handle_recorded_before_first_poll(tmp_path, monkeypatch):
    """Spec 1.4 step 5: the ledger write lands between create's POST and the
    first status GET, so a crash cannot orphan a paid session."""
    events = []
    client = FakeClient(ok(CREATED), ok({**CREATED, "status": "running",
                                         "status_detail": "working"}))
    orig = client.request

    def request(method, url, **kw):
        events.append(("http", method))
        return orig(method, url, **kw)
    client.request = request
    from directive_queue_mcp import runner
    monkeypatch.setattr(runner, "record_run",
                        lambda *a, **k: events.append(("ledger",)))
    adapter = adapter_with(client)
    h = adapter.create(make_request())
    ledger.write_cloud_row("R", "F.md", h, tmp_path / "run.log", live=True)
    adapter.status(h)
    assert events == [("http", "POST"), ("ledger",), ("http", "GET")]


def test_runs_jsonl_row_has_where_and_devin_id(tmp_path, monkeypatch):
    """The row goes through runner.record_run: core fields intact, the cloud
    fields additive; provider_session_id carries the devin_id."""
    from directive_queue_mcp import config as queue_config
    monkeypatch.setattr(queue_config, "DISPATCH_LOG_DIR", tmp_path)
    ledger.write_cloud_row("R", "F.md", handle(), tmp_path / "run.log", live=True)
    row = json.loads((tmp_path / "runs.jsonl").read_text(encoding="utf-8").strip())
    assert row["repo"] == "R" and row["file"] == "F.md"
    assert row["agent"] == "cloud-devin" and row["pid"] == 0
    assert row["where"] == "cloud-devin"
    assert row["provider_session_id"] == "devin-s1"
    assert row["provider_url"] == "https://app.devin.ai/sessions/s1"
    assert "cost_usd" in row and "final_status" in row
    assert KEY not in json.dumps(row) and ORG not in json.dumps(row)


def test_live_guard_refuses_row_write(tmp_path, monkeypatch):
    from directive_queue_mcp import config as queue_config
    monkeypatch.setattr(queue_config, "DISPATCH_LOG_DIR", tmp_path)
    with pytest.raises(RuntimeError):
        ledger.write_cloud_row("R", "F.md", handle(), tmp_path / "run.log")
    assert not (tmp_path / "runs.jsonl").exists()      # nothing reached the ledger


# --- get / status -------------------------------------------------------------


def test_status_gets_the_devin_id_path_and_reads_v3_fields():
    client = FakeClient(ok({
        "status": "running", "status_detail": "finished", "acus_consumed": 1.5,
        "structured_output": {"summary": "s", "verdict": "v"},
        "pull_requests": [{"pr_url": "https://github.com/rfd62794/R/pull/9",
                           "pr_state": "open"}]}))
    st = adapter_with(client).status(handle(session_id="s1"))   # bare id gets prefixed
    [call] = client.calls
    assert call["method"] == "GET" and call["url"] == f"{SESS}/devin-s1"
    assert call["body"] is None
    assert st.state == "finished" and st.acus == 1.5
    assert st.pr_url == "https://github.com/rfd62794/R/pull/9"
    assert st.structured_output == {"summary": "s", "verdict": "v"}


@pytest.mark.parametrize("status,detail,want", [
    ("new", None, "working"), ("claimed", None, "working"),
    ("resuming", None, "working"),
    ("running", "working", "working"),
    ("running", "waiting_for_user", "blocked"),
    ("running", "waiting_for_approval", "blocked"),
    ("running", "finished", "finished"),
    ("running", None, "unknown"), ("running", "something_new", "unknown"),
    ("exit", None, "finished"), ("error", None, "expired"),
    ("suspended", "inactivity", "blocked"), ("suspended", "user_request", "blocked"),
    ("suspended", "out_of_credits", "expired"),
    ("suspended", "payment_declined", "expired"),
    ("suspended", "error", "expired"),
    ("suspended", None, "unknown"), ("suspended", "brand_new", "unknown"),
    ("something_new", None, "unknown"), (None, None, "unknown"),
    ("", "finished", "unknown"),
])
def test_status_mapping_unknown_is_never_done(status, detail, want):
    client = FakeClient(ok({"status": status, "status_detail": detail}))
    st = adapter_with(client).status(handle())
    assert st.state == want


def test_unreported_acus_are_none_never_zero():
    for body in ({"status": "new"}, {"status": "new", "acus_consumed": "3"},
                 {"status": "new", "acus_consumed": True}):
        client = FakeClient(ok(body), ok(body))
        adapter = adapter_with(client)
        assert adapter.status(handle()).acus is None
        assert adapter.cost(handle()) is None
    client = FakeClient(ok({"status": "new", "acus_consumed": 0.5}))
    assert adapter_with(client).cost(handle()) == {"acus": 0.5}


def test_result_is_the_structured_output_or_none():
    client = FakeClient(ok({"status": "exit", "structured_output": {"a": 1}}),
                        ok({"status": "exit", "structured_output": "text"}))
    adapter = adapter_with(client)
    assert adapter.result(handle()) == {"a": 1}
    assert adapter.result(handle()) is None


# --- list (cursor pagination) -------------------------------------------------


def test_list_first_page_has_no_after_and_follows_end_cursor():
    page1 = {"items": [{"session_id": "devin-a"}], "end_cursor": "CUR=1",
             "has_next_page": True, "total": 2}
    page2 = {"items": [{"session_id": "devin-b"}], "end_cursor": None,
             "has_next_page": False, "total": 2}
    client = FakeClient(ok(page1), ok(page2))
    got = [s["session_id"] for s in adapter_with(client).iter_sessions(page_size=1)]
    assert got == ["devin-a", "devin-b"]
    assert [c["url"] for c in client.calls] == [
        f"{SESS}?first=1", f"{SESS}?first=1&after=CUR%3D1"]
    assert all(c["method"] == "GET" for c in client.calls)


def test_list_stops_when_a_next_page_has_no_cursor_or_hits_max_pages():
    stuck = {"items": [{"session_id": "devin-a"}], "end_cursor": None,
             "has_next_page": True}
    client = FakeClient(ok(stuck), ok(stuck))
    assert len(list(adapter_with(client).iter_sessions())) == 1
    assert len(client.calls) == 1
    forever = {"items": [], "end_cursor": "c", "has_next_page": True}
    client = FakeClient(*[ok(forever) for _ in range(5)])
    assert list(adapter_with(client).iter_sessions(max_pages=3)) == []
    assert len(client.calls) == 3


def test_list_sessions_single_page_shape():
    page = {"items": [], "end_cursor": None, "has_next_page": False, "total": 0}
    client = FakeClient(ok(page))
    assert adapter_with(client).list_sessions(first=1) == page
    assert client.calls[0]["url"] == f"{SESS}?first=1"


# --- archive / cancel ---------------------------------------------------------


def test_archive_posts_to_the_archive_path_and_cancel_stays_false():
    client = FakeClient(ok({"is_archived": True}),
                        http.Response(403, {"detail": "nope"}, "HTTP 403"))
    adapter = adapter_with(client)
    assert adapter.archive(handle()) is True
    assert client.calls[0]["method"] == "POST"
    assert client.calls[0]["url"] == f"{SESS}/devin-s1/archive"
    assert adapter.archive(handle()) is False         # a refusal is False, not a raise
    assert adapter.cancel(handle()) is False
    assert len(client.calls) == 2                      # cancel made no call


# --- /v3/self probe -----------------------------------------------------------


def test_probe_self_ok_returns_no_org_id_or_key():
    client = FakeClient(ok({"principal_type": "service_user",
                            "service_user_id": "su-secretid",
                            "service_user_name": "AgentFlow", "org_id": ORG}))
    got = devin_adapter.probe_self(client, KEY, ORG)
    [call] = client.calls
    assert call["method"] == "GET" and call["url"] == f"{BASE}/self"
    assert call["headers"]["Authorization"] == f"Bearer {KEY}"
    assert got == {"ok": True, "status": 200, "principal_type": "service_user",
                   "service_user_name": "AgentFlow", "org_match": True,
                   "error": None}
    assert ORG not in json.dumps(got) and "su-secretid" not in json.dumps(got)


def test_probe_self_org_mismatch_and_unknown():
    client = FakeClient(ok({"principal_type": "service_user", "org_id": "org-OTHER99"}),
                        ok({"principal_type": "service_user", "org_id": None}))
    assert devin_adapter.probe_self(client, KEY, ORG)["org_match"] is False
    assert devin_adapter.probe_self(client, KEY, ORG)["org_match"] is None


@pytest.mark.parametrize("resp", [
    http.Response(401, {"title": "Unauthorized", "status": 401,
                        "detail": f"bad key {KEY} for {ORG}"}, "HTTP 401"),
    http.Response(403, None, f"HTTP 403: Bearer {KEY} /organizations/{ORG}"),
    http.Response(0, None, f"timed out talking to {ORG} with {KEY}"),
    http.Response(200, None, None),                       # malformed JSON
    http.Response(200, {"unexpected": True}, None),       # no principal
])
def test_probe_self_failures_are_closed_and_scrubbed(resp):
    got = devin_adapter.probe_self(FakeClient(resp), KEY, ORG)
    assert got["ok"] is False and got["error"]
    assert KEY not in json.dumps(got) and ORG not in json.dumps(got)


def test_probe_self_survives_a_raising_transport_and_a_missing_key():
    class Boom:
        def request(self, *a, **k):
            raise OSError(f"boom {KEY}")
    got = devin_adapter.probe_self(Boom(), KEY, ORG)
    assert got["ok"] is False and KEY not in json.dumps(got)
    client = FakeClient()
    assert devin_adapter.probe_self(client, "", ORG)["ok"] is False
    assert client.calls == []                             # no key: no call


# --- errors, scrubbing, refusal ----------------------------------------------


def test_problem_json_detail_becomes_the_error_text():
    client = FakeClient(http.Response(
        422, {"type": "about:blank", "title": "Unprocessable Content", "status": 422,
              "detail": "prompt: field required", "instance": f"/v3/organizations/{ORG}/sessions"},
        "HTTP 422: Unprocessable (raw)"))
    with pytest.raises(cloud.AdapterError) as excinfo:
        adapter_with(client).create(make_request())
    assert str(excinfo.value) == "HTTP 422: prompt: field required"
    assert excinfo.value.status == 422
    only_title = FakeClient(http.Response(
        500, {"title": "Internal Server Error", "status": 500}, "HTTP 500"))
    with pytest.raises(cloud.AdapterError, match="Internal Server Error"):
        adapter_with(only_title).status(handle())


def test_error_text_never_contains_key_or_org_id():
    """A provider error echoing the Authorization header or the request path
    surfaces scrubbed - the adapter re-scrubs even what a client failed to."""
    for resp in (
            http.Response(0, None, f"HTTP 401: Bearer {KEY} rejected for {ORG}"),
            http.Response(403, {"detail": f"{KEY} may not read {ORG}"}, "HTTP 403"),
            http.Response(404, None, f"HTTP 404 (/v3/organizations/{ORG}/sessions/x)")):
        with pytest.raises(cloud.AdapterError) as excinfo:
            adapter_with(FakeClient(resp)).create(make_request())
        text = str(excinfo.value)
        assert KEY not in text and ORG not in text and "***" in text


def test_403_and_malformed_json_raise_adapter_error_with_status():
    for resp, status in ((http.Response(403, {"detail": "Unauthorized"}, "HTTP 403"), 403),
                         (http.Response(200, None, None), 200)):
        with pytest.raises(cloud.AdapterError) as excinfo:
            adapter_with(FakeClient(resp)).status(handle())
        assert excinfo.value.status == status


def test_missing_org_id_refuses_without_any_call():
    client = FakeClient(ok(CREATED))
    with pytest.raises(cloud.AdapterError, match="org id"):
        devin_adapter.DevinAdapter(client, KEY, "").create(make_request())
    assert client.calls == []


def test_org_id_and_devin_id_are_path_quoted():
    client = FakeClient(ok({"status": "new"}))
    adapter_with(client, org="org-a/../b").status(handle(session_id="x/../y"))
    url = client.calls[0]["url"]
    assert "org-a%2F..%2Fb" in url and "devin-x%2F..%2Fy" in url


def test_quota_error_detection():
    assert dead.quota_error(cloud.AdapterError("HTTP 402", status=402))
    assert dead.quota_error(cloud.AdapterError("HTTP 429", status=429))
    assert dead.quota_error(cloud.AdapterError("insufficient_quota for the plan"))
    assert not dead.quota_error(cloud.AdapterError("HTTP 500: oops", status=500))


def test_no_v1_url_remains():
    assert devin_adapter.BASE_URL == "https://api.devin.ai/v3"
    src = open(devin_adapter.__file__, encoding="utf-8").read()
    assert "/v1" not in src and "status_enum" not in src


# --- WP5: one key path, key and org id from the same source -------------------


def _settings(tmp_path, secrets=None, toml=""):
    source = tmp_path / "agentflow.toml"
    source.write_text(toml, encoding="utf-8")
    return SimpleNamespace(secrets_file=secrets, source=source,
                           state_dir=tmp_path / "state")


def test_key_and_org_id_come_from_secrets_file_by_default(tmp_path):
    secrets = tmp_path / "secrets.env"
    secrets.write_text(f"DEVIN_API_KEY={KEY}\nDEVIN_ORG_ID={ORG}\nOTHER=x\n",
                       encoding="utf-8")
    st = _settings(tmp_path, secrets)
    assert devin_adapter.load_key(st) == KEY
    assert devin_adapter.load_org_id(st) == ORG
    assert devin_adapter.load_key(_settings(tmp_path, None)) is None
    assert devin_adapter.load_org_id(_settings(tmp_path, None)) is None
    only_key = tmp_path / "only_key.env"
    only_key.write_text(f"DEVIN_API_KEY={KEY}\n", encoding="utf-8")
    st = _settings(tmp_path, only_key)
    assert devin_adapter.load_key(st) == KEY and devin_adapter.load_org_id(st) is None


def test_api_key_file_wins_for_both_values_and_never_falls_back(tmp_path):
    secrets = tmp_path / "secrets.env"
    secrets.write_text("DEVIN_API_KEY=cog_FROMSECRETS\nDEVIN_ORG_ID=org-FROMSECRETS\n",
                       encoding="utf-8")
    named = tmp_path / "devin.key"
    named.write_text(f"DEVIN_API_KEY={KEY}\nDEVIN_ORG_ID={ORG}\n", encoding="utf-8")
    toml = f'[cloud_agents.devin]\napi_key_file = "{named.as_posix()}"\n'
    st = _settings(tmp_path, secrets, toml)
    assert devin_adapter.load_key(st) == KEY
    assert devin_adapter.load_org_id(st) == ORG
    # relative api_key_file resolves under state_dir, like doctor's existence check
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "rel.key").write_text(
        f"DEVIN_API_KEY={KEY}\nDEVIN_ORG_ID={ORG}\n", encoding="utf-8")
    rel = _settings(tmp_path, secrets, '[cloud_agents.devin]\napi_key_file = "rel.key"\n')
    assert devin_adapter.load_org_id(rel) == ORG
    # a set-but-missing api_key_file: None for both, NOT the secrets file's values
    gone = _settings(tmp_path, secrets, '[cloud_agents.devin]\napi_key_file = "gone.key"\n')
    assert devin_adapter.load_key(gone) is None
    assert devin_adapter.load_org_id(gone) is None


def test_handle_and_repr_never_carry_key_or_org_id():
    client = FakeClient(ok(CREATED))
    h = adapter_with(client).create(make_request())
    assert KEY not in repr(h) and ORG not in repr(h)
    assert KEY not in repr(vars(h)) and ORG not in repr(vars(h))
