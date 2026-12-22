"""Embedding generation using sentence-transformers nomic-embed-text-v1.5.

Model is lazy-loaded on first real use — never at module import — to avoid
regressing MCP server startup speed (heavy imports at module level have
caused real stdio handshake timeouts in this stack before).

nomic-embed-text-v1.5 has a real 8192-token context window (vs the old
all-MiniLM-L6-v2's 256-token limit that silently truncated 29+ stored
memories). It requires task-specific prefixes: "search_document: " for
stored content, "search_query: " for queries. These are non-optional per
the model's own usage examples.

Offline mode: HF_HUB_OFFLINE=1 and TRANSFORMERS_OFFLINE=1 are set via
setdefault at the very top of this file, before any HuggingFace import
happens anywhere in the process. This prevents the SentenceTransformer
constructor from checking huggingface.co for the latest revision even
when a local cache exists — a network call that can hang indefinitely
under the NSSM service's network context. Both model directories
(nomic-embed-text-v1.5 + nomic-bert-2048) are already cached locally;
there is no real reason to ever need live Hub access once loaded
successfully once. setdefault is used (not a hard assignment) so an
explicit choice to enable online mode elsewhere is respected.
"""
import os
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

import asyncio
import threading
import logging

# numpy is NOT imported at module level: it belongs to the optional
# `agentflow-memory[embeddings]` extra, and a bare `import agentflow_memory.embeddings`
# must succeed on an install that only wants FTS recall (the `embeddings` extra pulls
# in torch — too heavy to be mandatory). It is imported lazily inside the functions
# that need it (vector_to_blob / blob_to_vector / cosine_similarity), and every call
# site that would run an embed checks embeddings_available() first.

_model = None
_model_lock = threading.Lock()
_model_load_error: str | None = None

logger = logging.getLogger("rfd_memory")


# Required files for nomic-ai/nomic-embed-text-v1.5 to load successfully.
# Confirmed from the live cache on WORKSTATION 2026-08-18 — these are the
# files that were actually missing during tonight's incomplete-cache incident.
# The two that were specifically missing were config.json and model.safetensors,
# but the full set is checked to catch any partial-download state.
_EMBED_MODEL_REQUIRED_FILES = [
    "config.json",
    "model.safetensors",
    "tokenizer.json",
    "tokenizer_config.json",
    "special_tokens_map.json",
    "vocab.txt",
    "sentence_bert_config.json",
    "config_sentence_transformers.json",
    "modules.json",
]

# Required files for nomic-ai/nomic-bert-2048 (the backbone, loaded via
# trust_remote_code). The custom .py files are essential — without them,
# trust_remote_code loading fails with an opaque error.
_BACKBONE_MODEL_REQUIRED_FILES = [
    "config.json",
    "model.safetensors",
    "modeling_hf_nomic_bert.py",
    "configuration_hf_nomic_bert.py",
    "tokenizer.json",
    "tokenizer_config.json",
    "special_tokens_map.json",
    "vocab.txt",
]


class EmbeddingCacheIncompleteError(Exception):
    """Raised when the HuggingFace cache directory is present but missing
    required model files. Distinct from EmbeddingTimeoutError — this is a
    cache integrity issue, not a latency issue."""
    pass


def _get_cache_snapshot_dir(model_name: str) -> str | None:
    """Return the snapshot directory path for a cached HuggingFace model,
    or None if the cache directory doesn't exist at all.

    The HF cache layout is:
      ~/.cache/huggingface/hub/models--{org}--{model}/snapshots/{revision}/
    where {revision} is a 40-char SHA. We resolve via the refs/main symlink
    if present, otherwise take the first snapshot directory found."""
    from pathlib import Path

    cache_root = Path(os.environ.get(
        "HF_HOME",
        os.path.expanduser("~/.cache/huggingface")
    )) / "hub"

    # Convert "nomic-ai/nomic-embed-text-v1.5" to "models--nomic-ai--nomic-embed-text-v1.5"
    cache_dir_name = "models--" + model_name.replace("/", "--")
    model_cache_dir = cache_root / cache_dir_name

    if not model_cache_dir.exists():
        return None

    snapshots_dir = model_cache_dir / "snapshots"
    if not snapshots_dir.exists():
        return None

    # Try to resolve via refs/main (the standard HF cache pointer)
    refs_main = model_cache_dir / "refs" / "main"
    if refs_main.exists():
        revision = refs_main.read_text().strip()
        snapshot_dir = snapshots_dir / revision
        if snapshot_dir.exists():
            return str(snapshot_dir)

    # Fallback: take the first snapshot directory
    snapshot_dirs = list(snapshots_dir.iterdir())
    if snapshot_dirs:
        return str(snapshot_dirs[0])

    return None


def _check_cache_completeness(
    model_name: str,
    required_files: list[str],
) -> tuple[bool, list[str]]:
    """Check whether the HF cache for a given model contains all required
    files. Returns (is_complete, missing_files).

    If the cache directory doesn't exist at all, returns (False, []) —
    the missing-files list is empty because the entire cache is absent,
    which is a different error message than 'these specific files are
    missing from an existing cache.'"""
    snapshot_dir = _get_cache_snapshot_dir(model_name)
    if snapshot_dir is None:
        return False, []

    from pathlib import Path
    snapshot_path = Path(snapshot_dir)

    missing = []
    for filename in required_files:
        if not (snapshot_path / filename).exists():
            missing.append(filename)

    return len(missing) == 0, missing


class EmbeddingTimeoutError(Exception):
    """Raised when an embedding call does not complete within the timeout.
    Distinct from a 'no match found' empty result — a timeout is a real
    infrastructure error, not an honest 'not found'."""
    pass


def is_model_loaded() -> bool:
    """Check whether the model has been loaded, WITHOUT triggering a load.
    Lets callers assess readiness via the already-reliable lightweight
    service_info call before ever calling recall()."""
    return _model is not None


def embeddings_available() -> bool:
    """True when the optional `embeddings` extra is importable (numpy +
    sentence_transformers). Any import problem counts as absent — a broken
    half-install must degrade to FTS recall, not raise out of the store."""
    try:
        import numpy                    # noqa: F401
        import sentence_transformers    # noqa: F401
    except Exception:                   # noqa: BLE001
        return False
    return True


def get_model():
    """Lazy-load the sentence-transformers model on first call.

    Thread-safe via double-check locking: the common case (model already
    loaded) returns without taking the lock. If two threads arrive
    concurrently before either has loaded (e.g. background warm-up thread
    + a live recall() request), only one acquires the lock and loads;
    the other waits, then sees the model is no longer None and returns
    the already-loaded instance.

    Uses threading.Lock, not asyncio.Lock — get_model() runs inside real
    OS threads (warm-up daemon thread, run_in_executor thread pool
    workers), not directly on the asyncio event loop.

    Before attempting to load, checks the HF cache for required files.
    If the cache is incomplete (the exact failure mode found on
    WORKSTATION 2026-08-18), logs a specific error naming the missing
    files and raises EmbeddingCacheIncompleteError rather than allowing
    SentenceTransformer to fail with an opaque or hanging error."""
    global _model, _model_load_error
    if _model is not None:
        return _model
    with _model_lock:
        if _model is None:
            # Cache completeness check — fail loud and specific before
            # attempting to load, rather than letting SentenceTransformer
            # produce an opaque error or hang on a network call.
            embed_ok, embed_missing = _check_cache_completeness(
                "nomic-ai/nomic-embed-text-v1.5",
                _EMBED_MODEL_REQUIRED_FILES,
            )
            if not embed_ok:
                if embed_missing:
                    msg = (
                        f"HuggingFace cache for nomic-ai/nomic-embed-text-v1.5 "
                        f"is incomplete. Missing files: {', '.join(embed_missing)}. "
                        f"The cache directory exists but these files are absent — "
                        f"likely a partial download or interrupted cache copy. "
                        f"Re-download the model or restore the missing files."
                    )
                else:
                    msg = (
                        f"HuggingFace cache for nomic-ai/nomic-embed-text-v1.5 "
                        f"not found. The cache directory does not exist. "
                        f"Download the model first: "
                        f"huggingface-cli download nomic-ai/nomic-embed-text-v1.5"
                    )
                _model_load_error = msg
                logger.error(msg)
                raise EmbeddingCacheIncompleteError(msg)

            backbone_ok, backbone_missing = _check_cache_completeness(
                "nomic-ai/nomic-bert-2048",
                _BACKBONE_MODEL_REQUIRED_FILES,
            )
            if not backbone_ok:
                if backbone_missing:
                    msg = (
                        f"HuggingFace cache for nomic-ai/nomic-bert-2048 "
                        f"(backbone model) is incomplete. Missing files: "
                        f"{', '.join(backbone_missing)}. This model is loaded "
                        f"via trust_remote_code and requires its custom .py files."
                    )
                else:
                    msg = (
                        f"HuggingFace cache for nomic-ai/nomic-bert-2048 "
                        f"(backbone model) not found. Download it first: "
                        f"huggingface-cli download nomic-ai/nomic-bert-2048"
                    )
                _model_load_error = msg
                logger.error(msg)
                raise EmbeddingCacheIncompleteError(msg)

            from sentence_transformers import SentenceTransformer
            _model = SentenceTransformer(
                "nomic-ai/nomic-embed-text-v1.5", trust_remote_code=True
            )
            _model_load_error = None
        return _model


def embed_document(text: str) -> list[float]:
    """Embed stored content with the required 'search_document: ' prefix."""
    return get_model().encode(
        f"search_document: {text}", normalize_embeddings=True
    ).tolist()


def embed_query(text: str) -> list[float]:
    """Embed a search query with the required 'search_query: ' prefix."""
    return get_model().encode(
        f"search_query: {text}", normalize_embeddings=True
    ).tolist()


def embed_documents_batch(texts: list[str]) -> list[list[float]]:
    """Batch-embed multiple documents in one call. Genuinely faster than
    N separate calls. Prepends 'search_document: ' to each text."""
    prefixed = [f"search_document: {t}" for t in texts]
    vectors = get_model().encode(prefixed, normalize_embeddings=True)
    return [v.tolist() for v in vectors]


async def embed_query_async(text: str, timeout: float = 30.0) -> list[float]:
    """Async wrapper: dispatch the blocking embed_query call to a thread
    executor with a real timeout. 30s is deliberately generous — well above
    the ~12-26s real load times measured, with margin for cold starts."""
    loop = asyncio.get_event_loop()
    try:
        return await asyncio.wait_for(
            loop.run_in_executor(None, embed_query, text),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        raise EmbeddingTimeoutError(
            f"Embedding query did not complete within {timeout}s"
        )


async def embed_documents_batch_async(
    texts: list[str], timeout: float = 30.0
) -> list[list[float]]:
    """Async wrapper: dispatch the blocking batch embed to a thread executor
    with a real timeout. Same 30s budget as single embed."""
    loop = asyncio.get_event_loop()
    try:
        return await asyncio.wait_for(
            loop.run_in_executor(None, embed_documents_batch, texts),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        raise EmbeddingTimeoutError(
            f"Embedding batch did not complete within {timeout}s"
        )


def _token_count(text: str) -> int:
    """Count tokens using the model's own tokenizer, not a character estimate."""
    tokenizer = get_model().tokenizer
    return len(tokenizer.encode(text))


def chunk_content(text: str, max_tokens: int = 4000) -> list[str]:
    """Splits on real structural boundaries first ('---' section dividers,
    matching this codebase's own memory-writing convention), falling back to
    paragraph splits only when a section itself still exceeds max_tokens.

    Uses the model's own tokenizer for the actual cutoff decision — not a
    character-count approximation. max_tokens=4000 is deliberately conservative,
    well under the model's 8192 limit, leaving real margin for tokenizer
    estimation error.
    """
    if not text or not text.strip():
        return [text] if text else []

    # Step 1: Split on structural section dividers ('---' on its own line)
    import re
    sections = re.split(r'\n\s*---\s*\n', text)

    chunks: list[str] = []

    for section in sections:
        section = section.strip()
        if not section:
            continue

        section_tokens = _token_count(section)

        if section_tokens <= max_tokens:
            chunks.append(section)
        else:
            # Step 2: Fallback — split oversized section into paragraphs
            paragraphs = section.split('\n\n')
            current_chunk = ""
            current_tokens = 0

            for para in paragraphs:
                para = para.strip()
                if not para:
                    continue

                para_tokens = _token_count(para)

                if para_tokens > max_tokens:
                    # Single paragraph exceeds limit — hard split by sentences
                    if current_chunk:
                        chunks.append(current_chunk.strip())
                        current_chunk = ""
                        current_tokens = 0
                    # Split very long paragraph by sentence boundaries
                    sentences = re.split(r'(?<=[.!?])\s+', para)
                    for sent in sentences:
                        sent = sent.strip()
                        if not sent:
                            continue
                        sent_tokens = _token_count(sent)
                        if current_tokens + sent_tokens <= max_tokens:
                            current_chunk = (current_chunk + "\n\n" + sent).strip() if current_chunk else sent
                            current_tokens += sent_tokens
                        else:
                            if current_chunk:
                                chunks.append(current_chunk.strip())
                            current_chunk = sent
                            current_tokens = sent_tokens
                elif current_tokens + para_tokens <= max_tokens:
                    current_chunk = (current_chunk + "\n\n" + para).strip() if current_chunk else para
                    current_tokens += para_tokens
                else:
                    if current_chunk:
                        chunks.append(current_chunk.strip())
                    current_chunk = para
                    current_tokens = para_tokens

            if current_chunk:
                chunks.append(current_chunk.strip())

    return chunks if chunks else [text]


def vector_to_blob(vector: list[float]) -> bytes:
    """Serialize a float vector to a compact BLOB (little-endian float32)."""
    import numpy as np
    return np.array(vector, dtype=np.float32).tobytes()


def blob_to_vector(blob: bytes) -> list[float]:
    """Deserialize a BLOB back to a float vector."""
    import numpy as np
    return np.frombuffer(blob, dtype=np.float32).tolist()


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """Cosine similarity for pre-normalized vectors (dot product = cosine)."""
    import numpy as np
    a_arr, b_arr = np.array(a, dtype=np.float32), np.array(b, dtype=np.float32)
    return float(np.dot(a_arr, b_arr))
