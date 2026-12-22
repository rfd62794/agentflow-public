"""Tests for combined MCP + REST mount on single port."""
import pytest
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.testclient import TestClient
from agentflow_memory.api import create_app
from agentflow_memory.server import combined_app

pytestmark = pytest.mark.anyio


@pytest.fixture
def combined_client(tmp_path):
    """Create test client for combined Starlette app."""
    config = {"db_path": str(tmp_path / "test.db")}
    rest_app = create_app(config)
    combined = Starlette(routes=[
        Mount("/api", app=rest_app),
    ])
    return TestClient(combined)


@pytest.fixture
def served_client(tmp_path):
    """The real combined app `main_http` serves: /api + /mcp + /sse. Entering the
    TestClient runs the app's lifespan, which is what starts the streamable-http
    session manager a bare TestClient would leave unset."""
    app = combined_app({"db_path": str(tmp_path / "test.db")})
    with TestClient(app) as client:
        yield client


def test_api_health_reachable_at_prefix(combined_client):
    """GET /api/health → 200 through combined mount"""
    response = combined_client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_api_post_reachable_at_prefix(combined_client):
    """POST /api/memories → 200 through combined mount"""
    response = combined_client.post(
        "/api/memories",
        json={"key": "test", "content": "hello", "layer": "technical"},
    )
    assert response.status_code == 200
    assert response.json()["key"] == "test"


def test_api_get_reachable_at_prefix(combined_client):
    """GET /api/memories/{key} → 200 through combined mount"""
    combined_client.post(
        "/api/memories",
        json={"key": "wire1", "content": "DuggerBot Wire 1", "layer": "technical"},
    )
    response = combined_client.get("/api/memories/wire1")
    assert response.status_code == 200
    assert response.json()["content"] == "DuggerBot Wire 1"


def test_api_unknown_key_404_at_prefix(combined_client):
    """GET /api/memories/missing → 404 through combined mount"""
    response = combined_client.get("/api/memories/missing_key")
    assert response.status_code == 404


# ---------------------------------------------------------------------------
# MCP_Compat_1: /mcp (Streamable HTTP) serves beside /sse on the one port
# ---------------------------------------------------------------------------

_INITIALIZE = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {"protocolVersion": "2025-03-26", "capabilities": {},
               "clientInfo": {"name": "test", "version": "0"}},
}


def test_mcp_streamable_http_answers_initialize(served_client):
    """POST /mcp initialize → 200 SSE-encoded result with a session id."""
    response = served_client.post(
        "/mcp", json=_INITIALIZE,
        headers={"Accept": "application/json, text/event-stream"},
    )
    assert response.status_code == 200
    assert "mcp-session-id" in response.headers
    assert '"serverInfo"' in response.text
    assert "agentflow-memory" in response.text


def test_mcp_rejects_malformed_jsonrpc(served_client):
    """The /mcp route is the real streamable transport, not a stub: bad JSON-RPC → 400."""
    response = served_client.post(
        "/mcp", json={"not": "jsonrpc"},
        headers={"Accept": "application/json, text/event-stream"},
    )
    assert response.status_code == 400


def test_sse_still_served_beside_mcp(served_client):
    """The SSE mount is unchanged: /sse is a GET-only route and /messages/ answers.

    (A live GET on /sse opens a stream that never ends — a wrong-method POST is
    the mount proof that completes: 405 + `Allow: GET` distinguishes "mounted but
    GET-only" from the 404 an unmounted path returns through the catch-all.)
    """
    response = served_client.post("/sse")
    assert response.status_code == 405
    assert "GET" in response.headers["allow"]
    assert served_client.post("/messages/").status_code == 400
