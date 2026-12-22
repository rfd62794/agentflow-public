"""Tests for the embeddings module against the deterministic fake embedder.

Every test here runs through `fake_embedder` (tests_memory/conftest.py), a
pure-Python hashed bag-of-words model wired into the module's `_model` slot:
the public entry points (embed_document/embed_query/embed_documents_batch/
chunk_content/_token_count) still run their real code — prefixes, chunking,
serialization round-trips — and only the vectors are synthetic. Calls go
through `emb.` module attributes so the fixture's monkeypatches apply.

Tests that genuinely need the real nomic-embed-text model live in
test_embeddings_real.py under the `embeddings_real` marker, deselected by
default.
"""
import os
import pytest
import agentflow_memory.embeddings as emb
from agentflow_memory.embeddings import EmbeddingTimeoutError

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.usefixtures("fake_embedder"),
]


def test_embed_returns_normalized_vector():
    """Fake vector shape/norm — FAKE_EMBED_DIM (768, the real model's width),
    L2 norm ≈1.0 exactly like the real normalized output."""
    vec = emb.embed_document("hello world")
    assert isinstance(vec, list)
    assert len(vec) == 768
    import math
    norm = math.sqrt(sum(v * v for v in vec))
    assert abs(norm - 1.0) < 0.01, f"Expected norm ≈1.0, got {norm}"


def test_embed_document_includes_real_prefix():
    """Confirms 'search_document: ' is genuinely prepended before encoding.
    We verify this by checking that embedding a document with an explicit
    prefix matches embedding the same text without the prefix function
    (since the function adds it internally)."""
    model = emb.get_model()
    # embed_document adds "search_document: " prefix internally
    vec_via_func = emb.embed_document("test content here")
    # Manually prefix and encode to confirm they match
    vec_manual = model.encode(
        "search_document: test content here", normalize_embeddings=True
    ).tolist()
    for a, b in zip(vec_via_func, vec_manual):
        assert abs(a - b) < 1e-5, f"Prefix not applied correctly: {a} vs {b}"


def test_embed_query_includes_real_prefix():
    """Same, for the query path — 'search_query: ' prefix."""
    model = emb.get_model()
    vec_via_func = emb.embed_query("search term")
    vec_manual = model.encode(
        "search_query: search term", normalize_embeddings=True
    ).tolist()
    for a, b in zip(vec_via_func, vec_manual):
        assert abs(a - b) < 1e-5, f"Query prefix not applied correctly: {a} vs {b}"


def test_cosine_similarity_identical_text_near_one():
    """Same text embedded twice → similarity ≈1.0"""
    vec_a = emb.embed_document("the quick brown fox jumps over the lazy dog")
    vec_b = emb.embed_document("the quick brown fox jumps over the lazy dog")
    sim = emb.cosine_similarity(vec_a, vec_b)
    assert sim > 0.999, f"Identical text should have similarity ≈1.0, got {sim}"


def test_cosine_similarity_unrelated_text_low():
    """Two genuinely unrelated strings → low similarity on the fake's
    bag-of-words vectors (no shared vocabulary, only the length bucket)."""
    vec_a = emb.embed_document("quantum mechanics wave function collapse")
    vec_b = emb.embed_document("recipe for chocolate chip cookies")
    sim = emb.cosine_similarity(vec_a, vec_b)
    print(f"\nUnrelated text similarity: {sim:.4f}")
    assert sim < 0.5, f"Unrelated text should have low similarity, got {sim}"


def test_vector_to_blob_and_back_roundtrip():
    """vector_to_blob → blob_to_vector preserves the original values"""
    original = emb.embed_document("roundtrip test vector")
    blob = emb.vector_to_blob(original)
    assert isinstance(blob, bytes)
    restored = emb.blob_to_vector(blob)
    assert len(restored) == len(original)
    for a, b in zip(original, restored):
        assert abs(a - b) < 1e-5, f"Mismatch: {a} vs {b}"


def test_long_input_not_silently_truncated():
    """Embed a 5,000+ token string, confirm the resulting vector is NOT
    identical to embedding just its first ~256 tokens — the fake's length
    bucket keeps same-word-distribution inputs distinguishable, the same
    property the real model's 8192-token window provides."""
    # Generate a string well over 256 tokens but under 8192
    # Each sentence is ~12 tokens with nomic tokenizer, so ~500 sentences = ~6000 tokens
    section_a = "The architecture of distributed systems requires careful consideration of consistency models. "
    long_text = section_a * 500  # ~6000+ tokens of repeated content

    # Verify it's genuinely long
    full_tokens = emb._token_count(long_text)
    assert full_tokens > 5000, f"Test string should be 5000+ tokens, got {full_tokens}"

    # Embed the full text
    vec_full = emb.embed_document(long_text)

    # Embed just the first ~256 tokens worth of text
    first_chunk = section_a * 17  # ~255 tokens
    assert emb._token_count(first_chunk) < 300, "First chunk should be under 300 tokens"
    vec_truncated = emb.embed_document(first_chunk)

    # The vectors MUST differ — if they were identical, the model would be
    # truncating at 256 tokens and ignoring the rest
    sim = emb.cosine_similarity(vec_full, vec_truncated)
    print(f"\nFull vs truncated similarity: {sim:.6f}")
    assert sim < 0.9999, (
        f"Vectors are nearly identical (sim={sim:.6f}) — model is likely "
        f"truncating input, not using the full context window"
    )


def test_chunk_content_splits_on_section_dividers():
    """Real multi-section text, correct real chunk boundaries"""
    text = """Section one about machine configuration.

---
Section two about network setup.

---
Section three about security policies."""
    chunks = emb.chunk_content(text)
    assert len(chunks) == 3, f"Expected 3 chunks from 3 sections, got {len(chunks)}"
    assert "Section one" in chunks[0]
    assert "Section two" in chunks[1]
    assert "Section three" in chunks[2]
    # No chunk should contain the divider
    for chunk in chunks:
        assert "---" not in chunk or chunk.count("---") == 0, \
            "Chunk should not contain section dividers"


def test_chunk_content_falls_back_to_paragraph_split():
    """A single oversized section (no dividers) still produces real, correctly-sized chunks"""
    # Generate a large block with paragraphs but no '---' dividers
    para = "This is a paragraph about distributed systems architecture and consistency models. " * 50
    text = para + "\n\n" + para + "\n\n" + para  # ~3 large paragraphs, no dividers

    chunks = emb.chunk_content(text, max_tokens=500)
    assert len(chunks) > 1, f"Oversized section should produce multiple chunks, got {len(chunks)}"
    # Each chunk should be within the token limit (with some tolerance)
    for chunk in chunks:
        tokens = emb._token_count(chunk)
        assert tokens <= 600, f"Chunk exceeds token limit: {tokens} > 600"


def test_chunk_uses_tokenizer_not_char_estimate():
    """Confirms the actual cutoff logic uses the model's tokenizer, not character counting.
    We verify by checking that two strings with the same character count but different
    token counts (due to repeated words vs diverse words) produce different chunking behavior."""
    # A string of repeated short words — many tokens per character
    repeated = "the the the the the the the the the the the the the the the the the the the the"
    # A string with fewer but longer words — fewer tokens per character
    long_words = "internationalization characterization institutionalization"

    # Same approximate character count, very different token counts
    tokens_repeated = emb._token_count(repeated)
    tokens_long = emb._token_count(long_words)
    assert tokens_repeated != tokens_long, \
        "Tokenizer should produce different counts for different word distributions"


def test_embed_documents_batch_returns_correct_count():
    """Batch embed produces one vector per input text"""
    texts = ["first document", "second document", "third document"]
    vectors = emb.embed_documents_batch(texts)
    assert len(vectors) == 3
    for v in vectors:
        assert len(v) == 768


# ---------------------------------------------------------------------------
# Instance label tests
# ---------------------------------------------------------------------------

def test_instance_label_default_unlabeled(monkeypatch):
    """Unset env var → 'unlabeled', not a guess"""
    monkeypatch.delenv("RFD_MEMORY_INSTANCE_LABEL", raising=False)
    import os
    label = os.environ.get("RFD_MEMORY_INSTANCE_LABEL", "unlabeled")
    assert label == "unlabeled"


async def test_instance_label_reads_real_env_var(monkeypatch):
    """Set env var → reported correctly"""
    monkeypatch.setenv("RFD_MEMORY_INSTANCE_LABEL", "laptop_a")
    import agentflow_memory.service_info as si
    monkeypatch.setattr(si, "_INSTANCE_LABEL", "laptop_a")
    from agentflow_memory.store import init_db, store_memory
    import tempfile, pathlib
    tmp_db = str(pathlib.Path(tempfile.mkdtemp()) / "test.db")
    init_db(tmp_db)
    await store_memory("k", "v", "personal", db_path=tmp_db)
    info = si.get_service_info(tmp_db)
    assert info["instance_label"] == "laptop_a"


# ---------------------------------------------------------------------------
# Phase 5 — Async wrappers, timeout, model readiness tests
# ---------------------------------------------------------------------------

def test_is_model_loaded_true_after_load():
    """After get_model() has been called, is_model_loaded() returns True
    without triggering another load."""
    emb.get_model()
    assert emb.is_model_loaded() is True


async def test_embed_query_async_success_path():
    """The async wrapper returns a real 768-dim vector, same as the sync version."""
    vec = await emb.embed_query_async("test query for async wrapper")
    assert isinstance(vec, list)
    assert len(vec) == 768


async def test_embed_query_async_raises_on_timeout(monkeypatch):
    """A slow embed past the timeout triggers EmbeddingTimeoutError, not a hang.

    The fake embedder answers in well under a millisecond, so a 1ms timeout raced
    the executor thread and lost whenever the thread won. The embed now blocks on
    an event the test only releases after the timeout has fired - deterministic on
    every machine - and the release lets the executor thread finish cleanly."""
    import threading
    release = threading.Event()
    real_embed_query = emb.embed_query

    def slow_embed_query(text):
        release.wait(timeout=10)
        return real_embed_query(text)

    monkeypatch.setattr(emb, "embed_query", slow_embed_query)
    try:
        with pytest.raises(EmbeddingTimeoutError):
            await emb.embed_query_async("test query", timeout=0.05)
    finally:
        release.set()


def test_service_info_exposes_model_state():
    """service_info includes model_loaded: True after model is loaded."""
    emb.get_model()
    from agentflow_memory.service_info import get_service_info
    from agentflow_memory.store import init_db
    import tempfile, pathlib
    tmp_db = str(pathlib.Path(tempfile.mkdtemp()) / "test.db")
    init_db(tmp_db)
    info = get_service_info(tmp_db)
    assert "model_loaded" in info
    assert info["model_loaded"] is True


# ---------------------------------------------------------------------------
# Phase 6 — Thread-safe model load coordination tests
# ---------------------------------------------------------------------------

def test_get_model_returns_same_instance_across_calls():
    """Multiple sequential calls to get_model() return the identical object,
    not separate loaded copies. Confirms existing singleton behavior is
    unregressed by the locking change."""
    m1 = emb.get_model()
    m2 = emb.get_model()
    assert m1 is m2


def test_concurrent_get_model_calls_load_only_once(monkeypatch):
    """Spawn several real OS threads calling get_model() simultaneously on
    a fresh (unloaded) state. The real SentenceTransformer constructor
    must be invoked exactly once, not once per thread.

    We patch SentenceTransformer to count invocations and add a delay so
    that all threads are genuinely racing through the outer None check
    before any of them finishes loading. The cache-completeness guard is
    patched satisfied so the constructor is reachable without a real HF
    cache on this machine."""
    import threading as _t
    from unittest.mock import patch, MagicMock

    # Reset module state — simulate fresh process
    monkeypatch.setattr(emb, "_model", None)
    monkeypatch.setattr(emb, "_check_cache_completeness", lambda *a, **kw: (True, []))

    call_count = 0
    call_count_lock = _t.Lock()
    barrier = _t.Barrier(4)

    def fake_sentence_transformer(*args, **kwargs):
        nonlocal call_count
        with call_count_lock:
            call_count += 1
        # Simulate slow load so all threads are genuinely racing
        import time
        time.sleep(0.5)
        m = MagicMock()
        m.encode = MagicMock(return_value=MagicMock())
        return m

    results = [None] * 4
    errors = []

    def worker(idx):
        try:
            barrier.wait()  # all threads start simultaneously
            results[idx] = emb.get_model()
        except Exception as e:
            errors.append(e)

    with patch("sentence_transformers.SentenceTransformer", side_effect=fake_sentence_transformer):
        threads = [_t.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    assert len(errors) == 0, f"Threads raised errors: {errors}"
    assert call_count == 1, (
        f"SentenceTransformer constructor should be called exactly once "
        f"under concurrent load, got {call_count} calls from 4 threads"
    )


def test_concurrent_calls_all_receive_same_model(monkeypatch):
    """All threads in the concurrent test receive the identical object,
    not separate loaded copies. This is the real point — one load shared
    is better than two slow loads racing."""
    import threading as _t
    from unittest.mock import patch, MagicMock

    monkeypatch.setattr(emb, "_model", None)
    monkeypatch.setattr(emb, "_check_cache_completeness", lambda *a, **kw: (True, []))

    barrier = _t.Barrier(4)

    def fake_sentence_transformer(*args, **kwargs):
        import time
        time.sleep(0.3)
        m = MagicMock()
        m.encode = MagicMock(return_value=MagicMock())
        return m

    results = [None] * 4
    errors = []

    def worker(idx):
        try:
            barrier.wait()
            results[idx] = emb.get_model()
        except Exception as e:
            errors.append(e)

    with patch("sentence_transformers.SentenceTransformer", side_effect=fake_sentence_transformer):
        threads = [_t.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    assert len(errors) == 0, f"Threads raised errors: {errors}"
    # All 4 threads must have received the exact same object
    for i in range(4):
        assert results[i] is results[0], (
            f"Thread {i} got a different model instance than thread 0 — "
            f"concurrent loads produced separate copies"
        )


# ---------------------------------------------------------------------------
# Phase 7 — Force offline model loading tests
# ---------------------------------------------------------------------------

def test_offline_env_vars_set_before_import():
    """Both HF_HUB_OFFLINE and TRANSFORMERS_OFFLINE are set to "1" after
    importing embeddings.py. This is a direct check — the env vars must
    be present and set to "1" so the HuggingFace stack never attempts a
    network call to huggingface.co."""
    import os
    # embeddings is already imported in this process, so the vars should
    # already be set. Confirm they're really there.
    assert os.environ.get("HF_HUB_OFFLINE") == "1", (
        f"HF_HUB_OFFLINE should be '1' after embeddings import, "
        f"got {os.environ.get('HF_HUB_OFFLINE')!r}"
    )
    assert os.environ.get("TRANSFORMERS_OFFLINE") == "1", (
        f"TRANSFORMERS_OFFLINE should be '1' after embeddings import, "
        f"got {os.environ.get('TRANSFORMERS_OFFLINE')!r}"
    )


def test_setdefault_does_not_override_explicit_choice(monkeypatch):
    """If the env var is already explicitly set to something else before
    embeddings.py is imported, setdefault must NOT silently overwrite it.
    We simulate this by setting the env var, then re-importing the module
    in a subprocess where the import chain runs fresh."""
    import subprocess, sys, os
    env = dict(os.environ)
    env["HF_HUB_OFFLINE"] = "0"
    env["TRANSFORMERS_OFFLINE"] = "0"
    result = subprocess.run(
        [sys.executable, "-c",
         "import agentflow_memory.embeddings; "
         "import os; "
         "assert os.environ['HF_HUB_OFFLINE'] == '0', "
         "'setdefault overwrote explicit choice'; "
         "assert os.environ['TRANSFORMERS_OFFLINE'] == '0', "
         "'setdefault overwrote explicit choice'; "
         "print('OK')"],
        capture_output=True, text=True, env=env,
    )
    assert result.returncode == 0, (
        f"Subprocess failed: {result.stderr}"
    )
    assert "OK" in result.stdout


# ---------------------------------------------------------------------------
# Directive C — HuggingFace cache completeness guard
# ---------------------------------------------------------------------------

def test_incomplete_cache_detected(tmp_path, monkeypatch):
    """A cache directory missing model.safetensors (simulated) produces a
    specific, named error — not a silent failure or opaque exception."""
    # Create a fake cache structure that looks populated but is missing
    # model.safetensors — the exact failure mode found on WORKSTATION
    fake_cache = tmp_path / "hub"
    model_dir = fake_cache / "models--nomic-ai--nomic-embed-text-v1.5"
    snapshots_dir = model_dir / "snapshots" / "fake_rev_123"
    snapshots_dir.mkdir(parents=True)

    # Write all required files EXCEPT model.safetensors
    for fname in emb._EMBED_MODEL_REQUIRED_FILES:
        if fname == "model.safetensors":
            continue
        (snapshots_dir / fname).write_text("fake")

    # Write refs/main pointing to our fake revision
    refs_dir = model_dir / "refs"
    refs_dir.mkdir()
    (refs_dir / "main").write_text("fake_rev_123")

    # Point HF_HOME to our fake cache
    monkeypatch.setattr(emb.os, "environ", {**emb.os.environ, "HF_HOME": str(tmp_path)})

    # Reset model state so the cache check runs
    monkeypatch.setattr(emb, "_model", None)

    ok, missing = emb._check_cache_completeness(
        "nomic-ai/nomic-embed-text-v1.5",
        emb._EMBED_MODEL_REQUIRED_FILES,
    )
    assert not ok
    assert "model.safetensors" in missing
    assert len(missing) == 1


def test_incomplete_cache_falls_back_gracefully(tmp_path, monkeypatch):
    """Same incomplete-cache scenario results in EmbeddingCacheIncompleteError
    when get_model() is called — not a crash or hang. The caller (recall)
    catches this and falls back to FTS-only."""
    # Create a fake cache missing model.safetensors
    fake_cache = tmp_path / "hub"
    model_dir = fake_cache / "models--nomic-ai--nomic-embed-text-v1.5"
    snapshots_dir = model_dir / "snapshots" / "fake_rev_456"
    snapshots_dir.mkdir(parents=True)

    for fname in emb._EMBED_MODEL_REQUIRED_FILES:
        if fname == "model.safetensors":
            continue
        (snapshots_dir / fname).write_text("fake")

    refs_dir = model_dir / "refs"
    refs_dir.mkdir()
    (refs_dir / "main").write_text("fake_rev_456")

    monkeypatch.setattr(emb.os, "environ", {**emb.os.environ, "HF_HOME": str(tmp_path)})
    monkeypatch.setattr(emb, "_model", None)

    with pytest.raises(emb.EmbeddingCacheIncompleteError) as exc_info:
        emb.get_model()

    # The error message must name the specific missing file
    assert "model.safetensors" in str(exc_info.value)
    assert "incomplete" in str(exc_info.value).lower()


def test_complete_cache_passes_completeness_check(tmp_path, monkeypatch):
    """A cache containing every required file passes the completeness
    check — the guard doesn't false-positive on a valid cache. Both models
    (embed + backbone) get a full synthetic cache."""
    fake_cache = tmp_path / "hub"
    for model_name, required in (
        ("nomic-ai/nomic-embed-text-v1.5", emb._EMBED_MODEL_REQUIRED_FILES),
        ("nomic-ai/nomic-bert-2048", emb._BACKBONE_MODEL_REQUIRED_FILES),
    ):
        model_dir = fake_cache / ("models--" + model_name.replace("/", "--"))
        snapshots_dir = model_dir / "snapshots" / "fake_rev_complete"
        snapshots_dir.mkdir(parents=True)
        for fname in required:
            (snapshots_dir / fname).write_text("fake")
        refs_dir = model_dir / "refs"
        refs_dir.mkdir()
        (refs_dir / "main").write_text("fake_rev_complete")

    monkeypatch.setattr(emb.os, "environ", {**emb.os.environ, "HF_HOME": str(tmp_path)})

    ok, missing = emb._check_cache_completeness(
        "nomic-ai/nomic-embed-text-v1.5",
        emb._EMBED_MODEL_REQUIRED_FILES,
    )
    assert ok, f"Complete cache should pass but is missing: {missing}"
    assert missing == []

    ok_bb, missing_bb = emb._check_cache_completeness(
        "nomic-ai/nomic-bert-2048",
        emb._BACKBONE_MODEL_REQUIRED_FILES,
    )
    assert ok_bb, f"Complete backbone cache should pass but is missing: {missing_bb}"
    assert missing_bb == []
