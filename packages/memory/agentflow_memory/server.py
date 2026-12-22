import logging
import os
import sys
import threading
from fastmcp import FastMCP
from .store import init_db, store_memory, append_memory, get_memory, forget_memory, recall, list_memories, get_layers, get_history
from .embeddings import get_model, embeddings_available, EmbeddingTimeoutError, EmbeddingCacheIncompleteError
from .logger import setup_logger
from .api import create_app
from .service_info import get_service_info
from .config_loader import is_known_layer, service_config, _resolve_path

logger = logging.getLogger("rfd_memory")

# The live config resolves from the install's agentflow.toml ([memory] +
# [install] state_dir) — see config_loader.service_config. Importing this
# module READS that file but performs no writes: the log file handler and the
# database itself are created only inside the entry points below, so a test
# process importing the module never touches the install's state_dir.
config = service_config()
_configured_layers: dict[str, str] = config["layers"]

# Create FastMCP server
mcp = FastMCP("agentflow-memory")


@mcp.tool()
async def memory_store(key: str, content: str, layer: str, source: str = "claude") -> str:
    """OVERWRITES the entire existing value at this key. This is NOT an
    append or merge — the previous content is replaced completely (though
    still recoverable via memory_history). If the intent is to ADD to an
    existing record rather than replace it, use memory_append instead.
    layer: default layers are trinity|harness|repos|robert (config_loader.DEFAULT_LAYERS);
    configurable via [memory.layers] in agentflow.toml."""
    if not is_known_layer(layer, _configured_layers):
        logger.warning(
            "Layer '%s' is not in configured layers (%s). "
            "Writing anyway — add it under [memory.layers] in agentflow.toml "
            "to remove this warning.",
            layer, list(_configured_layers.keys())
        )
    existing = get_memory(key, config["db_path"])
    try:
        await store_memory(key, content, layer, source, config["db_path"])
    except EmbeddingTimeoutError:
        return (
            f"Stored memory: {key}  "
            f"WARNING: embedding generation timed out (30s). The memory text "
            f"is stored but cannot be found via semantic search until "
            f"embeddings are generated. Try storing again or run backfill."
        )
    except EmbeddingCacheIncompleteError as e:
        return (
            f"Stored memory: {key}  "
            f"WARNING: embedding model cache is incomplete — {e}. "
            f"The memory text is stored but cannot be found via semantic "
            f"search until the cache is restored."
        )
    if existing and len(existing["content"]) > 0:
        old_len, new_len = len(existing["content"]), len(content)
        if new_len < old_len * 0.7:
            pct = round((1 - new_len / old_len) * 100)
            return (
                f"Stored memory: {key}  "
                f"WARNING: this replaced a {old_len}-char record with a "
                f"{new_len}-char one ({pct}% smaller). If you meant to ADD "
                f"to the existing content rather than replace it, the "
                f"previous version is recoverable via memory_history('{key}') "
                f"— consider memory_append for this kind of update going forward."
            )
    return f"Stored memory: {key}"


@mcp.tool()
async def memory_recall(query: str) -> dict:
    """Search memories by keyword across key and content.
    Returns {results, total_matches, returned, truncated, embedding_failed, mode}.
    Results are capped at 20 entries with content truncated to snippets.
    use memory_get(key) to fetch the full content of a specific entry.
    Returns empty results if no match found. If the embedding model times
    out, returns FTS-only keyword results with embedding_failed=True.
    mode is "embeddings" when the optional embeddings extra ran the semantic
    pass, "fts" when only FTS5/BM25 ran."""
    return await recall(query, config["db_path"])


@mcp.tool()
def memory_get(key: str) -> dict:
    """Fetch the full content of a single memory by key. Use this to
    retrieve the complete content of an entry found via memory_recall,
    which returns only truncated snippets. Returns the full memory
    dict or {error: 'not_found'} if the key doesn't exist."""
    result = get_memory(key, config["db_path"])
    if result is None:
        return {"error": "not_found", "key": key}
    return result


@mcp.tool()
def memory_list(layer: str | None = None) -> list[dict]:
    """List all memories, optionally filtered by layer."""
    return list_memories(layer, config["db_path"])


@mcp.tool()
def memory_forget(key: str) -> str:
    """Delete a memory by key."""
    deleted = forget_memory(key, config["db_path"])
    if deleted:
        return f"Deleted memory: {key}"
    return f"Memory not found: {key}"


@mcp.tool()
def memory_forget_bulk(keys: list[str]) -> dict:
    """Delete multiple memories by key. Returns counts of deleted and not found."""
    deleted = []
    not_found = []
    for key in keys:
        if forget_memory(key, config["db_path"]):
            deleted.append(key)
        else:
            not_found.append(key)
    return {"deleted": len(deleted), "not_found": len(not_found), "deleted_keys": deleted}


@mcp.tool()
def memory_layers() -> dict:
    """Return all layers present in the memory store.
    If layers are configured ([memory.layers] in agentflow.toml, or the
    built-in defaults), returns configured layers with descriptions even on
    an empty database — this is how the agent discovers the layer
    convention on a fresh install.
    If no layers are configured, returns distinct layers from the database.
    """
    all_mems = list_memories(db_path=config["db_path"])
    db_layer_counts: dict[str, int] = {}
    for m in all_mems:
        layer = m["layer"]
        db_layer_counts[layer] = db_layer_counts.get(layer, 0) + 1

    if _configured_layers:
        result = {
            name: {
                "description": desc,
                "has_memories": name in db_layer_counts,
                "memory_count": db_layer_counts.get(name, 0),
            }
            for name, desc in _configured_layers.items()
        }
        for name, count in db_layer_counts.items():
            if name not in result:
                result[name] = {
                    "description": "(unconfigured layer)",
                    "has_memories": True,
                    "memory_count": count,
                }
        return result
    else:
        return {name: {"memory_count": count} for name, count in db_layer_counts.items()}


@mcp.tool()
def memory_history(key: str) -> list[dict]:
    """Return prior values for a key, oldest to newest, before they were overwritten or deleted."""
    return get_history(key, config["db_path"])


@mcp.tool()
async def memory_append(key: str, content: str, layer: str, source: str = "claude") -> dict:
    """Add content to an existing memory WITHOUT overwriting what's already
    there — existing content plus this addition, separated clearly. If the
    key doesn't exist yet, creates it fresh. Use this instead of memory_store
    whenever the intent is to add information to a record, not replace it."""
    if not is_known_layer(layer, _configured_layers):
        logger.warning(
            "Layer '%s' is not in configured layers (%s). "
            "Writing anyway — add it under [memory.layers] in agentflow.toml "
            "to remove this warning.",
            layer, list(_configured_layers.keys())
        )
    try:
        return await append_memory(key, content, layer, source, db_path=config["db_path"])
    except EmbeddingTimeoutError:
        return {
            "error": "embedding_timeout",
            "message": "Memory text appended but embedding generation timed out (30s). Semantic search may not find this update.",
        }
    except EmbeddingCacheIncompleteError as e:
        return {
            "error": "embedding_cache_incomplete",
            "message": f"Memory text appended but embedding model cache is incomplete — {e}. Semantic search may not find this update.",
        }


@mcp.tool()
def memory_service_info() -> dict:
    """Report the running process's identity — for detecting a stale connection
    serving old code after a file on disk has changed.
    Returns: {git_commit, started_at, db_path, memory_count, pid}"""
    return get_service_info(config["db_path"])


def _boot() -> None:
    """Entry-point-only side effects: the file handler under state_dir and
    the database itself exist only once the service is actually starting."""
    setup_logger(config["log_file"])
    init_db(config["db_path"])


def main_stdio():
    """Entry point for stdio MCP transport — a client (headless config,
    desktop app) spawns this process directly and owns its lifecycle.
    Serves the memory tools only; no HTTP port is opened.
    """
    _boot()
    mcp.run()


def combined_app(config: dict):
    """The one-port app `main_http` serves: REST at /api, MCP over Streamable
    HTTP at /mcp, and MCP over the legacy SSE transport at /sse (+ /messages).

    Two transports from the one FastMCP instance, so every MCP client sees the
    same memory tools whether or not it still speaks SSE (MCP_Compat_1).

    Routing detail: `http_app(transport="http", path="/mcp")` registers the
    endpoint *inside* its sub-app at /mcp, so the combined app attaches the
    whole sub-app as a Route on exactly /mcp — a `Mount("/mcp")` would never
    match a bare /mcp request (Mount's own pattern requires a trailing
    "/{path}"), and a second `Mount("/")` would shadow the SSE app. The SSE app
    keeps its `Mount("/")` so /sse and /messages resolve exactly as today.

    Starlette does not propagate lifespan into mounted sub-apps, so the
    combined app's own lifespan runs both FastMCP apps': the streamable app's
    starts its session manager (without it /mcp fails with "session manager
    not initialized"), the SSE app's drives server._lifespan_manager, which is
    ref-counted — entering it from both lifespans stacks once.
    """
    import contextlib

    from starlette.applications import Starlette
    from starlette.routing import Mount, Route

    sse_app = mcp.http_app(transport="sse")
    http_app = mcp.http_app(transport="http", path="/mcp")
    rest_app = create_app(config)

    @contextlib.asynccontextmanager
    async def _lifespan(app):
        async with http_app.lifespan(app), sse_app.lifespan(app):
            yield

    return Starlette(
        routes=[
            Mount("/api", app=rest_app),
            Route("/mcp", endpoint=http_app),
            Mount("/", app=sse_app),
        ],
        lifespan=_lifespan,
    )


def main_http():
    """Entry point for the combined service — serves MCP over Streamable HTTP
    on /mcp, MCP SSE on /sse and REST on /api, all on config["mcp_port"] bound
    to config["bind"].

    Kicks off a background daemon thread to warm up the embedding model
    so the first real recall()/store_memory() call doesn't pay the
    ~12-26s cold-load cost — but only when the optional embeddings extra
    is installed; in fts mode there is no model to warm.
    """
    _boot()
    # Scheduled tasks launch this under pythonw.exe, where sys.stdout and
    # sys.stderr are None — uvicorn's logging emits crash the process. Give
    # them a real stream before the first uvicorn log line (same reason the
    # task spawned 2026-09-28 logged "server starting" then died silently).
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w")

    if embeddings_available():
        # Background warm-up: trigger lazy model load on a daemon thread.
        # Does not block server startup — uvicorn starts accepting connections
        # immediately while the model loads in the background.
        warmup_thread = threading.Thread(target=get_model, daemon=True)
        warmup_thread.start()
        logger.info("Background model warm-up started (non-blocking)")
    else:
        logger.info("Embeddings extra not installed — recall mode: fts")

    import uvicorn

    combined = combined_app(config)

    logger.info(
        "agentflow-memory server starting on %s:%d — MCP at /mcp (streamable-http)"
        " and /sse, REST at /api",
        config["bind"], config["mcp_port"],
    )
    host = os.environ.get("RFD_MEMORY_HOST", config["bind"])
    uvicorn.run(combined, host=host, port=config["mcp_port"])


if __name__ == "__main__":
    main_http()
