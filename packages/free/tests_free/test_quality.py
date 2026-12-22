"""quality.provider_kind_precision: the usage-ledger x outcome-ledger join
(Free_Routing_Quality_Learning).

Ledgers are written under tmp_path through usage.record and
outcomes.record_prediction/record_outcome - no provider call, no live state
dir.
"""

from datetime import datetime

from agentflow_free import outcomes, quality, usage

NOW = datetime(2026, 10, 9, 12, 0, 0)


def _call(tmp_path, provider, model, kind, ts=None):
    usage.record(tmp_path, {"ts": (ts or NOW).isoformat(timespec="seconds"),
                            "provider": provider, "model": model,
                            "kind": kind, "tokens_in": 5, "tokens_out": 5,
                            "ok": True})


def _resolved(tmp_path, ident, verdict, provider=None, model=None, at=None):
    path = tmp_path / "free" / outcomes.OUTCOMES_FILE
    outcomes.record_prediction(path, workload="w", id=ident, prediction="p",
                               provider=provider, model=model, at=at or NOW)
    outcomes.record_outcome(path, workload="w", id=ident, outcome=verdict,
                            at=at or NOW)


def test_empty_ledger_is_empty_map(tmp_path):
    """No state dir, missing ledgers, malformed lines - all read as {}."""
    assert quality.provider_kind_precision(tmp_path / "none") == {}
    assert quality.provider_kind_precision(None) == {}
    assert quality.provider_kind_precision(tmp_path) == {}


def test_resolved_rows_join_to_the_call_kind(tmp_path):
    """A resolved prediction's kind is the usage row's kind under the same
    (provider, model); the score is the ramp's precision arithmetic."""
    _call(tmp_path, "gemini", "g-model", "review")
    _call(tmp_path, "openrouter", "or-model", "review")
    _resolved(tmp_path, "a", "correct", provider="gemini", model="g-model")
    _resolved(tmp_path, "b", "correct", provider="gemini", model="g-model")
    _resolved(tmp_path, "c", "wrong", provider="openrouter", model="or-model")

    got = quality.provider_kind_precision(tmp_path)
    assert got == {"gemini": {"review": {"samples": 2, "precision": 1.0}},
                   "openrouter": {"review": {"samples": 1, "precision": 0.0}}}


def test_verdict_scoring_matches_ramp_arithmetic(tmp_path):
    """correct=1, partial=0.5, wrong/discarded=0 over the newest window
    rows; unresolved predictions never enter."""
    _call(tmp_path, "groq", "gq", "classify")
    _resolved(tmp_path, "a", "correct", provider="groq", model="gq")
    _resolved(tmp_path, "b", "partial", provider="groq", model="gq")
    _resolved(tmp_path, "c", "wrong", provider="groq", model="gq")
    _resolved(tmp_path, "d", "discarded", provider="groq", model="gq")
    # unresolved: prediction with no outcome line
    path = tmp_path / "free" / outcomes.OUTCOMES_FILE
    outcomes.record_prediction(path, workload="w", id="pending",
                               prediction="p", provider="groq", model="gq")

    got = quality.provider_kind_precision(tmp_path)
    assert got["groq"]["classify"] == {"samples": 4, "precision": 0.375}
    # window=2 keeps the newest two resolved rows: wrong + discarded
    got = quality.provider_kind_precision(tmp_path, window=2)
    assert got["groq"]["classify"] == {"samples": 2, "precision": 0.0}


def test_provider_derivable_from_unique_model(tmp_path):
    """A prediction written without provider joins when the ledger shows
    exactly one provider serving its model; ambiguous or unrecorded models
    never join."""
    _call(tmp_path, "gemini", "unique-model", "summarize")
    _call(tmp_path, "gemini", "shared-model", "draft")
    _call(tmp_path, "groq", "shared-model", "draft")
    _resolved(tmp_path, "a", "correct", provider=None, model="unique-model")
    _resolved(tmp_path, "b", "correct", provider=None, model="shared-model")
    _resolved(tmp_path, "c", "correct", provider=None, model="never-served")

    got = quality.provider_kind_precision(tmp_path)
    assert got == {"gemini": {"summarize": {"samples": 1, "precision": 1.0}}}


def test_unjoinable_predictions_drop_out(tmp_path):
    """A known provider with no matching call row, and a credits probe
    pretending to be a call, contribute nothing."""
    _resolved(tmp_path, "a", "correct", provider="gemini", model="g")
    usage.record_credits(tmp_path, "gemini", {"balance": "5", "total_used": "0"})
    assert quality.provider_kind_precision(tmp_path) == {}


def test_kind_comes_from_the_nearest_call(tmp_path):
    """Two kinds on one provider+model attribute by the call closest to the
    prediction's timestamp."""
    early = datetime(2026, 10, 9, 8, 0, 0)
    _call(tmp_path, "gemini", "g", "draft", ts=early)
    _call(tmp_path, "gemini", "g", "review", ts=NOW)
    _resolved(tmp_path, "a", "correct", provider="gemini", model="g", at=NOW)

    got = quality.provider_kind_precision(tmp_path)
    assert got == {"gemini": {"review": {"samples": 1, "precision": 1.0}}}
