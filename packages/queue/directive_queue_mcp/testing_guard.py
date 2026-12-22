"""The recording stubs that keep tests off real background helpers.

Test_Background_Process_Guard_Directive §3.1/§3.3/§3.4: the suite was
launching real detached helpers (`python -m agentflow_loop.resource_sampler`,
the devin supervisor, the chrome watchdog's taskkill/relaunch, the console
hider) from test temp dirs, and some outlived the run. `_background_helper_guard`
is autouse and function-scoped: by default it replaces each helper entry point
with a stub that appends a `Launch` to the per-test `HelperLaunches` recorder
(the `helper_launches` fixture) and returns the same type the real function
returns - nothing real starts. `@pytest.mark.real_helpers` opts a test back in
and gets the real functions untouched; the leak detector in testing_leaks runs
regardless.

The recorded no-op is not a place to hide argv regressions: the spawn stubs run
the REAL function with a recording `popen`, so `Launch.argv` is the exact argv
production built (a lost --state-dir or wrong --kind stays visible to any test
asserting on helper_launches). A caller-supplied `popen=`, or a launch_detached
argv that is not a helper, passes straight through - every existing seam-style
test is byte-identical. Where production callers catch every exception (the
noqa: BLE001 posture of _spawn_sampler, service._dispatch, _start_lease_sampler)
the stubs never raise either, matching the real functions' contract.

Stub targets are resolved by string (importlib inside try/except) because
directive_queue_mcp may not statically edge into agentflow_loop or
devin_cli_mcp - the same tolerance _no_install_config shows for a missing
queue package. A target whose package is not installed is skipped.

The module also owns the one `helper guard:` summary line and the hook set the
conftests import; every hook is idempotent because it lands in several
conftests at once (a hook registered twice must not run twice).
"""

from __future__ import annotations

import functools
import importlib
import itertools
import os
from collections import Counter
from dataclasses import dataclass

import pytest

from directive_queue_mcp import platform_skips, testing_leaks

#: Stubbed launches by helper name; folded into the summary line.
STUBBED = Counter()


@dataclass
class Launch:
    """One stubbed helper launch: which target, the argv production built
    (None when the real function bailed before building it), the call's
    keyword args, and the test that reached it."""
    helper: str
    argv: list | None
    kwargs: dict
    test_id: str


class HelperLaunches:
    """The per-test recorder behind the `helper_launches` fixture."""

    def __init__(self):
        self.calls: list[Launch] = []

    def add(self, helper, argv, kwargs, test_id) -> Launch:
        launch = Launch(helper, argv, kwargs, test_id)
        self.calls.append(launch)
        STUBBED[helper] += 1
        return launch

    def for_helper(self, name) -> list:
        return [c for c in self.calls if c.helper == name]


@pytest.fixture
def helper_launches():
    """A test's own Launch records: `.calls`, `.for_helper("resource_sampler")`."""
    return HelperLaunches()


# --- the stubs -----------------------------------------------------------------

def _spawn_stub(helper, real, recorder, test_id):
    """For the popen-seamed spawns (resource_sampler.spawn, exitwatch.spawn):
    a caller-supplied `popen=` goes straight to the real function (seam-style
    tests unchanged); otherwise the real function runs with a recording popen
    and the real answer comes back - True/False exactly as production saw."""
    @functools.wraps(real)
    def stub(*args, **kwargs):
        if kwargs.get("popen") is not None:
            return real(*args, **kwargs)
        captured = {}

        def fake_popen(argv, **kw):
            captured["argv"] = list(argv)
            captured["popen_kwargs"] = dict(kw)
            return None

        call = {k: v for k, v in kwargs.items() if k != "popen"}
        result = real(*args, popen=fake_popen, **call)
        recorded = dict(call)
        if args:
            recorded["_args"] = list(args)
        recorder.add(helper, captured.get("argv"), recorded, test_id)
        return result

    return stub


def _is_helper_argv(argv) -> bool:
    """launch_detached's helper test: any element equal to the sampler module,
    or `devin_cli_mcp.cli` followed by `watch` (the run supervisor)."""
    items = [str(a) for a in argv or ()]
    for i, item in enumerate(items):
        if item == "agentflow_loop.resource_sampler":
            return True
        if item == "devin_cli_mcp.cli" and items[i + 1:i + 2] == ["watch"]:
            return True
    return False


_FAKE_PID = itertools.count(4_200_000)


def _launch_stub(real, recorder, test_id):
    """devin_cli_mcp.launch.launch_detached: a helper argv is recorded and
    answered with a fake pid; anything else is a real agent/test launch the
    tests already seam themselves, so it passes through untouched."""
    @functools.wraps(real)
    def stub(argv, cwd, log_path, *a, **kw):
        if not _is_helper_argv(argv):
            return real(argv, cwd, log_path, *a, **kw)
        recorder.add("devin_launch", [str(x) for x in argv],
                     {"cwd": str(cwd), "log_path": str(log_path)}, test_id)
        return next(_FAKE_PID)

    return stub


#: The fixed answers for never-passthrough targets, as factories so each call
#: gets a fresh value (a shared [] would let one caller's mutation reach the next).
_FIXED = {"chrome_kill": list,
          "chrome_relaunch": lambda: True,
          "console_hider": lambda: None,
          "steward_spawn": lambda: False}


def _fixed_stub(helper, recorder, test_id):
    """chrome_watchdog._kill_pids / _relaunch_chrome and
    console_hider_liveness.default_spawn: a test wanting the real kill or a
    real windowless helper opts in with @pytest.mark.real_helpers."""
    def stub(*args, **kwargs):
        recorder.add(helper, [str(a) for a in args],
                     {k: str(v) for k, v in kwargs.items()}, test_id)
        return _FIXED[helper]()

    return stub


_TARGETS = (
    ("resource_sampler", "agentflow_loop.resource_sampler", "spawn"),
    ("exitwatch", "directive_queue_mcp.exitwatch", "spawn"),
    ("devin_launch", "devin_cli_mcp.launch", "launch_detached"),
    ("chrome_kill", "agentflow_loop.chrome_watchdog", "_kill_pids"),
    ("chrome_relaunch", "agentflow_loop.chrome_watchdog", "_relaunch_chrome"),
    ("console_hider", "agentflow_loop.console_hider_liveness", "default_spawn"),
    # On by default (2026-12-13): a tick test must never start a real steward
    # pass against the machine's own install.
    ("steward_spawn", "agentflow_loop.steward_spawn", "spawn_due"),
)


@pytest.fixture(autouse=True)
def _background_helper_guard(request, monkeypatch, helper_launches):
    """Autouse: stub every helper entry point for the test's duration unless
    it carries @pytest.mark.real_helpers. A test that monkeypatches one of
    these targets itself simply replaces the stub (monkeypatch unwinds in
    order) - those tests are untouched. A package that is not installed
    resolves to ImportError and is skipped."""
    if request.node.get_closest_marker("real_helpers"):
        yield
        return
    test_id = request.node.nodeid
    for helper, module_name, attr in _TARGETS:
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        real = getattr(module, attr, None)
        if real is None:
            continue
        if attr == "spawn":
            stub = _spawn_stub(helper, real, helper_launches, test_id)
        elif attr == "launch_detached":
            stub = _launch_stub(real, helper_launches, test_id)
        else:
            stub = _fixed_stub(helper, helper_launches, test_id)
        monkeypatch.setattr(module, attr, stub)
    yield


# --- markers, hooks and the one summary line --------------------------------------

_MARKERS_DONE = False


def register_markers(config) -> None:
    """Register `real_helpers` for runs whose ini never declared it - a
    package dir as pytest rootdir loads that package's conftest but not the
    repo pyproject. Idempotent: the hook importing this lands in several
    conftests at once."""
    global _MARKERS_DONE
    if _MARKERS_DONE:
        return
    _MARKERS_DONE = True
    config.addinivalue_line(
        "markers",
        "real_helpers: run the real background-helper launches instead of the "
        "recording stubs (the leak detector still runs)")
    config.addinivalue_line(
        "markers",
        "windows_only: needs a Windows primitive (Win32 API, junction, "
        "powershell, creationflags); runs on Windows, skipped with a "
        "`windows-only:` reason elsewhere")


def pytest_configure(config):
    register_markers(config)


class _NativeNameOs:
    """`os` as pathlib sees it: the real module, but `name` stays the host's."""
    name = os.name

    def __getattr__(self, attr):
        return getattr(os, attr)


def _pin_pathlib_to_the_host_flavour() -> None:
    """Many tests simulate the other OS with monkeypatch.setattr(mod.os, "name", ...).
    That sets the one global os.name, and pathlib picks WindowsPath/PosixPath from it,
    so any Path(...) built while it is faked raises NotImplementedError on the real
    host (it works on Windows only because those tests fake "nt" there). pathlib is
    pointed at a proxy that keeps the host's name, so a faked os.name still steers
    the code under test but never pathlib's own flavour choice."""
    import pathlib
    # pathlib.os is gone in Python 3.13: nothing to pin there.
    current = getattr(pathlib, "os", None)
    if current is not None and not isinstance(current, _NativeNameOs):
        pathlib.os = _NativeNameOs()


def pytest_sessionstart(session):
    _pin_pathlib_to_the_host_flavour()
    platform_skips.note_repo_root()
    testing_leaks.ensure_session_snapshot(os.getpid())


_FINISHED = False


def pytest_sessionfinish(session, exitstatus):
    """The session-basetemp sweep, then the xdist handoff: each worker leaves
    its counters on workeroutput for the controller to sum in
    pytest_testnodedown. Once per interpreter (several conftests register it)."""
    global _FINISHED
    if _FINISHED:
        return
    _FINISHED = True
    platform_skips.check_repo_root(session)
    session_leaks = testing_leaks.session_sweep(session.config)
    if session_leaks and testing_leaks.mode() == "fail":
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
    out = getattr(session.config, "workeroutput", None)
    if out is not None:
        out["helper_guard"] = {"stubbed": dict(STUBBED), **testing_leaks.LEAKS}


_CONTROLLER = {"seen": False, "seen_workers": set(), "stubbed": Counter(),
               "leaks": 0, "reaped": 0, "foreign": 0, "unknown": 0}


def pytest_testnodedown(node, error):
    """Controller side under -n: fold each worker's counters in, once per
    worker (the hook is registered through more than one conftest)."""
    counts = (getattr(node, "workeroutput", None) or {}).get("helper_guard")
    if not counts or id(node) in _CONTROLLER["seen_workers"]:
        return
    _CONTROLLER["seen_workers"].add(id(node))
    _CONTROLLER["seen"] = True
    _CONTROLLER["stubbed"].update(counts.get("stubbed") or {})
    for key in ("leaks", "reaped", "foreign", "unknown"):
        _CONTROLLER[key] += int(counts.get(key) or 0)


_PRINTED = False


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    """Prints the single `helper guard:` line - controller-side totals under
    -n, local counters otherwise, once no matter how many conftests loaded it."""
    global _PRINTED
    if _PRINTED:
        return
    _PRINTED = True
    if _CONTROLLER["seen"]:
        stubbed = _CONTROLLER["stubbed"]
        leaks, reaped = _CONTROLLER["leaks"], _CONTROLLER["reaped"]
        foreign, unknown = _CONTROLLER["foreign"], _CONTROLLER["unknown"]
    else:
        stubbed = STUBBED
        leaks, reaped = testing_leaks.LEAKS["leaks"], testing_leaks.LEAKS["reaped"]
        foreign, unknown = (testing_leaks.LEAKS["foreign"],
                            testing_leaks.LEAKS["unknown"])
    by_helper = ", ".join(f"{name}={n}" for name, n in sorted(stubbed.items()))
    terminalreporter.write_line(
        f"helper guard: {sum(stubbed.values())} background launches stubbed "
        f"({by_helper or 'none'}), {leaks} leaked children "
        f"({reaped} reaped, {foreign} foreign), {unknown} unknown, "
        f"mode={testing_leaks.mode()}")
    offenders = platform_skips.offenders_seen()
    terminalreporter.write_line(
        "repo root: " + ("clean" if not offenders
                         else "POLLUTED: " + ", ".join(offenders)))
