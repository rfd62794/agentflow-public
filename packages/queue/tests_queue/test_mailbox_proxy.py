"""[mailbox] proxy (Mailbox_Hub_Proxy): hub requests - and only hub requests - go through an
HTTP proxy, NO_PROXY notwithstanding; unset keeps the direct urlopen path. No network: a
capturing handler stands in for the socket, behind the real proxy handler."""

import io
import json
import urllib.error
import urllib.request
import urllib.response
from email.message import Message

import pytest

from directive_queue_mcp import mailbox_client as mc

HUB = "http://100.64.10.1:8789"
PROXY = "http://localhost:1056"


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    """A connection failure now writes ~/.agentflow/hub-health.json (the dead-hub
    memory) - keep it in tmp_path so a marked hub never leaks into a real install
    or a later test."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))


class Capture(urllib.request.HTTPHandler, urllib.request.HTTPSHandler):
    """Records each request as the http(s) handler would send it; answers 200 JSON."""

    def __init__(self, body=None, fail=None):
        super().__init__()
        self.seen, self.body, self.fail = [], body or {"messages": []}, fail

    def _answer(self, req):
        self.seen.append(req)
        if self.fail:
            raise urllib.error.URLError(self.fail)
        resp = urllib.response.addinfourl(io.BytesIO(json.dumps(self.body).encode()),
                                          Message(), req.full_url, code=200)
        resp.msg = "OK"           # HTTPErrorProcessor reads it
        return resp

    http_open = https_open = _answer


@pytest.fixture
def capture(monkeypatch):
    """The real hub_opener (real _HubProxyHandler) with Capture as its http(s) handler."""
    cap, real = Capture(), mc.hub_opener
    monkeypatch.setattr(mc, "hub_opener", lambda proxy, *h: real(proxy, cap, *h))
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda *a, **k: pytest.fail("direct urlopen used with a proxy set"))
    return cap


def test_a_proxied_read_carries_the_token_and_targets_the_hub(capture, monkeypatch):
    monkeypatch.setenv(mc.PROXY_ENV, PROXY)
    assert mc.read(HUB, "tok-value", "claude-cloud-overseer", 7) == []
    (req,) = capture.seen
    assert req.host == "localhost:1056"                       # the socket goes to the proxy
    assert req.selector.startswith(HUB + "/inbox?")           # absolute-form: the hub URL
    assert "to=claude-cloud-overseer" in req.selector and "since=7" in req.selector
    assert req.get_header(mc.TOKEN_HEADER.capitalize()) == "tok-value"


def test_a_proxied_send_posts_to_the_hub_through_the_proxy(capture, monkeypatch):
    capture.body = {"id": 41}
    monkeypatch.setenv(mc.PROXY_ENV, PROXY)
    assert mc.send(HUB, "tok-value", "a", "b", "hi") == 41
    (req,) = capture.seen
    assert (req.host, req.get_method(), req.selector) == ("localhost:1056", "POST", HUB + "/send")
    assert req.get_header(mc.TOKEN_HEADER.capitalize()) == "tok-value"


def test_an_https_hub_tunnels_through_the_proxy(capture, monkeypatch):
    monkeypatch.setenv(mc.PROXY_ENV, PROXY)
    mc.read("https://hub.example:8789", "tok", "x")
    (req,) = capture.seen
    assert req.host == "localhost:1056" and req._tunnel_host == "hub.example:8789"


def test_no_proxy_does_not_bypass_the_configured_proxy_for_hub_urls(capture, monkeypatch):
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "localhost,100.64.10.1")
    monkeypatch.setenv("http_proxy", "http://env-proxy.invalid:9")
    # stock urllib would go direct for this host - the test means something
    assert urllib.request.proxy_bypass("100.64.10.1")
    monkeypatch.setenv(mc.PROXY_ENV, PROXY)
    mc.read(HUB, "tok", "x")
    (req,) = capture.seen
    assert req.host == "localhost:1056"                       # not direct, not the env proxy


def test_config_proxy_is_used_and_env_wins(capture, monkeypatch, tmp_path):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[mailbox]\nproxy = "http://cfg-proxy:3128"\n', encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    mc.read(HUB, "tok", "x")
    assert capture.seen[-1].host == "cfg-proxy:3128"
    monkeypatch.setenv(mc.PROXY_ENV, PROXY)
    mc.read(HUB, "tok", "x")
    assert capture.seen[-1].host == "localhost:1056"


def test_unset_keeps_the_direct_urlopen_path(monkeypatch):
    seen = []

    def urlopen(req, timeout):
        seen.append((req.full_url, req.host, timeout))
        return urllib.response.addinfourl(io.BytesIO(b'{"messages": []}'), Message(),
                                          req.full_url, code=200)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(mc, "hub_opener", lambda *a: pytest.fail("proxy opener built"))
    assert mc.proxy_url() == ""
    mc.read(HUB, "tok", "x")
    assert seen == [(HUB + "/inbox?to=x&since=0&key=", "100.64.10.1:8789", 3.0)]


def test_an_unreachable_hub_names_the_proxy_path(monkeypatch):
    cap, real = Capture(fail="timed out"), mc.hub_opener
    monkeypatch.setattr(mc, "hub_opener", lambda proxy, *h: real(proxy, cap, *h))
    monkeypatch.setenv(mc.PROXY_ENV, PROXY)
    with pytest.raises(mc.MailboxError, match=f"hub unreachable at {HUB} via proxy {PROXY}"):
        mc.read(HUB, "tok", "x")


@pytest.mark.parametrize("bad", ["socks5://localhost:1055", "http://u:p@localhost:1056",
                                 "localhost:1056"])
def test_only_a_plain_http_proxy_is_accepted(bad, monkeypatch):
    monkeypatch.setenv(mc.PROXY_ENV, bad)
    with pytest.raises(mc.MailboxError, match="must be http://host:port"):
        mc.read(HUB, "tok", "x")


def test_hub_health_goes_through_the_proxy_without_a_token(capture):
    capture.body = {"ok": True, "code_commit": "abc"}
    ok, detail, data = mc.hub_health(HUB, proxy=PROXY)
    assert (ok, detail, data) == (True, f"answers via proxy {PROXY}", capture.body)
    (req,) = capture.seen
    assert req.host == "localhost:1056" and req.selector == HUB + "/health"
    assert req.get_header(mc.TOKEN_HEADER.capitalize()) is None


def test_run_env_carries_the_proxy_to_spawned_runs(tmp_path):
    tok = tmp_path / "mailbox.token"
    base = {"AGENTFLOW_MAILBOX_HUB": HUB, "AGENTFLOW_MAILBOX_TOKEN_FILE": str(tok)}
    assert mc.PROXY_ENV not in mc.run_env("devin-x", base)
    assert mc.run_env("devin-x", {**base, mc.PROXY_ENV: PROXY})[mc.PROXY_ENV] == PROXY
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f'[mailbox]\nproxy = "{PROXY}"\n', encoding="utf-8")
    assert mc.run_env("devin-x", {**base, "AGENTFLOW_CONFIG": str(cfg)})[mc.PROXY_ENV] == PROXY
