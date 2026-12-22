"""agentflow_loop.wip - per-repo WIP caps, the smart review_cap adjuster, and the
stale-Blocked scan. Fake clock (an injected `now`, never datetime.now()) and fake
seams throughout - no real workspace is scanned, matching the injection
convention gates.default_seams/admission.default_seams already use."""

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import wip

NOW = datetime(2026, 9, 25, 12, 0)


def settings(tmp_path, wip_cfg=None, workspace=None):
    sd = tmp_path / "state"
    sd.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(workspace=workspace or (tmp_path / "ws"), state_dir=sd,
                           wip=wip_cfg or {}, protected=frozenset(),
                           brief_file=sd / "brief.md")


def row(repo="DemoRepo", name="X_Directive.md", status="Review", queued=True,
        log=(), assigned_to=None):
    return SimpleNamespace(repo=repo, path=Path(name), status=status,
                           has_queue_block=queued, queue_log=tuple(log),
                           assigned_to=assigned_to)


def seams(rows=(), files=(), states=None, admission=None):
    """The seams namespace wip.default_seams() produces, faked: `scan` is the
    workspace scan, `directive_files`/`read_state` feed review_durations_hours,
    `admission_seams` is passed through to admission.effective_limit, `install_name`
    and `live_runs` support install-scoped counting."""
    return SimpleNamespace(
        scan=lambda root: list(rows),
        directive_files=lambda repo_path: list(files),
        read_state=lambda path: (states or {}).get(Path(path).name,
                                                  SimpleNamespace(log=())),
        admission_seams=admission or SimpleNamespace(),
        install_name=lambda: "",    # default to empty; tests override as needed
        live_runs=lambda: {},       # default to no live runs; tests override as needed
    )


def review_log(opened: datetime, closed: datetime, note="looks good"):
    """A closed Review interval: `-> Review` then `Review -> Done`."""
    return (f"{opened:%Y-%m-%d %H:%M} · devin-tower · In progress → Review",
            f"{closed:%Y-%m-%d %H:%M} · robert-claude · Review → Done — {note}")


def blocked_log(when: datetime, note=""):
    tail = f" — {note}" if note else ""
    return (f"{when:%Y-%m-%d %H:%M} · devin-tower · In progress → Blocked{tail}",)


def durations_settings(tmp_path, hours_list, wip_cfg=None, closed=None):
    """Settings + seams where the repo's every directive shows closed Reviews of
    the given hour lengths, each closing `closed` (default: NOW) or i days back."""
    files, states = [], {}
    for i, hours in enumerate(hours_list):
        end = closed or (NOW - timedelta(days=i))
        start = end - timedelta(hours=hours)
        name = f"D_{i}.md"
        files.append(name)
        states[name] = SimpleNamespace(log=review_log(start, end))
    return settings(tmp_path, wip_cfg), seams(files=files, states=states)


def boost_settings(tmp_path, hours_list, *, pile=0, base_cap=2, wip_cfg=None,
                   closed=None):
    """Settings + seams for the reactive-boost tests: `hours_list` closed-Review
    durations each closing `closed` (default 1h ago - inside the 24h boost
    window), `pile` Review rows in the workspace scan, and a wip.json pinning
    today's base cap at base_cap (last_adjusted = today) so the daily adjuster
    is inert and the boost is the only moving part under test."""
    st_, sm = durations_settings(tmp_path, hours_list, wip_cfg=wip_cfg,
                                 closed=closed or (NOW - timedelta(hours=1)))
    (st_.state_dir / "wip.json").write_text(
        json.dumps({"DemoRepo": {"cap": base_cap,
                                 "last_adjusted": NOW.date().isoformat()}}))
    sm.scan = lambda root: [row(name=f"P_{i}.md") for i in range(pile)]
    return st_, sm


# --- counts -------------------------------------------------------------------


def test_counts_buckets_review_and_in_progress_separately(tmp_path):
    rows = [row(name="a.md", status="Review"), row(name="b.md", status="Review"),
            row(name="c.md", status="In progress"), row(name="d.md", status="Queued"),
            row(name="e.md", status="Blocked"),
            row(repo="OtherRepo", name="f.md", status="Review")]
    assert wip.counts("DemoRepo", "ws", seams(rows)) == (2, 1)


def test_counts_ignores_directives_without_a_queue_block(tmp_path):
    rows = [row(name="a.md", status="Review", queued=False),
            row(name="b.md", status="In progress", queued=False)]
    assert wip.counts("DemoRepo", "ws", seams(rows)) == (0, 0)


# --- caps ---------------------------------------------------------------------


def test_caps_explicit_review_cap_always_wins(tmp_path):
    st_, sm = durations_settings(tmp_path, [1.0, 2.0, 3.0], wip_cfg={"review_cap": 4})
    cap = wip.caps("DemoRepo", st_, NOW, sm)
    assert cap.review_cap == 4 and "explicit override" in cap.review_cap_why
    assert not (st_.state_dir / "wip.json").exists()    # the adjuster never ran


def test_caps_in_progress_defaults_to_effective_limit(tmp_path, monkeypatch):
    monkeypatch.setattr("directive_queue_mcp.admission.effective_limit",
                        lambda settings, now, seams: (3, "max_concurrent_agents=3"))
    st_ = settings(tmp_path, {"review_cap": 2})
    cap = wip.caps("DemoRepo", st_, NOW, seams())
    assert cap.in_progress_cap == 3 and "max_concurrent_agents=3" in cap.in_progress_cap_why


def test_caps_in_progress_zero_from_effective_limit_means_ungated(tmp_path, monkeypatch):
    """effective_limit's own 0 = 'no concurrency gate' convention, mirrored: the
    per-repo cap is unset (None), never a literal 0 that would forbid all work."""
    monkeypatch.setattr("directive_queue_mcp.admission.effective_limit",
                        lambda settings, now, seams: (0, "no concurrency gate"))
    st_ = settings(tmp_path, {"review_cap": 2})
    assert wip.caps("DemoRepo", st_, NOW, seams()).in_progress_cap is None


def test_caps_in_progress_explicit_override_wins(tmp_path, monkeypatch):
    monkeypatch.setattr("directive_queue_mcp.admission.effective_limit",
                        lambda settings, now, seams: (_ for _ in ()).throw(AssertionError(
                            "an explicit cap never consults the machine gate")))
    st_ = settings(tmp_path, {"review_cap": 2, "in_progress_cap": 5})
    cap = wip.caps("DemoRepo", st_, NOW, seams())
    assert cap.in_progress_cap == 5 and "explicit override" in cap.in_progress_cap_why


def test_caps_explicit_review_cap_is_not_clamped(tmp_path):
    """A human override wins outright - bounds govern the *adjuster*, not Robert."""
    st_ = settings(tmp_path, {"review_cap": 99, "in_progress_cap": 1})
    assert wip.caps("DemoRepo", st_, NOW, seams()).review_cap == 99


# --- review_durations_hours ---------------------------------------------------


def test_review_durations_pairs_review_entry_with_the_next_exit(tmp_path):
    start, end = NOW - timedelta(hours=10), NOW - timedelta(hours=4)
    sm = seams(files=["a.md"],
               states={"a.md": SimpleNamespace(log=review_log(start, end))})
    got = wip.review_durations_hours("DemoRepo", "ws", NOW - timedelta(days=7), sm)
    assert got == [pytest.approx(6.0)]


def test_review_durations_ignores_an_interval_closing_before_since(tmp_path):
    end = NOW - timedelta(days=10)                       # before the 7-day window
    sm = seams(files=["a.md"],
               states={"a.md": SimpleNamespace(
                   log=review_log(end - timedelta(hours=2), end))})
    assert wip.review_durations_hours("DemoRepo", "ws", NOW - timedelta(days=7), sm) == []


def test_review_durations_an_open_review_contributes_nothing(tmp_path):
    log = (f"{NOW - timedelta(hours=3):%Y-%m-%d %H:%M} · devin-tower · In progress → Review",)
    sm = seams(files=["a.md"], states={"a.md": SimpleNamespace(log=log)})
    assert wip.review_durations_hours("DemoRepo", "ws", NOW - timedelta(days=7), sm) == []


def test_review_durations_any_transition_out_of_review_closes_the_interval(tmp_path):
    """Review -> Blocked closes it too - only the `old` side names the exit."""
    start, end = NOW - timedelta(hours=8), NOW - timedelta(hours=2)
    log = (f"{start:%Y-%m-%d %H:%M} · devin-tower · In progress → Review",
           f"{end:%Y-%m-%d %H:%M} · devin-tower · Review → Blocked — sandbox refused")
    sm = seams(files=["a.md"], states={"a.md": SimpleNamespace(log=log)})
    assert wip.review_durations_hours("DemoRepo", "ws", NOW - timedelta(days=7), sm) == [
        pytest.approx(6.0)]


# --- smart_review_cap ---------------------------------------------------------


def test_smart_cap_raises_one_step_on_a_fast_median(tmp_path):
    st_, sm = durations_settings(tmp_path, [2.0, 4.0, 6.0])
    cap, why = wip.smart_review_cap("DemoRepo", st_, NOW, sm)
    assert cap == 2                                      # min_review_cap 1 + STEP 1
    assert "4.0h median" in why and "raising cap to 2" in why
    saved = json.loads((st_.state_dir / "wip.json").read_text(encoding="utf-8"))
    assert saved["DemoRepo"] == {"cap": 2, "last_adjusted": "2026-09-25"}


def test_smart_cap_never_adjusts_twice_on_the_same_day(tmp_path):
    st_, sm = durations_settings(tmp_path, [2.0, 4.0, 6.0])
    first, _ = wip.smart_review_cap("DemoRepo", st_, NOW, sm)
    second, why = wip.smart_review_cap("DemoRepo", st_, NOW + timedelta(hours=3), sm)
    assert first == second == 2 and "already checked today" in why


def test_smart_cap_hysteresis_band_never_moves(tmp_path):
    """A 24h median sits strictly between FAST(12)/SLOW(48): no change on either
    of two consecutive daily checks - the band is what stops cap oscillation."""
    st_, sm = durations_settings(tmp_path, [20.0, 24.0, 28.0])
    day1, why1 = wip.smart_review_cap("DemoRepo", st_, NOW, sm)
    day2, why2 = wip.smart_review_cap("DemoRepo", st_, NOW + timedelta(days=1), sm)
    assert day1 == day2 == 1
    assert "hysteresis" in why1 and "hysteresis" in why2


def test_smart_cap_sample_floor_blocks_even_a_fast_median(tmp_path):
    st_, sm = durations_settings(tmp_path, [1.0, 2.0])   # 2 < MIN_SAMPLES 3
    cap, why = wip.smart_review_cap("DemoRepo", st_, NOW, sm)
    assert cap == 1 and "(2 < 3)" in why


def test_smart_cap_never_exceeds_max_review_cap(tmp_path):
    st_, sm = durations_settings(tmp_path, [1.0, 2.0, 3.0])
    (st_.state_dir / "wip.json").write_text(
        json.dumps({"DemoRepo": {"cap": 6, "last_adjusted": "2026-09-24"}}))
    cap, why = wip.smart_review_cap("DemoRepo", st_, NOW, sm)
    assert cap == 6                                      # stays pinned at the bound


def test_smart_cap_never_drops_below_min_review_cap(tmp_path):
    st_, sm = durations_settings(tmp_path, [50.0, 60.0, 70.0])
    cap, why = wip.smart_review_cap("DemoRepo", st_, NOW, sm)
    assert cap == 1                                      # min_review_cap, not 0
    assert "lowering cap to 1" in why


def test_smart_cap_lowers_one_step_on_a_slow_median(tmp_path):
    st_, sm = durations_settings(tmp_path, [50.0, 60.0, 70.0])
    (st_.state_dir / "wip.json").write_text(
        json.dumps({"DemoRepo": {"cap": 4, "last_adjusted": "2026-09-24"}}))
    cap, why = wip.smart_review_cap("DemoRepo", st_, NOW, sm)
    assert cap == 3 and "lowering cap to 3" in why       # STEP 1, never a jump


def test_smart_cap_honours_configured_bounds_and_thresholds(tmp_path):
    cfg = {"review_fast_hours": 5, "review_slow_hours": 10,
           "min_review_cap": 2, "max_review_cap": 4}
    st_, sm = durations_settings(tmp_path, [11.0, 12.0, 13.0], wip_cfg=cfg)
    (st_.state_dir / "wip.json").write_text(
        json.dumps({"DemoRepo": {"cap": 4, "last_adjusted": "2026-09-24"}}))
    cap, _ = wip.smart_review_cap("DemoRepo", st_, NOW, sm)
    assert cap == 3                                      # 4 - STEP, floored at min 2


# --- the reactive review-cap boost --------------------------------------------


def test_caps_boosts_when_recent_drains_are_fast_and_the_pile_is_full(tmp_path):
    """The 2026-09-26 live case: base cap 2 with the daily adjuster already done
    for the day, three Reviews piled up, and the last closes took under an
    hour - caps() answers 3 and review_pile_hold stops refusing."""
    st_, sm = boost_settings(tmp_path, [0.4, 0.6], pile=3, base_cap=2)
    cap = wip.caps("DemoRepo", st_, NOW, sm)
    assert cap.review_cap == 3
    assert "+1 boost" in cap.review_cap_why
    assert "pile 3 >= cap" in cap.review_cap_why
    assert wip.review_pile_hold("DemoRepo", "ws", st_, NOW, sm) is None


def test_caps_no_boost_when_recent_drains_are_slow(tmp_path):
    st_, sm = boost_settings(tmp_path, [30.0, 40.0], pile=3, base_cap=2)
    cap = wip.caps("DemoRepo", st_, NOW, sm)
    assert cap.review_cap == 2 and "boost" not in cap.review_cap_why
    assert "(cap 2)" in wip.review_pile_hold("DemoRepo", "ws", st_, NOW, sm)


def test_caps_no_boost_below_the_min_samples_floor(tmp_path):
    """One fast close is luck, not a pattern - review_boost_min_samples holds."""
    st_, sm = boost_settings(tmp_path, [0.5], pile=3, base_cap=2)
    assert wip.caps("DemoRepo", st_, NOW, sm).review_cap == 2
    assert "(cap 2)" in wip.review_pile_hold("DemoRepo", "ws", st_, NOW, sm)


def test_caps_no_boost_when_the_fast_closes_predate_the_window(tmp_path):
    """Closes from 2 days ago are outside the 24h boost window even though the
    weekly adjuster's 7-day window would still see them."""
    st_, sm = boost_settings(tmp_path, [0.5, 0.5], pile=3, base_cap=2,
                             closed=NOW - timedelta(days=2))
    assert wip.caps("DemoRepo", st_, NOW, sm).review_cap == 2


def test_caps_no_boost_when_the_pile_is_under_the_cap(tmp_path):
    """Fast drains alone never raise the cap - the pile has to be pressing on it."""
    st_, sm = boost_settings(tmp_path, [0.4, 0.6], pile=1, base_cap=2)
    assert wip.caps("DemoRepo", st_, NOW, sm).review_cap == 2


def test_caps_explicit_review_cap_is_never_boosted(tmp_path):
    st_, sm = boost_settings(tmp_path, [0.4, 0.6], pile=5,
                             wip_cfg={"review_cap": 2})
    cap = wip.caps("DemoRepo", st_, NOW, sm)
    assert cap.review_cap == 2
    assert "explicit override" in cap.review_cap_why
    assert "boost" not in cap.review_cap_why
    assert "(cap 2)" in wip.review_pile_hold("DemoRepo", "ws", st_, NOW, sm)


def test_caps_boost_never_exceeds_max_review_cap(tmp_path):
    st_, sm = boost_settings(tmp_path, [0.4, 0.6], pile=9, base_cap=6)
    cap = wip.caps("DemoRepo", st_, NOW, sm)
    assert cap.review_cap == 6 and "boost" not in cap.review_cap_why


def test_caps_boost_steps_two_under_power_mode_max(tmp_path, monkeypatch):
    """The stretch bump: power mode `max` doubles the step, same bound."""
    monkeypatch.setattr("agentflow_loop.power.current",
                        lambda settings, now=None: "max")
    st_, sm = boost_settings(tmp_path, [0.4, 0.6], pile=4, base_cap=2)
    cap = wip.caps("DemoRepo", st_, NOW, sm)
    assert cap.review_cap == 4 and "+2 boost" in cap.review_cap_why


# --- the two holds ------------------------------------------------------------


def test_review_pile_hold_refuses_over_the_cap(tmp_path):
    st_ = settings(tmp_path, {"review_cap": 1})
    rows = [row(name="a.md"), row(name="b.md")]          # a Review pile of 2
    msg = wip.review_pile_hold("DemoRepo", "ws", st_, NOW, seams(rows))
    assert msg == ("DemoRepo's Review pile is 2 (cap 1); clear Reviews or "
                   "approve with --force and a reason")


def test_review_pile_hold_passes_at_or_under_the_cap(tmp_path):
    st_ = settings(tmp_path, {"review_cap": 2})
    rows = [row(name="a.md"), row(name="b.md")]
    assert wip.review_pile_hold("DemoRepo", "ws", st_, NOW, seams(rows)) is None


def test_in_progress_hold_refuses_a_repo_at_its_cap(tmp_path):
    st_ = settings(tmp_path, {"review_cap": 2, "in_progress_cap": 2})
    sm = seams()
    sm.live_runs = lambda: {("DemoRepo", "a.md"): {"pid": 11},
                            ("DemoRepo", "b.md"): {"pid": 22}}
    msg = wip.in_progress_hold("DemoRepo", "ws", st_, NOW, sm)
    assert msg == ("DemoRepo already runs 2 directive(s) on this install (cap 2); wait for one to "
                   "close or approve with --force and a reason")


def test_a_bare_in_progress_row_holds_no_slot(tmp_path):
    """The phantom the atomic-dispatch work exists for: In progress with no
    live run and no pending marker counts zero - a killed dispatch can never
    pin the cap with nothing running behind it."""
    st_ = settings(tmp_path, {"review_cap": 2, "in_progress_cap": 1})
    st_.name = "personal-laptop"
    rows = [row(name="a.md", status="In progress", assigned_to="devin-laptop")]
    assert wip.in_progress_hold("DemoRepo", "ws", st_, NOW, seams(rows)) is None


def test_a_pending_dispatch_marker_counts_toward_the_cap(tmp_path, monkeypatch):
    """An in-flight dispatch holds its slot from the moment its marker lands -
    a kill between launch and claim can never read as zero."""
    monkeypatch.setattr("directive_queue_mcp.admission.effective_limit",
                        lambda settings, now, seams: (1, "cap 1"))
    st_ = settings(tmp_path, {"review_cap": 2})
    pend = st_.state_dir / "dispatch_pending"
    pend.mkdir(parents=True)
    (pend / "DemoRepo__x.json").write_text(json.dumps(
        {"repo": "DemoRepo", "file": "x.md",
         "at": NOW.isoformat(timespec="seconds")}), encoding="utf-8")
    msg = wip.in_progress_hold("DemoRepo", "ws", st_, NOW, seams())
    assert "already runs 1" in msg


def test_in_progress_hold_is_ungated_when_effective_limit_is_zero(tmp_path, monkeypatch):
    monkeypatch.setattr("directive_queue_mcp.admission.effective_limit",
                        lambda settings, now, seams: (0, "no concurrency gate"))
    st_ = settings(tmp_path, {"review_cap": 2})
    rows = [row(name=f"{i}.md", status="In progress") for i in range(9)]
    assert wip.in_progress_hold("DemoRepo", "ws", st_, NOW, seams(rows)) is None


def test_in_progress_hold_ignores_tower_assigned_rows_on_laptop(tmp_path, monkeypatch):
    """Tower-assigned In-progress rows don't count toward laptop's cap - each install
    gates only its own runs, so a busy Tower doesn't block the laptop."""
    monkeypatch.setattr("directive_queue_mcp.admission.effective_limit",
                        lambda settings, now, seams: (1, "cap 1"))
    st_ = settings(tmp_path, {"review_cap": 2})
    st_.name = "personal-laptop"
    # Both rows are In progress, but assigned to devin-tower
    tower_rows = [row(name="a.md", status="In progress", assigned_to="devin-tower"),
                  row(name="b.md", status="In progress", assigned_to="devin-tower")]
    msg = wip.in_progress_hold("DemoRepo", "ws", st_, NOW, seams(rows=tower_rows))
    assert msg is None                                    # laptop is not held


def test_in_progress_hold_counts_laptop_assigned_rows_on_laptop(tmp_path, monkeypatch):
    """Laptop's own running work counts toward laptop's cap - since
    Dispatch_Atomic the slot is held by the live run record (and by a fresh
    dispatch marker), not by the queue row itself."""
    monkeypatch.setattr("directive_queue_mcp.admission.effective_limit",
                        lambda settings, now, seams: (1, "cap 1"))
    st_ = settings(tmp_path, {"review_cap": 2})
    st_.name = "personal-laptop"
    sm = seams()
    sm.live_runs = lambda: {("DemoRepo", "a.md"): {"pid": 7,
                                                 "install": "personal-laptop"}}
    msg = wip.in_progress_hold("DemoRepo", "ws", st_, NOW, sm)
    assert "already runs 1" in msg


def test_in_progress_hold_generic_agent_counts_with_live_run(tmp_path, monkeypatch):
    """Generic 'devin' assigned rows count only when there's a live run on this install."""
    monkeypatch.setattr("directive_queue_mcp.admission.effective_limit",
                        lambda settings, now, seams: (1, "cap 1"))
    st_ = settings(tmp_path, {"review_cap": 2})
    st_.name = "personal-laptop"

    generic_rows = [row(name="a.md", status="In progress", assigned_to="devin")]

    # With a live run on personal-laptop
    sm = seams(rows=generic_rows)
    sm.live_runs = lambda: {
        ("DemoRepo", "a.md"): {"install": "personal-laptop", "agent": "devin"}
    }
    msg = wip.in_progress_hold("DemoRepo", "ws", st_, NOW, sm)
    assert "already runs 1" in msg

    # Without a live run on personal-laptop
    sm2 = seams(rows=generic_rows)
    sm2.live_runs = lambda: {}
    msg2 = wip.in_progress_hold("DemoRepo", "ws", st_, NOW, sm2)
    assert msg2 is None


def test_counts_filters_by_install_name(tmp_path):
    """counts() only counts rows belonging to this install when install_name is provided."""
    rows = [
        row(name="tower.md", status="In progress"),  # will be tower-assigned
        row(name="laptop.md", status="In progress"), # will be laptop-assigned
        row(name="generic.md", status="In progress"),  # will be generic
    ]
    for r in rows:
        if r.path.name == "tower.md":
            r.assigned_to = "devin-tower"
        elif r.path.name == "laptop.md":
            r.assigned_to = "devin-laptop"
        else:
            r.assigned_to = "devin"

    # On personal-laptop with generic run: only laptop and generic (with live run) count
    sm = seams(rows=rows)
    sm.install_name = lambda: "personal-laptop"
    sm.live_runs = lambda: {("DemoRepo", "generic.md"): {"install": "personal-laptop"}}

    _, running = wip.counts("DemoRepo", "ws", sm, install_name="personal-laptop")
    assert running == 2  # laptop-assigned + generic (with live run)


def test_assignee_to_install_reads_the_queue_install_table():
    """The suffix -> install map is queue_block.INSTALL_SUFFIXES: the last
    `-`-separated part of the assignee decides, generic names map to None."""
    assert wip._assignee_to_install("devin-cleanroom") == "cleanroom"
    assert wip._assignee_to_install("devin-tower") == "tower-b"
    assert wip._assignee_to_install("claude-laptop") == "personal-laptop"
    assert wip._assignee_to_install("devin") is None


def test_should_count_row_counts_a_cleanroom_row_only_on_cleanroom():
    """A devin-cleanroom In-progress row counts for install 'cleanroom' and
    for no other install — install names compared directly, no suffix map."""
    d = row(name="c.md", status="In progress", assigned_to="devin-cleanroom")
    sm = seams()
    assert wip._should_count_row(d, "cleanroom", sm) is True
    assert wip._should_count_row(d, "tower-b", sm) is False
    assert wip._should_count_row(d, "personal-laptop", sm) is False


# --- stale_blocked ------------------------------------------------------------


def test_stale_blocked_returns_rows_older_than_the_threshold_oldest_first(tmp_path):
    old = blocked_log(NOW - timedelta(days=6), note="nothing yet")
    newer = blocked_log(NOW - timedelta(days=4), note="also waiting")
    rows = [row(name="fresh.md", status="Blocked",
                log=blocked_log(NOW - timedelta(days=1))),
            row(name="newer.md", status="Blocked", log=newer),
            row(name="old.md", status="Blocked", log=old)]
    got = wip.stale_blocked("ws", frozenset(), NOW, seams=seams(rows))
    assert [r["file"] for r in got] == ["old.md", "newer.md"]
    assert got[0]["days"] == pytest.approx(6.0)
    assert got[0]["suggestion"] == "drop needed"
    assert got[0]["since"] == NOW - timedelta(days=6)


def test_stale_blocked_suggestion_buckets(tmp_path):
    rows = [
        row(name="requeue.md", status="Blocked",
            log=blocked_log(NOW - timedelta(days=5), note="merge conflict; behind main")),
        row(name="rewrite.md", status="Blocked",
            log=blocked_log(NOW - timedelta(days=5), note="sandbox refused the push")),
        row(name="drop.md", status="Blocked",
            log=blocked_log(NOW - timedelta(days=5), note="unclear what happens next")),
    ]
    got = wip.stale_blocked("ws", frozenset(), NOW, seams=seams(rows))
    assert {r["file"]: r["suggestion"] for r in got} == {
        "requeue.md": "requeue", "rewrite.md": "rewrite", "drop.md": "drop needed"}


def test_stale_blocked_skips_protected_repos_and_undated_rows(tmp_path):
    rows = [row(repo="ProtectedApp", name="p.md", status="Blocked",
                log=blocked_log(NOW - timedelta(days=9))),
            row(name="nodate.md", status="Blocked", log=()),
            row(name="legacy.md", status="Blocked", queued=False,
                log=blocked_log(NOW - timedelta(days=9)))]
    assert wip.stale_blocked("ws", frozenset({"ProtectedApp"}), NOW,
                             seams=seams(rows)) == []


def test_stale_blocked_uses_the_latest_blocked_transition(tmp_path):
    """A Blocked -> In progress -> Blocked row is stale only from its most recent
    Blocked stamp - the older one does not make a fresh block look old."""
    log = (f"{NOW - timedelta(days=9):%Y-%m-%d %H:%M} · a · In progress → Blocked — first",
           f"{NOW - timedelta(days=8):%Y-%m-%d %H:%M} · a · Blocked → In progress",
           f"{NOW - timedelta(days=1):%Y-%m-%d %H:%M} · a · In progress → Blocked — again")
    rows = [row(name="x.md", status="Blocked", log=log)]
    assert wip.stale_blocked("ws", frozenset(), NOW, seams=seams(rows)) == []


def test_stale_blocked_honours_blocked_days(tmp_path):
    rows = [row(name="x.md", status="Blocked",
                log=blocked_log(NOW - timedelta(days=4), note="waiting"))]
    assert wip.stale_blocked("ws", frozenset(), NOW, blocked_days=7,
                             seams=seams(rows)) == []
    assert len(wip.stale_blocked("ws", frozenset(), NOW, blocked_days=3,
                                 seams=seams(rows))) == 1


# --- report_sections: the daily report's composition ------------------------------


def test_report_sections_composes_the_three_wip_sections(tmp_path, monkeypatch):
    """The tuple daily_report stores: medians for time-in-Review, one cap line
    per repo, and stale Blocked rows - with no gaps when every read works."""
    st = settings(tmp_path)
    monkeypatch.setattr(wip, "review_durations_hours",
                        lambda repo, ws, since, seams=None: [10.0, 20.0, 30.0])
    monkeypatch.setattr(wip, "caps",
                        lambda repo, st_, now, seams=None: SimpleNamespace(
                            review_cap=3, in_progress_cap=1))
    monkeypatch.setattr(wip, "counts", lambda repo, ws, seams=None: (5, 1))
    monkeypatch.setattr(wip, "stale_blocked",
                        lambda ws, protected, now, blocked_days=3, seams=None:
                        [{"repo": "R", "file": "Old.md", "since": NOW,
                          "days": 7, "note": "stuck", "suggestion": "rewrite"}])
    gaps = []
    tir, status, stale = wip.report_sections(
        st, ["R"], tmp_path, NOW, NOW - timedelta(days=7), frozenset(), None, gaps)
    assert tir == (("R", 20.0, 3),)
    assert status == ("R: review 5/3 (over), in-progress 1/1 (under)",)
    assert stale[0]["file"] == "Old.md" and gaps == []


def test_report_sections_names_each_failure_as_a_gap(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("nope")
    monkeypatch.setattr(wip, "review_durations_hours", boom)
    monkeypatch.setattr(wip, "caps", boom)
    monkeypatch.setattr(wip, "stale_blocked", boom)
    gaps = []
    tir, status, stale = wip.report_sections(
        settings(tmp_path), ["R"], tmp_path, NOW, NOW - timedelta(days=7),
        frozenset(), None, gaps)
    assert (tir, status, stale) == (None, None, None)
    assert len(gaps) == 3
    assert all("agentflow_loop.wip failed" in g for g in gaps)


def test_report_sections_needs_settings_for_the_cap_lines(tmp_path, monkeypatch):
    """No install settings: caps can't run - a named gap, while the other two
    sections still compose."""
    monkeypatch.setattr(wip, "review_durations_hours",
                        lambda repo, ws, since, seams=None: [4.0])
    monkeypatch.setattr(wip, "stale_blocked",
                        lambda *a, **k: [])
    gaps = []
    tir, status, stale = wip.report_sections(
        None, ["R"], tmp_path, NOW, NOW - timedelta(days=7), frozenset(), None, gaps)
    assert tir == (("R", 4.0, 1),) and status is None and stale == ()
    assert gaps == ["WIP-limit status: agentflow_loop.wip failed "
                    "(no install settings for wip.caps)"]
