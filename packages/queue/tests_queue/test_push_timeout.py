"""Per-repo queue push timeouts ([queue.push_timeout_s], 2026-11-17).

Svc_Dashboard's pre-push hook runs its full suite (~130s), so every queue
status push died at PUSH_TIMEOUT's 15s kill - the row transitioned locally
while the remote stayed stale until someone pushed by hand (Phase 179
needed three manual interventions; the note is
docs/notes/2026-11-15-queue-push-timeout-prepush-suite.md). A repo now
declares a longer push budget in the install's agentflow.toml; unconfigured
repos keep the 15s stall detection.
"""

import subprocess

import pytest

from directive_queue_mcp import config, service, store
from tests_queue.conftest import run_git
from tests_queue.test_claims import (_committing, _info, _publish,
                                     _queued_approved)
from tests_queue.test_commit_status import configure, write_directive
from tests_queue.test_store import NOW


def _committed_pending(repo, tmp_path, monkeypatch, extra_toml=""):
    """A [queue] commit_status install with a Queued write committed and
    sitting on the pending list (Queued is not in PUSH_AT_ONCE)."""
    sd = tmp_path / "state"
    configure(monkeypatch, tmp_path,
              f'[install]\nstate_dir = "{sd.as_posix()}"\n'
              "[queue]\ncommit_status = true\n" + extra_toml)
    path = write_directive(repo)
    store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)
    return path


def _record_push_timeouts(monkeypatch):
    """The timeout each `git push` is called with, in order."""
    seen = []
    real_git = store.git

    def spy(repo_root, *args, timeout=None):
        if args[:1] == ("push",):
            seen.append(timeout)
        return real_git(repo_root, *args, timeout=timeout)

    monkeypatch.setattr(store, "git", spy)
    return seen


# --- config.push_timeout_s ---------------------------------------------------


def test_push_timeout_s_reads_the_repos_row(repo, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path,
              f'[queue.push_timeout_s]\n{repo.name} = 300\n')
    assert config.push_timeout_s(repo) == 300.0


def test_push_timeout_s_is_none_when_unconfigured(repo, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path, "[queue]\ncommit_status = true\n")
    assert config.push_timeout_s(repo) is None
    # No config at all (env={} is authoritative - the checkout's real toml
    # must not leak in) answers the same way.
    assert config.push_timeout_s(repo, env={}) is None


def test_push_timeout_s_keys_on_the_repos_own_folder(repo, tmp_path, monkeypatch):
    """Another repo's bigger budget must not leak onto this checkout - the
    override is per folder name, exactly like [verify.recipes.<name>]."""
    configure(monkeypatch, tmp_path, '[queue.push_timeout_s]\nOtherRepo = 300\n')
    assert config.push_timeout_s(repo) is None


@pytest.mark.parametrize("value", ["0", "-5", '"300"', "true"])
def test_push_timeout_s_bad_values_fall_back(repo, tmp_path, monkeypatch, value):
    """A non-positive or non-numeric budget is never honored - the default
    stands rather than a typo silently stretching (or zeroing) the kill."""
    configure(monkeypatch, tmp_path,
              f'[queue.push_timeout_s]\n{repo.name} = {value}\n')
    assert config.push_timeout_s(repo) is None


# --- status pushes -----------------------------------------------------------


def test_per_repo_override_is_honored_for_a_status_push(repo, tmp_path, monkeypatch):
    """(a): a Svc_Dashboard-shaped repo declares ~300s and its status push runs
    under that budget, not the 15s default."""
    _committed_pending(repo, tmp_path, monkeypatch,
                       f'[queue.push_timeout_s]\n{repo.name} = 300\n')
    seen = _record_push_timeouts(monkeypatch)

    assert store.push_status(repo) is True
    assert seen and set(seen) == {300.0}


def test_default_stays_15_seconds_when_unconfigured(repo, tmp_path, monkeypatch):
    """(b): no override -> PUSH_TIMEOUT; fast repos keep the stall detection."""
    _committed_pending(repo, tmp_path, monkeypatch)
    seen = _record_push_timeouts(monkeypatch)

    assert store.push_status(repo) is True
    assert seen and set(seen) == {store.PUSH_TIMEOUT}


def test_a_timed_out_status_push_flushes_on_a_later_beat(repo, tmp_path, monkeypatch):
    """(c): the wedge case - the push dies at its timeout, the commit stays
    local and pending, and the NEXT beat's flush_pending carries it out rather
    than losing it."""
    _committed_pending(repo, tmp_path, monkeypatch)
    real_git = store.git

    def timing_out(repo_root, *args, timeout=None):
        if args[:1] == ("push",):
            raise subprocess.TimeoutExpired(args, timeout or 0)
        return real_git(repo_root, *args, timeout=timeout)

    monkeypatch.setattr(store, "git", timing_out)
    assert store.push_status(repo) is False                    # timed out -> not pushed
    assert store.pending_repos() == [str(repo.resolve())]      # still queued for a beat

    # The beat retries with the hook able to run (or the remote healthy again):
    # flush_pending pushes the still-pending repo and clears the mark.
    monkeypatch.setattr(store, "git", real_git)
    assert store.flush_pending() == {"pushed": [str(repo.resolve())], "pending": [], "dropped": 0}
    run_git(repo, "fetch", "-q", "origin")
    assert run_git(repo, "rev-list", "--count", "origin/main").strip() == "2"
    assert store.pending_repos() == []


# --- the claim CAS -----------------------------------------------------------


def test_claim_push_waits_out_the_declared_budget(repo, tmp_path, monkeypatch):
    """The claim CAS push - the dispatch's arbiter - runs at
    max(CLAIM_PUSH_TIMEOUT, resolved): a heavy pre-push suite is waited out on
    the first attempt instead of three timed-out retries that stand down."""
    _committing(monkeypatch, tmp_path)
    # _committing wrote the base toml; the override table appends after it.
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(cfg.read_text(encoding="utf-8")
                   + f'[queue.push_timeout_s]\n{repo.name} = 300\n',
                   encoding="utf-8")
    path = write_directive(repo, "# Shared\n\nBody.\n", name="Shared.md")
    _queued_approved(path, repo)
    _publish(repo)

    seen = _record_push_timeouts(monkeypatch)
    won, err = service._claim_cas(
        _info(path, repo.name), repo, branch="directive/demorepo-shared",
        base_commit=None, agent="devin-any",
        note="dispatched devin-any on tower in /wt", canon=None)

    assert err is None and won.status == "In progress"
    assert seen == [300.0]


def test_claim_push_keeps_its_floor_when_the_override_is_smaller(
        repo, tmp_path, monkeypatch):
    """max(), not the bare override: a repo budget under CLAIM_PUSH_TIMEOUT
    must not shrink the claim's 75s floor (the CAS's own survive-timeout path
    is sized to it)."""
    _committing(monkeypatch, tmp_path)
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(cfg.read_text(encoding="utf-8")
                   + f'[queue.push_timeout_s]\n{repo.name} = 5\n',
                   encoding="utf-8")
    path = write_directive(repo, "# Shared\n\nBody.\n", name="Shared.md")
    _queued_approved(path, repo)
    _publish(repo)

    seen = _record_push_timeouts(monkeypatch)
    won, err = service._claim_cas(
        _info(path, repo.name), repo, branch="directive/demorepo-shared",
        base_commit=None, agent="devin-any",
        note="dispatched devin-any on tower in /wt", canon=None)

    assert err is None and won.status == "In progress"
    assert seen == [store.CLAIM_PUSH_TIMEOUT]


# --- the lock budgets that bound a hold built on the push --------------------


def test_lock_budgets_scale_with_the_override(repo, tmp_path, monkeypatch):
    """A repo that declares 300s of pre-push hook can legitimately hold the
    queue lock for a fetch + push + verify-fetch at that budget - twice it is
    the hang line, and one fetch+push is the per-remote waiter budget."""
    _committed_pending(repo, tmp_path, monkeypatch,
                       f'[queue.push_timeout_s]\n{repo.name} = 300\n')
    assert store.push_timeout(repo) == 300.0
    assert store._lock_max_hold(repo) == 2 * (2 * store.FETCH_TIMEOUT + 300)
    # one remote -> the per-remote component wins over the 180s floor
    assert store._lock_timeout(repo) == store.FETCH_TIMEOUT + 300


def test_lock_budgets_untouched_without_the_override(repo):
    """Unconfigured repos keep today's exact budgets - nothing about the
    hang line or the waiter patience moves for a fast repo."""
    assert store.push_timeout(repo) == store.PUSH_TIMEOUT
    assert store._lock_max_hold(repo) == store.LOCK_MAX_HOLD
    assert store._lock_timeout(repo) == store.LOCK_TIMEOUT
