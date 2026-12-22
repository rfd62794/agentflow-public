"""free_outcomes.jsonl: the prediction/outcome ledger (Free_Lane_Ramp)."""

import json
from datetime import datetime

from agentflow_free import outcomes


def _read(path):
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()]


def test_prediction_appends_one_line_with_outcome_null(tmp_path):
    path = tmp_path / "state" / "free" / "outcomes.jsonl"
    rec = outcomes.record_prediction(
        path, workload="review-triage", id="review-triage:R/F.md:abc",
        prediction="FLAG", model="m", provider="p",
        at=datetime(2026, 10, 2, 9))
    assert rec["workload"] == "review-triage"
    rows = _read(path)
    assert len(rows) == 1
    assert rows[0]["outcome"] is None and rows[0]["prediction"] == "FLAG"
    assert rows[0]["model"] == "m" and rows[0]["provider"] == "p"


def test_outcome_joins_as_a_second_line_latest_wins(tmp_path):
    path = tmp_path / "s" / "o.jsonl"
    outcomes.record_prediction(path, workload="w", id="k1", prediction="FLAG")
    outcomes.record_outcome(path, workload="w", id="k1", outcome="wrong")
    outcomes.record_outcome(path, workload="w", id="k1", outcome="correct",
                            note="reversed")
    rows = _read(path)
    assert len(rows) == 3
    joined = outcomes.resolved(path)
    assert len(joined) == 1
    assert joined[0]["prediction"] == "FLAG"
    assert joined[0]["outcome"] == "correct"
    assert joined[0]["note"] == "reversed"


def test_identical_outcome_is_a_noop(tmp_path):
    path = tmp_path / "s" / "o.jsonl"
    outcomes.record_prediction(path, workload="w", id="k", prediction="P")
    first = outcomes.record_outcome(path, workload="w", id="k", outcome="correct")
    again = outcomes.record_outcome(path, workload="w", id="k", outcome="correct")
    assert len(_read(path)) == 2
    assert again == first


def test_pending_lists_only_unresolved_predictions(tmp_path):
    path = tmp_path / "s" / "o.jsonl"
    outcomes.record_prediction(path, workload="w", id="a", prediction="x")
    outcomes.record_prediction(path, workload="w", id="b", prediction="y")
    outcomes.record_prediction(path, workload="other", id="c", prediction="z")
    outcomes.record_outcome(path, workload="w", id="a", outcome="correct")
    pending = outcomes.pending(path, "w")
    assert [r["id"] for r in pending] == ["b"]
    assert [r["id"] for r in outcomes.pending(path)] == ["b", "c"]


def test_pending_dedupes_a_repredicted_key(tmp_path):
    """resolved()'s latest-wins rule applies to pending too: a re-predicted
    key lists once (the latest row), so a future join pass never sees the
    same input twice."""
    path = tmp_path / "s" / "o.jsonl"
    outcomes.record_prediction(path, workload="w", id="k1",
                               prediction="first")
    outcomes.record_prediction(path, workload="w", id="k1",
                               prediction="second", provider="p2")
    outcomes.record_prediction(path, workload="w", id="k2",
                               prediction="other")
    pending = outcomes.pending(path, "w")
    assert [r["prediction"] for r in pending] == ["second", "other"]
    assert pending[0]["provider"] == "p2"


def test_missing_and_malformed_read_as_no_records(tmp_path):
    missing = tmp_path / "nope" / "o.jsonl"
    assert outcomes.rows(missing) == []
    assert outcomes.pending(missing) == []
    assert outcomes.resolved(missing) == []
    path = tmp_path / "s" / "o.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("not json\n{\"a\": 1}\n[1,2]\n", encoding="utf-8")
    assert outcomes.rows(path) == [{"a": 1}]


def test_bad_verdict_and_empty_keys_refuse(tmp_path):
    path = tmp_path / "s" / "o.jsonl"
    assert outcomes.record_outcome(path, workload="w", id="k",
                                   outcome="maybe") is None
    assert outcomes.record_prediction(path, workload="", id="k",
                                      prediction="p") is None
    assert not path.exists()


def test_note_sent_verdicts(tmp_path):
    path = tmp_path / "s" / "o.jsonl"
    outcomes.note_sent(path, workload="mail-draft", id="same",
                       sent="line one\nline two", drafted="line one\nline two")
    outcomes.note_sent(path, workload="mail-draft", id="edited",
                       sent="line one\nline two\nline three added",
                       drafted="line one\nline two\nline three")
    outcomes.note_sent(path, workload="mail-draft", id="never",
                       sent=None, drafted="a draft that never went out")
    joined = {r["id"]: r["outcome"] for r in outcomes.resolved(path)}
    # resolved() keys on prediction rows; note_sent writes outcome rows only,
    # so read the verdicts straight off the file here.
    verdicts = {r["id"]: r["outcome"] for r in _read(path)
                if r.get("outcome") is not None}
    assert joined == {}
    assert verdicts["same"] == "correct"
    assert verdicts["edited"] == "partial"
    assert verdicts["never"] == "discarded"


def test_a_repredicted_key_resolves_once_latest_wins(tmp_path):
    """A rerun that re-records the same (workload, id) - e.g. a shadow replay
    of an already-replayed input - still yields one resolved row, latest
    prediction wins. Repeats of ONE input can never inflate a precision
    window's n."""
    path = tmp_path / "s" / "o.jsonl"
    outcomes.record_prediction(path, workload="w", id="k1",
                               prediction="first")
    outcomes.record_outcome(path, workload="w", id="k1", outcome="correct")
    outcomes.record_prediction(path, workload="w", id="k1",
                               prediction="second", provider="p2")
    assert len(_read(path)) == 3                    # append-only history kept
    joined = outcomes.resolved(path)
    assert len(joined) == 1
    assert joined[0]["prediction"] == "second"
    assert joined[0]["provider"] == "p2"
    score, n = outcomes.precision(joined, 30)
    assert (score, n) == (1.0, 1)


def test_record_outcome_never_raises_on_unwritable_path(tmp_path):
    blocker = tmp_path / "a-file"
    blocker.write_text("x")
    assert outcomes.record_prediction(blocker / "inner" / "o.jsonl",
                                      workload="w", id="k", prediction="p") is None
