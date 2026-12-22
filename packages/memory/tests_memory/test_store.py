import os
import sqlite3
import pytest
from datetime import datetime, timezone
from agentflow_memory.store import (
    init_db,
    store_memory,
    append_memory,
    get_memory,
    forget_memory,
    recall,
    list_memories,
    get_layers,
    get_history
)
from agentflow_memory.embeddings import embeddings_available

pytestmark = pytest.mark.anyio


@pytest.fixture
def test_db(tmp_path):
    """Create a temporary test database."""
    db_path = str(tmp_path / "test.db")
    init_db(db_path)
    return db_path


def test_init_creates_table(test_db):
    """init_db() creates memories table"""
    conn = sqlite3.connect(test_db)
    cursor = conn.cursor()
    cursor.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='memories'"
    )
    result = cursor.fetchone()
    conn.close()
    assert result is not None
    assert result[0] == "memories"


async def test_store_creates_memory(test_db):
    """New key → row inserted"""
    await store_memory("test_key", "test content", "personal", db_path=test_db)
    memory = get_memory("test_key", test_db)
    assert memory is not None
    assert memory["key"] == "test_key"
    assert memory["content"] == "test content"
    assert memory["layer"] == "personal"


async def test_store_updates_existing(test_db):
    """Same key → content updated, created_at preserved"""
    await store_memory("test_key", "original content", "personal", db_path=test_db)
    original = get_memory("test_key", test_db)
    original_created = original["created_at"]

    # Without the embeddings extra, two stores can land on the same
    # ~15.6ms Windows timer tick — the original suite always had a model
    # call between them. Sleep past one tick so updated_at differs.
    import asyncio
    await asyncio.sleep(0.05)
    await store_memory("test_key", "updated content", "business", db_path=test_db)
    updated = get_memory("test_key", test_db)
    
    assert updated["content"] == "updated content"
    assert updated["layer"] == "business"
    assert updated["created_at"] == original_created
    assert updated["updated_at"] != original_created


async def test_store_never_raises():
    """Bad DB path → logs warning, no raise"""
    # This should not raise an exception
    await store_memory("test", "content", "personal", db_path="/invalid/path/test.db")
    # If we get here, the test passes


async def test_get_memory_returns_dict(test_db):
    """Known key → dict with all fields"""
    await store_memory("test_key", "test content", "personal", "manual", test_db)
    memory = get_memory("test_key", test_db)
    assert memory is not None
    assert "key" in memory
    assert "content" in memory
    assert "layer" in memory
    assert "source" in memory
    assert "created_at" in memory
    assert "updated_at" in memory


def test_get_memory_returns_none(test_db):
    """Unknown key → None"""
    memory = get_memory("unknown_key", test_db)
    assert memory is None


async def test_forget_returns_true(test_db):
    """Existing key → True"""
    await store_memory("test_key", "test content", "personal", db_path=test_db)
    result = forget_memory("test_key", test_db)
    assert result is True
    assert get_memory("test_key", test_db) is None


def test_forget_returns_false(test_db):
    """Unknown key → False"""
    result = forget_memory("unknown_key", test_db)
    assert result is False


async def test_recall_finds_keyword(test_db):
    """Query matches content substring"""
    await store_memory("key1", "the quick brown fox", "personal", db_path=test_db)
    await store_memory("key2", "lazy dog jumps", "business", db_path=test_db)

    resp = await recall("quick", test_db)
    results = resp["results"]
    assert len(results) == 1
    assert results[0]["key"] == "key1"


async def test_recall_case_insensitive(test_db):
    """Uppercase query finds lowercase content"""
    await store_memory("test_key", "lowercase content", "personal", db_path=test_db)
    resp = await recall("LOWERCASE", test_db)
    results = resp["results"]
    assert len(results) == 1
    assert results[0]["key"] == "test_key"


async def test_list_all(test_db):
    """No filter → all rows"""
    await store_memory("key1", "content1", "personal", db_path=test_db)
    await store_memory("key2", "content2", "business", db_path=test_db)
    
    results = list_memories(db_path=test_db)
    assert len(results) == 2


async def test_list_by_layer(test_db):
    """Layer filter → only matching rows"""
    await store_memory("key1", "content1", "personal", db_path=test_db)
    await store_memory("key2", "content2", "business", db_path=test_db)
    await store_memory("key3", "content3", "personal", db_path=test_db)
    
    results = list_memories(layer="personal", db_path=test_db)
    assert len(results) == 2
    for r in results:
        assert r["layer"] == "personal"


def test_audit_table_created(test_db):
    """init_db() creates memory_audit table"""
    conn = sqlite3.connect(test_db)
    cursor = conn.cursor()
    cursor.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='memory_audit'"
    )
    result = cursor.fetchone()
    conn.close()
    assert result is not None
    assert result[0] == "memory_audit"


async def test_store_fresh_insert_no_audit(test_db):
    """New key → get_history() returns []"""
    await store_memory("fresh_key", "first content", "personal", db_path=test_db)
    history = get_history("fresh_key", test_db)
    assert history == []


async def test_store_overwrite_writes_audit(test_db):
    """Store, then overwrite → get_history() returns 1 entry with original content"""
    await store_memory("key1", "original", "personal", "claude", test_db)
    await store_memory("key1", "updated", "business", "manual", test_db)
    history = get_history("key1", test_db)
    assert len(history) == 1
    assert history[0]["content"] == "original"
    assert history[0]["layer"] == "personal"
    assert history[0]["source"] == "claude"
    assert history[0]["action"] == "store"


async def test_store_multiple_overwrites_ordered(test_db):
    """Three sequential overwrites → get_history() returns 2 entries, oldest first"""
    await store_memory("key2", "v1", "personal", db_path=test_db)
    await store_memory("key2", "v2", "business", db_path=test_db)
    await store_memory("key2", "v3", "technical", db_path=test_db)
    history = get_history("key2", test_db)
    assert len(history) == 2
    assert history[0]["content"] == "v1"
    assert history[1]["content"] == "v2"


async def test_forget_writes_audit(test_db):
    """Store, then forget → get_history() returns 1 entry with deleted content"""
    await store_memory("key3", "to be deleted", "personal", "claude", test_db)
    forget_memory("key3", test_db)
    history = get_history("key3", test_db)
    assert len(history) == 1
    assert history[0]["content"] == "to be deleted"
    assert history[0]["action"] == "forget"


def test_history_empty_unknown_key(test_db):
    """Unknown key → get_history() returns []"""
    history = get_history("nonexistent_key", test_db)
    assert history == []


async def test_append_memory_creates_new_key(test_db):
    """append_memory() on a non-existent key creates it with the addition as content"""
    result = await append_memory("new_append_key", "fresh addition", "technical", db_path=test_db)
    memory = get_memory("new_append_key", test_db)
    assert result["created"] is True
    assert result["old_length"] == 0
    assert result["new_length"] == len("fresh addition")
    assert memory is not None
    assert memory["content"] == "fresh addition"


async def test_append_memory_preserves_existing_content(test_db):
    """append_memory() on an existing key keeps original content and appends the addition"""
    original = "original content that must survive"
    addition = "new appended content"
    await store_memory("append_key", original, "personal", db_path=test_db)
    result = await append_memory("append_key", addition, "personal", db_path=test_db)
    memory = get_memory("append_key", test_db)
    assert result["created"] is False
    assert result["old_length"] == len(original)
    assert result["new_length"] == len(memory["content"])
    assert original in memory["content"]
    assert addition in memory["content"]
    assert "---" in memory["content"]


async def test_append_memory_return_matches_stored_length(test_db):
    """The new_length returned by append_memory() matches get_memory() content length"""
    await append_memory("length_check", "some content", "business", db_path=test_db)
    result = await append_memory("length_check", "more content", "business", db_path=test_db)
    memory = get_memory("length_check", test_db)
    assert result["new_length"] == len(memory["content"])


# ---------------------------------------------------------------------------
# Phase 1 — Tokenized keyword recall tests
# ---------------------------------------------------------------------------

async def test_recall_matches_any_query_word(test_db):
    """Multi-word query returns a memory that contains only some of the words"""
    await store_memory("partial_match", "Windows-MCP extension venv info", "technical", db_path=test_db)
    await store_memory("no_match", "completely unrelated entry", "personal", db_path=test_db)
    resp = await recall("machine hostname WORKSTATION", test_db)
    assert len(resp["results"]) == 0
    resp2 = await recall("Windows extension", test_db)
    keys = [r["key"] for r in resp2["results"]]
    assert "partial_match" in keys


async def test_recall_exact_phrase_still_matches(test_db):
    """Regression — a single-word (exact-substring) query still works after the rewrite"""
    await store_memory("exact_key", "the quick brown fox", "personal", db_path=test_db)
    resp = await recall("quick", test_db)
    results = resp["results"]
    assert len(results) == 1
    assert results[0]["key"] == "exact_key"


async def test_recall_ranks_by_match_count(test_db):
    """Memory matching more query words should rank above one matching fewer"""
    await store_memory("high_match", "devbox workshop windows machine hostname", "technical", db_path=test_db)
    await store_memory("low_match", "devbox something else entirely", "technical", db_path=test_db)
    resp = await recall("devbox workshop windows machine", test_db)
    results = resp["results"]
    keys = [r["key"] for r in results]
    assert "high_match" in keys
    assert "low_match" in keys
    assert keys.index("high_match") < keys.index("low_match")


async def test_recall_reproduces_the_original_bug_query(test_db):
    """The literal query that returned nothing must now return the relevant entry.
    Stores a memory matching some of the original query words and verifies recall finds it."""
    await store_memory(
        "machine_hostname",
        "machine hostname Devbox WORKSTATION Windows-MCP environment configuration",
        "technical",
        db_path=test_db
    )
    resp = await recall("machine hostname Devbox WORKSTATION Windows-MCP", test_db)
    results = resp["results"]
    assert len(results) >= 1
    keys = [r["key"] for r in results]
    assert "machine_hostname" in keys


# ---------------------------------------------------------------------------
# Phase 2 — FTS5 infrastructure tests
# ---------------------------------------------------------------------------

def test_fts5_table_created_on_init(test_db):
    """memories_fts virtual table exists after init_db()"""
    conn = sqlite3.connect(test_db)
    cursor = conn.cursor()
    cursor.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='memories_fts'"
    )
    result = cursor.fetchone()
    conn.close()
    assert result is not None
    assert result[0] == "memories_fts"


async def test_fts5_backfills_existing_rows(test_db):
    """init_db() against a DB with pre-existing rows — all rows searchable after rebuild"""
    conn = sqlite3.connect(test_db)
    cursor = conn.cursor()
    now = datetime.now(timezone.utc).isoformat()
    cursor.execute(
        "INSERT INTO memories (key, content, layer, source, created_at, updated_at) VALUES (?,?,?,?,?,?)",
        ("preexist_key", "preexisting content for backfill test", "personal", "manual", now, now)
    )
    conn.commit()
    conn.close()
    init_db(test_db)
    resp = await recall("preexisting backfill", test_db)
    keys = [r["key"] for r in resp["results"]]
    assert "preexist_key" in keys


async def test_fts5_stays_in_sync_on_store(test_db):
    """A new store_memory() call is immediately findable via FTS recall"""
    await store_memory("fts_sync_store", "fts synchronization verification content", "technical", db_path=test_db)
    resp = await recall("synchronization verification", test_db)
    keys = [r["key"] for r in resp["results"]]
    assert "fts_sync_store" in keys


async def test_fts5_stays_in_sync_on_forget(test_db):
    """Deleted memory no longer appears in FTS results"""
    await store_memory("fts_sync_delete", "unique phrase xyzzy plugh zork", "personal", db_path=test_db)
    before = await recall("xyzzy plugh zork", test_db)
    assert any(r["key"] == "fts_sync_delete" for r in before["results"])
    forget_memory("fts_sync_delete", test_db)
    after = await recall("xyzzy plugh zork", test_db)
    assert not any(r["key"] == "fts_sync_delete" for r in after["results"])


async def test_fts5_handles_special_characters_without_crashing(test_db):
    """Queries with FTS5 special characters must not raise or return an error"""
    await store_memory("special_char_key", "some normal content", "personal", db_path=test_db)
    for bad_query in ['"quoted"', 'star*match', 'hyphen-word', '(parenthesis)', 'colon:term', '"*-(^):']:
        resp = await recall(bad_query, test_db)
        assert isinstance(resp, dict)
        assert "results" in resp


async def test_fts5_bm25_ranking_orders_by_relevance(test_db):
    """More relevant match (more query words present) ranks before less relevant match"""
    await store_memory(
        "very_relevant",
        "alpha beta gamma delta epsilon zeta",
        "technical",
        db_path=test_db
    )
    await store_memory(
        "less_relevant",
        "alpha something something something something something",
        "technical",
        db_path=test_db
    )
    resp = await recall("alpha beta gamma delta epsilon zeta", test_db)
    results = resp["results"]
    keys = [r["key"] for r in results]
    assert "very_relevant" in keys
    assert "less_relevant" in keys
    assert keys.index("very_relevant") < keys.index("less_relevant")


# ---------------------------------------------------------------------------
# Phase 3 — Hybrid recall (FTS5 + vector embeddings) tests
# ---------------------------------------------------------------------------

async def test_store_memory_generates_embedding(test_db, fake_embedder):
    """A real store call produces a real row in the embeddings table"""
    await store_memory("embed_key", "content for embedding test", "personal", db_path=test_db)
    conn = sqlite3.connect(test_db)
    cursor = conn.cursor()
    cursor.execute("SELECT key, chunk_index, chunk_text, vector FROM embeddings WHERE key = ?", ("embed_key",))
    rows = cursor.fetchall()
    conn.close()
    assert len(rows) >= 1
    for row in rows:
        assert row[0] == "embed_key"
        assert len(row[3]) > 0  # non-empty BLOB


def test_backfill_embeds_all_existing_memories(tmp_path, fake_embedder):
    """Real chunk count matches or exceeds the real pre-migration memory count
    (each memory produces at least 1 chunk, large ones produce more)."""
    from agentflow_memory.seed import backfill_embeddings
    db_path = str(tmp_path / "backfill.db")
    init_db(db_path)
    # Insert memories directly via SQL (bypassing store_memory to skip auto-embed)
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    now = datetime.now(timezone.utc).isoformat()
    for i in range(5):
        cursor.execute(
            "INSERT INTO memories (key, content, layer, source, created_at, updated_at) VALUES (?,?,?,?,?,?)",
            (f"bf_key_{i}", f"backfill content {i}", "personal", "manual", now, now)
        )
    conn.commit()
    conn.close()

    # Verify no embeddings exist yet
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM embeddings")
    assert cursor.fetchone()[0] == 0
    conn.close()

    # Run backfill — returns total chunk count, should be >= 5
    count = backfill_embeddings(db_path)
    assert count >= 5, f"Backfill should produce at least 5 chunks (1 per memory), got {count}"

    # Verify chunk rows exist with correct schema
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM embeddings")
    row_count = cursor.fetchone()[0]
    assert row_count >= 5
    # Verify each key has at least one chunk
    cursor.execute("SELECT DISTINCT key FROM embeddings")
    keys = {row[0] for row in cursor.fetchall()}
    assert len(keys) == 5
    conn.close()


async def test_recall_exact_key_fragment_still_works(test_db):
    """A query matching real existing FTS5 behavior still returns the right result (no regression)"""
    await store_memory("exact_frag", "the quick brown fox jumps", "personal", db_path=test_db)
    resp = await recall("quick brown", test_db)
    keys = [r["key"] for r in resp["results"]]
    assert "exact_frag" in keys


async def test_recall_conceptual_query_finds_related_content(test_db, fake_embedder):
    """A query with no keyword overlap finds a memory via the embedding path
    alone. The fake embedder is a bag of words — it cannot paraphrase — so the
    vector index is isolated by embedding the technical content into the
    embeddings row while the FTS-visible memory content shares no query
    tokens. The returned confidence must equal the fake cosine similarity,
    proving the score came from the vector merge."""
    import agentflow_memory.embeddings as emb
    await store_memory("python_project", "cellared reserve bottles rest quietly", "technical", db_path=test_db)
    # Replace the store-generated embedding with the vector for the technical
    # content the memory conceptually covers.
    doc_vec = emb.embed_document("Building a web application with Flask and SQLAlchemy ORM")
    conn = sqlite3.connect(test_db)
    conn.execute("DELETE FROM embeddings WHERE key = ?", ("python_project",))
    conn.execute(
        "INSERT INTO embeddings (key, chunk_index, chunk_text, vector) VALUES (?, 0, ?, ?)",
        ("python_project", "web application flask sqlalchemy orm", emb.vector_to_blob(doc_vec)),
    )
    conn.commit()
    conn.close()

    query = "web application flask sqlalchemy"
    resp = await recall(query, test_db)
    keys = [r["key"] for r in resp["results"]]
    assert resp["mode"] == "embeddings"
    assert resp["embedding_failed"] is False
    assert "python_project" in keys, f"Conceptual query should find related content via embeddings, got keys: {keys}"
    # The vector score is the only possible source — assert it flowed through.
    expected = emb.cosine_similarity(emb.embed_query(query), doc_vec)
    match = next(r for r in resp["results"] if r["key"] == "python_project")
    assert match["confidence"] == pytest.approx(expected, abs=1e-4), (
        f"Confidence should be the embedding-path cosine similarity "
        f"{expected:.4f}, got {match['confidence']}"
    )


async def test_recall_nonexistent_key_returns_empty(test_db):
    """THE LOAD-BEARING TEST — a synthetic, guaranteed-absent query returns [],
    not a wrong guess. This is the actual bug this directive exists to fix."""
    await store_memory("real_key_1", "machine hostname configuration for WORKSTATION", "technical", db_path=test_db)
    await store_memory("real_key_2", "Windows-MCP extension venv setup notes", "technical", db_path=test_db)
    await store_memory("real_key_3", "grocery list: apples bananas oranges milk", "personal", db_path=test_db)
    # A query that is genuinely NOT in the store — synthetic, guaranteed absent
    resp = await recall("quantum entanglement particle physics superposition", test_db)
    assert resp["results"] == [], f"Guaranteed-absent query must return [], got {[r['key'] for r in resp['results']]}"


async def test_recall_results_carry_confidence_field(test_db):
    """Every returned result has a real, present 'confidence' value"""
    await store_memory("conf_key_1", "machine hostname configuration", "technical", db_path=test_db)
    await store_memory("conf_key_2", "Windows venv setup", "technical", db_path=test_db)
    resp = await recall("machine hostname", test_db)
    results = resp["results"]
    assert len(results) > 0
    for r in results:
        assert "confidence" in r
        assert isinstance(r["confidence"], (int, float))
        assert 0.0 <= r["confidence"] <= 1.0


# ---------------------------------------------------------------------------
# Phase 4 — Long-context model + structural chunking tests
# ---------------------------------------------------------------------------

async def test_store_memory_creates_multiple_chunk_rows_for_large_content(test_db, fake_embedder):
    """Real large input produces real, multiple rows in embeddings"""
    # Build content with multiple '---' sections to force multiple chunks
    section = "This is a detailed section about " + "distributed systems " * 200 + "."
    large_content = section + "\n\n---\n\n" + section + "\n\n---\n\n" + section
    await store_memory("large_key", large_content, "technical", db_path=test_db)

    conn = sqlite3.connect(test_db)
    cursor = conn.cursor()
    cursor.execute("SELECT chunk_index, chunk_text FROM embeddings WHERE key = ? ORDER BY chunk_index", ("large_key",))
    rows = cursor.fetchall()
    conn.close()
    assert len(rows) >= 2, f"Large content should produce multiple chunk rows, got {len(rows)}"
    # Verify chunk_index is sequential starting at 0
    for i, row in enumerate(rows):
        assert row[0] == i, f"chunk_index should be sequential, got {row[0]} expected {i}"


async def test_recall_finds_content_past_old_truncation_point(test_db, fake_embedder):
    """THE ACTUAL POINT OF THIS DIRECTIVE — take real content structured so
    relevant text sits well past 256 tokens in, confirm recall() now finds it
    where the old model provably could not (it would have truncated before
    reaching this content)."""
    # Build content where the first section is filler (well past 256 tokens)
    # and the second section contains the searchable content
    filler = "Lorem ipsum dolor sit amet consectetur adipiscing elit sed do eiusmod tempor incididunt ut labore et dolore magna aliqua. " * 40
    # filler is ~600+ tokens — well past the old 256-token limit
    from agentflow_memory.embeddings import _token_count
    assert _token_count(filler) > 500, "Filler should be 500+ tokens to exceed old limit"

    # The real content sits AFTER the filler, separated by '---'
    real_content = "Kubernetes deployment strategies for containerized microservices with Helm charts"
    full_content = filler + "\n\n---\n\n" + real_content

    await store_memory("trunc_test", full_content, "technical", db_path=test_db)

    # Query for the content that sits past the old truncation point
    resp = await recall("kubernetes helm microservices containers", test_db)
    keys = [r["key"] for r in resp["results"]]
    assert "trunc_test" in keys, (
        f"recall() should find content past the old 256-token truncation point. "
        f"Got keys: {keys}"
    )


async def test_recall_max_pools_across_chunks_not_average(test_db, fake_embedder):
    """A key with one highly-relevant chunk and several irrelevant ones still
    surfaces at high confidence, not diluted by averaging."""
    import agentflow_memory.embeddings as emb
    # Section 1: completely unrelated filler
    # Section 2: highly relevant to the query
    # Section 3: more unrelated filler
    chunk_1 = "The weather forecast predicts rain and thunderstorms throughout the weekend. " * 20
    chunk_2 = "PostgreSQL database optimization includes index tuning, query planning, and vacuum configuration. " * 5
    chunk_3 = "Cooking Italian pasta requires fresh basil tomatoes and olive oil. " * 20
    content = chunk_1 + "\n\n---\n\n" + chunk_2 + "\n\n---\n\n" + chunk_3
    await store_memory("mixed_key", content, "technical", db_path=test_db)

    # Query for the relevant middle section
    query = "postgresql database index optimization query tuning"
    resp = await recall(query, test_db)
    results = resp["results"]
    matching = [r for r in results if r["key"] == "mixed_key"]
    assert len(matching) == 1, f"Should find mixed_key, got {[r['key'] for r in results]}"
    # Confidence should be high (max-pooled from the relevant chunk, not averaged down)
    assert matching[0]["confidence"] > 0.35, (
        f"Max-pooled confidence should clear threshold, got {matching[0]['confidence']}"
    )
    # The confidence must carry the best chunk's similarity, not the mean of
    # the three — under averaging the score would sit well under threshold.
    query_vec = emb.embed_query(query)
    sims = [
        emb.cosine_similarity(query_vec, emb.embed_document(c))
        for c in (chunk_1, chunk_2, chunk_3)
    ]
    best = max(sims)
    assert matching[0]["confidence"] >= best - 1e-4, (
        f"Confidence {matching[0]['confidence']} should carry the best chunk "
        f"similarity {best:.4f} (per-chunk sims: {sims})"
    )
    assert matching[0]["confidence"] > sum(sims) / len(sims), (
        f"Confidence {matching[0]['confidence']} must not be the chunk average "
        f"{sum(sims) / len(sims):.4f} — that would be mean-pooling"
    )


def test_backfill_reports_real_chunk_count(tmp_path, fake_embedder):
    """Real, current total chunk count, not a copy of the old 213 single-vector figure.
    With chunking, the total should be >= the memory count (each memory produces
    at least 1 chunk, large ones produce more)."""
    from agentflow_memory.seed import backfill_embeddings
    db_path = str(tmp_path / "chunkcount.db")
    init_db(db_path)
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    now = datetime.now(timezone.utc).isoformat()

    # Mix of small and large memories
    cursor.execute(
        "INSERT INTO memories (key, content, layer, source, created_at, updated_at) VALUES (?,?,?,?,?,?)",
        ("small_1", "short content", "personal", "manual", now, now)
    )
    # Large content with multiple sections
    big_section = "Detailed technical notes about " + "system architecture design patterns " * 200 + "."
    cursor.execute(
        "INSERT INTO memories (key, content, layer, source, created_at, updated_at) VALUES (?,?,?,?,?,?)",
        ("large_1", big_section + "\n\n---\n\n" + big_section, "technical", "manual", now, now)
    )
    conn.commit()
    conn.close()

    chunk_count = backfill_embeddings(db_path)
    # Should be > 2 because the large memory produces multiple chunks
    assert chunk_count > 2, f"Chunk count should exceed memory count for large entries, got {chunk_count}"
    print(f"\nBackfill chunk count: {chunk_count} (from 2 memories)")


async def test_recall_nonexistent_key_still_returns_empty(test_db):
    """The original load-bearing test from the prior directive, still passing
    under the new chunked scheme. A synthetic, guaranteed-absent query returns []."""
    await store_memory("real_key_1", "machine hostname configuration for WORKSTATION", "technical", db_path=test_db)
    await store_memory("real_key_2", "Windows-MCP extension venv setup notes", "technical", db_path=test_db)
    await store_memory("real_key_3", "grocery list: apples bananas oranges milk", "personal", db_path=test_db)
    resp = await recall("quantum entanglement particle physics superposition", test_db)
    assert resp["results"] == [], f"Guaranteed-absent query must return [], got {[r['key'] for r in resp['results']]}"


# ---------------------------------------------------------------------------
# Phase 5 — Response size bounding (cap + snippet truncation)
# ---------------------------------------------------------------------------

async def test_recall_caps_results_and_reports_truncation(test_db):
    """recall() caps at max_results and signals truncation via metadata."""
    # Store 25 memories that all match a common word
    for i in range(25):
        await store_memory(f"cap_key_{i}", f"common keyword number {i}", "personal", db_path=test_db)
    resp = await recall("common keyword", test_db, max_results=10)
    assert resp["returned"] <= 10
    assert resp["total_matches"] >= 20  # most of the 25 should match
    assert resp["truncated"] is True
    assert len(resp["results"]) == resp["returned"]


async def test_recall_truncates_large_content_to_snippet(test_db):
    """recall() truncates content to snippet_chars and reports content_truncated."""
    large = "A" * 2000 + " searchable keyword " + "B" * 2000
    await store_memory("big_key", large, "technical", db_path=test_db)
    resp = await recall("searchable keyword", test_db, snippet_chars=100)
    results = resp["results"]
    assert len(results) >= 1
    entry = results[0]
    assert entry["content_truncated"] is True
    assert len(entry["content"]) <= 120  # snippet + truncation marker
    assert entry["content_length"] == len(large)
    assert "searchable keyword" in entry["content"] or "[...truncated]" in entry["content"]


async def test_recall_small_content_not_truncated(test_db):
    """Small content is returned in full, content_truncated=False."""
    await store_memory("small_key", "tiny content", "personal", db_path=test_db)
    resp = await recall("tiny", test_db, snippet_chars=500)
    results = resp["results"]
    assert len(results) >= 1
    entry = results[0]
    assert entry["content_truncated"] is False
    assert entry["content"] == "tiny content"
    assert entry["content_length"] == len("tiny content")


async def test_recall_returns_dict_with_metadata(test_db):
    """recall() returns a dict with results, total_matches, returned, truncated, embedding_failed."""
    await store_memory("meta_key", "metadata test content", "personal", db_path=test_db)
    resp = await recall("metadata", test_db)
    assert isinstance(resp, dict)
    assert "results" in resp
    assert "total_matches" in resp
    assert "returned" in resp
    assert "truncated" in resp
    assert "embedding_failed" in resp
    assert "mode" in resp
    assert resp["mode"] in ("fts", "embeddings")
    assert resp["mode"] == ("embeddings" if embeddings_available() else "fts")
    assert isinstance(resp["results"], list)


async def test_recall_get_memory_fetches_full_content(test_db):
    """get_memory() returns full content even after recall() truncated it."""
    large = "X" * 1000 + " unique_marker " + "Y" * 1000
    await store_memory("full_key", large, "technical", db_path=test_db)
    resp = await recall("unique_marker", test_db, snippet_chars=50)
    entry = resp["results"][0]
    assert entry["content_truncated"] is True
    # get_memory returns the full, untruncated content
    full = get_memory("full_key", test_db)
    assert full["content"] == large
    assert "unique_marker" in full["content"]
    assert len(full["content"]) == len(large)


async def test_recall_returns_fts_only_on_embedding_timeout(test_db):
    """When the embedding path times out, recall() returns FTS-only results
    with embedding_failed=True instead of raising EmbeddingTimeoutError.
    This ensures keyword search works even when the embedding model is cold."""
    from unittest.mock import patch, AsyncMock
    from agentflow_memory.embeddings import EmbeddingTimeoutError
    await store_memory("fts_only_key", "unique keyword for fts only test", "personal", db_path=test_db)
    # Force embeddings mode so the mocked embed_query_async is actually on the
    # recall path even when the optional extra isn't installed.
    with patch("agentflow_memory.store.embeddings_available", return_value=True), \
         patch("agentflow_memory.store.embed_query_async", new_callable=AsyncMock) as mock_embed:
        mock_embed.side_effect = EmbeddingTimeoutError("test timeout")
        resp = await recall("unique keyword", test_db)
    assert resp["embedding_failed"] is True
    assert resp["returned"] >= 1
    keys = [r["key"] for r in resp["results"]]
    assert "fts_only_key" in keys


async def test_recall_embedding_failed_false_on_normal_search(test_db):
    """When the embedding path succeeds, embedding_failed is False."""
    await store_memory("normal_key", "normal searchable content", "personal", db_path=test_db)
    resp = await recall("normal searchable", test_db)
    assert resp["embedding_failed"] is False


async def test_store_recall_roundtrip_fts_only_mode(test_db):
    """With the embeddings extra forced absent, a store still writes the row and
    the FTS index, and recall finds it with mode == "fts" — the full no-extra
    path, proven without needing an actual missing package."""
    from unittest.mock import patch
    with patch("agentflow_memory.store.embeddings_available", return_value=False):
        await store_memory("fts_key", "fts mode roundtrip verification", "personal", db_path=test_db)
        # The row exists but no embedding chunks were generated
        memory = get_memory("fts_key", test_db)
        assert memory is not None
        conn = sqlite3.connect(test_db)
        rows = conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()
        conn.close()
        assert rows[0] == 0
        resp = await recall("roundtrip verification", test_db)
    assert resp["mode"] == "fts"
    assert resp["embedding_failed"] is False
    assert any(r["key"] == "fts_key" for r in resp["results"])
