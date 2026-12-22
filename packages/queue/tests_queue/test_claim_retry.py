"""The dispatch claim's remote race: vocabulary, bounded retry, lease release.

Pinned from the 2026-10-04 Tower incident: a claim push that lost a plain
fetch-to-push race (the remote tip moved - another directive's status commit -
while the row itself still read Approved) stood down with the same
"claim lost to a peer" text as a real peer claim, kept its local lease for the
whole ttl, and fed the tick's run-failure counter - ~55 minutes of breaker for
a race the install won by default. The CAS now reports the race on its own
reason, _dispatch retries it bounded, and a stand-down frees the lease.
"""

import subprocess
from types import SimpleNamespace

import pytest

from directive_queue_mcp import (claim_retry, config, queue_block as qb, runner,
                                 service, store, worktree)
from tests_queue.conftest import run_git
from tests_queue.test_claims import (_committing, _info, _publish,
                                     _queued_approved)
from tests_queue.test_store import write_directive


# --- is_race / claim_with_retry: pure fakes, no sleeps, no git ---------------


def test_true_peer_claim_is_never_retried():
    calls, sleeps, catchups = [], [], []

    def claim():
        calls.append(1)
        return None, "claim lost to tower"

    state, err = claim_retry.claim_with_retry(
        claim, lambda: catchups.append(1) or True, sleep=sleeps.append)
    assert (state, err) == (None, "claim lost to tower")
    assert len(calls) == 1 and sleeps == [] and catchups == []

    # An unreadable remote ("a peer") is a real peer stand-down too: returned
    # unchanged, never retried.
    calls.clear()

    def claim_peer():
        calls.append(1)
        return None, "claim lost to a peer"

    state, err = claim_retry.claim_with_retry(
        claim_peer, lambda: catchups.append(1) or True, sleep=sleeps.append)
    assert (state, err) == (None, "claim lost to a peer")
    assert len(calls) == 1 and sleeps == [] and catchups == []


def test_race_then_win_dispatches():
    calls, sleeps, catchups = [], [], []
    won = SimpleNamespace(status="In progress")
    outcomes = iter([(None, claim_retry.RACE_REASON), (won, None)])

    def claim():
        calls.append(1)
        return next(outcomes)

    state, err = claim_retry.claim_with_retry(
        claim, lambda: catchups.append(1) or True, sleep=sleeps.append)
    assert state is won and err is None
    assert len(calls) == 2 and sleeps == [1.0] and len(catchups) == 1


def test_race_every_time_stands_down_with_the_accurate_reason():
    calls, sleeps, catchups = [], [], []

    def claim():
        calls.append(1)
        return None, claim_retry.RACE_REASON

    state, err = claim_retry.claim_with_retry(
        claim, lambda: catchups.append(1) or True, sleep=sleeps.append)
    assert state is None
    assert err == "claim push lost to a remote race after 2 retries"
    assert "a peer" not in err
    assert len(calls) == 1 + claim_retry.RACE_RETRIES
    assert sleeps == list(claim_retry.RACE_BACKOFF_S)
    assert len(catchups) == claim_retry.RACE_RETRIES


def test_catch_up_refused_stops_early():
    calls, sleeps, catchups = [], [], []

    def claim():
        calls.append(1)
        return None, claim_retry.RACE_REASON

    state, err = claim_retry.claim_with_retry(
        claim, lambda: catchups.append(1) or False, sleep=sleeps.append)
    assert state is None
    assert claim_retry.is_race(err)
    # The refused catch-up stopped the loop: no second claim attempt.
    assert len(calls) == 1 and len(catchups) == 1 and sleeps == [1.0]


def test_release_lease_never_raises():
    def boom():
        raise RuntimeError("endpoint exploded")

    claim_retry.release_lease("X.md", "agentflow-tick", release=boom)
    claim_retry.release_lease(
        "X.md", "agentflow-tick",
        release=lambda: {"unreachable": True, "error": "no route"})
    claim_retry.release_lease(
        "X.md", "agentflow-tick", release=lambda: {"status": 200, "body": {}})


# --- _claim_cas: a refused push on an unclaimed remote row is a race ---------


def test_claim_cas_reports_a_remote_race_when_the_tip_moved_but_nobody_claimed(
        repo, tmp_path, monkeypatch, capsys):
    """The 2026-10-04 Tower shape: the push loses a fetch-to-push race while the
    remote row still reads Approved - the tip moved, nobody claimed this one.
    Its own reason and its own stderr line, and the checkout unwinds as before."""
    _committing(monkeypatch, tmp_path)
    path = write_directive(repo, "# Shared\n\nBody.\n", name="Shared.md")
    _queued_approved(path, repo)
    _publish(repo)

    real_git = store.git

    def refusing_push(repo_root, *args, timeout=None):
        if args[:1] == ("push",):
            return subprocess.CompletedProcess(
                args, 1, stdout="", stderr="! [rejected] (non-fast-forward)\n")
        return real_git(repo_root, *args, timeout=timeout)

    monkeypatch.setattr(store, "git", refusing_push)
    head_before = run_git(repo, "rev-parse", "HEAD").strip()

    lost, err = service._claim_cas(
        _info(path, repo.name), repo, branch=None, base_commit=None,
        agent="devin-any", note="dispatched devin-any on tower in /wt",
        canon=None)

    assert lost is None
    assert err == claim_retry.RACE_REASON
    assert claim_retry.is_race(err)
    assert "claim push lost to a remote race" in capsys.readouterr().err
    assert run_git(repo, "rev-parse", "HEAD").strip() == head_before
    assert qb.parse(path.read_text(encoding="utf-8")).status == "Approved"
    # Cleanliness at the content level: on an autocrlf checkout the byte-restore
    # writes the file's LF bytes back where git's smudge would have written CRLF,
    # which `status --porcelain` reports as a phantom `M` with an empty diff.
    assert subprocess.run(
        ["git", "-C", str(repo), "diff", "--quiet", "HEAD"],
        capture_output=True).returncode == 0


@pytest.mark.parametrize("stderr", [
    # A pre-receive hook decline: the fetch still works and the row still
    # reads Approved, but no tip moved - every retry refuses the same way.
    "remote: policy: status writes are not allowed on main\n"
    " ! [remote rejected] main -> main (pre-receive hook declined)\n"
    "error: failed to push some refs to 'origin'\n",
    # A refusal with no git ref-line markers at all (e.g. a transport-side
    # decline): likewise not a tip move.
    "error: failed to push some refs to 'origin'\n",
])
def test_claim_cas_treats_a_remote_side_refusal_as_a_peer_not_a_race(
        repo, tmp_path, monkeypatch, stderr):
    """Only a tip move is a race. A refused push whose stderr carries none of
    the 'rejected / non-fast-forward / fetch first' markers - a pre-receive
    hook decline, a protected branch - must keep the normal refusal path:
    'a peer' (no winner can be named), never retried, and counted toward the
    tick's breaker instead of looping every pass forever."""
    _committing(monkeypatch, tmp_path)
    path = write_directive(repo, "# Shared\n\nBody.\n", name="Shared.md")
    _queued_approved(path, repo)
    _publish(repo)

    real_git = store.git

    def hook_declined(repo_root, *args, timeout=None):
        if args[:1] == ("push",):
            return subprocess.CompletedProcess(
                args, 1, stdout="", stderr=stderr)
        return real_git(repo_root, *args, timeout=timeout)

    monkeypatch.setattr(store, "git", hook_declined)
    head_before = run_git(repo, "rev-parse", "HEAD").strip()

    lost, err = service._claim_cas(
        _info(path, repo.name), repo, branch=None, base_commit=None,
        agent="devin-any", note="dispatched devin-any on tower in /wt",
        canon=None)

    assert lost is None
    assert err == "claim lost to a peer"
    assert not claim_retry.is_race(err)
    # The unwinding is unchanged: HEAD back, the row Approved again.
    assert run_git(repo, "rev-parse", "HEAD").strip() == head_before
    assert qb.parse(path.read_text(encoding="utf-8")).status == "Approved"


def test_tip_move_refusal_needs_a_tip_move_marker():
    for stderr in ("! [rejected] main -> main (non-fast-forward)\n",
                   "! [rejected] main -> main (fetch first)\n",
                   "error: failed to push some refs\n"
                   "hint: Updates were rejected because the tip of your "
                   "current branch is behind\n"):
        assert claim_retry.tip_move_refusal(stderr)
    for stderr in ("! [remote rejected] main -> main "
                   "(pre-receive hook declined)\n",
                   "error: failed to push some refs to 'origin'\n",
                   "", None):
        assert not claim_retry.tip_move_refusal(stderr)


def test_claim_cas_still_says_a_peer_when_the_remote_cannot_be_read(
        repo, tmp_path, monkeypatch):
    """Nothing proves a race when the remote will not even fetch: conservative
    'a peer', exactly the stand-down the existing claim tests pin."""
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

    lost, err = service._claim_cas(
        _info(path, repo.name), repo, branch=None, base_commit=None,
        agent="devin-any", note="dispatched devin-any on tower in /wt",
        canon=None)

    assert lost is None
    assert err == "claim lost to a peer"
    assert not claim_retry.is_race(err)


# --- _claim_cas: a timed-out push asks the remote what actually landed -------


def test_claim_cas_treats_a_landed_push_that_timed_out_as_a_win(
        repo, tmp_path, monkeypatch):
    """The kill lands after the push already succeeded (the hook finished, the
    ref moved, the client died reading the answer): the remote tip carries the
    claim commit, which is the same win a returncode 0 reports - the row
    claims, it does not stand down."""
    _committing(monkeypatch, tmp_path)
    path = write_directive(repo, "# Shared\n\nBody.\n", name="Shared.md")
    _queued_approved(path, repo)
    _publish(repo)

    real_git = store.git

    def landed_then_killed(repo_root, *args, timeout=None):
        if args[:1] == ("push",):
            real_git(repo_root, *args, timeout=timeout)
            raise subprocess.TimeoutExpired(args, timeout or 0)
        return real_git(repo_root, *args, timeout=timeout)

    monkeypatch.setattr(store, "git", landed_then_killed)

    state, err = service._claim_cas(
        _info(path, repo.name), repo, branch="directive/demorepo-shared",
        base_commit=None, agent="devin-any",
        note="dispatched devin-any on tower in /wt", canon=None)

    assert err is None
    assert state.status == "In progress"
    remote = qb.parse(run_git(repo, "show", "origin/main:docs/directives/Shared.md"))
    assert remote.status == "In progress"


def test_claim_cas_retries_a_timeout_that_never_landed_as_a_race(
        repo, tmp_path, monkeypatch):
    """The Svc_Dashboard shape (2026-10-12): the pre-push suite outlived the
    claim push's budget, the commit never reached the remote, and the remote
    row still reads unclaimed - a race _dispatch may re-offer, never a lost
    claim and never a stranded In progress: the checkout unwound to Approved."""
    _committing(monkeypatch, tmp_path)
    path = write_directive(repo, "# Shared\n\nBody.\n", name="Shared.md")
    _queued_approved(path, repo)
    _publish(repo)

    real_git = store.git

    def timed_out_push(repo_root, *args, timeout=None):
        if args[:1] == ("push",):
            raise subprocess.TimeoutExpired(args, timeout or 0)
        return real_git(repo_root, *args, timeout=timeout)

    monkeypatch.setattr(store, "git", timed_out_push)
    head_before = run_git(repo, "rev-parse", "HEAD").strip()

    lost, err = service._claim_cas(
        _info(path, repo.name), repo, branch=None, base_commit=None,
        agent="devin-any", note="dispatched devin-any on tower in /wt",
        canon=None)

    assert lost is None
    assert claim_retry.is_race(err)
    assert "claim push timed out" in err
    assert run_git(repo, "rev-parse", "HEAD").strip() == head_before
    assert qb.parse(path.read_text(encoding="utf-8")).status == "Approved"


def test_claim_cas_reports_an_unverifiable_timeout_without_a_peer(
        repo, tmp_path, monkeypatch):
    """A timed-out push whose remote will not even fetch resolves to nothing -
    not a win, not a race, not a peer the log can name. The commit unwinds and
    the honest 'could not be verified' stands down; the row never reads
    In progress."""
    _committing(monkeypatch, tmp_path)
    path = write_directive(repo, "# Shared\n\nBody.\n", name="Shared.md")
    _queued_approved(path, repo)
    _publish(repo)

    real_git = store.git

    def timed_out(repo_root, *args, timeout=None):
        if args[:1] == ("push",):
            raise subprocess.TimeoutExpired(args, timeout or 0)
        if args[:1] == ("fetch",):
            return subprocess.CompletedProcess(args, 1, stdout="", stderr="offline")
        return real_git(repo_root, *args, timeout=timeout)

    monkeypatch.setattr(store, "git", timed_out)
    head_before = run_git(repo, "rev-parse", "HEAD").strip()

    lost, err = service._claim_cas(
        _info(path, repo.name), repo, branch=None, base_commit=None,
        agent="devin-any", note="dispatched devin-any on tower in /wt",
        canon=None)

    assert lost is None
    assert err == ("claim push timed out and the remote could not be "
                   "verified - the row stays unclaimed")
    assert not claim_retry.is_race(err)
    assert run_git(repo, "rev-parse", "HEAD").strip() == head_before
    assert qb.parse(path.read_text(encoding="utf-8")).status == "Approved"


# --- _dispatch: the retry runs, then the lease is freed on stand-down --------


def test_a_raced_claim_retries_then_stands_down_and_releases_the_lease(
        repo, tmp_path, monkeypatch):
    """_dispatch level: every _claim_cas attempt losing the same remote race runs
    the bounded retry (catch_up through the real fetch + ff-only on the fixture
    origin; no wait through the loop's sleep seam), then stands down Approved
    and frees the same-install lease so the next tick retries the row."""
    monkeypatch.setattr(config, "WORKSPACE_ROOT", repo.parent)
    monkeypatch.setattr(config, "WORKTREES_ROOT", tmp_path / "wt")
    monkeypatch.setattr(config, "DISPATCH_LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset())
    monkeypatch.setattr(config, "canonical_remote_name",
                        lambda *a, **k: "origin")
    monkeypatch.setattr(runner, "resolve_cli", lambda agent: f"C:/bin/{agent}.exe")
    monkeypatch.setattr(worktree, "create_worktree",
                        lambda *a, **k: pytest.fail("worktree created for a lost claim"))
    monkeypatch.setattr(runner, "launch",
                        lambda *a, **k: pytest.fail("launched for a lost claim"))
    attempts = []
    monkeypatch.setattr(service, "_claim_cas",
                        lambda *a, **k: attempts.append(1)
                        or (None, claim_retry.RACE_REASON))
    released = []
    monkeypatch.setattr(claim_retry, "release_lease",
                        lambda name, actor, **kw: released.append((name, actor)))
    real_retry = claim_retry.claim_with_retry
    monkeypatch.setattr(
        claim_retry, "claim_with_retry",
        lambda claim, catch_up, **kw:
            real_retry(claim, catch_up, sleep=lambda s: None, **kw))
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# Phase 1\n\n" + qb.render(
        qb.QueueState("Approved", "devin")) + "\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "directive")
    run_git(repo, "push", "-q", "origin", "main")   # the claim check reads origin

    out = service.redispatch("DemoRepo", "Phase_1_Directive.md",
                             actor="agentflow-tick")

    assert out["error"].startswith("claim push lost to a remote race")
    # Still Approved locally (and on the remote): never reported In progress.
    assert out["status"] == "Approved"
    assert len(attempts) == 1 + claim_retry.RACE_RETRIES
    assert released == [("Phase_1_Directive.md", "agentflow-tick")]
    assert qb.parse(path.read_text(encoding="utf-8")).status == "Approved"


def _dispatch_setup(repo, tmp_path, monkeypatch):
    """The _dispatch seams the lease-release tests share: config pointed at
    the fixture repo, never a worktree or a launch for a claim that did not
    land. Returns the directive path the fixture wrote."""
    monkeypatch.setattr(config, "WORKSPACE_ROOT", repo.parent)
    monkeypatch.setattr(config, "WORKTREES_ROOT", tmp_path / "wt")
    monkeypatch.setattr(config, "DISPATCH_LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset())
    monkeypatch.setattr(runner, "resolve_cli", lambda agent: f"C:/bin/{agent}.exe")
    monkeypatch.setattr(worktree, "create_worktree",
                        lambda *a, **k: pytest.fail("worktree created for a lost claim"))
    monkeypatch.setattr(runner, "launch",
                        lambda *a, **k: pytest.fail("launched for a lost claim"))
    path = repo / "docs" / "directives" / "Phase_1_Directive.md"
    path.write_text("# Phase 1\n\n" + qb.render(
        qb.QueueState("Approved", "devin")) + "\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "directive")
    run_git(repo, "push", "-q", "origin", "main")   # the claim check reads origin
    return path


def test_a_peer_loss_releases_the_lease_and_never_retries(
        repo, tmp_path, monkeypatch):
    """A real peer stand-down is not a race: one claim attempt, no catch-up,
    no retry - and the same-install lease is still freed so the next tick
    re-reads the row rather than waiting out its ttl."""
    _dispatch_setup(repo, tmp_path, monkeypatch)
    attempts = []
    monkeypatch.setattr(service, "_claim_cas",
                        lambda *a, **k: attempts.append(1)
                        or (None, "claim lost to tower"))
    released = []
    monkeypatch.setattr(claim_retry, "release_lease",
                        lambda name, actor, **kw: released.append((name, actor)))

    out = service.redispatch("DemoRepo", "Phase_1_Directive.md",
                             actor="agentflow-tick")

    assert out["error"] == "claim lost to tower"
    assert out["status"] == "In progress"   # the peer's claim, not ours
    assert len(attempts) == 1
    assert released == [("Phase_1_Directive.md", "agentflow-tick")]


def test_an_exception_inside_the_claim_still_releases_the_lease(
        repo, tmp_path, monkeypatch):
    """A QueueLock timeout (or anything else) escaping the claim attempt used
    to skip the release entirely - the lease then sat for its whole 300 s ttl
    with the row unclaimable. The release is a finally now: it runs on the way
    out with the exception."""
    _dispatch_setup(repo, tmp_path, monkeypatch)

    def lock_timeout(*a, **k):
        raise TimeoutError("queue lock still held past 30s")

    monkeypatch.setattr(service, "_claim_cas", lock_timeout)
    released = []
    monkeypatch.setattr(claim_retry, "release_lease",
                        lambda name, actor, **kw: released.append((name, actor)))

    with pytest.raises(TimeoutError, match="queue lock"):
        service.redispatch("DemoRepo", "Phase_1_Directive.md",
                           actor="agentflow-tick")

    assert released == [("Phase_1_Directive.md", "agentflow-tick")]


def test_repeated_claim_push_timeouts_stay_bounded_and_fail_closed(
        repo, tmp_path, monkeypatch):
    """A pre-push suite that outlives CLAIM_PUSH_TIMEOUT on every attempt must
    not loop: exactly 1 + RACE_RETRIES pushes run, each unwound, and the claim
    stands down with the race reason - never In progress, never a launch."""
    _committing(monkeypatch, tmp_path)
    path = write_directive(repo, "# Shared\n\nBody.\n", name="Shared.md")
    _queued_approved(path, repo)
    _publish(repo)

    real_git = store.git
    pushes, limits = [], []

    def timed_out_push(repo_root, *args, timeout=None):
        if args[:1] == ("push",):
            pushes.append(1)
            limits.append(timeout)
            raise subprocess.TimeoutExpired(args, timeout or 0)
        return real_git(repo_root, *args, timeout=timeout)

    monkeypatch.setattr(store, "git", timed_out_push)
    head_before = run_git(repo, "rev-parse", "HEAD").strip()
    sleeps = []

    state, err = claim_retry.claim_with_retry(
        lambda: service._claim_cas(
            _info(path, repo.name), repo, branch=None, base_commit=None,
            agent="devin-any", note="dispatched devin-any on tower in /wt",
            canon=None),
        lambda: True, sleep=sleeps.append)

    assert state is None
    assert err == f"{claim_retry.RACE_REASON} after {claim_retry.RACE_RETRIES} retries"
    assert len(pushes) == 1 + claim_retry.RACE_RETRIES
    assert set(limits) == {store.CLAIM_PUSH_TIMEOUT}
    assert len(sleeps) == claim_retry.RACE_RETRIES
    assert run_git(repo, "rev-parse", "HEAD").strip() == head_before
    assert qb.parse(path.read_text(encoding="utf-8")).status == "Approved"


def test_claim_lock_budget_is_derived_from_the_push_timeout():
    """One claim hold = fetch + push + verify-fetch; it must fit the hang line
    with margin, and the push timeout stays well under a waiter's budget."""
    one_hold = 2 * store.FETCH_TIMEOUT + store.CLAIM_PUSH_TIMEOUT
    assert store.LOCK_MAX_HOLD == 2 * one_hold
    assert store.CLAIM_PUSH_TIMEOUT <= 75
    assert store.CLAIM_PUSH_TIMEOUT < store.LOCK_TIMEOUT
