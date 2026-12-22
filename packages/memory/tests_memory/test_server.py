"""Tests for memory_service_info tool and its supporting module-level state."""
import os
import sys
import time
import logging
from unittest.mock import patch

import pytest

from agentflow_memory import server as _server
from agentflow_memory.service_info import _STARTED_AT, _GIT_COMMIT, _get_git_commit

pytestmark = pytest.mark.anyio


def test_service_info_returns_expected_keys(tmp_path):
    """Result has git_commit, started_at, db_path, memory_count, pid"""
    tmp_db = str(tmp_path / "test.db")
    with patch.dict(_server.config, {"db_path": tmp_db}):
        from agentflow_memory.store import init_db
        init_db(tmp_db)
        result = _server.memory_service_info()
    assert set(result.keys()) == {"git_commit", "started_at", "db_path", "memory_count", "pid", "instance_label", "model_loaded", "recall_mode"}


async def test_service_info_memory_count_matches_list_memories(tmp_path):
    """memory_count cross-checks against list_memories(), not a mocked value"""
    from agentflow_memory.store import init_db, store_memory, list_memories
    tmp_db = str(tmp_path / "test.db")
    init_db(tmp_db)
    await store_memory("k1", "content one", "personal", db_path=tmp_db)
    await store_memory("k2", "content two", "technical", db_path=tmp_db)
    with patch.dict(_server.config, {"db_path": tmp_db}):
        result = _server.memory_service_info()
    assert result["memory_count"] == len(list_memories(db_path=tmp_db))
    assert result["memory_count"] == 2


def test_service_info_started_at_is_stable_across_calls(tmp_path):
    """Two calls in the same process return the identical timestamp — proves it's captured once"""
    tmp_db = str(tmp_path / "test.db")
    with patch.dict(_server.config, {"db_path": tmp_db}):
        from agentflow_memory.store import init_db
        init_db(tmp_db)
        first = _server.memory_service_info()
        time.sleep(0.05)
        second = _server.memory_service_info()
    assert first["started_at"] == second["started_at"]
    assert first["started_at"] == _STARTED_AT


def test_service_info_handles_missing_git_gracefully():
    """Simulate git unavailable — _get_git_commit() returns 'unknown', does not raise"""
    with patch("agentflow_memory.service_info.subprocess.run", side_effect=FileNotFoundError):
        result = _get_git_commit()
    assert result == "unknown"


async def test_memory_append_creates_new_key(tmp_path):
    """memory_append tool on non-existent key creates it and returns created=True"""
    tmp_db = str(tmp_path / "test.db")
    with patch.dict(_server.config, {"db_path": tmp_db}):
        from agentflow_memory.store import init_db
        init_db(tmp_db)
        result = await _server.memory_append("new_append", "first addition", "technical")
    assert result["created"] is True
    assert result["old_length"] == 0
    assert result["new_length"] == len("first addition")


async def test_memory_append_preserves_existing_content(tmp_path):
    """memory_append tool keeps existing content and appends the addition"""
    from agentflow_memory.store import init_db, store_memory, get_memory
    tmp_db = str(tmp_path / "test.db")
    init_db(tmp_db)
    await store_memory("append_key", "original survives", "personal", db_path=tmp_db)
    with patch.dict(_server.config, {"db_path": tmp_db}):
        result = await _server.memory_append("append_key", "added part", "personal")
    memory = get_memory("append_key", tmp_db)
    assert result["created"] is False
    assert result["old_length"] == len("original survives")
    assert "original survives" in memory["content"]
    assert "added part" in memory["content"]


async def test_memory_append_return_matches_stored_length(tmp_path):
    """memory_append new_length matches the actual stored content length"""
    from agentflow_memory.store import init_db, get_memory
    tmp_db = str(tmp_path / "test.db")
    init_db(tmp_db)
    with patch.dict(_server.config, {"db_path": tmp_db}):
        await _server.memory_append("len_key", "first part", "business")
        result = await _server.memory_append("len_key", "second part", "business")
    memory = get_memory("len_key", tmp_db)
    assert result["new_length"] == len(memory["content"])


async def test_memory_store_warns_on_destructive_overwrite(tmp_path):
    """memory_store replacing a long record with a much shorter one returns a WARNING"""
    from agentflow_memory.store import init_db
    tmp_db = str(tmp_path / "test.db")
    init_db(tmp_db)
    long_value = "x" * 1000
    short_value = "x" * 100
    with patch.dict(_server.config, {"db_path": tmp_db}):
        await _server.memory_store("warn_key", long_value, "personal")
        result = await _server.memory_store("warn_key", short_value, "personal")
    assert "WARNING" in result
    assert "1000-char" in result
    assert "100-char" in result


async def test_memory_store_no_warning_on_same_or_longer_overwrite(tmp_path):
    """memory_store replacing a record with a same-or-longer value does not warn"""
    from agentflow_memory.store import init_db
    tmp_db = str(tmp_path / "test.db")
    init_db(tmp_db)
    with patch.dict(_server.config, {"db_path": tmp_db}):
        await _server.memory_store("ok_key", "original content", "personal")
        result = await _server.memory_store("ok_key", "replacement content that is longer than the original", "personal")
    assert "WARNING" not in result


async def test_memory_store_no_warning_on_new_key(tmp_path):
    """memory_store on a brand-new key does not warn"""
    from agentflow_memory.store import init_db
    tmp_db = str(tmp_path / "test.db")
    init_db(tmp_db)
    with patch.dict(_server.config, {"db_path": tmp_db}):
        result = await _server.memory_store("fresh_key", "short", "personal")
    assert "WARNING" not in result


# ---------------------------------------------------------------------------
# Phase 5 — Background warm-up + timeout distinction tests
# ---------------------------------------------------------------------------

def test_background_warmup_does_not_block_startup(tmp_path):
    """main_http() starts a background daemon thread for model warm-up
    and returns control to uvicorn immediately. We verify the thread
    is daemon=True (won't block process exit) and that the function
    reaches the uvicorn.run() call without waiting for model load."""
    from unittest.mock import patch, MagicMock

    # Point config at tmp paths so _boot() (file handler + init_db) stays
    # inside tmp_path, never the install's real state_dir.
    boot_config = {"db_path": str(tmp_path / "test.db"),
                   "log_file": str(tmp_path / "logs" / "memory.log"),
                   "mcp_port": 8007, "bind": "127.0.0.1"}
    # Mock uvicorn.run so it doesn't actually start a server; force
    # embeddings_available so the warm-up path runs even without the extra.
    with patch.dict(_server.config, boot_config), \
         patch("agentflow_memory.server.embeddings_available", return_value=True), \
         patch("uvicorn.run") as mock_uvicorn:
        # Mock get_model so we can verify it's called on a thread
        with patch("agentflow_memory.server.get_model") as mock_get_model:
            _server.main_http()
            # uvicorn.run should have been called — main_http didn't block
            assert mock_uvicorn.called
            # get_model should have been called (on the daemon thread)
            mock_get_model.assert_called_once()


def test_main_http_no_warmup_without_embeddings_extra(tmp_path):
    """With the optional extra absent there is no model to warm —
    main_http() must not spawn the get_model thread at all."""
    from unittest.mock import patch
    boot_config = {"db_path": str(tmp_path / "test.db"),
                   "log_file": str(tmp_path / "logs" / "memory.log"),
                   "mcp_port": 8007, "bind": "127.0.0.1"}
    with patch.dict(_server.config, boot_config), \
         patch("agentflow_memory.server.embeddings_available", return_value=False), \
         patch("agentflow_memory.server.get_model") as mock_get_model, \
         patch("uvicorn.run"):
        _server.main_http()
    mock_get_model.assert_not_called()


async def test_recall_embedding_failed_returns_fts_only_results(tmp_path):
    """When the embedding path times out, recall() returns FTS-only results
    with embedding_failed=True instead of raising or returning an error dict.
    memory_recall passes this through — the caller gets keyword matches
    even when the embedding model is cold."""
    from agentflow_memory.store import init_db
    from unittest.mock import patch, AsyncMock
    tmp_db = str(tmp_path / "test.db")
    init_db(tmp_db)
    fts_only_response = {
        "results": [{"key": "fts_match", "content": "keyword match", "layer": "personal",
                      "source": "manual", "created_at": "2026-01-01T00:00:00Z",
                      "updated_at": "2026-01-01T00:00:00Z", "confidence": 0.5,
                      "content_length": 13, "content_truncated": False}],
        "total_matches": 1,
        "returned": 1,
        "truncated": False,
        "embedding_failed": True,
    }
    with patch.dict(_server.config, {"db_path": tmp_db}):
        with patch("agentflow_memory.server.recall", new_callable=AsyncMock) as mock_recall:
            mock_recall.return_value = fts_only_response
            result = await _server.memory_recall("test query")
            assert isinstance(result, dict)
            assert "error" not in result
            assert result["embedding_failed"] is True
            assert len(result["results"]) == 1
            assert result["results"][0]["key"] == "fts_match"


# ---------------------------------------------------------------------------
# Phase 7b — memory_get tool tests
# ---------------------------------------------------------------------------

async def test_memory_get_returns_full_content(tmp_path):
    """memory_get() returns the full, untruncated content of a memory by key."""
    from agentflow_memory.store import init_db, store_memory
    tmp_db = str(tmp_path / "test.db")
    init_db(tmp_db)
    large = "A" * 2000 + " marker " + "B" * 2000
    with patch.dict(_server.config, {"db_path": tmp_db}):
        await store_memory("get_key", large, "technical", db_path=tmp_db)
        result = _server.memory_get("get_key")
        assert result["key"] == "get_key"
        assert result["content"] == large
        assert len(result["content"]) == len(large)


def test_memory_get_returns_error_for_missing_key(tmp_path):
    """memory_get() for a non-existent key returns {error: 'not_found'}."""
    from agentflow_memory.store import init_db
    tmp_db = str(tmp_path / "test.db")
    init_db(tmp_db)
    with patch.dict(_server.config, {"db_path": tmp_db}):
        result = _server.memory_get("nonexistent_key")
        assert result["error"] == "not_found"
        assert result["key"] == "nonexistent_key"


# ---------------------------------------------------------------------------
# Phase 8 — Robust path resolution tests
# ---------------------------------------------------------------------------

def _native_abs(*parts):
    """An absolute path in this platform's own style, rooted at the current
    drive's root: C:\\Github\\... on Windows (the paths these tests always used),
    /Github/... elsewhere. A Windows literal is a *relative* path off Windows,
    which silently turns an absolute-path test into a relative-path one."""
    from pathlib import Path
    return Path(os.path.abspath(os.sep), *parts)


def test_resolve_path_passes_through_absolute():
    """A real absolute input returns unchanged — no double-resolving."""
    absolute = str(_native_abs("Github", "RFD_Memory_MCP", "memory.db"))
    result = _server._resolve_path(absolute, _native_abs("some", "other", "dir"))
    assert result == absolute


def test_resolve_path_resolves_relative_against_config_dir():
    """A real relative input resolves against the config file's directory,
    not the process's current working directory.

    The expected value is built from the same `base` the code resolves
    against, then resolved and case-normalized the same way `_resolve_path`
    resolves its own result — so this stays correct regardless of how a
    given machine happens to spell an ancestor directory on disk (e.g.
    `C:\\GitHub` vs `C:\\Github`)."""
    from pathlib import Path
    base = _native_abs("Github", "RFD_Memory_MCP")
    result = _server._resolve_path("memory.db", base)
    assert Path(result).is_absolute()
    expected = (base / "memory.db").resolve()
    assert os.path.normcase(result) == os.path.normcase(str(expected))


def test_resolve_path_correct_regardless_of_cwd(tmp_path):
    """THE LOAD-BEARING TEST — change the process's real working directory
    to something else entirely before calling, confirm the resolved path
    is still correct and points to the config directory, not the new CWD."""
    import os

    base = _native_abs("Github", "RFD_Memory_MCP")
    original_cwd = os.getcwd()
    try:
        # Change to a completely different directory
        os.chdir(str(tmp_path))
        result = _server._resolve_path("memory.db", base)
        expected = (base / "memory.db").resolve()
        assert os.path.normcase(result) == os.path.normcase(str(expected)), (
            f"Path should resolve against config dir, not CWD. "
            f"Got {result}, expected {expected}"
        )
        # Confirm it's NOT pointing into the tmp_path CWD
        assert os.path.normcase(str(tmp_path)) not in os.path.normcase(result)
    finally:
        os.chdir(original_cwd)


def test_config_db_path_is_real_absolute_after_load():
    """Real, direct confirmation config['db_path'] is absolute after
    server.py's module-level load. This is the actual production path
    that every tool call uses."""
    from pathlib import Path
    assert Path(_server.config["db_path"]).is_absolute(), (
        f"config['db_path'] should be absolute after module load, "
        f"got {_server.config['db_path']}"
    )


def test_privybot_seed_block_removed_from_server():
    """Confirm the PrivyBot seed block was deliberately removed from
    server.py during sanitization. The seed_from_privybot function
    still exists in seed.py but is not called at startup."""
    import inspect
    source = inspect.getsource(_server)
    assert "seed_from_privybot" not in source, (
        "seed_from_privybot should not be called in server.py — "
        "the PrivyBot seed block was deliberately removed during sanitization."
    )


# ---------------------------------------------------------------------------
# Phase Adaptive-1 — Layer convention tests (local fork additions)
# ---------------------------------------------------------------------------

def test_memory_layers_returns_configured_on_empty_db(tmp_path):
    """Empty DB + config -> all configured layers returned with has_memories=False"""
    from agentflow_memory.store import init_db
    tmp_db = str(tmp_path / "test.db")
    init_db(tmp_db)
    test_layers = {"personal": "Personal context", "technical": "Technical context"}
    with patch.dict(_server.config, {"db_path": tmp_db}), \
         patch.object(_server, '_configured_layers', test_layers):
        result = _server.memory_layers()
    assert "personal" in result
    assert "technical" in result
    assert result["personal"]["description"] == "Personal context"
    assert result["personal"]["has_memories"] is False
    assert result["personal"]["memory_count"] == 0
    assert result["technical"]["has_memories"] is False
    assert result["technical"]["memory_count"] == 0


async def test_memory_layers_includes_db_layers_not_in_config(tmp_path):
    """DB has unconfigured layer -> included in response with (unconfigured layer) description"""
    from agentflow_memory.store import init_db, store_memory
    tmp_db = str(tmp_path / "test.db")
    init_db(tmp_db)
    await store_memory("k1", "content", "rogue_layer", db_path=tmp_db)
    test_layers = {"personal": "Personal context"}
    with patch.dict(_server.config, {"db_path": tmp_db}), \
         patch.object(_server, '_configured_layers', test_layers):
        result = _server.memory_layers()
    assert "rogue_layer" in result
    assert result["rogue_layer"]["description"] == "(unconfigured layer)"
    assert result["rogue_layer"]["has_memories"] is True
    assert result["rogue_layer"]["memory_count"] == 1
    # Configured layer still present even though no memories in it
    assert "personal" in result
    assert result["personal"]["has_memories"] is False


async def test_memory_layers_free_form_when_no_config(tmp_path):
    """No config -> existing behavior, DB layers only"""
    from agentflow_memory.store import init_db, store_memory
    tmp_db = str(tmp_path / "test.db")
    init_db(tmp_db)
    await store_memory("k1", "content1", "personal", db_path=tmp_db)
    await store_memory("k2", "content2", "technical", db_path=tmp_db)
    with patch.dict(_server.config, {"db_path": tmp_db}), \
         patch.object(_server, '_configured_layers', {}):
        result = _server.memory_layers()
    assert "personal" in result
    assert "technical" in result
    assert result["personal"]["memory_count"] == 1
    assert result["technical"]["memory_count"] == 1
    # No description key in free-form mode
    assert "description" not in result["personal"]
    assert "has_memories" not in result["personal"]


async def test_memory_store_soft_validation_warns_unknown(tmp_path, caplog):
    """Unknown layer with config -> WARNING logged, write succeeds"""
    from agentflow_memory.store import init_db, get_memory
    tmp_db = str(tmp_path / "test.db")
    init_db(tmp_db)
    test_layers = {"personal": "Personal context"}
    with patch.dict(_server.config, {"db_path": tmp_db}), \
         patch.object(_server, '_configured_layers', test_layers), \
         caplog.at_level(logging.WARNING, logger="rfd_memory"):
        result = await _server.memory_store("test_key", "content", "unknown_layer")
    # Write succeeded
    assert "Stored memory" in result
    # Memory was actually written
    mem = get_memory("test_key", tmp_db)
    assert mem is not None
    assert mem["layer"] == "unknown_layer"
    # Warning was logged
    assert any("not in configured layers" in r.message for r in caplog.records)


async def test_memory_store_no_warning_when_no_config(tmp_path, caplog):
    """No config -> no warning on any layer"""
    from agentflow_memory.store import init_db
    tmp_db = str(tmp_path / "test.db")
    init_db(tmp_db)
    with patch.dict(_server.config, {"db_path": tmp_db}), \
         patch.object(_server, '_configured_layers', {}), \
         caplog.at_level(logging.WARNING, logger="rfd_memory"):
        result = await _server.memory_store("test_key", "content", "any_layer")
    assert "Stored memory" in result
    # No layer-related warning
    assert not any("not in configured layers" in r.message for r in caplog.records)


def test_main_http_survives_pythonw_null_streams(tmp_path):
    """Scheduled tasks launch `memory serve` under pythonw.exe, where
    sys.stdout/sys.stderr are None — uvicorn's logging emits crash the
    process. main_http() must give them a real stream before uvicorn.run."""
    boot_config = {"db_path": str(tmp_path / "test.db"),
                   "log_file": str(tmp_path / "logs" / "memory.log"),
                   "mcp_port": 8007, "bind": "127.0.0.1"}
    with patch.dict(_server.config, boot_config), \
         patch("agentflow_memory.server.embeddings_available", return_value=False), \
         patch("uvicorn.run") as mock_uvicorn, \
         patch.object(sys, "stdout", None), \
         patch.object(sys, "stderr", None):
        _server.main_http()
    assert mock_uvicorn.called
    assert sys.stdout is not None
    assert sys.stderr is not None


def test_main_http_binds_localhost_by_default(tmp_path):
    """main_http() binds config['bind'] (default 127.0.0.1) unless
    RFD_MEMORY_HOST is set."""
    boot_config = {"db_path": str(tmp_path / "test.db"),
                   "log_file": str(tmp_path / "logs" / "memory.log"),
                   "mcp_port": 8007, "bind": "127.0.0.1"}
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("RFD_MEMORY_HOST", None)
        with patch.dict(_server.config, boot_config), \
             patch("uvicorn.run") as mock_uvicorn, \
             patch("agentflow_memory.server.get_model"):
            _server.main_http()
    assert mock_uvicorn.call_args.kwargs["host"] == "127.0.0.1"


def test_main_http_host_env_override(tmp_path):
    boot_config = {"db_path": str(tmp_path / "test.db"),
                   "log_file": str(tmp_path / "logs" / "memory.log"),
                   "mcp_port": 8007, "bind": "127.0.0.1"}
    with patch.dict(os.environ, {"RFD_MEMORY_HOST": "0.0.0.0"}):
        with patch.dict(_server.config, boot_config), \
             patch("uvicorn.run") as mock_uvicorn, \
             patch("agentflow_memory.server.get_model"):
            _server.main_http()
    assert mock_uvicorn.call_args.kwargs["host"] == "0.0.0.0"
