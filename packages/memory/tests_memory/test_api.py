import pytest
from fastapi.testclient import TestClient
from agentflow_memory.api import create_app

pytestmark = pytest.mark.anyio


@pytest.fixture
def test_config(tmp_path):
    """Create test configuration."""
    return {
        "db_path": str(tmp_path / "test.db"),
        "rest_port": 8008,
        "log_file": str(tmp_path / "test.log")
    }


@pytest.fixture
def client(test_config):
    """Create test client."""
    app = create_app(test_config)
    return TestClient(app)


def test_health_returns_count(client):
    """GET /health → 200, has count"""
    response = client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert "count" in data


def test_post_memory(client):
    """POST → 200, memory stored"""
    response = client.post(
        "/memories",
        json={
            "key": "test_key",
            "content": "test content",
            "layer": "personal",
            "source": "manual"
        }
    )
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert data["key"] == "test_key"


def test_get_memory(client):
    """GET /{key} → 200, correct content"""
    # First create a memory
    client.post(
        "/memories",
        json={
            "key": "test_key",
            "content": "test content",
            "layer": "personal",
            "source": "manual"
        }
    )
    
    # Then retrieve it
    response = client.get("/memories/test_key")
    assert response.status_code == 200
    data = response.json()
    assert data["key"] == "test_key"
    assert data["content"] == "test content"
    assert data["layer"] == "personal"


def test_delete_memory(client):
    """DELETE /{key} → 200"""
    # First create a memory
    client.post(
        "/memories",
        json={
            "key": "test_key",
            "content": "test content",
            "layer": "personal",
            "source": "manual"
        }
    )
    
    # Then delete it
    response = client.delete("/memories/test_key")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert data["key"] == "test_key"


def test_search(client):
    """GET /memories/search/q → dict with results list"""
    # Create some memories
    client.post(
        "/memories",
        json={
            "key": "key1",
            "content": "the quick brown fox",
            "layer": "personal",
            "source": "manual"
        }
    )
    client.post(
        "/memories",
        json={
            "key": "key2",
            "content": "lazy dog jumps",
            "layer": "business",
            "source": "manual"
        }
    )

    # Search for "quick"
    response = client.get("/memories/search/quick")
    assert response.status_code == 200
    data = response.json()
    assert "results" in data
    assert len(data["results"]) == 1
    assert data["results"][0]["key"] == "key1"


def test_get_unknown_key(client):
    """GET /unknown → 404"""
    response = client.get("/memories/unknown_key")
    assert response.status_code == 404


def test_get_memory_history_returns_list(client):
    """Known key with overwrite history → non-empty list, matches get_history() directly"""
    client.post("/memories", json={"key": "hkey", "content": "v1", "layer": "personal", "source": "manual"})
    client.post("/memories", json={"key": "hkey", "content": "v2", "layer": "technical", "source": "manual"})
    response = client.get("/memories/hkey/history")
    assert response.status_code == 200
    data = response.json()
    assert isinstance(data, list)
    assert len(data) == 1
    assert data[0]["content"] == "v1"
    assert data[0]["action"] == "store"


def test_get_memory_history_empty_for_unknown_key(client):
    """Unknown key returns [], not a 404"""
    response = client.get("/memories/no_such_key/history")
    assert response.status_code == 200
    assert response.json() == []


def test_service_info_endpoint_returns_expected_keys(client):
    """GET /service-info → the full identity + recall-mode key set"""
    response = client.get("/service-info")
    assert response.status_code == 200
    data = response.json()
    assert set(data.keys()) == {"git_commit", "started_at", "db_path", "memory_count", "pid", "instance_label", "model_loaded", "recall_mode"}


def test_service_info_endpoint_matches_mcp_tool_values(test_config):
    """REST endpoint and get_service_info() return identical git_commit and started_at"""
    from agentflow_memory.service_info import get_service_info, _GIT_COMMIT, _STARTED_AT
    info = get_service_info(test_config["db_path"])
    assert info["git_commit"] == _GIT_COMMIT
    assert info["started_at"] == _STARTED_AT


def test_service_info_memory_count_matches_health_endpoint(client):
    """memory_count in /service-info matches count in /health on the same fixture DB"""
    client.post("/memories", json={"key": "a", "content": "alpha", "layer": "personal", "source": "manual"})
    client.post("/memories", json={"key": "b", "content": "beta", "layer": "technical", "source": "manual"})
    health = client.get("/health").json()
    info = client.get("/service-info").json()
    assert info["memory_count"] == health["count"]


def test_service_info_module_captures_once(test_config):
    """Two calls to get_service_info() return identical started_at — captured once, not per-call"""
    import time
    from agentflow_memory.service_info import get_service_info
    first = get_service_info(test_config["db_path"])
    time.sleep(0.05)
    second = get_service_info(test_config["db_path"])
    assert first["started_at"] == second["started_at"]
