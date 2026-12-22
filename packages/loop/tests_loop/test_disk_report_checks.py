"""disk_report_checks: the doctor `disk:` block (Disk_Report_Doctor_Directive).

Ledger rows and state files written into tmp_path only - the block reads
files, never walks a disk, and a missing reading is always ok.
"""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agentflow_loop import disk_report_checks as drc
from agentflow_loop import doctor, ledgers

NOW = datetime(2026, 10, 14, 12, 0, 0, tzinfo=timezone.utc)
DISK = {"ok_gb": 20, "aggressive_gb": 15, "critical_gb": 10}
GB = 1024 ** 3


def settings(tmp_path, janitor_cfg=None, **disk):
    cfg = dict(DISK)
    cfg.update(disk)
    j = {"disk": cfg}
    if janitor_cfg:
        j.update(janitor_cfg)
    return SimpleNamespace(state_dir=tmp_path / "sd", workspace=tmp_path / "ws",
                           janitor=j)


def write_row(tmp_path, ts, free_gb, tier="ok", critical_gb=10.0):
    ledgers.append(tmp_path / "sd", "disk-report",
                   {"volume": "C:", "free_gb": free_gb, "tier": tier,
                    "critical_gb": critical_gb,
                    "volumes": [{"drive": "C:", "free_gb": free_gb}],
                    "last_janitor": None}, now=ts)


def rows_by_prefix(out, prefix="disk:"):
    return [(ok, m) for ok, m in out if m.startswith(prefix)]


# --- the free/tier row ----------------------------------------------------------------


@pytest.mark.parametrize("free,tier,ok", [
    (25.0, "ok", True),
    (18.0, "housekeeping", True),
    (12.0, "aggressive", False),
    (5.0, "critical", False),
])
def test_the_free_row_renders_each_tier_and_reddens_at_aggressive(
        tmp_path, free, tier, ok):
    write_row(tmp_path, NOW, free, tier)
    rows = drc.doctor_checks(settings(tmp_path), now=NOW)
    free_row = next(m for _ok, m in rows if " GB free, tier=" in m)
    assert free_row == f"disk: C: {free:.1f} GB free, tier={tier}"
    assert dict((m, _ok) for _ok, m in rows)[free_row] is ok


def test_an_unreadable_free_reading_is_ok_never_a_fail(tmp_path):
    ledgers.append(tmp_path / "sd", "disk-report",
                   {"volume": "C:", "free_gb": None, "tier": "ok",
                    "critical_gb": 10.0, "volumes": None}, now=NOW)
    rows = drc.doctor_checks(settings(tmp_path), now=NOW)
    assert all(ok for ok, _ in rows)
    assert any("unreadable" in m for _, m in rows)


def test_a_stale_free_row_shows_its_age_and_is_never_red(tmp_path):
    write_row(tmp_path, NOW - timedelta(hours=3), 5.0, "critical")
    rows = drc.doctor_checks(settings(tmp_path), now=NOW)
    free_row = next((ok, m) for ok, m in rows if " GB free" in m)
    assert "stale" in free_row[1] and "3h" in free_row[1]
    assert free_row[0] is True                          # old news is not an alarm


def test_the_trend_row_is_not_red_on_a_short_span(tmp_path):
    write_row(tmp_path, NOW - timedelta(minutes=30), 30.0, "ok")
    write_row(tmp_path, NOW, 25.0, "ok")
    rows = drc.doctor_checks(settings(tmp_path), now=NOW)
    trend = next((ok, m) for ok, m in rows if m.startswith("disk: trend"))
    assert trend[0] is True and "not enough history" in trend[1]


# --- the trend row -------------------------------------------------------------------


def test_the_trend_row_reddens_under_three_days_to_critical(tmp_path):
    for i in range(7):                                   # falling 2 GB/day, 12 now
        write_row(tmp_path, NOW - timedelta(days=6 - i), 24.0 - 2 * i,
                  "aggressive")
    rows = drc.doctor_checks(settings(tmp_path), now=NOW)
    trend = next((ok, m) for ok, m in rows if m.startswith("disk: trend"))
    assert trend[0] is False
    assert "-2.0 GB/day" in trend[1] and "1 days to critical" in trend[1]


def test_the_trend_row_is_ok_without_a_falling_rate(tmp_path):
    for i in range(3):
        write_row(tmp_path, NOW - timedelta(days=2 - i), 40.0)
    rows = drc.doctor_checks(settings(tmp_path), now=NOW)
    trend = next((ok, m) for ok, m in rows if m.startswith("disk: trend"))
    assert trend[0] is True and "GB/day" in trend[1]


# --- the top row ------------------------------------------------------------------------


def test_the_top_row_reads_the_daily_cache_as_of_its_date(tmp_path):
    write_row(tmp_path, NOW, 40.0)
    (tmp_path / "sd" / "janitor").mkdir(parents=True)
    (tmp_path / "sd" / "janitor" / "disk_top.json").write_text(json.dumps({
        "ts": "2026-10-13T23:00:00+00:00",
        "rows": [{"category": "worktrees", "bytes": 100 * GB, "safe": "REVIEW",
                  "venv_bytes": 78 * GB},
                 {"category": "uv cache", "bytes": 19 * GB, "safe": "SAFE"},
                 {"category": "temp", "bytes": 4 * GB, "safe": "SAFE"},
                 {"category": "ledgers", "bytes": 2 * GB, "safe": "REVIEW"}],
        "truncated": False}), encoding="utf-8")
    rows = drc.doctor_checks(settings(tmp_path), now=NOW)
    top = next((ok, m) for ok, m in rows if m.startswith("disk: top:"))
    assert top[0] is True
    assert top[1] == ("disk: top: worktrees 100.0 GB (private venvs 78.0 GB), "
                      "uv cache 19.0 GB, temp 4.0 GB (as of 2026-10-13)")


def test_the_top_row_is_ok_before_the_first_daily_scan(tmp_path):
    write_row(tmp_path, NOW, 40.0)
    (tmp_path / "sd").mkdir(parents=True, exist_ok=True)
    rows = drc.doctor_checks(settings(tmp_path), now=NOW)
    top = next((ok, m) for ok, m in rows if m.startswith("disk: top:"))
    assert top == (True, "disk: top: no daily scan yet")


# --- the last janitor pass row -----------------------------------------------------------


def _janitor_files(tmp_path, tier="aggressive"):
    sd = tmp_path / "sd"
    (sd / "janitor").mkdir(parents=True)
    (sd / "janitor" / "disk_pressure.json").write_text(json.dumps(
        {"ts": "2026-10-14T08:00:00+00:00", "volume": "C:",
         "free_gb": 12.0, "tier": tier}), encoding="utf-8")
    (sd / "janitor.jsonl").write_text(
        json.dumps({"kind": "disk_pressure", "bytes": 2 * GB}) + "\n"
        + json.dumps({"kind": "pass", "ts": "2026-10-14T08:00:00Z",
                      "reaped": 2}) + "\n", encoding="utf-8")


def test_the_janitor_row_summarises_the_last_pass(tmp_path):
    _janitor_files(tmp_path)
    st = settings(tmp_path, janitor_cfg={"kinds": {"disk_pressure": True}})
    rows = drc.doctor_checks(st, now=NOW)
    row = next((ok, m) for ok, m in rows
               if m.startswith("disk: last janitor pass"))
    assert row[0] is True
    assert "tier=aggressive" in row[1] and "reaped=2" in row[1]
    assert "would_free=2.0 GB" in row[1]


def test_the_janitor_row_reddens_when_the_kind_is_disabled_at_aggressive(tmp_path):
    _janitor_files(tmp_path, tier="aggressive")
    st = settings(tmp_path)                # no [janitor.kinds] -> every kind off
    rows = drc.doctor_checks(st, now=NOW)
    row = next((ok, m) for ok, m in rows
               if m.startswith("disk: last janitor pass"))
    assert row[0] is False
    assert "[janitor.kinds] disk_pressure" in row[1]


def test_the_janitor_row_is_ok_when_none_is_recorded(tmp_path):
    write_row(tmp_path, NOW, 40.0)
    rows = drc.doctor_checks(settings(tmp_path), now=NOW)
    row = next((ok, m) for ok, m in rows
               if m.startswith("disk: last janitor pass"))
    assert row == (True, "disk: last janitor pass: none recorded")


# --- everything missing is still all-ok ----------------------------------------------------


def test_missing_data_is_never_a_fail(tmp_path):
    rows = drc.doctor_checks(settings(tmp_path), now=NOW)
    assert all(ok for ok, _ in rows)
    assert [m for _, m in rows] == [
        "disk: C: no reading yet", "disk: trend: no history yet",
        "disk: top: no daily scan yet",
        "disk: last janitor pass: none recorded"]


def test_no_state_dir_is_one_ok_row(tmp_path):
    rows = drc.doctor_checks(SimpleNamespace(state_dir=None), now=NOW)
    assert rows == [(True, "disk: no state_dir configured")]


# --- the doctor prefix row ------------------------------------------------------------------


def test_disk_rows_classify_as_disk_report_never_fastpath_n():
    """Without the _RULES entry these messages would classify fastpath.N and
    renumber the real fastpath findings - pinned here."""
    assert doctor._classify("disk: C: 5.0 GB free, tier=critical", 1)[:2] == \
        ("disk.report", "warn")
    assert doctor._classify("disk: trend -2.4 GB/day, ~2 days to critical",
                            1)[:2] == ("disk.report", "warn")
    assert doctor._classify("disk: checks unreadable (x)", 1)[:2] == \
        ("disk.report", "warn")
