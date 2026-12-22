"""directive_queue_mcp.dispatch_txn - the dispatch-pending marker that makes a
killed _dispatch recoverable (Dispatch_Atomic): begin/stage/commit lifecycle,
the ownership-guarded rollback, the stale sweep, the WIP count and the
phantom finder. Real git repo + real queue-block writes throughout - only the
marker dir and liveness probes are faked."""

import json
import os
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from directive_queue_mcp import config, dispatch_txn, service, store
from tests_queue.conftest import run_git
from tests_queue.test_service import add_directive

NOW = datetime(2026, 10, 12, 12, 0)


@pytest.fixture
def ws(repo, monkeypatch):
    """The repo fixture plus the workspace/marker paths a dispatch would use."""
    monkeypatch.setattr(config, "WORKSPACE_ROOT", repo.parent)
    monkeypatch.setattr(config, "commit_status_enabled", lambda env=None: False)
    return repo


def _info(repo, name="Phase_1_Directive.md"):
    return service._find("DemoRepo", name)


def _markers():
    d = dispatch_txn._dir(None)
    return list(d.glob("*.json")) if d.is_dir() else []


def _marker_file(name="DemoRepo__Phase_1_Directive.json"):
    return dispatch_txn._dir(None) / name


def _claim(path, repo, agent_id="a1", agent="claude"):
    """The write _dispatch's own claim lands: Approved -> In progress with the
    attempt's agent_id in the note, exactly as _claim_cas composes it."""
    return store.update_status(
        path, repo, "In progress", "Approved", "dispatcher",
        note=f"dispatched {agent} on test-install in C:/wt; agent_id={agent_id}")


# --- marker lifecycle ---------------------------------------------------------


def test_begin_writes_a_marker_and_commit_removes_it(ws):
    repo = ws
    add_directive(repo, "Approved", "claude")
    txn = dispatch_txn.begin(_info(repo), repo, "dispatcher",
                             branch="directive/x", workdir=Path("wt"), agent_id="a1")
    marker = _marker_file()
    assert marker.exists()
    data = json.loads(marker.read_text(encoding="utf-8"))
    assert data["stage"] == "begin" and data["agent_id"] == "a1"
    assert data["repo"] == "DemoRepo" and data["file"] == "Phase_1_Directive.md"
    txn.commit()
    assert not marker.exists()


def test_stage_rewrites_the_marker_and_carries_fields(ws):
    repo = ws
    add_directive(repo, "Approved", "claude")
    txn = dispatch_txn.begin(_info(repo), repo, "dispatcher")
    txn.stage("worktree")
    txn.stage("launch", pid=4242, proc_started=1.5)
    data = json.loads(_marker_file().read_text(encoding="utf-8"))
    assert data["stage"] == "launch"
    assert data["pid"] == 4242 and data["proc_started"] == 1.5
    txn.discard()
    assert _markers() == []


def test_a_missing_marker_dir_reads_as_no_markers(tmp_path):
    assert dispatch_txn._markers(tmp_path / "nope") == []


# --- rollback -----------------------------------------------------------------


def test_rollback_returns_an_own_claim_to_approved(ws):
    """The hard-stop case the directive exists for: the claim landed (In
    progress under this attempt's agent_id), nothing was recorded - the row
    goes back to Approved with the rollback line, the marker is gone."""
    repo = ws
    path = add_directive(repo, "Approved", "claude")
    txn = dispatch_txn.begin(_info(repo), repo, "dispatcher", agent_id="a1")
    _claim(path, repo, agent_id="a1")
    assert txn.rollback("flow hard-stopped") is True
    state = store.read_state(path)
    assert state.status == "Approved"
    assert any("dispatch rolled back" in str(e) and "flow hard-stopped" in str(e)
               for e in state.log)
    assert _markers() == []


def test_rollback_never_touches_a_peers_claim(ws):
    """A peer's In progress row is not this attempt's to unclaim - the note's
    agent_id is the proof, and 'not ours' is never rolled back."""
    repo = ws
    path = add_directive(repo, "Approved", "claude")
    txn = dispatch_txn.begin(_info(repo), repo, "dispatcher", agent_id="a1")
    _claim(path, repo, agent_id="peer-42")
    assert txn.rollback("flow hard-stopped") is False
    assert store.read_state(path).status == "In progress"
    assert _markers() == []


def test_rollback_on_an_approved_row_just_notes_the_attempt(ws):
    """Interrupted before the claim: the row was never this attempt's - a log
    line records the rollback, the status stays Approved."""
    repo = ws
    path = add_directive(repo, "Approved", "claude")
    txn = dispatch_txn.begin(_info(repo), repo, "dispatcher", agent_id="a1")
    assert txn.rollback("killed pre-claim") is True
    state = store.read_state(path)
    assert state.status == "Approved"
    assert any("dispatch rolled back" in str(e) for e in state.log)
    assert _markers() == []


def test_rollback_keeps_the_marker_while_the_run_still_lives(ws):
    """A claim that landed but never recorded, with its process still up, is a
    live unrecorded run - not a phantom. The row stays In progress and the
    marker stays so it keeps counting (and off the phantom report)."""
    repo = ws
    path = add_directive(repo, "Approved", "claude")
    txn = dispatch_txn.begin(_info(repo), repo, "dispatcher", agent_id="a1")
    txn.stage("launch", pid=os.getpid(),
              proc_started=dispatch_txn.runner._proc_started(os.getpid()))
    _claim(path, repo, agent_id="a1")
    assert txn.rollback("flow hard-stopped") is False
    assert store.read_state(path).status == "In progress"
    assert _markers() != []                       # kept: the run is real


# --- the sweep ----------------------------------------------------------------


def test_sweep_keeps_a_fresh_marker_and_drops_a_moved_on_stale_one(ws):
    repo = ws
    add_directive(repo, "Approved", "claude")
    dispatch_txn.begin(_info(repo), repo, "dispatcher", now=NOW)             # fresh
    stale = dispatch_txn._dir(None) / "DemoRepo__stale.json"
    stale.write_text(json.dumps({
        "repo": "DemoRepo", "file": "old.md", "agent_id": "gone",
        "at": (NOW - timedelta(seconds=2 * dispatch_txn.STALE_AFTER_S))
              .isoformat(timespec="seconds")}), encoding="utf-8")
    done = dispatch_txn.sweep(config.DISPATCH_LOG_DIR.parent, now=NOW)
    assert done == []                          # row was never In progress: dropped, not rolled
    remaining = {p.name for p in _markers()}
    assert "DemoRepo__stale.json" not in remaining
    assert "DemoRepo__Phase_1_Directive.json" in remaining   # fresh survives


def test_sweep_rolls_back_a_stale_marker_on_an_own_claim(ws):
    repo = ws
    path = add_directive(repo, "Approved", "claude")
    dispatch_txn.begin(_info(repo), repo, "dispatcher", agent_id="a1",
                       now=NOW - timedelta(seconds=2 * dispatch_txn.STALE_AFTER_S))
    _claim(path, repo, agent_id="a1")
    done = dispatch_txn.sweep(config.DISPATCH_LOG_DIR.parent, now=NOW)
    assert done == ["demorepo/phase_1_directive.md"]
    assert store.read_state(path).status == "Approved"
    assert _markers() == []


def test_a_recently_staged_marker_is_fresh_however_old_its_begin(ws):
    """A dispatch whose provision outlives STALE_AFTER_S is progressing: each
    stage() restamps the marker, so the sweep neither rolls it back nor drops it."""
    repo = ws
    path = add_directive(repo, "Approved", "claude")
    begun = NOW - timedelta(seconds=2 * dispatch_txn.STALE_AFTER_S)
    txn = dispatch_txn.begin(_info(repo), repo, "dispatcher", agent_id="a1", now=begun)
    txn._clock = lambda: NOW - timedelta(seconds=30)
    _claim(path, repo, agent_id="a1")
    txn.stage("provision")
    marker = json.loads(_marker_file().read_text(encoding="utf-8"))
    assert dispatch_txn._fresh(marker, NOW)
    assert dispatch_txn.sweep(config.DISPATCH_LOG_DIR.parent, now=NOW) == []
    assert store.read_state(path).status == "In progress"
    assert _marker_file().exists()
    # ...but a stage older than ITS window is stale like any other marker
    # (provision gets PROVISION_TIMEOUT * 3, not STALE_AFTER_S).
    assert not dispatch_txn._fresh(
        marker, NOW + timedelta(seconds=dispatch_txn.STALE_BY_STAGE["provision"]))


def test_a_marker_in_provision_survives_a_ten_minute_provision(ws):
    """Lane_Sweeps_Own_Lock (claim 14:57, sweep 15:08): provisioning legally
    runs past STALE_AFTER_S — chained provision commands get PROVISION_TIMEOUT
    * 3 per stage — so the sweep must leave the marker alone at 11 minutes.
    The hard total-lifetime ceiling still rolls back a genuinely wedged
    setup however recently it restamped."""
    repo = ws
    path = add_directive(repo, "Approved", "claude")
    begun = NOW - timedelta(seconds=11 * 60)
    txn = dispatch_txn.begin(_info(repo), repo, "dispatcher", agent_id="a1",
                             now=begun)
    txn._clock = lambda: NOW - timedelta(seconds=10 * 60)   # staged 10m ago
    _claim(path, repo, agent_id="a1")
    txn.stage("provision")
    assert dispatch_txn.sweep(config.DISPATCH_LOG_DIR.parent, now=NOW) == []
    assert store.read_state(path).status == "In progress"
    assert _marker_file().exists()
    # A still-beating provision stamp dies anyway once the marker's total
    # lifetime crosses the hard ceiling.
    ceiling = begun + timedelta(seconds=dispatch_txn.STALE_HARD_CEILING_S + 1)
    txn._clock = lambda: ceiling - timedelta(seconds=100)
    txn.stage("provision")
    assert dispatch_txn.sweep(config.DISPATCH_LOG_DIR.parent, now=ceiling) == \
        ["demorepo/phase_1_directive.md"]
    assert store.read_state(path).status == "Approved"


def test_stage_never_recreates_a_marker_a_rollback_dropped(ws):
    repo = ws
    path = add_directive(repo, "Approved", "claude")
    txn = dispatch_txn.begin(_info(repo), repo, "dispatcher", agent_id="a1",
                             now=NOW - timedelta(seconds=2 * dispatch_txn.STALE_AFTER_S))
    _claim(path, repo, agent_id="a1")
    assert not txn.revoked()
    dispatch_txn.sweep(config.DISPATCH_LOG_DIR.parent, now=NOW)
    assert store.read_state(path).status == "Approved"
    assert txn.revoked()
    txn.stage("launch")
    assert _markers() == [] and txn.revoked()
    txn.stage("launch", revive=True, pid=4242)            # the post-launch write
    assert _marker_file().exists()


def test_a_txn_whose_marker_never_landed_is_not_revoked(tmp_path):
    txn = dispatch_txn.Txn({"repo": "R", "file": "f.md", "_path": tmp_path / "x.json"})
    assert not txn.revoked()
    txn.stage("claimed")                                  # best-effort: still writes
    assert (tmp_path / "x.json").exists()


def test_sweep_drops_the_marker_once_a_run_record_exists(ws):
    """A recorded run is the dispatch's real state - the stale marker that
    survived beside it is garbage-collected, the row untouched."""
    repo = ws
    path = add_directive(repo, "Approved", "claude")
    dispatch_txn.begin(_info(repo), repo, "dispatcher", agent_id="a1",
                       now=NOW - timedelta(seconds=2 * dispatch_txn.STALE_AFTER_S))
    _claim(path, repo, agent_id="a1")
    runs = {("demorepo", "phase_1_directive.md"): {"pid": 9}}
    done = dispatch_txn.sweep(config.DISPATCH_LOG_DIR.parent, now=NOW, runs=runs)
    assert done == []
    assert store.read_state(path).status == "In progress"
    assert _markers() == []


# --- rollback_if_pending: the queue-row hard-stop edge -------------------------


def test_rollback_if_pending_rolls_the_matching_file_only(ws):
    repo = ws
    path = add_directive(repo, "Approved", "claude")
    other = add_directive(repo, "Approved", "claude", name="Other_Directive.md")
    dispatch_txn.begin(_info(repo), repo, "dispatcher", agent_id="a1")
    dispatch_txn.begin(_info(repo, "Other_Directive.md"), repo, "dispatcher",
                       agent_id="b2")
    _claim(path, repo, agent_id="a1")
    _claim(other, repo, agent_id="b2")
    done = dispatch_txn.rollback_if_pending(
        config.DISPATCH_LOG_DIR.parent, "Phase_1_Directive.md",
        reason="flow hard-stopped")
    assert done == ["DemoRepo/Phase_1_Directive.md"]
    assert store.read_state(path).status == "Approved"
    assert store.read_state(other).status == "In progress"      # peer run untouched


# --- running_count ------------------------------------------------------------


def test_running_count_counts_live_runs_and_fresh_markers(tmp_path, monkeypatch):
    sd = tmp_path / "state"
    pend = sd / "dispatch_pending"
    pend.mkdir(parents=True)
    (pend / "DemoRepo__c.json").write_text(json.dumps(
        {"repo": "DemoRepo", "file": "c.md",
         "at": NOW.isoformat(timespec="seconds")}), encoding="utf-8")
    (pend / "DemoRepo__old.json").write_text(json.dumps(
        {"repo": "DemoRepo", "file": "old.md",
         "at": (NOW - timedelta(seconds=2 * dispatch_txn.STALE_AFTER_S))
         .isoformat(timespec="seconds")}), encoding="utf-8")
    runs = {("demorepo", "a.md"): {"pid": 1}, ("otherrepo", "b.md"): {"pid": 2}}
    # a.md live record + c.md fresh marker = 2; old.md is stale, b.md another repo's.
    assert dispatch_txn.running_count("DemoRepo", sd, runs, now=NOW) == 2
    assert dispatch_txn.running_count("DemoRepo", sd, {}, now=NOW) == 1


# --- phantoms ------------------------------------------------------------------


def test_phantoms_names_bare_in_progress_rows_only(tmp_path):
    from types import SimpleNamespace

    def d(name, status="In progress"):
        return SimpleNamespace(repo="DemoRepo", path=Path(name), status=status,
                               has_queue_block=True)
    sd = tmp_path / "state"
    pend = sd / "dispatch_pending"
    pend.mkdir(parents=True)
    (pend / "DemoRepo__marked.json").write_text(json.dumps(
        {"repo": "DemoRepo", "file": "marked.md"}), encoding="utf-8")
    directives = [d("ghost.md"), d("recorded.md"), d("marked.md"),
                  d("done.md", status="Done")]
    records = {("demorepo", "recorded.md"): {"pid": 5}}
    assert dispatch_txn.phantoms(directives, records, sd) == ["demorepo/ghost.md"]


# --- the phantom reap: stale claimed-but-never-launched rows -------------------


def _phantom(path, status="In progress"):
    """The scan row a zombie claim leaves behind: In progress, queued, no
    record, no marker."""
    from types import SimpleNamespace
    return SimpleNamespace(repo="DemoRepo", path=path, status=status,
                           has_queue_block=True)


def _stale_now():
    return datetime.now() + timedelta(seconds=2 * dispatch_txn.PHANTOM_GRACE_S)


def test_sweep_reaps_a_stale_phantom_claim(ws, monkeypatch):
    """The 2026-10-12 zombie: In progress under this install's own claim, the
    stamp past the grace window, no run record, no pending marker, no worktree
    - the sweep unclaims it to Approved so the next tick retries."""
    repo = ws
    path = add_directive(repo, "Approved", "claude")
    _claim(path, repo, agent_id="a1")
    monkeypatch.setattr(config, "INSTALL_NAME", "test-install")

    done = dispatch_txn.sweep(config.DISPATCH_LOG_DIR.parent, now=_stale_now(),
                              directives=[_phantom(path)])

    assert done == ["demorepo/phase_1_directive.md"]
    state = store.read_state(path)
    assert state.status == "Approved"
    assert any("stale claim never launched" in str(e) for e in state.log)


def test_sweep_keeps_a_fresh_phantom_claim(ws, monkeypatch):
    """Inside the grace window a claimed row may still be mid-setup - not
    reapable yet."""
    repo = ws
    path = add_directive(repo, "Approved", "claude")
    _claim(path, repo, agent_id="a1")
    monkeypatch.setattr(config, "INSTALL_NAME", "test-install")

    done = dispatch_txn.sweep(config.DISPATCH_LOG_DIR.parent, now=datetime.now(),
                              directives=[_phantom(path)])

    assert done == []
    assert store.read_state(path).status == "In progress"


def test_sweep_never_reaps_a_peers_claim(ws, monkeypatch):
    """A synced claim names the install that made it: the peer's run record
    lives on the peer, invisible here, so a foreign install name is never ours
    to unclaim however stale it looks."""
    repo = ws
    path = add_directive(repo, "Approved", "claude")
    store.update_status(
        path, repo, "In progress", "Approved", "dispatcher",
        note="dispatched devin on peer-install in C:/peer/wt; agent_id=p9")
    monkeypatch.setattr(config, "INSTALL_NAME", "test-install")

    done = dispatch_txn.sweep(config.DISPATCH_LOG_DIR.parent, now=_stale_now(),
                              directives=[_phantom(path)])

    assert done == []
    assert store.read_state(path).status == "In progress"


def test_sweep_keeps_a_phantom_whose_branch_exists(ws, monkeypatch):
    """A recorded Branch that git resolves means a worktree was cut - the
    dispatch got further than a dead claim; leave it for the record/marker
    paths."""
    repo = ws
    path = add_directive(repo, "Approved", "claude")
    store.update_status(
        path, repo, "In progress", "Approved", "dispatcher",
        branch="directive/demorepo-phase-1",
        note="dispatched devin on test-install in C:/wt; agent_id=a1")
    run_git(repo, "branch", "directive/demorepo-phase-1")
    monkeypatch.setattr(config, "INSTALL_NAME", "test-install")

    done = dispatch_txn.sweep(config.DISPATCH_LOG_DIR.parent, now=_stale_now(),
                              directives=[_phantom(path)])

    assert done == []
    assert store.read_state(path).status == "In progress"


def test_sweep_keeps_a_phantom_with_a_run_record(ws, monkeypatch):
    """A recorded run - however dead - is the pid path's business, not the
    marker-less reap's."""
    repo = ws
    path = add_directive(repo, "Approved", "claude")
    _claim(path, repo, agent_id="a1")
    monkeypatch.setattr(config, "INSTALL_NAME", "test-install")
    runs = {("demorepo", "phase_1_directive.md"): {"pid": 9}}

    done = dispatch_txn.sweep(config.DISPATCH_LOG_DIR.parent, now=_stale_now(),
                              runs=runs, directives=[_phantom(path)])

    assert done == []
    assert store.read_state(path).status == "In progress"


def test_sweep_never_reaps_a_non_dispatch_claim(ws, monkeypatch):
    """An In progress row whose newest claim is not a dispatch claim (a hand
    write, an interactive claim) is nobody's to unroll."""
    repo = ws
    path = add_directive(repo, "Approved", "claude")
    store.update_status(
        path, repo, "In progress", "Approved", "dispatcher",
        note="claimed by hand for a migration")
    monkeypatch.setattr(config, "INSTALL_NAME", "test-install")

    done = dispatch_txn.sweep(config.DISPATCH_LOG_DIR.parent, now=_stale_now(),
                              directives=[_phantom(path)])

    assert done == []
    assert store.read_state(path).status == "In progress"
