"""admission.effective_limit: RAM/CPU probes count ADDITIONAL agents.

2026-09-30: the Tower held a 4th dispatch with 3 running at 59.9% sustained CPU
(`(90 - 59.9) // 8 = 3` new slots) because the gate compared that new-slot
count to the running TOTAL (`3 >= 3`). The measured load already includes the
running agents, so the limit is `running + new slots`; the ceiling stays a
total.
"""

from tests_queue.test_admission import NOW, _busy, _seams, _settings

from directive_queue_mcp import admission

_NAMES = ("A_Directive.md", "B_Directive.md", "C_Directive.md")


def _three_running(**seam_kw):
    """Settings are the caller's; this builds three live In-progress runs."""
    directives = [_busy(name=n) for n in _NAMES]
    runs = {("demorepo", n.lower()): {"pid": 4000 + i} for i, n in enumerate(_NAMES)}
    return dict(directives=directives, runs=runs, **seam_kw)


def _s(**kw):
    base = dict(limit=12, agent_ram_gb=1, max_cpu_pct=90, agent_cpu_pct=8)
    base.update(kw)
    return _settings(**base)


def test_effective_limit_adds_headroom_to_the_running_count():
    s = _s()
    limit, why = admission.effective_limit(s, NOW, _seams(cpu_pct=59.9), running=3)
    assert limit == 6 and "CPU headroom 3 slot(s)" in why


def test_three_running_at_59_9_admits_a_fourth():
    s = _s()
    seams = _seams(settings=s, cpu_pct=59.9, **_three_running())
    assert admission.hold("devin", seams=seams) is None


def test_three_running_at_85_still_hold():
    s = _s()
    seams = _seams(settings=s, cpu_pct=85, **_three_running())
    why = admission.hold("devin", seams=seams)
    assert why.startswith("3 agent(s) already running (CPU headroom 0 slot(s)")


def test_exact_ceiling_rule_survives():
    s = _s()
    # (90-74)//8 = 2 but 74+16 lands on the ceiling -> 1 slot -> admits.
    ok = _seams(settings=s, cpu_pct=74, **_three_running())
    assert admission.hold("devin", seams=ok) is None
    # 82 + 8 = 90 -> 0 slots -> holds.
    full = _seams(settings=s, cpu_pct=82, **_three_running())
    assert "CPU headroom 0 slot(s)" in admission.hold("devin", seams=full)


def test_ceiling_is_still_a_total():
    s = _s(limit=3)
    seams = _seams(settings=s, **_three_running())
    why = admission.hold("devin", seams=seams)
    assert why == "3 agent(s) already running (max_concurrent_agents=3)"


def test_ram_headroom_counts_additional_agents():
    s = _s(limit=4, agent_ram_gb=3)
    limit, why = admission.effective_limit(s, NOW, _seams(free_ram=7), running=2)
    assert limit == 4                        # 2 running + 2 new, bounded by the ceiling
    tight = admission.effective_limit(s, NOW, _seams(free_ram=2), running=2)
    assert tight[0] == 2 and "RAM headroom 0 slot(s)" in tight[1]
    seams = _seams(settings=s, free_ram=2, directives=[_busy(name=n) for n in _NAMES[:2]],
                   runs={("demorepo", n.lower()): {"pid": 4000 + i}
                         for i, n in enumerate(_NAMES[:2])})
    assert "RAM headroom 0 slot(s)" in admission.hold("devin", seams=seams)


def test_default_running_is_byte_identical():
    s = _s()
    seams = _seams(cpu_pct=59.9)
    assert admission.effective_limit(s, NOW, seams) == \
        admission.effective_limit(s, NOW, seams, running=0)
    assert admission.effective_limit(s, NOW, seams)[0] == 3


def test_solo_window_still_wins():
    s = _s(solo_hours="09:00-17:00")
    seams = _seams(settings=s, directives=[_busy()],
                   runs={("demorepo", "busy_directive.md"): {"pid": 4242}})
    why = admission.hold("devin", seams=seams)
    assert why is not None and "solo_hours" in why
