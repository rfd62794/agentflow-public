"""test_eval_report.py - the Evals section builder: the 7d window filter, the
fair-trials floor, the top infra reason, and the never-raises ledger read behind the
eval_records seam. Fixture records are evals.jsonl-shaped dicts, like
test_eval_stats.recs - refused=0 by default, so a False `resolved` is a real graded miss
("unresolved"), not "unknown"."""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_loop import eval_report, eval_run

NOW = datetime(2026, 9, 26, 12, 0)
CUTOFF = NOW - timedelta(days=eval_report.EVAL_WINDOW_DAYS)


def trial(config="devin", resolved=True, ts="2026-09-26T09:00:00", **kw):
    row = {"task": kw.pop("task", "t"), "config": config, "resolved": resolved,
           "refused": 0, "credits": 1.0, "minutes": 5.0, "ts": ts}
    row.update(kw)
    return row


def build(records, now=NOW):
    return eval_report.build_eval_section(
        SimpleNamespace(eval_records=lambda: records), now)


# --- _eval_ts_within: the window filter ------------------------------------------------------


def test_ts_within_window_boundary_is_inclusive():
    assert eval_report._eval_ts_within("2026-09-26T11:00:00", CUTOFF) is True
    assert eval_report._eval_ts_within("2026-09-19T12:00:00", CUTOFF) is True   # == cutoff
    assert eval_report._eval_ts_within("2026-09-19T11:59:59", CUTOFF) is False


def test_ts_within_keeps_a_timestamp_it_cannot_parse():
    """An unparseable/missing ts returns True: the filter drops only trials it can prove
    are old, so a record whose timestamp can't be read is kept rather than silently
    dropped from the section."""
    assert eval_report._eval_ts_within("not a date", CUTOFF) is True
    assert eval_report._eval_ts_within(None, CUTOFF) is True


def test_ts_within_normalizes_aware_timestamps_to_local():
    """A tz-aware ts is converted to naive local before comparing. Both instants sit a
    day or more from the cutoff, so the verdict holds in whatever zone the test machine
    is in."""
    assert eval_report._eval_ts_within("2026-09-25T12:00:00+00:00", CUTOFF) is True
    assert eval_report._eval_ts_within("2026-09-10T12:00:00+00:00", CUTOFF) is False


# --- _eval_records: the ledger read behind the seam -------------------------------------------


def test_eval_records_reads_the_installs_evals_jsonl(tmp_path, monkeypatch):
    monkeypatch.setattr(eval_run, "_state_dir", lambda: tmp_path)
    evals_dir = tmp_path / "evals"
    evals_dir.mkdir()
    lines = [json.dumps(trial(resolved=True, task="a")),
             json.dumps(trial(resolved=False, task="b")),
             "not json",                                  # corrupt line skipped by load
             json.dumps({"config": "devin"})]             # no task key: not a trial
    (evals_dir / eval_run.EVALS_FILE).write_text("\n".join(lines), encoding="utf-8")
    assert [r["task"] for r in eval_report._eval_records()] == ["a", "b"]


def test_eval_records_never_raises(tmp_path, monkeypatch):
    """A missing ledger and a broken state_dir both read as no trials - the daily report
    builds the rest of its sections either way."""
    monkeypatch.setattr(eval_run, "_state_dir", lambda: tmp_path)
    assert eval_report._eval_records() == []               # no evals/ dir at all

    def boom():
        raise RuntimeError("settings unreadable")
    monkeypatch.setattr(eval_run, "_state_dir", boom)
    assert eval_report._eval_records() == []


# --- build_eval_section ------------------------------------------------------------------------


def test_a_seam_without_eval_records_builds_an_empty_section():
    assert eval_report.build_eval_section(SimpleNamespace(), NOW) == ((), None)


def test_old_records_are_filtered_out_before_summarizing():
    rows, top_infra = build([trial(resolved=False, refused=1, task="old",
                                   ts="2026-09-01T09:00:00")])
    assert rows == () and top_infra is None


def test_below_the_fair_trials_floor_the_row_says_so():
    rows, top_infra = build([trial(resolved=True, task="a"),
                             trial(resolved=False, task="b")])   # 2 fair < the 5 floor
    [row] = rows
    assert (row["config"], row["trials"], row["fair_trials"]) == ("devin", 2, 2)
    assert row["infra_lost"] == 0
    assert row["pass1"] == "not enough fair trials yet (2)"
    assert top_infra is None


def test_at_the_floor_the_row_formats_fair_pass1_with_its_wilson_ci():
    records = ([trial(resolved=True, task=f"t{i}") for i in range(3)]
               + [trial(resolved=False, task=f"u{i}") for i in range(2)]
               + [trial(resolved=False, refused=1, task="r1")])   # infra: not a fair trial
    rows, top_infra = build(records)
    [row] = rows
    assert (row["trials"], row["fair_trials"], row["infra_lost"]) == (6, 5, 1)
    # wilson(3, 5) - the same interval test_daily_report's evals section pins
    assert row["pass1"] == "60% [23%-88%]"
    assert top_infra == "refused (1x)"


def test_top_infra_is_the_most_frequent_reason_across_configs():
    records = [trial(resolved=False, refused=1, task="a"),
               trial(resolved=False, refused=0, note="timed out after 60 min", task="b"),
               trial(config="claude", resolved=False, refused=0, exit=1, task="c"),
               trial(config="claude", resolved=False, refused=0,
                     note="timed out after 90 min", task="d")]
    rows, top_infra = build(records)
    assert top_infra == "timeout (2x)"                  # timeout x2 over refused/died x1
    assert [r["config"] for r in rows] == ["claude", "devin"]   # summarize sorts configs


def test_top_infra_tie_breaks_on_the_reason_name():
    """max(count, name): equal counts pick the lexicographically larger reason, so the
    line is deterministic - 'timeout' beats 'refused' at one apiece."""
    records = [trial(resolved=False, refused=1, task="a"),
               trial(resolved=False, refused=0, note="timed out", task="b")]
    _, top_infra = build(records)
    assert top_infra == "timeout (1x)"
