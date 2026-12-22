"""mailbox_http: the branches test_mailbox.py's round trips do not reach.

The module was split out of mailbox.py under the 600-line ratchet, so its happy
paths - send/read/presence/agents over HTTP, serve's retry and refuse rules,
/health's payload - are covered there through the `mailbox.*` lazy re-export.
What is left lives here: health()'s failure halves, serve_url's config read,
the _repo_head/_mcp_listener fallbacks, and the handler's 400/404/413 edges.
"""

import json
import re
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agentflow_loop import mailbox, mailbox_http, mailbox_overflow


@pytest.fixture
def store(tmp_path):
    return mailbox.Store(tmp_path / "state" / "mailbox.jsonl")


@pytest.fixture
def hub(store):
    server = mailbox_http.serve(store, "s3cret", "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


# ---- health(): the client half of /health ----------------------------------------------------

def test_health_returns_the_live_hubs_payload(hub):
    data = mailbox_http.health(hub)
    assert data["ok"] is True and "started_at" in data


def test_health_is_empty_when_nothing_answers():
    assert mailbox_http.health("http://127.0.0.1:9", timeout=0.5) == {}


def test_health_carries_the_traffic_stats(store, hub):
    """The three mailbox_stats counters ride /health (Mailbox_Lag_And_Health):
    mint rate, the admitted-old count, and the per-actor backlog."""
    store.send("x", "devin", "hello")
    data = mailbox_http.health(hub)
    assert data["ids_per_min"] > 0
    assert data["admitted_old"] == 0
    assert data["backlog_by_actor"] == {"devin": 1}


def test_health_reports_idle_s_growing_and_resetting_after_a_request(store, monkeypatch):
    """idle_s counts whole seconds since the last authenticated request; before
    the first one it counts from started_at. /health itself needs no token, so
    polling it never resets the clock."""
    t0 = datetime(2026, 10, 10, 12, 0, tzinfo=timezone.utc)
    clock = {"at": t0}
    monkeypatch.setattr(mailbox_http, "_now",
                        lambda: clock["at"].isoformat(timespec="seconds"))
    server = mailbox_http.serve(store, "s3cret", "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        hub = f"http://127.0.0.1:{server.server_address[1]}"
        assert mailbox_http.health(hub)["idle_s"] == 0
        clock["at"] = t0 + timedelta(seconds=90)
        assert mailbox_http.health(hub)["idle_s"] == 90
        req = urllib.request.Request(hub + "/members",
                                     headers={mailbox_http.TOKEN_HEADER: "s3cret"})
        urllib.request.urlopen(req, timeout=5).read()
        assert mailbox_http.health(hub)["idle_s"] == 0       # the authed GET reset it
        clock["at"] = t0 + timedelta(seconds=90 + 120)
        assert mailbox_http.health(hub)["idle_s"] == 120
    finally:
        server.shutdown()
        server.server_close()


class _Resp:
    """urlopen's context-manager return, canned."""
    def __init__(self, data):
        self._data = data
    def __enter__(self):
        return self
    def __exit__(self, *exc):
        return False
    def read(self):
        return self._data


def test_health_is_empty_on_a_body_that_is_not_a_json_object(monkeypatch):
    """A hub that answers with a list or with garbage reads as 'not up', same as
    one that never answered - the caller only ever wants the dict."""
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: _Resp(b"[1, 2]"))
    assert mailbox_http.health("http://hub") == {}
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: _Resp(b"not json"))
    assert mailbox_http.health("http://hub") == {}


# ---- serve_url(): the install's own hub address from [mailbox] serve_bind ---------------------

def test_serve_url_reads_serve_bind_else_loopback(tmp_path):
    default = f"http://127.0.0.1:{mailbox.DEFAULT_PORT}"
    assert mailbox_http.serve_url(tmp_path / "absent.toml") == default
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[mailbox]\nserve_bind = "100.64.0.7"\n', encoding="utf-8")
    assert mailbox_http.serve_url(cfg) == f"http://100.64.0.7:{mailbox.DEFAULT_PORT}"
    cfg.write_text("[mailbox]\n", encoding="utf-8")
    assert mailbox_http.serve_url(cfg) == default


# ---- the /health helpers' failure halves ------------------------------------------------------

def test_repo_head_is_the_checkouts_commit_or_none(monkeypatch):
    head = mailbox_http._repo_head()
    assert head is None or re.fullmatch(r"[0-9a-f]{40}", head)
    monkeypatch.setattr(mailbox_http.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(returncode=128, stdout="dead"))
    assert mailbox_http._repo_head() is None                 # a non-zero git is not a sha
    def boom(*a, **k):
        raise OSError("no git on PATH")
    monkeypatch.setattr(mailbox_http.subprocess, "run", boom)
    assert mailbox_http._repo_head() is None                 # and neither is no git at all


def test_mcp_listener_mirrors_the_thread_status(monkeypatch):
    from agentflow_loop import mailbox_mcp
    monkeypatch.setattr(mailbox_mcp, "listener_status",
                        lambda: {"state": "up", "last": "listening"})
    assert mailbox_http._mcp_listener() == {"state": "up", "last": "listening"}


def test_mcp_listener_falls_back_to_down_when_the_thread_never_started(monkeypatch):
    """mailbox_mcp.listener_status exists only where the queue-MCP thread runs;
    a bare `mailbox serve` process must still answer /health."""
    from agentflow_loop import mailbox_mcp
    def boom():
        raise RuntimeError("no listener in this process")
    monkeypatch.setattr(mailbox_mcp, "listener_status", boom)
    assert mailbox_http._mcp_listener() == {"state": "down", "last": ""}


# ---- handler edges the round-trip tests do not hit --------------------------------------------

def test_an_authed_get_to_an_unknown_path_is_a_404(hub):
    req = urllib.request.Request(hub + "/nope",
                                 headers={mailbox_http.TOKEN_HEADER: "s3cret"})
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(req, timeout=5)
    assert err.value.code == 404


@pytest.mark.parametrize("query,why", [
    ("to=x&since=abc", "since must be a message id"),
    ("to=BAD%20NAME", "to must be an agent name"),
    ("to=x&install=BAD", "install must be an install name"),
    ("to=x&agent=notaulid", "agent must be a 26-character agent id"),
])
def test_inbox_rejects_a_bad_query_with_the_reason(hub, query, why):
    req = urllib.request.Request(hub + "/inbox?" + query,
                                 headers={mailbox_http.TOKEN_HEADER: "s3cret"})
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(req, timeout=5)
    assert err.value.code == 400
    assert why in json.loads(err.value.read())["error"]


def test_the_send_reply_carries_the_backlog_warning_at_unread_soft(store):
    """Mailbox_Manager: the manager's backpressure rides the 201 reply - once
    the recipient's hub-side unread approximation reaches unread_soft the reply
    gains "backlog"; below it the reply shape is unchanged."""
    from agentflow_loop import mailbox_manager
    ret = mailbox_manager.Retention(unread_soft=3, unread_hard=100)
    server = mailbox_http.serve(store, "s3cret", "127.0.0.1", 0, retention=ret)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}"

        def post():
            req = urllib.request.Request(
                url + "/send",
                data=json.dumps({"from": "claude-cloud",
                                 "to": "devin-tower-overseer",
                                 "text": "hi"}).encode(),
                method="POST",
                headers={mailbox_http.TOKEN_HEADER: "s3cret"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                return json.loads(resp.read())

        assert "backlog" not in post()                       # unread 1 < soft
        assert "backlog" not in post()                       # unread 2 < soft
        out = post()
        assert out["backlog"]["to"] == "devin-tower-overseer"
        assert out["backlog"]["unread"] == 3
        assert "unread" in out["backlog"]["warning"]
    finally:
        server.shutdown()
        server.server_close()


def test_http_history_route_requires_token_and_name(store, hub):
    """GET /history/<name> (Mailbox_History_Digest): token-checked like /inbox,
    the stored digest as {"history": ...}, 400 on a name outside _NAME_RE and
    404 when the manager never wrote one."""
    from agentflow_loop import mailbox_history

    def get(path):
        req = urllib.request.Request(hub + path,
                                     headers={mailbox_http.TOKEN_HEADER: "s3cret"})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read())

    bare = urllib.request.Request(hub + "/history/devin")              # no token
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(bare, timeout=5)
    assert err.value.code == 401
    assert get("/history/../etc")[0] == 400                            # no traversal
    assert get("/history/BAD%20NAME")[0] == 400
    assert get("/history/ghost-name")[0] == 404                        # nothing written
    digest = mailbox_history.update(
        store.path.parent, "devin",
        [{"id": 1, "mid": "01HST0000001-x", "from": "alice", "to": "devin",
          "kind": "request", "at": "2026-10-14T10:00:00+00:00", "text": "act"}],
        datetime(2026, 10, 14, 12, tzinfo=timezone.utc))
    code, body = get("/history/devin")
    assert code == 200 and body["history"]["recipient"] == "devin"
    assert body["history"] == digest                                   # the file itself


def test_an_authed_post_to_an_unknown_path_is_a_404(hub):
    req = urllib.request.Request(hub + "/bogus", data=b"{}", method="POST",
                                 headers={mailbox_http.TOKEN_HEADER: "s3cret"})
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(req, timeout=5)
    assert err.value.code == 404


def test_a_send_body_that_is_not_a_json_object_is_a_400(hub):
    req = urllib.request.Request(hub + "/send", data=b"[1, 2]", method="POST",
                                 headers={mailbox_http.TOKEN_HEADER: "s3cret"})
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(req, timeout=5)
    assert err.value.code == 400
    assert "JSON object" in json.loads(err.value.read())["error"]


def test_an_oversized_body_is_refused_and_the_hub_keeps_serving(hub, store):
    """_body refuses before reading once Content-Length clears the cap. The hub does
    not drain the unread body, so on Windows the socket can reset on the client
    instead of delivering the 413 - either way nothing was stored and the hub
    keeps serving."""
    body = b"x" * (mailbox_overflow.MAX_BODY * 2 + 513)
    req = urllib.request.Request(hub + "/send", data=body, method="POST",
                                 headers={mailbox_http.TOKEN_HEADER: "s3cret"})
    try:
        urllib.request.urlopen(req, timeout=5)
        pytest.fail("an over-limit body must not get a 2xx")
    except urllib.error.HTTPError as err:
        assert err.code == 413
    except OSError:
        pass                                             # reset on the unread bytes
    assert store.inbox("all") == []
    with urllib.request.urlopen(hub + "/health", timeout=5) as resp:
        assert json.loads(resp.read())["ok"] is True


def test_a_lock_timeout_on_send_is_a_clean_503_and_stores_nothing(hub, store, monkeypatch):
    """The store lock stays held past its wait: the sender gets 503 + Retry-After
    and a short JSON error (no paths), nothing is stored, so a retry cannot dup."""
    import contextlib

    from agentflow_loop import mailbox_lock

    @contextlib.contextmanager
    def held(path):
        raise mailbox_lock.LockTimeout(f"locked: {path}")
        yield

    monkeypatch.setattr(mailbox, "store_lock", held)
    body = json.dumps({"from": "alice", "to": "devin", "text": "hi"}).encode()
    req = urllib.request.Request(hub + "/send", data=body, method="POST",
                                 headers={mailbox_http.TOKEN_HEADER: "s3cret"})
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(req, timeout=5)
    assert err.value.code == 503 and err.value.headers["Retry-After"]
    payload = err.value.read().decode()
    assert json.loads(payload) == {"error": "store busy, retry"}
    assert str(store.path) not in payload
    assert store.messages() == []
