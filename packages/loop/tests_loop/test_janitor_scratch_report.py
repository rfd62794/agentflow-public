"""janitor_scratch_report: bounded_size's wall-clock budget and link-skipping,
the report.json/report.md writer, summary_line and load_report. tmp_path
fixtures only - nothing here touches a real workspace path."""

import json
import os
import subprocess
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agentflow_loop import janitor_scratch_report as report

NOW = datetime(2026, 10, 20, 12, 0, 0, tzinfo=timezone.utc)


def settings(tmp_path):
    return SimpleNamespace(state_dir=tmp_path / "sd")


def rows():
    return [{"path": "C:/w/small", "bytes": 10, "set": "scratch",
             "class": "keep", "reason": "in use", "age_days": 4.5,
             "truncated": False},
            {"path": "C:/w/big", "bytes": 1000, "set": "scratch",
             "class": "reapable", "reason": "all proofs pass", "age_days": 9.0,
             "truncated": False},
            {"path": "C:/w/mid", "bytes": 100, "set": "extra",
             "class": "not_allowlisted", "reason": "", "age_days": 30.0,
             "truncated": True}]


# --- bounded_size --------------------------------------------------------------


def test_bounded_size_sums_files_recursively(tmp_path):
    d = tmp_path / "sized"
    (d / "sub").mkdir(parents=True)
    (d / "a.bin").write_bytes(b"x" * 100)
    (d / "sub" / "b.bin").write_bytes(b"y" * 50)
    assert report.bounded_size(d) == {"bytes": 150, "truncated": False}
    assert d.exists()


def test_bounded_size_flags_a_blown_budget_with_a_fake_clock(tmp_path):
    d = tmp_path / "sized"
    d.mkdir()
    (d / "a.bin").write_bytes(b"x" * 10)
    (d / "b.bin").write_bytes(b"y" * 10)
    times = iter([0.0, 0.0, 5.0, 100.0, 100.0, 100.0])
    out = report.bounded_size(d, budget_s=20.0, clock=lambda: next(times))
    assert out["truncated"] is True and out["bytes"] < 20


def test_bounded_size_never_descends_into_a_link(tmp_path):
    """A junction's target contributes nothing to the size and is not walked."""
    target = tmp_path / "target"
    target.mkdir()
    (target / "big.bin").write_bytes(b"z" * 500)
    d = tmp_path / "sized"
    d.mkdir()
    (d / "a.bin").write_bytes(b"x" * 10)
    link = d / "linked"
    try:
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "mklink", "/j", str(link), str(target)],
                           capture_output=True, check=True)
        else:
            os.symlink(target, link, target_is_directory=True)
    except (OSError, subprocess.SubprocessError):
        pytest.skip("cannot create a junction/symlink here")
    out = report.bounded_size(d)
    assert out == {"bytes": 10, "truncated": False}
    assert (target / "big.bin").is_file()


# --- write_report / summary_line / load_report -----------------------------------


def test_write_report_is_largest_first_with_totals_on_top(tmp_path):
    st = settings(tmp_path)
    outdir = report.write_report(st, rows(), NOW)
    data = json.loads((outdir / "report.json").read_text(encoding="utf-8"))
    assert [r["path"] for r in data["rows"]] == ["C:/w/big", "C:/w/mid",
                                               "C:/w/small"]
    assert data["totals"] == {"dirs": 3, "bytes": 1110, "reapable_dirs": 1,
                              "reapable_bytes": 1000}
    assert data["generated"] == NOW.isoformat(timespec="seconds")
    md = (outdir / "report.md").read_text(encoding="utf-8")
    assert md.index("C:/w/big") < md.index("C:/w/mid") < md.index("C:/w/small")
    assert "1.1 KiB" in md and "reapable" in md


def test_write_report_carries_the_undeleted_section(tmp_path):
    st = settings(tmp_path)
    undeleted = [{"path": "C:/w/big", "error": "access denied",
                  "remaining": ["a", "b"]}]
    outdir = report.write_report(st, rows(), NOW, undeleted=undeleted)
    data = json.loads((outdir / "report.json").read_text(encoding="utf-8"))
    assert data["undeleted"] == undeleted
    md = (outdir / "report.md").read_text(encoding="utf-8")
    assert "undeleted" in md.lower() and "access denied" in md


def test_write_report_creates_only_the_report_dir(tmp_path):
    st = settings(tmp_path)
    outdir = report.write_report(st, [], NOW)
    assert outdir == tmp_path / "sd" / "janitor" / "scratch"
    assert sorted(p.name for p in outdir.iterdir()) == ["report.json",
                                                       "report.md"]


def test_write_report_is_atomic_and_leaves_no_temp_file(tmp_path, monkeypatch):
    st = settings(tmp_path)
    outdir = report.write_report(st, rows(), NOW)
    old = (outdir / "report.json").read_text(encoding="utf-8")
    seen = []
    real_replace = os.replace

    def spy(src, dst):
        # At swap time the target still holds the COMPLETE old report and the
        # temp file already holds the complete new one: no partial file visible.
        seen.append((json.loads(open(dst, encoding="utf-8").read())
                     if str(dst).endswith(".json") else None,
                     open(src, encoding="utf-8").read()))
        real_replace(src, dst)

    monkeypatch.setattr(report.os, "replace", spy)
    report.write_report(st, rows()[:1], NOW)
    assert json.loads(old)["totals"]["dirs"] == 3
    assert seen[0][0]["totals"]["dirs"] == 3 and json.loads(seen[0][1])["totals"]["dirs"] == 1
    assert sorted(p.name for p in outdir.iterdir()) == ["report.json", "report.md"]
    assert report.load_report(st)["totals"]["dirs"] == 1


def test_a_failed_swap_keeps_the_old_report_and_cleans_the_temp(tmp_path,
                                                                 monkeypatch):
    st = settings(tmp_path)
    outdir = report.write_report(st, rows(), NOW)

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(report.os, "replace", boom)
    with pytest.raises(OSError):
        report.write_report(st, [], NOW)
    assert sorted(p.name for p in outdir.iterdir()) == ["report.json", "report.md"]
    assert report.load_report(st)["totals"]["dirs"] == 3       # old report intact


def test_summary_line_counts_the_reapable_rows(tmp_path):
    line = report.summary_line(rows(), apply=False)
    assert "1 dirs reclaimable" in line and "0.0 GB" in line
    assert "report" in line and line.endswith("apply=false")
    assert report.summary_line(rows(), apply=True).endswith("apply=true")


def test_load_report_round_trips_and_tolerates_corruption(tmp_path):
    st = settings(tmp_path)
    assert report.load_report(st) is None                    # missing file
    report.write_report(st, rows(), NOW)
    data = report.load_report(st)
    assert data["totals"]["dirs"] == 3
    bad = tmp_path / "sd" / "janitor" / "scratch" / "report.json"
    bad.write_text("not json {", encoding="utf-8")
    assert report.load_report(st) is None                    # corrupt file
