"""Detached harness workers start below normal at their own roots.

A detached worker is a new tree root in practice: if it merely inherits, a HIGH
or interactive parent can carry that class into precheck/verify fan-out. These
tests read the flags at the Popen seam; no process is launched.
"""

import subprocess
from types import SimpleNamespace

from agentflow_loop import core_up, levels


def test_the_detached_tick_worker_starts_below_normal(monkeypatch):
    calls = []

    def fake_popen(argv, **kw):
        calls.append((argv, kw))
        return SimpleNamespace(pid=31337)

    monkeypatch.setattr(levels.subprocess, "Popen", fake_popen)
    proc = levels._spawn_tick(("precheck-run", "R:D.md"))
    assert proc.pid == 31337
    argv, kw = calls[0]
    assert argv[1:] == ["-m", "agentflow_loop.cli", "precheck-run", "R:D.md"]
    below = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
    assert kw["creationflags"] & below == below
    assert kw["creationflags"] & levels._NO_WINDOW == levels._NO_WINDOW
    assert kw["creationflags"] & levels._DETACH == levels._DETACH


def test_the_core_component_worker_starts_below_normal(monkeypatch):
    calls = []

    def fake_popen(argv, **kw):
        calls.append((argv, kw))
        return SimpleNamespace(pid=4242)

    monkeypatch.setattr(core_up.subprocess, "Popen", fake_popen)
    assert core_up._spawn_cli(("pulse", "--serve")) == 4242
    argv, kw = calls[0]
    assert argv[1:] == ["-m", "agentflow_loop.cli", "pulse", "--serve"]
    below = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
    assert kw["creationflags"] & below == below
    assert kw["creationflags"] & core_up._NO_WINDOW == core_up._NO_WINDOW
    assert kw["creationflags"] & core_up._DETACH == core_up._DETACH
