"""The leaked-child detector for the test helper guard.

Test_Background_Process_Guard_Directive §3.2/§3.3: a detached helper that
outlives its test is a real process nobody reaps - dozens of
`python -m agentflow_loop.resource_sampler` orphans were observed on the
Tower (2026-10-14). `_helper_leak_detector` is the autouse, function-scoped
half: snapshot the pytest process's descendants before each test, then after
the test name every NEW descendant whose command line references that test's
tmp_path. The session end sweep uses one full process-host scan against the
session basetemp, so processes merely referencing it from another tree are
still named `foreign` there without paying a full-host scan for every test.

Two hard rules the whole module is built around:

- Report, never guess. If the process list cannot be read (no psutil, access
  denied, any exception) the test is recorded `unknown` - never clean, never
  failed for being unable to look.
- Reap only what is provably ours. A process is signalled only when its
  ancestry reaches THIS pytest process AND its (pid, create_time) still
  matches a fresh listing AND its cmdline names the test's temp path.
  Anything else matching the path is `foreign`: reported, never signalled.
  No process is ever matched by name alone.

Process listing is a seam (`_lister`, a `ProcessLister`) so the detector's
own tests run on fakes; the default uses psutil when importable and answers
None (unknown) otherwise. `AGENTFLOW_TEST_LEAKS=warn|fail` selects the mode
(`mode()`); unset, empty or junk means warn. rollout: warn first; the flip
of DEFAULT_MODE to "fail" is a separate one-line PR after clean cycles.
"""

from __future__ import annotations

import os
import time
import warnings
from dataclasses import dataclass
from typing import Callable, Optional

import pytest

#: Seconds teardown gives children that are already on their way out before
#: a survivor is called a leak.
LEAK_GRACE_S = 2.0
#: warn reports and reaps; fail also errors the leaking test / fails the run.
DEFAULT_MODE = "warn"

#: Per-interpreter counters the summary line (testing_guard) prints; under
#: xdist each worker ships its copy to the controller via workeroutput.
LEAKS = {"leaks": 0, "reaped": 0, "foreign": 0, "unknown": 0}


@dataclass(frozen=True)
class ProcInfo:
    """One process-list row: what the detector needs and nothing more."""
    pid: int
    ppid: int
    create_time: float
    cmdline: str


#: The process-listing seam: -> list[ProcInfo], or None when the list cannot
#: be read (which the detector reports as `unknown`, never as clean).
ProcessLister = Callable[[], "Optional[list[ProcInfo]]"]


#: Command lines do not change after spawn on the suite's helpers, while pid,
#: ppid and create_time are cheap to re-list. Cache just the expensive cmdline
#: read by (pid, create_time) so two scans per test do not re-read every
#: process on the host; a recycled pid has a new create_time and is re-read.
_CMDLINE_CACHE = {}


def _default_lister() -> "Optional[list[ProcInfo]]":
    """Every readable process as a ProcInfo; None when listing fails or
    psutil is not installed. psutil stays an optional dependency: an
    unreadable row is skipped (a child of this interpreter is readable), a
    failed listing is `unknown`, not `clean`."""
    try:
        import psutil
    except ImportError:
        return None
    try:
        out, seen = [], set()
        for proc in psutil.process_iter(["pid", "ppid", "create_time"]):
            try:
                info = proc.info
                pid = int(info["pid"])
                create_time = float(info["create_time"] or 0.0)
                key = (pid, create_time)
                seen.add(key)
                if key not in _CMDLINE_CACHE:
                    try:
                        _CMDLINE_CACHE[key] = " ".join(
                            str(a) for a in (proc.cmdline() or ()))
                    except psutil.Error:
                        _CMDLINE_CACHE[key] = None      # denied: same answer next scan
                cmdline = _CMDLINE_CACHE[key]
                if cmdline is None:
                    continue
                out.append(ProcInfo(pid, int(info["ppid"] or 0), create_time, cmdline))
            except psutil.Error:
                continue                     # died or denied mid-scan: skip it
        for key in list(_CMDLINE_CACHE):
            if key not in seen:
                del _CMDLINE_CACHE[key]
        return out
    except Exception:                                                    # noqa: BLE001
        return None


#: The active lister. Tests inject a fake by patching this name.
_lister: ProcessLister = _default_lister


def _descendant_lister(root_pid) -> "Optional[list[ProcInfo]]":
    """The live descendants of `root_pid`, or None when they cannot be read.

    psutil's ppid map walks the host in one C call, so listing this process
    tree costs hundredths of a second where a full attributed process_iter
    costs tenths. The per-test detector runs it twice for every test; the
    full scan is kept for the once-per-worker session sweep (and for reap's
    explicit revalidation), not paid 30,000 times per suite."""
    try:
        import psutil
    except ImportError:
        return None
    try:
        out = []
        for proc in psutil.Process(int(root_pid)).children(recursive=True):
            try:
                info = proc.as_dict(["pid", "ppid", "create_time", "cmdline"])
                out.append(ProcInfo(
                    int(info["pid"]), int(info["ppid"] or 0),
                    float(info["create_time"] or 0.0),
                    " ".join(str(a) for a in (info["cmdline"] or ()))))
            except psutil.Error:
                continue                     # died mid-scan: not a live leak
        return out
    except Exception:                                                    # noqa: BLE001
        return None


def _list(lister=None):
    """One process listing, fail-closed: a raising lister reads the same as a
    None return - "we could not look", which callers report as `unknown`."""
    try:
        return (lister or _lister)()
    except Exception:                                                    # noqa: BLE001
        return None


def mode(env=None) -> str:
    """AGENTFLOW_TEST_LEAKS parsed once per call: "warn" or "fail" literally,
    anything else (unset, empty, junk) is warn."""
    raw = (env if env is not None else os.environ).get("AGENTFLOW_TEST_LEAKS", "")
    return raw if raw in ("warn", "fail") else DEFAULT_MODE


def _norm(text) -> str:
    """Path/cmdline normalisation for matching: backslashes to slashes, and
    case-folded on Windows where the filesystem spells the same path two
    ways."""
    s = str(text).replace("\\", "/")
    return s.casefold() if os.name == "nt" else s


def _descendant_pids(procs, root_pid) -> set:
    """Pids whose parent chain reaches root_pid within `procs`. A missing
    link (reparented orphan, process gone mid-scan) ends the walk - that
    process is not provably ours."""
    by_pid = {p.pid: p for p in procs}
    out = set()
    for p in procs:
        if p.pid in out or p.pid == root_pid:
            continue
        seen = {p.pid}
        chain = []
        parent = p.ppid
        while parent and parent != root_pid and parent not in seen:
            node = by_pid.get(parent)
            if node is None:
                break
            seen.add(parent)
            chain.append(parent)
            parent = node.ppid
        if parent == root_pid:
            out.add(p.pid)
            out.update(chain)
    return out


def find_leaks(procs, snapshot, root_pid, path):
    """Split `procs` into (leaks, foreign) against a pre-test snapshot.

    leak    = descendant of root_pid, (pid, create_time) absent from
              `snapshot`, and cmdline names `path`
    foreign = cmdline names `path` but ancestry does not reach root_pid -
              a sibling xdist worker's child, a leftover from a crashed
              earlier run, anything merely referencing the path. Reported,
              never signalled. A descendant already in the snapshot is
              ignored: it predates the test."""
    target = _norm(path)
    descendants = _descendant_pids(procs, root_pid)
    leaks, foreign = [], []
    for p in procs:
        if p.pid == root_pid or target not in _norm(p.cmdline):
            continue
        if p.pid in descendants:
            if (p.pid, p.create_time) not in snapshot:
                leaks.append(p)
        else:
            foreign.append(p)
    return leaks, foreign


def _still_ours(proc, lister, root_pid, path) -> bool:
    """The re-check immediately before a signal: the pid is re-listed, its
    create_time is unchanged (no pid reuse), it is still a descendant, and
    its cmdline still names the temp path."""
    procs = _list(lister)
    if procs is None:
        return False
    current = {p.pid: p for p in procs}.get(proc.pid)
    if current is None or current.create_time != proc.create_time:
        return False
    return (proc.pid in _descendant_pids(procs, root_pid)
            and _norm(path) in _norm(current.cmdline))


def _alive(proc, lister) -> bool:
    """Same (pid, create_time) still listed. An unreadable list counts as
    alive - the follow-up kill re-verifies through _still_ours anyway."""
    procs = _list(lister)
    if procs is None:
        return True
    current = {p.pid: p for p in procs}.get(proc.pid)
    return current is not None and current.create_time == proc.create_time


def _signal(pid, how):
    import psutil
    proc = psutil.Process(int(pid))
    (proc.kill if how == "kill" else proc.terminate)()


def reap(proc, *, root_pid, path, lister=None, signal=None, wait_s=3.0,
         sleep=time.sleep) -> bool:
    """terminate() a reported leak, kill() after wait_s if it lingers - and
    only while it remains provably ours (see _still_ours). Returns True when
    a terminate signal was sent. A process that stops being ours mid-reap is
    left alone; a foreign or unknown process is never signalled at all."""
    lister = lister or _lister
    signal = signal or _signal
    if not _still_ours(proc, lister, root_pid, path):
        return False
    signal(proc.pid, "terminate")
    deadline = time.monotonic() + wait_s
    while _alive(proc, lister) and time.monotonic() < deadline:
        sleep(0.05)
    if _alive(proc, lister) and _still_ours(proc, lister, root_pid, path):
        signal(proc.pid, "kill")
    return True


# --- the session state --------------------------------------------------------

_SESSION = {"tried": False, "snapshot": None}


def ensure_session_snapshot(root_pid) -> None:
    """The once-per-interpreter baseline the sessionfinish sweep diffs
    against. Idempotent: the hook importing this fires through several
    conftests, and the first detector setup is the fallback for runs whose
    conftest loaded after sessionstart."""
    if _SESSION["tried"]:
        return
    _SESSION["tried"] = True
    procs = _list()
    if procs is not None:
        descendants = _descendant_pids(procs, root_pid)
        _SESSION["snapshot"] = {
            (p.pid, p.create_time) for p in procs if p.pid in descendants}


def _snapshot_of(procs, root_pid):
    descendants = _descendant_pids(procs, root_pid)
    return {(p.pid, p.create_time) for p in procs if p.pid in descendants}


def _report(text, config) -> None:
    """Session-level leak lines have no test to hang a warning on; write
    through the terminal reporter when one is up."""
    manager = getattr(config, "pluginmanager", None) if config is not None else None
    reporter = manager.getplugin("terminalreporter") if manager is not None else None
    if reporter is not None:
        reporter.write_line(text)
    else:
        warnings.warn(pytest.PytestWarning(text))


def _basetemp_made(config) -> bool:
    """False only when the session's TempPathFactory provably has not created
    its basetemp yet (pytest keeps it in `_basetemp` until getbasetemp() runs);
    anything without that attribute is taken as made."""
    factory = getattr(config, "_tmp_path_factory", None)
    return getattr(factory, "_basetemp", True) is not None


def _basetemp(config):
    factory = getattr(config, "_tmp_path_factory", None)
    if factory is None:
        return None
    try:
        return factory.getbasetemp()
    except Exception:                                                    # noqa: BLE001
        return None


def session_sweep(config) -> int:
    """The pytest_sessionfinish half, against the session basetemp - which
    under xdist is the worker's own popen-gwN dir, so workers never judge
    each other and the controller (no basetemp of its own tests) skips.
    Returns the number of session leaks found."""
    if getattr(config, "workerinput", None) is None \
            and getattr(config.option, "numprocesses", 0):
        return 0                                          # the xdist controller
    if not _SESSION["tried"]:
        return 0                                          # no test ran here
    if not _basetemp_made(config):
        # No test made a tmp dir (a --collect-only run, a session that ran
        # nothing): nothing of ours can reference it. getbasetemp() would
        # rm -rf a pinned --basetemp here - a nested run that inherited its
        # parent's PYTEST_ADDOPTS wiped the parent's whole live basetemp
        # (and timed out doing it under every Linux verify).
        return 0
    snapshot, basetemp, procs = _SESSION["snapshot"], _basetemp(config), _list()
    if snapshot is None or basetemp is None or procs is None:
        LEAKS["unknown"] += 1
        return 0
    leaks, foreign = find_leaks(procs, snapshot, os.getpid(), basetemp)
    for proc in foreign:
        _report(f"helper guard: foreign child process referencing basetemp: "
                f"pid={proc.pid} cmd={proc.cmdline}", config)
    LEAKS["foreign"] += len(foreign)
    for proc in leaks:
        LEAKS["leaks"] += 1
        _report(f"helper guard: leaked child process: session sweep "
                f"pid={proc.pid} cmd={proc.cmdline}", config)
        if reap(proc, root_pid=os.getpid(), path=basetemp):
            LEAKS["reaped"] += 1
    return len(leaks)


@pytest.fixture(autouse=True)
def _helper_leak_detector(request, tmp_path):
    """Snapshot descendants before the test; after it, name, warn/fail and
    reap any new descendant whose cmdline names this test's tmp_path. Runs
    for every test - real_helpers opt-ins included (the stub guard is what
    they skip, not this)."""
    root_pid = os.getpid()
    ensure_session_snapshot(root_pid)
    procs_before = _descendant_lister(root_pid)
    snapshot = (_snapshot_of(procs_before, root_pid)
                if procs_before is not None else None)
    yield
    if snapshot is None:
        LEAKS["unknown"] += 1
        return
    # Up to LEAK_GRACE_S for children already exiting; a survivor is a leak.
    procs = _descendant_lister(root_pid)
    deadline = time.monotonic() + LEAK_GRACE_S
    while procs is not None:
        leaks, _foreign = find_leaks(procs, snapshot, root_pid, tmp_path)
        if not leaks or time.monotonic() >= deadline:
            break
        time.sleep(0.1)
        procs = _descendant_lister(root_pid)
    if procs is None:
        LEAKS["unknown"] += 1
        return
    leaks, foreign = find_leaks(procs, snapshot, root_pid, tmp_path)
    LEAKS["foreign"] += len(foreign)
    for proc in leaks:
        LEAKS["leaks"] += 1
        warnings.warn(pytest.PytestWarning(
            f"leaked child process: {request.node.nodeid} "
            f"pid={proc.pid} cmd={proc.cmdline}"))
        if reap(proc, root_pid=root_pid, path=tmp_path):
            LEAKS["reaped"] += 1
    if leaks and mode() == "fail":
        detail = "; ".join(f"pid={p.pid} cmd={p.cmdline}" for p in leaks)
        raise AssertionError(f"leaked child process: {detail}")
