"""free_fewshot: labelled past cases in the free-lane prompt
(Free_Lane_Fewshot_Retrieval).

Everything model- or machine-touching is injected or faked: `embed` is a
deterministic word-count vector over a tiny vocabulary, pools and ledger
rows are plain dict fixtures, ledgers live under tmp_path through
outcomes' own writers, and no provider call happens anywhere in this
file.
"""

from datetime import datetime
from types import SimpleNamespace

import pytest

from agentflow_free import outcomes
from agentflow_loop import (free_fewshot, free_outcomes_report,
                            free_ramp_emit)

NOW = datetime(2026, 10, 11, 12, 0, 0)

VOCAB = ("alpha", "beta", "gamma", "delta", "epsilon")


def _embed(text):
    """A deterministic fake embedding: per-vocabulary word counts, so
    'similar' means word overlap - no model load anywhere."""
    words = str(text).lower().split()
    return [float(words.count(w)) for w in VOCAB]


def _settings(tmp_path, fewshot=None):
    free = {}
    if fewshot is not None:
        free["fewshot"] = fewshot
    return SimpleNamespace(state_dir=tmp_path / "state", free=free,
                           secrets_file=None)


def _ledger(settings):
    return settings.state_dir / "free" / outcomes.OUTCOMES_FILE


def _case(ident, head, outcome="correct", date="2026-10-10"):
    return {"id": ident, "directive": free_fewshot.directive_of(ident),
            "input": head, "outcome": outcome, "date": date}


def _ctx(**kw):
    base = dict(directive=lambda repo, file: None,
                head_commit=lambda d: None,
                verify_report=lambda repo, branch, sha: None,
                death_events=[], unknowns=[],
                draft_status=lambda sig: None, now=NOW)
    base.update(kw)
    return SimpleNamespace(**base)


# ---- cases: the labelled pool ------------------------------------------------


def test_cases_labels_pool():
    signals = [
        {"source_kind": "review-triage",
         "source_id": "review-triage:R/F.md:a1",
         "kind": "edit", "ts": "2026-10-10T09:00:00"},
    ]
    ledger = [
        {"workload": "review-triage", "id": "review-triage:R/F.md:a1",
         "prediction": "PASS", "outcome": None,
         "at": "2026-10-10T08:00:00", "input_head": "diff one"},
        {"workload": "review-triage", "id": "review-triage:R/G.md:b2",
         "prediction": "FLAG", "outcome": None,
         "at": "2026-10-10T08:05:00", "input_head": "diff two"},
        {"workload": "review-triage", "id": "review-triage:R/G.md:b2",
         "outcome": "correct", "at": "2026-10-10T10:00:00"},
        # unresolved - no label anywhere, never a case
        {"workload": "review-triage", "id": "review-triage:R/H.md:c3",
         "prediction": "PASS", "outcome": None,
         "at": "2026-10-10T08:10:00", "input_head": "diff three"},
        # no input head - nothing to embed, never a case
        {"workload": "review-triage", "id": "review-triage:R/I.md:d4",
         "prediction": "FLAG", "outcome": None,
         "at": "2026-10-10T08:15:00"},
        # a different kind never leaks in
        {"workload": "blocked-classify", "id": "blocked-classify:R/J.md:r1",
         "prediction": "unknown", "outcome": None,
         "at": "2026-10-10T08:20:00", "input_head": "log head"},
        # a protected repo's labelled row never enters the pool
        {"workload": "review-triage", "id": "review-triage:SecretRepo/K.md:p1",
         "prediction": "PASS", "outcome": None,
         "at": "2026-10-10T08:25:00", "input_head": "protected diff"},
        {"workload": "review-triage", "id": "review-triage:SecretRepo/K.md:p1",
         "outcome": "correct", "at": "2026-10-10T10:30:00"},
        # a repo-less id (mail-draft shape) names no repo - refused too
        {"workload": "review-triage", "id": "review-triage:2026-10-10:o1",
         "prediction": "PASS", "outcome": None,
         "at": "2026-10-10T08:30:00", "input_head": "orphan diff"},
        {"workload": "review-triage", "id": "review-triage:2026-10-10:o1",
         "outcome": "correct", "at": "2026-10-10T10:35:00"},
    ]
    pool = free_fewshot.cases("review-triage", human_signal=signals,
                              outcomes=ledger, protected={"SecretRepo"})
    by_id = {c["id"]: c for c in pool}
    assert set(by_id) == {"review-triage:R/F.md:a1",
                          "review-triage:R/G.md:b2"}
    # the human signal outranks the harness joiner - Robert's label wins
    assert by_id["review-triage:R/F.md:a1"]["outcome"] == "edit"
    assert by_id["review-triage:R/F.md:a1"]["date"] == "2026-10-10T09:00:00"
    assert by_id["review-triage:R/G.md:b2"]["outcome"] == "correct"
    assert by_id["review-triage:R/G.md:b2"]["date"] == "2026-10-10T10:00:00"
    assert by_id["review-triage:R/G.md:b2"]["directive"] == "R/G.md"


def test_shadow_rows_never_enter_the_pool():
    """PR #813 round 3: a shadow replay's prediction carries input_head -
    without the shadow filters its scrubbed head could pool as a live
    few-shot case. Shadow rows - prediction AND verdict - are skipped, so
    a shadow pair never pools and a shadow verdict never labels a live
    prediction's key."""
    ledger = [
        # a shadow pair: prediction carrying input_head + its verdict
        {"workload": "review-triage", "id": "review-triage:R/S.md:s1",
         "prediction": "PASS", "outcome": None,
         "input_head": "shadow diff", "shadow": True,
         "at": "2026-10-10T08:00:00"},
        {"workload": "review-triage", "id": "review-triage:R/S.md:s1",
         "outcome": "correct", "shadow": True,
         "at": "2026-10-10T10:00:00"},
        # a live prediction whose only 'verdict' is the shadow row above's
        # id - it stays unlabelled, never a case
        {"workload": "review-triage", "id": "review-triage:R/T.md:l1",
         "prediction": "FLAG", "outcome": None,
         "input_head": "live diff",
         "at": "2026-10-10T08:05:00"},
        {"workload": "review-triage", "id": "review-triage:R/T.md:l1",
         "outcome": "correct", "shadow": True,
         "at": "2026-10-10T10:05:00"},
    ]
    pool = free_fewshot.cases("review-triage", human_signal=[],
                              outcomes=ledger, protected=set())
    assert pool == []


def test_directive_of_shapes():
    assert free_fewshot.directive_of("review-triage:R/F.md:abc") == "R/F.md"
    assert free_fewshot.directive_of("blocked-classify:R/F.md:run7") == "R/F.md"
    assert free_fewshot.directive_of("mail-draft:2026-10-10:h1") == \
        "2026-10-10:h1"
    assert free_fewshot.directive_of("eval-digest:2026-10-10") == "2026-10-10"
    assert free_fewshot.directive_of("skeletal-draft:sig:2026-10-10") == \
        "sig:2026-10-10"


# ---- nearest: k most similar, never its own directive --------------------------


def test_nearest_excludes_self():
    pool = [
        _case("review-triage:R/F.md:aaa", "alpha alpha beta diff"),
        _case("review-triage:R/G.md:bbb", "alpha alpha alpha gamma"),
        _case("review-triage:R/H.md:ccc", "delta delta epsilon"),
    ]
    query = {"text": "alpha alpha gamma",
             "directive": free_fewshot.directive_of("review-triage:R/G.md:ddd"),
             "id": "review-triage:R/G.md:ddd"}
    picked = free_fewshot.nearest(pool, query, k=5, embed=_embed)
    ids = [c["id"] for c in picked]
    # the same-directive case - a fresh sha on R/G.md - never returns
    assert "review-triage:R/G.md:bbb" not in ids
    # similarity ordering: the alpha+beta case beats the unrelated one
    assert ids == ["review-triage:R/F.md:aaa", "review-triage:R/H.md:ccc"]
    assert picked[0]["score"] > picked[1]["score"]
    # k bounds the result, and a bare-string query still works
    one = free_fewshot.nearest(pool, "alpha alpha gamma", k=1, embed=_embed)
    assert len(one) == 1
    # an empty pool and a missing embed both yield no cases
    assert free_fewshot.nearest([], query, embed=_embed) == []
    assert free_fewshot.nearest(pool, query, embed=None) == []


# ---- gating and the verdict row -------------------------------------------------


def test_gating_and_row(tmp_path):
    s = _settings(tmp_path, fewshot=True)
    item = {"workload": "review-triage", "id": "review-triage:R/F.md:new",
            "prompt": "the base prompt"}
    pool = [_case(f"review-triage:R/O{i}.md:{i}", f"alpha alpha case {i}")
            for i in range(20)]

    # off by default: prompt untouched, k = 0
    off = _settings(tmp_path / "off")
    assert free_fewshot.attach(off, item, "the base prompt",
                               load_pool=lambda st, kind: pool,
                               embed=_embed) == ("the base prompt", 0)
    # under the 20-case floor: same shape even with the flag on
    assert free_fewshot.attach(s, item, "the base prompt",
                               load_pool=lambda st, kind: pool[:19],
                               embed=_embed) == ("the base prompt", 0)
    # a workload-less item never carries the block
    assert free_fewshot.attach(s, {"kind": "draft"}, "p",
                               load_pool=lambda st, kind: pool,
                               embed=_embed) == ("p", 0)
    # enabled and over the floor: the render block leads, k is the count
    prompt, k = free_fewshot.attach(s, item, "the base prompt",
                                  load_pool=lambda st, kind: pool,
                                  embed=_embed)
    assert prompt.startswith("Past cases like this one")
    assert prompt.endswith("the base prompt")
    assert k == 5

    # the verdict row records fewshot + the redacted input head via serve()
    item2 = {"workload": "review-triage", "kind": "review",
             "id": "review-triage:R/F.md:new2", "key": "k2",
             "prompt": "the base prompt"}
    free_ramp_emit.serve(s, NOW, "reviews", item2, True, "VERDICT: PASS",
                         {"model": "m", "provider": "p", "fewshot": k})
    rows = outcomes.predictions(_ledger(s), "review-triage")
    assert len(rows) == 1
    assert rows[0]["fewshot"] == k
    assert rows[0]["input_head"] == "the base prompt"

    # off still records fewshot: 0 - the report's split needs the zero -
    # but no input_head: the head is new prompt data at rest, written only
    # while the flag is on
    free_ramp_emit.serve(off, NOW, "reviews",
                         {**item2, "id": "review-triage:R/F.md:new3"},
                         True, "VERDICT: PASS", {"model": "m"})
    rows = outcomes.predictions(_ledger(off), "review-triage")
    assert rows[0]["fewshot"] == 0
    assert "input_head" not in rows[0]


def test_gating_end_to_end_through_default_pool(tmp_path):
    """The real pool path: attach's default_pool reads the ledgers it reads
    in production, so a ledger with 20 labelled review-triage cases over
    the floor puts the block on the live prompt - while a protected-repo
    row in the same ledger is filtered before it can ever render."""
    s = _settings(tmp_path, fewshot=True)
    s.protected = frozenset({"SecretRepo"})
    path = _ledger(s)
    for i in range(20):
        outcomes.record_prediction(
            path, workload="review-triage",
            id=f"review-triage:R/O{i}.md:x{i}", prediction="PASS",
            input_head=f"alpha alpha diff {i}", at=NOW)
        outcomes.record_outcome(path, workload="review-triage",
                                id=f"review-triage:R/O{i}.md:x{i}",
                                outcome="correct", at=NOW)
    outcomes.record_prediction(
        path, workload="review-triage",
        id="review-triage:SecretRepo/P.md:xp", prediction="PASS",
        input_head="alpha alpha alpha protected diff", at=NOW)
    outcomes.record_outcome(path, workload="review-triage",
                            id="review-triage:SecretRepo/P.md:xp",
                            outcome="correct", at=NOW)
    prompt, k = free_fewshot.attach(
        s, {"workload": "review-triage", "id": "review-triage:R/New.md:y"},
        "alpha alpha the base prompt", embed=_embed)
    assert prompt.startswith("Past cases like this one")
    assert prompt.endswith("alpha alpha the base prompt")
    assert k == 5
    assert "protected diff" not in prompt


def test_repo_less_workload_never_pools(tmp_path):
    """mail-draft's ids carry no <repo>/ part, so its labelled history is
    refused outright (a row that cannot name its repo cannot prove it is
    not a protected one): the prompt is the bare MAIL_PROMPT and the
    verdict row records fewshot 0 - plus input_head, since the flag is on
    and recording is gated on the flag, not on k."""
    s = _settings(tmp_path, fewshot=True)
    path = _ledger(s)
    for i in range(20):
        outcomes.record_prediction(
            path, workload="mail-draft",
            id=f"mail-draft:2026-10-{i + 1:02d}:h{i}", prediction="sha256:x",
            input_head=f"alpha alpha body {i}", at=NOW)
        outcomes.record_outcome(path, workload="mail-draft",
                                id=f"mail-draft:2026-10-{i + 1:02d}:h{i}",
                                outcome="correct", at=NOW)
    seen = {}

    def spy(kind, prompt, item):
        seen["prompt"] = prompt
        return True, "tightened", {"model": "m", "provider": "p"}

    body = "\n".join(f"alpha body line {i}" for i in range(25))
    info = free_ramp_emit.mail_draft(s, body, now=NOW, ask=spy, embed=_embed)
    assert info is not None and info["stage"] == "advisory"
    assert seen["prompt"] == free_ramp_emit.MAIL_PROMPT.format(body=body)
    row = outcomes.predictions(path, "mail-draft")[-1]
    assert row["fewshot"] == 0
    assert row["input_head"].startswith("Draft a shorter version")


# ---- render: redacted, outcome last ----------------------------------------------


def test_render_block_shape_and_redaction():
    case = _case("review-triage:R/F.md:a",
                 "diff body with api_key=sk-secret123", "wrong", "2026-10-09")
    block = free_fewshot.render([case])
    assert block.startswith("Past cases like this one")
    # one case per paragraph, outcome last
    assert block.rstrip().endswith("Outcome: wrong (2026-10-09)")
    # everything in the block passed redact
    assert "sk-secret123" not in block
    assert free_fewshot.render([]) == ""


def test_render_and_attach_survive_a_raising_scrub(tmp_path, monkeypatch):
    """scrub_text can raise, and attach()/render() are called outside any
    try by free_fill._ask and free_ramp_emit.mail_draft - so a raising
    scrub degrades to no block / (base, 0), never a propagated error and
    never an unscrubbed block."""
    def boom(text, secrets_file=None):
        raise RuntimeError("scrub exploded")

    monkeypatch.setattr(free_fewshot, "redact", boom)
    case = _case("review-triage:R/F.md:a", "alpha alpha diff", "correct")
    assert free_fewshot.render([case]) == ""

    s = _settings(tmp_path, fewshot=True)
    pool = [_case(f"review-triage:R/O{i}.md:x{i}", f"alpha alpha case {i}")
            for i in range(20)]
    item = {"workload": "review-triage", "id": "review-triage:R/N.md:y"}
    # input_head() hits the same raising scrub inside attach's try
    assert free_fewshot.attach(s, item, "the base prompt",
                               load_pool=lambda st, kind: pool,
                               embed=_embed) == ("the base prompt", 0)
    # and the mail_draft call site - which wraps none of this - survives
    body = "\n".join(f"alpha body line {i}" for i in range(25))
    info = free_ramp_emit.mail_draft(
        s, body, now=NOW,
        ask=lambda kind, prompt, item: (True, "tightened", {"model": "m"}),
        embed=_embed)
    assert info is not None and info["draft"] == "tightened"


# ---- the outcomes report splits by fewshot ---------------------------------------


def test_report_split(tmp_path):
    s = _settings(tmp_path)
    path = _ledger(s)
    for i, (fs, verdict) in enumerate([(2, "correct"), (3, "correct"),
                                     (0, "wrong"), (0, "correct")]):
        ident = f"review-triage:R/F{i}.md:x{i}"
        outcomes.record_prediction(path, workload="review-triage", id=ident,
                                   prediction="PASS", fewshot=fs,
                                   input_head=f"head {i}", at=NOW)
        outcomes.record_outcome(path, workload="review-triage", id=ident,
                                outcome=verdict, at=NOW)
    summary = free_outcomes_report.summarize(outcomes.rows(path), NOW, 30)
    split = summary["review-triage"]["fewshot"]
    assert split["on"] == (pytest.approx(1.0), 2)
    assert split["off"] == (pytest.approx(0.5), 2)
    text = free_outcomes_report.text(s, now=NOW, ctx=_ctx())
    assert "few-shot (precision on vs off" in text
    line = next(l for l in text.splitlines()
                if l.startswith("review-triage") and " on " in l)
    assert "on 1.00 (n=2)" in line and "off 0.50 (n=2)" in line


# ---- off is byte-identical; the head lands scrubbed and only while enabled ------


def test_fewshot_off_returns_prompt_byte_identical(tmp_path):
    """Off is a pure passthrough: the prompt comes back byte-identical with
    k = 0, and the pool and embed seams are never even touched."""
    off = _settings(tmp_path, fewshot=False)

    def never(*a, **kw):
        raise AssertionError("seams must not run while fewshot is off")

    prompt = "first line\n\nsecond line - café · Ω\nthird"
    item = {"workload": "review-triage", "id": "review-triage:R/F.md:x"}
    assert free_fewshot.attach(off, item, prompt, load_pool=never,
                               embed=never) == (prompt, 0)


def test_input_head_recorded_only_while_enabled(tmp_path):
    """input_head is new prompt data at rest: serve() writes it only while
    [free] fewshot is on; off records the row with fewshot 0 and no head,
    byte-identical to a pre-fewshot row's shape."""
    on = _settings(tmp_path / "on", fewshot=True)
    off = _settings(tmp_path / "off", fewshot=False)
    item = {"workload": "review-triage", "kind": "review",
            "id": "review-triage:R/F.md:h", "key": "kh",
            "prompt": "the prompt body"}
    free_ramp_emit.serve(on, NOW, "reviews", item, True, "VERDICT: PASS",
                         {"model": "m"})
    free_ramp_emit.serve(off, NOW, "reviews", item, True, "VERDICT: PASS",
                         {"model": "m"})
    on_row = outcomes.predictions(_ledger(on), "review-triage")[0]
    off_row = outcomes.predictions(_ledger(off), "review-triage")[0]
    assert on_row["input_head"] == "the prompt body"
    assert off_row["fewshot"] == 0
    assert "input_head" not in off_row


def test_serve_records_a_scrubbed_input_head(tmp_path):
    """The recorded head is scrubbed at write, same rule as the rendered
    block - a second secret shape past api_key=sk-: URL userinfo and a
    hinted mid-line assignment."""
    s = _settings(tmp_path, fewshot=True)
    item = {"workload": "review-triage", "kind": "review",
            "id": "review-triage:R/F.md:s1", "key": "ks",
            "prompt": "diff mentions https://user:s3cretp4ss@example.com "
                      "and db_password=hunter2hunter2"}
    free_ramp_emit.serve(s, NOW, "reviews", item, True, "VERDICT: PASS",
                         {"model": "m"})
    head = outcomes.predictions(_ledger(s), "review-triage")[0]["input_head"]
    assert "s3cretp4ss" not in head
    assert "hunter2hunter2" not in head
    assert "db_password" in head


# ---- second-round review fixes -------------------------------------------------


def test_empty_repo_part_is_refused():
    """'<workload>:/<file>:<key>' partitions to an EMPTY repo part - '' is
    not a repo name, so the id is refused with the repo-less ones: a row
    that cannot name its repo cannot prove it is not a protected one."""
    assert free_fewshot._repo_part("review-triage:/z.py:k3") is None
    assert free_fewshot._repo_part("review-triage:R/z.py:k3") == "R"
    assert free_fewshot._repo_part("mail-draft:2026-10-10:h1") is None

    ledger = [
        {"workload": "review-triage", "id": "review-triage:/z.py:k3",
         "prediction": "PASS", "outcome": None,
         "at": "2026-10-10T08:00:00", "input_head": "orphan diff"},
        {"workload": "review-triage", "id": "review-triage:/z.py:k3",
         "outcome": "correct", "at": "2026-10-10T10:00:00"},
    ]
    assert free_fewshot.cases("review-triage", human_signal=[],
                              outcomes=ledger) == []


def test_render_scrubs_bearer_and_user_paths():
    """Two more scrub shapes inside the block: a Bearer credential header
    loses its line, and a home-directory path loses only the username
    segment - the rest of the path stays readable."""
    case = _case("review-triage:R/F.md:a",
                 "Authorization: Bearer tok123\n"
                 "opened C:\\Users\\robert\\Documents\\x.txt "
                 "and /home/robert/proj/a.py")
    block = free_fewshot.render([case])
    assert "tok123" not in block
    assert "robert" not in block
    assert "C:\\Users\\[user]\\Documents\\x.txt" in block
    assert "/home/[user]/proj/a.py" in block


def test_default_pool_excludes_the_configured_protected_repos(tmp_path):
    """An install's opt-in protected set is honoured end to end: labelled
    ProtectedApp and ProtectedLists rows in the real outcomes
    ledger never reach the pool or the prompt."""
    s = _settings(tmp_path, fewshot=True)
    s.protected = frozenset({"ProtectedApp", "ProtectedLists"})
    path = _ledger(s)
    for i in range(20):
        outcomes.record_prediction(
            path, workload="review-triage",
            id=f"review-triage:R/O{i}.md:x{i}", prediction="PASS",
            input_head=f"alpha alpha diff {i}", at=NOW)
        outcomes.record_outcome(path, workload="review-triage",
                                id=f"review-triage:R/O{i}.md:x{i}",
                                outcome="correct", at=NOW)
    for repo in ("ProtectedApp", "ProtectedLists"):
        outcomes.record_prediction(
            path, workload="review-triage",
            id=f"review-triage:{repo}/P.md:xp", prediction="PASS",
            input_head=f"alpha alpha alpha {repo} service diff", at=NOW)
        outcomes.record_outcome(path, workload="review-triage",
                                id=f"review-triage:{repo}/P.md:xp",
                                outcome="correct", at=NOW)
    prompt, k = free_fewshot.attach(
        s, {"workload": "review-triage", "id": "review-triage:R/New.md:y"},
        "alpha alpha the base prompt", embed=_embed)
    assert prompt.startswith("Past cases like this one")
    assert k == 5
    assert "ProtectedApp" not in prompt
    assert "ProtectedLists" not in prompt
    assert "service diff" not in prompt


def test_attach_never_raises_on_hostile_inputs(tmp_path):
    """attach's whole body sits in one try - a non-dict settings.free, a
    non-dict item, a pool seam answering a non-sized object and a raising
    embed all degrade to (base, 0) instead of propagating to callers that
    wrap none of this."""
    prompt = "the base prompt"
    pool = [_case(f"review-triage:R/O{i}.md:x{i}", f"alpha alpha case {i}")
            for i in range(20)]
    item = {"workload": "review-triage", "id": "review-triage:R/N.md:y"}

    # [free] as a string, not a dict: enabled()'s .get would AttributeError
    weird = SimpleNamespace(state_dir=tmp_path / "s", free="fewshot",
                            secrets_file=None)
    assert free_fewshot.attach(weird, item, prompt,
                               load_pool=lambda st, kind: pool,
                               embed=_embed) == (prompt, 0)

    s = _settings(tmp_path, fewshot=True)
    # a non-dict item: (item or {}).get would AttributeError
    assert free_fewshot.attach(s, 42, prompt,
                               load_pool=lambda st, kind: pool,
                               embed=_embed) == (prompt, 0)
    # a pool seam answering a non-sized object: len() would TypeError
    assert free_fewshot.attach(s, item, prompt,
                               load_pool=lambda st, kind: object(),
                               embed=_embed) == (prompt, 0)
    # a raising embed, inside the same try
    def boom_embed(text):
        raise RuntimeError("embed exploded")
    assert free_fewshot.attach(s, item, prompt,
                               load_pool=lambda st, kind: pool,
                               embed=boom_embed) == (prompt, 0)
    # a raising pool seam
    def boom_pool(st, kind):
        raise RuntimeError("pool exploded")
    assert free_fewshot.attach(s, item, prompt, load_pool=boom_pool,
                               embed=_embed) == (prompt, 0)


def test_shadow_rows_never_enter_the_pool():
    rows = [
        {"workload": "death-class", "id": "death-class:RepoA/D.md:t1",
         "outcome": None, "input_head": "head", "shadow": True},
        {"workload": "death-class", "id": "death-class:RepoA/D.md:t1",
         "outcome": "correct", "shadow": True},
        {"workload": "death-class", "id": "death-class:RepoA/D.md:t2",
         "outcome": None, "input_head": "live head"},
        {"workload": "death-class", "id": "death-class:RepoA/D.md:t2",
         "outcome": "wrong", "shadow": True},      # must not label the live key
    ]
    assert free_fewshot.cases("death-class", human_signal=[], outcomes=rows) == []
