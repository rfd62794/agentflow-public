"""dead_agents_age: the `sweep:` line's reads over dead-agents.jsonl -
tmp_path state dirs and an injected `now`, never the live file."""

import json
from datetime import datetime, timedelta

from agentflow_loop import dead_agents_age

NOW = datetime(2026, 10, 10, 14, 0, 0)


def write_audit(state_dir, *recs):
    state_dir.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(r) if isinstance(r, dict) else str(r) for r in recs]
    (state_dir / "dead-agents.jsonl").write_text("\n".join(lines) + "\n",
                                                 encoding="utf-8")


def test_sweep_line_reports_age_and_last_applied(tmp_path):
    write_audit(tmp_path,
                {"ts": (NOW - timedelta(hours=3)).isoformat(), "applied": True},
                {"ts": (NOW - timedelta(minutes=7)).isoformat(), "applied": False})
    assert dead_agents_age.sweep_line(tmp_path, NOW) == \
        "sweep: last 7m ago (applied 3h ago)"


def test_sweep_line_marks_stale_after_the_threshold(tmp_path):
    write_audit(tmp_path,
                {"ts": (NOW - timedelta(minutes=52)).isoformat(), "applied": False})
    assert dead_agents_age.sweep_line(tmp_path, NOW) == \
        "sweep: last 52m ago STALE (applied never)"
    write_audit(tmp_path,
                {"ts": (NOW - timedelta(minutes=29)).isoformat(), "applied": True})
    assert dead_agents_age.sweep_line(tmp_path, NOW) == \
        "sweep: last 29m ago (applied 29m ago)"


def test_sweep_line_without_a_file_says_none_recorded(tmp_path):
    assert dead_agents_age.sweep_line(tmp_path, NOW) == "sweep: none recorded"
    assert dead_agents_age.last_sweep(tmp_path) is None


def test_a_malformed_audit_line_is_skipped_not_fatal(tmp_path):
    ts = (NOW - timedelta(minutes=5)).isoformat()
    write_audit(tmp_path, "{not json", {"ts": ts, "applied": True},
                "[1, 2]", "trailing junk")
    assert dead_agents_age.last_sweep(tmp_path) == {"ts": ts, "applied": True}
    assert dead_agents_age.sweep_line(tmp_path, NOW) == \
        "sweep: last 5m ago (applied 5m ago)"
