"""Pipeline-v2 D2: the atomic cross-install dispatch claim (_claim_cas),
the capability-pool assignee aliases, and the pure claim_order ranking.

The race pinned here is the 2026-09-27 double dispatch: two installs both saw
the same Approved row and both launched, because the status write only
happened after the worktree existed and was never a compare-and-swap. The
CAS's arbiter is the canonical remote's tip - a plain fast-forward-only push -
so the loser is the install whose push is refused, and it unwinds to Approved
with no worktree and no process.
"""

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from directive_queue_mcp import (claim_order, config, queue_block as qb, runner,
                                 service, store, worktree)
from tests_queue.conftest import run_git
from tests_queue.test_commit_status import configure
from tests_queue.test_push_integrate import _clone_origin
from tests_queue.test_store import NOW, write_directive


def _info(path: Path, repo_name: str) -> SimpleNamespace:
    """The attributes _claim_cas reads off a scanner.DirectiveInfo."""
    from directive_queue_mcp import scanner
    return SimpleNamespace(path=path, repo=repo_name,
                           queue_name=scanner.queue_name(path))


def _queued_approved(path: Path, repo: Path, agent: str = "devin-any") -> None:
    store.update_status(path, repo, "Queued", None, "robert-claude",
                        assigned_to=agent, now=NOW)
    store.update_status(path, repo, "Approved", "Queued", "robert-claude", now=NOW)


def _publish(repo: Path) -> None:
    assert store.push_status(repo) is True
    store.clear_pending(repo)


def _committing(monkeypatch, tmp_path) -> None:
    sd = tmp_path / "state"
    configure(monkeypatch, tmp_path, f'[install]\nstate_dir = "{sd.as_posix()}"\n'
                                     "[queue]\ncommit_status = true\n")


# --- the claim CAS ----------------------------------------------------------


def test_claim_cas_commits_and_pushes_the_in_progress_write(repo, tmp_path, monkeypatch):
    _committing(monkeypatch, tmp_path)
    path = write_directive(repo, "# Shared\n\nBody.\n", name="Shared.md")
    _queued_approved(path, repo)
    _publish(repo)
    head_before = run_git(repo, "rev-parse", "HEAD").strip()

    state, err = service._claim_cas(
        _info(path, repo.name), repo, branch="directive/demorepo-shared",
        base_commit=None, agent="devin-any",
        note="dispatched devin-any on tower in /wt", canon=None)

    assert err is None
    assert state.status == "In progress"
    assert state.branch == "directive/demorepo-shared"
    assert run_git(repo, "rev-parse", "HEAD").strip() != head_before
    remote = qb.parse(run_git(repo, "show", "origin/main:docs/directives/Shared.md"))
    assert remote.status == "In progress"


def test_second_install_loses_the_claim_and_unwinds(repo, tmp_path, monkeypatch, capsys):
    """The double dispatch, pinned: peer clones while origin still reads
    Approved, this install's claim lands first, and the peer's own CAS push
    refuses non-fast-forward - so it unwinds and reports the winner."""
    _committing(monkeypatch, tmp_path)
    path = write_directive(repo, "# Shared\n\nBody.\n", name="Shared.md")
    _queued_approved(path, repo)
    _publish(repo)
    peer = _clone_origin(repo, tmp_path, "peer")        # sees the Approved row
    peer_path = peer / "docs" / "directives" / "Shared.md"

    won, err = service._claim_cas(
        _info(path, repo.name), repo, branch="directive/demorepo-shared",
        base_commit=None, agent="devin-any",
        note="dispatched devin-any on tower in /wt", canon=None)
    assert err is None and won.status == "In progress"

    peer_head = run_git(peer, "rev-parse", "HEAD").strip()
    lost, err = service._claim_cas(
        _info(peer_path, repo.name), peer, branch="directive/demorepo-shared",
        base_commit=None, agent="devin-any",
        note="dispatched devin-any on laptop in /wt2", canon=None)

    assert lost is None
    assert err == "claim lost to tower"
    assert "claim lost to tower" in capsys.readouterr().err
    # The loser's checkout unwound: HEAD back, the row reads Approved again,
    # and nothing is left dirty for the next pass to trip over.
    assert run_git(peer, "rev-parse", "HEAD").strip() == peer_head
    assert qb.parse(peer_path.read_text(encoding="utf-8")).status == "Approved"
    assert run_git(peer, "status", "--porcelain").strip() == ""


def test_claim_cas_reports_a_lost_claim_when_the_remote_cannot_be_read(
        repo, tmp_path, monkeypatch, capsys):
    """A refused push whose remote will not even fetch is still a stand-down:
    'a peer' is the honest owner when no winner can be named."""
    _committing(monkeypatch, tmp_path)
    path = write_directive(repo, "# Shared\n\nBody.\n", name="Shared.md")
    _queued_approved(path, repo)
    _publish(repo)

    real_git = store.git

    def refusing_git(repo_root, *args, timeout=None):
        if args[:1] in (("push",), ("fetch",)):
            return subprocess.CompletedProcess(
                args, 1, stdout="", stderr="! [rejected] (non-fast-forward)\n")
        return real_git(repo_root, *args, timeout=timeout)

    monkeypatch.setattr(store, "git", refusing_git)
    peer_head = run_git(repo, "rev-parse", "HEAD").strip()

    lost, err = service._claim_cas(
        _info(path, repo.name), repo, branch=None, base_commit=None,
        agent="devin-any", note="dispatched devin-any on tower in /wt",
        canon=None)

    assert lost is None
    assert err == "claim lost to a peer"
    assert "claim lost to a peer" in capsys.readouterr().err
    assert run_git(repo, "rev-parse", "HEAD").strip() == peer_head
    assert qb.parse(path.read_text(encoding="utf-8")).status == "Approved"


def test_claim_cas_commits_and_pushes_on_a_declared_dev_base(repo, tmp_path, monkeypatch):
    """The dev-convention end of the claim: the checkout sits on `dev` (the
    queue's home, declared `Base branch | dev`), so the claim commit lands on
    dev and verifies against origin/dev - not refused by commit_file's
    main/master-only guard and not measured on origin/HEAD's `main`
    (ExampleMCP, 2026-10-11)."""
    _committing(monkeypatch, tmp_path)
    run_git(repo, "checkout", "-q", "-b", "dev")
    path = write_directive(repo, "# Shared\n\nBody.\n", name="Shared.md")
    store.update_status(path, repo, "Queued", None, "robert-claude",
                        assigned_to="devin-any", base_branch="dev", now=NOW)
    store.update_status(path, repo, "Approved", "Queued", "robert-claude", now=NOW)
    _publish(repo)

    state, err = service._claim_cas(
        _info(path, repo.name), repo, branch="directive/demorepo-shared",
        base_commit=None, agent="devin-any",
        note="dispatched devin-any on tower in /wt", canon=None)

    assert err is None
    assert state.status == "In progress"
    remote = qb.parse(run_git(repo, "show", "origin/dev:docs/directives/Shared.md"))
    assert remote.status == "In progress"


def test_claim_cas_is_local_only_when_commits_are_disabled(repo, tmp_path, monkeypatch):
    """[queue] commit_status off: there is nothing to push, so the write is the
    local-only one the code made before the CAS existed - no race to lose."""
    _committing(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "commit_status_enabled", lambda env=None: False)
    path = write_directive(repo, "# Shared\n\nBody.\n", name="Shared.md")
    _queued_approved(path, repo)

    state, err = service._claim_cas(
        _info(path, repo.name), repo, branch=None, base_commit=None,
        agent="devin-any", note="dispatched", canon=None)

    assert err is None
    assert state.status == "In progress"
    assert qb.parse(path.read_text(encoding="utf-8")).status == "In progress"


def test_claim_cas_refuses_when_the_row_moved(repo, tmp_path, monkeypatch):
    """The optimistic expected-status check still applies inside the CAS: a
    row no longer Approved locally never gets a claim commit at all."""
    _committing(monkeypatch, tmp_path)
    path = write_directive(repo, "# Shared\n\nBody.\n", name="Shared.md")
    _queued_approved(path, repo)
    store.update_status(path, repo, "In progress", "Approved", "dispatcher", now=NOW)

    lost, err = service._claim_cas(
        _info(path, repo.name), repo, branch=None, base_commit=None,
        agent="devin-any", note="dispatched", canon=None)

    assert lost is None
    assert "status changed since you read it" in err


def test_a_lost_claim_never_reaches_the_worktree_or_launch(repo, tmp_path, monkeypatch):
    """The ordering, at _dispatch's level: a _claim_cas loss returns before the
    worktree exists - no worktree call, no command build, no launch - and the
    row keeps reading Approved with the remote's status reported."""
    monkeypatch.setattr(config, "WORKSPACE_ROOT", repo.parent)
    monkeypatch.setattr(config, "WORKTREES_ROOT", tmp_path / "wt")
    monkeypatch.setattr(config, "DISPATCH_LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset())
    monkeypatch.setattr(runner, "resolve_cli", lambda agent: f"C:/bin/{agent}.exe")
    monkeypatch.setattr(worktree, "create_worktree",
                        lambda *a, **k: pytest.fail("worktree created for a lost claim"))
    monkeypatch.setattr(runner, "launch",
                        lambda *a, **k: pytest.fail("launched for a lost claim"))
    monkeypatch.setattr(service, "_claim_cas",
                        lambda *a, **k: (None, "claim lost to tower"))
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# Phase 1\n\n" + qb.render(
        qb.QueueState("Approved", "devin")) + "\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "directive")
    run_git(repo, "push", "-q", "origin", "main")   # the claim check reads origin

    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="agentflow-tick")

    assert out["error"] == "claim lost to tower"
    assert out["status"] == "In progress"
    assert qb.parse(path.read_text(encoding="utf-8")).status == "Approved"


# --- QueueLock.try_acquire + same-thread reentrancy -------------------------


def test_try_acquire_refuses_a_live_holder(repo):
    lock = store.QueueLock(repo, timeout=5)
    lock.acquire()
    try:
        contender = store.QueueLock(repo, timeout=5)
        assert contender.try_acquire() is False
        assert not contender._held
    finally:
        lock.release()
    assert not lock._path.exists()


def test_try_acquire_takes_over_a_stale_lock(repo):
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    lock = store.QueueLock(repo, timeout=5)
    lock._path.parent.mkdir(parents=True, exist_ok=True)
    lock._path.write_text(str(dead.pid), encoding="ascii")

    assert lock.try_acquire() is True
    try:
        assert lock._path.read_text(encoding="ascii").strip() == str(os.getpid())
    finally:
        lock.release()
    assert not lock._path.exists()


def test_queue_lock_reacquires_on_the_same_thread(repo):
    """The CAS holds the queue lock across update_status -> commit_status,
    which takes the identical lock - same-thread nesting must count, not wait
    out the timeout on a lock it already holds."""
    outer = store.QueueLock(repo, timeout=5)
    outer.acquire()
    try:
        inner = store.QueueLock(repo, timeout=0.5)
        inner.acquire()                # would deadlock to TimeoutError without reentrancy
        inner.release()
        assert outer._path.exists()    # depth 1 remains: the file is still ours
    finally:
        outer.release()
    assert not outer._path.exists()


# --- the pool aliases (3.B) -------------------------------------------------


def test_pool_names_are_assignees_and_family_members():
    for name in ("devin-any", "claude-review-any", "free-any", "antigravity-any"):
        assert name in qb.ASSIGNEES
    assert "devin-any" in runner.DEVIN_AGENTS
    assert "claude-review-any" in runner.CLAUDE_AGENTS
    assert "free-any" in runner.FREE_AGENTS
    # ANTIGRAVITY_AGENTS exists now (the antigravity directive landed its scoped
    # names), but the pool name is still not in it - antigravity-any stays
    # reserved in ASSIGNEES only, non-dispatchable (see the test below).
    assert "antigravity-any" not in runner.ANTIGRAVITY_AGENTS
    # A pool name is unscoped by construction: no second host-scoping map.
    assert not any(name.endswith("-any") for name in qb.HOST_SCOPED)


def test_devin_any_resolves_the_devin_cli(monkeypatch, tmp_path):
    devin_bin = tmp_path / "devin.exe"
    devin_bin.write_text("", encoding="utf-8")
    monkeypatch.setenv("DEVIN_CLI_PATH", str(devin_bin))
    assert runner.resolve_cli("devin-any") == runner.resolve_cli("devin")


def test_free_any_resolves_the_free_run_interpreter():
    assert runner.resolve_cli("free-any") == runner.resolve_cli("aider")


def test_claude_review_any_resolves_the_claude_cli(monkeypatch):
    monkeypatch.setattr(runner.shutil, "which", lambda name: f"/bin/{name}")
    assert runner.resolve_cli("claude-review-any") == runner.resolve_cli("claude")


def test_antigravity_any_is_reserved_but_not_dispatchable():
    with pytest.raises(runner.RunnerError, match="unknown agent"):
        runner.resolve_cli("antigravity-any")


# --- claim_order (3.C) ------------------------------------------------------


def _row(install: str, running=None, maximum=None) -> dict:
    return {"install": install,
            "capacity": {"agents_running": running, "agents_max": maximum}}


def test_claim_order_ranks_most_headroom_first():
    rows = [_row("laptop", running=2, maximum=3),      # headroom 1
            _row("tower", running=0, maximum=4)]       # headroom 4
    assert claim_order.claim_order(rows) == ["tower", "laptop"]


def test_claim_order_breaks_equal_headroom_alphabetically():
    rows = [_row("tower", running=0, maximum=2),
            _row("laptop", running=0, maximum=2)]
    assert claim_order.claim_order(rows) == ["laptop", "tower"]


def test_claim_order_puts_unmeasurable_rows_last():
    rows = [_row("aaa-mystery"),                       # no capacity at all
            _row("tower", running=0, maximum=1),
            _row("zzz-mystery", running=None, maximum=None)]
    assert claim_order.claim_order(rows) == ["tower", "aaa-mystery", "zzz-mystery"]


def test_claim_order_all_unmeasured_ties_alphabetically():
    rows = [_row("tower"), _row("laptop"), _row("cleanroom")]
    assert claim_order.claim_order(rows) == ["cleanroom", "laptop", "tower"]


def test_claim_order_empty_rows():
    assert claim_order.claim_order([]) == []


def test_lease_holder_is_the_inert_seam():
    assert claim_order.lease_holder({"install": "tower"}) is None
    assert claim_order.lease_holder({}) is None
