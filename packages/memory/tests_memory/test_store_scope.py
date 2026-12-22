import sqlite3

import pytest

from agentflow_memory.store import init_db, store_memory, append_memory, get_memory

pytestmark = pytest.mark.anyio


@pytest.fixture
def test_db(tmp_path):
    """Create a temporary test database."""
    db_path = str(tmp_path / "test.db")
    init_db(db_path)
    return db_path


async def test_store_accepts_known_scope(test_db):
    await store_memory("k", "v", "personal", scope="team", db_path=test_db)
    assert get_memory("k", test_db)["scope"] == "team"


async def test_store_default_scope_is_personal(test_db):
    await store_memory("k2", "v", "personal", db_path=test_db)
    assert get_memory("k2", test_db)["scope"] == "personal"


async def test_legacy_row_defaults_to_personal(tmp_path):
    db_path = str(tmp_path / "legacy.db")
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE memories (
            key TEXT PRIMARY KEY,
            content TEXT NOT NULL,
            layer TEXT NOT NULL,
            source TEXT DEFAULT 'manual',
            created_at TEXT,
            updated_at TEXT
        )
    """)
    cursor.execute("""
        INSERT INTO memories (key, content, layer, source, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
    """, ("legacy_key", "legacy content", "personal", "manual", "2020-01-01", "2020-01-01"))
    conn.commit()
    conn.close()

    init_db(db_path)

    assert get_memory("legacy_key", db_path)["scope"] == "personal"


async def test_append_memory_passes_scope_through(test_db):
    await append_memory("k3", "first", "personal", scope="team", db_path=test_db)
    assert get_memory("k3", test_db)["scope"] == "team"


# ---------------------------------------------------------------------------
# Write gate: hold=None is inert (unpoliced); a configured hold refuses a
# disallowed scope and accepts an allowed one.
# ---------------------------------------------------------------------------

async def test_store_refuses_scope_outside_hold(test_db):
    result = await store_memory(
        "gated", "v", "personal", scope="personal", hold=["team", "shared"], db_path=test_db
    )
    assert result[0] is False
    assert get_memory("gated", test_db) is None


async def test_store_accepts_scope_inside_hold(test_db):
    result = await store_memory(
        "gated2", "v", "personal", scope="team", hold=["team", "shared"], db_path=test_db
    )
    assert result is None
    assert get_memory("gated2", test_db)["scope"] == "team"


async def test_store_no_hold_is_unpoliced(test_db):
    """No hold argument -> today's behavior, every scope passes."""
    result = await store_memory("gated3", "v", "personal", scope="personal", db_path=test_db)
    assert result is None
    assert get_memory("gated3", test_db)["scope"] == "personal"


# ---------------------------------------------------------------------------
# Robert's review follow-up 1: update without scope= must keep the existing
# scope, not silently reset it to "personal".
# ---------------------------------------------------------------------------

async def test_update_without_scope_keeps_existing_scope(test_db):
    await store_memory("shared_key", "v1", "personal", scope="shared", db_path=test_db)
    assert get_memory("shared_key", test_db)["scope"] == "shared"

    # Update the same key without passing scope= at all.
    await store_memory("shared_key", "v2", "personal", db_path=test_db)
    row = get_memory("shared_key", test_db)
    assert row["scope"] == "shared"
    assert row["content"] == "v2"


async def test_update_with_explicit_scope_changes_it(test_db):
    await store_memory("shared_key2", "v1", "personal", scope="shared", db_path=test_db)
    assert get_memory("shared_key2", test_db)["scope"] == "shared"

    await store_memory("shared_key2", "v2", "personal", scope="team", db_path=test_db)
    row = get_memory("shared_key2", test_db)
    assert row["scope"] == "team"
    assert row["content"] == "v2"


async def test_append_memory_update_without_scope_keeps_existing_scope(test_db):
    await store_memory("shared_key3", "first", "personal", scope="shared", db_path=test_db)
    await append_memory("shared_key3", "second", "personal", db_path=test_db)
    assert get_memory("shared_key3", test_db)["scope"] == "shared"
