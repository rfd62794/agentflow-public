"""The free lane's few-shot retrieval: labelled past cases in the prompt
(Free_Lane_Fewshot_Retrieval).

Windsurf's advantage was training on where humans intervened; the no-compute
version is retrieval at inference. For a gated-on free-lane call this module
finds the handful of past cases most like the one being asked - each carrying
the outcome Robert or the harness recorded - and renders them as a block the
prompt leads with. The free models are prompted generalists; the labelled
history is the specialisation. `agentflow free outcomes` then splits precision
by the `fewshot` count each verdict row recorded, so the ramp measures whether
the block helped, kind by kind, the way it measures everything else.

The shape is deliberately seam-first, the precheck.py discipline: `cases`,
`nearest` and `render` are pure over injected rows and an injected `embed`
callable - no ledger, no settings, no model load anywhere inside them. The
production wiring (`default_pool`, `default_embed`, `attach`) holds the
filesystem and the optional `agentflow-memory[embeddings]` import; every one
of its failure modes returns the prompt untouched with k = 0 - a dead index
is no block, never a dead call. `agentflow-memory` is imported lazily and
only inside `default_embed`, exactly like context_pack's adapters: it is a
workspace sibling, not a declared dependency of this package.

Nothing here names a secret or a person outside the queue: case inputs are
the redacted 600-char heads the lane already sent (recorded on the verdict
row at emit - and only while the flag is on), and `render` passes the whole
block back through the shared scrub pass at the boundary. The pool is
protected-repo aware the way the promotion gate is, one layer stricter: a
case must name an explicit, non-protected repo in its id, so ids with no
`<repo>/` part (mail-draft:<day>:<hash>, eval-digest:<day>) never pool - a
row that cannot name its repo cannot prove it is not a protected one.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from agentflow_loop.judge_redact import redact
from agentflow_loop.scrub import scrub_home_paths

#: The input summary's cap: the redacted head the lane already sends.
HEAD_CHARS = 600

#: The labelled-case floor: below this the kind's prompts stay unchanged and
#: the verdict row records fewshot 0 - the same "no promotion on a hunch"
#: posture the ramp takes.
MIN_CASES = 20

#: The default retrieval width: the handful of nearest cases a prompt gets.
DEFAULT_K = 5

#: The rendered block's header line.
_HEADER = "Past cases like this one and their recorded outcomes:"


def enabled(settings) -> bool:
    """[free] fewshot = true - off by default this phase; the outcomes
    report's with/without split is how Robert decides to turn it on."""
    return bool((getattr(settings, "free", None) or {}).get("fewshot"))


def input_head(text, *, secrets_file=None) -> str:
    """A case's input summary: the redacted head the lane already sends,
    capped at HEAD_CHARS. scrub_home_paths rides along - this head is
    egress (it is stored on the verdict row and later re-sent inside the
    block), and home-path usernames are the one mask the shared scrub
    deliberately does not apply at write time."""
    return scrub_home_paths(
        redact(str(text or ""), secrets_file))[:HEAD_CHARS]


def directive_of(prediction_id) -> str:
    """A case's no-leakage identity. <workload>:<repo>/<file>:<key> reduces
    to <repo>/<file> - a fresh sha on the same queue row is still the same
    directive; ids with no repo/file part keep their whole tail
    (mail-draft:<day>:<hash> -> <day>:<hash>, eval-digest:<day> -> <day>)."""
    rest = str(prediction_id or "").split(":", 1)
    tail = rest[1] if len(rest) == 2 else rest[0]
    repo, sep, file_key = tail.partition("/")
    if sep:
        file_part, _c, _key = file_key.rpartition(":")
        return f"{repo}/{file_part or file_key}"
    return tail


def _repo_part(prediction_id):
    """The id's explicit repo - <workload>:<repo>/<file>:<key> yields
    <repo>; an id whose tail has no '/' (mail-draft:<day>:<hash>,
    eval-digest:<day>) yields None - it names no repo at all."""
    tail = str(prediction_id or "").split(":", 1)[-1]
    repo, sep, _rest = tail.partition("/")
    # `sep` alone is not enough: 'review-triage:/z.py:k3' partitions to an
    # EMPTY repo part, and '' is not a repo name - an id that cannot name
    # its repo cannot prove it is not a protected one either.
    return repo if (sep and repo) else None


def cases(kind, *, human_signal, outcomes, protected=None) -> list:
    """The pool for a kind (the workload name the outcome rows carry):
    {id, directive, input, outcome, date} per prediction row that has an
    input head AND a recorded label. A human-signal row naming the
    prediction (source_kind == kind, source_id == id) is the label when one
    exists - Robert's verdict outranks the joiner's, the exact-key rule -
    else the joined outcome row's verdict. Unlabelled rows and rows with no
    input head never enter: there is nothing to teach from and nothing to
    embed.

    Protected-repo defense-in-depth (promotion-gate parity, one notch
    stricter): a row enters only when its id names an explicit repo part
    that is not in `protected`. Rows with no repo part at all are refused
    with the protected ones - the pool fails closed on anything that cannot
    prove which repo it belongs to."""
    kind = str(kind)
    protected = frozenset(protected or ())
    verdicts: dict[str, dict] = {}
    for row in outcomes or []:
        if str(row.get("workload") or "") == kind \
                and row.get("outcome") is not None                 and not row.get("shadow"):
            verdicts[str(row.get("id"))] = row        # latest outcome line wins
    signals: dict[str, dict] = {}
    for row in human_signal or []:
        if str(row.get("actor_class") or "human") != "human":
            continue                      # an overseer's stamp is not a label
        if str(row.get("source_kind") or "") == kind and row.get("source_id"):
            signals[str(row["source_id"])] = row      # ledger order: newest wins
    pool = []
    for row in outcomes or []:
        if str(row.get("workload") or "") != kind \
                or row.get("outcome") is not None or not row.get("id")                 or row.get("shadow"):
            continue            # live prediction rows only (no shadow replay)
        ident = str(row["id"])
        repo = _repo_part(ident)
        if repo is None or repo in protected:
            continue    # no provable non-protected repo: refused
        head = str(row.get("input_head") or "")
        if not head:
            continue
        signal, verdict = signals.get(ident), verdicts.get(ident)
        if signal is not None:
            outcome = str(signal.get("kind") or "")
            date = str(signal.get("ts") or signal.get("at")
                       or row.get("at") or "")
        elif verdict is not None:
            outcome = str(verdict.get("outcome") or "")
            date = str(verdict.get("at") or row.get("at") or "")
        else:
            continue                                  # unlabelled
        if not outcome:
            continue
        pool.append({"id": ident, "directive": directive_of(ident),
                     "input": head, "outcome": outcome, "date": date})
    return pool


def _cosine(a, b) -> float:
    """Pure-python cosine similarity - the memory-search embedding returns
    normalized vectors, but staying norm-free keeps the injected `embed`
    seam honest for any callable a test hands it."""
    num = sum(x * y for x, y in zip(a, b))
    da = sum(x * x for x in a) ** 0.5
    db = sum(y * y for y in b) ** 0.5
    return num / (da * db) if da and db else 0.0


def _vec(raw) -> list:
    try:
        return [float(x) for x in raw]
    except (TypeError, ValueError):
        return []


def nearest(pool, query, k=DEFAULT_K, *, embed) -> list:
    """The k pool cases most similar to `query` by the memory-search
    embedding, each returned with its `score`. `query` is {"text", "id",
    "directive"} (a bare string reads as {"text": it}); `embed` is a
    text -> vector callable, or an object exposing query(text) and
    document(text) for a model with asymmetric prefixes (the memory
    model's search_query:/search_document: split) - a plain callable
    serves both sides.

    No leakage, mandatory: a case whose directive (or id) matches the
    query's never returns - a case may never be its own example."""
    if embed is None or not pool:
        return []
    if not isinstance(query, dict):
        query = {"text": str(query)}
    qdir = str(query.get("directive") or "")
    qid = str(query.get("id") or "")
    kept = [c for c in pool if str(c.get("directive") or "") != qdir
            and str(c.get("id") or "") != qid]
    if not kept:
        return []
    embed_query = getattr(embed, "query", embed)
    embed_document = getattr(embed, "document", embed)
    qv = _vec(embed_query(str(query.get("text") or "")))
    if not qv:
        return []
    scored = [(_cosine(qv, _vec(embed_document(str(c.get("input") or "")))), c)
              for c in kept]
    scored.sort(key=lambda pair: pair[0], reverse=True)   # stable: ties keep order
    return [{**c, "score": score}
            for score, c in scored[:max(0, int(k))]]


def render(selected, *, secrets_file=None) -> str:
    """The block the prompt leads with: one case per paragraph, the case's
    outcome last. Everything in the block passes the shared redact plus
    the egress-only home-path mask - the inputs were recorded redacted,
    and the whole rendered block is scrubbed again at this boundary so the
    rule holds wherever the cases came from. Never raises: a scrub failure
    is no block, never an unscrubbed one and never a dead caller."""
    paragraphs = []
    for case in selected or []:
        head = str(case.get("input") or "").strip()
        if not head:
            continue
        outcome = str(case.get("outcome") or "")
        date = str(case.get("date") or "")[:10]
        tail = f"Outcome: {outcome}" + (f" ({date})" if date else "")
        paragraphs.append(f"{head}\n{tail}")
    if not paragraphs:
        return ""
    try:
        return scrub_home_paths(
            redact(_HEADER + "\n\n" + "\n\n".join(paragraphs) + "\n\n",
                   secrets_file))
    except Exception:                                   # noqa: BLE001
        return ""


# ---- the production wiring ----------------------------------------------------


def default_pool(settings, kind) -> list:
    """cases() over the install's own ledgers: the human-signal ledger (the
    labels) and <state_dir>/free/free_outcomes.jsonl. A state_dir-less
    settings or an unreadable ledger yields an empty pool - an unreadable
    index is no cases, never a raised attach."""
    state_dir = getattr(settings, "state_dir", None)
    if not state_dir:
        return []
    try:
        from agentflow_loop import ledgers
        signals, _bad = ledgers.read(state_dir, "human-signal")
    except Exception:                                   # noqa: BLE001
        signals = []
    try:
        from agentflow_free import outcomes as oc
        rows = oc.rows(Path(state_dir) / "free" / oc.OUTCOMES_FILE)
    except Exception:                                   # noqa: BLE001
        rows = []
    return cases(kind, human_signal=signals, outcomes=rows,
                 protected=getattr(settings, "protected", None))


def default_embed():
    """The memory-search embedding as a query/document pair
    (nomic-embed-text-v1.5's asymmetric prefixes live inside
    agentflow_memory.embeddings - this lane reuses that path rather than
    adding a second embedding mechanism). None when the optional
    `embeddings` extra or the cached model is absent - attach() then
    records fewshot 0, the same shape as disabled."""
    try:
        from agentflow_memory import embeddings
        if not embeddings.embeddings_available():
            return None
        return SimpleNamespace(query=embeddings.embed_query,
                               document=embeddings.embed_document)
    except Exception:                                   # noqa: BLE001
        return None


def attach(settings, item, prompt, *, load_pool=None, embed=None):
    """The lane client's few-shot gate, called where a workload-tagged
    item's prompt meets the ask. Returns (prompt, k): with [free] fewshot
    on AND the kind's pool at the MIN_CASES floor, render(nearest(...))
    prepends and k counts the cases attached; every other path - off,
    under the floor, a workload-less item, a missing embed, a raised seam -
    returns the prompt untouched with k = 0, the value the verdict row
    records. The query and the stored case heads are the same thing: the
    redacted head of the prompt BEFORE this block - so a stored case never
    embeds a previous block. Never raises: attach's callers (free_fill._ask,
    free_ramp_emit.mail_draft) sit outside any try, so the WHOLE body lives
    in one - a non-dict settings.free or item, a pool seam answering a
    non-sized object, a raising embed or scrub all degrade to (base, 0),
    never a dead ask."""
    try:
        base = str(prompt or "")
    except Exception:                                   # noqa: BLE001
        base = ""
    try:
        if not enabled(settings):
            return base, 0
        kind = str((item or {}).get("workload") or "")
        if not kind:
            return base, 0
        pool = (load_pool or default_pool)(settings, kind)
        if len(pool or ()) < MIN_CASES:
            return base, 0
        secrets_file = getattr(settings, "secrets_file", None)
        ident = str((item or {}).get("id") or "")
        # Everything inside can raise - input_head scrubs, embed loads a
        # model, nearest does arithmetic - and so can everything above:
        # enabled() on a non-dict [free], .get on a non-dict item, len() on
        # a pool seam's answer. ANY error is (base, 0).
        query = {"text": input_head(base, secrets_file=secrets_file),
                 "directive": directive_of(ident), "id": ident}
        fn = embed if embed is not None else default_embed()
        picked = nearest(pool, query, embed=fn)
        block = render(picked, secrets_file=secrets_file)
    except Exception:                                   # noqa: BLE001
        return base, 0
    if not block:
        return base, 0
    return block + base, len(picked)
