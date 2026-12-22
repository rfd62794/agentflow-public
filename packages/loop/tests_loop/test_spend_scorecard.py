"""`agentflow budget types` inputs (Agent_Type_Scorecard): the runs.jsonl read plus
the cost/tokens closures spend.py hands to agentflow_budget.scorecard."""

import json

from agentflow_budget import rollup
from agentflow_loop import spend_scorecard as sc
from tests_loop.test_tick import settings


def _runs(s, lines):
    s.dispatch_logs.mkdir(parents=True, exist_ok=True)
    (s.dispatch_logs / "runs.jsonl").write_text("\n".join(lines) + "\n",
                                              encoding="utf-8")


def _ledger(s, context):
    # "v": 4 keeps the context ledger - store.load drops it below schema 3.
    s.state_dir.mkdir(parents=True, exist_ok=True)
    (s.state_dir / "budget.json").write_text(json.dumps({"v": 4, "context": context}),
                                             encoding="utf-8")


# --- all_runs: every runs.jsonl record, garbage tolerated --------------------

def test_all_runs_returns_every_record_retries_included(tmp_path):
    s = settings(tmp_path)
    s.dispatch_logs = s.state_dir / "dispatch_logs"
    _runs(s, [json.dumps({"repo": "R", "file": "A.md", "agent": "devin"}),
              json.dumps({"repo": "R", "file": "A.md", "agent": "devin"}),   # a retry
              json.dumps({"repo": "R", "file": "B.md", "agent": "claude"})])
    runs = sc.all_runs(s)
    assert [r["file"] for r in runs] == ["A.md", "A.md", "B.md"]


def test_all_runs_missing_log_returns_empty(tmp_path):
    s = settings(tmp_path)
    s.dispatch_logs = s.state_dir / "dispatch_logs"          # never created
    assert sc.all_runs(s) == []


def test_all_runs_skips_garbage_and_non_dict_lines(tmp_path):
    s = settings(tmp_path)
    s.dispatch_logs = s.state_dir / "dispatch_logs"
    _runs(s, ["{not json",                                    # malformed line
              "",                                           # blank line
              '["a", "b"]',                                 # valid JSON, not a dict
              '"just a string"',
              json.dumps({"repo": "R", "file": "A.md"})])
    assert sc.all_runs(s) == [{"repo": "R", "file": "A.md"}]


# --- cost_fn: est-USD per work, child directives included --------------------

def test_cost_fn_sums_only_priced_sources():
    """A source is priced once any row has an est-USD; its unpriced rows (and any
    source with none priced at all) contribute nothing."""
    rows = [rollup.Row("claude", "s1", "", "w-a", "units", 10, est_usd=2.5),
            rollup.Row("claude", "s2", "", "w-a", "units", 5, est_usd=None),
            rollup.Row("devin", "d1", "", "w-a", "min", 30, est_usd=None)]
    assert sc.cost_fn(rows, {})("w-a") == 2.5


def test_cost_fn_is_none_when_nothing_is_priced():
    rows = [rollup.Row("devin", "d1", "", "w-a", "min", 30, est_usd=None),
            rollup.Row("devin", "d2", "", "w-a", "min", 20, est_usd=None)]
    assert sc.cost_fn(rows, {})("w-a") is None


def test_cost_fn_is_none_for_a_slug_with_no_rows():
    rows = [rollup.Row("claude", "s1", "", "w-a", "units", 10, est_usd=2.5)]
    assert sc.cost_fn(rows, {})("w-b") is None


def test_cost_fn_charges_child_directives_to_the_parent():
    rows = [rollup.Row("claude", "s1", "", "parent-w", "units", 10, est_usd=1.0),
            rollup.Row("claude", "s2", "", "child-w", "units", 10, est_usd=2.0)]
    cost = sc.cost_fn(rows, {"child-w": "parent-w"})
    assert cost("parent-w") == 3.0
    assert cost("child-w") == 2.0


# --- tokens_fn: context tokens per accepted directive -------------------------

def test_tokens_fn_is_none_without_a_budget_ledger(tmp_path):
    s = settings(tmp_path)                                   # no state_dir/budget.json
    assert sc.tokens_fn(s, {}, {})("w-a") is None


def test_tokens_fn_is_none_on_an_unreadable_ledger(tmp_path):
    s = settings(tmp_path)
    s.state_dir.mkdir(parents=True)
    (s.state_dir / "budget.json").write_text("{bad json", encoding="utf-8")
    assert sc.tokens_fn(s, {}, {})("w-a") is None


def test_tokens_fn_sums_context_across_a_works_turns(tmp_path):
    s = settings(tmp_path)
    _ledger(s, {"sess-1": {"work": "w-a", "turns": [{"context": 100}, {"context": 40}]},
                "sess-2": {"work": "w-b", "turns": [{"context": 60}]},
                "sess-3": {"work": "w-a", "turns": []}})          # no turns: dropped
    tokens = sc.tokens_fn(s, {}, {})
    assert tokens("w-a") == 140
    assert tokens("w-b") == 60
    assert tokens("w-c") is None


def test_tokens_fn_charges_child_directives_to_the_parent(tmp_path):
    s = settings(tmp_path)
    _ledger(s, {"sess-1": {"work": "parent-w", "turns": [{"context": 100}]},
                "sess-2": {"work": "child-w", "turns": [{"context": 50}]}})
    tokens = sc.tokens_fn(s, {"child-w": "parent-w"}, {})
    assert tokens("parent-w") == 150
    assert tokens("child-w") == 50


def test_tokens_fn_joins_flat_sessions_through_the_spawn_registry(tmp_path):
    """A headless run's flat transcript self-buckets (no work, or session:<own id>);
    the spawn record's work_id supplies the directive slug instead. A session with
    neither lands nowhere."""
    s = settings(tmp_path)
    _ledger(s, {"sess-9": {"turns": [{"context": 80}]},                       # no work
                "sess-8": {"work": "session:sess-8", "turns": [{"context": 20}]},
                "sess-7": {"turns": [{"context": 5}]}})                       # no spawn
    registry = {"sess-9": {"work_id": "w-run"}, "sess-8": {"work_id": "w-run"}}
    tokens = sc.tokens_fn(s, {}, registry)
    assert tokens("w-run") == 100
    assert tokens("session:sess-7") is None
