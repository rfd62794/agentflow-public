"""The leak detector (directive §3.2/§3.3/§3.5): fake listers drive the unit
cases; nested `sys.executable -m pytest` runs prove the end-to-end warn/fail
behaviour on real child processes. Every real child a test starts is
terminated by the test itself."""

import os
import re
import subprocess
import sys
from types import SimpleNamespace

import pytest

from directive_queue_mcp import testing_leaks
from directive_queue_mcp.testing_leaks import ProcInfo, find_leaks, reap


def _proc(pid, ppid, create_time, cmdline):
    return ProcInfo(int(pid), int(ppid), float(create_time), str(cmdline))


def test_the_default_lister_caches_cmdlines_but_relies_on_fresh_identity(monkeypatch):
    """The per-test host scan stays complete, but an unchanged process does not
    pay another cmdline read; a recycled pid (same pid, new create_time) does."""
    class PsutilError(Exception):
        pass

    class Row:
        def __init__(self, pid, ppid, create_time, cmdline):
            self.info = {"pid": pid, "ppid": ppid, "create_time": create_time}
            self._cmdline = cmdline
            self.calls = 0

        def cmdline(self):
            self.calls += 1
            if isinstance(self._cmdline, Exception):
                raise self._cmdline
            return self._cmdline

    rows = [Row(10, 1, 100.0, ["python", "helper"]),
            Row(11, 1, 101.0, PsutilError("denied"))]
    fake = SimpleNamespace(Error=PsutilError,
                           process_iter=lambda attrs: list(rows))
    monkeypatch.setitem(sys.modules, "psutil", fake)
    monkeypatch.setattr(testing_leaks, "_CMDLINE_CACHE", {})

    first = testing_leaks._default_lister()
    assert [(p.pid, p.ppid, p.create_time, p.cmdline) for p in first] == [
        (10, 1, 100.0, "python helper")]
    assert (rows[0].calls, rows[1].calls) == (1, 1)

    rows.append(Row(12, 1, 102.0, ["python", "new"]))
    second = testing_leaks._default_lister()
    assert [p.pid for p in second] == [10, 12]
    assert (rows[0].calls, rows[1].calls, rows[2].calls) == (1, 1, 1)

    rows[0].info["create_time"] = 200.0                 # pid recycled: not the cache key
    third = testing_leaks._default_lister()
    assert [p.create_time for p in third if p.pid == 10] == [200.0]
    assert rows[0].calls == 2


# --- find_leaks -----------------------------------------------------------------

def test_find_leaks_reports_a_new_descendant_naming_the_path(tmp_path):
    procs = [_proc(1, 0, 1.0, "pytest"),
             _proc(2, 1, 1.0, "older child"),                # pre-existing child
             _proc(3, 1, 2.0, f"sleeper {tmp_path}"),        # the leak
             _proc(4, 1, 2.0, "quiet child"),                # new, names no path
             _proc(5, 99, 2.0, f"stray {tmp_path}"),         # names it, not ours
             _proc(6, 1, 1.0, f"old {tmp_path}")]            # ours, pre-existing
    leaks, foreign = find_leaks(procs, {(2, 1.0), (6, 1.0)}, 1, tmp_path)
    assert [p.pid for p in leaks] == [3]
    assert [p.pid for p in foreign] == [5]


def test_find_leaks_matches_windows_path_spellings(tmp_path):
    slashed = str(tmp_path).replace("\\", "/")
    procs = [_proc(1, 0, 1.0, "pytest"),
             _proc(2, 1, 2.0, f"x {slashed}"),
             _proc(3, 1, 2.0, f"y {str(tmp_path).upper()}")]
    leaks, _foreign = find_leaks(procs, set(), 1, tmp_path)
    pids = {p.pid for p in leaks}
    assert 2 in pids                                    # slash-normalised always
    if os.name == "nt":
        assert 3 in pids                                # case-folded on Windows


# --- reap ---------------------------------------------------------------------

def test_reap_terminates_then_kills_a_proven_descendant(tmp_path):
    signals = []
    leak = _proc(7, 1, 5.0, f"sleeper {tmp_path}")
    ok = reap(leak, root_pid=1, path=tmp_path, wait_s=0,
              lister=lambda: [leak],
              signal=lambda pid, how: signals.append((pid, how)))
    assert ok is True
    assert signals == [(7, "terminate"), (7, "kill")]


def test_reap_stops_once_the_child_is_gone(tmp_path):
    procs = [_proc(7, 1, 5.0, f"sleeper {tmp_path}")]
    signals = []

    def signal(pid, how):
        signals.append(how)
        procs.clear()

    ok = reap(_proc(7, 1, 5.0, f"sleeper {tmp_path}"), root_pid=1,
              path=tmp_path, lister=lambda: list(procs), signal=signal)
    assert ok is True and signals == ["terminate"]


def test_reap_refuses_a_recycled_pid(tmp_path):
    """Same pid, new create_time = someone else's process on a recycled pid."""
    signals = []
    current = _proc(7, 1, 9.0, f"sleeper {tmp_path}")
    ok = reap(_proc(7, 1, 5.0, f"sleeper {tmp_path}"), root_pid=1,
              path=tmp_path, lister=lambda: [current],
              signal=lambda pid, how: signals.append(how))
    assert ok is False and signals == []


def test_reap_never_signals_a_foreign_process(tmp_path):
    """Names the path but ancestry does not reach the pytest pid: reported
    foreign, untouched."""
    signals = []
    stray = _proc(7, 99, 5.0, f"sleeper {tmp_path}")
    ok = reap(stray, root_pid=1, path=tmp_path, lister=lambda: [stray],
              signal=lambda pid, how: signals.append(how))
    assert ok is False and signals == []


# --- unknown and mode ----------------------------------------------------------

def _sweep_config(tmp_path):
    return SimpleNamespace(
        workerinput=None, option=SimpleNamespace(numprocesses=0),
        _tmp_path_factory=SimpleNamespace(getbasetemp=lambda: tmp_path))


def test_an_unreadable_lister_is_unknown_not_clean_not_failed(
        tmp_path, monkeypatch):
    monkeypatch.setattr(testing_leaks, "_lister", lambda: None)
    monkeypatch.setattr(testing_leaks, "_SESSION",
                        {"tried": True, "snapshot": set()})
    before = testing_leaks.LEAKS["unknown"]
    assert testing_leaks.session_sweep(_sweep_config(tmp_path)) == 0
    assert testing_leaks.LEAKS["unknown"] == before + 1


def test_a_raising_lister_is_also_unknown(tmp_path, monkeypatch):
    def boom():
        raise RuntimeError("no list")
    monkeypatch.setattr(testing_leaks, "_lister", boom)
    monkeypatch.setattr(testing_leaks, "_SESSION",
                        {"tried": True, "snapshot": set()})
    before = testing_leaks.LEAKS["unknown"]
    assert testing_leaks.session_sweep(_sweep_config(tmp_path)) == 0
    assert testing_leaks.LEAKS["unknown"] == before + 1


def test_a_session_that_made_no_basetemp_is_not_swept_and_never_creates_one(
        tmp_path, monkeypatch):
    """getbasetemp() on a pinned --basetemp rm -rf's it: a sweep must not be
    what first creates the session basetemp."""
    calls = []
    config = SimpleNamespace(
        workerinput=None, option=SimpleNamespace(numprocesses=0),
        _tmp_path_factory=SimpleNamespace(
            _basetemp=None, getbasetemp=lambda: calls.append(1) or tmp_path))
    monkeypatch.setattr(testing_leaks, "_lister", lambda: None)
    monkeypatch.setattr(testing_leaks, "_SESSION",
                        {"tried": True, "snapshot": set()})
    before = dict(testing_leaks.LEAKS)
    assert testing_leaks.session_sweep(config) == 0
    assert calls == [] and testing_leaks.LEAKS == before


def test_a_nested_collect_only_run_leaves_an_inherited_pinned_basetemp_alone(
        tmp_path):
    """End to end: a nested pytest that inherits its parent's
    `PYTEST_ADDOPTS=--basetemp=<live dir>` (the verify lane's pin) used to wipe
    that live dir from its session sweep - the 60s timeout in
    test_linux_platform_skips_list_is_in_sync_with_windows_only_markers."""
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "conftest.py").write_text(_INNER_CONFTEST, encoding="utf-8")
    (proj / "test_leaky.py").write_text(_INNER_TEST, encoding="utf-8")
    live = tmp_path / "parent-basetemp"
    (live / "popen-gw0").mkdir(parents=True)
    sentinel = live / "popen-gw0" / "in-use.txt"
    sentinel.write_text("a running test's file", encoding="utf-8")
    env = dict(os.environ)
    env.pop("PYTEST_DISABLE_PLUGIN_AUTOLOAD", None)
    env["PYTEST_ADDOPTS"] = f"--basetemp={live.as_posix()}"
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q",
         "-p", "no:cacheprovider", "test_leaky.py"],
        cwd=str(proj), env=env, capture_output=True, text=True, timeout=240)
    assert out.returncode == 0, out.stdout + out.stderr
    assert sentinel.is_file(), out.stdout + out.stderr


def test_mode_parses_warn_fail_and_everything_else_as_warn():
    mode = testing_leaks.mode
    assert mode({"AGENTFLOW_TEST_LEAKS": "warn"}) == "warn"
    assert mode({"AGENTFLOW_TEST_LEAKS": "fail"}) == "fail"
    assert mode({"AGENTFLOW_TEST_LEAKS": ""}) == "warn"
    assert mode({"AGENTFLOW_TEST_LEAKS": "LOUD"}) == "warn"
    assert mode({}) == "warn"


# --- end to end: a nested pytest run on real processes ----------------------------

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_INNER_CONFTEST = """\
from directive_queue_mcp.testing import (  # noqa: F401 - fixtures
    _background_helper_guard,
    _helper_leak_detector,
    _no_install_config,
    _no_live_fastpath_peers,
    helper_launches,
    pytest_configure,
    pytest_sessionfinish,
    pytest_sessionstart,
    pytest_terminal_summary,
    pytest_testnodedown,
)
"""

_INNER_TEST = """\
import subprocess
import sys

import pytest

import agentflow_loop.resource_sampler as rs

REAL_SPAWN = rs.spawn
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_DETACHED = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
             "stderr": subprocess.DEVNULL, "creationflags": _NO_WINDOW}


def test_leaves_a_child(tmp_path):
    subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)",
                      str(tmp_path)], **_DETACHED)


@pytest.mark.real_helpers
def test_real_helpers_runs_a_real_process(tmp_path):
    assert rs.spawn is REAL_SPAWN
    proc = subprocess.Popen([sys.executable, "-c",
                             "import time; time.sleep(30)", str(tmp_path)],
                            **_DETACHED)
    try:
        assert proc.poll() is None
    finally:
        proc.kill()
"""


def _sleeper(tag):
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)", str(tag)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, creationflags=_NO_WINDOW)


def _stop(proc):
    proc.terminate()
    try:
        proc.wait(10)
    except subprocess.TimeoutExpired:
        proc.kill()


def _inner_run(tmp_path, leaks_env):
    inner = tmp_path / "inner"
    # the run's cwd is its own repo root; --basetemp sits beside it, not in it,
    # or the repo-root pollution guard flags the leftover basetemp
    proj = inner / "proj"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "conftest.py").write_text(_INNER_CONFTEST, encoding="utf-8")
    (proj / "test_leaky.py").write_text(_INNER_TEST, encoding="utf-8")
    env = dict(os.environ)
    env.pop("PYTEST_ADDOPTS", None)          # no pinned basetemp leaks in
    # This laptop pins PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 at User level; the inner
    # run's addopts live in this repo's pyproject it never sees, so xdist would
    # never load and the conftest's pytest_testnodedown reads as an unknown
    # hook. Unset restores the stock autoload the nested run assumes.
    env.pop("PYTEST_DISABLE_PLUGIN_AUTOLOAD", None)
    if leaks_env is None:
        env.pop("AGENTFLOW_TEST_LEAKS", None)
    else:
        env["AGENTFLOW_TEST_LEAKS"] = leaks_env
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         "--basetemp", str(inner / "basetemp"), "test_leaky.py"],
        cwd=str(proj), env=env, capture_output=True, text=True, timeout=240)


def _living_sleepers(tag):
    """Real children still alive whose cmdline mentions `tag` (psutil is an
    optional dep of the suite, not of the detector - skip if absent)."""
    psutil = pytest.importorskip("psutil")
    out = []
    for proc in psutil.process_iter(["cmdline"]):
        try:
            cmdline = " ".join(str(a) for a in (proc.info["cmdline"] or ()))
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if tag in cmdline and "time.sleep" in cmdline:
            out.append(proc)
    return out


def test_fail_mode_errors_the_leaking_test_and_reaps_the_child(tmp_path):
    basetemp = tmp_path / "inner" / "basetemp"
    # A sleeper the OUTER test owns: its cmdline names the inner basetemp but
    # its ancestry is this run's tree - foreign to the inner pytest.
    stray = _sleeper(basetemp)
    try:
        out = _inner_run(tmp_path, "fail")
        text = out.stdout + out.stderr
        assert out.returncode != 0, text
        assert "leaked child process" in text
        assert re.search(r"pid=\d+", text)
        assert "helper guard:" in text
        assert _living_sleepers("test_leaves_a_child") == []
        assert stray.poll() is None              # foreign: reported, untouched
    finally:
        _stop(stray)


@pytest.mark.parametrize("value", ["warn", None])
def test_warn_mode_reports_reaps_and_passes(tmp_path, value):
    basetemp = tmp_path / "inner" / "basetemp"
    stray = _sleeper(basetemp)
    try:
        out = _inner_run(tmp_path, value)
        text = out.stdout + out.stderr
        assert out.returncode == 0, text
        assert "leaked child process" in text          # the PytestWarning
        assert "helper guard:" in text                 # the one summary line
        assert _living_sleepers("test_leaves_a_child") == []
        assert stray.poll() is None
    finally:
        _stop(stray)
