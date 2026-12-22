"""machine_profile: the pure fold of machine-samples rows into the bounded,
versioned profile (Machine_Profile_Aggregation_Directive, part B).

Synthetic rows and fixed stamps only. `tz` is the fold's local-time seam -
FakeEastern fakes a US-style fall-back so the DST cases stay deterministic
on a machine in any zone (the repo ships no tzdata dependency).
"""

import json
from datetime import datetime, timedelta, timezone, tzinfo

from agentflow_loop import machine_profile as mp

UTC = timezone.utc
NOW = datetime(2026, 10, 26, 12, 0, 0, tzinfo=UTC)      # a Monday


class FakeEastern(tzinfo):
    """EDT(-4) until 2026-11-01 06:00 UTC, then EST(-5) - the US fall-back,
    as a tiny deterministic zone. fromutc is what astimezone() calls."""
    FLIP = datetime(2026, 11, 1, 6, 0)

    def utcoffset(self, dt):
        if dt is not None and dt.replace(tzinfo=None) >= datetime(2026, 11, 1, 2, 0):
            return timedelta(hours=-5)
        return timedelta(hours=-4)

    def dst(self, dt):
        return timedelta(hours=0) if self.utcoffset(dt) == timedelta(hours=-5) \
            else timedelta(hours=1)

    def tzname(self, dt):
        return "EST" if self.utcoffset(dt) == timedelta(hours=-5) else "EDT"

    def fromutc(self, dt):
        naive = dt.replace(tzinfo=None)
        off = -4 if naive < self.FLIP else -5
        return (naive + timedelta(hours=off)).replace(tzinfo=self)


def grp(app, cat, cpu=1.0, rss=100.0, n=1):
    return {"app": app, "cat": cat, "n": n, "cpu": cpu, "rss_mb": rss}


def row(ts, *groups, chrome=None, gpu=None):
    r = {"v": 1, "ts": ts, "cycle_ms": 5.0,
         "total": {"cpu": 10.0, "ram_used_mb": 8000.0, "ram_free_mb": 8000.0},
         "groups": list(groups)}
    if chrome is not None:
        r["chrome"] = chrome
    if gpu is not None:
        r["gpu"] = gpu
    return r


def iso(dt):
    return dt.isoformat(timespec="seconds")


def bucket(profile, key, hour):
    """The (key, hour-of-week) bucket: {"n", "days", "m", "k"}."""
    return profile["buckets"][key][str(hour)]


# --- hour-of-week ---------------------------------------------------------------


def test_hour_of_week_monday_is_zero_and_sunday_is_167():
    assert mp.hour_of_week(datetime(2026, 10, 26, 0, 30, tzinfo=UTC), UTC) == 0
    assert mp.hour_of_week(datetime(2026, 10, 28, 15, 0, tzinfo=UTC), UTC) \
        == 2 * 24 + 15
    assert mp.hour_of_week(datetime(2026, 11, 1, 23, 59, tzinfo=UTC), UTC) \
        == 167


def test_fold_places_values_in_app_and_cat_buckets():
    ts = iso(NOW)                                    # Monday 12:00 -> hour 12
    p = mp.fold(mp.empty(), [row(ts, grp("chrome.exe", "browser",
                                        cpu=42.0, rss=500.0))],
                NOW, UTC)
    date = NOW.date().isoformat()
    for key in ("chrome.exe", "cat:browser"):
        b = bucket(p, key, 12)
        assert b["n"] == 1 and b["days"] == {date: 1}
        assert b["m"]["cpu"] == [42.0] and b["m"]["rss_mb"] == [500.0]
    assert p["app_cat"]["chrome.exe"] == "browser"
    assert p["last_seen"]["chrome.exe"]


def test_hour_of_week_across_a_dst_fall_back_day():
    """The repeated-hour day: 01:59 EDT then 01:01 EST are consecutive in
    UTC but the same local hour-of-week; the session must not split across
    the clock step (UTC internally)."""
    tz = FakeEastern()
    a = "2026-11-01T01:59:00-04:00"                  # 05:59 UTC, local hour 145
    b = "2026-11-01T01:01:00-05:00"                  # 06:01 UTC, local hour 145
    assert mp.hour_of_week(mp.parse_ts(a), tz) == 6 * 24 + 1
    assert mp.hour_of_week(mp.parse_ts(b), tz) == 6 * 24 + 1
    p = mp.fold(mp.empty(), [row(a, grp("mygame.exe", "game")),
                             row(b, grp("mygame.exe", "game"))],
                datetime(2026, 11, 2, tzinfo=UTC), tz)
    assert p["open"]["mygame.exe"]["n"] == 2        # one session, not two
    b = bucket(p, "mygame.exe", 145)
    assert b["n"] == 2 and b["days"] == {"2026-11-01": 2}


# --- percentiles and the reservoir -----------------------------------------------


def test_percentile_on_a_known_series():
    import pytest
    assert mp.percentile(range(1, 101), 0.50) == pytest.approx(50.5)
    assert mp.percentile(range(1, 101), 0.90) == pytest.approx(90.1)
    assert mp.percentile(range(1, 101), 0.99) == pytest.approx(99.01)
    assert mp.percentile([], 0.5) is None
    assert mp.percentile([7], 0.9) == 7


def test_bucket_percentiles_from_merged_days():
    rows = [row(iso(NOW + timedelta(minutes=i)),
                grp("x.exe", "media", cpu=float(v)))
            for i, v in enumerate((10, 20, 30, 40, 50))]
    p = mp.fold(mp.empty(), rows, NOW, UTC)
    block = mp.bucket_percentiles(p["buckets"]["x.exe"]["12"])
    assert block["cpu"]["p50"] == 30
    assert block["cpu"]["p90"] == 46
    assert block["cpu"]["p99"] == 49.6


def test_reservoir_is_bounded_and_downsamples():
    rows = [row(iso(NOW + timedelta(seconds=15 * i)),
                grp("x.exe", "media", cpu=float(i)))
            for i in range(210)]
    p = mp.fold(mp.empty(), rows, NOW, UTC)
    b = bucket(p, "x.exe", 12)
    assert b["n"] == 210
    assert len(b["m"]["cpu"]) <= mp.RESERVOIR_CAP
    assert b["k"]["cpu"] >= 2                     # the downsample stride recorded
    assert all(0 <= v <= 249 for v in b["m"]["cpu"])   # a real subsample


# --- aging -------------------------------------------------------------------------


def test_aging_drops_slots_older_than_28_days():
    old = NOW - timedelta(days=35)       # a Monday, same hour bucket as NOW
    recent = NOW - timedelta(days=7)     # a Monday, same hour bucket as NOW
    p = mp.fold(mp.empty(),
                [row(iso(old), grp("a.exe", "media", cpu=1)),
                 row(iso(recent), grp("a.exe", "media", cpu=2))],
                NOW, UTC)
    days = p["buckets"]["a.exe"]["12"]["days"]
    assert recent.date().isoformat() in days
    assert old.date().isoformat() not in days
    assert mp.bucket_observations(p["buckets"]["a.exe"]["12"]) == 1


def test_aging_thins_the_reservoir_proportionally():
    """The counts-ring subtraction: when a day holding half a bucket's
    observations ages out, n halves and the reservoir keeps a uniform half
    of its stored values (the documented approximation)."""
    old = NOW - timedelta(days=35)               # Monday, same hour as NOW
    recent = NOW - timedelta(days=7)             # Monday, same hour as NOW
    rows = [row(iso(old + timedelta(seconds=30 * i)),
                grp("a.exe", "media", cpu=float(i)))
            for i in range(100)]
    rows += [row(iso(recent + timedelta(seconds=30 * i)),
                 grp("a.exe", "media", cpu=float(100 + i)))
             for i in range(100)]
    p = mp.fold(mp.empty(), rows, NOW, UTC)
    b = bucket(p, "a.exe", 12)
    assert b["n"] == 100                          # the old day subtracted
    assert len(b["m"]["cpu"]) == 100              # 200 stored -> uniform half
    assert b["days"] == {recent.date().isoformat(): 100}


def test_aging_removes_empty_buckets_and_keys():
    p = mp.fold(mp.empty(),
                [row(iso(NOW - timedelta(days=40)), grp("gone.exe", "media"))],
                NOW, UTC)
    assert "gone.exe" not in p["buckets"]
    assert "cat:media" not in p["buckets"]


def test_a_day_27_old_is_kept():
    edge = NOW - timedelta(days=27)
    p = mp.fold(mp.empty(), [row(iso(edge), grp("a.exe", "media"))],
                NOW, UTC)
    hour = str(edge.weekday() * 24 + edge.hour)
    days = p["buckets"]["a.exe"][hour]["days"]
    assert edge.date().isoformat() in days


# --- sessions ------------------------------------------------------------------------


def _spaced(start, step, count):
    return [start + timedelta(seconds=step * i) for i in range(count)]


def test_session_opens_extends_and_closes_on_a_gap():
    """x.exe vanishes from an unbroken 30 s sampling cadence: after > 3
    missed cycles its session closes, while y.exe runs straight through."""
    t = _spaced(NOW, 30, 7)
    rows = [row(iso(t[i]), grp("x.exe", "media"), grp("y.exe", "ide"))
            for i in range(3)]
    rows += [row(iso(t[i]), grp("y.exe", "ide")) for i in range(3, 7)]
    p = mp.fold(mp.empty(), rows, NOW, UTC)
    assert "x.exe" not in p["open"]                   # 150 s > 3 x 30 s step
    closed, = p["closed"]
    assert closed["app"] == "x.exe" and closed["cat"] == "media"
    assert closed["seconds"] == 60                   # 3 rows, 30 s apart
    assert p["open"]["y.exe"]["n"] == 7              # y ran straight through


def test_session_gap_threshold_uses_row_timestamps_not_a_constant():
    """A 100 s cadence yields a ~300 s gap threshold computed from the
    rows' own deltas: a 250 s absence keeps the session (a hardcoded
    3 x 30 s rule would have closed it), a 350 s absence closes it."""
    t = _spaced(NOW, 100, 3)
    rows = [row(iso(t[0]), grp("x.exe", "media"), grp("y.exe", "ide")),
            row(iso(t[1]), grp("x.exe", "media"), grp("y.exe", "ide")),
            row(iso(t[2]), grp("x.exe", "media"), grp("y.exe", "ide")),
            row(iso(t[2] + timedelta(seconds=250)), grp("y.exe", "ide"))]
    p = mp.fold(mp.empty(), rows, NOW, UTC)
    assert p["closed"] == [] and "x.exe" in p["open"]
    p = mp.fold(p, [row(iso(t[2] + timedelta(seconds=350)),
                        grp("y.exe", "ide"))], NOW, UTC)
    closed, = p["closed"]
    assert closed["app"] == "x.exe" and closed["seconds"] == 200


def test_single_row_sessions_drop_as_noise():
    t = _spaced(NOW, 30, 3)
    rows = [row(iso(t[0]), grp("y.exe", "ide"), grp("blip.exe", "media")),
            row(iso(t[1]), grp("y.exe", "ide")),
            row(iso(t[2]), grp("y.exe", "ide")),
            row(iso(t[2] + timedelta(minutes=5)), grp("y.exe", "ide"))]
    p = mp.fold(mp.empty(), rows, NOW, UTC)
    assert all(rec["app"] != "blip.exe" for rec in p["closed"])
    assert "blip.exe" not in p["open"]


def test_closed_session_record_shape():
    t = _spaced(NOW, 30, 3)
    rows = [row(iso(t[0]), grp("g.exe", "game", cpu=10, rss=1000),
                grp("y.exe", "ide")),
            row(iso(t[1]), grp("g.exe", "game", cpu=30, rss=1500),
                grp("y.exe", "ide"), gpu={"util": 55.0, "vram_mb": 8000.0}),
            row(iso(t[2]), grp("y.exe", "ide")),
            row(iso(t[2] + timedelta(minutes=5)), grp("y.exe", "ide"))]
    p = mp.fold(mp.empty(), rows, NOW, UTC)
    rec, = [r for r in p["closed"] if r["app"] == "g.exe"]
    assert rec["cat"] == "game" and rec["seconds"] == 30
    assert rec["peak_rss_mb"] == 1500.0 and rec["mean_rss_mb"] == 1250.0
    assert rec["peak_cpu"] == 30.0 and rec["mean_cpu"] == 20.0
    assert rec["peak_gpu"] == 55.0


def test_other_never_opens_a_session():
    rows = [row(iso(NOW + timedelta(seconds=30 * i)),
                grp("other", "other", n=50))
            for i in range(3)]
    p = mp.fold(mp.empty(), rows, NOW, UTC)
    assert "other" not in p["open"]
    assert p["buckets"]["other"]                    # its buckets still fold


def test_chrome_block_folds_metrics_and_a_pseudo_session():
    chrome = {"browser": 1, "child": 4, "gpu_proc": 1, "windows": 3,
              "tab_proxy": 2, "automation": 0}
    rows = [row(iso(NOW + timedelta(seconds=30 * i)),
                grp("chrome.exe", "browser", cpu=5, rss=900),
                chrome=chrome)
            for i in range(2)]
    p = mp.fold(mp.empty(), rows, NOW, UTC)
    b = bucket(p, "chrome", 12)
    assert b["m"]["windows"] == [3.0, 3.0]
    assert b["m"]["tab_proxy"] == [2.0, 2.0]
    sess = p["open"]["chrome"]
    assert sess["cat"] == "browser" and sess["n"] == 2
    assert sess["peak_rss"] == 900.0                # chrome.exe group's numbers


# --- privacy ---------------------------------------------------------------------


def test_canary_fields_never_reach_profile_or_sessions():
    """Hostile extra fields on a group entry (titles, URLs, command lines,
    paths) cannot leak: the fold copies the whitelisted fields only, and an
    app name that is not a safe exe name collapses to `other`."""
    canary = "hunt3r2-p455w0rd"
    hostile = {"app": "chrome.exe", "cat": "browser", "n": 1, "cpu": 1.0,
               "rss_mb": 100.0, "title": f"http://{canary}",
               "cmdline": f"--token={canary}", "note": f"C:\\{canary}"}
    shady = {"app": f"my {canary} app.exe", "cat": "media", "n": 1,
             "cpu": 2.0, "rss_mb": 50.0}
    t = _spaced(NOW, 30, 3)
    rows = [row(iso(t[0]), hostile, shady, grp("y.exe", "ide")),
            row(iso(t[1]), hostile, grp("y.exe", "ide")),
            row(iso(t[2]), grp("y.exe", "ide")),
            row(iso(t[2] + timedelta(minutes=5)), grp("y.exe", "ide"))]
    p = mp.fold(mp.empty(), rows, NOW, UTC)
    text = json.dumps(p)
    assert canary not in text and "cmdline" not in text
    assert "title" not in text
    assert "other" in p["buckets"]                   # the shady name folded here
    for sess in list(p["open"].values()) + p["closed"]:
        assert canary not in json.dumps(sess)
