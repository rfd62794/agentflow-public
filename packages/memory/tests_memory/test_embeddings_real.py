"""Opt-in real-model tests for the embeddings module.

These five tests exercise the actual nomic-ai/nomic-embed-text-v1.5 model —
load, embed shape, normalization, one similarity ordering, and one
end-to-end recall through the store. Everything that can be tested
deterministically lives in test_embeddings.py against the fake embedder
instead.

They carry the `embeddings_real` marker, deselected by the default addopts
(`-m "not embeddings_real"`) so they never count as skipped. Run them on an
install that has the optional extra and the local HF cache:

    uv run --extra embeddings pytest -m embeddings_real packages/memory

On a run that selects them without the extra installed, they fail loudly
with installation instructions — a clear signal the environment is wrong,
not that the model regressed.
"""
import pytest
import agentflow_memory.embeddings as emb
from agentflow_memory.embeddings import embeddings_available

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.embeddings_real,
]


@pytest.fixture(scope="module", autouse=True)
def check_embeddings_available():
    """Fail loudly if embeddings are not available on a run that selected
    embeddings_real tests."""
    if not embeddings_available():
        pytest.fail(
            "embeddings_real tests were selected but embeddings are not available: "
            "install the optional extra with `uv pip install 'agentflow-memory[embeddings]'`",
            pytrace=False,
        )


def test_real_model_loads():
    """The real model loads from the local HF cache, is_model_loaded()
    reports it, and the HF stack genuinely registered our offline env vars."""
    # Preconditions of a real load — a specific error beats an opaque one.
    ok, missing = emb._check_cache_completeness(
        "nomic-ai/nomic-embed-text-v1.5",
        emb._EMBED_MODEL_REQUIRED_FILES,
    )
    assert ok, f"Real model cache incomplete, missing: {missing}"

    model = emb.get_model()
    assert model is not None
    assert emb.is_model_loaded() is True

    import huggingface_hub
    assert huggingface_hub.constants.HF_HUB_OFFLINE is True, (
        "huggingface_hub should have picked up HF_HUB_OFFLINE=1 — "
        "the env var was set before the library imported"
    )


def test_real_embed_shape():
    """Real embed returns a real 768-dim vector of floats."""
    vec = emb.embed_document("hello world")
    assert isinstance(vec, list)
    assert len(vec) == 768
    assert all(isinstance(v, float) for v in vec)


def test_real_embed_normalized():
    """Real nomic output is L2-normalized — norm ≈1.0."""
    import math
    vec = emb.embed_query("normalization check")
    norm = math.sqrt(sum(v * v for v in vec))
    assert abs(norm - 1.0) < 0.01, f"Expected norm ≈1.0, got {norm}"


def test_real_similarity_ordering():
    """One real similarity ordering: a paraphrase scores meaningfully above
    an unrelated text, and identical text scores ~1."""
    vec_query = emb.embed_query("how to back up a database")
    vec_related = emb.embed_document("database backup and restore procedures")
    vec_unrelated = emb.embed_document("chocolate chip cookie baking recipe")
    vec_identical = emb.embed_document("how to back up a database")

    sim_identical = emb.cosine_similarity(vec_query, vec_identical)
    sim_related = emb.cosine_similarity(vec_query, vec_related)
    sim_unrelated = emb.cosine_similarity(vec_query, vec_unrelated)

    assert sim_identical > 0.999
    assert sim_related > sim_unrelated, (
        f"Related text ({sim_related:.4f}) should outrank unrelated "
        f"({sim_unrelated:.4f})"
    )


async def test_real_recall_end_to_end(tmp_path):
    """End-to-end: store real content, paraphrase a query, recall() finds the
    memory through the real embedding path."""
    from agentflow_memory.store import init_db, store_memory, recall
    db_path = str(tmp_path / "real_recall.db")
    init_db(db_path)
    await store_memory(
        "python_project",
        "Building a web application with Flask and SQLAlchemy ORM",
        "technical",
        db_path=db_path,
    )
    # Paraphrase — no exact keyword overlap, but conceptually related
    resp = await recall("developing internet server framework database", db_path)
    keys = [r["key"] for r in resp["results"]]
    assert resp["mode"] == "embeddings"
    assert resp["embedding_failed"] is False
    assert "python_project" in keys, (
        f"Conceptual query should find related content via embeddings, "
        f"got keys: {keys}"
    )
