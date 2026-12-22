"""machine_profile_store: the profile file's load/save/cursor lifecycle
(Machine_Profile_Aggregation_Directive, part B).

Synthetic machine-samples.jsonl lines under tmp_path; no real clock, no
real machine.
"""

import json
from datetime import datetime, timedelta, timezone

from agentflow_loop import machine_profile as mp
from agentflow_loop import machine_profile_store as mps

UTC = timezone.utc
NOW = datetime(2026, 10, 26, 12, 0, 0, tzinfo=UTC)      # a Monday


def grp(app, cat, cpu=1.0, rss=100.0):
    return {"app": app, "cat": cat, "n": 1, "cpu": cpu, "rss_mb": rss}


def rec(ts, *groups):
    return {"v": 1, "ts": ts, "cycle_ms": 5.0,
            "total": {"cpu": 10.0, "ram_used_mb": 8000.0},
            "groups": list(groups)}


def write_samples(state_dir, *records):
    path = state_dir / "machine-samples.jsonl"
    with path.open("a", encoding="utf-8") as fh:
        for r in records:
            fh.write(json.dumps(r) + "\n")
    return path


def spaced(start, step, count):
    return [start + timedelta(seconds=step * i) for i in range(count)]


# --- update: incremental fold and cursor ---------------------------------------------


def test_update_folds_rows_and_writes_the_profile(tmp_path):
    t = spaced(NOW, 30, 2)
    write_samples(tmp_path, rec(t[0].isoformat(timespec="seconds"),
                                grp("chrome.exe", "browser", cpu=8, rss=900)),
                          rec(t[1].isoformat(timespec="seconds"),
                                grp("chrome.exe", "browser", cpu=9, rss=950)))
    out = mps.update(tmp_path, NOW)
    assert out["status"] == "ok" and out["folded"] == 2
    data = json.loads((tmp_path / mps.PROFILE_FILENAME).read_text())
    assert data["v"] == mp.SCHEMA_V
    assert data["cursor_ts"]
    assert "chrome.exe" in data["buckets"]


def test_update_is_incremental_and_idempotent(tmp_path):
    t = spaced(NOW, 30, 2)
    write_samples(tmp_path, rec(t[0].isoformat(timespec="seconds"),
                                grp("a.exe", "media")),
                          rec(t[1].isoformat(timespec="seconds"),
                                grp("a.exe", "media")))
    first = mps.update(tmp_path, NOW)
    before = (tmp_path / mps.PROFILE_FILENAME).read_bytes()
    second = mps.update(tmp_path, NOW)
    assert first["folded"] == 2 and second["folded"] == 0
    assert (tmp_path / mps.PROFILE_FILENAME).read_bytes() == before
    # a third, newer row folds and only the new row folds
    write_samples(tmp_path, rec((t[1] + timedelta(seconds=30))
                                .isoformat(timespec="seconds"),
                                grp("a.exe", "media")))
    third = mps.update(tmp_path, NOW)
    assert third["folded"] == 1


def test_session_close_flushes_to_the_ledger(tmp_path):
    """g.exe leaves an unbroken 30 s cadence for 4 cycles -> its session
    closes and one machine-sessions line lands; y.exe stays open."""
    t = spaced(NOW, 30, 6)
    write_samples(
        tmp_path,
        rec(t[0].isoformat(timespec="seconds"),
            grp("g.exe", "game", cpu=10, rss=1000), grp("y.exe", "ide")),
        rec(t[1].isoformat(timespec="seconds"),
            grp("g.exe", "game", cpu=30, rss=1500), grp("y.exe", "ide")),
        *[rec(t[i].isoformat(timespec="seconds"), grp("y.exe", "ide"))
          for i in range(2, 6)])
    out = mps.update(tmp_path, NOW)
    assert out["sessions"] == 1
    lines = (tmp_path / mps.SESSIONS_FILENAME).read_text().splitlines()
    assert len(lines) == 1
    rec_line = json.loads(lines[0])
    assert rec_line["v"] == 1
    assert rec_line["app"] == "g.exe" and rec_line["cat"] == "game"
    assert rec_line["peak_rss_mb"] == 1500.0 and rec_line["peak_cpu"] == 30.0
    assert rec_line["ts"] == rec_line["end"]         # envelope ts = session end


def test_sessions_resume_across_updates(tmp_path):
    """Open sessions persist in the profile: a run that ends mid-session
    resumes the SAME session on the next update, not a new one."""
    t = spaced(NOW, 30, 3)
    write_samples(tmp_path, rec(t[0].isoformat(timespec="seconds"),
                                grp("chrome.exe", "browser")),
                          rec(t[1].isoformat(timespec="seconds"),
                                grp("chrome.exe", "browser")))
    mps.update(tmp_path, NOW)
    write_samples(tmp_path, rec(t[2].isoformat(timespec="seconds"),
                                grp("chrome.exe", "browser")))
    out = mps.update(tmp_path, NOW)
    sess = out["profile"]["open"]["chrome.exe"]
    assert sess["n"] == 3                            # resumed, not restarted
    assert sess["start"] == t[0].astimezone(UTC).isoformat()


def test_update_never_rewrites_the_samples_ledger(tmp_path):
    t = spaced(NOW, 30, 1)
    path = write_samples(tmp_path, rec(t[0].isoformat(timespec="seconds"),
                                       grp("a.exe", "media")))
    before = path.read_bytes()
    mps.update(tmp_path, NOW)
    assert path.read_bytes() == before               # the sampler owns rotation


# --- load/save robustness ---------------------------------------------------------


def test_corrupt_profile_quarantined_and_recovers(tmp_path):
    path = tmp_path / mps.PROFILE_FILENAME
    path.write_text("{{{{ not json {{{{", encoding="utf-8")
    profile = mps.load(tmp_path)
    assert profile["buckets"] == {} and profile["v"] == mp.SCHEMA_V
    assert (tmp_path / (mps.PROFILE_FILENAME + ".bad")).read_text() \
        == "{{{{ not json {{{{"                        # evidence kept
    t = spaced(NOW, 30, 1)
    write_samples(tmp_path, rec(t[0].isoformat(timespec="seconds"),
                                grp("a.exe", "media")))
    out = mps.update(tmp_path, NOW)
    assert out["status"] == "ok" and out["profile"]["buckets"]


def test_wrong_schema_version_is_quarantined(tmp_path):
    path = tmp_path / mps.PROFILE_FILENAME
    path.write_text(json.dumps({"v": 99, "buckets": {"x": {}}}),
                    encoding="utf-8")
    profile = mps.load(tmp_path)
    assert profile["buckets"] == {}
    assert (tmp_path / (mps.PROFILE_FILENAME + ".bad")).exists()


def test_missing_profile_loads_empty_and_bad_state_dir_is_fail_soft(tmp_path):
    assert mps.load(tmp_path)["buckets"] == {}
    assert mps.update(tmp_path / "nonexistent") ["status"] in ("ok", "error")
    assert mps.read_sessions(tmp_path) == []


def test_rotate_sessions_drops_lines_older_than_90_days(tmp_path):
    path = tmp_path / mps.SESSIONS_FILENAME
    old = (NOW - timedelta(days=100)).isoformat(timespec="seconds")
    new = (NOW - timedelta(days=1)).isoformat(timespec="seconds")
    path.write_text(json.dumps({"v": 1, "ts": old, "app": "a.exe"}) + "\n"
                    + json.dumps({"v": 1, "ts": new, "app": "b.exe"}) + "\n"
                    + "garbage\n", encoding="utf-8")
    out = mps.rotate_sessions(tmp_path, NOW)
    assert out == {"kept": 1, "dropped": 2}
    kept = json.loads(path.read_text().splitlines()[0])
    assert kept["app"] == "b.exe"


# --- the size bound -----------------------------------------------------------------


def test_profile_stays_under_2mb_on_a_28_day_feed(tmp_path):
    """The directive's bound: a synthetic 28-day, 30 s cadence feed of 12
    apps (each present every cycle) must keep machine-profile.json under
    2 MB - the store's thin() enforces it when the caps alone would not."""
    apps = [(f"app{i:02}.exe", "media" if i % 3 else "game")
            for i in range(12)]
    start = NOW - timedelta(days=28)
    rows = 28 * 24 * 60 * 2                          # 80,640 cycles

    def feed():
        for i in range(rows):
            ts = (start + timedelta(seconds=30 * i)).isoformat(
                timespec="seconds")
            yield {"v": 1, "ts": ts, "cycle_ms": 5.0,
                   "total": {"cpu": 40.0},
                   "groups": [grp(app, cat, cpu=float(i % 100),
                                  rss=100.0 + i % 500)
                              for app, cat in apps]}

    profile = mp.fold(mp.empty(), feed(), NOW, UTC)
    assert mps.save(tmp_path, profile) is True
    size = (tmp_path / mps.PROFILE_FILENAME).stat().st_size
    assert size < 2 * 1024 * 1024
    assert size > 100 * 1024                          # real data, not empty
    assert json.loads((tmp_path / mps.PROFILE_FILENAME).read_text())["v"] \
        == mp.SCHEMA_V
