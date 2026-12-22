"""Post-launch priority enforcement for verify's process tree.

The launch flag alone is not enough across uv's venv trampoline relaunch; these
tests pin the ceiling arithmetic and the `_run` wiring entirely against fakes,
so no test ever changes a real process's scheduling class.
"""

import os
from types import SimpleNamespace

from agentflow_loop import priority_enforcer, verify_setup_env


class _FakeK32:
    """The kernel32 shape cap_tree_priority uses, with pid == handle."""

    def __init__(self, classes):
        self.classes = dict(classes)
        self.opened = []
        self.set_calls = []
        self.closed = []

    def OpenProcess(self, access, inherit, pid):
        self.opened.append(pid)
        return pid if pid in self.classes else 0

    def GetPriorityClass(self, handle):
        return self.classes.get(handle, 0)

    def SetPriorityClass(self, handle, priority_class):
        self.set_calls.append((handle, priority_class))
        self.classes[handle] = priority_class
        return True

    def CloseHandle(self, handle):
        self.closed.append(handle)
        return True


def test_the_tree_cap_demotes_high_and_normal_but_never_raises_idle():
    below = priority_enforcer.BELOW_NORMAL_PRIORITY_CLASS
    k32 = _FakeK32({
        101: priority_enforcer.NORMAL_PRIORITY_CLASS,
        102: priority_enforcer.HIGH_PRIORITY_CLASS,
        103: below,
        104: priority_enforcer.IDLE_PRIORITY_CLASS,
    })
    changed = priority_enforcer.cap_tree_priority(
        [101, 102, 103, 104, 199], below, k32=k32)        # 199 is access-denied
    assert changed == 2
    assert k32.set_calls == [(101, below), (102, below)]
    assert k32.classes[103] == below                     # already there: untouched
    assert k32.classes[104] == priority_enforcer.IDLE_PRIORITY_CLASS
    assert sorted(k32.closed) == [101, 102, 103, 104]


def test_the_cap_uses_scheduling_rank_not_numeric_constant_order():
    idle = priority_enforcer.IDLE_PRIORITY_CLASS
    below = priority_enforcer.BELOW_NORMAL_PRIORITY_CLASS
    k32 = _FakeK32({101: idle, 102: below, 103: priority_enforcer.HIGH_PRIORITY_CLASS})
    # IDLE's numeric constant sits between NORMAL and BELOW_NORMAL even though
    # it is the weakest scheduling class. The explicit rank map is what keeps
    # the arithmetic honest for either ceiling direction.
    changed = priority_enforcer.cap_tree_priority([101, 102, 103], idle, k32=k32)
    assert changed == 2
    assert k32.set_calls == [(102, idle), (103, idle)]


def test_enforce_once_rescans_the_tree_and_catches_late_xdist_workers():
    snapshots = [[100], [100, 200], [100, 200, 300, 400]]
    calls = []

    def tree(root):
        assert root == 100
        return snapshots.pop(0)

    def cap(pids, ceiling):
        calls.append((list(pids), ceiling))
        return len(pids) - 1

    enforcer = priority_enforcer.TreePriorityEnforcer(
        priority="below_normal", tree_pids=tree, cap_tree=cap)
    assert enforcer.enforce_once(100) == 0
    assert enforcer.enforce_once(100) == 1       # the controller child appeared
    assert enforcer.enforce_once(100) == 3       # then its xdist fan-out
    assert [c[0] for c in calls] == [[100], [100, 200], [100, 200, 300, 400]]
    assert all(c[1] == priority_enforcer.BELOW_NORMAL_PRIORITY_CLASS for c in calls)
    assert enforcer.scans == 3 and enforcer.capped == 4


def test_tree_enumeration_and_cap_failures_are_noops():
    def boom(root):
        raise OSError("process went away")

    enforcer = priority_enforcer.TreePriorityEnforcer(
        priority="below_normal", tree_pids=boom)
    assert enforcer.enforce_once(100) == 0
    assert enforcer.scans == 0 and enforcer.capped == 0


def test_enforcer_for_is_none_for_normal_and_present_for_below_normal():
    assert priority_enforcer.enforcer_for("normal") is None
    got = priority_enforcer.enforcer_for("below_normal")
    if os.name == "nt":
        assert got is not None
        assert got.ceiling == priority_enforcer.BELOW_NORMAL_PRIORITY_CLASS
    else:
        assert got is None                     # documented POSIX no-op


class _FakeEnforcer:
    def __init__(self):
        self.started = []
        self.finished = 0

    def start(self, proc):
        self.started.append(proc.pid)

    def finish(self):
        self.finished += 1


def test_run_starts_the_enforcer_at_spawn_and_stops_it_when_the_suite_ends(monkeypatch):
    fake = _FakeEnforcer()
    monkeypatch.setattr(verify_setup_env, "_enforcer_for", lambda priority: fake)

    def fake_tree(command, cwd=None, **kw):
        kw["on_spawn"](SimpleNamespace(pid=4242))
        return 0, "ok"

    monkeypatch.setattr(verify_setup_env.procs, "run_killing_tree", fake_tree)
    code, out = verify_setup_env._run("echo ok", "cwd", 30,
                                      sample=False, governor=False,
                                      priority="below_normal",
                                      adaptive={"enabled": False})
    assert (code, out) == (0, "ok")
    assert fake.started == [4242] and fake.finished == 1


def test_a_never_spawned_suite_still_stops_the_enforcer(monkeypatch):
    fake = _FakeEnforcer()
    monkeypatch.setattr(verify_setup_env, "_enforcer_for", lambda priority: fake)

    def nope(command, cwd=None, **kw):
        raise OSError("missing executable")

    monkeypatch.setattr(verify_setup_env.procs, "run_killing_tree", nope)
    code, out = verify_setup_env._run("missing", "cwd", 30,
                                      sample=False, governor=False,
                                      priority="below_normal",
                                      adaptive={"enabled": False})
    assert code == 1 and "could not run" in out
    assert fake.started == [] and fake.finished == 1
