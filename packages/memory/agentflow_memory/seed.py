import logging
import sqlite3
from pathlib import Path

from .store import store_memory, list_memories, init_db
from .embeddings import embed_documents_batch, chunk_content, vector_to_blob

# Same reasoning as store.py: named logger only, no cwd-relative file handler at
# import time — the service wires the state_dir file handler in server.py.
logger = logging.getLogger("rfd_memory")


async def seed_from_privybot(privybot_db_path: str, target_db_path: str = "memory.db") -> int:
    """
    Reads memory table from PrivyBot DB.
    Inserts each row into RFD_Memory_MCP memories table.
    Sets source='privybot' on all migrated rows.
    Skips rows where key already exists (no overwrite).
    Returns count of rows inserted.
    Logs: total found, inserted, skipped.
    Never raises.
    """
    try:
        # Connect to PrivyBot DB
        privy_conn = sqlite3.connect(privybot_db_path)
        privy_cursor = privy_conn.cursor()
        
        # Read all memories from PrivyBot
        privy_cursor.execute("SELECT key, content, layer FROM memory")
        rows = privy_cursor.fetchall()
        privy_conn.close()
        
        total_found = len(rows)
        inserted = 0
        skipped = 0
        
        # Get existing keys to check for duplicates
        existing_memories = list_memories(db_path=target_db_path)
        existing_keys = {m["key"] for m in existing_memories}
        
        to_insert = []
        for row in rows:
            key, content, layer = row
            
            # Skip if key already exists
            if key in existing_keys:
                skipped += 1
                continue
            
            to_insert.append(row)
        
        for key, content, layer in to_insert:
            await store_memory(
                key=key,
                content=content,
                layer=layer,
                source="privybot",
                db_path=target_db_path
            )
        inserted = len(to_insert)
        
        logger.info(
            "PrivyBot seed: found=%d, inserted=%d, skipped=%d",
            total_found, inserted, skipped
        )
        
        return inserted
        
    except Exception as e:
        logger.warning(f"Failed to seed from PrivyBot: {e}")
        return 0


def backfill_embeddings(db_path: str = "memory.db") -> int:
    """One-time migration: re-embed all existing memories under the new
    nomic-embed-text-v1.5 model and structural chunking scheme. Drops and
    recreates the embeddings table cleanly (dimension change 384→768 makes
    old rows incompatible, not just stale).

    Returns total chunk count produced (expect meaningfully more than the
    memory count, since large entries now produce multiple chunks)."""
    try:
        init_db(db_path)
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()

        # Drop and recreate embeddings table cleanly — old 384-dim vectors
        # are incompatible with the new 768-dim model, not just stale
        cursor.execute("DROP TABLE IF EXISTS embeddings")
        cursor.execute("""
            CREATE TABLE embeddings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key TEXT NOT NULL,
                chunk_index INTEGER NOT NULL,
                chunk_text TEXT NOT NULL,
                vector BLOB NOT NULL,
                FOREIGN KEY(key) REFERENCES memories(key) ON DELETE CASCADE
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_embeddings_key ON embeddings(key)")
        conn.commit()

        # Get all memories
        cursor.execute("SELECT key, content FROM memories")
        rows = cursor.fetchall()

        total_chunks = 0
        for key, content in rows:
            try:
                chunks = chunk_content(content)
                vectors = embed_documents_batch(chunks)
                for idx, (chunk_text, vec) in enumerate(zip(chunks, vectors)):
                    cursor.execute("""
                        INSERT INTO embeddings (key, chunk_index, chunk_text, vector)
                        VALUES (?, ?, ?, ?)
                    """, (key, idx, chunk_text, vector_to_blob(vec)))
                    total_chunks += 1
            except Exception as ee:
                logger.warning(f"Failed to embed '{key}' during backfill: {ee}")

        conn.commit()
        conn.close()

        logger.info("Embedding backfill: %d chunks from %d memories", total_chunks, len(rows))
        return total_chunks

    except Exception as e:
        logger.warning(f"Failed to backfill embeddings: {e}")
        return 0


def import_db(source_path: str, target_db_path: str = "memory.db",
              layer_map: dict[str, str] | None = None) -> dict:
    """Copy memories, memory_audit and embeddings rows out of an old memory DB
    into `target_db_path` (the install's configured store).

    A key that already exists in the target is skipped — import never
    overwrites. Layers may be renamed on the way in via layer_map
    {"old_name": "new_name"}. The source is opened read-only (file: URI,
    mode=ro) and never modified. The FTS index is rebuilt at the end so a
    source DB written before the current triggers still ends fully indexed.

    Returns {memories, skipped, audit, embeddings} row counts; on an unreadable
    source the counts stay zeroed and an "error" key carries the reason.
    """
    counts = {"memories": 0, "skipped": 0, "audit": 0, "embeddings": 0}
    src_path = Path(source_path)
    if not src_path.is_file():
        return {**counts, "error": f"no such file: {source_path}"}
    init_db(target_db_path)
    uri = src_path.resolve().as_uri() + "?mode=ro"
    try:
        src = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        return {**counts, "error": f"cannot open {source_path} read-only: {exc}"}
    tgt = sqlite3.connect(target_db_path)
    try:
        try:
            rows = src.execute(
                "SELECT key, content, layer, source, created_at, updated_at "
                "FROM memories").fetchall()
        except sqlite3.OperationalError as exc:
            return {**counts, "error": f"{source_path} is not a memory DB: {exc}"}
        existing = {r[0] for r in tgt.execute("SELECT key FROM memories")}
        layer_map = layer_map or {}
        inserted: list[str] = []
        for key, content, layer, source, created_at, updated_at in rows:
            if key in existing:
                counts["skipped"] += 1
                continue
            tgt.execute(
                "INSERT INTO memories (key, content, layer, source, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (key, content, layer_map.get(layer, layer), source, created_at, updated_at))
            inserted.append(key)
            counts["memories"] += 1
        if inserted:
            marks = ",".join("?" * len(inserted))
            try:
                audit_rows = src.execute(
                    f"SELECT key, content, layer, source, action, recorded_at "
                    f"FROM memory_audit WHERE key IN ({marks})", inserted).fetchall()
            except sqlite3.OperationalError:
                audit_rows = []        # an older DB may predate the audit table
            for key, content, layer, source, action, recorded_at in audit_rows:
                tgt.execute(
                    "INSERT INTO memory_audit (key, content, layer, source, action, recorded_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (key, content, layer_map.get(layer, layer), source, action, recorded_at))
                counts["audit"] += 1
            try:
                emb_rows = src.execute(
                    f"SELECT key, chunk_index, chunk_text, vector "
                    f"FROM embeddings WHERE key IN ({marks})", inserted).fetchall()
            except sqlite3.OperationalError:
                emb_rows = []          # an older DB may predate the embeddings table
            for row in emb_rows:
                tgt.execute(
                    "INSERT INTO embeddings (key, chunk_index, chunk_text, vector) "
                    "VALUES (?, ?, ?, ?)", row)
                counts["embeddings"] += 1
        # init_db ran a rebuild before the inserts; run it again so the imported
        # rows are indexed even if the source's own FTS table was stale.
        tgt.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
        tgt.commit()
    finally:
        src.close()
        tgt.close()
    logger.info("Import %s -> %s: %s", source_path, target_db_path, counts)
    return counts
