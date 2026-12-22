"""Judgment_Rows_Ask_Claude_Directive: the judgments.jsonl ledger - every call
a line with its lane, malformed lines never fatal."""
from datetime import datetime, timedelta

from agentflow_loop import judgment_ledger

NOW = datetime(2026, 10, 10, 9, 0)


def test_append_writes_one_line_with_the_lane(tmp_path):
    judgment_ledger.append(tmp_path, at=NOW, repo="DemoRepo",
                           file="Judgment_lane-pick_Directive.md", lane="haiku",
                           asked_by="devin-overseer-tower", turns=4, seconds=12.5,
                           outcome="answered", chosen_option=2)
    rec = judgment_ledger.entries(tmp_path)[0]
    assert rec["lane"] == "haiku" and rec["outcome"] == "answered"
    assert rec["chosen_option"] == 2 and rec["turns"] == 4
    assert rec["repo"] == "DemoRepo" and rec["asked_by"] == "devin-overseer-tower"


def test_entries_skips_malformed_lines_and_a_missing_file(tmp_path):
    path = tmp_path / "judgments.jsonl"
    path.write_text('{"lane": "sonnet", "outcome": "answered"}\n'
                    'not json\n'
                    '["a", "list"]\n'
                    '{"lane": "haiku", "outcome": "timeout"}\n', encoding="utf-8")
    assert [r["lane"] for r in judgment_ledger.entries(tmp_path)] == \
        ["sonnet", "haiku"]
    assert judgment_ledger.entries(tmp_path / "missing") == []


def test_used_in_hour_counts_the_trailing_hour_only(tmp_path):
    judgment_ledger.append(tmp_path, at=NOW - timedelta(minutes=30), repo="R",
                           file="a.md", lane="haiku", asked_by="o", turns=1,
                           seconds=1, outcome="answered", chosen_option=1)
    judgment_ledger.append(tmp_path, at=NOW - timedelta(hours=2), repo="R",
                           file="b.md", lane="haiku", asked_by="o", turns=1,
                           seconds=1, outcome="error", chosen_option=None)
    assert judgment_ledger.used_in_hour(tmp_path, NOW) == 1
    assert judgment_ledger.used_in_hour(tmp_path / "missing", NOW) == 0


def test_a_record_failure_never_raises(tmp_path, monkeypatch):
    import builtins
    real_open = builtins.open

    def boom(path, *a, **k):
        if str(path).endswith("judgments.jsonl"):
            raise OSError("read-only state dir")
        return real_open(path, *a, **k)

    monkeypatch.setattr(builtins, "open", boom)
    judgment_ledger.append(tmp_path, at=NOW, repo="R", file="a.md", lane="sonnet",
                           asked_by="o", turns=None, seconds=0.1, outcome="error",
                           chosen_option=None)   # no exception
