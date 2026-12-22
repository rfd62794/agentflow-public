import functools
import os

import pytest

# Install isolation under any rootdir: the checkout-root conftest is outside
# confcutdir when this package dir is the pytest rootdir, so the scrub loads
# from here - see directive_queue_mcp.testing.
from directive_queue_mcp.testing import (  # noqa: F401 - fixtures
    _background_helper_guard,
    _helper_leak_detector,
    _no_install_config,
    _no_live_fastpath_peers,
    helper_launches,
    pytest_collection_modifyitems,
    pytest_configure,
    pytest_sessionfinish,
    pytest_sessionstart,
    pytest_terminal_summary,
    pytest_testnodedown,
)


@functools.lru_cache(maxsize=None)
def _entities_lock_dir():
    """The shared git common dir entity_tokens._file_lock() lands its lock in -
    resolved once per worker (it shells out to git) so the fixture costs one
    subprocess per xdist worker, not per test."""
    from directive_queue_mcp import entity_tokens, store
    return store._git_common_dir(entity_tokens._LOCK_ROOT)


@pytest.fixture(autouse=True)
def _private_entity_lock(monkeypatch):
    """entity_tokens.enroll serializes on QueueLock
    '<git-common-dir>/agentflow-entities.lock' - one file shared by every
    worktree of this checkout AND any live install's real overseer. A test that
    enrolls must never contend with a live holder (the 180s default timeout is
    the whole failure mode) or with a sibling xdist worker. Same fix as
    test_verify_lane's per-worker lane name: give this worker its own lock
    name, and drop the file afterwards so a crashed run cannot wedge the next."""
    from directive_queue_mcp import entity_tokens
    name = f"agentflow-entities-test-{os.getpid()}.lock"
    monkeypatch.setattr(entity_tokens, "_LOCK_NAME", name)
    try:
        path = _entities_lock_dir() / name
    except OSError:
        path = None
    if path is not None:
        # a stale file from a crashed run on a recycled pid would wedge us
        path.unlink(missing_ok=True)
    yield
    if path is not None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


@pytest.fixture(autouse=True)
def _no_dispatch_environment(monkeypatch):
    """A dispatched run inherits the live install's environment (AGENTFLOW_CONFIG,
    DQ_ACTOR, AGENTFLOW_DISPATCHED) plus the spawn's identity (AGENTFLOW_AGENT_ID and
    friends, AGENTFLOW_AGENT, the mailbox pair). Loop tests must be hermetic: the
    install's actor and agent id would otherwise leak into CLI defaults and mailbox
    reads. Tests that need these set their own via monkeypatch."""
    # AGENTFLOW_CONFIG is not scrubbed here: the root conftest points it at a
    # missing file, and deleting it would fall back to the checkout's own config.
    for name in ("DQ_ACTOR", "AGENTFLOW_DISPATCHED",
                 "AGENTFLOW_AGENT_ID", "AGENTFLOW_PARENT_ID", "AGENTFLOW_WORK_ID",
                 "AGENTFLOW_ACTOR", "AGENTFLOW_AGENT", "AGENTFLOW_ENTITY",
                 "ANTIGRAVITY_CLI_PATH", "OPENCODE_API_KEY",
                 "AGENTFLOW_MAILBOX_HUB", "AGENTFLOW_MAILBOX_TOKEN_FILE", "AGENTFLOW_MAILBOX_PROXY"):
        monkeypatch.delenv(name, raising=False)
    # The relay defaults on for any install with a [mailbox] block - a test that writes
    # one would otherwise open the real checkout's relay branch and fetch real remotes.
    # Relay tests set their own env/Branch; everyone else gets "off".
    monkeypatch.setenv("AGENTFLOW_MAILBOX_RELAY", "off")


@pytest.fixture(autouse=True)
def _no_install_protected(monkeypatch):
    """qconfig.PROTECTED_REPOS and merge_ready.PROTECTED are bound at import, so
    on a live install they already hold the real [repos].protected list before
    any test runs - the same leak the queue conftest's _isolated_install_config
    closes for that package. Rebind both to the scrubbed value (AGENTFLOW_CONFIG
    already names a missing file, so protected_repos() answers the empty set);
    a test needing protection patches merge_ready.PROTECTED or
    settings.protected itself."""
    try:
        from agentflow_loop import merge_ready
        from directive_queue_mcp import config as qconfig
    except ImportError:
        return
    monkeypatch.delenv("DQ_PROTECTED_REPOS", raising=False)
    scrubbed = qconfig.protected_repos()
    monkeypatch.setattr(qconfig, "PROTECTED_REPOS", scrubbed)
    monkeypatch.setattr(merge_ready, "PROTECTED", scrubbed)


@pytest.fixture(autouse=True)
def _isolated_devin_state(tmp_path, monkeypatch):
    """agentflow_loop.liveness reads devin_cli_mcp.config.LOGS_DIR and
    devin_cli_mcp.runs.all_records() (both bound once at import from
    DH_STATE_DIR/DH_RUNS_DIR/DH_LOGS_DIR) to find resume logs and run
    records. Unpatched, whichever test in this pytest process first imports
    devin_cli_mcp.config decides what every later loop test reads - on a
    machine with a real Devin harness installed this is REAL run history
    (2026-09-25: test_the_tick_still_blocks_its_own_dead_run passed in a
    full run, failed run alone - a real resume-log pair for this exact
    repo/file existed on disk and liveness._fresh misread its mtime as
    fresh against the test's fixed past `now`). Same isolation
    packages/devin/tests_devin/test_recover.py's own `state` fixture
    already gives that package - point every dir at this test's own
    tmp_path and reload so the module-level constants take the new env."""
    import importlib
    import sys
    base = tmp_path / "devin_state"
    for name, sub in (("DH_STATE_DIR", ""), ("DH_RUNS_DIR", "runs"),
                      ("DH_LOGS_DIR", "logs"), ("DH_PROMPTS_DIR", "prompts"),
                      ("DH_EXPORTS_DIR", "exports")):
        monkeypatch.setenv(name, str(base / sub) if sub else str(base))
    monkeypatch.setenv("DH_SESSIONS_DB", str(base / "none.db"))

    def _reload_loaded():
        """Reload only the devin_cli_mcp modules ALREADY in sys.modules. The
        reload exists to rebind import-time dir constants; a module nobody has
        imported yet reads this test's env the first time it does import, so
        forcing the import here just to reload it is the per-test cost this
        gate removes."""
        for name in ("devin_cli_mcp.config", "devin_cli_mcp.runs"):
            mod = sys.modules.get(name)
            if mod is None:
                continue
            # Best-effort restore: a test simulating POSIX can leave `Path`
            # unable to build LOCALAPPDATA on Windows, and one that removes
            # devin_cli_mcp from sys.modules leaves reload() without a parent
            # package. monkeypatch still reverts the env vars either way, and
            # the next test's setup reload puts the constants right.
            try:
                importlib.reload(mod)
            except Exception:                                             # noqa: BLE001
                pass

    _reload_loaded()
    yield
    _reload_loaded()


@pytest.fixture(autouse=True)
def _private_umask():
    """Files the tests write are private (0600), as a real install's token file is.
    collective_serve refuses a group/world-readable fastpath token on POSIX; under the
    usual 022 umask every token a test writes would be refused there. No effect on
    Windows, where the mode check is skipped. A test wanting a loose file chmods it."""
    old = os.umask(0o077)
    yield
    os.umask(old)


@pytest.fixture(autouse=True)
def _no_live_session_lease(monkeypatch):
    """`mailbox send` stamps a per-actor session lease under the install's state dir
    (session_identity). No test may write into a live install's state: default the
    lease dir to none; tests of the lease itself patch in their own tmp dir."""
    from agentflow_loop import mailbox_cli
    monkeypatch.setattr(mailbox_cli, "_session_state_dir", lambda: None)


@pytest.fixture(autouse=True)
def _no_live_cpu_sample(monkeypatch):
    """verify_workers.worker_decision samples the machine's real CPU load when a
    caller does not inject cpu_busy_pct - half a second of sleep and a number that
    changes with whatever the box is doing. Default it to "unknown" (no extra cap)
    so worker arithmetic tests are fast and deterministic; the tests of the
    live-load cap inject cpu_busy_pct themselves."""
    from agentflow_loop import verify_workers
    monkeypatch.setattr(verify_workers, "_sample_busy_pct", lambda: None)


@pytest.fixture(autouse=True)
def _outside_office_hours(monkeypatch):
    """The production worker/admission arithmetic reads the local wall clock;
    the suite must answer the same at 10:00 as at 20:00. Default every test to
    a fixed evening moment outside the team window. Tests of the window
    itself pass an explicit `now` or repatch this seam."""
    from datetime import datetime
    from agentflow_loop import office_hours
    monkeypatch.setattr(office_hours, "_local_now",
                        lambda: datetime(2026, 1, 5, 20, 0))


@pytest.fixture(autouse=True)
def _no_ambient_followups(monkeypatch):
    """pulse_steps.decisions._open_followups reads this checkout's real
    docs/FOLLOWUPS.md (config.REPO_ROOT, not settings.state_dir), so any open
    item committed on main leaks a "Follow-ups:" line into every
    decisions_text/decisions_pass call and breaks exact-output tests - the
    F1 red on main and both verify lanes, 2026-12-17. Hermetic default is an
    empty list; a test that wants followups patches the seam itself."""
    from agentflow_loop.pulse_steps import decisions as pulse_decisions
    monkeypatch.setattr(pulse_decisions, "_open_followups", lambda: [])


@functools.lru_cache(maxsize=None)
def _real_global_gitconfig():
    """The global git config file git would read under the REAL home, resolved
    once per worker before any test moves HOME: an explicit GIT_CONFIG_GLOBAL,
    else ~/.gitconfig, else $XDG_CONFIG_HOME/git/config (~/.config/git/config).
    None when the box has none - then git behaves as it would anyway."""
    explicit = os.environ.get("GIT_CONFIG_GLOBAL")
    if explicit:
        return explicit
    home = os.path.expanduser("~")
    xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
    for path in (os.path.join(home, ".gitconfig"), os.path.join(xdg, "git", "config")):
        if os.path.isfile(path):
            return path
    return None


@pytest.fixture(autouse=True)
def _no_live_budget_inputs(monkeypatch, tmp_path_factory):
    """spend.refresh() reads the box's REAL inputs when a test does not seed its
    own: ~/.claude/projects transcripts (claude.scan, ~350k jsonl lines on a busy
    box), ~/.openclaw, the Devin sessions.db under APPDATA (a multi-GB file on an
    active install) and a live Devin quota HTTP read when credentials exist. That
    made each refresh test 10-45 s and dependent on what the machine had done
    lately. Point HOME/APPDATA at a private empty dir and default the quota seam
    to "unavailable"; a test that wants real-shaped inputs seeds its own.

    The private home lives outside tmp_path (tests assert on tmp_path's
    contents), and the real global git config stays reachable through
    GIT_CONFIG_GLOBAL so code under test that commits/pushes keeps the box's
    identity - moving HOME must not change anything but the budget inputs."""
    from agentflow_loop import devin_meter
    gitconfig = _real_global_gitconfig()
    if gitconfig is not None:
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", gitconfig)
    home = tmp_path_factory.mktemp("home")
    for var in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
        monkeypatch.setenv(var, str(home))
    monkeypatch.setattr(devin_meter, "quota",
                        lambda b: {"available": False, "error": "offline in tests"})


def afshim_exe(folder):
    """Compiled afshim launcher for the e2e fake-agent CLIs, built once per
    folder from afshim.c beside this conftest. Skips when no C compiler exists
    or the build fails - a .cmd wrapper cannot carry the headless run's quoted
    args through cmd.exe's re-parse (main-red 2026-11-29)."""
    import shutil
    import subprocess
    from pathlib import Path

    built = Path(folder) / "_afshim_base.exe"
    if not built.exists():
        src = Path(__file__).with_name("afshim.c")
        cc = shutil.which("gcc") or shutil.which("clang")
        if cc is None:
            pytest.skip("no C compiler for the Windows CLI shim")
        proc = subprocess.run(
            [cc, "-O2", "-municode", "-o", str(built), str(src)],
            capture_output=True, text=True, timeout=120)
        if proc.returncode != 0 or not built.exists():
            pytest.skip(f"afshim build failed: {proc.stderr.strip()[:200]}")
    return built
