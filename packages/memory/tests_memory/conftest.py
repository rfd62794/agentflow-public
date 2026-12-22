import hashlib
import math
import re
import struct
import sys
import types

import pytest

# Install isolation under any rootdir: the checkout-root conftest is outside
# confcutdir when this package dir is the pytest rootdir, so the scrub loads
# from here - see directive_queue_mcp.testing.
from directive_queue_mcp.testing import (  # noqa: F401 - fixtures
    _background_helper_guard,
    _helper_leak_detector,
    _no_install_config,
    _no_live_fastpath_peers,
    helper_launches,
    pytest_configure,
    pytest_sessionfinish,
    pytest_sessionstart,
    pytest_terminal_summary,
    pytest_testnodedown,
)


@pytest.fixture
def anyio_backend():
    """Async tests run on plain asyncio via the anyio pytest plugin (anyio is
    already in the workspace lock and autoloads; pytest-asyncio is not)."""
    return "asyncio"


@pytest.fixture(scope="session", autouse=True)
def warm_embedding_model():
    """Pre-load nomic-embed-text-v1.5 once per test session — but only when
    the optional `embeddings` extra is installed. Without it there is no
    model to warm and nothing to swallow.

    The first embedding call pays the full model-load cost, and store_memory()
    runs that call inside a real 30s timeout — a cold start can turn the first
    store/POST test into a spurious EmbeddingTimeoutError/504 (observed on
    Devbox). Loading here mirrors the service's own warm-up thread and keeps
    the suite deterministic. Failures are swallowed so tests that exercise
    the error paths still see real behavior.
    """
    try:
        from agentflow_memory.embeddings import embeddings_available, get_model
        if embeddings_available():
            get_model()
    except Exception:
        pass
    yield


# ---------------------------------------------------------------------------
# Deterministic fake embedder
# ---------------------------------------------------------------------------
#
# The workspace test env deliberately lacks the `embeddings` extra (no numpy,
# no sentence-transformers, no model cache), so the fake is pure Python. It
# stands in for the real SentenceTransformer model: the fixture assigns it to
# agentflow_memory.embeddings._model, so every public entry point that calls
# get_model() — embed_document/embed_query/embed_documents_batch/
# embed_query_async/_token_count/chunk_content — exercises the real code path
# and only the vectors are fake.
#
# Properties, matching what the logic tests assert:
#   * deterministic — identical text always yields the identical vector
#   * fixed dimension FAKE_EMBED_DIM (768, the real model's width, so
#     dimension assertions hold)
#   * L2-normalised — the store's cosine path treats dot product as cosine
#   * bag-of-words — shared vocabulary raises the score, so similar texts
#     outrank unrelated ones
#   * length-sensitive — a scaled token count in the last bucket keeps two
#     texts with the same word proportions but very different lengths from
#     producing the identical vector (the "reads the whole input" check)
#
# Hashing uses blake2b, not hash(): PYTHONHASHSEED randomisation would make
# buckets differ between processes and break reproducibility.

FAKE_EMBED_DIM = 768
_LENGTH_SCALE = 0.6
_TOKEN_RE = re.compile(r"\w+")


def _fake_tokens(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower())


def _fake_vector(text: str) -> list[float]:
    tokens = _fake_tokens(text)
    vec = [0.0] * FAKE_EMBED_DIM
    for tok in tokens:
        digest = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
        vec[int.from_bytes(digest, "little") % (FAKE_EMBED_DIM - 1)] += 1.0
    vec[-1] = _LENGTH_SCALE * math.log1p(len(tokens))
    norm = math.sqrt(sum(v * v for v in vec))
    return [v / norm for v in vec] if norm else vec


class _FakeVec(list):
    """list subclass carrying .tolist() so it quacks like a numpy row."""

    def tolist(self):
        return list(self)


class _FakeTokenizer:
    """Word tokenizer — deterministic token counts for chunk_content/_token_count."""

    def encode(self, text: str) -> list[str]:
        return _fake_tokens(text)


class _FakeEmbeddingModel:
    """Stand-in for SentenceTransformer with the .encode()/.tokenizer surface
    agentflow_memory.embeddings actually calls."""

    def __init__(self, *args, **kwargs):
        self.tokenizer = _FakeTokenizer()

    def encode(self, texts, normalize_embeddings=True, **_kw):
        if isinstance(texts, str):
            return _FakeVec(_fake_vector(texts))
        return [_FakeVec(_fake_vector(t)) for t in texts]


# numpy is not installed here, so the vector helpers in embeddings.py cannot
# run either — the fixture substitutes pure-Python equivalents with identical
# semantics (float32 LE blob, dot product on pre-normalised vectors).
def _fake_vector_to_blob(vector: list[float]) -> bytes:
    return struct.pack(f"<{len(vector)}f", *vector)


def _fake_blob_to_vector(blob: bytes) -> list[float]:
    return list(struct.unpack(f"<{len(blob) // 4}f", blob))


def _fake_cosine_similarity(a: list[float], b: list[float]) -> float:
    return float(sum(x * y for x, y in zip(a, b)))


@pytest.fixture
def fake_embedder(monkeypatch):
    """Wire the deterministic fake embedder into every module that consumed
    the real one at import time. store.py/seed.py/server.py bind the
    embeddings names into their own namespaces, so each binding is patched
    separately; functions defined in embeddings.py itself resolve get_model()
    in their own module globals and pick the fake up via _model.

    A stub `sentence_transformers` module is also installed so tests that
    patch the real constructor (the concurrent get_model() races) have a
    patchable target on an install where the package is genuinely absent.
    """
    import agentflow_memory.embeddings as emb
    import agentflow_memory.store as store
    import agentflow_memory.seed as seed
    import agentflow_memory.server as server

    fake_model = _FakeEmbeddingModel()

    monkeypatch.setattr(emb, "_model", fake_model)
    for mod in (emb, store, server):
        monkeypatch.setattr(mod, "embeddings_available", lambda: True)
    for mod in (emb, store, seed):
        monkeypatch.setattr(mod, "vector_to_blob", _fake_vector_to_blob)
    for mod in (emb, store):
        monkeypatch.setattr(mod, "blob_to_vector", _fake_blob_to_vector)
        monkeypatch.setattr(mod, "cosine_similarity", _fake_cosine_similarity)

    st_stub = types.ModuleType("sentence_transformers")
    st_stub.SentenceTransformer = _FakeEmbeddingModel
    monkeypatch.setitem(sys.modules, "sentence_transformers", st_stub)

    return fake_model
