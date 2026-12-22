import sqlite3
import pytest
from agentflow_memory.seed import seed_from_privybot, import_db
from agentflow_memory.store import list_memories

pytestmark = pytest.mark.anyio


@pytest.fixture
def privybot_db(tmp_path):
    """Create a mock PrivyBot database for testing."""
    db_path = str(tmp_path / "privy.db")
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE memory (
            key TEXT,
            content TEXT,
            layer TEXT
        )
    """)
    # Insert test data
    cursor.execute(
        "INSERT INTO memory (key, content, layer) VALUES (?, ?, ?)",
        ("privy_key1", "privy content 1", "personal")
    )
    cursor.execute(
        "INSERT INTO memory (key, content, layer) VALUES (?, ?, ?)",
        ("privy_key2", "privy content 2", "business")
    )
    cursor.execute(
        "INSERT INTO memory (key, content, layer) VALUES (?, ?, ?)",
        ("privy_key3", "privy content 3", "project")
    )
    conn.commit()
    conn.close()
    return db_path


@pytest.fixture
def target_db(tmp_path):
    """Create a target database for seeding."""
    return str(tmp_path / "target.db")


async def test_seed_inserts_rows(privybot_db, target_db):
    """Valid PrivyBot DB → N rows inserted"""
    from agentflow_memory.store import init_db
    init_db(target_db)
    count = await seed_from_privybot(privybot_db, target_db)
    assert count == 3
    
    memories = list_memories(db_path=target_db)
    assert len(memories) == 3
    
    # Check that all have source='privybot'
    for mem in memories:
        assert mem["source"] == "privybot"


async def test_seed_skips_existing(privybot_db, target_db):
    """Existing key not overwritten"""
    # First, manually add a memory with one of the PrivyBot keys
    from agentflow_memory.store import init_db, store_memory
    init_db(target_db)
    await store_memory("privy_key1", "original content", "personal", "manual", target_db)
    
    # Seed from PrivyBot
    count = await seed_from_privybot(privybot_db, target_db)
    
    # Should only insert 2 (skip the existing one)
    assert count == 2
    
    # Check that the original content was preserved
    mem = list_memories(db_path=target_db)
    privy_key1 = next((m for m in mem if m["key"] == "privy_key1"), None)
    assert privy_key1 is not None
    assert privy_key1["content"] == "original content"
    assert privy_key1["source"] == "manual"


async def test_seed_handles_missing_db(target_db):
    """Bad path → logs warning, returns 0"""
    count = await seed_from_privybot("/nonexistent/path/privy.db", target_db)
    assert count == 0


# ---------------------------------------------------------------------------
# import_db — `agentflow memory import` backing function
# ---------------------------------------------------------------------------

def _make_old_db(path, rows):
    """Write a DB in the real memories schema, plus an audit row."""
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE memories (key TEXT PRIMARY KEY, content TEXT, layer TEXT, "
        "source TEXT, created_at TEXT, updated_at TEXT)")
    conn.execute(
        "CREATE TABLE memory_audit (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "key TEXT, content TEXT, layer TEXT, source TEXT, action TEXT, "
        "recorded_at TEXT)")
    for key, content, layer in rows:
        conn.execute(
            "INSERT INTO memories VALUES (?, ?, ?, 'manual', '2026-01-01', '2026-01-01')",
            (key, content, layer))
        conn.execute(
            "INSERT INTO memory_audit (key, content, layer, source, action, recorded_at) "
            "VALUES (?, ?, ?, 'manual', 'forget', '2026-01-02')",
            (key, content, layer))
    conn.commit()
    conn.close()
    return str(path)


def test_import_db_copies_memories_and_audit(tmp_path):
    """Source rows land in the target with counts reported."""
    src = _make_old_db(tmp_path / "old.db",
                       [("k1", "content one", "personal"),
                        ("k2", "content two", "technical")])
    tgt = str(tmp_path / "target.db")
    counts = import_db(src, tgt)
    assert counts["memories"] == 2
    assert counts["skipped"] == 0
    assert counts["audit"] == 2
    mems = list_memories(db_path=tgt)
    assert {m["key"] for m in mems} == {"k1", "k2"}


def test_import_db_never_overwrites_existing(tmp_path):
    """A key already in the target is skipped, not clobbered."""
    src = _make_old_db(tmp_path / "old.db",
                       [("k1", "imported content", "personal")])
    tgt = str(tmp_path / "target.db")
    from agentflow_memory.store import init_db, get_memory
    init_db(tgt)
    conn = sqlite3.connect(tgt)
    conn.execute(
        "INSERT INTO memories (key, content, layer, source, created_at, updated_at) "
        "VALUES ('k1', 'ORIGINAL', 'personal', 'manual', "
        "'2026-01-01', '2026-01-01')")
    conn.commit()
    conn.close()
    counts = import_db(src, tgt)
    assert counts["memories"] == 0
    assert counts["skipped"] == 1
    assert get_memory("k1", tgt)["content"] == "ORIGINAL"


def test_import_db_layer_map_renames(tmp_path):
    """--layer old:new renames layers on the way in."""
    src = _make_old_db(tmp_path / "old.db",
                       [("k1", "content", "old_layer")])
    tgt = str(tmp_path / "target.db")
    counts = import_db(src, tgt, {"old_layer": "repos"})
    assert counts["memories"] == 1
    mems = list_memories(db_path=tgt)
    assert mems[0]["layer"] == "repos"


def test_import_db_missing_source_reports_error(tmp_path):
    """A nonexistent source returns an error dict, never raises."""
    counts = import_db(str(tmp_path / "nope.db"), str(tmp_path / "target.db"))
    assert "error" in counts
    assert counts["memories"] == 0


def test_import_db_source_opened_read_only(tmp_path):
    """The source DB must not be modified by the import."""
    src = _make_old_db(tmp_path / "old.db", [("k1", "c", "personal")])
    before = open(src, "rb").read()
    import_db(src, str(tmp_path / "target.db"))
    after = open(src, "rb").read()
    assert before == after


def test_import_db_imported_rows_fts_searchable(tmp_path):
    """Imported rows are findable through recall() (FTS index rebuilt)."""
    import asyncio
    src = _make_old_db(tmp_path / "old.db",
                       [("k1", "zebra quixotic flammable", "personal")])
    tgt = str(tmp_path / "target.db")
    import_db(src, tgt)
    from agentflow_memory.store import recall
    resp = asyncio.run(recall("zebra quixotic", tgt))
    assert any(r["key"] == "k1" for r in resp["results"])
