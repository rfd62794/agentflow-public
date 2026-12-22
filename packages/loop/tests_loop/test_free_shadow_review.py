"""free_shadow_review + free_shadow_joiner: the shadow reviewer's prediction
and outcome halves (Free_Shadow_Reviewer_Directive).

Everything model-touching is faked: items() takes its seams injected, the
joiner runs over dict fixtures and a SimpleNamespace ctx, and serve/sweep
write ledgers under tmp_path. No provider call happens anywhere in this
file.
"""

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_free import outcomes
from agentflow_loop import free_fill, free_ramp, free_ramp_emit, \
    free_shadow_joiner, free_shadow_review

NOW = datetime(2026, 10, 4, 12, 0, 0)
SHA = "abc123def456abc123def456abc123def456abcd"


def _settings(tmp_path):
    return SimpleNamespace(state_dir=tmp_path / "state",
                           workspace=str(tmp_path / "ws"),
                           free={}, protected=frozenset())


def _ledger(settings):
    return settings.state_dir / "free" / outcomes.OUTCOMES_FILE


def _d(status, branch="b", path="F.md", repo="R"):
    return SimpleNamespace(queue_label=status, branch=branch,
                           path=Path(path), repo=repo)


def _ctx(**kw):
    base = dict(directive=lambda repo, file: None,
                head_commit=lambda d: None,
                verify_report=lambda repo, branch, sha: None,
                death_events=[], unknowns=[],
                draft_status=lambda sig: None, now=NOW)
    base.update(kw)
    return SimpleNamespace(**base)


def _row(prediction="MERGE", sha=SHA):
    return {"id": f"shadow-review:R/F.md:{sha}", "prediction": prediction,
            "workload": "shadow-review", "at": "2026-10-04T10:00:00"}


def _raise(*_a, **_k):
    raise RuntimeError("boom")


# ---- the emit half -------------------------------------------------------------


def test_claim_last_verdict_wins():
    assert free_shadow_review.claim("VERDICT: MERGE\nx") == "MERGE"
    assert free_shadow_review.claim("reasons\nverdict: fix") == "FIX"
    assert free_shadow_review.claim("VERDICT: hold") == "HOLD"
    # a quoted example earlier in the answer never wins over the last verdict
    text = "for example: VERDICT: MERGE\n\nreasons\nVERDICT: HOLD"
    assert free_shadow_review.claim(text) == "HOLD"
    assert free_shadow_review.claim("no verdict here") == "other"
    assert free_shadow_review.claim(None) == "other"
    # and the emit seam routes the workload to it
    assert free_ramp_emit._claim("shadow-review", "VERDICT: FIX") == "FIX"
    assert free_ramp_emit._claim("shadow-review", "nothing") == "other"


def test_items_shape_and_skips():
    directives = [_d("Review"),
                  _d("Review", path="NoSha.md"),
                  _d("Review", path="NoDiff.md"),
                  _d("Queued", path="Q.md"),
                  _d("Review", path="P.md", repo="ProtectedApp")]
    diffs = {"F.md": "the diff", "NoSha.md": "x", "P.md": "x"}
    shas = {"F.md": SHA, "P.md": SHA}
    settings = SimpleNamespace(protected=frozenset({"ProtectedApp"}))
    got = free_shadow_review.items(
        settings, directives, label_of=lambda d: d.queue_label,
        diff_of=lambda d: diffs.get(d.path.name, ""),
        head_sha_of=lambda d: shas.get(d.path.name))
    assert len(got) == 1
    item = got[0]
    assert item["key"] == f"shadow:R/F.md:b@{SHA[:12]}"
    assert item["id"] == f"shadow-review:R/F.md:{SHA}"
    assert item["kind"] == "review"
    assert item["repo"] == "R" and item["file"] == "F.md"
    assert item["sha"] == SHA and item["workload"] == "shadow-review"
    assert item["prompt"] == free_shadow_review.SHADOW_PROMPT.format(
        diff="the diff")
    # a bare settings namespace - no `protected` - works too
    got = free_shadow_review.items(
        SimpleNamespace(), [directives[0]], label_of=lambda d: d.queue_label,
        diff_of=lambda d: "d", head_sha_of=lambda d: SHA)
    assert len(got) == 1


# ---- the joiner ------------------------------------------------------------------


def test_join_truth_and_grades():
    join = free_shadow_joiner.join
    # Done + an unmoved head -> truth MERGE; Done (legacy) grades the same
    ctx = _ctx(directive=lambda r, f: _d("Done"), head_commit=lambda d: SHA)
    assert join(_row("MERGE"), ctx) == ("correct", "truth=MERGE; row reached Done")
    assert join(_row("FIX"), ctx)[0] == "wrong"
    assert join(_row("HOLD"), ctx)[0] == "wrong"
    ctx = _ctx(directive=lambda r, f: _d("Done (legacy)"))
    assert join(_row("MERGE"), ctx)[0] == "correct"
    # head moved on -> truth FIX whatever the label says
    ctx = _ctx(directive=lambda r, f: _d("Review"),
               head_commit=lambda d: "0" * 40)
    assert join(_row("FIX"), ctx)[0] == "correct"
    assert join(_row("HOLD"), ctx)[0] == "partial"
    assert join(_row("MERGE"), ctx)[0] == "wrong"
    ctx = _ctx(directive=lambda r, f: _d("Done"), head_commit=lambda d: "f" * 40)
    assert join(_row("FIX"), ctx)[0] == "correct"      # head move wins over Done
    # Superseded -> truth HOLD
    ctx = _ctx(directive=lambda r, f: _d("Superseded"))
    assert join(_row("HOLD"), ctx) == ("correct", "truth=HOLD; row superseded")
    assert join(_row("FIX"), ctx)[0] == "partial"
    assert join(_row("MERGE"), ctx)[0] == "wrong"
    # Blocked + a verify bounce -> truth FIX
    for bounce in ("not_safe", "conflict"):
        ctx = _ctx(directive=lambda r, f: _d("Blocked"),
                   verify_report=lambda r, b, s: {"outcome": bounce})
        assert join(_row("FIX"), ctx) == \
            ("correct", f"truth=FIX; verify bounced ({bounce})")
        assert join(_row("HOLD"), ctx)[0] == "partial"
        assert join(_row("MERGE"), ctx)[0] == "wrong"


def test_join_pending_cases():
    join = free_shadow_joiner.join
    # still in Review, head unmoved: the row's fate is still open
    ctx = _ctx(directive=lambda r, f: _d("Review"), head_commit=lambda d: SHA)
    assert join(_row("MERGE"), ctx) is None
    ctx = _ctx(directive=lambda r, f: _d("Review"), head_commit=lambda d: None)
    assert join(_row("MERGE"), ctx) is None
    # Blocked for any non-verify reason proves nothing
    ctx = _ctx(directive=lambda r, f: _d("Blocked"),
               verify_report=lambda r, b, s: None)
    assert join(_row("MERGE"), ctx) is None
    ctx = _ctx(directive=lambda r, f: _d("Blocked"),
               verify_report=lambda r, b, s: {"outcome": "queued"})
    assert join(_row("MERGE"), ctx) is None
    # the row is gone entirely, and labels the joiner does not grade
    assert join(_row("MERGE"), _ctx()) is None
    assert join(_row("MERGE"), _ctx(directive=lambda r, f: _d("Queued"))) is None


def test_join_unparseable():
    join = free_shadow_joiner.join
    assert join(_row("other"), _ctx()) == ("discarded", "unparseable verdict")
    # a malformed id leaves the row pending
    assert join({"id": "shadow-review:no-slash", "prediction": "MERGE"},
                _ctx()) is None
    assert join({"id": "totally-bogus", "prediction": "MERGE"}, _ctx()) is None
    assert join({"id": "", "prediction": "MERGE"}, _ctx()) is None
    # a claim that is neither a verdict nor "other" stays pending
    assert join(_row("sha256:abc"), _ctx()) is None


def test_note_roundtrip_and_false_safe():
    verdict, note = free_shadow_joiner.join(
        _row("FIX"), _ctx(directive=lambda r, f: _d("Superseded")))
    assert verdict == "partial"
    assert note == "truth=HOLD; row superseded"
    assert free_shadow_joiner.truth_of(note) == "HOLD"
    assert free_shadow_joiner.truth_of("no truth recorded") is None
    assert free_shadow_joiner.truth_of(None) is None
    assert free_shadow_joiner.false_safe("MERGE", "FIX") is True
    assert free_shadow_joiner.false_safe("MERGE", "HOLD") is True
    assert free_shadow_joiner.false_safe("MERGE", "MERGE") is False
    assert free_shadow_joiner.false_safe("FIX", "MERGE") is False
    assert free_shadow_joiner.false_safe("FIX", "HOLD") is False


# ---- end to end + failure isolation --------------------------------------------


def test_fill_then_sweep_end_to_end(tmp_path, monkeypatch):
    s = _settings(tmp_path)
    d = _d("Review")
    monkeypatch.setattr(free_fill, "_directives", lambda settings: [d])
    monkeypatch.setattr(free_fill, "_diff", lambda repo_dir, d: "the diff")
    monkeypatch.setattr(free_fill, "_head_sha", lambda d: SHA)
    items = free_fill.items_for(s, NOW, "reviews")
    shadow = [i for i in items if i.get("workload") == "shadow-review"]
    assert len(shadow) == 1
    # review-triage's item is still there beside it, untouched
    assert [i for i in items if i.get("workload") == "review-triage"]

    free_ramp_emit.serve(s, NOW, "reviews", shadow[0], True,
                         "reasons\nVERDICT: MERGE",
                         {"model": "m", "provider": "p"})
    pending = outcomes.pending(_ledger(s), "shadow-review")
    assert len(pending) == 1
    assert pending[0]["prediction"] == "MERGE"
    assert pending[0]["id"] == f"shadow-review:R/F.md:{SHA}"

    ctx = _ctx(directive=lambda r, f: _d("Done"), head_commit=lambda d: SHA)
    out = free_ramp.sweep(s, NOW, seams=ctx)
    resolved = outcomes.resolved(_ledger(s), "shadow-review")
    assert len(resolved) == 1
    assert resolved[0]["outcome"] == "correct"
    assert resolved[0]["note"] == "truth=MERGE; row reached Done"
    assert out["shadow-review"]["resolved"] == 1
    assert out["shadow-review"]["stage"] == "advisory"


def test_items_failure_isolated(tmp_path, monkeypatch):
    d = _d("Review")
    # a raising injected seam skips its row inside items(), never propagates
    bare = SimpleNamespace()
    assert free_shadow_review.items(bare, [d], label_of=lambda d: "Review",
                                    diff_of=_raise, head_sha_of=lambda d: SHA) == []
    assert free_shadow_review.items(bare, [d], label_of=lambda d: "Review",
                                    diff_of=lambda d: "d",
                                    head_sha_of=_raise) == []
    # and a raising shadow extension never kills items_for's reviews stage
    s = _settings(tmp_path)
    monkeypatch.setattr(free_fill, "_directives", lambda settings: [d])
    monkeypatch.setattr(free_fill, "_diff", lambda repo_dir, d: "the diff")
    monkeypatch.setattr(free_fill, "_head_sha", lambda d: SHA)
    monkeypatch.setattr(free_shadow_review, "items", _raise)
    got = free_fill.items_for(s, NOW, "reviews")
    assert [i.get("workload") for i in got] == ["review-triage"]
