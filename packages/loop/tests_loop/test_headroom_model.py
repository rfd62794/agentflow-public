"""headroom_model: the pure free-RAM/CPU predictor and quiet-gap finder
(Headroom_Model_Directive, part C).

Hand-built profile dicts in the shape machine_profile.empty() declares
(buckets hold {"n", "days", "m", "k"}; sessions are ledger records), fixed
aware stamps and the `tz` seam - nothing reads the machine, a file or the
wall clock.
"""

from datetime import datetime, timedelta, timezone
from pathlib import Path

from agentflow_loop import headroom_model as hm
from agentflow_loop import machine_profile as mp

UTC = timezone.utc
MON = datetime(2026, 10, 26, 10, 30, 0, tzinfo=UTC)   # Monday 10:30 -> how 10
SUN = datetime(2026, 10, 25, 22, 30, 0, tzinfo=UTC)   # Sunday 22:30 -> how 166
TOTALS = {"ram_total_gb": 32.0, "cores": 16}


def bucket(n, cpu=None, rss=None):
    """A (key, hour-of-week) bucket: `n` observations, one reservoir value
    per metric (p90 == the value)."""
    m = {}
    if cpu is not None:
        m["cpu"] = [float(cpu)]
    if rss is not None:
        m["rss_mb"] = [float(rss)]
    return {"n": n, "days": {}, "m": m, "k": {}}


def sess(app, cat="game", peak_rss_mb=1024.0, peak_cpu=10.0, n=1):
    """`n` machine-sessions records for `app` at the given peaks."""
    return [{"app": app, "cat": cat,
             "start": "2026-10-01T20:00:00+00:00",
             "end": "2026-10-01T21:00:00+00:00", "seconds": 3600,
             "peak_rss_mb": peak_rss_mb, "mean_rss_mb": peak_rss_mb,
             "peak_cpu": peak_cpu, "mean_cpu": peak_cpu}
            for _ in range(n)]


def profile(cat_buckets=None, sessions=None, open_sessions=None):
    """An empty()-shaped profile with the given cat:<x> -> {how: bucket}
    buckets, session records and in-progress open sessions."""
    p = mp.empty()
    for key, hours in (cat_buckets or {}).items():
        p["buckets"][key] = {str(h): b for h, b in hours.items()}
    if sessions:
        p["sessions"] = list(sessions)
    for app, cat, n_rows in (open_sessions or []):
        p["open"][app] = {"app": app, "cat": cat, "n": n_rows,
                          "start": MON.isoformat(), "last": MON.isoformat(),
                          "sum_rss": 0.0, "peak_rss": 0.0,
                          "sum_cpu": 0.0, "peak_cpu": 0.0, "peak_gpu": None}
    return p


def busy_profile():
    """Three ascending hours at MON's hour-of-week 10/11/12 - the horizon
    tests read the max over the touched subset."""
    return profile({"cat:game": {10: bucket(20, cpu=10.0, rss=1000.0),
                                 11: bucket(20, cpu=50.0, rss=5000.0),
                                 12: bucket(20, cpu=90.0, rss=9000.0)}})


# --- horizons --------------------------------------------------------------------


def test_horizon_30_sees_only_the_current_hour():
    h = hm.predict(busy_profile(), MON, (), TOTALS, 30, tz=UTC)
    assert h.basis == "hour-of-week p90 over next 30 min"
    assert h.ram_free_gb == round(32.0 - hm.OS_RESERVE_GB - 1000 / 1024, 2)
    assert h.cpu_free_pct == 90.0


def test_horizon_60_reaches_the_next_hour():
    h = hm.predict(busy_profile(), MON, (), TOTALS, 60, tz=UTC)
    assert h.ram_free_gb == round(32.0 - hm.OS_RESERVE_GB - 5000 / 1024, 2)
    assert h.cpu_free_pct == 50.0


def test_horizon_120_reaches_two_hours_out():
    h = hm.predict(busy_profile(), MON, (), TOTALS, 120, tz=UTC)
    assert h.ram_free_gb == round(32.0 - hm.OS_RESERVE_GB - 9000 / 1024, 2)
    assert h.cpu_free_pct == 10.0


def test_no_app_path_uses_the_max_over_covered_buckets():
    """Two categories sum inside one hour; the horizon max still rules."""
    p = profile({"cat:game": {10: bucket(20, cpu=10.0, rss=1000.0)},
                 "cat:browser": {10: bucket(20, cpu=20.0, rss=2000.0),
                                 11: bucket(20, cpu=5.0, rss=500.0)}})
    h = hm.predict(p, MON, (), TOTALS, 60, tz=UTC)
    # hour 10: 3000 MB / 30%; hour 11: 500 MB / 5% -> the max drives
    assert h.ram_free_gb == round(32.0 - hm.OS_RESERVE_GB - 3000 / 1024, 2)
    assert h.cpu_free_pct == 70.0


# --- the running profiled app path -------------------------------------------------


def test_running_profiled_app_prices_its_session_peaks():
    p = profile(sessions=sess("starfield.exe", peak_rss_mb=9216.0,
                              peak_cpu=55.0, n=14))
    h = hm.predict(p, MON, ("starfield.exe",), TOTALS, 60, tz=UTC)
    assert h.ram_free_gb == 21.0                 # 32 - 2 - 9.0 GB
    assert h.cpu_free_pct == 45.0
    assert h.confidence == "medium"              # 14 sessions
    assert "starfield.exe" in h.basis and "n=14" in h.basis


def test_session_p90_reads_the_peak_distribution():
    records = (sess("witcher.exe", peak_rss_mb=1024.0, n=9)
               + sess("witcher.exe", peak_rss_mb=5120.0, n=5))
    h = hm.predict(profile(sessions=records), MON, ("witcher.exe",),
                   TOTALS, 60, tz=UTC)
    assert h.ram_free_gb == 25.0                 # p90 peak = 5 GB
    assert h.confidence == "medium"              # 14 sessions


def test_two_profiled_apps_sum_their_peaks():
    records = (sess("starfield.exe", peak_rss_mb=9216.0, peak_cpu=55.0, n=10)
               + sess("witcher.exe", peak_rss_mb=4096.0, peak_cpu=30.0, n=10))
    h = hm.predict(profile(sessions=records), MON,
                   ("starfield.exe", "witcher.exe"), TOTALS, 60, tz=UTC)
    assert h.ram_free_gb == 17.0                 # 32 - 2 - 13 GB
    assert h.cpu_free_pct == 15.0


def test_four_sessions_fall_back_to_the_bucket_path():
    p = profile({"cat:game": {10: bucket(20, cpu=10.0, rss=1000.0)}},
                sessions=sess("starfield.exe", n=4))
    h = hm.predict(p, MON, ("starfield.exe",), TOTALS, 30, tz=UTC)
    assert h.basis == "hour-of-week p90 over next 30 min"


def test_open_sessions_count_toward_the_session_floor():
    records = sess("starfield.exe", peak_rss_mb=9216.0, peak_cpu=55.0, n=4)
    p = profile(sessions=records,
                open_sessions=[("starfield.exe", "game", 5)])
    h = hm.predict(p, MON, ("starfield.exe",), TOTALS, 60, tz=UTC)
    assert "starfield.exe" in h.basis            # 4 closed + 1 open = 5


def test_harness_running_app_is_never_the_priced_load():
    p = profile({"cat:game": {10: bucket(20, cpu=10.0, rss=1000.0)}},
                sessions=sess("python.exe", cat="harness", n=10))
    h = hm.predict(p, MON, ("python.exe",), TOTALS, 30, tz=UTC)
    assert h.basis == "hour-of-week p90 over next 30 min"


def test_harness_category_buckets_are_excluded():
    p = profile({"cat:harness": {10: bucket(20, cpu=95.0, rss=20000.0)},
                 "cat:game": {10: bucket(20, cpu=10.0, rss=1000.0)}})
    h = hm.predict(p, MON, (), TOTALS, 30, tz=UTC)
    assert h.ram_free_gb == round(32.0 - hm.OS_RESERVE_GB - 1000 / 1024, 2)
    assert h.cpu_free_pct == 90.0


def test_running_forms_normalize_to_the_same_apps():
    p = profile(sessions=sess("starfield.exe", peak_rss_mb=9216.0, n=6))
    want = hm.predict(p, MON, ("starfield.exe",), TOTALS, 60, tz=UTC)
    for running in (["starfield.exe"], [("starfield.exe", "game")],
                    [{"app": "starfield.exe", "cat": "game"}],
                    (("starfield.exe",), {"game"})):
        assert hm.predict(p, MON, running, TOTALS, 60, tz=UTC) == want


# --- confidence --------------------------------------------------------------------


def test_confidence_session_series_thresholds():
    for n, want in ((4, "low"), (5, "medium"), (19, "medium"), (20, "high")):
        p = profile(sessions=sess("starfield.exe", n=n))
        assert hm.confidence(p, ("starfield.exe",)) == want


def test_confidence_bucket_series_thresholds():
    for n, want in ((9, "low"), (10, "medium"), (20, "high")):
        p = profile({"cat:game": {10: bucket(n, cpu=10.0, rss=1000.0)}})
        h = hm.predict(p, MON, (), TOTALS, 30, tz=UTC)
        assert h.confidence == want


# --- reserve and clamping ---------------------------------------------------------


def test_ram_free_never_goes_negative():
    p = profile({"cat:game": {10: bucket(20, cpu=10.0, rss=40000.0)}})
    h = hm.predict(p, MON, (), TOTALS, 30, tz=UTC)
    assert h.ram_free_gb == 0.0


def test_cpu_free_stays_inside_0_100():
    heavy = profile({"cat:game": {10: bucket(20, cpu=150.0, rss=100.0)}})
    assert hm.predict(heavy, MON, (), TOTALS, 30, tz=UTC).cpu_free_pct == 0.0
    empty_hours = profile({"cat:game": {20: bucket(20, cpu=10.0, rss=100.0)}})
    h = hm.predict(empty_hours, MON, (), TOTALS, 30, tz=UTC)
    assert h.cpu_free_pct == 100.0
    assert h.ram_free_gb == 30.0                 # totals minus the reserve
    assert h.confidence == "low"                 # covered hours unobserved


# --- gaps and quiet_until -----------------------------------------------------------


def quiet_profile():
    """Sunday 22:00 -> Monday 02:00 is proven quiet; Monday 02:00 is busy."""
    quiet = bucket(15, cpu=5.0, rss=2048.0)
    return profile({"cat:other": {166: quiet, 167: quiet, 0: quiet,
                                  1: quiet, 2: bucket(15, cpu=80.0,
                                                      rss=2048.0)}})


def test_gaps_wraps_sunday_into_monday():
    wins = hm.gaps(quiet_profile(), SUN, 6, totals=TOTALS, tz=UTC)
    assert wins == [(datetime(2026, 10, 25, 22, 0, tzinfo=UTC),
                     datetime(2026, 10, 26, 2, 0, tzinfo=UTC),
                     28.0, 95.0)]


def test_gaps_needs_proven_buckets():
    thin = bucket(5, cpu=5.0, rss=2048.0)
    p = profile({"cat:other": {166: thin, 167: thin}})
    assert hm.gaps(p, SUN, 4, totals=TOTALS, tz=UTC) == []


def test_gaps_respects_the_cpu_threshold():
    loud = bucket(15, cpu=30.0, rss=2048.0)
    p = profile({"cat:other": {166: loud, 167: loud}})
    assert hm.gaps(p, SUN, 4, totals=TOTALS, tz=UTC) == []


def test_gaps_needs_a_ram_total():
    assert hm.gaps(quiet_profile(), SUN, 6, tz=UTC) == []


def test_quiet_until_is_the_window_end():
    h = hm.predict(quiet_profile(), SUN, (), TOTALS, 30, tz=UTC)
    assert h.quiet_until == datetime(2026, 10, 26, 2, 0, tzinfo=UTC)


def test_quiet_until_none_when_the_hour_is_busy():
    loud = profile({"cat:game": {10: bucket(20, cpu=80.0, rss=1000.0)}})
    h = hm.predict(loud, MON, (), TOTALS, 30, tz=UTC)
    assert h.quiet_until is None


# --- fail-soft, determinism, purity ---------------------------------------------------


def test_empty_and_malformed_profiles_fall_back():
    for bad in (None, {}, "junk", [], mp.empty()):
        h = hm.predict(bad, MON, (), TOTALS, 60, tz=UTC)
        assert h.confidence == "low" and h.basis == "no profile"
        assert h.ram_free_gb == 30.0 and h.cpu_free_pct == 100.0
        assert h.quiet_until is None


def test_malformed_inputs_never_raise():
    h = hm.predict(busy_profile(), "not-a-time", object(), None, "x", tz=UTC)
    assert h.confidence == "low" and h.basis == "no profile"
    assert hm.gaps("junk", None, "x") == []
    assert hm.confidence(None, None) == "low"


def test_determinism():
    p = profile({"cat:game": {10: bucket(20, cpu=10.0, rss=1000.0)}},
                sessions=sess("starfield.exe", n=6))
    args = (p, MON, ("starfield.exe",), TOTALS, 60)
    assert hm.predict(*args, tz=UTC) == hm.predict(*args, tz=UTC)
    assert hm.gaps(quiet_profile(), SUN, 6, totals=TOTALS, tz=UTC) \
        == hm.gaps(quiet_profile(), SUN, 6, totals=TOTALS, tz=UTC)


def test_module_is_pure():
    """No I/O, no clock, no ambient state in the model's own source."""
    src = Path(hm.__file__).read_text(encoding="utf-8")
    for token in ("open(", "datetime.now", "subprocess", "os.environ"):
        assert token not in src
