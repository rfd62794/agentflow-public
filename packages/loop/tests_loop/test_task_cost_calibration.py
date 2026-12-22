"""task_cost_calibration: context-keyed agent run pricing (spec part F,
Headroom_Admission_Integration_Directive).

run records and machine-sample rows are hand-built dicts in the ledger
shapes; every clock is a fixed aware stamp; nothing touches a file or the
real machine.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from agentflow_loop import task_cost_calibration as tcc

UTC = timezone.utc
T0 = datetime(2026, 10, 26, 12, 0, 0, tzinfo=UTC)


def _iso(dt):
    return dt.isoformat()


def _row(dt, *cats):
    """A machine-samples row at `dt` carrying one group per category."""
    return {"ts": _iso(dt),
            "groups": [{"app": f"app-{c}", "cat": c, "n": 1, "cpu": 5.0,
                        "rss_mb": 500.0} for c in cats]}


def _run(end, seconds, kind="devin", peak_mb=4096.0, peak_cpu=40.0):
    return {"at": _iso(end), "seconds": seconds, "agent_kind": kind,
            "peak_mb": peak_mb, "peak_cpu": peak_cpu}


def _limits(**kw):
    base = dict(agent_ram_gb=3.0, agent_cpu_pct=25,
                typical_cost_min_samples=5)
    base.update(kw)
    return SimpleNamespace(**base)


def _cost(ram_gb=3.0, cpu_pct=25.0, n=8):
    return {"ram_gb": ram_gb, "cpu_pct": cpu_pct, "n": n, "measured": True}


def _settings(**profile):
    return SimpleNamespace(state_dir="x", profile=profile,
                           limits=_limits())


def _seams(rows=(), records=(), kind="devin"):
    return SimpleNamespace(sample_rows=lambda sd: list(rows),
                           run_records=lambda sd: list(records),
                           kind=lambda agent: kind)


# --- the join -------------------------------------------------------------------


def test_runs_join_overlapping_rows_against_the_dominant_category():
    rows = [_row(T0 - timedelta(minutes=m), "game") for m in range(10)]
    runs = [_run(T0, 300.0)]                     # last 5 min of the window
    table = tcc.cost_by_context(runs, rows)
    assert table[("devin", "game")] == {"ram_gb_p90": 4.0,
                                       "cpu_pct_p90": 40.0, "n": 1}


def test_the_overlap_window_is_inclusive_at_both_edges():
    """A row exactly at `at - seconds` and one exactly at `at` each overlap
    the run alone; a second outside either side does not."""
    end = T0
    for ts, cat in ((end - timedelta(seconds=300), "game"),
                    (end, "browser")):
        table = tcc.cost_by_context([_run(end, 300.0)], [_row(ts, cat)])
        assert table == {("devin", cat): {"ram_gb_p90": 4.0,
                                         "cpu_pct_p90": 40.0, "n": 1}}
    for ts in (end + timedelta(seconds=1),
               end - timedelta(seconds=301)):
        assert tcc.cost_by_context([_run(end, 300.0)],
                                   [_row(ts, "game")]) == {}


def test_a_row_inside_the_window_counts_for_its_categories():
    rows = [_row(T0 - timedelta(seconds=100), "game"),
            _row(T0 - timedelta(seconds=50), "browser")]
    table = tcc.cost_by_context([_run(T0, 120.0)], rows)
    # game in 1 of 2 rows (half -> reaches), browser also half: the tie
    # breaks alphabetically -> browser
    assert table[("devin", "browser")]["n"] == 1


def test_dominant_needs_at_least_half_the_overlapping_rows():
    rows = [_row(T0 - timedelta(seconds=90), "game"),
            _row(T0 - timedelta(seconds=60), "game"),
            _row(T0 - timedelta(seconds=30), "browser"),
            _row(T0 - timedelta(seconds=10), "ide")]
    table = tcc.cost_by_context([_run(T0, 120.0)], rows)
    assert ("devin", "game") in table                  # 2/4 = exactly half
    rows[1] = _row(T0 - timedelta(seconds=60), "comms")
    assert tcc.cost_by_context([_run(T0, 120.0)], rows) == {}   # all 1/4: nothing


def test_an_idle_context_records_when_nothing_real_ran():
    rows = [_row(T0 - timedelta(seconds=60))]          # no non-harness groups
    table = tcc.cost_by_context([_run(T0, 120.0)], rows)
    assert table[("devin", tcc.IDLE)]["n"] == 1


def test_harness_and_other_rows_are_idle_not_contexts():
    rows = [_row(T0 - timedelta(seconds=60), "harness", "other")]
    table = tcc.cost_by_context([_run(T0, 120.0)], rows)
    assert table[("devin", tcc.IDLE)]["n"] == 1


def test_cells_key_by_agent_kind_and_p90s_use_run_peaks():
    rows = [_row(T0 - timedelta(minutes=m), "game") for m in range(30)]
    runs = ([_run(T0, 1800.0, kind="devin", peak_mb=1024.0 * i)
             for i in range(1, 6)]
            + [_run(T0, 60.0, kind="claude", peak_mb=2048.0)])
    table = tcc.cost_by_context(runs, rows)
    assert table[("devin", "game")]["n"] == 5
    assert table[("devin", "game")]["ram_gb_p90"] == 5.0      # p90 of 1..5 GB
    assert table[("claude", "game")]["n"] == 1


def test_malformed_records_and_rows_are_skipped():
    rows = [{"ts": "not-a-time", "groups": []}, "junk", None,
            _row(T0 - timedelta(seconds=30), "game")]
    runs = [{"at": "bad"}, {"at": _iso(T0)}, {"seconds": -1}, None,
            _run(T0, 120.0)]
    table = tcc.cost_by_context(runs, rows)
    assert table[("devin", "game")]["n"] == 1


def test_context_cost_gates_on_min_samples():
    table = {("devin", "game"): {"ram_gb_p90": 4.0, "cpu_pct_p90": 40.0,
                                "n": 5}}
    assert tcc.context_cost(table, "devin", "game") is not None
    assert tcc.context_cost(table, "devin", "game", min_samples=6) is None
    assert tcc.context_cost(table, "devin", "idle") is None
    assert tcc.context_cost(table, "devin", "game", min_samples="x") \
        is not None                                     # unparsable -> 1


# --- current_context ----------------------------------------------------------


def test_current_context_reads_only_the_recent_window():
    rows = [_row(T0 - timedelta(hours=2), "game"),      # outside the window
            _row(T0 - timedelta(seconds=60), "ide")]
    assert tcc.current_context(rows, T0) == "ide"


def test_current_context_is_none_without_recent_or_dominant_rows():
    assert tcc.current_context([], T0) is None
    rows = [_row(T0 - timedelta(seconds=90), "game"),
            _row(T0 - timedelta(seconds=60), "browser"),
            _row(T0 - timedelta(seconds=30), "ide")]
    assert tcc.current_context(rows, T0) is None        # 3-way split
    assert tcc.current_context(rows, "not-a-time") is None


# --- the admission hook ----------------------------------------------------------


def test_apply_raises_the_cost_freely(tmp_path):
    """A context where devin runs hot: the measured figure may raise the
    estimate past even the flat x 4 ceiling - evidence wins, upward."""
    rows = [_row(T0 - timedelta(seconds=s), "game") for s in (90, 60, 30)]
    runs = [_run(T0, 200.0, peak_mb=99 * 1024.0)] * 6
    st = _settings(calibrate=True)
    out = tcc.apply(st, st.limits, "devin", _cost(ram_gb=3.0),
                    seams=_seams(rows, runs), now=T0)
    assert out["ram_gb"] == 99.0 and out["measured"] is True
    assert out["n"] == 6


def test_apply_lowers_only_to_the_clamp_floor(tmp_path):
    """existing 4.0 with flat 3.0 -> floor 1.5, lower bound max(1.5, 2.5):
    a calibrated 0.2 lands at 2.5, never more than the floor under the
    existing measured p90."""
    rows = [_row(T0 - timedelta(seconds=s), "idle-src")
            for s in ()]                                # unused; context via game
    rows = [_row(T0 - timedelta(seconds=s), "game") for s in (90, 60, 30)]
    runs = [_run(T0, 200.0, peak_mb=0.2 * 1024.0, peak_cpu=0.2)] * 6
    st = _settings(calibrate=True)
    cost = _cost(ram_gb=4.0, cpu_pct=60.0)
    out = tcc.apply(st, st.limits, "devin", cost, seams=_seams(rows, runs),
                    now=T0)
    flat_floor = 3.0 * 0.5
    assert out["ram_gb"] == max(0.2, flat_floor, 4.0 - flat_floor) == 2.5
    assert out["cpu_pct"] == max(0.2, 25 * 0.5, 60.0 - 12.5) == 47.5


def test_apply_on_the_flat_guess_lowers_to_half_flat(tmp_path):
    """No measured figure (measured=False flat guesses): the floor is
    flat x 0.5 and the bound degrades to exactly it."""
    rows = [_row(T0 - timedelta(seconds=s), "game") for s in (90, 60, 30)]
    runs = [_run(T0, 200.0, peak_mb=0.1 * 1024.0)] * 6
    st = _settings(calibrate=True)
    cost = {"ram_gb": 3.0, "cpu_pct": 25, "n": 0, "measured": False}
    out = tcc.apply(st, st.limits, "devin", cost, seams=_seams(rows, runs),
                    now=T0)
    assert out["ram_gb"] == 1.5                         # flat 3.0 x 0.5


def test_apply_needs_the_flag(tmp_path):
    """Absent / false / "yes" all mean off: the priced() figure returns as
    passed, seams never read."""
    rows = [_row(T0 - timedelta(seconds=s), "game") for s in (90, 60, 30)]
    runs = [_run(T0, 200.0, peak_mb=9000.0)] * 6
    cost = _cost()
    for st in (_settings(), _settings(calibrate=False),
               _settings(calibrate="yes")):
        out = tcc.apply(st, st.limits, "devin", cost,
                        seams=_seams(rows, runs), now=T0)
        assert out is cost


def test_apply_needs_the_context_to_match(tmp_path):
    """Current context is `game`, but the table only knows `browser` runs:
    no entry for (devin, game) -> unchanged."""
    now_rows = [_row(T0 - timedelta(seconds=s), "game") for s in (90, 60, 30)]
    old_rows = [_row(T0 - timedelta(minutes=m), "browser")
                for m in (40, 30, 20)]
    runs = [_run(T0 - timedelta(minutes=35), 600.0, peak_mb=9000.0)] * 6
    st = _settings(calibrate=True)
    cost = _cost()
    out = tcc.apply(st, st.limits, "devin", cost,
                    seams=_seams(now_rows + old_rows, runs), now=T0)
    assert out is cost


def test_apply_under_min_samples_changes_nothing(tmp_path):
    rows = [_row(T0 - timedelta(seconds=s), "game") for s in (90, 60, 30)]
    runs = [_run(T0, 200.0)] * 4                        # n=4 < default 5
    st = _settings(calibrate=True)
    cost = _cost()
    out = tcc.apply(st, st.limits, "devin", cost, seams=_seams(rows, runs),
                    now=T0)
    assert out is cost


def test_apply_fail_soft_on_raising_seams(tmp_path):
    def boom(*a, **kw):
        raise RuntimeError("ledger gone")
    st = _settings(calibrate=True)
    cost = _cost()
    for seams in (SimpleNamespace(sample_rows=boom, run_records=boom,
                                  kind=boom),):
        assert tcc.apply(st, st.limits, "devin", cost, seams=seams,
                         now=T0) is cost
    out = tcc.apply(st, st.limits, "devin", cost,
                    seams=SimpleNamespace(sample_rows=lambda sd: [],
                                          run_records=boom, kind=boom),
                    now=T0)
    assert out is cost                                  # no context -> unchanged


def test_apply_never_raises_on_junk(tmp_path):
    st = _settings(calibrate=True)
    for bad in (None, "x", 3):
        assert tcc.apply(st, st.limits, "devin", bad,
                         seams=_seams(), now=T0) == bad
    assert tcc.apply(st, st.limits, "devin", _cost(),
                     seams=SimpleNamespace(sample_rows=lambda sd: None,
                                           run_records=lambda sd: None,
                                           kind=lambda a: "devin"),
                     now=T0) is not None
