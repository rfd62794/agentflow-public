import asyncio
import logging
import sqlite3
from datetime import datetime, timezone
from typing import Optional
from .embeddings import (
    embed_query, embed_documents_batch, chunk_content,
    embed_query_async, embed_documents_batch_async,
    EmbeddingTimeoutError, EmbeddingCacheIncompleteError,
    vector_to_blob, blob_to_vector, cosine_similarity,
    embeddings_available,
)

# A named logger, not setup_logger("logs/memory.log"): a cwd-relative file handler
# at import time writes wherever the process happened to be launched from. The
# service attaches the real file handler under the install's state_dir (server.py);
# library-style callers (tests, importers) get logging's normal behaviour.
logger = logging.getLogger("rfd_memory")


def _sanitize_fts_query(query: str) -> str:
    """Escape FTS5 special characters so a raw user query never causes a syntax error."""
    special = '"*-^():'  
    sanitized = query
    for ch in special:
        sanitized = sanitized.replace(ch, " ")
    return " ".join(sanitized.split())


def init_db(db_path: str = "memory.db") -> None:
    """Initialize the memories table, FTS5 virtual table, sync triggers, and backfill."""
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS memories (
                key TEXT PRIMARY KEY,
                content TEXT NOT NULL,
                layer TEXT NOT NULL,
                scope TEXT NOT NULL DEFAULT 'personal',
                source TEXT DEFAULT 'manual',
                created_at TEXT,
                updated_at TEXT
            )
        """)
        try:
            cursor.execute(
                "ALTER TABLE memories ADD COLUMN scope TEXT NOT NULL DEFAULT 'personal'"
            )
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e).lower():
                raise  # a real schema error, not "column already exists" - let it
                       # fall through to init_db's own outer except and get logged
                       # there, same as any other init_db failure today.
            # column already exists: either a fresh DB (CREATE TABLE above already
            # added it) or an already-migrated one.
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS memory_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key TEXT NOT NULL,
                content TEXT NOT NULL,
                layer TEXT NOT NULL,
                source TEXT,
                action TEXT NOT NULL CHECK(action IN ('store', 'forget')),
                recorded_at TEXT NOT NULL
            )
        """)
        cursor.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                key, content, layer,
                content='memories', content_rowid='rowid'
            )
        """)
        cursor.execute("""
            CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
                INSERT INTO memories_fts(rowid, key, content, layer)
                VALUES (new.rowid, new.key, new.content, new.layer);
            END
        """)
        cursor.execute("""
            CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
                INSERT INTO memories_fts(memories_fts, rowid, key, content, layer)
                VALUES ('delete', old.rowid, old.key, old.content, old.layer);
            END
        """)
        cursor.execute("""
            CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
                INSERT INTO memories_fts(memories_fts, rowid, key, content, layer)
                VALUES ('delete', old.rowid, old.key, old.content, old.layer);
                INSERT INTO memories_fts(rowid, key, content, layer)
                VALUES (new.rowid, new.key, new.content, new.layer);
            END
        """)
        cursor.execute("""
            INSERT INTO memories_fts(memories_fts) VALUES ('rebuild')
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS embeddings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key TEXT NOT NULL,
                chunk_index INTEGER NOT NULL,
                chunk_text TEXT NOT NULL,
                vector BLOB NOT NULL,
                FOREIGN KEY(key) REFERENCES memories(key) ON DELETE CASCADE
            )
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_embeddings_key ON embeddings(key)
        """)
        cursor.execute("""
            CREATE TRIGGER IF NOT EXISTS embeddings_ad AFTER DELETE ON memories BEGIN
                DELETE FROM embeddings WHERE key = old.key;
            END
        """)
        conn.commit()
        conn.close()
    except Exception as e:
        logger.warning(f"Failed to initialize database: {e}")


def _scope_allowed(scope: str, hold: Optional[list[str]]) -> bool:
    """hold=None means no policy is configured for this call - everything passes.
    This keeps every existing caller (none of which pass `hold` yet) working
    unchanged; a later directive wires a real `hold` list in from service_config()."""
    if hold is None:
        return True
    return scope in hold


async def store_memory(
    key: str,
    content: str,
    layer: str,
    source: str = "manual",
    db_path: str = "memory.db",
    *,
    scope: Optional[str] = None,
    hold: Optional[list[str]] = None,
) -> None:
    """Upsert. Updates updated_at if key exists. Never raises except on
    embedding timeout (EmbeddingTimeoutError), which is distinct from a
    normal failure.

    scope: None (the default) means "don't change the scope". On a brand
    new row this resolves to "personal"; on an update to an existing row,
    the row's current scope is kept unchanged. Pass scope="team" (etc.)
    explicitly to set or change it. This is deliberate: an update that
    doesn't mention scope must not silently move a "shared" row back to
    "personal".

    hold: when not None, the write is refused (no row is written) if the
    resolved scope is not in this list. A refusal returns (False, reason)
    instead of raising - the same "never raises, logs and returns" shape
    used elsewhere in this module (e.g. embedding failures).
    """
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()
        now = datetime.now(timezone.utc).isoformat()

        # Check if key exists
        cursor.execute("SELECT content, layer, source, created_at, scope FROM memories WHERE key = ?", (key,))
        existing = cursor.fetchone()

        if existing:
            old_content, old_layer, old_source, created_at, old_scope = existing
            effective_scope = scope if scope is not None else old_scope
        else:
            effective_scope = scope if scope is not None else "personal"

        if not _scope_allowed(effective_scope, hold):
            reason = f"scope '{effective_scope}' not in hold list {hold}"
            logger.warning(f"Refused to store memory '{key}': {reason}")
            conn.close()
            return (False, reason)

        if existing:
            cursor.execute("""
                INSERT INTO memory_audit (key, content, layer, source, action, recorded_at)
                VALUES (?, ?, ?, ?, 'store', ?)
            """, (key, old_content, old_layer, old_source, now))
            cursor.execute("""
                UPDATE memories
                SET content = ?, layer = ?, scope = ?, source = ?, updated_at = ?
                WHERE key = ?
            """, (content, layer, effective_scope, source, now, key))
        else:
            created_at = now
            cursor.execute("""
                INSERT INTO memories (key, content, layer, scope, source, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (key, content, layer, effective_scope, source, created_at, now))

        # Auto-generate and upsert chunked embeddings for the final content.
        # The chunk+embed pipeline touches the model (tokenizer + encoder),
        # so it runs in a thread executor with a real timeout to prevent
        # indefinite hangs on cold model loads. Skipped entirely when the
        # optional `embeddings` extra is absent: the row and the FTS index
        # are already written, and recall falls back to keyword search.
        if embeddings_available():
            try:
                def _sync_chunk_and_embed():
                    chunks = chunk_content(content)
                    vectors = embed_documents_batch(chunks)
                    return chunks, vectors

                loop = asyncio.get_event_loop()
                chunks, vectors = await asyncio.wait_for(
                    loop.run_in_executor(None, _sync_chunk_and_embed),
                    timeout=30.0,
                )
                # Delete any existing chunk rows for this key first
                cursor.execute("DELETE FROM embeddings WHERE key = ?", (key,))
                for idx, (chunk_text, vec) in enumerate(zip(chunks, vectors)):
                    cursor.execute("""
                        INSERT INTO embeddings (key, chunk_index, chunk_text, vector)
                        VALUES (?, ?, ?, ?)
                    """, (key, idx, chunk_text, vector_to_blob(vec)))
            except asyncio.TimeoutError:
                conn.commit()
                conn.close()
                raise EmbeddingTimeoutError(
                    "Embedding generation did not complete within 30s"
                )
            except EmbeddingTimeoutError:
                conn.commit()
                conn.close()
                raise
            except Exception as ee:
                logger.warning(f"Failed to generate embeddings for '{key}': {ee}")

        conn.commit()
        conn.close()
    except EmbeddingTimeoutError:
        raise
    except Exception as e:
        logger.warning(f"Failed to store memory '{key}': {e}")


async def append_memory(
    key: str,
    addition: str,
    layer: str,
    source: str = "manual",
    separator: str = "\n\n---\n\n",
    db_path: str = "memory.db",
    *,
    scope: Optional[str] = None,
    hold: Optional[list[str]] = None,
) -> dict:
    """Safe read-modify-write. If key exists, concatenates existing content +
    separator + addition and stores the merged result — existing content is
    never dropped. If key doesn't exist, behaves like a fresh store with
    `addition` as the initial content. Returns {created: bool, old_length: int,
    new_length: int} so the caller can confirm nothing was lost.

    scope/hold: passed straight through to store_memory - see its docstring.
    scope=None (the default) keeps an existing row's scope unchanged and
    resolves to "personal" only for a brand new row. If the underlying write
    is refused (hold configured and scope not in it), no fake success dict is
    returned - instead {created: False, ..., refused: True, reason: str}."""
    existing = get_memory(key, db_path)
    if existing:
        merged = existing["content"] + separator + addition
        old_length = len(existing["content"])
    else:
        merged = addition
        old_length = 0
    result = await store_memory(key, merged, layer, source, db_path, scope=scope, hold=hold)
    if isinstance(result, tuple):
        return {"created": False, "old_length": old_length, "new_length": len(merged),
                "refused": True, "reason": result[1]}
    return {
        "created": existing is None,
        "old_length": old_length,
        "new_length": len(merged)
    }


def get_memory(key: str, db_path: str = "memory.db") -> Optional[dict]:
    """Returns {key, content, layer, scope, source, created_at, updated_at} or None."""
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()
        cursor.execute("""
            SELECT key, content, layer, scope, source, created_at, updated_at
            FROM memories WHERE key = ?
        """, (key,))
        row = cursor.fetchone()
        conn.close()

        if row:
            return {
                "key": row[0],
                "content": row[1],
                "layer": row[2],
                "scope": row[3],
                "source": row[4],
                "created_at": row[5],
                "updated_at": row[6]
            }
        return None
    except Exception as e:
        logger.warning(f"Failed to get memory '{key}': {e}")
        return None


def forget_memory(key: str, db_path: str = "memory.db") -> bool:
    """Delete by key. Returns True if deleted, False if not found. Never raises."""
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()
        cursor.execute("SELECT key FROM memories WHERE key = ?", (key,))
        exists = cursor.fetchone()
        
        if exists:
            cursor.execute("SELECT content, layer, source FROM memories WHERE key = ?", (key,))
            old_content, old_layer, old_source = cursor.fetchone()
            cursor.execute("""
                INSERT INTO memory_audit (key, content, layer, source, action, recorded_at)
                VALUES (?, ?, ?, ?, 'forget', ?)
            """, (key, old_content, old_layer, old_source, datetime.now(timezone.utc).isoformat()))
            cursor.execute("DELETE FROM memories WHERE key = ?", (key,))
            conn.commit()
            conn.close()
            return True
        conn.close()
        return False
    except Exception as e:
        logger.warning(f"Failed to forget memory '{key}': {e}")
        return False


async def recall(
    query: str,
    db_path: str = "memory.db",
    threshold: float = 0.42,
    max_results: int = 20,
    snippet_chars: int = 500,
) -> dict:
    """Hybrid search: FTS5/BM25 for exact-term matches, embedding cosine
    similarity for conceptual matches.

    Returns a dict: {results, total_matches, returned, truncated, embedding_failed, mode}.
    - results: list of matched entries, sorted by confidence descending,
      capped at max_results. Each entry's content is truncated to
      snippet_chars; use get_memory(key) to fetch full content.
    - total_matches: how many entries cleared the threshold (before capping).
    - returned: how many entries are in results (<= max_results).
    - truncated: True if total_matches > returned.
    - embedding_failed: True if the embedding path timed out or errored.
      When True, results contain only FTS5/BM25 keyword matches — conceptual
      matches from the embedding path are missing. Callers may want to retry
      later for full hybrid results, but the FTS-only results are still valid
      and useful.
    - mode: "embeddings" when the optional extra ran the conceptual pass,
      "fts" when only FTS5/BM25 ran (extra absent). Never silent: a caller
      can always tell which recall mode produced the result.

    An empty results list is a real, valid, honest 'not found'.

    No longer raises EmbeddingTimeoutError — on embedding timeout, returns
    FTS-only results with embedding_failed=True. This ensures keyword search
    always works even when the embedding model is cold (common in stdio mode
    where the process starts fresh each call).

    threshold=0.42 is empirically tuned for nomic-embed-text-v1.5: genuine
    matches score 0.59-0.89, unrelated pairs score 0.34-0.40. Not a final
    tuned value — needs real-world tuning once live with full 213-memory store.

    max_results and snippet_chars bound the response size so memory_recall
    never exceeds the MCP transport's 1MB limit, regardless of how broadly
    the FTS5 OR-join matches or how large individual entries are.
    """
    # The embedding path only runs when the optional extra is installed; otherwise
    # recall is FTS5/BM25-only and says so via mode="fts" - never a silent fallback.
    mode = "embeddings" if embeddings_available() else "fts"
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()

        results_by_key: dict[str, dict] = {}
        embedding_failed = False

        # --- 1. FTS5 / BM25 path (exact-term matches) ---
        fts_query = _sanitize_fts_query(query)
        if fts_query:
            fts_terms = " OR ".join(fts_query.split())
            try:
                cursor.execute("""
                    SELECT m.key, m.content, m.layer, m.source, m.created_at, m.updated_at,
                           bm25(memories_fts) AS score
                    FROM memories_fts f
                    JOIN memories m ON m.rowid = f.rowid
                    WHERE memories_fts MATCH ?
                    ORDER BY score
                """, (fts_terms,))
                fts_rows = cursor.fetchall()
            except sqlite3.OperationalError:
                words = [w for w in fts_query.split() if w]
                conditions = " OR ".join(
                    ["(LOWER(key) LIKE LOWER(?) OR LOWER(content) LIKE LOWER(?))" for _ in words]
                )
                params = [p for w in words for p in (f"%{w}%", f"%{w}%")]
                cursor.execute(
                    f"SELECT key, content, layer, source, created_at, updated_at, -1.0 FROM memories WHERE {conditions}",
                    params
                )
                fts_rows = cursor.fetchall()

            for row in fts_rows:
                key = row[0]
                bm25_score = row[6]
                # Normalize BM25 (negative, more negative = more relevant) to 0-1.
                # FTS matches are real keyword hits — give them a floor of 0.5
                # so they always clear the 0.35 threshold. The threshold is
                # primarily for the embedding path (conceptual matches).
                if bm25_score is not None and bm25_score < 0:
                    fts_conf = max(0.5, abs(bm25_score) / (1 + abs(bm25_score)))
                else:
                    fts_conf = 0.5  # LIKE fallback — real match, unknown strength
                results_by_key[key] = {
                    "key": row[0],
                    "content": row[1],
                    "layer": row[2],
                    "source": row[3],
                    "created_at": row[4],
                    "updated_at": row[5],
                    "confidence": fts_conf,
                }

        # --- 2. Embedding cosine similarity path (conceptual matches) ---
        # Max-pool across chunks: a document is relevant if any one chunk
        # is relevant, not by averaging across unrelated sections.
        # Uses async wrapper with 30s timeout — on timeout, raises
        # EmbeddingTimeoutError (distinct from honest empty result).
        # Skipped in mode "fts" — the extra is not installed.
        if mode == "embeddings":
            try:
                query_vec = await embed_query_async(query)
                cursor.execute("""
                    SELECT e.key, e.vector, m.content, m.layer, m.source, m.created_at, m.updated_at
                    FROM embeddings e
                    JOIN memories m ON m.key = e.key
                """)
                emb_rows = cursor.fetchall()
                # Group chunk similarities by key, take max
                chunk_sims_by_key: dict[str, float] = {}
                for row in emb_rows:
                    key = row[0]
                    stored_vec = blob_to_vector(row[1])
                    sim = cosine_similarity(query_vec, stored_vec)
                    if key not in chunk_sims_by_key or sim > chunk_sims_by_key[key]:
                        chunk_sims_by_key[key] = sim

                for key, max_sim in chunk_sims_by_key.items():
                    if key in results_by_key:
                        # Merge: take max of FTS confidence and best chunk similarity
                        results_by_key[key]["confidence"] = max(
                            results_by_key[key]["confidence"], max_sim
                        )
                    else:
                        # Need the memory metadata — fetch from the first row for this key
                        # (we already have it in emb_rows, but let's get it cleanly)
                        cursor.execute("""
                            SELECT content, layer, source, created_at, updated_at
                            FROM memories WHERE key = ?
                        """, (key,))
                        mrow = cursor.fetchone()
                        if mrow:
                            results_by_key[key] = {
                                "key": key,
                                "content": mrow[0],
                                "layer": mrow[1],
                                "source": mrow[2],
                                "created_at": mrow[3],
                                "updated_at": mrow[4],
                                "confidence": max_sim,
                            }
            except (EmbeddingTimeoutError, EmbeddingCacheIncompleteError):
                logger.warning(f"Embedding search unavailable for query '{query}' — returning FTS-only results")
                embedding_failed = True
            except Exception as ee:
                logger.warning(f"Embedding search failed for query '{query}': {ee}")
                embedding_failed = True

        conn.close()

        # --- 3. Filter by threshold, sort by confidence descending ---
        filtered = [r for r in results_by_key.values() if r["confidence"] >= threshold]
        filtered.sort(key=lambda r: r["confidence"], reverse=True)

        total_matches = len(filtered)

        # --- 4. Cap to max_results (bounds response size) ---
        capped = filtered[:max_results]

        # --- 5. Truncate content to snippet (bounds per-entry size) ---
        # Caller can fetch full content via get_memory(key).
        for entry in capped:
            full = entry["content"]
            entry["content_length"] = len(full)
            if len(full) > snippet_chars:
                entry["content"] = full[:snippet_chars] + " [...truncated]"
                entry["content_truncated"] = True
            else:
                entry["content_truncated"] = False

        return {
            "results": capped,
            "total_matches": total_matches,
            "returned": len(capped),
            "truncated": total_matches > len(capped),
            "embedding_failed": embedding_failed,
            "mode": mode,
        }
    except Exception as e:
        logger.warning(f"Failed to recall memories with query '{query}': {e}")
        return {"results": [], "total_matches": 0, "returned": 0, "truncated": False,
                "embedding_failed": True, "mode": mode}


def list_memories(layer: Optional[str] = None, db_path: str = "memory.db") -> list[dict]:
    """All memories, optionally filtered by layer. Sorted by layer then key."""
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()
        
        if layer:
            cursor.execute("""
                SELECT key, content, layer, source, created_at, updated_at
                FROM memories WHERE layer = ?
                ORDER BY layer, key
            """, (layer,))
        else:
            cursor.execute("""
                SELECT key, content, layer, source, created_at, updated_at
                FROM memories
                ORDER BY layer, key
            """)
        
        rows = cursor.fetchall()
        conn.close()
        
        return [
            {
                "key": row[0],
                "content": row[1],
                "layer": row[2],
                "source": row[3],
                "created_at": row[4],
                "updated_at": row[5]
            }
            for row in rows
        ]
    except Exception as e:
        logger.warning(f"Failed to list memories: {e}")
        return []


def get_history(key: str, db_path: str = "memory.db") -> list[dict]:
    """Returns prior values for a key, oldest to newest, before they were
    overwritten or deleted. Empty list if key has no audit history."""
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()
        cursor.execute("""
            SELECT key, content, layer, source, action, recorded_at
            FROM memory_audit WHERE key = ?
            ORDER BY recorded_at ASC
        """, (key,))
        rows = cursor.fetchall()
        conn.close()
        return [
            {"key": r[0], "content": r[1], "layer": r[2], "source": r[3],
             "action": r[4], "recorded_at": r[5]}
            for r in rows
        ]
    except Exception as e:
        logger.warning(f"Failed to get history for '{key}': {e}")
        return []


def get_layers(db_path: str = "memory.db") -> list[str]:
    """Returns distinct layer values present in DB."""
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()
        cursor.execute("SELECT DISTINCT layer FROM memories ORDER BY layer")
        rows = cursor.fetchall()
        conn.close()
        
        return [row[0] for row in rows]
    except Exception as e:
        logger.warning(f"Failed to get layers: {e}")
        return []
