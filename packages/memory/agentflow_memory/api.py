from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from typing import Optional
from .store import init_db, store_memory, get_memory, forget_memory, recall, list_memories, get_history
from .embeddings import EmbeddingTimeoutError
from .service_info import get_service_info


class MemoryCreate(BaseModel):
    key: str
    content: str
    layer: str
    source: str = "manual"


def create_app(config: dict):
    """Create and configure FastAPI application."""
    app = FastAPI(title="RFD Memory API")
    
    # Initialize database
    init_db(config["db_path"])
    
    @app.get("/health")
    def health():
        """Health check endpoint with memory count."""
        memories = list_memories(db_path=config["db_path"])
        return {"status": "ok", "count": len(memories)}
    
    @app.get("/memories")
    def list_all_memories(layer: Optional[str] = None):
        """List all memories, optionally filtered by layer."""
        return list_memories(layer, config["db_path"])
    
    @app.get("/memories/{key}")
    def get_one_memory(key: str):
        """Get a specific memory by key."""
        memory = get_memory(key, config["db_path"])
        if memory is None:
            raise HTTPException(status_code=404, detail="Memory not found")
        return memory
    
    @app.post("/memories")
    async def create_memory(memory: MemoryCreate):
        """Create or update a memory."""
        try:
            await store_memory(
                memory.key,
                memory.content,
                memory.layer,
                memory.source,
                config["db_path"]
            )
        except EmbeddingTimeoutError:
            raise HTTPException(
                status_code=504,
                detail="Embedding generation timed out (30s). Memory text stored but semantic search may not find it."
            )
        return {"status": "ok", "key": memory.key}
    
    @app.delete("/memories/{key}")
    def delete_memory(key: str):
        """Delete a memory by key."""
        deleted = forget_memory(key, config["db_path"])
        if not deleted:
            raise HTTPException(status_code=404, detail="Memory not found")
        return {"status": "ok", "key": key}
    
    @app.get("/memories/{key}/history")
    def get_memory_history(key: str):
        """Return prior values for a key, oldest to newest. Empty list if no history."""
        return get_history(key, config["db_path"])
    
    @app.get("/memories/search/{query}")
    async def search_memories(query: str):
        """Search memories by keyword. Returns {results, total_matches,
        returned, truncated, embedding_failed} — results are capped at 20
        with snippet content. Use GET /memories/{key} for full content.
        On embedding timeout, returns FTS-only results with
        embedding_failed=True instead of failing."""
        return await recall(query, config["db_path"])
    
    @app.get("/service-info")
    def service_info():
        """Report the running process's identity. REST equivalent of the
        memory_service_info MCP tool. Same underlying values, same process."""
        return get_service_info(config["db_path"])
    
    return app
