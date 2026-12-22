"""directive_queue_mcp.relay: the fast-path client - peer config, token, transport."""

import io
import json
import urllib.error
import urllib.request

import pytest

from directive_queue_mcp import relay


def env(tmp_path, collective: str) -> dict:
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[install]\nname = "personal-laptop"\n' + collective, encoding="utf-8")
    return {"AGENTFLOW_CONFIG": str(cfg)}


PEERS = """
[collective]
fastpath_token_file = "{token}"
peers = [
  {{ install = "tower-b", repo = "o/AgentFlow", ref = "status/tower-b", gh_user = "g", fastpath_url = "http://100.64.10.2:8788" }},
  {{ install = "personal-laptop", repo = "o/AgentFlow", ref = "status/personal-laptop", gh_user = "g", fastpath_ip = "100.64.10.1", fastpath_port = 9999 }},
  {{ install = "quiet-box", repo = "o/AgentFlow", ref = "status/quiet-box", gh_user = "g" }},
]
"""


def env_with_peers(tmp_path) -> dict:
    token = tmp_path / "fastpath.token"
    token.write_text("s3cret\n", encoding="utf-8")
    return env(tmp_path, PEERS.format(token=token.as_posix()))


# --- peer resolution ------------------------------------------------------------


def test_peer_spec_matches_the_full_name_and_the_short_alias(tmp_path):
    e = env_with_peers(tmp_path)
    assert relay.peer_spec("tower-b", e)["install"] == "tower-b"
    assert relay.peer_spec("tower", e)["install"] == "tower-b"
    assert relay.peer_spec("laptop", e)["install"] == "personal-laptop"
    assert relay.peer_spec("quiet-box", e)["install"] == "quiet-box"
    assert relay.peer_spec("box", e)["install"] == "quiet-box"
    assert relay.peer_spec("nobody", e) is None
    assert relay.peer_spec("tower", {}) is None                    # no config at all


def test_peer_url_prefers_the_full_url_and_composes_from_ip(tmp_path):
    assert relay.peer_url({"fastpath_url": "http://100.64.10.2:8788/"}) == "http://100.64.10.2:8788"
    assert relay.peer_url({"fastpath_ip": "100.64.10.1"}) == f"http://100.64.10.1:{relay.DEFAULT_PORT}"
    assert relay.peer_url({"fastpath_ip": "100.64.10.1", "fastpath_port": 9000}) == "http://100.64.10.1:9000"
    assert relay.peer_url({"install": "x"}) is None                # git-plane-only peer
    assert relay.peer_url({"fastpath_url": "file:///etc/passwd"}) is None   # exotic scheme refused
    assert relay.peer_url({"fastpath_ip": "x", "fastpath_port": "junk"}) is None


# --- the token file ------------------------------------------------------------


def test_token_from_file_reads_strips_and_reports(tmp_path):
    token = tmp_path / "tok"
    token.write_text("  abc123\n", encoding="utf-8")
    assert relay.token_from_file(token) == ("abc123", "")
    assert relay.token_from_file(tmp_path / "missing")[0] is None
    empty = tmp_path / "empty"
    empty.write_text("\n", encoding="utf-8")
    assert relay.token_from_file(empty) == (None, f"token file {empty} is empty")


def test_token_from_file_refuses_a_world_readable_file(tmp_path):
    # Windows os.stat carries no ACL, so the mode bits come through the injected
    # `stat` seam, which token_from_file trusts on every platform.
    import os
    token = tmp_path / "tok"
    token.write_text("abc", encoding="utf-8")
    real = os.stat(token)

    class Mode644:
        st_mode = (real.st_mode & ~0o777) | 0o644

    tok, why = relay.token_from_file(token, stat=lambda p: Mode644())
    assert tok is None and "world-readable" in why
    assert relay.token_from_file(token, stat=lambda p: type("M", (), {"st_mode": 0o100600})())[0] == "abc"
    os.chmod(token, 0o600)
    assert relay.token_from_file(token) == ("abc", "")


def test_read_token_reports_an_unset_config_key(tmp_path):
    e = env(tmp_path, "[collective]\n")
    assert relay.read_token(e) == (None, "[collective] fastpath_token_file is not set")
    assert relay.read_token({})[0] is None


# --- request / relay ------------------------------------------------------------


class Resp:
    """A urlopen context-manager response."""

    def __init__(self, status: int, body: dict):
        self.status = status
        self._raw = json.dumps(body).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self._raw


def http_error(code: int, body: dict) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("http://x", code, "no", {}, io.BytesIO(json.dumps(body).encode()))


def test_request_sends_the_token_header_and_posts_the_payload():
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url
        # urllib stores added headers under their .capitalize()d name
        seen["token"] = dict(req.header_items()).get("X-fastpath-token")
        seen["body"] = json.loads(req.data.decode("utf-8"))
        seen["timeout"] = timeout
        return Resp(200, {"reply": "ok"})

    status, body = relay.request("http://peer:8788/command", "s3cret", method="POST",
                                 payload={"command": "status"}, urlopen=fake_urlopen)
    assert status == 200 and body == {"reply": "ok"}
    assert seen["token"] == "s3cret"
    assert seen["body"] == {"command": "status"}


def test_request_raises_relay_error_only_on_transport_failure():
    def dead(req, timeout=None):
        raise urllib.error.URLError("connection refused")

    with pytest.raises(relay.RelayError):
        relay.request("http://peer:8788/status", "t", urlopen=dead)
    # an HTTP status is an answer, not a transport failure
    status, body = relay.request("http://p/status", "t",
                                 urlopen=lambda r, timeout=None: (_ for _ in ()).throw(
                                     http_error(401, {"error": "bad token"})))
    assert status == 401 and body == {"error": "bad token"}


def test_relay_uses_the_peer_entrys_token_file_when_set(tmp_path):
    """Per-install tokens: a peers[] entry may name the file holding the token
    *that* install accepts; it is what gets sent when calling it."""
    peer_file = tmp_path / "tower.token"
    peer_file.write_text("peer-secret\n", encoding="utf-8")
    if __import__("os").name != "nt":
        __import__("os").chmod(peer_file, 0o600)
    e = env(tmp_path, PEERS.format(token=(tmp_path / "fastpath.token").as_posix()).replace(
        'fastpath_url = "http://100.64.10.2:8788"',
        f'fastpath_url = "http://100.64.10.2:8788", fastpath_token_file = "{peer_file.as_posix()}"'))
    (tmp_path / "fastpath.token").write_text("s3cret\n", encoding="utf-8")
    seen = {}

    def fake(req, timeout=None):
        seen["token"] = dict(req.header_items()).get("X-fastpath-token")
        return Resp(200, {"reply": "ok"})

    out = relay.relay("tower", "status", channel="c", actor="a", env=e, urlopen=fake)
    assert out["reply"] == "ok"
    assert seen["token"] == "peer-secret"


def test_relay_falls_back_to_the_shared_token_without_a_peer_file(tmp_path):
    seen = {}

    def fake(req, timeout=None):
        seen["token"] = dict(req.header_items()).get("X-fastpath-token")
        return Resp(200, {"reply": "ok"})

    relay.relay("tower", "status", channel="c", actor="a",
                env=env_with_peers(tmp_path), urlopen=fake)
    assert seen["token"] == "s3cret"                     # today's shared-token shape


def test_relay_reports_an_unreadable_peer_token_file(tmp_path):
    e = env(tmp_path, '[collective]\nfastpath_token_file = "nope"\n'
                      'peers = [ { install = "tower-b", '
                      'fastpath_url = "http://100.64.10.2:8788", '
                      'fastpath_token_file = "missing-peer.token" } ]\n')
    out = relay.relay("tower", "x", channel="c", actor="a", env=e)
    assert "not configured" in out["error"] and "unreadable" in out["error"]


def test_peer_token_file_picks_the_peers_file_then_the_shared_one(tmp_path):
    conf = {"fastpath_token_file": "mine"}
    assert relay.peer_token_file({"fastpath_token_file": "theirs"}, conf) == "theirs"
    assert relay.peer_token_file({}, conf) == "mine"
    assert relay.peer_token_file({}, {}) is None


def test_relay_returns_the_peers_reply(tmp_path):
    e = env_with_peers(tmp_path)
    out = relay.relay("tower", "status", channel="slack", actor="robert-slack",
                      env=e, urlopen=lambda r, timeout=None: Resp(200, {"reply": "all quiet"}))
    assert out == {"reply": "all quiet", "who": "tower-b"}


def test_relay_carries_the_callers_channel_and_actor_verbatim(tmp_path):
    seen = {}

    def fake(req, timeout=None):
        seen.update(json.loads(req.data.decode("utf-8")))
        return Resp(200, {"reply": "x"})

    relay.relay("tower", "queue AgentFlow", channel="slack", actor="robert-slack",
                env=env_with_peers(tmp_path), urlopen=fake)
    assert seen == {"command": "queue AgentFlow", "channel": "slack", "actor": "robert-slack",
                    "install": "personal-laptop"}   # the sender's own install, asserted


def test_relay_refusals_never_raise(tmp_path):
    e = env_with_peers(tmp_path)
    assert "no peer install" in relay.relay("nobody", "x", channel="c", actor="a", env=e)["error"]
    out = relay.relay("quiet-box", "x", channel="c", actor="a", env=e)
    assert "no fastpath_url" in out["error"]
    # a peer with an endpoint but no fastpath_token_file: refused before any socket
    no_token = env(tmp_path, '[collective]\npeers = [ { install = "tower-b", '
                             'fastpath_url = "http://100.64.10.2:8788" } ]\n')
    out = relay.relay("tower", "x", channel="c", actor="a", env=no_token)
    assert "not configured" in out["error"]


def test_relay_marks_unreachable_for_the_git_fallback(tmp_path):
    def dead(req, timeout=None):
        raise urllib.error.URLError("timed out")

    out = relay.relay("tower", "status", channel="cli", actor="robert-claude-laptop",
                      env=env_with_peers(tmp_path), urlopen=dead)
    assert out["unreachable"] is True and "tower-b" in out["error"]


def test_relay_surfaces_the_peers_refusal(tmp_path):
    out = relay.relay("tower", "status", channel="cli", actor="robert-claude-laptop",
                      env=env_with_peers(tmp_path),
                      urlopen=lambda r, timeout=None: (_ for _ in ()).throw(
                          http_error(401, {"error": "missing or wrong fastpath token"})))
    assert "401" in out["error"] and "wrong fastpath token" in out["error"]
    assert "unreachable" not in out                              # refused is not down


def test_probe_status_reports_answered_and_refused(tmp_path):
    ok, detail = relay.probe_status("http://peer:8788", "t",
                                    urlopen=lambda r, timeout=None: Resp(200, {"install": "tower-b"}))
    assert ok and "tower-b" in detail
    ok, detail = relay.probe_status("http://peer:8788", "t",
                                    urlopen=lambda r, timeout=None: (_ for _ in ()).throw(
                                        urllib.error.URLError("down")))
    assert not ok and "down" in detail


def test_probe_status_default_timeout_covers_a_slow_status():
    """A healthy peer's /status can take seconds; the probe must not call it down."""
    seen = {}

    def slow_but_fine(req, timeout=None):
        seen["timeout"] = timeout
        return Resp(200, {"install": "personal-laptop"})

    ok, _ = relay.probe_status("http://peer:8788", "t", urlopen=slow_but_fine)
    assert ok
    assert seen["timeout"] == relay.PROBE_TIMEOUT_S >= 10


# --- announce: fire-and-forget events to every fastpath peer ----------------------


def test_announce_posts_each_fastpath_peer_and_skips_self_and_git_only(tmp_path):
    e = env_with_peers(tmp_path)            # install is personal-laptop; quiet-box has no url
    calls = []

    def fake(req, timeout=None):
        calls.append((req, timeout))
        return Resp(202, {"recorded": "status_changed"})

    out = relay.announce("status_changed",
                         {"repo": "AgentFlow", "directive": "X.md",
                          "from": "Queued", "to": "Approved", "actor": "robert"},
                         env=e, urlopen=fake)
    assert out == {"tower-b": "ok"}                    # self + quiet-box skipped
    [(req, timeout)] = calls
    assert req.full_url == "http://100.64.10.2:8788/announce"
    assert timeout == relay.ANNOUNCE_TIMEOUT_S <= 5      # short: it rides a queue write
    body = json.loads(req.data.decode("utf-8"))
    assert body == {"kind": "status_changed", "install": "personal-laptop",
                    "repo": "AgentFlow", "directive": "X.md",
                    "from": "Queued", "to": "Approved", "actor": "robert"}
    assert dict(req.header_items()).get("X-fastpath-token") == "s3cret"


def test_announce_swallows_every_peer_failure_and_logs_once(tmp_path):
    e = env_with_peers(tmp_path)
    logged = []

    def dead(req, timeout=None):
        raise urllib.error.URLError("timed out")

    out = relay.announce("main_advanced", {"repo": "AgentFlow", "remote": "origin",
                                           "sha": "abc"},
                         env=e, urlopen=dead, log=logged.append)
    assert out["tower-b"].startswith("unreachable:")
    assert len(logged) == 1 and "tower-b" in logged[0]

    refused = lambda r, timeout=None: (_ for _ in ()).throw(
        http_error(400, {"error": "unknown announce kind"}))
    out = relay.announce("branch_published", {}, env=e, urlopen=refused,
                         log=logged.append)
    assert "HTTP 400" in out["tower-b"] and len(logged) == 2

    def broken(req, timeout=None):
        raise RuntimeError("not a transport error")

    out = relay.announce("status_changed", {}, env=e, urlopen=broken,
                         log=logged.append)
    assert out["tower-b"].startswith("error:") and len(logged) == 3


def test_announce_without_peers_or_endpoints_is_a_quiet_noop(tmp_path):
    assert relay.announce("status_changed", {},
                          env=env(tmp_path, "[collective]\n")) == {}
    assert relay.announce("status_changed", {}, env={}) == {}


def test_announce_without_a_token_reports_and_sends_nothing(tmp_path):
    e = env(tmp_path, PEERS.format(token=(tmp_path / "missing.token").as_posix()))
    logged = []
    out = relay.announce("status_changed", {}, env=e,
                         urlopen=lambda r, timeout=None: pytest.fail("no token, no call"),
                         log=logged.append)
    assert out["tower-b"].startswith("not configured:") and len(logged) == 1


# --- peer_views: the approve-time /head read --------------------------------------


def test_peer_views_returns_each_reachable_peers_head(tmp_path):
    e = env_with_peers(tmp_path)
    doc = {"install": "tower-b", "runs": {"agentflow": []}, "recent_events": []}

    def fake(req, timeout=None):
        assert req.full_url == "http://100.64.10.2:8788/head"
        assert dict(req.header_items()).get("X-fastpath-token") == "s3cret"
        return Resp(200, doc)

    views, down = relay.peer_views(env=e, urlopen=fake)
    assert views == {"tower-b": doc} and down == []


def test_peer_views_marks_unreachable_and_refused_peers_down(tmp_path):
    e = env_with_peers(tmp_path)
    views, down = relay.peer_views(env=e, urlopen=lambda r, timeout=None: (
        _ for _ in ()).throw(urllib.error.URLError("no route")))
    assert views == {} and down == ["tower-b"]
    views, down = relay.peer_views(env=e, urlopen=lambda r, timeout=None: (
        _ for _ in ()).throw(http_error(401, {"error": "bad token"})))
    assert views == {} and down == ["tower-b"]


def test_peer_views_without_config_asks_nobody(tmp_path):
    views, down = relay.peer_views(env={})
    assert views == {} and down == []


# --- the 'self' peer: this install's own endpoint --------------------------------------


def test_self_url_prefers_an_explicit_peers_entry_for_this_install(tmp_path):
    """env_with_peers' own-install entry carries fastpath_ip+port: it wins over
    the live tailnet probe, so a non-default port or loopback bind is honored."""
    e = env_with_peers(tmp_path)
    assert relay.self_url(e, tailnet_ip=lambda: pytest.fail("entry wins; no probe")) \
        == "http://100.64.10.1:9999"


def test_self_url_falls_back_to_the_tailnet_ip_and_configured_port(tmp_path):
    e = env(tmp_path, "[collective]\nfastpath_port = 9000\n")
    assert relay.self_url(e, tailnet_ip=lambda: "100.64.1.2") == "http://100.64.1.2:9000"
    e = env(tmp_path, "[collective]\n")
    assert relay.self_url(e, tailnet_ip=lambda: "100.64.1.2") \
        == f"http://100.64.1.2:{relay.DEFAULT_PORT}"
    assert relay.self_url(e, tailnet_ip=lambda: None) is None


def test_relay_to_self_uses_the_own_endpoint_and_token(tmp_path):
    seen = {}

    def fake(req, timeout=None):
        seen["url"] = req.full_url
        seen["token"] = dict(req.header_items()).get("X-fastpath-token")
        return Resp(200, {"reply": "me"})

    out = relay.relay("self", "status", channel="cli", actor="devin",
                      env=env_with_peers(tmp_path), urlopen=fake)
    assert out == {"reply": "me", "who": "personal-laptop"}
    assert seen["url"] == "http://100.64.10.1:9999/command"
    assert seen["token"] == "s3cret"


def test_probe_status_accepts_self(tmp_path):
    e = env_with_peers(tmp_path)
    ok, detail = relay.probe_status("self", env=e, urlopen=lambda r, timeout=None:
                                    Resp(200, {"install": "personal-laptop"}))
    assert ok and "personal-laptop" in detail
    ok, detail = relay.probe_status("self", env={}, tailnet_ip=lambda: None)
    assert not ok and "self" in detail


def test_announce_include_self_posts_to_the_own_endpoint_too(tmp_path):
    urls = []

    def fake(req, timeout=None):
        urls.append(req.full_url)
        return Resp(202, {"recorded": "claim_taken"})

    out = relay.announce("claim_taken", {"directive": "X.md", "actor": "devin"},
                         env=env_with_peers(tmp_path), urlopen=fake, include_self=True)
    assert urls == ["http://100.64.10.2:8788/announce",
                    "http://100.64.10.1:9999/announce"]
    assert out == {"tower-b": "ok", "personal-laptop": "ok"}


# --- claim(): the advisory same-install lease client -----------------------------------


def test_claim_posts_key_and_actor_to_selfs_claim_endpoint(tmp_path):
    seen = {}

    def fake(req, timeout=None):
        seen["url"] = req.full_url
        seen["body"] = json.loads(req.data.decode("utf-8"))
        seen["token"] = dict(req.header_items()).get("X-fastpath-token")
        return Resp(201, {"holder": "devin", "key": "X.md", "ttl_s": 300,
                          "expires_at": 1300.0})

    out = relay.claim("X.md", "devin", env=env_with_peers(tmp_path), urlopen=fake)
    assert out == {"status": 201, "body": {"holder": "devin", "key": "X.md",
                                           "ttl_s": 300, "expires_at": 1300.0}}
    assert seen["url"] == "http://100.64.10.1:9999/claim"
    assert seen["body"] == {"kind": "directive", "key": "X.md", "actor": "devin"}
    assert seen["token"] == "s3cret"


def test_claim_passes_a_409_through_with_holder_and_age(tmp_path):
    refused = lambda r, timeout=None: (_ for _ in ()).throw(
        http_error(409, {"holder": "robert-claude-laptop", "age_s": 42}))
    out = relay.claim("X.md", "devin", env=env_with_peers(tmp_path), urlopen=refused)
    assert out["status"] == 409
    assert out["body"] == {"holder": "robert-claude-laptop", "age_s": 42}


def test_claim_marks_unreachable_and_unconfigured_fail_open(tmp_path):
    def dead(req, timeout=None):
        raise urllib.error.URLError("timed out")

    out = relay.claim("X.md", "devin", env=env_with_peers(tmp_path), urlopen=dead)
    assert out["unreachable"] is True and "timed out" in out["error"]
    # no token configured: unconfigured, and the tailnet probe is never run
    out = relay.claim("X.md", "devin", env={},
                      tailnet_ip=lambda: pytest.fail("no token, no probe"))
    assert out["unconfigured"] is True and "fastpath_token_file" in out["error"]
    # token configured but no tailnet IP resolves
    e = env(tmp_path, '[collective]\nfastpath_token_file = "{t}"\n'
            .format(t=(tmp_path / "tok").as_posix()))
    (tmp_path / "tok").write_text("s3cret\n", encoding="utf-8")
    out = relay.claim("X.md", "devin", env=e, tailnet_ip=lambda: None,
                      urlopen=lambda r, timeout=None: pytest.fail("no url, no call"))
    assert out["unconfigured"] is True and "no fastpath endpoint" in out["error"]


# --- the [mailbox] proxy road to a peer's tailnet address ---------------------------
#
# Doctor_Tailnet_Probes_Proxy: request/probe_status take an optional `proxy` that
# builds mailbox_client's hub opener for non-loopback targets, so a
# userspace-tailscale install's doctor can reach a peer's tailnet URL. Tests
# inject a capturing http handler into the real hub_opener - no socket opens.

PROXY = "http://localhost:1056"


class _ProxyCapture(urllib.request.HTTPHandler):
    """Records each request the way the http handler would send it (the proxy
    rewrite applied - the socket goes to the proxy, the request line carries
    the peer URL absolute-form) and answers 200 JSON. `fail` raises URLError."""

    def __init__(self, body=None, fail=None):
        super().__init__()
        self.seen, self.body, self.fail = [], body or {}, fail

    def http_open(self, req):
        import urllib.response
        from email.message import Message
        self.seen.append(req)
        if self.fail:
            raise urllib.error.URLError(self.fail)
        resp = urllib.response.addinfourl(io.BytesIO(json.dumps(self.body).encode()),
                                          Message(), req.full_url, code=200)
        resp.msg = "OK"
        return resp


def _capture_opener(monkeypatch, cap):
    """The real hub_opener (real _HubProxyHandler) with `cap` as its http handler,
    plus a direct-urlopen tripwire: a proxied call must never go around it."""
    from directive_queue_mcp import mailbox_client
    real = mailbox_client.hub_opener
    monkeypatch.setattr(mailbox_client, "hub_opener",
                        lambda proxy, *h: real(proxy, cap, *h))
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda *a, **k: pytest.fail("direct urlopen used with a proxy set"))
    return cap


def test_request_rides_the_proxy_for_a_tailnet_peer(monkeypatch):
    """request(proxy=p) opens through mailbox_client's hub opener: the socket
    goes to the proxy and the request line carries the peer URL absolute-form."""
    cap = _capture_opener(monkeypatch, _ProxyCapture({"ok": True}))
    status, body = relay.request("http://100.64.10.2:8788/status", "tok", proxy=PROXY)
    assert (status, body) == (200, {"ok": True})
    (req,) = cap.seen
    assert req.host == "localhost:1056"
    assert req.selector == "http://100.64.10.2:8788/status"
    assert dict(req.header_items()).get("X-fastpath-token") == "tok"


def test_request_stays_direct_for_a_loopback_target_even_with_a_proxy(monkeypatch):
    """The proxy exists for tailnet reachability - a loopback peer URL keeps the
    bare urlopen even when proxy is set."""
    from directive_queue_mcp import mailbox_client
    monkeypatch.setattr(mailbox_client, "hub_opener",
                        lambda *a: pytest.fail("proxy opener built for loopback"))
    seen = []
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda req, timeout=None: seen.append(req.full_url)
                        or Resp(200, {"ok": True}))
    status, _body = relay.request("http://127.0.0.1:8788/status", "t", proxy=PROXY)
    assert status == 200 and seen == ["http://127.0.0.1:8788/status"]


def test_request_uses_the_injected_urlopen_even_when_a_proxy_is_set():
    """An injected urlopen seam wins over the proxy - tests keep their road."""
    seen = []
    status, _body = relay.request("http://100.64.10.2:8788/status", "t",
                                  urlopen=lambda r, timeout=None:
                                  seen.append(r.full_url) or Resp(200, {}),
                                  proxy=PROXY)
    assert status == 200 and seen == ["http://100.64.10.2:8788/status"]


def test_probe_status_says_via_proxy_when_the_probe_rides_it(monkeypatch):
    cap = _capture_opener(monkeypatch, _ProxyCapture({"install": "tower-b"}))
    ok, detail = relay.probe_status("http://100.64.10.2:8788", "t", proxy=PROXY)
    assert ok and detail == f"answering via proxy {PROXY} (install tower-b)"
    assert cap.seen[0].host == "localhost:1056"


def test_probe_status_names_the_proxy_on_failure(monkeypatch):
    _capture_opener(monkeypatch, _ProxyCapture(fail="timed out"))
    ok, detail = relay.probe_status("http://100.64.10.2:8788", "t", proxy=PROXY)
    assert not ok and f"unreachable via proxy {PROXY}" in detail and "timed out" in detail


def test_probe_status_loopback_target_ignores_the_proxy(monkeypatch):
    from directive_queue_mcp import mailbox_client
    monkeypatch.setattr(mailbox_client, "hub_opener",
                        lambda *a: pytest.fail("proxy opener built for loopback"))
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda r, timeout=None: Resp(200, {"install": "me"}))
    ok, detail = relay.probe_status("http://127.0.0.1:8788", "t", proxy=PROXY)
    assert ok and detail == "answering (install me)" and "via proxy" not in detail


def test_probe_status_unset_proxy_is_byte_identical(monkeypatch):
    """proxy unset: the direct urlopen path is exactly what it was."""
    from directive_queue_mcp import mailbox_client
    monkeypatch.setattr(mailbox_client, "hub_opener",
                        lambda *a: pytest.fail("proxy opener built"))
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda r, timeout=None: Resp(200, {"install": "me"}))
    ok, detail = relay.probe_status("http://100.64.10.2:8788", "t")
    assert ok and detail == "answering (install me)"
