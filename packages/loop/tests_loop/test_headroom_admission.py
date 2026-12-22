"""headroom_admission: the evidence-based replacement for the gaming
overlay's flat numbers (Headroom_Admission_Integration_Directive, part D).

Everything is synthetic: headroom figures are hand-built Headroom objects,
the seams are fakes, the settings are SimpleNamespaces - nothing reads the
real machine, a file or the wall clock (mode_limits calls use tmp_path
state dirs and fixed `now`s like test_power.py's).
"""

from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_loop import headroom_admission as ha
from agentflow_loop import headroom_model as hm
from agentflow_loop import power

NOW = datetime(2026, 10, 26, 14, 30).astimezone()
TOTAL = 32.0
HARD = {"min_free_ram_gb": power.HARD_MIN_FREE_RAM_GB,
        "max_cpu_pct": power.HARD_MAX_CPU_PCT, "ram_total_gb": TOTAL}


def _limits(**kw):
    base = dict(max_concurrent_agents=3, min_free_ram_gb=4.0, max_cpu_pct=0,
                agent_cpu_pct=25, agent_ram_gb=3.0, solo_hours="",
                budget_reserve_minutes=60, cpu_sample_seconds=60,
                skip_on_battery=False)
    base.update(kw)
    return SimpleNamespace(**base)


def _settings(tmp_path, mode=None, profile=None, power_cfg=None, **limits):
    st = SimpleNamespace(state_dir=tmp_path, limits=_limits(**limits),
                         power=power_cfg or {})
    if profile is not None:
        st.profile = profile
    if mode:
        for_ = timedelta(hours=2) if mode == "max" else None
        power.set_mode(st, mode, for_=for_, now=NOW)
    return st


def _headroom(ram_free, cpu_free, confidence="medium", basis=None):
    return hm.Headroom(
        ram_free_gb=ram_free, cpu_free_pct=cpu_free, confidence=confidence,
        basis=basis or "game starfield.exe running: p90 9.0 GB, CPU 55%, n=14 sessions")


def _seams(headroom=None, running=("starfield.exe",), profile=None,
           totals=None):
    """apply()'s seam fakes: a snapshot triple and a fixed predict answer."""
    totals = {"ram_total_gb": TOTAL} if totals is None else totals
    return SimpleNamespace(
        snapshot=lambda s, now: (profile if profile is not None
                                 else {"open": {a: {} for a in running}},
                                 tuple(running), totals),
        predict=lambda *a, **kw: headroom)


def _apply(st, headroom, limits=None, **seam_kw):
    return ha.apply(st, NOW, st.limits if limits is None else limits,
                    seams=_seams(headroom, **seam_kw))


# --- the flag -----------------------------------------------------------------


def test_enabled_only_on_the_literal_true(tmp_path):
    assert ha.enabled(SimpleNamespace(profile={"admission": True}))
    for off in ({}, {"admission": False}, {"admission": "yes"},
                {"admission": 1}, {"admission": "true"}, None):
        st = SimpleNamespace() if off is None else SimpleNamespace(profile=off)
        assert not ha.enabled(st)


def test_flag_off_returns_the_input_untouched(tmp_path):
    for cfg in (None, {}, {"admission": False}, {"admission": "yes"}):
        st = _settings(tmp_path, profile=cfg)
        assert ha.apply(st, NOW, st.limits) is st.limits


def test_flag_off_never_touches_the_seams(tmp_path):
    st = _settings(tmp_path, profile={"admission": False})

    def boom(*a, **kw):
        raise AssertionError("flag off must not read the profile")

    out = ha.apply(st, NOW, st.limits,
                   seams=SimpleNamespace(snapshot=boom, predict=boom))
    assert out is st.limits


# --- when it does not apply -----------------------------------------------------


def test_no_running_apps_is_unchanged(tmp_path):
    st = _settings(tmp_path, profile={"admission": True})
    out = _apply(st, _headroom(21.0, 45.0), running=())
    assert out is st.limits


def test_no_totals_is_unchanged(tmp_path):
    st = _settings(tmp_path, profile={"admission": True})
    out = _apply(st, _headroom(21.0, 45.0), totals={})
    assert out is st.limits


def test_low_confidence_is_unchanged(tmp_path):
    st = _settings(tmp_path, profile={"admission": True})
    out = _apply(st, _headroom(21.0, 45.0, confidence="low"))
    assert out is st.limits


def test_an_hour_of_week_headroom_is_unchanged(tmp_path):
    """Only a running profiled app's Headroom tightens; the bucket-path basis
    (and 'no profile') carries no ' running:' marker."""
    st = _settings(tmp_path, profile={"admission": True})
    for basis in ("hour-of-week p90 over next 60 min", "no profile"):
        h = _headroom(21.0, 45.0, confidence="high", basis=basis)
        assert _apply(st, h) is st.limits
        assert ha.tighten_for_headroom(st.limits, st.limits, h, HARD) \
            is st.limits


def test_no_headroom_is_unchanged(tmp_path):
    st = _settings(tmp_path, profile={"admission": True})
    assert _apply(st, None) is st.limits
    assert ha.tighten_for_headroom(st.limits, st.limits, None, HARD) \
        is st.limits


def test_a_missing_profile_is_unchanged(tmp_path):
    st = _settings(tmp_path, profile={"admission": True})
    out = ha.apply(st, NOW, st.limits,
                   seams=_seams(_headroom(21.0, 45.0), profile={},
                                running=()))
    assert out is st.limits                          # no open sessions -> no running set


def test_raising_pieces_return_the_input(tmp_path):
    """The store, the snapshot and predict itself may all die: the limits
    that come back are the input, and no exception escapes."""
    st = _settings(tmp_path, profile={"admission": True})

    def boom(*a, **kw):
        raise RuntimeError("dead")

    out = ha.apply(st, NOW, st.limits,
                   seams=SimpleNamespace(snapshot=boom, predict=boom))
    assert out is st.limits
    seams = _seams(_headroom(21.0, 45.0))
    seams.predict = boom
    assert ha.apply(st, NOW, st.limits, seams=seams) is st.limits


def test_tighten_survives_malformed_inputs(tmp_path):
    st = _settings(tmp_path)
    for bad in (None, "junk", object()):
        assert ha.tighten_for_headroom(st.limits, st.limits, bad, HARD) \
            is st.limits
    h = SimpleNamespace(confidence="high", basis="game x.exe running: p90",
                        ram_free_gb="x", cpu_free_pct=None)
    lim = ha.tighten_for_headroom(st.limits, st.limits, h, HARD)
    # No usable free numbers: floor/ceiling untouched, the agent count still
    # clamps to its never-below-1 floor off zero measurable slots.
    assert lim.min_free_ram_gb == 4.0 and lim.max_cpu_pct == 0
    assert lim.max_concurrent_agents == 1


# --- the evidence values ---------------------------------------------------------


def test_a_light_game_gets_more_room_than_the_gaming_constants(tmp_path):
    """The worked example: a 3 GB / 15%-CPU game on a 32 GB box. Gaming's
    flat 4.0 GB / 60% / 2 agents become floor 4.0, ceiling 75, 3 slots."""
    st = _settings(tmp_path, mode="gaming", profile={"admission": True})
    lim = _apply(st, _headroom(27.0, 85.0, confidence="high",
                               basis="game light.exe running: p90 3.0 GB, "
                                     "CPU 15%, n=20 sessions"))
    assert lim.min_free_ram_gb == 4.0        # 32 - 27 - 1.0, under the base floor
    assert lim.max_cpu_pct == 75.0           # 85 - 10 margin vs gaming's 60
    assert lim.max_concurrent_agents == 3    # cpu slots 85//25=3 vs gaming's 2
    assert lim.agent_cpu_pct == 25           # untouched overlay field


def test_a_heavy_game_tightens_past_the_gaming_constants(tmp_path):
    """9 GB / 55% CPU: floor 10.0 GB (32 - 21 - 1.0), ceiling 35, 1 agent."""
    st = _settings(tmp_path, mode="gaming", profile={"admission": True})
    lim = _apply(st, _headroom(21.0, 45.0))
    assert lim.min_free_ram_gb == 10.0
    assert lim.max_cpu_pct == 35.0
    assert lim.max_concurrent_agents == 1    # cpu slots 45//25=1


def test_an_extreme_game_leaves_one_agent_at_the_cpu_floor(tmp_path):
    """A saturating game (headroom 2 GB / 10% CPU free): floor lands at 29,
    the CPU evidence at the MIN_CPU_CEILING_PCT guard - never 0 (off)."""
    st = _settings(tmp_path, mode="gaming", profile={"admission": True})
    lim = _apply(st, _headroom(2.0, 10.0, confidence="high"))
    assert lim.min_free_ram_gb == 29.0       # 32 - 2 - 1.0
    assert lim.max_cpu_pct == ha.MIN_CPU_CEILING_PCT
    assert lim.max_concurrent_agents == 1    # never below 1


def test_margins_are_the_directive_constants():
    assert ha.HEADROOM_MARGIN_GB == 1.0 and ha.CPU_MARGIN_PCT == 10.0


def test_the_hard_bounds_hold_at_exactly_1_5_and_95(tmp_path):
    """A huge free-side prediction may land the floor exactly on the 1.5 GB
    hard minimum; the ceiling can never pass the 95% hard cap even when the
    install's own base and the evidence both overshoot it."""
    st = _settings(tmp_path, min_free_ram_gb=1.5, max_cpu_pct=120,
                   profile={"admission": True})
    lim = _apply(st, _headroom(31.0, 200.0, confidence="high"))
    assert lim.min_free_ram_gb == power.HARD_MIN_FREE_RAM_GB   # evidence 0.0
    assert lim.max_cpu_pct == power.HARD_MAX_CPU_PCT           # min(95, 120, 190)
    st = _settings(tmp_path, min_free_ram_gb=1.5, profile={"admission": True})
    lim = _apply(st, _headroom(0.5, 5.0, confidence="high"))
    assert lim.min_free_ram_gb == 30.5       # 32 - 0.5 - 1.0, saturated box
    assert lim.max_cpu_pct == ha.MIN_CPU_CEILING_PCT


def test_the_base_configured_ceiling_is_never_exceeded(tmp_path):
    """base max_cpu_pct 80 beats a lazy 90 the model would allow."""
    st = _settings(tmp_path, mode="gaming", max_cpu_pct=80,
                   profile={"admission": True})
    lim = _apply(st, _headroom(29.0, 99.0, confidence="high"))
    assert lim.max_cpu_pct == 80.0


def test_an_unset_base_cpu_ceiling_gets_the_evidence_one(tmp_path):
    """max_cpu_pct 0 = no ceiling: the model's 75 lands as a real ceiling -
    going from unset to bounded IS a tightening, not a loosening."""
    st = _settings(tmp_path, max_cpu_pct=0, profile={"admission": True})
    lim = _apply(st, _headroom(27.0, 85.0, confidence="high"))
    assert lim.max_cpu_pct == 75.0


def test_the_base_ram_floor_is_never_undercut(tmp_path):
    """A quiet-machine prediction (free 29 GB) suggests floor 2.0, but the
    install configured 6.0: base wins."""
    st = _settings(tmp_path, min_free_ram_gb=6.0, profile={"admission": True})
    lim = _apply(st, _headroom(29.0, 90.0, confidence="high"))
    assert lim.min_free_ram_gb == 6.0


def test_slots_math_uses_the_configured_per_agent_prices(tmp_path):
    """ram 21 free / 5 GB-agent = 4 slots; cpu 45 free / 9%-agent = 5 ->
    min(4, 5, base 12) = 4 agents."""
    st = _settings(tmp_path, max_concurrent_agents=12, agent_ram_gb=5.0,
                   agent_cpu_pct=9, profile={"admission": True})
    lim = _apply(st, _headroom(21.0, 45.0))
    assert lim.max_concurrent_agents == 4


def test_the_agent_count_never_drops_below_one_unless_the_mode_forced_zero(tmp_path):
    st = _settings(tmp_path, profile={"admission": True})
    lim = _apply(st, _headroom(0.5, 4.0, confidence="high"))
    assert lim.max_concurrent_agents == 1
    st0 = _settings(tmp_path, max_concurrent_agents=0,
                    profile={"admission": True})
    lim0 = _apply(st0, _headroom(0.5, 4.0, confidence="high"))
    assert lim0.max_concurrent_agents == 0   # "no local dispatch" stays


def test_other_fields_pass_through_unchanged(tmp_path):
    st = _settings(tmp_path, mode="gaming", solo_hours="09:00-17:00",
                   budget_reserve_minutes=30, skip_on_battery=True,
                   profile={"admission": True})
    lim = _apply(st, _headroom(21.0, 45.0))
    assert lim is not st.limits              # a copy, like mode_limits' own
    assert lim.solo_hours == "09:00-17:00" and lim.budget_reserve_minutes == 30
    assert lim.skip_on_battery is True and lim.agent_ram_gb == 3.0


# --- the never-loosens grid ----------------------------------------------------
#
# modes x base limits x headroom x flag; every cell must land inside the
# hard bounds and never looser than the BASE limits, and flag-off /
# low-confidence / absent cells must equal the pre-change mode_limits output.


_BASES = (
    {},
    {"min_free_ram_gb": 1.5, "max_cpu_pct": 80, "max_concurrent_agents": 4},
    {"min_free_ram_gb": 8.0, "max_cpu_pct": 0, "max_concurrent_agents": 1},
    {"min_free_ram_gb": 3.0, "max_cpu_pct": 60, "max_concurrent_agents": 12,
     "agent_ram_gb": 1.5, "agent_cpu_pct": 10},
)

_HEADROOMS = (
    ("light", _headroom(27.0, 85.0, "high")),
    ("heavy", _headroom(21.0, 45.0)),
    ("extreme", _headroom(0.5, 4.0, "high")),
    ("low-confidence", _headroom(20.0, 80.0, "low")),
    ("absent", None),
)

_MODES = ("full", "normal", "low", "gaming", "max", "overseer")


def test_the_grid_never_loosens(tmp_path, monkeypatch):
    """modes x base limits x headroom x flag. For flag off, low-confidence
    and absent headroom the output must equal mode_limits' plain result in
    every cell; for flag-on tightening cells every field is at least as
    tight as the base config and inside the hard bounds."""
    cells = 0
    for mode in _MODES:
        for base_kw in _BASES:
            for hname, headroom in _HEADROOMS:
                # flag off: the reference output for this cell's mode+base
                off_path = tmp_path / f"off-{cells}"
                off_path.mkdir()
                st_off = _settings(off_path, mode=mode, **base_kw)
                want = power.mode_limits(st_off, NOW)
                for flag_on in (False, True):
                    cells += 1
                    path = tmp_path / f"c{cells}"
                    path.mkdir()
                    st = _settings(path, mode=mode, **base_kw)
                    if flag_on:
                        st.profile = {"admission": True}
                        monkeypatch.undo()
                        monkeypatch.setattr(
                            ha, "default_seams",
                            lambda h=headroom: _seams(h))
                    got = power.mode_limits(st, NOW)
                    if not flag_on or mode == "max" \
                            or hname in ("low-confidence", "absent"):
                        # flag off / low confidence / absent: byte-for-byte
                        # the pre-change answer; `max` returns before the hook.
                        assert vars(got) == vars(want), \
                            f"{mode} {base_kw} {hname} flag={flag_on}"
                        continue
                    base = st.limits
                    assert got.min_free_ram_gb >= max(
                        power.HARD_MIN_FREE_RAM_GB,
                        float(base.min_free_ram_gb))
                    assert got.max_cpu_pct <= power.HARD_MAX_CPU_PCT
                    if float(base.max_cpu_pct) > 0:
                        assert got.max_cpu_pct <= float(base.max_cpu_pct)
                    if int(base.max_concurrent_agents) > 0:
                        assert 1 <= got.max_concurrent_agents \
                            <= int(base.max_concurrent_agents)
                    else:
                        assert got.max_concurrent_agents == 0
    assert cells == len(_MODES) * len(_BASES) * len(_HEADROOMS) * 2


def test_apply_end_to_end_on_an_empty_state_dir(tmp_path):
    """The real seams on a real (empty) state_dir: flag on, no profile file,
    nothing running - the input comes back, no exception."""
    st = _settings(tmp_path, profile={"admission": True})
    assert ha.apply(st, NOW, st.limits) is st.limits
    # ...and mode_limits over the same install returns the plain limits.
    assert power.mode_limits(st, NOW) is st.limits
