"""free_shadow_variant: the criteria-aware shadow reviewer beside
shadow-review (Free_Shadow_Prompt_Variant_Directive).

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
    free_ramp_joiners, free_shadow_joiner, free_shadow_variant

NOW = datetime(2026, 10, 9, 12, 0, 0)
SHA = "abc123def456abc123def456abc123def456abcd"

DIRECTIVE_BODY = """# Demo directive

## 2. Scope

Do the thing.

## 5. Completion criteria

- [ ] The thing works
- [ ] Tests stay green

## 7. Report

Paste output.
"""


def _settings(tmp_path):
    return SimpleNamespace(state_dir=tmp_path / "state",
                           workspace=str(tmp_path / "ws"),
                           free={}, protected=frozenset())


def _ledger(settings):
    return settings.state_dir / "free" / outcomes.OUTCOMES_FILE


def _d(status, branch="b", path="F.md", repo="R"):
    return SimpleNamespace(queue_label=status, branch=branch,
                           path=Path(path), repo=repo)


def _directive_file(tmp_path, name="F.md", body=DIRECTIVE_BODY):
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path


def _ctx(**kw):
    base = dict(directive=lambda repo, file: None,
                head_commit=lambda d: None,
                verify_report=lambda repo, branch, sha: None,
                death_events=[], unknowns=[],
                draft_status=lambda sig: None, now=NOW)
    base.update(kw)
    return SimpleNamespace(**base)


def _row(prediction="MERGE", sha=SHA):
    return {"id": f"shadow-review-ac:R/F.md:{sha}", "prediction": prediction,
            "workload": "shadow-review-ac", "at": "2026-10-09T10:00:00"}


def _raise(*_a, **_k):
    raise RuntimeError("boom")


# ---- criteria extraction ---------------------------------------------------------


def test_criteria_of_extracts_the_section(tmp_path):
    d = _d("Review", path=_directive_file(tmp_path))
    got = free_shadow_variant.criteria_of(d)
    assert "The thing works" in got
    assert "Tests stay green" in got
    # the section ends at the next heading and before the queue block
    assert "Paste output" not in got
    assert "Do the thing" not in got

    plain = tmp_path / "G.md"
    plain.write_text("# x\n\n## Acceptance criteria\n\nmet when done\n",
                     encoding="utf-8")
    assert free_shadow_variant.criteria_of(_d("Review", path=plain)) == \
        "met when done"


def test_criteria_of_empty_when_absent_or_unreadable(tmp_path):
    no_section = tmp_path / "H.md"
    no_section.write_text("# x\n\n## Scope\n\nno criteria here\n",
                          encoding="utf-8")
    assert free_shadow_variant.criteria_of(_d("Review", path=no_section)) == ""
    assert free_shadow_variant.criteria_of(
        _d("Review", path=tmp_path / "missing.md")) == ""
    assert free_shadow_variant.criteria_of(SimpleNamespace()) == ""


def test_criteria_of_stops_at_queue_block_and_caps(tmp_path):
    body = ("# x\n\n## Completion criteria\n\nfirst\n\n"
            "<!-- queue:start -->\n\n| Status | Review |\n")
    got = free_shadow_variant.criteria_of(
        _d("Review", path=_directive_file(tmp_path, body=body)))
    assert got == "first"
    big = "# x\n\n## Completion criteria\n\n" + "y" * 5000 + "\n"
    got = free_shadow_variant.criteria_of(
        _d("Review", path=_directive_file(tmp_path, "Big.md", body=big)))
    assert len(got) == free_shadow_variant.CRITERIA_CHARS


# ---- the emit half -----------------------------------------------------------------


def test_claim_routes_to_the_same_verdict_parse():
    assert free_ramp_emit._claim("shadow-review-ac", "VERDICT: FIX") == "FIX"
    assert free_ramp_emit._claim("shadow-review-ac", "nothing") == "other"
    # the last verdict wins over a quoted example, exactly like shadow-review
    text = "for example: VERDICT: MERGE\n\nreasons\nVERDICT: HOLD"
    assert free_ramp_emit._claim("shadow-review-ac", text) == "HOLD"


def test_items_shape_and_skips(tmp_path):
    directives = [_d("Review"),
                  _d("Review", path="NoSha.md"),
                  _d("Review", path="NoDiff.md"),
                  _d("Review", path="NoCriteria.md"),
                  _d("Queued", path="Q.md"),
                  _d("Review", path="P.md", repo="ProtectedApp")]
    diffs = {"F.md": "the diff", "NoSha.md": "x", "NoCriteria.md": "x",
             "P.md": "x"}
    shas = {"F.md": SHA, "NoDiff.md": SHA, "NoCriteria.md": SHA, "P.md": SHA}
    criteria = {"F.md": "do the thing", "NoSha.md": "c", "NoDiff.md": "c",
                "P.md": "c"}
    settings = SimpleNamespace(protected=frozenset({"ProtectedApp"}))
    got = free_shadow_variant.items(
        settings, directives, label_of=lambda d: d.queue_label,
        diff_of=lambda d: diffs.get(d.path.name, ""),
        head_sha_of=lambda d: shas.get(d.path.name),
        criteria_of=lambda d: criteria.get(d.path.name, ""))
    assert len(got) == 1
    item = got[0]
    assert item["key"] == f"shadow-ac:R/F.md:b@{SHA[:12]}"
    assert item["id"] == f"shadow-review-ac:R/F.md:{SHA}"
    assert item["kind"] == "review"
    assert item["repo"] == "R" and item["file"] == "F.md"
    assert item["sha"] == SHA and item["workload"] == "shadow-review-ac"
    assert item["prompt"] == free_shadow_variant.AC_PROMPT.format(
        criteria="do the thing", diff="the diff")
    assert "Criteria:\ndo the thing" in item["prompt"]
    assert "Diff:\nthe diff" in item["prompt"]
    # a bare settings namespace - no `protected` - works too
    got = free_shadow_variant.items(
        SimpleNamespace(), [directives[0]], label_of=lambda d: d.queue_label,
        diff_of=lambda d: "d", head_sha_of=lambda d: SHA,
        criteria_of=lambda d: "crit")
    assert len(got) == 1


def test_items_failure_isolated(tmp_path, monkeypatch):
    d = _d("Review")
    bare = SimpleNamespace()
    base = {"label_of": lambda d: "Review", "diff_of": lambda d: "d",
            "head_sha_of": lambda d: SHA, "criteria_of": lambda d: "c"}
    # a raising injected seam skips its row inside items(), never propagates
    for seam in base:
        kw = dict(base, **{seam: _raise})
        assert free_shadow_variant.items(bare, [d], **kw) == []
    # and a raising variant extension never kills items_for's reviews stage
    s = _settings(tmp_path)
    monkeypatch.setattr(free_fill, "_directives", lambda settings: [d])
    monkeypatch.setattr(free_fill, "_diff", lambda repo_dir, d: "the diff")
    monkeypatch.setattr(free_fill, "_head_sha", lambda d: SHA)
    monkeypatch.setattr(free_shadow_variant, "items", _raise)
    got = free_fill.items_for(s, NOW, "reviews")
    assert "shadow-review-ac" not in [i.get("workload") for i in got]
    assert "review-triage" in [i.get("workload") for i in got]


# ---- the joiner --------------------------------------------------------------------


def test_joiner_grades_ac_rows_under_the_same_truth_rules():
    join = free_ramp_joiners.JOINERS["shadow-review-ac"]
    assert join is free_shadow_joiner.join
    # Done + an unmoved head -> truth MERGE
    ctx = _ctx(directive=lambda r, f: _d("Done"), head_commit=lambda d: SHA)
    assert join(_row("MERGE"), ctx) == ("correct", "truth=MERGE; row reached Done")
    assert join(_row("FIX"), ctx)[0] == "wrong"
    # the head pushed past the predicted sha -> truth FIX
    ctx = _ctx(directive=lambda r, f: _d("Review"),
               head_commit=lambda d: "0" * 40)
    assert join(_row("FIX"), ctx)[0] == "correct"
    # an unparseable claim discards; a still-open fate stays pending
    assert join(_row("other"), _ctx()) == ("discarded", "unparseable verdict")
    ctx = _ctx(directive=lambda r, f: _d("Review"), head_commit=lambda d: SHA)
    assert join(_row("MERGE"), ctx) is None


# ---- end to end: one ledger, two workloads ------------------------------------------


def test_fill_then_sweep_both_workloads_resolve(tmp_path, monkeypatch):
    s = _settings(tmp_path)
    d = _d("Review", path=_directive_file(tmp_path))
    monkeypatch.setattr(free_fill, "_directives", lambda settings: [d])
    monkeypatch.setattr(free_fill, "_diff", lambda repo_dir, d: "the diff")
    monkeypatch.setattr(free_fill, "_head_sha", lambda d: SHA)
    items = free_fill.items_for(s, NOW, "reviews")
    by_workload: dict[str, list] = {}
    for i in items:
        by_workload.setdefault(str(i.get("workload")), []).append(i)
    # the variant's item rides beside review-triage and shadow-review
    assert len(by_workload["review-triage"]) == 1
    assert len(by_workload["shadow-review"]) == 1
    assert len(by_workload["shadow-review-ac"]) == 1
    ac = by_workload["shadow-review-ac"][0]
    assert ac["id"] == f"shadow-review-ac:R/F.md:{SHA}"
    assert "Criteria:" in ac["prompt"] and "The thing works" in ac["prompt"]

    # both items emit prediction rows into the same ledger
    free_ramp_emit.serve(s, NOW, "reviews", by_workload["shadow-review"][0],
                         True, "VERDICT: MERGE", {"model": "m", "provider": "p"})
    free_ramp_emit.serve(s, NOW, "reviews", ac, True, "VERDICT: FIX",
                         {"model": "m", "provider": "p"})
    ledger = _ledger(s)
    assert len(outcomes.pending(ledger, "shadow-review")) == 1
    pending_ac = outcomes.pending(ledger, "shadow-review-ac")
    assert len(pending_ac) == 1
    assert pending_ac[0]["prediction"] == "FIX"

    # one sweep resolves each under its own workload name
    ctx = _ctx(directive=lambda r, f: _d("Done"), head_commit=lambda d: SHA)
    out = free_ramp.sweep(s, NOW, seams=ctx)
    shadow = outcomes.resolved(ledger, "shadow-review")
    variant = outcomes.resolved(ledger, "shadow-review-ac")
    assert len(shadow) == 1 and shadow[0]["outcome"] == "correct"
    assert len(variant) == 1 and variant[0]["outcome"] == "wrong"
    assert variant[0]["note"] == "truth=MERGE; row reached Done"
    assert out["shadow-review"]["resolved"] == 1
    assert out["shadow-review-ac"]["resolved"] == 1
    assert out["shadow-review-ac"]["stage"] == "advisory"
