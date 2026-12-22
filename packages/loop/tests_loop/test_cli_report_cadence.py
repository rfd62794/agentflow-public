"""test_cli_report_cadence.py - `agentflow report cadence` over a fake settings
and seams: today's line prints and lands in the ledger, --since covers every
day, --json shape is stable, and --verdict exits 0/2/3."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

from agentflow_loop import cadence_report as cr
from agentflow_loop.cli_commands import report_cadence as rc

NOW = datetime(2026, 10, 11, 12, 0, tzinfo=timezone.utc)


def _args(**over):
    return SimpleNamespace(**{**dict(since=None, json=False, verdict=False),
                             **over})


def _settings(tmp_path):
    return SimpleNamespace(state_dir=tmp_path, workspace=tmp_path,
                           protected=())


def _seams(tmp_path):
    return SimpleNamespace(read_plan_usage=lambda: [],
                           eval_report_json=lambda since: [],
                           queue_rows=lambda: [], now=lambda: NOW,
                           state_dir=tmp_path)


def _monkey(monkeypatch, tmp_path, baseline=None):
    monkeypatch.setattr(rc, "_seams", lambda s: _seams(tmp_path))
    monkeypatch.setattr(rc, "_baseline", lambda: baseline or {})


def _seed_ledger(tmp_path, lines):
    (tmp_path / "cadence.jsonl").write_text(
        "".join(json.dumps(l) + "\n" for l in lines), encoding="utf-8")


def _line(day, **over):
    line = {"day": day, "burn_points": 2.0, "accepted_rate": 0.84,
            "review_age_h": 2.0, "blocks": 0, "claude_hand_actions": 5}
    line.update(over)
    return line


def test_today_prints_and_appends(tmp_path, monkeypatch, capsys):
    _monkey(monkeypatch, tmp_path)
    assert rc.main(_settings(tmp_path), _args()) == 0
    out = capsys.readouterr().out
    assert out.startswith("2026-10-11:") and "burn 0pts" in out
    ledger = cr.load_lines(tmp_path / "cadence.jsonl")
    assert [r["day"] for r in ledger] == ["2026-10-11"]


def test_since_prints_and_appends_each_day(tmp_path, monkeypatch, capsys):
    _monkey(monkeypatch, tmp_path)
    assert rc.main(_settings(tmp_path), _args(since="2026-10-10")) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert [l[:10] for l in lines] == ["2026-10-10", "2026-10-11"]
    assert len(cr.load_lines(tmp_path / "cadence.jsonl")) == 2


def test_bad_since_exits_2(tmp_path, monkeypatch, capsys):
    _monkey(monkeypatch, tmp_path)
    assert rc.main(_settings(tmp_path), _args(since="not-a-date")) == 2
    assert rc.main(_settings(tmp_path), _args(since="2027-01-01")) == 2


def test_json_shape_is_stable(tmp_path, monkeypatch, capsys):
    _monkey(monkeypatch, tmp_path)
    assert rc.main(_settings(tmp_path), _args(json=True)) == 0
    obj = json.loads(capsys.readouterr().out.strip())
    assert set(obj) == {"day", "burn_points", "burn_by_model", "rows_review",
                        "accepted_rate", "review_age_h", "blocks",
                        "claude_hand_actions"}


def test_verdict_exit_2_insufficient_days(tmp_path, monkeypatch, capsys):
    _monkey(monkeypatch, tmp_path, baseline={"devin_accepted": [339, 404]})
    assert rc.main(_settings(tmp_path), _args(verdict=True)) == 2
    assert "verdict: insufficient" in capsys.readouterr().out


def test_verdict_exit_3_fail(tmp_path, monkeypatch, capsys):
    _monkey(monkeypatch, tmp_path, baseline={"devin_accepted": [339, 404]})
    # Three straight days over 8 points is a cost fail before seven days.
    _seed_ledger(tmp_path, [_line(f"2026-10-{d:02d}", burn_points=9.0)
                            for d in (8, 9, 10)])
    assert rc.main(_settings(tmp_path), _args(verdict=True)) == 3
    assert "verdict: fail-cost" in capsys.readouterr().out


def test_verdict_exit_0_pass(tmp_path, monkeypatch, capsys):
    _monkey(monkeypatch, tmp_path, baseline={"devin_accepted": [339, 404],
                                             "failures_24h": 14})
    # Seven clean ledger days plus today's appended line.
    _seed_ledger(tmp_path, [_line(f"2026-10-{d:02d}") for d in range(4, 11)])
    assert rc.main(_settings(tmp_path), _args(verdict=True)) == 0
    assert "verdict: pass" in capsys.readouterr().out
