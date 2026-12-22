import functools
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from directive_queue_mcp import config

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


@pytest.fixture(autouse=True)
def _no_real_admission_gate(monkeypatch):
    """The admission gate probes the real install — settings, live RAM/CPU,
    budget state. Hermetic tests must not hold for the state of the box they
    happen to run on, so service._dispatch sees a gate that always admits.
    The gate itself is unit-tested with its own seams in test_admission."""
    from directive_queue_mcp import service
    monkeypatch.setattr(service, "admission",
                        SimpleNamespace(hold=lambda agent, repo=None, **kw: None))


@pytest.fixture(autouse=True)
def _no_directive_lint_gate(monkeypatch):
    """The directive-lint gate (service._lint_error) lints the fixture
    directive's own text on every approve — and these fixtures are minimal on
    purpose (`# Phase 1`, no Verification section), so ~100 approve() tests
    would fail on lint errors that have nothing to do with what they test.
    Stubbed the same way _no_real_admission_gate stubs the admission gate; the
    gate itself is exercised by the dedicated tests in test_service.py, which
    restore the real function."""
    from directive_queue_mcp import service
    monkeypatch.setattr(service, "_lint_error", lambda info, state: None)


@pytest.fixture(autouse=True)
def _no_exitwatch_spawn(monkeypatch, request):
    """service._dispatch and nudge spawn a detached exit watcher on every live
    pid (exitwatch.spawn); fixture dispatches launch fake processes a real
    watcher would sit on - or die instantly against and write a stray
    .exit.json beside the fixture log. Stub the spawn like the admission and
    lint gates - except inside test_exitwatch, which tests the real function."""
    if request.node.path.name == "test_exitwatch.py":
        return
    from directive_queue_mcp import exitwatch
    monkeypatch.setattr(exitwatch, "spawn", lambda *a, **kw: False)


@pytest.fixture(autouse=True)
def _no_spawn_check_wait(monkeypatch):
    """service._dispatch sleeps runner.SPAWN_CHECK_SECONDS (3s of wall clock)
    after every launch so an instantly-dead CLI surfaces as Blocked instead of
    a zombie In progress. Under the launch fakes a poll() answers immediately
    either way, so every faked dispatch paid the sleep for nothing - ~150
    dispatch-path tests x 3s was the single biggest slice of suite time.
    A test needing the real window sets its own on top of this."""
    from directive_queue_mcp import runner
    monkeypatch.setattr(runner, "SPAWN_CHECK_SECONDS", 0)


@pytest.fixture(autouse=True)
def _no_real_silver_export(monkeypatch):
    """_dispatch retrieves silver-row lessons for free-lane/SWE-2 dispatches by
    reading <state_dir>/evals/silver.jsonl - on a real install that file exists
    and a fixture dispatch would pull live attempt history into its prompt.
    Stub the retrieval like the admission/lint gates above; the feature's own
    tests patch their own spy on top of this."""
    try:
        from agentflow_loop import lessons
    except ImportError:
        return
    monkeypatch.setattr(lessons, "lessons_for", lambda *a, **kw: "")


@pytest.fixture(autouse=True)
def _outside_office_hours(monkeypatch):
    """Dispatched self-check workers ride verify_workers' busy-hours ceiling,
    which reads the local wall clock in production. Queue tests must not answer
    `-n 4` at 20:00 and `-n 2` at 10:00, so default them outside the window;
    busy-hours behavior itself is pinned in the loop tests with explicit
    `now` values."""
    from datetime import datetime
    try:
        from agentflow_loop import office_hours
    except ImportError:
        return
    monkeypatch.setattr(office_hours, "_local_now",
                        lambda: datetime(2026, 1, 5, 20, 0))


@pytest.fixture(autouse=True)
def _no_dispatch_environment(monkeypatch):
    """A dispatched run inherits the live install's environment (AGENTFLOW_CONFIG,
    DQ_ACTOR, AGENTFLOW_DISPATCHED) plus the spawn's identity (AGENTFLOW_AGENT_ID and
    friends, AGENTFLOW_AGENT, the mailbox pair). The queue's own tests must be
    hermetic: the install's [queue] flags (commit_status, delegate), actor and agent
    id would otherwise leak into every service call and mailbox read. Tests that
    need these set their own via monkeypatch."""
    # AGENTFLOW_CONFIG: the shared isolation fixtures point it at a missing file; no delenv.
    for name in ("DQ_ACTOR", "AGENTFLOW_DISPATCHED",
                 "AGENTFLOW_AGENT_ID", "AGENTFLOW_PARENT_ID", "AGENTFLOW_WORK_ID",
                 "AGENTFLOW_ACTOR", "AGENTFLOW_AGENT",
                 "AGENTFLOW_MAILBOX_HUB", "AGENTFLOW_MAILBOX_TOKEN_FILE", "AGENTFLOW_MAILBOX_PROXY"):
        monkeypatch.delenv(name, raising=False)
    # The relay defaults on for any install with a [mailbox] block - a test that writes
    # one would otherwise open the real checkout's relay branch and fetch real remotes.
    # Relay tests set their own env/Branch; everyone else gets "off".
    monkeypatch.setenv("AGENTFLOW_MAILBOX_RELAY", "off")


@pytest.fixture(autouse=True)
def _private_umask():
    """Files the tests write are private (0600), as a real install's token file is.
    relay.token_from_file refuses a group/world-readable token on POSIX; under the
    usual 022 umask every token a test writes would be refused there. No effect on
    Windows, where the mode check is skipped. A test wanting a loose file chmods it."""
    old = os.umask(0o077)
    yield
    os.umask(old)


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


def run_git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.com", *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


@pytest.fixture(autouse=True)
def _isolated_install_config(monkeypatch, tmp_path):
    """The real install's agentflow.toml must never leak into a test.

    config.commit_status_enabled() and config.delegate_enabled() read
    AGENTFLOW_CONFIG per call; on a machine where the install config sets
    [queue] commit_status = true, every status write in a test commits on
    main - which moved it ahead of the worktree branch a test had just cut.
    Tests that exercise those flags set the env var themselves.

    The env scrub alone is not enough: the constants bound at import
    (INSTALL_NAME, PROTECTED_REPOS, DISPATCH_LOG_DIR) already hold the real
    install's values by the time a test runs, and the env knobs feeding the
    per-call readers (DEVIN_CLI_PATH, DISPATCH_LOG_DIR, DQ_CLAUDE_CLI,
    DQ_OPENCLAW_CLI, DQ_PROTECTED_REPOS) are set by the install too - a real
    DISPATCH_LOG_DIR env var on the Tower pointed unpatched tests at live
    state. Rebinding the constants to the unconfigured values puts every test
    on the same footing as a machine with no agentflow.toml; tests patch
    their own on top."""
    # AGENTFLOW_CONFIG: the shared isolation fixtures point it at a missing file; no delenv.
    for name in ("DEVIN_CLI_PATH", "ANTIGRAVITY_CLI_PATH", "DISPATCH_LOG_DIR",
                 "DQ_CLAUDE_CLI", "DQ_OPENCLAW_CLI", "DQ_PROTECTED_REPOS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "INSTALL_NAME", config.install_name())
    monkeypatch.setattr(config, "PROTECTED_REPOS", config.protected_repos())
    monkeypatch.setattr(config, "DISPATCH_LOG_DIR", tmp_path / "dispatch_logs")


@pytest.fixture(autouse=True)
def _isolated_workspace_root(monkeypatch, tmp_path):
    """config.WORKSPACE_ROOT is bound at import, and falls back to the install's
    [install].workspace from AGENTFLOW_CONFIG - before the scrub above runs. Point it
    (and WORKTREES_ROOT) under tmp_path so no test ever scans a developer's real
    workspace. Not created: an absent root scans as empty. Tests patch their own on top."""
    monkeypatch.setattr(config, "WORKSPACE_ROOT", tmp_path / "workspace_root")
    monkeypatch.setattr(config, "WORKTREES_ROOT", tmp_path / "workspace_root" / ".worktrees")


@pytest.fixture(scope="session")
def _repo_template(tmp_path_factory) -> Path:
    """The `repo` fixture's fixture: one built repo + bare origin per pytest
    session - and per xdist worker, since each worker's basetemp is already its
    own tree, so this is worker-safe by construction. Building it once and
    copying per test replaces ~7 real `git` subprocess spawns per test (Windows
    spawn cost was tests_queue's dominant fixture time)."""
    base = tmp_path_factory.mktemp("repo-template")
    root = base / "ws" / "DemoRepo"
    (root / "docs" / "directives").mkdir(parents=True)
    run_git(base, "init", "-q", "-b", "main", str(root))
    (root / "README.md").write_text("demo\n", encoding="utf-8")
    run_git(root, "add", ".")
    run_git(root, "commit", "-q", "-m", "init")
    bare = base / "origin.git"
    run_git(base, "init", "-q", "--bare", "-b", "main", str(bare))
    run_git(root, "remote", "add", "origin", str(bare))
    run_git(root, "push", "-q", "-u", "origin", "main")
    return base


@pytest.fixture
def repo(tmp_path: Path, _repo_template: Path) -> Path:
    """A copy of the session template. The contract is unchanged: same layout,
    same commits, and a real bare `origin` the dispatch claim check can fetch
    and read - the bare is copied too (`file://` fetch against a copied bare
    works) and the remote is re-pointed at the per-test copy, so pushes from
    two tests never share an origin."""
    root = tmp_path / "ws" / "DemoRepo"
    root.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(_repo_template / "ws" / "DemoRepo", root)
    shutil.copytree(_repo_template / "origin.git", tmp_path / "origin.git")
    run_git(root, "remote", "set-url", "origin", str(tmp_path / "origin.git"))
    return root


@pytest.fixture(autouse=True)
def _fresh_scan_memo():
    """scan_memo's memo is process-global - a scan one test cached must never
    answer a neighbour test's patched scan_workspace or its tmp workspace."""
    from directive_queue_mcp import scan_memo
    scan_memo.invalidate()


@pytest.fixture(autouse=True)
def _no_session_stamp(monkeypatch, request):
    """mailbox_send stamps outgoing mail with the live session (derive reads the real process
    tree and writes a lease under the install's state dir). Hermetic tests send the text
    unchanged; test_mailbox_stamp_mcp.py tests the real stamp with its own seams."""
    if request.node.path.name == "test_mailbox_stamp_mcp.py":
        return
    from agentflow_loop import session_stamp
    monkeypatch.setattr(session_stamp, "stamped",
                        lambda agent, block, text, **kw: text)


@pytest.fixture(autouse=True)
def _no_live_cpu_sample(monkeypatch):
    """verify_workers.worker_decision samples the box's real CPU load unless a
    caller injects it - a slow, host-dependent number. Dispatch-env tests that
    steer worker_count get "unknown" (no extra cap) instead."""
    try:
        from agentflow_loop import verify_workers
    except ImportError:
        return
    monkeypatch.setattr(verify_workers, "_sample_busy_pct", lambda: None)
