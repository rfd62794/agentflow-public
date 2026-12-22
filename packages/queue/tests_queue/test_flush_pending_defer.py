"""Queue push flush: wedged checkouts defer instead of fighting every pass
(Queue_Push_Flush_Skips_Unpushable_Repos_Directive, 2026-12-06).

After dead tmp paths were pruned, the remaining pending repos could still
hard-stop the queue-push step: a checkout mid-rebase (RFD_Memory_MCP sat in an
interactive rebase for hours) or diverged-and-dirty (sample_project,
ExampleScraper) paid fetch + integrate + push retries on every beat against
a tree that could not converge. flush_pending now runs a cheap local
pre-flight (pending_defer_state) before any remote work, caps each repo's
attempt at [queue] push_flush_repo_timeout_s, and names each deferred repo's
state tag in the result the beat report and doctor read.
"""

import contextlib
import time
from pathlib import Path

import pytest

from directive_queue_mcp import config, store
from tests_queue.conftest import run_git
from tests_queue.test_commit_status import configure
from tests_queue.test_push_integrate import _clone_origin
from tests_queue.test_push_timeout import _committed_pending
from tests_queue.test_store import NOW, write_directive


def _git_dir(repo: Path) -> Path:
    return Path(run_git(repo, "rev-parse", "--absolute-git-dir").strip())


def _spy_argvs(monkeypatch):
    """Every argv store.git runs - proof no remote work was paid."""
    seen = []
    real_git = store.git

    def spy(repo_root, *args, timeout=None, env=None):
        seen.append(args)
        return real_git(repo_root, *args, timeout=timeout, env=env)

    monkeypatch.setattr(store, "git", spy)
    return seen


# --- the pre-flight defer: mid-rebase / dirty / diverged / unreachable ---------


@pytest.mark.parametrize("marker", ["rebase-merge", "rebase-apply"])
def test_a_mid_rebase_checkout_defers_without_paying_remote_work(
        repo, tmp_path, monkeypatch, marker):
    """The RFD_Memory_MCP wedge: a checkout sitting mid-rebase stays pending
    and the flush pays only local reads - no fetch, no integrate, no push."""
    _committed_pending(repo, tmp_path, monkeypatch)
    (_git_dir(repo) / marker).mkdir()
    assert store.pending_defer_state(repo) == "mid-rebase"
    argvs = _spy_argvs(monkeypatch)
    out = store.flush_pending()
    assert out["pushed"] == [] and out["pending"] == [str(repo.resolve())]
    assert out["deferred"] == [{"repo": str(repo.resolve()),
                                "reason": "push deferred: mid-rebase",
                                "state": "mid-rebase"}]
    assert not any(a and a[0] in {"fetch", "push", "rebase", "merge"}
                   for a in argvs)


@pytest.mark.parametrize("marker", ["MERGE_HEAD", "CHERRY_PICK_HEAD"])
def test_merge_and_cherry_pick_markers_also_defer(repo, tmp_path, monkeypatch,
                                                marker):
    _committed_pending(repo, tmp_path, monkeypatch)
    (_git_dir(repo) / marker).touch()
    assert store.pending_defer_state(repo) == "mid-rebase"
    out = store.flush_pending()
    assert out["deferred"][0]["state"] == "mid-rebase"
    assert out["pending"] == [str(repo.resolve())]


def test_a_checkout_dirty_on_the_pending_commit_paths_defers(
        repo, tmp_path, monkeypatch):
    """Dirt on a path the pending commits touch - the ServiceOne queue-
    bookkeeping-file wedge. Deferred 'dirty', stays pending, and repo's own
    commit is never fought."""
    path = _committed_pending(repo, tmp_path, monkeypatch)
    path.write_text(path.read_text(encoding="utf-8") + "hand edit\n",
                    encoding="utf-8")
    assert store.pending_defer_state(repo) == "dirty"
    out = store.flush_pending()
    assert out["pending"] == [str(repo.resolve())]
    assert out["deferred"] == [{"repo": str(repo.resolve()),
                                "reason": "push deferred: dirty",
                                "state": "dirty"}]
    assert run_git(repo, "log", "-1", "--format=%s").strip().startswith("Queue:")


def test_a_diverged_dirty_checkout_names_the_wedge(repo, tmp_path, monkeypatch):
    """Ahead AND behind the integration remote with a dirty tree - the
    ExampleScraper shape: the push needs a rebase the dirt refuses. Tagged
    'diverged', deferred, and no remote work is paid."""
    sd = tmp_path / "state"
    configure(monkeypatch, tmp_path, f'[install]\nstate_dir = "{sd.as_posix()}"\n'
                                     "[queue]\ncommit_status = true\n")
    peer = _clone_origin(repo, tmp_path, "peer")
    store.update_status(write_directive(peer, "# B\n\nBody.\n",
                                        name="B_Directive.md"),
                        peer, "Queued", None, "robert-claude", now=NOW)
    assert store.flush_pending()["pushed"] == [str(peer.resolve())]
    store.update_status(write_directive(repo, "# A\n\nBody.\n",
                                        name="A_Directive.md"),
                        repo, "Queued", None, "robert-claude", now=NOW)
    run_git(repo, "fetch", "-q", "origin")      # the last-known tip shows behind
    (repo / "README.md").write_text("dirty edit\n", encoding="utf-8")
    assert store.pending_defer_state(repo) == "diverged"
    argvs = _spy_argvs(monkeypatch)
    out = store.flush_pending()
    assert out["deferred"] == [{"repo": str(repo.resolve()),
                                "reason": "push deferred: diverged",
                                "state": "diverged"}]
    assert out["pending"] == [str(repo.resolve())]
    assert not any(a and a[0] in {"fetch", "push", "rebase", "merge"}
                   for a in argvs)


def test_an_existing_non_git_dir_defers_unreachable(repo, tmp_path, monkeypatch):
    """The dir stands but git cannot answer it - deferred 'unreachable',
    never dropped (only a missing dir is dropped), and the clean repo still
    pushes in the same pass."""
    _committed_pending(repo, tmp_path, monkeypatch)
    plain = tmp_path / "NotARepo"
    plain.mkdir()
    store._set_pending(store.pending_repos() + [str(plain.resolve())])
    assert store.pending_defer_state(plain) == "unreachable"
    out = store.flush_pending()
    assert {"repo": str(plain.resolve()),
            "reason": "push deferred: unreachable",
            "state": "unreachable"} in out["deferred"]
    assert str(plain.resolve()) in out["pending"] and out["dropped"] == 0
    assert out["pushed"] == [str(repo.resolve())]


# --- clean repos push exactly as before -----------------------------------------


def test_a_clean_pending_repo_pushes_and_unpends(repo, tmp_path, monkeypatch):
    _committed_pending(repo, tmp_path, monkeypatch)
    assert store.pending_defer_state(repo) is None
    assert store.flush_pending() == {"pushed": [str(repo.resolve())],
                                     "pending": [], "dropped": 0}


def test_dirt_off_the_pending_paths_does_not_block_a_plain_push(
        repo, tmp_path, monkeypatch):
    """Bookkeeping commits only need a clean-enough tree: tracked dirt the
    pending commits never touch, on a checkout not behind its remote, costs a
    plain push - which never touches the working tree."""
    _committed_pending(repo, tmp_path, monkeypatch)
    (repo / "README.md").write_text("dirty\n", encoding="utf-8")
    assert store.pending_defer_state(repo) is None
    out = store.flush_pending()
    assert out["pushed"] == [str(repo.resolve())] and "deferred" not in out
    assert (repo / "README.md").read_text(encoding="utf-8") == "dirty\n"


# --- the per-repo wall-clock cap ---------------------------------------------------


def test_a_repo_past_the_cap_is_killed_stays_pending_and_the_next_runs(
        tmp_path, monkeypatch):
    """The ordering proof: one repo hung past its wall-clock cap dies, stays
    pending, and the NEXT pending repo still gets its attempt in this pass -
    the step is never held hostage by one checkout."""
    sd = tmp_path / "state"
    sd.mkdir()
    configure(monkeypatch, tmp_path,
              f'[install]\nstate_dir = "{sd.as_posix()}"\n'
              "[queue]\ncommit_status = true\n")
    wedged = tmp_path / "AWedged"
    wedged.mkdir()
    clean = tmp_path / "BClean"
    clean.mkdir()
    store._set_pending([str(wedged.resolve()), str(clean.resolve())])
    monkeypatch.setattr(store, "pending_defer_state", lambda root: None)
    attempts, now = [], {"t": 0.0}

    def push(root):
        attempts.append(root.name)
        if root.name == "AWedged":
            now["t"] += 200.0           # the hang: the attempt dies at the cap
            return False
        return True

    monkeypatch.setattr(store, "push_status", push)
    out = store.flush_pending(lane="flow", clock=lambda: now["t"])
    assert attempts == ["AWedged", "BClean"]
    assert out["pushed"] == [str(clean.resolve())]
    assert out["pending"] == [str(wedged.resolve())]
    assert out["deferred"] == [{"repo": str(wedged.resolve()),
                                "reason": "push attempt exceeded 120s - killed"}]


def test_the_cap_bounds_the_lock_wait_and_every_git_call(
        repo, tmp_path, monkeypatch):
    """cap_s inside _timed_push: the queue-lock wait shrinks to what is left
    of the cap, and call_deadline clamps every git() call to the same horizon
    - the kill PUSH_TIMEOUT performs on a push, applied to the whole attempt."""
    _committed_pending(repo, tmp_path, monkeypatch)
    waits, deadlines = [], []
    real_lock, real_dl = store.QueueLock, store.call_deadline

    class RecordingLock(real_lock):
        def __init__(self, repo_root, timeout=store.LOCK_TIMEOUT, **kw):
            waits.append(timeout)
            super().__init__(repo_root, timeout=timeout, **kw)

    @contextlib.contextmanager
    def spy(seconds):
        deadlines.append(seconds)
        with real_dl(seconds):
            yield

    monkeypatch.setattr(store, "QueueLock", RecordingLock)
    monkeypatch.setattr(store, "call_deadline", spy)
    assert store._timed_push(str(repo.resolve()), time.monotonic, 30.0) is True
    assert waits and waits[0] <= 30.0           # the outer wait, capped
    assert deadlines and 0 < deadlines[0] <= 30.0


# --- the config key -----------------------------------------------------------


def test_push_flush_repo_timeout_s_reads_the_queue_key(tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path, "[queue]\npush_flush_repo_timeout_s = 45\n")
    assert config.push_flush_repo_timeout_s() == 45
    # env={} is authoritative - the fixture toml must not leak in
    assert config.push_flush_repo_timeout_s(env={}) == 120


def test_push_flush_repo_timeout_s_bad_values_and_the_env_override(
        tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path, "[queue]\npush_flush_repo_timeout_s = -5\n")
    assert config.push_flush_repo_timeout_s() == 120
    assert config.push_flush_repo_timeout_s(
        env={"DQ_PUSH_FLUSH_REPO_TIMEOUT_S": "9"}) == 9
