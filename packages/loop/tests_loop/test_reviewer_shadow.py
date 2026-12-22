"""reviewer_shadow: the free reviewer in SHADOW mode - one logged row per
item, agreement over the rows, promotable at the n=100 / 0.95 floors, and
nothing that gates, labels, comments or merges."""

import json
from types import SimpleNamespace

import pytest

from agentflow_loop import free_persona_call, reviewer_shadow


def _settings(tmp_path, **free):
    return SimpleNamespace(state_dir=tmp_path / "state", secrets_file=None,
                           free=free)


def _item(diff="the diff", verdict="MERGE", pr=12, sha="abc123"):
    return {"pr": pr, "sha": sha, "diff": diff, "normal_verdict": verdict}


def _log_rows(settings):
    path = reviewer_shadow._log_path(settings)
    if not path.is_file():
        return []
    return [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _ask(reply):
    calls = []

    def fake(prompt):
        calls.append(prompt)
        return reply

    fake.calls = calls
    return fake


def test_run_one_appends_one_row_per_item(tmp_path):
    s = _settings(tmp_path)
    ask = _ask('{"verdict": "SAFE", "concerns": []}')
    row = reviewer_shadow.run_one(s, _item(), ask=ask)
    rows = _log_rows(s)
    assert len(rows) == 1 and row["v"] == 1
    # MERGE from the verify-lane reviewer maps onto SAFE -> agreement
    assert (row["free_verdict"], row["normal_verdict"], row["agree"]) == \
        ("SAFE", "SAFE", True)
    assert row["pr"] == 12 and row["sha"] == "abc123"
    reviewer_shadow.run_one(s, _item(pr=13), ask=ask)
    assert len(_log_rows(s)) == 2                     # one row per item


def test_an_unparsable_reply_counts_as_disagreement(tmp_path):
    s = _settings(tmp_path)
    row = reviewer_shadow.run_one(s, _item(), ask=_ask("no json here"))
    assert row["free_verdict"] == "unparsed" and row["agree"] is False


def test_verdict_mapping_and_disagreement(tmp_path):
    s = _settings(tmp_path)
    agree = reviewer_shadow.run_one(
        s, _item(verdict="MERGE_WITH_NITS"), ask=_ask('{"verdict": "SAFE"}'))
    disagree = reviewer_shadow.run_one(
        s, _item(verdict="NEEDS_CHANGES"), ask=_ask('{"verdict": "SAFE"}'))
    assert agree["agree"] is True and disagree["agree"] is False


def test_the_diff_is_scrubbed_then_truncated(tmp_path):
    s = _settings(tmp_path)
    ask = _ask('{"verdict": "SAFE", "concerns": []}')
    token = "sk-" + "aB3xY7zQ" * 4
    reviewer_shadow.run_one(s, _item(diff=token + "x" * 20000), ask=ask)
    sent = ask.calls[0]
    assert token not in sent                      # scrubbed
    assert len(sent) <= len(reviewer_shadow.PROMPT) + reviewer_shadow.DIFF_LIMIT


def test_a_protected_repo_refusal_propagates_and_logs_nothing(tmp_path, monkeypatch):
    from directive_queue_mcp import config as qconfig
    monkeypatch.setattr(qconfig, "PROTECTED_REPOS", frozenset({"SecretRepo"}))
    s = _settings(tmp_path)
    with pytest.raises(free_persona_call.FreeCallRefused):
        reviewer_shadow.run_one(s, _item(diff="SecretRepo change"), ask=_ask("{}"))
    assert _log_rows(s) == []


def test_agreement_counts(tmp_path):
    rows = [{"agree": True}, {"agree": True}, {"agree": False}]
    got = reviewer_shadow.agreement(rows)
    assert (got["n"], got["agree"], got["rate"]) == (3, 2, 2 / 3)
    assert reviewer_shadow.agreement([]) == {"n": 0, "agree": 0, "rate": 0.0}


def _rows(n, rate):
    agree = round(n * rate)
    return [{"agree": i < agree} for i in range(n)]


def test_promotable_holds_the_floors(tmp_path):
    s = _settings(tmp_path)
    ok, why = reviewer_shadow.promotable(_rows(99, 1.0), s)
    assert ok is False and "n=99" in why
    ok, why = reviewer_shadow.promotable(_rows(100, 0.94), s)
    assert ok is False and "0.94" in why
    ok, why = reviewer_shadow.promotable(_rows(100, 0.95), s)
    assert ok is True and "n=100" in why


def test_a_config_below_the_floors_is_ignored(tmp_path):
    s = _settings(tmp_path, promotion={"min_samples": 5, "min_precision": 0.5})
    ok, _ = reviewer_shadow.promotable(_rows(50, 1.0), s)
    assert ok is False                             # the floors still hold


def test_replay_runs_run_one_over_each_item(tmp_path):
    s = _settings(tmp_path)
    items = [_item(pr=i) for i in range(3)]
    rows = reviewer_shadow.replay(
        s, items, ask=_ask('{"verdict": "SAFE", "concerns": []}'))
    assert len(rows) == 3 and len(_log_rows(s)) == 3
