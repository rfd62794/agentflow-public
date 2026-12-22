from datetime import datetime
from types import SimpleNamespace

from agentflow_loop import rejection_telemetry

NOW = datetime(2026, 10, 4, 12, 0, 0)


def _rec(command, started):
    return {"refused_command": command, "started": started}


def test_normalise_collapses_whitespace_and_truncates():
    assert rejection_telemetry.normalise("  ls   a\tb  ") == "ls a b"
    assert len(rejection_telemetry.normalise("x" * 200)) == 80


def test_top_refused_ranks_and_windows():
    records = [
        _rec("git push --force", "2026-10-03T10:00:00"),
        _rec("git   push --force", "2026-10-02T10:00:00"),   # same after normalise
        _rec("Get-ChildItem x", "2026-10-03T09:00:00"),
        _rec("python -c 1", "2026-10-01T08:00:00"),
        _rec("git push --force", "2026-09-01T10:00:00"),     # outside the 7d window
        _rec("", "2026-10-03T10:00:00"),                     # nothing refused
        _rec(None, "2026-10-03T10:00:00"),
        _rec("ls a", "not-a-date"),                          # unparseable started
        {"started": "2026-10-03T10:00:00"},                  # key absent entirely
    ]
    top = rejection_telemetry.top_refused(records, now=NOW)
    assert top == [("git push --force", 2), ("Get-ChildItem x", 1),
                   ("python -c 1", 1)]


def test_top_refused_ties_break_alphabetically():
    records = [
        _rec("zzz", "2026-10-03T10:00:00"),
        _rec("aaa", "2026-10-03T10:00:00"),
    ]
    top = rejection_telemetry.top_refused(records, now=NOW)
    assert top == [("aaa", 1), ("zzz", 1)]


def test_top_refused_respects_n_and_since_days():
    records = [
        _rec("a", "2026-10-04T10:00:00"),
        _rec("b", "2026-10-04T10:00:00"),
        _rec("c", "2026-10-01T10:00:00"),                      # outside the 1d window
        _rec("d", "2026-10-01T10:00:00"),
    ]
    top = rejection_telemetry.top_refused(records, n=2, since_days=1, now=NOW)
    assert top == [("a", 1), ("b", 1)]


def test_load_records_returns_dicts(monkeypatch):
    import devin_cli_mcp.runs as runs

    monkeypatch.setattr(
        runs, "all_records",
        lambda: [SimpleNamespace(to_dict=lambda: {"refused_command": "x",
                                                  "started": "2026-10-03T10:00:00"})])
    assert rejection_telemetry.load_records() == [
        {"refused_command": "x", "started": "2026-10-03T10:00:00"}]


def test_load_records_never_raises(monkeypatch):
    import devin_cli_mcp.runs as runs

    def boom():
        raise RuntimeError("no runs dir")

    monkeypatch.setattr(runs, "all_records", boom)
    assert rejection_telemetry.load_records() == []


def test_doctor_rows_reports_the_top_refused():
    records = [
        _rec("git push --force", "2026-10-03T10:00:00"),
        _rec("git push --force", "2026-10-02T10:00:00"),
        _rec("Get-ChildItem x", "2026-10-03T09:00:00"),
    ]
    rows = rejection_telemetry.doctor_rows(now=NOW, loader=lambda: records)
    assert rows == [(True, "rejection deaths (7d): top refused: "
                         "git push --force x2; Get-ChildItem x x1")]


def test_doctor_rows_reports_none_when_the_window_is_empty():
    rows = rejection_telemetry.doctor_rows(
        now=NOW, loader=lambda: [_rec("x", "2020-01-01T00:00:00")])
    assert rows == [(True, "rejection deaths (7d): none")]


def test_doctor_rows_never_raises():
    def boom():
        raise RuntimeError("loader exploded")

    rows = rejection_telemetry.doctor_rows(now=NOW, loader=boom)
    assert rows == [(True, "rejection deaths (7d): none")]
    assert all(ok for ok, _ in rows)
