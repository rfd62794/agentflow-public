"""The ownership sweep (Ownership_Lease_Expiry_Directive): flag-gated,
dry-run-defaulted, write-only through the queue's own verbs. Every git read,
presence read and verb is a seam here; no test touches a checkout, a hub or
the network."""
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import ownership_sweep as os_
from directive_queue_mcp import queue_block

NOW = datetime(2026, 10, 10, 12, 0)
OLD = NOW - timedelta(hours=20)


def settings(tmp_path, protected=frozenset(), **queue):
    return SimpleNamespace(workspace=tmp_path / "ws", protected=protected,
                           queue=queue)


def d(repo, name, label, *, branch="b", assigned=None, log=()):
    # The attributes the sweep reads off scanner.DirectiveInfo.
    return SimpleNamespace(repo=repo,
                           path=Path(f"C:/ws/{repo}/docs/directives/{name}"),
                           queue_label=label, branch=branch, queue_branch=None,
                           base_branch="main", assigned_to=assigned,
                           queue_log=tuple(log))


def seams(**over):
    """Every seam the sweep may call, recording into `calls` by default."""
    calls = {"set_status": [], "presence": [], "worktree_dir": []}
    ns = SimpleNamespace(
        worktree_dir=lambda repo, branch:
            calls["worktree_dir"].append((repo, branch)) or None,
        ahead=lambda wt, base: 0,
        unpushed=lambda wt: 0,
        dirty=lambda wt: False,
        presence=lambda: calls["presence"].append(1) or {},
        last_log_at=lambda log: None,
        run_alive=lambda run: False,
        set_status=lambda repo, file, status, expected, **kw:
            calls["set_status"].append((repo, file, status, expected, kw))
            or {"status": status},
    )
    for key, fn in over.items():
        setattr(ns, key, fn)
    return ns, calls


def _sweep(tmp_path, rows, sm, *, last_runs=None, log=None, **queue):
    return os_.sweep(settings(tmp_path, **queue), None, rows,
                     last_runs or {}, NOW, log=log, seams=sm)


# --- gates --------------------------------------------------------------------


def test_flag_and_dry_run_gates(tmp_path):
    # Flag off: the sweep runs and calls nothing - a stale row and an offline
    # row both sit untouched, and the result dict merges in as all-empty.
    sm, calls = seams()
    rows = [d("R", "A.md", "In progress", assigned="devin-laptop"),
            d("R", "B.md", "Queued", assigned="claude-cloud")]
    out = _sweep(tmp_path, rows, sm)
    assert all(calls[key] == [] for key in calls)
    assert out == {"planned": [], "released": [], "reassigned": [],
                   "skipped": [], "refused": [], "errors": [], "unsafe": []}
    # Flag on, dry-run sibling unset (default true): both verdicts are
    # planned and logged, no verb is ever called.
    lines = []
    out = _sweep(tmp_path, rows, sm, log=lines.append,
                 ownership_sweep=True)
    assert calls["set_status"] == []
    assert any("ownership (stale-in-progress) would release: R/A.md"
               in line for line in out["planned"])
    assert any("ownership (owner-offline) would reassign to robert: R/B.md"
               in line for line in out["planned"])
    assert any("would release" in line for line in lines)
    assert any("would reassign" in line for line in lines)
    assert out["released"] == [] and out["reassigned"] == []


def test_protected_repo_skipped(tmp_path):
    # A protected repo's row is skipped before any read: no worktree probe,
    # no presence ask, no verb - only the one skipped entry.
    sm, calls = seams()
    rows = [d("Prot", "P.md", "In progress", assigned="claude-cloud")]
    out = _sweep(tmp_path, rows, sm, protected={"Prot"},
                 ownership_sweep=True, ownership_sweep_dry_run=False)
    assert calls["worktree_dir"] == [] and calls["set_status"] == []
    assert calls["presence"] == []
    assert out["skipped"] == ["Prot/P.md: protected repo"]


def test_presence_failure_fails_safe(tmp_path):
    # The hub read dies: no live-lane assignee can be judged offline, so
    # nothing moves - one log line says the read failed. A declared-gone
    # actor never needed the read and is still planned.
    reads = []
    def boom():
        reads.append(1)
        raise RuntimeError("hub unreachable")
    sm, calls = seams(presence=boom)
    lines = []
    rows = [d("R", "A.md", "Queued", assigned="devin-tower"),
            d("R", "B.md", "Queued", assigned="claude-cloud")]
    out = _sweep(tmp_path, rows, sm, log=lines.append, ownership_sweep=True)
    assert reads == [1]                                   # read once for the pass
    assert calls["set_status"] == []
    assert any("presence read failed" in line for line in lines)
    assert len(out["planned"]) == 1 and "B.md" in out["planned"][0]


# --- stale in-progress: release -----------------------------------------------


def test_stale_zero_commit_released(tmp_path):
    # Dead run, newest proof of life past the window, branch/worktree clean:
    # headless_death._requeue's exact three writes - In progress -> Blocked
    # with the cause, then the marked Blocked -> Queued -> Approved.
    sm, calls = seams(worktree_dir=lambda r, b: Path("wt"),
                      last_log_at=lambda log: OLD)
    out = _sweep(tmp_path, [d("R", "A.md", "In progress",
                              assigned="devin-laptop")],
                 sm, ownership_sweep=True, ownership_sweep_dry_run=False)
    seq = [(r, f, s, e) for r, f, s, e, kw in calls["set_status"]]
    assert seq == [("R", "A.md", "Blocked", "In progress"),
                   ("R", "A.md", "Queued", "Blocked"),
                   ("R", "A.md", "Approved", "Queued")]
    block_kw = calls["set_status"][0][4]
    assert "no live run" in block_kw["note"]
    retry_kw = calls["set_status"][1][4]
    assert retry_kw["note"].startswith(queue_block.AUTO_RETRY_MARKER)
    assert calls["set_status"][2][4]["note"].startswith(
        queue_block.AUTO_RETRY_MARKER)
    assert out["released"] == ["R/A.md"] and out["unsafe"] == []


def test_a_gone_worktree_counts_as_no_work(tmp_path):
    # worktree_dir None - the row's worktree is already cleaned up: nothing
    # can be lost, so the release goes ahead.
    sm, calls = seams(last_log_at=lambda log: OLD)      # worktree_dir -> None
    out = _sweep(tmp_path, [d("R", "A.md", "In progress")],
                 sm, ownership_sweep=True, ownership_sweep_dry_run=False)
    assert len(calls["set_status"]) == 3
    assert out["released"] == ["R/A.md"]


@pytest.mark.parametrize("facts", [
    {"ahead": 2},
    {"unpushed": 1},
    {"dirty": True},
    {"ahead": None},                    # an unmeasurable tree is unsafe too
])
def test_unpushed_or_dirty_never_moved(tmp_path, facts):
    # Any sign the branch/worktree still holds work - commits beyond main,
    # commits no remote reaches, uncommitted files, or a read that cannot
    # answer - reports unsafe and writes never happen. Salvage belongs to
    # the dead-run path, not a release.
    wt = Path("wt")
    sm, calls = seams(worktree_dir=lambda r, b: wt,
                      last_log_at=lambda log: OLD,
                      ahead=lambda w, b: facts.get("ahead", 0),
                      unpushed=lambda w: facts.get("unpushed", 0),
                      dirty=lambda w: facts.get("dirty", False))
    lines = []
    out = _sweep(tmp_path, [d("R", "A.md", "In progress")],
                 sm, log=lines.append,
                 ownership_sweep=True, ownership_sweep_dry_run=False)
    assert calls["set_status"] == [] and out["released"] == []
    assert len(out["unsafe"]) == 1 and "R/A.md" in out["unsafe"][0]
    assert any("unsafe" in line for line in lines)


def test_a_fresh_log_entry_is_proof_of_life(tmp_path):
    sm, calls = seams(worktree_dir=lambda r, b: Path("wt"),
                      last_log_at=lambda log: NOW - timedelta(hours=1))
    out = _sweep(tmp_path, [d("R", "A.md", "In progress")],
                 sm, ownership_sweep=True, ownership_sweep_dry_run=False)
    assert calls["set_status"] == [] and out["released"] == []


def test_an_interactive_claim_is_never_judged_a_dead_run(tmp_path):
    # queue_maintenance's own line: the newest -> In progress entry carries
    # the claim marker, so this sweep never sees it either - not even judged.
    claim = ("2026-10-09 08:00 · robert-claude-laptop · Queued → In progress "
             "— interactive claim: working it by hand; no dispatch")
    sm, calls = seams()
    out = _sweep(tmp_path, [d("R", "A.md", "In progress",
                              assigned="robert-claude-laptop", log=(claim,))],
                 sm, ownership_sweep=True, ownership_sweep_dry_run=False)
    assert calls["worktree_dir"] == [] and calls["set_status"] == []
    assert out["released"] == [] and out["unsafe"] == []


def test_a_release_refusal_is_counted_and_the_chain_stops(tmp_path):
    # The second write is refused: it is logged, counted, never retried, and
    # the third write is never attempted - the row stops where the last good
    # write landed.
    writes = []
    def set_status(repo, file, status, expected, **kw):
        writes.append(status)
        return {"status": status} if len(writes) == 1 \
            else {"error": "requeued already at 2026-10-10 11:00"}
    sm, calls = seams(worktree_dir=lambda r, b: Path("wt"),
                      last_log_at=lambda log: OLD, set_status=set_status)
    out = _sweep(tmp_path, [d("R", "A.md", "In progress")],
                 sm, ownership_sweep=True, ownership_sweep_dry_run=False)
    assert writes == ["Blocked", "Queued"]
    assert out["released"] == [] and len(out["refused"]) == 1
    assert "requeued already" in out["refused"][0]


# --- offline ownership: reassign -----------------------------------------------


def test_owner_offline_reassigned(tmp_path):
    # claude-cloud is gone for good: the row moves assignee through the
    # queue's own same-status write, the reason in the note, robert the
    # target for the gone install's rows.
    sm, calls = seams()
    out = _sweep(tmp_path, [d("R", "A.md", "Queued", assigned="claude-cloud")],
                 sm, ownership_sweep=True, ownership_sweep_dry_run=False)
    assert calls["presence"] == []     # a declared-gone actor needs no read
    repo, file, status, expected, kw = calls["set_status"][0]
    assert (repo, file, status, expected) == ("R", "A.md", "Queued", "Queued")
    assert kw["assigned_to"] == "robert"
    assert "claude-cloud" in kw["note"] and "offline" in kw["note"]
    assert out["reassigned"] == ["R/A.md: claude-cloud -> robert"]


def test_a_live_lane_offline_by_presence_is_reassigned(tmp_path):
    reads = []
    sm, calls = seams(presence=lambda: reads.append(1) or {
        "devin-tower": NOW - timedelta(days=5)})
    row = d("R", "A.md", "Approved", assigned="devin-tower")
    out = _sweep(tmp_path, [row], sm,
                 ownership_sweep=True, ownership_sweep_dry_run=False)
    assert reads == [1]
    repo, file, status, expected, kw = calls["set_status"][0]
    assert (repo, file, status, expected) == ("R", "A.md", "Approved", "Approved")
    assert kw["assigned_to"] == "robert" and "last seen" in kw["note"]
    assert out["reassigned"] == ["R/A.md: devin-tower -> robert"]


def test_a_live_installs_row_is_left_alone(tmp_path):
    sm, calls = seams(presence=lambda: {"devin-laptop": NOW})
    out = _sweep(tmp_path, [d("R", "A.md", "Queued", assigned="devin-laptop")],
                 sm, ownership_sweep=True, ownership_sweep_dry_run=False)
    assert calls["set_status"] == [] and out["reassigned"] == []


def test_the_configured_reassign_target_wins(tmp_path):
    sm, calls = seams()
    out = _sweep(tmp_path, [d("R", "A.md", "Queued", assigned="gone-lane")],
                 sm, ownership_sweep=True, ownership_sweep_dry_run=False,
                 ownership_offline_actors=["gone-lane"],
                 ownership_reassign_to="devin-laptop")
    assert calls["set_status"][0][4]["assigned_to"] == "devin-laptop"
    assert out["reassigned"] == ["R/A.md: gone-lane -> devin-laptop"]


@pytest.mark.parametrize("facts", [{"unpushed": 1}, {"dirty": True}])
def test_an_offline_owner_with_unpublished_work_is_held(tmp_path, facts):
    # The reassign holds on unpushed or uncommitted work - a pushed branch
    # (ahead but nothing unpushed) does not, the work is already safe.
    sm, calls = seams(worktree_dir=lambda r, b: Path("wt"),
                      unpushed=lambda w: facts.get("unpushed", 0),
                      dirty=lambda w: facts.get("dirty", False))
    out = _sweep(tmp_path, [d("R", "A.md", "Queued", assigned="claude-cloud")],
                 sm, ownership_sweep=True, ownership_sweep_dry_run=False)
    assert calls["set_status"] == [] and len(out["unsafe"]) == 1
    assert "R/A.md" in out["unsafe"][0]


def test_pushed_commits_do_not_hold_a_reassign(tmp_path):
    sm, calls = seams(worktree_dir=lambda r, b: Path("wt"),
                      ahead=lambda w, b: 5)          # pushed: unpushed == 0
    out = _sweep(tmp_path, [d("R", "A.md", "Queued", assigned="claude-cloud")],
                 sm, ownership_sweep=True, ownership_sweep_dry_run=False)
    assert len(calls["set_status"]) == 1
    assert out["reassigned"] == ["R/A.md: claude-cloud -> robert"]


def test_a_reassign_refusal_is_logged_counted_and_not_retried(tmp_path):
    sm, calls = seams(set_status=lambda r, f, s, e, **kw:
                      calls["set_status"].append((r, f, s, e, kw))
                      or {"error": "Queued -> Queued is not yours to write"})
    out = _sweep(tmp_path, [d("R", "A.md", "Queued", assigned="claude-cloud")],
                 sm, ownership_sweep=True, ownership_sweep_dry_run=False)
    assert len(calls["set_status"]) == 1              # never retried in-tick
    assert out["reassigned"] == [] and len(out["refused"]) == 1


# --- every non-owned state and the whole-pass guard ---------------------------


def test_done_review_draft_canceled_are_never_an_owners_problem(tmp_path):
    sm, calls = seams()
    rows = [d("R", f"{i}.md", label, assigned="claude-cloud")
            for i, label in enumerate(("Review", "Done", "Draft", "Canceled"))]
    out = _sweep(tmp_path, rows, sm,
                 ownership_sweep=True, ownership_sweep_dry_run=False)
    assert calls["set_status"] == [] and calls["worktree_dir"] == []


def test_a_broken_pass_is_an_error_never_a_lost_tick(tmp_path):
    # A seam that raises mid-row is recorded in `errors`; the sweep itself
    # still returns its dict.
    sm, _ = seams(last_log_at=lambda log: (_ for _ in ()).throw(
        RuntimeError("disk gone")))
    out = _sweep(tmp_path, [d("R", "A.md", "In progress")], sm,
                 ownership_sweep=True, ownership_sweep_dry_run=False)
    assert len(out["errors"]) == 1 and "ownership sweep failed" in out["errors"][0]
