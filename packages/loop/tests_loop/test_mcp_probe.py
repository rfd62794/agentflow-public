"""`agentflow mcp-probe` — the client-side proof that a queue MCP server answers
what a client would actually see (MCP_Compat_2).

The loopback recipe is test_entity_tokens.py::test_streamable_http_end_to_end's:
a pre-bound socket, `server.mcp.run(transport="http")` on a daemon thread, and
_wait_for_port — here with one listener for the whole module. Every entity token
is enrolled once against a throwaway state dir, and the only socket any test
touches is this listener's. `hello`'s hub call is replaced with a canned row
(monkeypatching mailbox_client.hello inside this process, which the server
thread shares), so no real mailbox hub is ever contacted.
"""

import os
import socket
import threading
import time
from types import SimpleNamespace

import pytest

from directive_queue_mcp import config, entity_tokens, mailbox_client, server

from agentflow_loop import mcp_probe


def _wait_for_port(port: int, deadline: float = 15.0) -> None:
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError(f"the queue MCP listener never came up on 127.0.0.1:{port}")


@pytest.fixture(scope="module")
def queue_http(tmp_path_factory):
    """One loopback Streamable HTTP listener serving the real server.mcp, with
    worker/observer/approver tokens enrolled against a throwaway install.

    AGENTFLOW_CONFIG is set only while enrolling — actor derivation reads the
    install name — and again per test by _queue_env: the verifier resolves
    config._state_dir() live on every request."""
    root = tmp_path_factory.mktemp("mcp-probe")
    state = root / "state"
    mail_token = root / "mailbox.token"
    mail_token.write_text("mailbox-token\n", encoding="utf-8")
    # Owner-only, like a real install's token: where the platform reports real
    # permission bits, a group/world-readable token is refused (relay.token_from_file).
    # On Windows chmod only toggles the read-only flag, and 0o600 leaves it writable.
    mail_token.chmod(0o600)
    cfg = root / "agentflow.toml"
    cfg.write_text(
        '[install]\nname = "personal-laptop"\n'
        f'state_dir = "{state.as_posix()}"\n\n'
        f'[mailbox]\nhub_url = "http://127.0.0.1:1"\n'
        f'token_file = "{mail_token.as_posix()}"\n',
        encoding="utf-8")
    saved = os.environ.get("AGENTFLOW_CONFIG")
    os.environ["AGENTFLOW_CONFIG"] = str(cfg)
    try:
        worker = entity_tokens.enroll(state, "devin-ide", "worker")
        observer = entity_tokens.enroll(state, "devin-obs", "observer")
        approver = entity_tokens.enroll(state, "robert-claude", "approver",
                                        install="tower-b")
    finally:
        if saved is None:
            os.environ.pop("AGENTFLOW_CONFIG", None)
        else:
            os.environ["AGENTFLOW_CONFIG"] = saved
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    port = sock.getsockname()[1]
    threading.Thread(
        target=lambda: server.mcp.run(transport="http", host="127.0.0.1",
                                      port=port, sockets=[sock],
                                      show_banner=False, log_level="error"),
        daemon=True, name="test-mcp-probe").start()
    _wait_for_port(port)
    yield SimpleNamespace(url=f"http://127.0.0.1:{port}/mcp", config=cfg,
                          worker=worker, observer=observer, approver=approver)


@pytest.fixture(autouse=True)
def _queue_env(queue_http, monkeypatch):
    """conftest's _no_dispatch_environment deletes AGENTFLOW_CONFIG for
    hermeticity, but the listener thread's token verifier reads it per request —
    re-point it at this install for each test."""
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(queue_http.config))


def _stub_hello(monkeypatch):
    """server.hello()'s last hop is mailbox_client.hello, which POSTs the
    presence row to the configured hub. The module config names an unroutable
    hub on purpose, so the hub call is canned — the server-side path (claims,
    settings, row shape) still runs for real."""
    monkeypatch.setattr(
        mailbox_client, "hello",
        lambda hubs, tok, rec: {**rec, "lease_expires_at": "2026-10-01T00:00:00Z"})


# (a) a worker token's probe reports what the client sees ---------------------

def test_worker_token_probe_reports_the_whole_server(queue_http, monkeypatch):
    _stub_hello(monkeypatch)
    report = mcp_probe.probe(queue_http.url, token=queue_http.worker,
                             expect="queue")

    expected = mcp_probe.expected_tools("queue")
    assert expected, "queue's EXPECTED_TOOL_NAMES must import"
    assert set(report.tools) == expected
    assert report.tools_missing == [] and report.tools_extra == []
    # The listing is the whole server, not role-filtered: a worker also sees the
    # overseer-beat prompt and the read-only overseer/* markdown resources.
    assert report.resources == [
        "agentflow://overseer/beat", "agentflow://overseer/persona",
        "agentflow://overseer/skill", "agentflow://session/brief"]
    assert set(report.resource_templates) == {
        "agentflow://queue/{repo}", "agentflow://mailbox/{entity}",
        "agentflow://notes/{name}"}
    assert report.prompts == ["beat", "overseer-beat"]
    assert report.whoami["actor"] == "devin-ide-laptop"
    assert report.hello["entity"] == "devin-ide"
    assert report.hello["kind"] == "client"
    init = report.initialize
    assert init["server"] == server.mcp.name
    assert init["protocol"]
    assert init["capabilities"] == {
        "tools": True, "resources": True, "prompts": True,
        "resources.subscribe": False}
    assert report.errors == [] and report.ok


# (b) --expect queue surfaces a missing tool ------------------------------------

def test_expect_queue_reports_a_missing_tool_and_exits_1(queue_http, monkeypatch,
                                                         capsys):
    _stub_hello(monkeypatch)
    monkeypatch.setattr(mcp_probe, "expected_tools",
                        lambda name: {"whoami", "approve_directive",
                                      "a-tool-that-does-not-exist"})
    report = mcp_probe.probe(queue_http.url, token=queue_http.worker,
                             expect="queue")
    assert report.tools_missing == ["a-tool-that-does-not-exist"]
    assert "whoami" in report.tools
    assert not report.ok

    rc = mcp_probe.cli(SimpleNamespace(target=queue_http.url,
                                       token=queue_http.worker, expect="queue",
                                       expect_refusal=False, json=False))
    assert rc == 1
    assert "missing: a-tool-that-does-not-exist" in capsys.readouterr().out


# (c) --expect-refusal: observer passes, approver-shaped fails --------------------

def test_expect_refusal_observer_passes_and_approver_fails(queue_http, monkeypatch,
                                                           tmp_path):
    """approve() looks the directive up before it gates, so a nonexistent repo
    errors for every caller — the distinguishing check is the whoami actor's
    membership in the queue's approve-capable sets. The tmp workspace keeps
    approve's _find off the real one."""
    _stub_hello(monkeypatch)
    monkeypatch.setattr(config, "WORKSPACE_ROOT", tmp_path)

    obs = mcp_probe.probe(queue_http.url, token=queue_http.observer,
                          expect_refusal=True)
    assert obs.whoami["actor"] == "devin-obs-observer"
    assert "No directive found" in obs.refusal
    assert obs.errors == [] and obs.ok

    app = mcp_probe.probe(queue_http.url, token=queue_http.approver,
                          expect_refusal=True)
    assert app.whoami["actor"] == "robert-claude-tower"
    assert app.refusal is None
    assert any("approve-capable" in e for e in app.errors)
    assert not app.ok


# (d) an unknown token is an error entry, never an exception --------------------

def test_an_unknown_token_is_an_error_entry_not_an_exception(queue_http):
    report = mcp_probe.probe(queue_http.url, token="not-an-enrolled-token")
    assert report.initialize is None and report.tools is None
    assert report.errors and report.errors[0].startswith("connect:")
    assert not report.ok


# (e) stdio through the spawn seam — no real interpreter launches -----------------

def test_stdio_target_reports_the_dq_actor(monkeypatch):
    """The spawn seam replaces the subprocess outright: patching it to the
    in-process server is what proves no interpreter launched."""
    spawned = []
    monkeypatch.setenv("DQ_ACTOR", "devin-probe")
    monkeypatch.setattr(mcp_probe, "_stdio_transport",
                        lambda: spawned.append(1) or server.mcp)

    report = mcp_probe.probe("stdio")

    assert spawned == [1]
    assert report.errors == []
    assert report.whoami["actor"] == "devin-probe"
    assert set(report.tools) == mcp_probe.expected_tools("queue")
    assert report.initialize["server"] == server.mcp.name


def test_stdio_transport_argv_is_the_registered_spawn(monkeypatch):
    """_stdio_transport itself: the argv setup.py registers — the checkout's
    .venv python plus `-m directive_queue_mcp.server`, env carrying this
    install's variables. The venv layout is the platform's: Scripts/python.exe on
    Windows, bin/python elsewhere."""
    from agentflow_loop.config import REPO_ROOT
    venv_python = ("Scripts", "python.exe") if os.name == "nt" else ("bin", "python")
    transport = mcp_probe._stdio_transport()
    assert transport.command == str(REPO_ROOT.joinpath(".venv", *venv_python))
    assert transport.args == ["-m", "directive_queue_mcp.server"]
    assert transport.keep_alive is False


# (f) --proxy: an http(s) target rides an httpx2 client pinned to the proxy ------

def test_probe_with_a_proxy_hands_the_transport_a_proxied_client_factory(monkeypatch):
    """proxy=p builds a StreamableHttpTransport whose factory returns an httpx2
    client carrying p with trust_env=False, so NO_PROXY cannot bypass it. Fake
    captures stand in for both classes — no socket opens."""
    import fastmcp.client.transports as transports
    import httpx2
    seen, clients = {}, []

    class FakeTransport:
        def __init__(self, url, auth=None, httpx_client_factory=None):
            seen.update(url=url, auth=auth, factory=httpx_client_factory)

    monkeypatch.setattr(transports, "StreamableHttpTransport", FakeTransport)
    monkeypatch.setattr(httpx2, "AsyncClient",
                        lambda **kw: clients.append(kw) or SimpleNamespace())
    mcp_probe.probe("http://100.64.10.1:8790/mcp", token="tok",
                    proxy="http://localhost:1056")
    assert seen["url"] == "http://100.64.10.1:8790/mcp"
    assert seen["auth"] == "tok"
    seen["factory"](headers={"h": "v"}, auth="auth-object", follow_redirects=True)
    (kw,) = clients
    assert kw["proxy"] == "http://localhost:1056" and kw["trust_env"] is False
    assert kw["headers"] == {"h": "v"} and kw["auth"] == "auth-object"
    assert kw["timeout"].read == 300.0      # the MCP default when unset


def test_probe_without_a_proxy_keeps_the_bare_url_path(monkeypatch):
    """proxy unset: Client gets the URL string itself with the token as auth —
    the pre-proxy path, untouched."""
    import fastmcp
    import fastmcp.client.transports as transports
    monkeypatch.setattr(transports, "StreamableHttpTransport",
                        lambda *a, **k: pytest.fail("transport built without proxy"))
    seen = {}

    class FakeClient:
        def __init__(self, transport, auth=None, **kw):
            seen.update(transport=transport, auth=auth)

    monkeypatch.setattr(fastmcp, "Client", FakeClient)
    report = mcp_probe.probe("http://100.64.10.1:8790/mcp", token="tok")
    assert seen == {"transport": "http://100.64.10.1:8790/mcp", "auth": "tok"}
    assert report.errors                    # the fake client never connects


def test_probe_proxy_ignores_a_stdio_target(monkeypatch):
    """proxy set but target is `stdio`: the spawn seam still runs, no proxy."""
    import fastmcp.client.transports as transports
    monkeypatch.setattr(transports, "StreamableHttpTransport",
                        lambda *a, **k: pytest.fail("transport built for stdio"))
    monkeypatch.setenv("DQ_ACTOR", "devin-probe")
    monkeypatch.setattr(mcp_probe, "_stdio_transport", lambda: server.mcp)
    report = mcp_probe.probe("stdio", proxy="http://localhost:1056")
    assert report.errors == []


def test_cli_proxy_defaults_to_the_mailbox_proxy(monkeypatch, tmp_path):
    """--proxy unset resolves [mailbox] proxy; an explicit value wins and ''
    forces a direct connection."""
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[mailbox]\nproxy = "http://cfg-proxy:3128"\n', encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    calls = []
    fake = SimpleNamespace(ok=True,
                           as_dict=lambda: {}, as_text=lambda: "report")
    monkeypatch.setattr(mcp_probe, "probe",
                        lambda target, **kw: calls.append(kw) or fake)
    args = dict(target="http://x:1/mcp", token=None, expect=None,
                expect_refusal=False, json=False)
    assert mcp_probe.cli(SimpleNamespace(**args, proxy=None)) == 0
    assert mcp_probe.cli(SimpleNamespace(**args, proxy="http://flag:9")) == 0
    assert mcp_probe.cli(SimpleNamespace(**args, proxy="")) == 0
    assert [c["proxy"] for c in calls] == ["http://cfg-proxy:3128",
                                         "http://flag:9", ""]
