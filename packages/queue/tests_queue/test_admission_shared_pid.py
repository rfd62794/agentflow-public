"""admission.effective_limit: a shared pid is counted once, and the RAM hold
says so (Capacity_Shared_Pid_Attribution item 3).

Five in-process Claude subagent leases watch the SAME session process tree;
the free-RAM probe already contains that tree once, so the slot count must not
change with the lease count - and the RAM reason names the shared group so
the hold message stops reading as a mystery. The note is a suffix on the RAM
reason only: CPU holds and no-share messages are byte-identical to before.
"""

from tests_queue.test_admission import NOW, _seams, _settings

from directive_queue_mcp import admission

_NOTE5 = " (5 leases share pid 5108, counted once)"


def _s(**kw):
    base = dict(limit=12, agent_ram_gb=1, max_cpu_pct=90, agent_cpu_pct=8)
    base.update(kw)
    return _settings(**base)


def test_one_lease_and_five_give_the_same_slot_count():
    """The session's pid is already inside the free-RAM probe once; more
    leases watching it change nothing - the note just names that."""
    s = _s(limit=4, agent_ram_gb=3)
    one = _seams(free_ram=2)                            # a lone lease: no group
    one.shared_pid_note = lambda settings: ""
    five = _seams(free_ram=2)
    five.shared_pid_note = lambda settings: _NOTE5
    limit1, _ = admission.effective_limit(s, NOW, one)
    limit5, _ = admission.effective_limit(s, NOW, five)
    assert limit1 == limit5 == 0                        # counted once


def test_the_ram_reason_names_the_shared_group():
    s = _s(limit=4, agent_ram_gb=3)
    seams = _seams(free_ram=2)
    seams.shared_pid_note = lambda settings: _NOTE5
    limit, why = admission.effective_limit(s, NOW, seams)
    assert limit == 0
    assert why == ("RAM headroom 0 slot(s): 2.0 GB free // 3 GB/agent"
                   " (5 leases share pid 5108, counted once)")


def test_a_cpu_limited_reason_gets_no_note():
    s = _s(limit=4, agent_ram_gb=1, max_cpu_pct=80, agent_cpu_pct=25)
    seams = _seams(cpu_pct=70)                          # CPU binds, not RAM
    seams.shared_pid_note = lambda settings: _NOTE5
    limit, why = admission.effective_limit(s, NOW, seams)
    assert limit == 0 and "CPU headroom 0 slot(s)" in why
    assert "leases share pid" not in why


def test_no_shared_group_keeps_the_message_byte_identical():
    s = _s(limit=4, agent_ram_gb=3)
    limit, why = admission.effective_limit(s, NOW, _seams(free_ram=2))
    assert why == "RAM headroom 0 slot(s): 2.0 GB free // 3 GB/agent"
    # An empty note (single lease on the pid) changes nothing either.
    seams = _seams(free_ram=2)
    seams.shared_pid_note = lambda settings: ""
    assert admission.effective_limit(s, NOW, seams)[1] == why
