"""The dispatch admission gate (admission.hold).

2026-09-23: eight delegated approvals launched eight devin runs in ~2 minutes
because approve() reached _dispatch() without the tick's capacity checks. The
gate now lives at the _dispatch choke point; these cover its verdicts with
seamed dependencies — no real settings, probes, or budgets.
"""

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from directive_queue_mcp import admission

NOW = datetime(2026, 9, 24, 12, 0)


def _settings(limit=1, budget=True, **limits):
    return SimpleNamespace(limits=SimpleNamespace(max_concurrent_agents=limit, **limits),
                           budget={"devin": {}} if budget else None)


def _busy(repo="DemoRepo", name="Busy_Directive.md"):
    return SimpleNamespace(status="In progress", repo=repo,
                           path=Path("x") / name)


def _seams(*, settings=None, directives=None, runs=None, alive=True,
           res=(True, ""), budget=None, now=NOW, free_ram=64.0,
           cpu_pct=0.0, lane_minutes=(None, None)):
    return SimpleNamespace(
        settings=lambda: settings,
        directives=lambda: list(directives or ()),
        last_runs=lambda: dict(runs or {}),
        pid_alive=lambda pid, proc_started=None: alive,
        resources_ok=lambda s: res,
        budget_hold=lambda agent, s: budget,
        now=lambda: now,
        free_ram=lambda: free_ram,
        cpu_pct=lambda: cpu_pct,
        budget_minutes_left=lambda agent, s: lane_minutes,
    )


def test_no_install_context_gates_nothing():
    assert admission.hold("devin", seams=_seams(settings=None)) is None


def test_at_capacity_holds_with_the_limit_in_the_reason():
    seams = _seams(
        settings=_settings(limit=1),
        directives=[_busy()],
        runs={("demorepo", "busy_directive.md"): {"pid": 4242}},
    )
    why = admission.hold("devin", seams=seams)
    assert "max_concurrent_agents=1" in why


def test_a_dead_pid_frees_the_slot():
    seams = _seams(
        settings=_settings(limit=1),
        directives=[_busy()],
        runs={("demorepo", "busy_directive.md"): {"pid": 4242}},
        alive=False,
    )
    assert admission.hold("devin", seams=seams) is None


def test_an_unverifiable_running_count_holds_closed():
    def boom():
        raise RuntimeError("scanner died")
    seams = _seams(settings=_settings())
    seams.directives = boom
    assert admission.hold("devin", seams=seams) == "cannot verify how many agents are running"


def test_the_resource_floor_holds_with_its_reason():
    seams = _seams(settings=_settings(), res=(False, "only 1.9 GB free RAM"))
    assert admission.hold("devin", seams=seams) == "only 1.9 GB free RAM"


def test_a_budget_pause_holds():
    seams = _seams(settings=_settings(), budget="devin budget paused: daily cap")
    assert admission.hold("devin", seams=seams) == "devin budget paused: daily cap"


def test_everything_clear_admits():
    seams = _seams(settings=_settings())
    assert admission.hold("devin", seams=seams) is None


def _stub_spend(monkeypatch, verdict):
    """Replace the spend picture/verdict reads with a fixed verdict row."""
    from agentflow_loop import spend
    lanes = []
    monkeypatch.setattr(spend, "latest", lambda s, now=None: "picture")
    monkeypatch.setattr(spend, "verdict",
                        lambda picture, lane: lanes.append(lane) or verdict)
    return lanes


def test_budget_hold_maps_a_devin_agent_to_the_devin_lane(monkeypatch):
    lanes = _stub_spend(monkeypatch, {"ok": False, "reason": "daily cap reached"})
    why = admission._budget_hold("devin-tower", _settings())
    assert why == "devin budget paused: daily cap reached"
    assert lanes == ["devin"]


def test_budget_hold_passes_when_the_lane_is_open(monkeypatch):
    _stub_spend(monkeypatch, {"ok": True, "reason": ""})
    assert admission._budget_hold("claude", _settings()) is None


def test_budget_hold_fails_open_when_the_source_is_unreadable(monkeypatch):
    """Same posture as the tick's budget gate: a broken budget picture must
    never stop dispatches."""
    from agentflow_loop import spend
    def boom(s, now=None):
        raise RuntimeError("budget.json corrupt")
    monkeypatch.setattr(spend, "latest", boom)
    assert admission._budget_hold("devin", _settings()) is None


def test_budget_hold_ignores_agents_without_a_lane(monkeypatch):
    """tobor is not a billed lane — it must never be budget-held."""
    lanes = _stub_spend(monkeypatch, {"ok": False, "reason": "x"})
    assert admission._budget_hold("tobor", _settings()) is None
    assert lanes == []


# --- the free SWE-2 lane (Free_Model_Quota_Gate) ------------------------------

def test_budget_hold_free_model_reads_free_ok(monkeypatch):
    _stub_spend(monkeypatch, {"ok": False, "reason": "weekly quota 100% used",
                              "free_ok": True, "free_reason": "within ceilings"})
    assert admission._budget_hold("devin-tower", _settings(),
                                  model="swe-2-high") is None


def test_budget_hold_paid_and_empty_models_still_hold(monkeypatch):
    # NEGATIVE CONTROLS: account default and a paid slug are held at the quota
    # pause exactly as before, even while the free view is open.
    _stub_spend(monkeypatch, {"ok": False, "reason": "weekly quota 100% used",
                              "free_ok": True, "free_reason": "within ceilings"})
    assert admission._budget_hold("devin-tower", _settings(), model="adaptive") \
        == "devin budget paused: weekly quota 100% used"
    assert admission._budget_hold("devin-tower", _settings(), model="") \
        == "devin budget paused: weekly quota 100% used"
    assert admission._budget_hold("devin-tower", _settings()) \
        == "devin budget paused: weekly quota 100% used"


def test_budget_hold_a_claude_agent_ignores_the_model(monkeypatch):
    _stub_spend(monkeypatch, {"ok": False, "reason": "weekly quota 100% used",
                              "free_ok": True, "free_reason": "within ceilings"})
    assert admission._budget_hold("claude", _settings(), model="swe-2-high") \
        == "claude budget paused: weekly quota 100% used"


def test_budget_hold_free_lane_closed_names_free_reason(monkeypatch):
    _stub_spend(monkeypatch, {"ok": False, "reason": "weekly quota 100% used",
                              "free_ok": False,
                              "free_reason": "max_runs_per_day reached (50/50)"})
    assert admission._budget_hold("devin-tower", _settings(), model="swe-2-high") \
        == "devin budget paused: max_runs_per_day reached (50/50)"


def test_budget_hold_a_row_without_free_ok_holds_every_model(monkeypatch):
    _stub_spend(monkeypatch, {"ok": False, "reason": "weekly quota 100% used"})
    assert admission._budget_hold("devin-tower", _settings(), model="swe-2-high") \
        == "devin budget paused: weekly quota 100% used"


def test_hold_passes_a_resolved_model_to_the_budget_seam():
    calls = []
    seams = _seams(settings=_settings())
    def bh(agent, s, model=""):
        calls.append((agent, model))
        return None
    seams.budget_hold = bh
    assert admission.hold("devin", seams=seams, model="swe-2-high") is None
    assert calls == [("devin", "swe-2-high")]


def test_hold_without_a_model_keeps_the_two_argument_seam():
    calls = []
    seams = _seams(settings=_settings())
    def bh(agent, s):
        calls.append(agent)
        return None
    seams.budget_hold = bh
    assert admission.hold("devin", seams=seams) is None
    assert calls == ["devin"]


# --- effective_limit: the ceiling is policy, the slots are a measurement --------

def test_headroom_above_the_ceiling_still_caps_at_it():
    """Headroom for 5, ceiling 2 -> the effective limit is 2."""
    s = _settings(limit=2, agent_ram_gb=3)
    limit, why = admission.effective_limit(s, NOW, _seams(free_ram=30))
    assert (limit, why) == (2, "max_concurrent_agents=2")


def test_ram_headroom_grants_the_slots_that_fit():
    """8 GB free at 3 GB/agent -> 2 slots."""
    s = _settings(limit=4, agent_ram_gb=3)
    limit, why = admission.effective_limit(s, NOW, _seams(free_ram=8))
    assert limit == 2 and "RAM headroom 2 slot(s)" in why


def test_no_ram_headroom_reports_the_running_agent_not_kills_it():
    """2 GB free -> 0 new slots; a running agent is reported, not killed."""
    s = _settings(limit=4, agent_ram_gb=3)
    assert admission.effective_limit(s, NOW, _seams(free_ram=2))[0] == 0
    seams = _seams(settings=s, free_ram=2, directives=[_busy()],
                   runs={("demorepo", "busy_directive.md"): {"pid": 4242}})
    assert admission.hold("devin", seams=seams).startswith(
        "1 agent(s) already running (RAM headroom 0 slot(s)")


def test_cpu_headroom_denies_the_next_slot_near_the_ceiling():
    """Sustained 70% under an 80% ceiling with a 25%/agent reserve -> no new slot."""
    s = _settings(limit=4, agent_ram_gb=1, max_cpu_pct=80, agent_cpu_pct=25)
    limit, why = admission.effective_limit(s, NOW, _seams(cpu_pct=70))
    assert limit == 0 and "CPU headroom 0 slot(s)" in why


def test_cpu_headroom_grants_slots_when_the_box_is_idle():
    """10% sustained: two 25% agents land at 60%; a third would hit 85%."""
    s = _settings(limit=4, agent_ram_gb=1, max_cpu_pct=80, agent_cpu_pct=25)
    assert admission.effective_limit(s, NOW, _seams(cpu_pct=10))[0] == 2


def test_a_slot_that_would_land_on_the_ceiling_does_not_exist():
    """55% + 25% = exactly 80%: under the ceiling, not on it -> 0 slots."""
    s = _settings(limit=4, agent_ram_gb=1, max_cpu_pct=80, agent_cpu_pct=25)
    assert admission.effective_limit(s, NOW, _seams(cpu_pct=55))[0] == 0


def test_solo_hours_pins_the_gate_to_one():
    """Inside the window the limit is 1 with 30 GB free and an idle CPU."""
    s = _settings(limit=3, agent_ram_gb=1, max_cpu_pct=95, agent_cpu_pct=5,
                  solo_hours="09:00-17:00")
    seams = _seams(free_ram=30, cpu_pct=0)
    assert admission.effective_limit(s, datetime(2026, 9, 24, 10, 0), seams)[0] == 1
    # Outside the window the computed limit applies.
    assert admission.effective_limit(s, datetime(2026, 9, 24, 20, 0), seams)[0] == 3


def test_solo_hours_wraps_midnight():
    s = _settings(limit=3, agent_ram_gb=1, solo_hours="22:00-07:00")
    assert admission.effective_limit(s, datetime(2026, 9, 24, 23, 30), _seams())[0] == 1
    assert admission.effective_limit(s, NOW, _seams())[0] == 3


def test_the_budget_reserve_pins_the_limit_to_the_running_count():
    """30 min left against a 60 min reserve -> no NEW admissions; the reason
    names the lane and the numbers."""
    s = _settings(limit=3, agent_ram_gb=1, budget_reserve_minutes=60)
    seams = _seams(settings=s, lane_minutes=("devin", 30))
    assert admission.hold("devin", seams=seams) == \
        "no free slots (devin budget reserve: 30 min left < 60 min reserve)"
    seams = _seams(settings=s, lane_minutes=("devin", 30), directives=[_busy()],
                   runs={("demorepo", "busy_directive.md"): {"pid": 4242}})
    assert admission.hold("devin", seams=seams) == \
        "1 agent(s) already running (devin budget reserve: 30 min left < 60 min reserve)"


def test_the_budget_reserve_does_not_bind_above_the_line():
    s = _settings(limit=2, agent_ram_gb=1)
    seams = _seams(settings=s, lane_minutes=("devin", 90))
    assert admission.hold("devin", seams=seams) is None


def test_the_budget_reserve_fails_open_when_unreadable():
    """Same posture as _budget_hold: a broken budget picture never stops the loop."""
    s = _settings(limit=2, agent_ram_gb=1)
    seams = _seams(settings=s)

    def boom(agent, settings):
        raise RuntimeError("budget.json corrupt")

    seams.budget_minutes_left = boom
    assert admission.hold("devin", seams=seams) is None


def test_unmeasurable_probes_fail_closed_to_one_slot_never_open():
    s = _settings(limit=4, agent_ram_gb=3, max_cpu_pct=80)

    def boom():
        raise RuntimeError("no probe")

    seams = _seams()
    seams.free_ram = boom
    assert admission.effective_limit(s, NOW, seams) == \
        (1, "free RAM unmeasurable (no probe); failing closed to 1 slot")
    seams = _seams()
    seams.cpu_pct = boom
    assert admission.effective_limit(s, NOW, seams)[0] == 1


def test_budget_minutes_left_reads_the_lanes_tightest_ceiling(monkeypatch):
    from agentflow_loop import spend
    row = {"agent": "devin", "minutes_today": 450.0, "minutes_week": 100.0,
           "ceilings": {"max_minutes_per_day": 480, "max_minutes_per_week": 2000}}
    monkeypatch.setattr(spend, "latest", lambda s, now=None: {"agents": [row]})
    assert admission._budget_minutes_left("devin-tower", _settings()) == ("devin", 30.0)


def test_budget_minutes_left_is_none_without_minute_ceilings(monkeypatch):
    """claude's lane is measured in units, not minutes - the reserve cannot bind it."""
    from agentflow_loop import spend
    monkeypatch.setattr(spend, "latest",
                        lambda s, now=None: {"agents": [{"agent": "claude"}]})
    assert admission._budget_minutes_left("claude", _settings()) == ("claude", None)


def test_budget_minutes_left_fails_open_when_unreadable(monkeypatch):
    from agentflow_loop import spend

    def boom(s, now=None):
        raise RuntimeError("budget.json corrupt")

    monkeypatch.setattr(spend, "current", boom)
    assert admission._budget_minutes_left("devin", _settings()) == (None, None)


def test_budget_minutes_left_ignores_agents_without_a_lane():
    assert admission._budget_minutes_left("tobor", _settings()) == (None, None)


# --- gaming mode: the same slot arithmetic fed tightened [limits] inputs ----------

def _gaming(tmp_path, **limits):
    """_settings() plus a real power.json holding an auto-detected gaming mode."""
    from agentflow_loop import power
    s = _settings(limit=3, agent_ram_gb=3, **limits)
    s.state_dir = tmp_path
    s.power = {}
    power.set_mode(s, "gaming", set_by="auto-detect", now=NOW)
    return s


def test_gaming_mode_tightens_the_ceiling_and_turns_on_the_cpu_gate(tmp_path):
    """The spec's worked example: 3 configured / 16 GB free / CPU gate unset.
    Normal -> 3. Gaming (defaults 2 / 4.0 / 60 / 25) -> min(2, 5, cpu_slots)."""
    s = _settings(limit=3, agent_ram_gb=3)
    s.state_dir = tmp_path
    assert admission.effective_limit(s, NOW, _seams(free_ram=16))[0] == 3
    s = _gaming(tmp_path)
    # cpu_slots = (60 - pct) // 25, minus one when it would land exactly on the
    # ceiling: at 35% the slot would sit at 60%, so it closes instead.
    assert admission.effective_limit(s, NOW, _seams(free_ram=16, cpu_pct=30))[0] == 1
    assert admission.effective_limit(s, NOW, _seams(free_ram=16, cpu_pct=34))[0] == 1
    assert admission.effective_limit(s, NOW, _seams(free_ram=16, cpu_pct=35))[0] == 0
    assert admission.effective_limit(s, NOW, _seams(free_ram=16, cpu_pct=40))[0] == 0


def _overseer(tmp_path, **limits):
    """_settings() plus a real power.json holding a manually-set overseer mode."""
    from agentflow_loop import power
    s = _settings(limit=3, agent_ram_gb=3, **limits)
    s.state_dir = tmp_path
    s.power = {}
    power.set_mode(s, "overseer", set_by="cli", now=NOW)
    return s


def test_overseer_mode_tightens_the_ceiling_and_turns_on_the_cpu_gate(tmp_path):
    """Same worked example as gaming - overseer reuses the four tightened fields
    through the unchanged power.mode_limits() call."""
    s = _overseer(tmp_path)
    assert admission.effective_limit(s, NOW, _seams(free_ram=16, cpu_pct=30))[0] == 1
    assert admission.effective_limit(s, NOW, _seams(free_ram=16, cpu_pct=34))[0] == 1
    assert admission.effective_limit(s, NOW, _seams(free_ram=16, cpu_pct=35))[0] == 0
    assert admission.effective_limit(s, NOW, _seams(free_ram=16, cpu_pct=40))[0] == 0


def test_a_mode_limits_failure_falls_back_to_the_configured_limits(tmp_path, monkeypatch):
    """Same fail-soft posture as the other lazy imports here: an unreadable
    overlay is the configured limits, unchanged."""
    from agentflow_loop import power as loop_power

    def boom(settings, now=None):
        raise RuntimeError("power.json exploded")

    monkeypatch.setattr(loop_power, "mode_limits", boom)
    s = _settings(limit=3, agent_ram_gb=3)
    limit, why = admission.effective_limit(s, NOW, _seams(free_ram=16))
    assert (limit, why) == (3, "max_concurrent_agents=3")


def test_a_missing_loop_package_still_uses_the_configured_limits(monkeypatch):
    import sys
    monkeypatch.setitem(sys.modules, "agentflow_loop.power", None)
    s = _settings(limit=3, agent_ram_gb=3)
    assert admission.effective_limit(s, NOW, _seams(free_ram=16))[0] == 3


# --- max mode: the ceiling is the hard bound, the slots are the measurement -----
#
# Under `max` the configured max_concurrent_agents stops being the ceiling:
# power.mode_limits returns HARD_MAX_AGENTS (or a [power] pin), so the RAM/CPU
# slot probes alone decide the working count on every call.


def _max(tmp_path, power_cfg=None, **limits):
    """_settings() plus a real power.json holding a `max` boost record."""
    from agentflow_loop import power
    limit = limits.pop("max_concurrent_agents", 4)   # _settings maps limit -> the ceiling
    kw = {"agent_ram_gb": 2, "agent_cpu_pct": 9}     # 2 GB / 9% slots, overridable per test
    kw.update(limits)
    s = _settings(limit=limit, **kw)
    s.state_dir = tmp_path
    s.power = dict(power_cfg or {})
    power.set_mode(s, "max", for_=timedelta(hours=2), set_by="cli", now=NOW)
    return s


def test_under_max_the_limit_follows_headroom_not_the_config(tmp_path):
    """Config says 4; with RAM for 7 slots (14 GB // 2) and CPU for 9
    (90 // 9, one slot kept off the ceiling) the limit is 7 - the RAM figure,
    even though the config caps at 4 - and it re-adjusts the next tick when
    the headroom moves."""
    s = _max(tmp_path)
    limit, why = admission.effective_limit(s, NOW, _seams(free_ram=14, cpu_pct=0))
    assert limit == 7 and "RAM headroom 7 slot(s)" in why
    # Free RAM drops to 3 slots on the next tick: the limit follows it down.
    limit, why = admission.effective_limit(s, NOW, _seams(free_ram=6, cpu_pct=0))
    assert limit == 3 and "RAM headroom 3 slot(s)" in why


def test_under_max_a_power_pin_caps_the_headroom_figure(tmp_path):
    s = _max(tmp_path, power_cfg={"max_concurrent_agents": 5})
    assert admission.effective_limit(s, NOW, _seams(free_ram=30, cpu_pct=0))[0] == 5


def test_under_max_a_pin_past_the_hard_bound_clamps_to_32(tmp_path):
    s = _max(tmp_path, power_cfg={"max_concurrent_agents": 100}, agent_cpu_pct=2)
    # 200 GB -> 100 RAM slots, idle CPU -> 44 slots; the bound is still 32.
    limit, why = admission.effective_limit(s, NOW, _seams(free_ram=200, cpu_pct=0))
    assert limit == 32 and "max_concurrent_agents=32" in why


def test_under_max_a_configured_zero_stays_zero(tmp_path):
    s = _max(tmp_path, max_concurrent_agents=0)
    limit, _ = admission.effective_limit(s, NOW, _seams(free_ram=200, cpu_pct=0))
    assert limit == 0                                    # max never opens "no local dispatch"


def test_under_max_the_cpu_probe_still_gates_at_its_90_ceiling(tmp_path):
    """Max changes the ceiling, never the slot arithmetic: sustained 95% under
    the boost's 90% CPU ceiling admits no new slot even with RAM free."""
    s = _max(tmp_path)
    limit, why = admission.effective_limit(s, NOW, _seams(free_ram=60, cpu_pct=95))
    assert limit == 0 and "CPU headroom 0 slot(s)" in why


# --- the focus gate: a hard/hyper focus holds a dispatch outside the family ----
#
# The which-gate runs before every probe (hyper-focus spec §1-2.1): Board.focus
# plus the focus.json level record decide whether `repo` is family; a peer's
# published focus is followed only when this install has none of its own.


def _focus_settings(tmp_path, focus=None, level=None, follow=None, peers=(), **limits):
    """_settings() plus a real projects.yaml board and, when `level` is given, a
    live focus.json record. follow=None leaves [collective] follow_focus at its
    default (true)."""
    board = tmp_path / "projects.yaml"
    board.write_text(
        (f"focus: {focus}\n" if focus else "")
        + "projects:\n"
          "  - {name: Family, tier: active, repo: me/FamilyRepo, repos: [FamilyTools]}\n"
          "  - {name: Other, tier: active, repo: me/OtherRepo}\n",
        encoding="utf-8")
    limits = {"limit": 0, "budget": False, **limits}
    s = _settings(**limits)
    s.state_dir = tmp_path
    s.board_file = board
    s.board_focus_local = ()
    s.collective = {"peers": list(peers)}
    if follow is not None:
        s.collective["follow_focus"] = follow
    if level is not None:
        from agentflow_loop import focus_state
        focus_state.set_level(s, level, set_by="test", now=NOW)
    return s


def test_a_repo_outside_a_hard_focus_is_held(tmp_path):
    s = _focus_settings(tmp_path, focus="Family", level="hard")
    assert admission.hold("devin", repo="OtherRepo", seams=_seams(settings=s)) == \
        "outside focus (Family, level hard)"


def test_a_repo_outside_a_hyper_focus_is_held(tmp_path):
    s = _focus_settings(tmp_path, focus="Family", level="hyper")
    assert admission.hold("devin", repo="OtherRepo", seams=_seams(settings=s)) == \
        "outside focus (Family, level hyper)"


def test_family_repos_are_admitted_case_insensitively(tmp_path):
    s = _focus_settings(tmp_path, focus="Family", level="hyper")
    for repo in ("FamilyRepo", "familytools"):
        # each admit takes the one-at-a-time Devin heavy lease; a new launch
        # starts after the previous one's settle window, so clear it between
        # probes
        (tmp_path / "heavy-lease-devin.json").unlink(missing_ok=True)
        assert admission.hold("devin", repo=repo, seams=_seams(settings=s)) is None


def test_focus_local_names_count_as_family(tmp_path):
    s = _focus_settings(tmp_path, focus="Family", level="hard")
    s.board_focus_local = ("Other",)
    assert admission.hold("devin", repo="OtherRepo", seams=_seams(settings=s)) is None


def test_soft_and_off_never_hold(tmp_path):
    soft = _focus_settings(tmp_path, focus="Family")        # focused, no level record
    assert admission.hold("devin", repo="OtherRepo", seams=_seams(settings=soft)) is None
    (tmp_path / "heavy-lease-devin.json").unlink(missing_ok=True)   # the first probe's lease
    off = _focus_settings(tmp_path, focus=None, level="hard")   # a stale record, no focus
    assert admission.hold("devin", repo="OtherRepo", seams=_seams(settings=off)) is None


def test_no_repo_means_no_focus_check(tmp_path):
    """repo=None keeps the old call shape: the capacity gates still run."""
    s = _focus_settings(tmp_path, focus="Family", level="hyper")
    assert admission.hold("devin", seams=_seams(settings=s)) is None


def test_an_expired_level_admits_again(tmp_path):
    s = _focus_settings(tmp_path, focus="Family")
    from agentflow_loop import focus_state
    focus_state.set_level(s, "hard", for_=timedelta(minutes=30), set_by="t", now=NOW)
    seams = _seams(settings=s)
    assert admission.hold("devin", repo="OtherRepo", seams=seams) == \
        "outside focus (Family, level hard)"
    seams.now = lambda: NOW + timedelta(minutes=31)
    assert admission.hold("devin", repo="OtherRepo", seams=seams) is None


def test_a_focus_hold_never_reaches_the_capacity_probes(tmp_path):
    """Held is cheap: a dispatch held outside the focus must not spend a
    running-count, RAM, CPU or budget probe."""
    s = _focus_settings(tmp_path, focus="Family", level="hard", limit=1)
    calls = []
    seams = _seams(settings=s)
    seams.directives = lambda: calls.append("directives") or []
    seams.free_ram = lambda: calls.append("ram") or 64.0
    seams.cpu_pct = lambda: calls.append("cpu") or 0.0
    seams.resources_ok = lambda st: calls.append("resources") or (True, "")
    seams.budget_hold = lambda a, st: calls.append("budget") or None
    assert admission.hold("devin", repo="OtherRepo", seams=seams) == \
        "outside focus (Family, level hard)"
    assert calls == []


def test_an_unreadable_board_gates_on_nothing(tmp_path):
    s = _focus_settings(tmp_path, focus="Family", level="hyper")
    s.board_file = tmp_path / "gone.yaml"
    assert admission.hold("devin", repo="OtherRepo", seams=_seams(settings=s)) is None


# --- following a peer's published focus (Tower follows the laptop) -------------


def _peer_entry(focus, minutes_old=3):
    return {"install": "laptop-b", "error": "", "fetched_at": NOW.isoformat(),
            "doc": {"install": "laptop-b",
                    "updated_at": (NOW - timedelta(minutes=minutes_old)).isoformat(),
                    "focus": focus}}


def _peer_hyper(**kw):
    return {"project": "Family", "level": "hyper", "until": None,
            "set_by": "robert-claude", **kw}


def test_a_fresh_peer_focus_is_adopted_by_default(tmp_path):
    """No local focus + follow_focus unset (default true) + a fresh peer
    document -> the peer's hard/hyper hold applies here."""
    s = _focus_settings(tmp_path, focus=None, peers=[{"install": "laptop-b"}])
    seams = _seams(settings=s)
    seams.peer_docs = lambda st, now: [_peer_entry(_peer_hyper())]
    assert admission.hold("devin", repo="OtherRepo", seams=seams) == \
        "outside focus (Family, level hyper)"
    assert admission.hold("devin", repo="FamilyRepo", seams=seams) is None


def test_a_local_focus_always_wins_over_a_peers(tmp_path):
    """Local soft beats followed hyper - the peer document is never even read."""
    s = _focus_settings(tmp_path, focus="Other", peers=[{"install": "laptop-b"}])
    seams = _seams(settings=s)
    seams.peer_docs = lambda st, now: (_ for _ in ()).throw(AssertionError("read"))
    assert admission.hold("devin", repo="FamilyRepo", seams=seams) is None


def test_follow_focus_false_never_reads_peer_documents(tmp_path):
    s = _focus_settings(tmp_path, focus=None, follow=False,
                        peers=[{"install": "laptop-b"}])
    seams = _seams(settings=s)
    seams.peer_docs = lambda st, now: (_ for _ in ()).throw(AssertionError("read"))
    assert admission.hold("devin", repo="OtherRepo", seams=seams) is None


def test_a_stale_peer_document_is_never_adopted(tmp_path):
    s = _focus_settings(tmp_path, focus=None, peers=[{"install": "laptop-b"}])
    seams = _seams(settings=s)
    seams.peer_docs = lambda st, now: [_peer_entry(_peer_hyper(), minutes_old=45)]
    assert admission.hold("devin", repo="OtherRepo", seams=seams) is None


def test_a_peers_expired_until_reads_as_soft(tmp_path):
    s = _focus_settings(tmp_path, focus=None, peers=[{"install": "laptop-b"}])
    seams = _seams(settings=s)
    seams.peer_docs = lambda st, now: [
        _peer_entry(_peer_hyper(until=(NOW - timedelta(minutes=1)).isoformat()))]
    assert admission.hold("devin", repo="OtherRepo", seams=seams) is None


# --- claude lanes (Claude_Model_Lanes §3.3) -------------------------------------
#
# Queue-dispatched claude runs count toward effective_limit() like any run, and
# sonnet/haiku dispatches share the allowance the in-session gate computes:
# live leases PLUS live dispatched claude runs feed allowance.compute.


def _claude_seams(*, lanes=None, **kw):
    """_seams() plus the dispatched-run lane counter admission folds in."""
    s = _seams(**kw)
    s.claude_lane_counts = lambda: dict(lanes or {})
    return s


def _stub_allowance(monkeypatch, sonnet=2, haiku=2, reason="5h 10%, 7d 5%, 40.0 GB free"):
    """Fixed allowance.compute answer; returns the dict compute was called with."""
    from agentflow_budget import allowance as allowance_mod
    seen = {}
    def compute(picture, running, free_gb, settings):
        seen["running"] = dict(running)
        seen["free_gb"] = free_gb
        return allowance_mod.Allowance(sonnet, haiku, 2, reason)
    monkeypatch.setattr(allowance_mod, "compute", compute)
    from agentflow_loop import spend
    monkeypatch.setattr(spend, "latest", lambda s, now=None: {"agents": []})
    return seen


def test_a_claude_run_counts_toward_the_running_limit():
    """§5 case 4: an In-progress claude dispatch occupies a concurrency slot
    exactly like a devin run - the count is on live run records, not lanes."""
    seams = _claude_seams(
        settings=_settings(limit=1),
        directives=[_busy()],
        runs={("demorepo", "busy_directive.md"): {"pid": 4242, "agent": "claude",
                                                  "lane": "sonnet"}})
    why = admission.hold("claude", seams, claude_lane="sonnet")
    assert "max_concurrent_agents=1" in why


def test_a_full_sonnet_allowance_holds_the_dispatch(monkeypatch):
    """§5 case 5: leases + dispatched runs at the sonnet cap hold the next
    sonnet step with the same reason shape the in-session gate emits."""
    _stub_allowance(monkeypatch, sonnet=0)
    seams = _claude_seams(settings=_settings(limit=8), lanes={"sonnet": 2})
    assert admission.hold("claude-laptop", seams, claude_lane="sonnet") == \
        "sonnet full (5h 10%, 7d 5%, 40.0 GB free)"


def test_queue_runs_and_leases_share_the_one_counter(monkeypatch):
    """The counter allowance.compute sees is leases + dispatched claude runs:
    one live sonnet lease and one live sonnet dispatch arrive as 2."""
    seen = _stub_allowance(monkeypatch)
    from agentflow_budget import leases as leases_mod
    monkeypatch.setattr(leases_mod, "read", lambda path, now: {"leases": {}})
    monkeypatch.setattr(leases_mod, "counts", lambda leases: {"sonnet": 1})
    settings = _settings(limit=8)
    settings.agent_leases_file = "leases.json"
    seams = _claude_seams(settings=settings, lanes={"sonnet": 1, "haiku": 2})
    assert admission.hold("claude", seams, claude_lane="sonnet") is None
    assert seen["running"] == {"sonnet": 2, "haiku": 2}
    assert seen["free_gb"] == 64.0


def test_a_full_haiku_allowance_holds_the_haiku_lane(monkeypatch):
    _stub_allowance(monkeypatch, sonnet=2, haiku=0)
    seams = _claude_seams(settings=_settings(limit=8), lanes={"haiku": 5})
    assert admission.hold("claude", seams, claude_lane="haiku") == \
        "haiku full (5h 10%, 7d 5%, 40.0 GB free)"
    # ...while a sonnet dispatch on the same picture is admitted.
    assert admission.hold("claude", seams, claude_lane="sonnet") is None


def test_the_allowance_never_gates_opus_or_fable(monkeypatch):
    """opus/fable are explicit-only lanes (§3.1); the sonnet/haiku allowance
    has nothing to say about them - compute is never even asked."""
    seen = _stub_allowance(monkeypatch, sonnet=0, haiku=0)
    seams = _claude_seams(settings=_settings(limit=8), lanes={"sonnet": 9})
    assert admission.hold("claude", seams, claude_lane="opus") is None
    assert admission.hold("claude", seams, claude_lane="fable") is None
    assert seen == {}


def test_the_allowance_hold_fails_open_when_unreadable(monkeypatch):
    """Same posture as the budget gate: a broken picture never stops the loop."""
    from agentflow_loop import spend
    def boom(s, now=None):
        raise RuntimeError("budget.json corrupt")
    monkeypatch.setattr(spend, "latest", boom)
    seams = _claude_seams(settings=_settings(limit=8), lanes={"sonnet": 9})
    assert admission.hold("claude", seams, claude_lane="sonnet") is None


# --- the dispatch path's stale-ok picture read (Dispatch_Per_Row_Cost WP1) --------


def _measured_settings(tmp_path, generated_ago=None, agents=None):
    """_settings() plus a state_dir holding the budget-status.json the pulse
    wrote `generated_ago` ago (default 10 min - inside the 15-min bound)."""
    s = _settings()
    s.state_dir = tmp_path / "state"
    s.state_dir.mkdir()
    s.state_file = s.state_dir / "state.json"
    ago = generated_ago or timedelta(minutes=10)
    row = [{"agent": "devin", "ok": True, "reason": "", "back_at": None}]
    (s.state_dir / "budget-status.json").write_text(json.dumps(
        {"generated_at": (datetime.now().astimezone() - ago).isoformat(),
         "agents": agents if agents is not None else row}), encoding="utf-8")
    return s


def test_a_freshly_pictured_hold_still_holds_without_a_refresh(tmp_path):
    """A picture inside the bound answers the gate exactly like current() did -
    no inline refresh on the dispatch path."""
    s = _measured_settings(tmp_path, agents=[
        {"agent": "devin", "ok": False, "reason": "daily cap reached",
         "back_at": None}])
    assert admission._budget_hold("devin", s) == "devin budget paused: daily cap reached"


def test_no_measurement_on_the_dispatch_path_is_allowed(tmp_path):
    """Missing, unreadable or bound-expired pictures are 'no measurement' -
    the gate allows, never silently trusts the stale row."""
    s = _settings()
    s.state_dir = tmp_path / "state"            # no budget-status.json at all
    s.state_file = s.state_dir / "state.json"
    assert admission._budget_hold("devin", s) is None
    assert admission._budget_minutes_left("devin", s) == (None, None)


def test_a_bound_expired_picture_is_no_measurement(tmp_path):
    """Even an ok=False row older than max_age must not hold - the picture is
    untrusted, and 'no measurement' degrades to allowed."""
    s = _measured_settings(tmp_path, generated_ago=timedelta(minutes=30), agents=[
        {"agent": "devin", "ok": False, "reason": "daily cap reached"}])
    assert admission._budget_hold("devin", s) is None


def test_a_post_picture_limit_hit_holds(tmp_path):
    """The stale-picture safety rule: the pulse's limit record is newer than
    the picture, so the stale ok=True row is overridden into a hold."""
    s = _measured_settings(tmp_path)
    s.state_file.write_text(json.dumps({"observed_capacity": {
        "at": (datetime.now().astimezone() - timedelta(minutes=5)).isoformat(),
        "minutes": 300, "runs": 5, "source": "error"}}), encoding="utf-8")
    assert admission._budget_hold("devin", s) == \
        "devin budget paused: devin limit hit recorded after this picture was generated"


def test_two_consecutive_checks_do_one_scan_and_no_refresh(tmp_path, monkeypatch):
    """WP1+WP2 measured end to end on the real gates: two hold() calls share
    one workspace scan and spend.refresh is never reached."""
    from agentflow_loop import spend
    from directive_queue_mcp import config, scan_memo, scanner
    from directive_queue_mcp import queue_block as qb
    repo = config.WORKSPACE_ROOT / "DemoRepo"
    (repo / "docs" / "directives").mkdir(parents=True)
    (repo / ".git").mkdir()
    (repo / "docs" / "directives" / "Idle.md").write_text(
        "# Idle\n\n" + qb.render(qb.QueueState("Queued", "devin")), encoding="utf-8")
    s = _measured_settings(tmp_path)
    scans = {"n": 0}
    real_scan = scanner.scan_workspace

    def spy(path):
        scans["n"] += 1
        return real_scan(path)

    monkeypatch.setattr(scanner, "scan_workspace", spy)

    def boom(*a, **kw):
        raise AssertionError("the dispatch path must never refresh")

    monkeypatch.setattr(spend, "refresh", boom)
    seams = _seams(settings=s)
    seams.directives = lambda: scan_memo.scan_workspace(config.WORKSPACE_ROOT)
    seams.budget_hold = admission._budget_hold
    seams.budget_minutes_left = admission._budget_minutes_left
    # claude, not devin: a devin admit takes the heavy lease on the first hold,
    # so the second would hold for a reason unrelated to the picture/scan.
    assert admission.hold("claude", seams=seams) is None
    assert admission.hold("claude", seams=seams) is None
    assert scans["n"] == 1


def test_a_devin_dispatch_never_enters_the_claude_allowance(monkeypatch):
    seen = _stub_allowance(monkeypatch, sonnet=0, haiku=0)
    seams = _claude_seams(settings=_settings(limit=8), lanes={"sonnet": 9})
    assert admission.hold("devin", seams) is None
    assert seen == {}


# --- the self-work cap (work-prioritization spec §6) -----------------------------
#
# The dispatching directive's own Policy queue row is the classifier: a
# policy-stamped (machine-authored) dispatch holds when the harness-wide
# self-work share of dispatched wall-minutes exceeds [harness]
# self_work_share_max (default 0.2). Human- and order-authored work carries no
# Policy row and is never held here.


def _stub_self_work(monkeypatch, self_minutes, total_minutes):
    """Fixed self_work.current() answer - the tick-cached harness picture."""
    from agentflow_loop import self_work
    picture = self_work.Picture(self_minutes, total_minutes)
    monkeypatch.setattr(self_work, "current", lambda s, now=None, **kw: picture)
    return picture


def _harnessed(cap=None):
    s = _settings()
    s.harness = {} if cap is None else {"self_work_share_max": cap}
    return s


def test_a_policy_stamped_dispatch_holds_over_the_cap(monkeypatch):
    _stub_self_work(monkeypatch, 25.0, 100.0)
    assert admission._self_work_hold("devin", _harnessed(), _seams(), "backlog") == \
        "self-work cap: 25% of harness dispatch time > 20%"


def test_a_dispatch_with_no_policy_is_never_self_work_held(monkeypatch):
    """No Policy row -> the picture is never even read; the cap cannot hold
    human/order-authored work no matter how over it is."""
    from agentflow_loop import self_work
    seen = []
    monkeypatch.setattr(self_work, "current",
                        lambda s, now=None, **kw: seen.append(1) or self_work.Picture(99.0, 100.0))
    assert admission._self_work_hold("devin", _harnessed(), _seams(), None) is None
    assert seen == []


def test_at_or_under_the_cap_admits(monkeypatch):
    _stub_self_work(monkeypatch, 20.0, 100.0)           # exactly the cap is not over it
    assert admission._self_work_hold("devin", _harnessed(), _seams(), "propel") is None
    _stub_self_work(monkeypatch, 10.0, 100.0)
    assert admission._self_work_hold("devin", _harnessed(), _seams(), "propel") is None


def test_no_measured_share_admits(monkeypatch):
    """An empty ledger's share is None - 'no data' reads as 'allow'."""
    _stub_self_work(monkeypatch, 0.0, 0.0)
    assert admission._self_work_hold("devin", _harnessed(), _seams(), "subtask") is None


def test_a_zero_cap_turns_the_gate_off(monkeypatch):
    _stub_self_work(monkeypatch, 90.0, 100.0)
    assert admission._self_work_hold("devin", _harnessed(cap=0), _seams(), "x") is None


def test_a_configured_cap_replaces_the_default(monkeypatch):
    _stub_self_work(monkeypatch, 30.0, 100.0)
    assert admission._self_work_hold("devin", _harnessed(cap=0.5), _seams(), "x") is None
    assert admission._self_work_hold("devin", _harnessed(cap=0.25), _seams(), "x") == \
        "self-work cap: 30% of harness dispatch time > 25%"


def test_the_self_work_hold_fails_open_when_unreadable(monkeypatch):
    """Same posture as _budget_hold: a broken picture never stops the loop."""
    from agentflow_loop import self_work

    def boom(s, now=None, **kw):
        raise RuntimeError("costs.jsonl corrupt")

    monkeypatch.setattr(self_work, "current", boom)
    assert admission._self_work_hold("devin", _harnessed(), _seams(), "backlog") is None


def test_no_harness_section_still_uses_the_default_cap(monkeypatch):
    """Absent [harness] entirely (no .harness attribute at all): 20% gates."""
    _stub_self_work(monkeypatch, 25.0, 100.0)
    assert admission._self_work_hold("devin", _settings(), _seams(), "backlog") == \
        "self-work cap: 25% of harness dispatch time > 20%"


def test_hold_threads_the_dispatchs_own_policy(monkeypatch):
    """Through hold(): the cap surfaces as the dispatch hold for a policy-stamped
    directive, while a null-policy dispatch on the same over-cap picture admits."""
    _stub_self_work(monkeypatch, 50.0, 100.0)
    seams = _seams(settings=_harnessed())
    assert admission.hold("devin", seams=seams, policy="backlog") == \
        "self-work cap: 50% of harness dispatch time > 20%"
    assert admission.hold("devin", seams=seams) is None


# --- the measured per-kind cost (Agent_Resource_Tracking item 3) ---------------
#
# Once the resource ledger holds >= [limits] typical_cost_min_samples records
# for an agent kind, admission prices a slot at the kind's clamped p90 instead
# of the flat agent_ram_gb / agent_cpu_pct guesses, and the reason says so.
# Below the floor, on an unreadable ledger, or for a caller that names no
# agent: the flat guesses, byte-for-byte as before.


def _measured(ram_gb=4.0, cpu_pct=60.0, n=7):
    return lambda settings, limits, agent: \
        {"ram_gb": ram_gb, "cpu_pct": cpu_pct, "n": n, "measured": True}


def test_a_measured_ram_price_sizes_the_slots_and_says_so():
    """16 GB free: flat 3 GB/agent -> 5 slots; measured 4 GB/agent -> 4, and
    the reason names the p90 and its sample count."""
    s = _settings(limit=8, agent_ram_gb=3)
    seams = _seams(free_ram=16)
    assert admission.effective_limit(s, NOW, seams)[0] == 5
    seams = _seams(free_ram=16)
    seams.typical_cost = _measured(ram_gb=4.0, n=7)
    limit, why = admission.effective_limit(s, NOW, seams, agent="devin")
    assert limit == 4 and "4 GB/agent (measured p90 of 7 runs)" in why


def test_a_measured_cpu_price_sizes_the_slots_and_says_so():
    """10% sustained, ceiling 80: flat 25%/agent -> 2 slots; measured 60% -> 1."""
    s = _settings(limit=8, agent_ram_gb=1, max_cpu_pct=80, agent_cpu_pct=25)
    assert admission.effective_limit(s, NOW, _seams(cpu_pct=10))[0] == 2
    seams = _seams(cpu_pct=10)
    seams.typical_cost = _measured(cpu_pct=60.0, n=5)
    limit, why = admission.effective_limit(s, NOW, seams, agent="devin")
    assert limit == 1 and "%/agent must stay under 80% (measured p90 of 5 runs)" in why


def test_a_measured_cost_below_the_flat_guess_opens_more_slots():
    """Measurement cuts both ways: a kind that runs lean earns extra slots -
    the clamps (priced's [flat x 0.5, flat x 4]) bound how far it can drift."""
    s = _settings(limit=8, agent_ram_gb=3)
    seams = _seams(free_ram=16)
    seams.typical_cost = _measured(ram_gb=1.0, n=6)
    assert admission.effective_limit(s, NOW, seams, agent="devin")[0] == 8


def test_an_unmeasured_or_missing_cost_is_the_flat_guess():
    """measured=False (below the sample floor) and None (unreadable ledger)
    both keep the flat guesses and add no source tag to the reason."""
    s = _settings(limit=8, agent_ram_gb=3)
    for cost in (lambda *a: {"ram_gb": 1.0, "cpu_pct": 1.0, "n": 2, "measured": False},
                 lambda *a: None):
        seams = _seams(free_ram=16)
        seams.typical_cost = cost
        limit, why = admission.effective_limit(s, NOW, seams, agent="devin")
        assert limit == 5 and "measured" not in why


def test_hold_passes_the_dispatching_agent_to_the_pricer():
    seen = []
    seams = _seams(settings=_settings())
    seams.typical_cost = lambda s, lim, agent: seen.append(agent) or None
    assert admission.hold("devin-tower", seams=seams) is None
    assert seen == ["devin-tower"]


def test_a_caller_without_an_agent_never_reads_the_ledger():
    """effective_limit() callers that name no agent stay byte-for-byte flat:
    the ledger is not even consulted."""
    seams = _seams(free_ram=16)
    def spy(settings, limits, agent):
        raise AssertionError("typical_cost must not run without an agent")
    seams.typical_cost = spy
    s = _settings(limit=8, agent_ram_gb=3)
    assert admission.effective_limit(s, NOW, seams)[0] == 5


def test_a_raising_pricer_is_the_flat_guess_not_a_hold():
    seams = _seams(settings=_settings(), free_ram=16)
    def boom(settings, limits, agent):
        raise RuntimeError("ledger corrupt")
    seams.typical_cost = boom
    assert admission.hold("devin", seams=seams) is None


# --- the calibrate hook (Headroom_Admission_Integration_Directive) -------------
#
# _typical_cost() ends in ONE guarded task_cost_calibration.apply() call: with
# [profile] calibrate absent/false/unparsable the priced() figure returns
# untouched, and a raising calibration keeps it.


def test_typical_cost_flag_off_returns_priced_byte_for_byte(monkeypatch):
    """No [profile] calibrate (or a non-true value): the hook's result is
    priced()'s output unchanged."""
    from agentflow_loop import resource_sampler
    fixed = {"ram_gb": 4.0, "cpu_pct": 60.0, "n": 7, "measured": True}
    monkeypatch.setattr(resource_sampler, "priced", lambda *a, **kw: fixed)
    for profile in (None, {}, {"calibrate": False}, {"calibrate": "yes"}):
        s = _settings()
        if profile is not None:
            s.profile = profile
        assert admission._typical_cost(s, s.limits, "devin") is fixed


def test_typical_cost_survives_a_raising_calibration(monkeypatch):
    """calibrate on + apply() exploding: priced()'s figure still comes back,
    no exception escapes."""
    from agentflow_loop import resource_sampler, task_cost_calibration
    fixed = {"ram_gb": 4.0, "cpu_pct": 60.0, "n": 7, "measured": True}
    monkeypatch.setattr(resource_sampler, "priced", lambda *a, **kw: fixed)

    def boom(*a, **kw):
        raise RuntimeError("samples ledger corrupt")

    monkeypatch.setattr(task_cost_calibration, "apply", boom)
    s = _settings()
    s.profile = {"calibrate": True}
    assert admission._typical_cost(s, s.limits, "devin") is fixed


def test_typical_cost_returns_the_calibrated_figure(monkeypatch):
    """calibrate on + an adjusted cost: the hook's answer is what
    effective_limit() prices with."""
    from agentflow_loop import resource_sampler, task_cost_calibration
    monkeypatch.setattr(resource_sampler, "priced",
                        lambda *a, **kw: {"ram_gb": 4.0, "cpu_pct": 60.0,
                                          "n": 7, "measured": True})
    calibrated = {"ram_gb": 9.0, "cpu_pct": 80.0, "n": 6, "measured": True}
    monkeypatch.setattr(task_cost_calibration, "apply",
                        lambda *a, **kw: calibrated)
    s = _settings()
    s.profile = {"calibrate": True}
    assert admission._typical_cost(s, s.limits, "devin") is calibrated


def test_a_raising_pricer_stays_none_through_the_hook(monkeypatch):
    """priced() itself dead -> None, exactly as before; the hook is skipped."""
    from agentflow_loop import resource_sampler

    def boom(*a, **kw):
        raise RuntimeError("ledger corrupt")

    monkeypatch.setattr(resource_sampler, "priced", boom)
    s = _settings()
    s.profile = {"calibrate": True}
    assert admission._typical_cost(s, s.limits, "devin") is None


# --- the heavy-start gate (Pulse_Admission: one heavy start at a time) --------


def test_a_devin_hold_from_the_heavy_gate_returns_the_reason(monkeypatch):
    from agentflow_loop import heavy_gate
    monkeypatch.setattr(
        heavy_gate, "admit",
        lambda *a, **k: heavy_gate.Decision(False, "waiting: 1.4 GB free", "devin"))
    assert admission.hold("devin", seams=_seams(settings=_settings())) == \
        "waiting: 1.4 GB free"


def test_a_heavy_gate_that_raises_fails_open(monkeypatch):
    from agentflow_loop import heavy_gate

    def boom(*a, **k):
        raise RuntimeError("gate exploded")

    monkeypatch.setattr(heavy_gate, "admit", boom)
    assert admission.hold("devin", seams=_seams(settings=_settings())) is None


def test_a_non_devin_agent_never_enters_the_heavy_gate(monkeypatch):
    from agentflow_loop import heavy_gate
    calls = []
    monkeypatch.setattr(heavy_gate, "admit",
                        lambda *a, **k: calls.append(a) or
                        heavy_gate.Decision(True, "", "devin"))
    assert admission.hold("claude", _claude_seams(settings=_settings(limit=8))) is None
    assert admission.hold("tobor", seams=_seams(settings=_settings())) is None
    assert calls == []
