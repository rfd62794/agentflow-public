"""Smart-kill: the evidence tiers, the autosave->terminate->audit order, the
never-kill list and the opt-in worktree cleanup - all under fake seams;
nothing here touches a real process, repo or clock."""

import os
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import kill
from agentflow_loop.config import Limits

NOW = datetime(2026, 9, 23, 10, 0)
OLD = "2026-09-23T08:00:00"           # older than the 20-minute window
YOUNG = "2026-09-23T09:55:00"         # inside it
STALE = (NOW - timedelta(minutes=40)).timestamp()
FRESH = (NOW - timedelta(minutes=5)).timestamp()


def rec(file="D.md", pid=1000, repo="R", started=OLD, **kw):
    run = {"repo": repo, "file": file, "agent": "devin", "pid": pid,
           "started": started, "log": f"{repo}_{file}.log"}
    run.update(kw)
    return run


def directive(status="In progress", branch="directive/r-d", repo="R", name="D.md",
              base_branch=None, base_commit=None):
    return SimpleNamespace(repo=repo, path=Path(f"C:/ws/{repo}/docs/directives/{name}"),
                           queue_label=status, explicit_status=status,
                           branch=branch, title=name,
                           base_branch=base_branch, base_commit=base_commit)


def eval_seams(**over):
    """The read-only seams evaluate() consumes; every leg defaults to quiet."""
    base = dict(
        pid_alive=lambda pid, proc_started=None: True,
        directive=lambda repo, file: None,
        install_name=lambda: "test-install",
        is_protected=lambda repo: False,
        log_mtime=lambda path: None,
        branch_tip_ts=lambda repo, branch: None,
        worktree_for=lambda run, d: None,
        worktree_activity=lambda path, cutoff: False,
        resources_ok=lambda: (True, ""),
        stalled_minutes=20, max_concurrent=1, kill_order=kill.DEFAULT_KILL_ORDER,
    )
    base.update(over)
    return SimpleNamespace(**base)


def tiers(decisions):
    return [d.tier for d in decisions]


# --- tier classification ------------------------------------------------------


def test_a_dead_pid_is_never_tiered():
    """Dead pids are the spawn-death watchdog's business, not smart-kill's."""
    seams = eval_seams(pid_alive=lambda pid, proc_started=None: False)
    assert kill.evaluate(NOW, [rec()], seams) == []


def test_tier_a_orphan_when_the_status_moved_on():
    """Review/Blocked/Done/Superseded + a live pid = the run ended and its
    process lingers: kill, and leave the directive's status alone."""
    d = directive(status="Review")
    seams = eval_seams(directive=lambda repo, file: d)
    out = kill.evaluate(NOW, [rec()], seams)
    assert len(out) == 1 and out[0].tier == "A" and out[0].kill
    assert "Review" in out[0].evidence and out[0].branch == "directive/r-d"


def test_approved_row_with_a_dispatcher_launched_live_run_is_tier_c_not_a():
    """2026-10-26 rollback-stranded shape: the stale-marker sweep wrote the
    row back to Approved but the dispatch's own `launched pid=` line is the
    log's newest dispatcher word and it names THIS run's pid - escalate,
    never kill."""
    d = directive(status="Approved")
    log = ("2026-10-26 15:08 · dispatcher · In progress → Approved — "
           "dispatch rolled back: stale dispatch marker (stage provision)",
           "2026-10-26 15:13 · dispatcher · launched pid=1000; worktree C:/wt/R--r-d")
    seams = eval_seams(directive=lambda repo, file: d,
                       status_log=lambda dd: log)
    out = kill.evaluate(NOW, [rec()], seams)
    assert out[0].tier == "C" and out[0].escalate and not out[0].kill
    assert "rollback-stranded" in out[0].evidence


def test_approved_row_naming_a_different_pid_is_still_tier_a():
    """A launch line exists but names another run's pid - this run is a
    genuine orphan under the Approved row and dies as tier A."""
    d = directive(status="Approved")
    log = ("2026-10-26 15:13 · dispatcher · launched pid=4242; worktree C:/wt",)
    seams = eval_seams(directive=lambda repo, file: d,
                       status_log=lambda dd: log)
    out = kill.evaluate(NOW, [rec()], seams)          # this run is pid 1000
    assert out[0].tier == "A" and out[0].kill


def test_review_row_with_a_live_run_is_still_tier_a():
    """Even when the log carries this run's own launch line, a terminal row
    (Review here) is a real orphan - the carve-out is Approved only."""
    d = directive(status="Review")
    log = ("2026-10-26 15:13 · dispatcher · launched pid=1000; worktree C:/wt",)
    seams = eval_seams(directive=lambda repo, file: d,
                       status_log=lambda dd: log)
    out = kill.evaluate(NOW, [rec()], seams)
    assert out[0].tier == "A" and out[0].kill


def test_tier_b_needs_all_three_quiet_legs():
    d = directive()
    wt = Path("/wt/R--r-d")
    seams = eval_seams(
        directive=lambda repo, file: d,
        log_mtime=lambda p: STALE,
        branch_tip_ts=lambda repo, branch: STALE,
        worktree_for=lambda run, dd: wt,
        worktree_activity=lambda p, cutoff: False)
    out = kill.evaluate(NOW, [rec()], seams)
    assert out[0].tier == "B" and out[0].kill


def test_tier_c_when_some_legs_show_life():
    """Fresh log but no commits: a long test run looks exactly like this -
    escalate, never kill."""
    d = directive()
    seams = eval_seams(
        directive=lambda repo, file: d,
        log_mtime=lambda p: FRESH,
        branch_tip_ts=lambda repo, branch: STALE,
        worktree_for=lambda run, dd: Path("/wt/R--r-d"),
        worktree_activity=lambda p, cutoff: False)
    out = kill.evaluate(NOW, [rec()], seams)
    assert out[0].tier == "C" and out[0].escalate and not out[0].kill
    assert "quiet log" in out[0].missing


def test_tier_c_when_only_worktree_shows_life():
    d = directive()
    seams = eval_seams(
        directive=lambda repo, file: d,
        log_mtime=lambda p: STALE,
        branch_tip_ts=lambda repo, branch: STALE,
        worktree_for=lambda run, dd: Path("/wt/R--r-d"),
        worktree_activity=lambda p, cutoff: True)
    out = kill.evaluate(NOW, [rec()], seams)
    assert out[0].tier == "C" and "quiet worktree" in out[0].missing


def test_a_fully_live_run_is_ok_not_stalled():
    d = directive()
    seams = eval_seams(
        directive=lambda repo, file: d,
        log_mtime=lambda p: FRESH,
        branch_tip_ts=lambda repo, branch: FRESH,
        worktree_for=lambda run, dd: Path("/wt/R--r-d"),
        worktree_activity=lambda p, cutoff: True)
    out = kill.evaluate(NOW, [rec()], seams)
    assert out[0].tier == "ok" and not out[0].kill


def test_a_directive_that_cannot_be_found_is_ambiguous_not_orphaned():
    """No directive, no status: nothing proves the run ended - Tier C."""
    seams = eval_seams(directive=lambda repo, file: None)
    out = kill.evaluate(NOW, [rec()], seams)
    assert out[0].tier == "C" and out[0].escalate and not out[0].kill


def test_an_unreadable_branch_is_missing_evidence_not_quiet():
    """git cannot read the branch: 'no new commits' cannot be proven, so the
    leg fails and the run is ambiguous - never a kill on a guess."""
    d = directive()
    seams = eval_seams(
        directive=lambda repo, file: d,
        log_mtime=lambda p: STALE,
        branch_tip_ts=lambda repo, branch: None,        # unreadable
        worktree_for=lambda run, dd: Path("/wt/R--r-d"),
        worktree_activity=lambda p, cutoff: False)
    out = kill.evaluate(NOW, [rec()], seams)
    assert out[0].tier == "C" and "no new commits" in out[0].missing


# --- the never-kill list --------------------------------------------------------


def test_a_young_run_survives_even_a_moved_status():
    """A run younger than stalled_minutes is exempt - a run that just reported
    Review may still be shutting itself down."""
    d = directive(status="Review")
    seams = eval_seams(directive=lambda repo, file: d)
    out = kill.evaluate(NOW, [rec(started=YOUNG)], seams)
    assert out[0].tier == "exempt" and not out[0].kill


def test_a_run_recorded_by_another_install_survives():
    d = directive(status="Review")
    seams = eval_seams(directive=lambda repo, file: d,
                       install_name=lambda: "test-install")
    out = kill.evaluate(NOW, [rec(install="peer-install")], seams)
    assert out[0].tier == "exempt" and not out[0].kill


def test_a_protected_repos_run_survives():
    d = directive(status="Review", repo="ProtectedLists", name="D.md")
    seams = eval_seams(directive=lambda repo, file: d,
                       is_protected=lambda repo: repo == "ProtectedLists")
    out = kill.evaluate(NOW, [rec(repo="ProtectedLists")], seams)
    assert out[0].tier == "exempt" and not out[0].kill


def test_an_unrecorded_pid_is_invisible():
    """Only runs.jsonl records are ever evaluated: a directive In progress
    with no run record produces no decision and no pid is ever probed."""
    seams = eval_seams(pid_alive=lambda pid, proc_started=None: (_ for _ in ()).throw(AssertionError("probed")))
    assert kill.evaluate(NOW, [], seams) == []


# --- tier D: pressure triage ----------------------------------------------------


def _saturated(**over):
    return eval_seams(resources_ok=lambda: (False, "sustained CPU 95% over the 80% ceiling"),
                      max_concurrent=1, **over)


def test_tier_d_kills_lowest_value_first_until_within_cap():
    """Over cap AND saturated: auto dies before web, web before framework;
    oldest first within a kind."""
    d = directive()
    runs = [rec("Auto_Tidy.md", pid=1, started="2026-09-23T07:00:00"),
            rec("Web_Polish.md", pid=2, started="2026-09-23T08:00:00"),
            rec("Framework_Core.md", pid=3, started="2026-09-23T06:00:00")]
    # Every leg shows life - these are healthy runs; only pressure kills them.
    seams = _saturated(
        directive=lambda repo, file: d,
        log_mtime=lambda p: FRESH,
        branch_tip_ts=lambda repo, branch: FRESH,
        worktree_for=lambda run, dd: Path("/wt/x"),
        worktree_activity=lambda p, cutoff: True)
    out = kill.evaluate(NOW, runs, seams)
    killed = [x.run["file"] for x in out if x.kill]
    assert killed == ["Auto_Tidy.md", "Web_Polish.md"]     # 3 live - 1 cap = 2 kills
    assert all(x.tier == "D" for x in out if x.kill)
    assert next(x for x in out if x.run["file"] == "Framework_Core.md").tier == "ok"


def test_tier_d_oldest_first_within_a_kind():
    d = directive()
    runs = [rec("Auto_New.md", pid=1, started="2026-09-23T09:00:00"),
            rec("Auto_Old.md", pid=2, started="2026-09-23T07:00:00")]
    seams = _saturated(
        directive=lambda repo, file: d,
        log_mtime=lambda p: FRESH,
        branch_tip_ts=lambda repo, branch: FRESH,
        worktree_for=lambda run, dd: Path("/wt/x"),
        worktree_activity=lambda p, cutoff: True)
    out = kill.evaluate(NOW, runs, seams)
    assert [x.run["file"] for x in out if x.kill] == ["Auto_Old.md"]


def test_tier_d_needs_saturation():
    """Over cap but the box is fine: nobody dies."""
    d = directive()
    runs = [rec("Auto_A.md", pid=1), rec("Auto_B.md", pid=2)]
    seams = eval_seams(
        directive=lambda repo, file: d,
        log_mtime=lambda p: FRESH,
        branch_tip_ts=lambda repo, branch: FRESH,
        worktree_for=lambda run, dd: Path("/wt/x"),
        worktree_activity=lambda p, cutoff: True,
        resources_ok=lambda: (True, ""), max_concurrent=1)
    out = kill.evaluate(NOW, runs, seams)
    assert not any(x.kill for x in out)


def test_tier_d_never_kills_the_ambiguous():
    """Tier C is on the never-kill list even under pressure - ambiguity
    escalates, it never kills. Run A is plainly healthy (every leg alive);
    run B is ambiguous (stale log, live branch and worktree)."""
    d = directive()
    runs = [rec("Auto_A.md", pid=1), rec("Web_B.md", pid=2)]
    seams = _saturated(
        directive=lambda repo, file: d,
        log_mtime=lambda p: FRESH if "Auto" in str(p) else STALE,
        branch_tip_ts=lambda repo, branch: FRESH,
        worktree_for=lambda run, dd: Path("/wt") / str(run["file"]),
        worktree_activity=lambda p, cutoff: True)
    out = kill.evaluate(NOW, runs, seams)
    by_file = {x.run["file"]: x for x in out}
    assert by_file["Auto_A.md"].kill and by_file["Auto_A.md"].tier == "D"
    assert by_file["Web_B.md"].tier == "C" and not by_file["Web_B.md"].kill


def test_kind_buckets():
    assert kill._kind(rec("Auto_X.md")) == "auto"
    assert kill._kind(rec("Web_Polish.md")) == "web"
    assert kill._kind(rec("UI_Refresh.md")) == "web"
    assert kill._kind(rec("Anything.md", repo="AgentFlow")) == "framework"
    assert kill._kind(rec("Devin_Harness_Fix.md")) == "framework"
    assert kill._kind(rec("Ordinary_Work.md")) == "generic"


# --- the kill sequence: autosave -> terminate -> audit --------------------------


def settings(tmp_path, **kw):
    sd = tmp_path / "state"
    base = dict(name="test-install", workspace=tmp_path / "ws", state_dir=sd,
                protected=frozenset(), limits=Limits(max_concurrent_agents=1),
                log_file=sd / "agentflow.log", dispatch_logs=sd / "dispatch_logs",
                kill={"enabled": True, "stalled_minutes": 20, "grace_seconds": 0,
                      "kill_order": kill.DEFAULT_KILL_ORDER})
    base.update(kw)
    return SimpleNamespace(**base)


def sweep_seams(records, **over):
    """Every seam _kill_one and evaluate touch, with a recorded call order."""
    calls = {"order": [], "kills": [], "marked": [], "statuses": [], "notes": []}
    git_impl = over.get("git")

    def git(repo, *args):
        if git_impl:                     # the caller's fake logs its own calls
            return git_impl(repo, *args)
        calls["order"].append(f"git {' '.join(args)}")
        return (0, "")

    ns = SimpleNamespace(
        run_records=lambda: records,
        pid_alive=over.get("pid_alive", lambda pid, proc_started=None: pid in {r.get("pid") for r in records}),
        directive=lambda repo, file: over.get("dirs", {}).get((repo.lower(), file.lower())),
        install_name=lambda: "test-install",
        is_protected=lambda repo: repo in over.get("protected", frozenset()),
        log_mtime=lambda p: over.get("mtimes", {}).get(p, STALE),
        branch_tip_ts=lambda repo, branch: over.get("tips", {}).get((repo, branch), STALE),
        worktree_for=lambda run, d: over.get("wts", {}).get((run.get("repo"), run.get("file"))),
        worktree_activity=lambda p, cutoff: over.get("activity", {}).get(str(p), False),
        resources_ok=lambda: over.get("resources", (True, "")),
        stalled_minutes=20, max_concurrent=over.get("cap", 1),
        kill_order=kill.DEFAULT_KILL_ORDER,
        git=git,
        worktrees_root=lambda: over.get("wt_root", Path("/wt")),
        unlink_dirs=lambda p: calls["order"].append(f"unlink {Path(p).name}") or [],
        directive_for_shell=lambda repo, slug: next(
            (d for d in over.get("dirs", {}).values()
             if str(getattr(d, "repo", "")).lower() == str(repo).lower()
             and str(getattr(d, "branch", "") or "").split("/", 1)[-1] == slug),
            None),
        repos=lambda: over.get("repos", ()),
        directive_for_branch=lambda repo, branch: [
            d for d in over.get("dirs", {}).values()
            if str(getattr(d, "repo", "") or "").lower() == str(repo).lower()
            and str(getattr(d, "branch", "") or "") == branch],
        verdict=over.get("verdict", lambda *a, **k: SimpleNamespace(
            kind="unmerged", reason="")),
        merged=over.get("merged", lambda *a, **k: False),
        recorded_head=over.get("recorded_head", lambda d: None),
        default_branch=over.get("default_branch", lambda repo_root: "main"),
        push=lambda *a: calls["order"].append("push") or (True, ""),
        terminate=lambda pid: calls["order"].append("terminate") or True,
        kill=lambda pid: calls["order"].append("force-kill") or True,
        sleep=lambda s: None,
        set_status=lambda *a, **k: calls["statuses"].append((a, k)) or {},
        mark_run=lambda run, tier, ev, at: calls["marked"].append((run, tier, ev)),
    )
    ns.calls = calls
    return ns


def _stalled_b(tmp_path, **over):
    """A fully-stalled In progress run: all three legs quiet -> Tier B, plus a
    real worktree dir so handoff._commit_wip's is_dir() check lets the
    autosave path actually run."""
    wt_root = tmp_path / "wt"
    (wt_root / "R--r-d").mkdir(parents=True, exist_ok=True)
    return sweep_seams(
        [rec()],
        dirs={("r", "d.md"): directive()},
        wts={("R", "D.md"): wt_root / "R--r-d"},
        wt_root=wt_root,
        **over)


def test_enabled_false_short_circuits_everything(tmp_path):
    def boom():
        raise AssertionError("run_records read while disabled")
    s = settings(tmp_path, kill={"enabled": False})
    seams = sweep_seams([rec()])
    seams.run_records = boom
    out = kill.sweep(s, SimpleNamespace(), NOW, seams=seams)
    assert out == {"killed": [], "escalated": [], "errors": [],
                   "reaped": [], "reported": [], "branches_deleted": [],
                   "branches_kept": [], "pruned": []}


def test_no_kill_table_is_disabled(tmp_path):
    s = settings(tmp_path)
    del s.kill
    out = kill.sweep(s, SimpleNamespace(), NOW, seams=sweep_seams([rec()]))
    assert out["killed"] == []


def test_the_kill_sequence_is_autosave_then_terminate_then_audit(tmp_path):
    order = []
    def git(repo, *args):
        order.append(f"git {' '.join(args)}")
        return (0, " M file.py") if args == ("status", "--porcelain") else (0, "")
    seams = _stalled_b(tmp_path, git=git)
    seams.calls["order"] = order
    seams.mark_run = lambda *a: order.append("mark-run")
    notes = []
    kill.sweep(settings(tmp_path), SimpleNamespace(), NOW, notify_fn=notes.append, seams=seams)
    assert order[:4] == ["git status --porcelain", "git add -A",
                         "git commit -m wip: smart-kill autosave",
                         "git ls-remote origin refs/heads/directive/r-d"]
    assert "terminate" in order and order.index("terminate") > 3
    assert order.index("mark-run") > order.index("terminate")
    assert notes and "smart-kill tier B" in notes[0]


def test_a_clean_worktree_skips_the_commit_but_still_terminates(tmp_path):
    order = []
    def git(repo, *args):
        order.append(f"git {' '.join(args)}")
        return (0, "")            # clean
    seams = _stalled_b(tmp_path, git=git)
    seams.calls["order"] = order
    kill.sweep(settings(tmp_path), SimpleNamespace(), NOW, seams=seams)
    # Clean tree: no commit, and the remote check only runs after a commit.
    # The fake pid never exits, so grace_seconds=0 ends in the force-kill.
    assert order == ["git status --porcelain", "terminate", "force-kill"]
    assert seams.calls["marked"][0][1] == "B"
    assert "autosave clean" in seams.calls["marked"][0][2]


def test_the_wip_commit_pushes_only_to_an_existing_remote_branch(tmp_path):
    pushed = []
    def git(repo, *args):
        if args == ("status", "--porcelain"):
            return (0, " M x")
        if args[:1] == ("ls-remote",):
            return (0, "abc123 refs/heads/directive/r-d")
        return (0, "")
    seams = _stalled_b(tmp_path, git=git)
    seams.push = lambda *a: pushed.append(a) or (True, "")
    kill.sweep(settings(tmp_path), SimpleNamespace(), NOW, seams=seams)
    assert pushed and pushed[0][1] == "origin"


def test_autosave_pushes_a_directive_branch_the_remote_never_saw(tmp_path):
    """A fresh directive branch has no remote ref for ls-remote to find -
    creating it on the canonical remote is the whole point: a commit-only
    autosave under a force kill is exactly the WIP-loss shape."""
    pushed = []
    def git(repo, *args):
        return (0, " M x") if args == ("status", "--porcelain") else (0, "")
    seams = _stalled_b(tmp_path, git=git)
    seams.push = lambda *a: pushed.append(a) or (True, "")
    kill.sweep(settings(tmp_path), SimpleNamespace(), NOW, seams=seams)
    assert pushed and pushed[0][2] == \
        "refs/heads/directive/r-d:refs/heads/directive/r-d"


def test_no_remote_branch_means_no_push(tmp_path):
    """Only directive/ branches may be created remotely (the 2026-10-26
    rollback-hardening directive) - every other branch keeps the old
    never-create rule: no remote ref, no push, 'committed'."""
    pushed = []
    seams = sweep_seams([rec()], git=lambda repo, *a: (0, ""))
    seams.push = lambda *a: pushed.append(a) or (True, "")
    out = kill._push_existing(settings(tmp_path), "R", "feature/x", seams)
    assert out == "committed" and pushed == []


def test_tier_b_blocks_the_directive_with_the_evidence(tmp_path):
    seams = _stalled_b(tmp_path)
    kill.sweep(settings(tmp_path), SimpleNamespace(), NOW, seams=seams)
    args, kw = seams.calls["statuses"][0]
    assert args == ("R", "D.md", "Blocked", "In progress")
    assert "smart-kill tier B" in kw["note"]


def test_tier_a_kills_without_touching_the_directive_status(tmp_path):
    seams = sweep_seams([rec()], dirs={("r", "d.md"): directive(status="Review")})
    kill.sweep(settings(tmp_path), SimpleNamespace(), NOW, seams=seams)
    assert "terminate" in seams.calls["order"]
    assert seams.calls["statuses"] == []          # status already moved - left alone
    assert seams.calls["marked"][0][1] == "A"


def test_tier_a_does_not_force_kill_when_autosave_is_commit_only(tmp_path):
    """The autosave committed but the push failed: the WIP exists only as a
    local commit in a worktree a reap could then take. The graceful half may
    run; seams.kill stays holstered and the run escalates once instead."""
    killed = []
    def git(repo, *args):
        return (0, " M x") if args == ("status", "--porcelain") else (0, "")
    wt_root = tmp_path / "wt"
    (wt_root / "R--r-d").mkdir(parents=True, exist_ok=True)
    seams = sweep_seams(
        [rec()],
        git=git,
        dirs={("r", "d.md"): directive(status="Review")},
        wts={("R", "D.md"): wt_root / "R--r-d"},
        wt_root=wt_root,
        pid_alive=lambda pid, proc_started=None: True)
    seams.push = lambda *a: (False, "non-fast-forward")
    seams.kill = lambda pid: killed.append(pid) or True
    out = kill.sweep(settings(tmp_path), SimpleNamespace(), NOW, seams=seams)
    assert killed == []                            # seams.kill never ran
    assert "terminate" in seams.calls["order"]     # graceful may still run
    assert out["killed"] == [] and out["escalated"] == ["R/D.md@1000"]
    marked = seams.calls["marked"][0]
    assert "commit-only" in marked[2] and "ended held" in marked[2]


def test_a_held_tier_a_announces_once_not_every_tick(tmp_path):
    """The deduped tier-C line: a 5-minute tick must not re-announce a held
    force kill while the autosave stays unpushed."""
    def git(repo, *args):
        return (0, " M x") if args == ("status", "--porcelain") else (0, "")
    wt_root = tmp_path / "wt"
    (wt_root / "R--r-d").mkdir(parents=True, exist_ok=True)
    seams = sweep_seams(
        [rec()],
        git=git,
        dirs={("r", "d.md"): directive(status="Review")},
        wts={("R", "D.md"): wt_root / "R--r-d"},
        wt_root=wt_root,
        pid_alive=lambda pid, proc_started=None: True)
    seams.push = lambda *a: (False, "offline")
    s = settings(tmp_path)
    notes = []
    kill.sweep(s, SimpleNamespace(), NOW, notify_fn=notes.append, seams=seams)
    kill.sweep(s, SimpleNamespace(), NOW + timedelta(minutes=5),
               notify_fn=notes.append, seams=seams)
    held_notes = [n for n in notes if "force kill held" in n]
    assert len(held_notes) == 1


def test_grace_expires_then_force_kills(tmp_path):
    seams = _stalled_b(tmp_path, pid_alive=lambda pid, proc_started=None: True)      # never exits
    s = settings(tmp_path, kill={"enabled": True, "grace_seconds": 0})
    kill.sweep(s, SimpleNamespace(), NOW, seams=seams)
    assert seams.calls["order"][-2:] == ["terminate", "force-kill"]


def test_a_run_that_exits_in_grace_is_never_forced(tmp_path):
    alive = {"pid": True}
    def pid_alive(pid, proc_started=None):
        return alive["pid"]
    def terminate(pid):
        alive["pid"] = False
        seams.calls["order"].append("terminate")
        return True
    seams = _stalled_b(tmp_path)
    seams.pid_alive = pid_alive
    seams.terminate = terminate
    s = settings(tmp_path, kill={"enabled": True, "grace_seconds": 30})
    kill.sweep(s, SimpleNamespace(), NOW, seams=seams)
    assert "force-kill" not in seams.calls["order"]


def test_tier_c_emits_the_escalate_line_and_no_kill(tmp_path):
    seams = sweep_seams(
        [rec()],
        dirs={("r", "d.md"): directive()},
        mtimes={"R_D.md.log": FRESH},          # log fresh, other legs quiet
    )
    notes = []
    s = settings(tmp_path)
    out = kill.sweep(s, SimpleNamespace(), NOW, notify_fn=notes.append, seams=seams)
    assert out["escalated"] == ["R/D.md@1000"]
    assert "terminate" not in seams.calls["order"] and seams.calls["marked"] == []
    assert len(notes) == 1 and "possibly stalled" in notes[0] and "1000" in notes[0]
    assert "missing" in notes[0] or "quiet log" in notes[0]


def test_a_tier_c_run_escalates_only_once(tmp_path):
    seams = sweep_seams([rec()], dirs={("r", "d.md"): directive()},
                        mtimes={"R_D.md.log": FRESH})
    notes = []
    s = settings(tmp_path)
    kill.sweep(s, SimpleNamespace(), NOW, notify_fn=notes.append, seams=seams)
    kill.sweep(s, SimpleNamespace(), NOW + timedelta(minutes=5),
               notify_fn=notes.append, seams=seams)
    assert len(notes) == 1            # the state file holds it to one announce


def test_kills_are_marked_in_runs_jsonl(tmp_path):
    s = settings(tmp_path)
    s.dispatch_logs.mkdir(parents=True)
    runs_file = s.dispatch_logs / "runs.jsonl"
    runs_file.write_text('{"repo": "R", "file": "D.md", "agent": "devin",'
                         ' "pid": 1000, "started": "2026-09-23T08:00:00",'
                         ' "log": "x.log"}\n', encoding="utf-8")
    seams = _stalled_b(tmp_path)
    real_mark = lambda run, tier, ev, at: kill._mark_run(runs_file, run, tier, ev, at)
    seams.mark_run = real_mark
    kill.sweep(s, SimpleNamespace(), NOW, seams=seams)
    import json as _json
    lines = [l for l in runs_file.read_text(encoding="utf-8").splitlines() if l.strip()]
    mark = _json.loads(lines[-1])
    assert mark["smart_kill"] == "tier B" and mark["pid"] == 1000
    assert "started" not in mark       # a marker is not a new run (budget reader skips it)
    assert "ended" in mark and "evidence" in mark


def test_the_sweep_survives_a_broken_records_read(tmp_path):
    seams = sweep_seams([])
    seams.run_records = lambda: 1 / 0
    out = kill.sweep(settings(tmp_path), SimpleNamespace(), NOW, seams=seams)
    assert out["errors"] and out["killed"] == []


# --- wiring: queue_maintenance carries the sweep --------------------------------


def test_queue_maintenance_runs_the_sweep_under_the_tick_lock(tmp_path, monkeypatch):
    from agentflow_loop import tick
    seen = {}
    monkeypatch.setattr(kill, "sweep",
                        lambda s, deps, now, notify_fn=None, seams=None:
                        seen.update(settings=s, notify=notify_fn)
                        or {"killed": ["R/D.md"], "escalated": ["R/C.md@7"], "errors": []})
    s = SimpleNamespace(protected=frozenset(), limits=Limits(max_concurrent_agents=1))
    deps = SimpleNamespace(directives=lambda: [], last_runs=lambda: {},
                           pid_alive=lambda pid, proc_started=None: False,
                           set_status=lambda *a, **k: {},
                           redispatch=lambda repo, file: {})
    out = tick.queue_maintenance(s, deps, NOW, 0, notify_fn=lambda t: "sent")
    assert out["killed"] == ["R/D.md"] and out["escalated"] == ["R/C.md@7"]
    assert seen["settings"] is s


def test_a_sweep_that_raises_is_an_error_not_a_crash(tmp_path, monkeypatch):
    from agentflow_loop import tick
    def boom(*a, **k):
        raise RuntimeError("sweep blew up")
    monkeypatch.setattr(kill, "sweep", boom)
    s = SimpleNamespace(protected=frozenset(), limits=Limits(max_concurrent_agents=1))
    deps = SimpleNamespace(directives=lambda: [], last_runs=lambda: {},
                           pid_alive=lambda pid, proc_started=None: False,
                           set_status=lambda *a, **k: {},
                           redispatch=lambda repo, file: {})
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert any("smart-kill" in e for e in out["errors"])


# --- the cleanup: post-kill reap + the orphan-shell sweep ---------------------
# [kill] cleanup_worktrees, off by default: a killed run's worktree is unlinked
# then `git worktree remove`d (the branch stays - it IS the saved work), and
# shells under .worktrees/ are reaped on evidence, reported on ambiguity.


def cleanup_cfg():
    return {"enabled": True, "stalled_minutes": 20, "grace_seconds": 0,
            "kill_order": kill.DEFAULT_KILL_ORDER, "cleanup_worktrees": True}


def _kill_then_dead(seams, order):
    """pid_alive that flips when terminate lands - the shape a graceful exit
    leaves for the reap gate."""
    alive = {"on": True}
    seams.pid_alive = lambda pid, proc_started=None: alive["on"]

    def terminate(pid):
        alive["on"] = False
        order.append("terminate")
        return True
    seams.terminate = terminate


def test_a_killed_runs_worktree_is_unlinked_then_removed(tmp_path):
    """The reap hooks in after terminate + audit, once the WIP commit exists:
    junctions unlinked, then git worktree remove - the branch is never deleted."""
    order = []

    def git(repo, *args):
        order.append(f"git {' '.join(args)}")
        return (0, " M file.py") if args == ("status", "--porcelain") else (0, "")
    seams = _stalled_b(tmp_path, git=git)
    seams.calls["order"] = order
    _kill_then_dead(seams, order)
    seams.unlink_dirs = lambda p: order.append(f"unlink {Path(p).name}") \
        or ["node_modules"]
    out = kill.sweep(settings(tmp_path, kill=cleanup_cfg()),
                     SimpleNamespace(), NOW, seams=seams)
    commit_i = order.index("git commit -m wip: smart-kill autosave")
    unlink_i = order.index("unlink R--r-d")
    rm_i = next(i for i, a in enumerate(order)
                if a.startswith("git worktree remove --force"))
    assert commit_i < order.index("terminate") < unlink_i < rm_i
    assert not any(a.startswith("git branch") for a in order)
    assert out["reaped"] == ["R/D.md: reaped"]
    assert not (tmp_path / "wt" / "R--r-d").exists()


def test_tier_a_reaps_without_touching_the_directive_status(tmp_path):
    order = []

    def git(repo, *args):
        order.append(f"git {' '.join(args)}")
        return (0, "")
    wt_root = tmp_path / "wt"
    (wt_root / "R--r-d").mkdir(parents=True)
    seams = sweep_seams([rec()], dirs={("r", "d.md"): directive(status="Review")},
                        git=git, wt_root=wt_root)
    seams.calls["order"] = order
    _kill_then_dead(seams, order)
    out = kill.sweep(settings(tmp_path, kill=cleanup_cfg()),
                     SimpleNamespace(), NOW, seams=seams)
    assert any(a.startswith("git worktree remove --force") for a in order)
    assert seams.calls["statuses"] == []          # the status already moved
    assert out["reaped"] == ["R/D.md: reaped"]


def test_a_failed_wip_commit_never_removes_the_worktree(tmp_path):
    """An unsaved tree is evidence, not a shell: a failed WIP commit leaves
    the worktree standing."""
    order = []

    def git(repo, *args):
        order.append(f"git {' '.join(args)}")
        if args == ("status", "--porcelain"):
            return (0, " M x")
        if args and args[0] == "commit":
            return (1, "commit failed")
        return (0, "")
    seams = _stalled_b(tmp_path, git=git)
    seams.calls["order"] = order
    _kill_then_dead(seams, order)
    out = kill.sweep(settings(tmp_path, kill=cleanup_cfg()),
                     SimpleNamespace(), NOW, seams=seams)
    assert "autosave failed" in seams.calls["marked"][0][2]
    assert not any("worktree remove" in a or a.startswith("unlink")
                   for a in order)
    assert out["reaped"] == []
    assert (tmp_path / "wt" / "R--r-d").is_dir()


def test_no_reap_while_the_pid_is_still_alive(tmp_path):
    """A forced kill the pid survived: the tree is still occupied - keep it."""
    order = []

    def git(repo, *args):
        order.append(f"git {' '.join(args)}")
        return (0, "")
    seams = _stalled_b(tmp_path, git=git, pid_alive=lambda pid, proc_started=None: True)
    seams.calls["order"] = order
    out = kill.sweep(settings(tmp_path, kill=cleanup_cfg()),
                     SimpleNamespace(), NOW, seams=seams)
    assert "force-kill" in order
    assert not any("worktree remove" in a or a.startswith("unlink")
                   for a in order)
    assert out["reaped"] == []
    assert (tmp_path / "wt" / "R--r-d").is_dir()


def test_the_shell_sweep_removes_clean_shells_and_reports_dirty_ones(tmp_path):
    """Five shell shapes: clean terminal (removed), dirty with a dead recorded
    run (autosaved, then removed), dirty with no run record (reported, never
    touched), git-unreadable junction shell (links dropped, removed when empty),
    and In progress (skipped outright)."""
    wt_root = tmp_path / "wt"
    for name in ("R--r-done", "R--r-save", "R--r-orphan",
                 "R--r-bare", "R--r-live"):
        (wt_root / name).mkdir(parents=True)
    dirs = {("r", "done.md"): directive(status="Done", branch="directive/r-done",
                                       name="Done.md"),
            ("r", "save.md"): directive(status="Blocked", branch="directive/r-save",
                                        name="Save.md"),
            ("r", "orphan.md"): directive(status="Blocked",
                                         branch="directive/r-orphan",
                                         name="Orphan.md"),
            ("r", "live.md"): directive(status="In progress",
                                       branch="directive/r-live", name="Live.md")}
    order = []

    def git(repo, *args):
        order.append(f"{Path(repo).name}: {' '.join(args)}")
        name = str(repo)
        if args == ("status", "--porcelain"):
            if name.endswith(("r-save", "r-orphan")):
                return (0, " M x")
            if name.endswith("r-bare"):
                return (1, "not a git repository")
            return (0, "")
        return (0, "")
    # The dead run record is what makes r-save's dirt the autosave's business;
    # r-orphan has none, so its dirt is a report, never a delete.
    seams = sweep_seams([rec("Save.md", pid=0)], dirs=dirs, git=git,
                        wt_root=wt_root)
    notes = []
    s = settings(tmp_path, kill=cleanup_cfg())
    out = kill.sweep(s, SimpleNamespace(), NOW, notify_fn=notes.append,
                     seams=seams)
    assert set(out["reaped"]) == {"R--r-done", "R--r-save", "R--r-bare"}
    assert not (wt_root / "R--r-done").exists()
    assert not (wt_root / "R--r-save").exists()      # autosave committed, then gone
    assert not (wt_root / "R--r-bare").exists()
    assert (wt_root / "R--r-orphan").is_dir() and (wt_root / "R--r-live").is_dir()
    assert out["reported"] == ["R--r-orphan: dirty, no run record, no live pid"]
    assert len(notes) == 1 and "possibly orphaned worktree" in notes[0]
    # the orphan saw one read (git status) and nothing else: no unlink, no
    # remove, no autosave commit; the live shell was not even statused
    assert [a for a in order if "r-orphan" in a] == ["R--r-orphan: status --porcelain"]
    assert not any("r-live" in a for a in order)
    # and the announce is once-only across sweeps
    kill.sweep(s, SimpleNamespace(), NOW + timedelta(minutes=5),
               notify_fn=notes.append, seams=seams)
    assert len(notes) == 1


def test_the_shell_sweep_never_reaps_a_prewarm_slot(tmp_path):
    """A parked pool slot is dispatcher infrastructure, not a shell: the
    _prewarm/ nesting already wins the `--` rule (the _orphans/ precedent),
    and a top-level dir carrying the .agentflow-prewarm marker is skipped by
    the explicit guard - the same contract janitor's D2 reaper must honour."""
    wt_root = tmp_path / "wt"
    pool_slot = wt_root / "_prewarm" / "R--0"
    pool_slot.mkdir(parents=True)
    (pool_slot / ".agentflow-prewarm").write_text("slot", encoding="utf-8")
    marker_dir = wt_root / "R--r-pool"           # the marker guard at top level
    marker_dir.mkdir()
    (marker_dir / ".agentflow-prewarm").write_text("slot", encoding="utf-8")
    (wt_root / "R--r-done").mkdir()              # control: an ordinary dead shell
    dirs = {("r", "done.md"): directive(status="Done", branch="directive/r-done",
                                        name="Done.md")}
    order = []

    def git(repo, *args):
        order.append(f"{Path(repo).name}: {' '.join(args)}")
        return (0, "")

    seams = sweep_seams([], dirs=dirs, git=git, wt_root=wt_root)
    out = kill.sweep(settings(tmp_path, kill=cleanup_cfg()),
                     SimpleNamespace(), NOW, seams=seams)
    assert out["reaped"] == ["R--r-done"]        # the control still goes
    assert not any("r-pool" in a or "_prewarm" in a for a in order)
    assert marker_dir.is_dir() and pool_slot.is_dir()
    assert not any("r-pool" in r or "_prewarm" in r for r in out["reported"])


def _junction(target: Path, link: Path):
    """A directory link at `link` pointing at `target` - mklink /J on Windows,
    a symlink elsewhere."""
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                       check=True, capture_output=True)
    else:
        os.symlink(target, link, target_is_directory=True)


def test_the_main_checkout_is_never_a_candidate(tmp_path):
    """A '<repo>--<slug>' entry that resolves INTO the repo's real checkout is
    not a shell: resolved paths are compared, not names."""
    main = tmp_path / "ws" / "R"
    main.mkdir(parents=True)
    wt_root = tmp_path / "wt"
    wt_root.mkdir()
    _junction(main, wt_root / "R--r-x")
    order = []

    def git(repo, *args):
        order.append(f"{repo}: {' '.join(args)}")
        return (0, "")
    d = directive(status="Blocked", branch="directive/r-x", name="X.md")
    seams = sweep_seams([], dirs={("r", "x.md"): d}, git=git, wt_root=wt_root)
    s = settings(tmp_path, kill=cleanup_cfg())
    out = kill.sweep(s, SimpleNamespace(), NOW, seams=seams)
    assert out["reaped"] == [] and out["reported"] == []
    assert not any("r-x" in a for a in order)       # never even statused
    assert main.is_dir() and (wt_root / "R--r-x").exists()
    # the same guard on the post-kill reap path
    assert kill._reap(s, "R", "directive/r-x", seams).startswith("kept")
    assert main.is_dir()


def test_the_default_unlink_seam_drops_a_pool_venv_junction(tmp_path):
    """The kill path's real `unlink_dirs` seam (not a fake) must release a
    `[janitor.venv_share]` junction before `git worktree remove` runs - the
    pooled .venv is the one link `shared_dirs` deliberately skips."""
    from directive_queue_mcp import venv_pool
    wt = tmp_path / "Repo--slug"
    wt.mkdir()
    (wt / "uv.lock").write_text("locked")
    pool_venv = tmp_path / "state" / venv_pool.POOL_DIR / "Repo-abc" / ".venv"
    pool_venv.mkdir(parents=True)
    (pool_venv / "dep.py").write_text("x")
    assert venv_pool.link_venv(pool_venv, wt)

    assert kill._default_unlink_dirs(wt) == [".venv"]

    assert not (wt / ".venv").exists()
    assert (pool_venv / "dep.py").is_file()      # the shared pool survived


def test_cleanup_worktrees_false_changes_nothing(tmp_path):
    """Default posture: no reap and no shell sweep - the kill sequence is
    exactly what it was, and a clean shell under .worktrees/ is left alone."""
    order = []
    wt_root = tmp_path / "wt"
    (wt_root / "R--r-shell").mkdir(parents=True)

    def git(repo, *args):
        order.append(f"{Path(repo).name}: {' '.join(args)}")
        return (0, "")
    seams = _stalled_b(tmp_path, git=git)
    seams.calls["order"] = order
    _kill_then_dead(seams, order)
    seams.directive_for_shell = lambda repo, slug: (_ for _ in ()).throw(
        AssertionError("shell lookup while cleanup is off"))
    seams.unlink_dirs = lambda p: (_ for _ in ()).throw(
        AssertionError("unlinked while cleanup is off"))
    seams.repos = lambda: (_ for _ in ()).throw(
        AssertionError("branch sweep ran while cleanup is off"))
    out = kill.sweep(settings(tmp_path), SimpleNamespace(), NOW, seams=seams)
    assert out["killed"] == ["R/D.md"]
    assert not any("worktree remove" in a for a in order)
    assert (wt_root / "R--r-shell").is_dir()
    assert out["reaped"] == [] and out["reported"] == []


# --- the branch reap: merged directive branches + stale registrations ------
# Same cleanup_worktrees opt-in. `git worktree prune` runs per repo first,
# then each directive/* branch needs both proofs - every claiming directive
# Done AND a `merged` verdict on the claimant's recorded evidence - before
# `git branch -d`; origin's copy goes on the same verdict.
# Kept branches report why.


def _branch_git(order, local=(), remote=(), prune_out="", delete_ok=True,
                origin_tip="a" * 40):
    """A git fake for the branch pass: logs every call, answers the prune and
    the local/remote branch listings, lets `branch -d` succeed or refuse, and
    resolves origin/<branch> to `origin_tip` (None -> unresolvable)."""
    def git(repo, *args):
        order.append(f"{Path(repo).name}: {' '.join(args)}")
        if args[:1] == ("rev-parse",):
            return (0, origin_tip) if origin_tip else (1, "")
        if args[:2] == ("worktree", "prune"):
            return (0, prune_out)
        if args[:2] == ("branch", "--list"):
            return (0, "\n".join(local))
        if args[:3] == ("branch", "-r", "--list"):
            return (0, "\n".join(f"origin/{b}" for b in remote))
        if args[:2] == ("branch", "-d"):
            if delete_ok:
                return (0, "")
            return (1, "error: the branch is not fully merged")
        return (0, "")
    return git


def _branch_seams(tmp_path, dirs, git, **over):
    """Sweep seams for the branch pass: no runs, one repo named R."""
    over.setdefault("repos", ["R"])
    return sweep_seams([], dirs=dirs, git=git, **over)


def _v(kind, reason=""):
    return SimpleNamespace(kind=kind, reason=reason)


def test_a_done_directives_merged_branch_is_reaped(tmp_path):
    """Done + verdict `merged`: `branch -d` lands, and with no origin ref the
    pass stops there - the remote list is checked, nothing is pushed."""
    order = []
    dirs = {("r", "done.md"): directive(status="Done", branch="directive/r-done",
                                       name="Done.md", base_commit="abc123")}
    proofs = []
    seams = _branch_seams(
        tmp_path, dirs, _branch_git(order, local=["directive/r-done"]),
        verdict=lambda root, d, base: proofs.append((d, base)) or _v("merged"))
    out = kill.sweep(settings(tmp_path, kill=cleanup_cfg()),
                     SimpleNamespace(), NOW, seams=seams)
    assert "R: branch -d directive/r-done" in order
    assert out["branches_deleted"] == ["R/directive/r-done"]
    assert out["branches_kept"] == []
    # the verdict was asked once, on the claiming directive against its base
    (d, base), = proofs
    assert d.branch == "directive/r-done" and base == "main"


def test_a_done_directives_unmerged_branch_is_kept(tmp_path):
    """verdict `unmerged`: `branch -d` is never even tried - the refusal is
    the backstop, not the plan."""
    order = []
    dirs = {("r", "done.md"): directive(status="Done", branch="directive/r-done",
                                       name="Done.md")}
    seams = _branch_seams(tmp_path, dirs,
                          _branch_git(order, local=["directive/r-done"]),
                          verdict=lambda *a, **k: _v("unmerged"))
    out = kill.sweep(settings(tmp_path, kill=cleanup_cfg()),
                     SimpleNamespace(), NOW, seams=seams)
    assert not any("branch -d" in a for a in order)
    assert out["branches_deleted"] == []
    assert out["branches_kept"] == ["R/directive/r-done: not merged into main"]


def test_a_done_directives_unknown_verdict_keeps_and_names_why(tmp_path):
    """verdict `unknown`: kept, never deleted, and the kept line carries the
    verdict's reason - an unverifiable state authorizes nothing."""
    order = []
    dirs = {("r", "done.md"): directive(status="Done", branch="directive/r-done",
                                       name="Done.md")}
    seams = _branch_seams(
        tmp_path, dirs, _branch_git(order, local=["directive/r-done"]),
        verdict=lambda *a, **k: _v("unknown", "recorded Head commit aabb0011 "
                                   "is not present locally"))
    out = kill.sweep(settings(tmp_path, kill=cleanup_cfg()),
                     SimpleNamespace(), NOW, seams=seams)
    assert not any("branch -d" in a for a in order)
    assert out["branches_deleted"] == []
    assert out["branches_kept"] == [
        "R/directive/r-done: cannot verify merge state: recorded Head "
        "commit aabb0011 is not present locally"]


def test_a_branch_with_no_readable_merge_state_is_kept(tmp_path):
    """verdict() throwing is missing evidence, not a merge: kept, never deleted."""
    order = []
    dirs = {("r", "done.md"): directive(status="Done", branch="directive/r-done",
                                       name="Done.md")}

    def boom(*a, **k):
        raise RuntimeError("git died")
    seams = _branch_seams(tmp_path, dirs,
                          _branch_git(order, local=["directive/r-done"]),
                          verdict=boom)
    out = kill.sweep(settings(tmp_path, kill=cleanup_cfg()),
                     SimpleNamespace(), NOW, seams=seams)
    assert not any("branch -d" in a for a in order)
    assert out["branches_deleted"] == []
    assert out["branches_kept"] == ["R/directive/r-done: merge state unreadable"]


def test_a_branch_whose_directive_is_not_done_is_kept(tmp_path):
    """Review is work in progress until proven saved: no merge check, no
    delete - the kept line says who still claims the branch."""
    order = []
    dirs = {("r", "open.md"): directive(status="Review",
                                       branch="directive/r-open", name="Open.md")}
    called = []
    seams = _branch_seams(
        tmp_path, dirs, _branch_git(order, local=["directive/r-open"]),
        verdict=lambda *a, **k: called.append(a) or _v("merged"))
    out = kill.sweep(settings(tmp_path, kill=cleanup_cfg()),
                     SimpleNamespace(), NOW, seams=seams)
    assert called == [] and not any("branch -d" in a for a in order)
    assert out["branches_kept"] == ["R/directive/r-open: Open.md is Review"]


def test_a_branch_shared_with_an_open_directive_is_kept(tmp_path):
    """Every claimant must be Done: a branch one Done and one Review directive
    both record is kept - the open claim is the proof the work may still grow."""
    order = []
    dirs = {("r", "done.md"): directive(status="Done", branch="directive/r-sh",
                                       name="Done.md"),
            ("r", "open.md"): directive(status="In progress",
                                       branch="directive/r-sh", name="Open.md")}
    seams = _branch_seams(tmp_path, dirs,
                          _branch_git(order, local=["directive/r-sh"]),
                          verdict=lambda *a, **k: _v("merged"))
    out = kill.sweep(settings(tmp_path, kill=cleanup_cfg()),
                     SimpleNamespace(), NOW, seams=seams)
    assert not any("branch -d" in a for a in order)
    assert out["branches_deleted"] == []
    assert out["branches_kept"] == ["R/directive/r-sh: Open.md is In progress"]


def test_a_branch_no_directive_claims_is_kept(tmp_path):
    """A directive/* branch with no directive behind it cannot be proven
    saved - kept and reported, never guessed at."""
    order = []
    seams = _branch_seams(tmp_path, {},
                          _branch_git(order, local=["directive/r-lost"]),
                          verdict=lambda *a, **k: _v("merged"))
    out = kill.sweep(settings(tmp_path, kill=cleanup_cfg()),
                     SimpleNamespace(), NOW, seams=seams)
    assert not any("branch -d" in a for a in order)
    assert out["branches_kept"] == ["R/directive/r-lost: no directive claims it"]


def test_branch_d_refusal_is_the_backstop(tmp_path):
    """merged verdict but git still refuses (checked out, stale HEAD): kept,
    and origin is left alone with it - a kept local keeps its remote twin."""
    order = []
    dirs = {("r", "done.md"): directive(status="Done", branch="directive/r-done",
                                       name="Done.md")}
    seams = _branch_seams(
        tmp_path, dirs,
        _branch_git(order, local=["directive/r-done"],
                    remote=["directive/r-done"], delete_ok=False),
        verdict=lambda *a, **k: _v("merged"))
    pushed = []
    seams.push = lambda *a: pushed.append(a) or (True, "")
    out = kill.sweep(settings(tmp_path, kill=cleanup_cfg()),
                     SimpleNamespace(), NOW, seams=seams)
    assert "R: branch -d directive/r-done" in order and pushed == []
    assert out["branches_deleted"] == []
    assert out["branches_kept"][0].startswith(
        "R/directive/r-done: branch -d refused:")


def test_the_origin_copy_goes_only_when_the_verdict_is_merged(tmp_path):
    """Done + verdict `merged` + origin tip == recorded head: branch -d and
    `push origin :ref` both land. `unmerged`: the one verdict keeps both."""
    dirs = {("r", "done.md"): directive(status="Done", branch="directive/r-done",
                                       name="Done.md")}
    # verdict merged, origin tip is the recorded head -> both refs deleted
    order, pushed = [], []
    seams = _branch_seams(
        tmp_path, dirs,
        _branch_git(order, local=["directive/r-done"],
                    remote=["directive/r-done"]),
        verdict=lambda *a, **k: _v("merged"),
        recorded_head=lambda d: "a" * 40)
    seams.push = lambda *a: pushed.append(a) or (True, "")
    out = kill.sweep(settings(tmp_path, kill=cleanup_cfg()),
                     SimpleNamespace(), NOW, seams=seams)
    assert pushed[0][2] == ":refs/heads/directive/r-done"
    assert out["branches_deleted"] == ["R/directive/r-done",
                                       "R/origin/directive/r-done"]
    # verdict unmerged -> both copies kept, no delete attempted
    order, pushed = [], []
    seams = _branch_seams(
        tmp_path, dirs,
        _branch_git(order, local=["directive/r-done"],
                    remote=["directive/r-done"]),
        verdict=lambda *a, **k: _v("unmerged"))
    seams.push = lambda *a: pushed.append(a) or (True, "")
    out = kill.sweep(settings(tmp_path, kill=cleanup_cfg()),
                     SimpleNamespace(), NOW, seams=seams)
    assert pushed == [] and not any("branch -d" in a for a in order)
    assert out["branches_deleted"] == []
    assert out["branches_kept"] == ["R/directive/r-done: not merged into main"]


def test_origin_kept_when_remote_tip_unmerged(tmp_path):
    """The recorded head is merged (local goes) but origin carries a LATER
    push that is neither the recorded head nor merged: origin is kept, with
    the reason, and nothing is pushed - unmerged work is never destroyed."""
    dirs = {("r", "done.md"): directive(status="Done", branch="directive/r-done",
                                       name="Done.md")}
    order, pushed, asked = [], [], []
    seams = _branch_seams(
        tmp_path, dirs,
        _branch_git(order, local=["directive/r-done"],
                    remote=["directive/r-done"], origin_tip="b" * 40),
        verdict=lambda *a, **k: _v("merged"),
        recorded_head=lambda d: "a" * 40,
        merged=lambda root, ref, base, bc=None: asked.append(ref) or False)
    seams.push = lambda *a: pushed.append(a) or (True, "")
    out = kill.sweep(settings(tmp_path, kill=cleanup_cfg()),
                     SimpleNamespace(), NOW, seams=seams)
    assert pushed == [] and asked == ["origin/directive/r-done"]
    assert out["branches_deleted"] == ["R/directive/r-done"]
    assert out["branches_kept"] == [
        "R/origin/directive/r-done: origin tip bbbbbbbb is not the recorded "
        "head and not merged into main"]


def test_origin_goes_when_a_later_tip_is_itself_merged(tmp_path):
    """Origin tip differs from the recorded head but the real-work test proves
    that tip merged too: the delete is safe and lands."""
    dirs = {("r", "done.md"): directive(status="Done", branch="directive/r-done",
                                       name="Done.md")}
    order, pushed = [], []
    seams = _branch_seams(
        tmp_path, dirs,
        _branch_git(order, remote=["directive/r-done"], origin_tip="b" * 40),
        verdict=lambda *a, **k: _v("merged"),
        recorded_head=lambda d: "a" * 40,
        merged=lambda root, ref, base, bc=None: True)
    seams.push = lambda *a: pushed.append(a) or (True, "")
    out = kill.sweep(settings(tmp_path, kill=cleanup_cfg()),
                     SimpleNamespace(), NOW, seams=seams)
    assert pushed[0][2] == ":refs/heads/directive/r-done"
    assert out["branches_deleted"] == ["R/origin/directive/r-done"]


def test_origin_kept_when_its_tip_cannot_be_resolved(tmp_path):
    """No readable origin tip (never fetched, rev-parse fails): never fail
    open - origin is kept with the reason and nothing is pushed."""
    dirs = {("r", "done.md"): directive(status="Done", branch="directive/r-done",
                                       name="Done.md")}
    order, pushed = [], []
    seams = _branch_seams(
        tmp_path, dirs,
        _branch_git(order, local=["directive/r-done"],
                    remote=["directive/r-done"], origin_tip=None),
        verdict=lambda *a, **k: _v("merged"),
        recorded_head=lambda d: "a" * 40,
        merged=lambda *a, **k: True)
    seams.push = lambda *a: pushed.append(a) or (True, "")
    out = kill.sweep(settings(tmp_path, kill=cleanup_cfg()),
                     SimpleNamespace(), NOW, seams=seams)
    assert pushed == []
    assert out["branches_deleted"] == ["R/directive/r-done"]
    assert out["branches_kept"] == [
        "R/origin/directive/r-done: origin tip unresolvable"]


def test_a_remote_only_branch_is_reaped_on_the_same_verdict(tmp_path):
    """No local twin (deleted by hand) but origin still carries the branch:
    Done + verdict `merged` -> `push origin :ref`, no `branch -d` at all."""
    order, pushed = [], []
    dirs = {("r", "done.md"): directive(status="Done", branch="directive/r-gone",
                                       name="Done.md")}
    seams = _branch_seams(tmp_path, dirs,
                          _branch_git(order, remote=["directive/r-gone"]),
                          verdict=lambda *a, **k: _v("merged"),
                          recorded_head=lambda d: "a" * 40)
    seams.push = lambda *a: pushed.append(a) or (True, "")
    out = kill.sweep(settings(tmp_path, kill=cleanup_cfg()),
                     SimpleNamespace(), NOW, seams=seams)
    assert not any("branch -d" in a for a in order)
    assert pushed[0][2] == ":refs/heads/directive/r-gone"
    assert out["branches_deleted"] == ["R/origin/directive/r-gone"]


def test_worktree_prune_reports_what_git_removed(tmp_path):
    """`git worktree prune -v` per repo: git decides what is prunable and the
    verbose lines are the report. A prune failure is an error, not a crash."""
    order = []
    seams = _branch_seams(
        tmp_path, {},
        _branch_git(order, prune_out="Removing worktrees/R--dead: gitdir file "
                                     "points to non-existent location"))
    out = kill.sweep(settings(tmp_path, kill=cleanup_cfg()),
                     SimpleNamespace(), NOW, seams=seams)
    assert out["pruned"] == ["R: Removing worktrees/R--dead: gitdir file "
                             "points to non-existent location"]
    assert "R: worktree prune -v" in order
    order = []
    seams = _branch_seams(tmp_path, {},
                          _branch_git(order))
    seams.git = lambda repo, *a: (1, "lock held") if a[:2] == ("worktree", "prune") \
        else (0, "")
    out = kill.sweep(settings(tmp_path, kill=cleanup_cfg()),
                     SimpleNamespace(), NOW, seams=seams)
    assert out["errors"] == ["R: worktree prune failed: lock held"]


def test_a_protected_repo_is_never_branch_swept(tmp_path):
    """Protected repos are never dispatched and never reaped: no prune, no
    branch list, nothing."""
    order = []
    seams = _branch_seams(tmp_path, {},
                          _branch_git(order, local=["directive/x-y"]),
                          repos=["R", "ProtectedLists"],
                          protected={"ProtectedLists"},
                          verdict=lambda *a, **k: _v("merged"))
    out = kill.sweep(settings(tmp_path, kill=cleanup_cfg()),
                     SimpleNamespace(), NOW, seams=seams)
    assert not any("ProtectedLists" in a for a in order)


# --- the manual kill: tier "M", the TUI runs pane's `k` --------------------------
# manual_kill builds the human's Decision and drives the same _kill_one - the
# autosave -> terminate -> audit -> queue-Blocked order is never reimplemented.


def test_manual_kill_runs_the_same_autosave_terminate_audit_sequence(tmp_path):
    order = []

    def git(repo, *args):
        order.append(f"git {' '.join(args)}")
        return (0, " M file.py") if args == ("status", "--porcelain") else (0, "")
    seams = _stalled_b(tmp_path, git=git)
    seams.calls["order"] = order
    default_mark = seams.mark_run

    def mark_run(*a):
        order.append("mark-run")
        default_mark(*a)
    seams.mark_run = mark_run
    out = kill.manual_kill(settings(tmp_path), SimpleNamespace(), rec(),
                           now=NOW, seams=seams)
    assert "killed" in out
    assert order[:3] == ["git status --porcelain", "git add -A",
                         "git commit -m wip: smart-kill autosave"]
    assert order.index("mark-run") > order.index("terminate") > 2
    assert seams.calls["marked"][0][1] == "M"


def test_manual_kill_blocks_the_directive_saying_a_human_asked(tmp_path):
    """Tier M lands in the B/D Blocked write - the evidence names the human and
    the pane, never a stall or pressure rule."""
    seams = _stalled_b(tmp_path)
    kill.manual_kill(settings(tmp_path), SimpleNamespace(), rec(), now=NOW, seams=seams)
    args, kw = seams.calls["statuses"][0]
    assert args == ("R", "D.md", "Blocked", "In progress")
    assert "tier M" in kw["note"] and "human" in kw["note"]
    assert "stalled" not in kw["note"] and "cap" not in kw["note"]


def test_manual_kill_refuses_a_live_pid_that_isnt_the_recorded_process(tmp_path):
    """The pane is live across machines: a local pid that the record's
    proc_started disproves is a reused or remote pid - never a kill target."""
    seams = sweep_seams([rec()],
                        pid_alive=lambda pid, proc_started=None: proc_started is None)
    out = kill.manual_kill(settings(tmp_path), SimpleNamespace(),
                           rec(proc_started=111.0), now=NOW, seams=seams)
    assert "not killed" in out
    assert seams.calls["order"] == [] and seams.calls["statuses"] == []


def test_manual_kill_never_targets_a_protected_repo(tmp_path):
    seams = sweep_seams([rec(repo="ProtectedLists")],
                        protected={"ProtectedLists"})
    out = kill.manual_kill(settings(tmp_path), SimpleNamespace(),
                           rec(repo="ProtectedLists"), now=NOW, seams=seams)
    assert "not killed" in out and seams.calls["order"] == []


def test_manual_kill_never_triggers_the_worktree_reap(tmp_path):
    """cleanup_worktrees is an opt-in sweep behaviour: a pane kill forces it off
    even when the install's [kill] table turns it on - no unlink, no remove."""
    order = []
    seams = _stalled_b(tmp_path)
    seams.calls["order"] = order
    _kill_then_dead(seams, order)        # the pid exits in grace -> reap would be eligible
    s = settings(tmp_path, kill={"enabled": True, "grace_seconds": 0,
                                 "cleanup_worktrees": True})
    out = kill.manual_kill(s, SimpleNamespace(), rec(), now=NOW, seams=seams)
    assert "killed" in out
    assert not any("worktree remove" in a or "unlink" in a for a in order)


# --- the aimed kill: kill_one, the chat verb and the /runs button ----------------
# kill_one resolves the one recorded run for <repo>/<file> and puts it through
# the same evaluate -> _kill_one path the sweep drives - every non-kill verdict
# comes back as a refusal in the verb's own words, never a bare-pid kill.


def test_kill_one_ends_a_stalled_run_through_the_same_sequence(tmp_path):
    """A fully-stalled In progress run is tier B like the sweep sees it:
    autosave, terminate, audit - and the mark names who aimed the kill."""
    order = []

    def git(repo, *args):
        order.append(f"git {' '.join(args)}")
        return (0, " M file.py") if args == ("status", "--porcelain") else (0, "")
    seams = _stalled_b(tmp_path, git=git)
    seams.calls["order"] = order
    default_mark = seams.mark_run

    def mark_run(*a):
        order.append("mark-run")
        default_mark(*a)
    seams.mark_run = mark_run
    out = kill.kill_one(settings(tmp_path), "R", "D.md", now=NOW, seams=seams)
    assert "killed pid 1000" in out and "tier B" in out
    assert order[:3] == ["git status --porcelain", "git add -A",
                         "git commit -m wip: smart-kill autosave"]
    assert order.index("mark-run") > order.index("terminate") > 2
    assert seams.calls["marked"][0][1] == "B"
    args, kw = seams.calls["statuses"][0]
    assert args == ("R", "D.md", "Blocked", "In progress")
    assert "asked for this run by name" in kw["note"]


def test_kill_one_ends_an_orphaned_run_without_touching_its_status(tmp_path):
    """Tier A like the sweep: the directive already moved on, so the kill
    leaves the status alone - only the lingering pid is ended."""
    seams = sweep_seams([rec()], dirs={("r", "d.md"): directive(status="Review")})
    out = kill.kill_one(settings(tmp_path), "R", "D.md", now=NOW, seams=seams)
    assert "killed pid 1000" in out and "tier A" in out
    assert "terminate" in seams.calls["order"]
    assert seams.calls["statuses"] == []
    assert seams.calls["marked"][0][1] == "A"


def test_kill_one_refuses_a_healthy_run(tmp_path):
    """Every leg shows life - the stall evidence does not hold, so the verb
    answers healthy and never reaches terminate."""
    seams = sweep_seams(
        [rec()],
        dirs={("r", "d.md"): directive()},
        mtimes={"R_D.md.log": FRESH},
        tips={("R", "directive/r-d"): FRESH},
        wts={("R", "D.md"): Path("/wt/x")},
        activity={str(Path("/wt/x")): True})
    out = kill.kill_one(settings(tmp_path), "R", "D.md", now=NOW, seams=seams)
    assert out.startswith("R/D.md: not killed - healthy")
    assert seams.calls["order"] == [] and seams.calls["statuses"] == []


def test_kill_one_refuses_an_ambiguous_run(tmp_path):
    """A quiet log with a live branch and worktree is the long-test-run shape:
    ambiguous is a human's call, never a kill."""
    seams = sweep_seams(
        [rec()],
        dirs={("r", "d.md"): directive()},
        mtimes={"R_D.md.log": FRESH},
        tips={("R", "directive/r-d"): STALE},
        wts={("R", "D.md"): Path("/wt/x")},
        activity={str(Path("/wt/x")): False})
    out = kill.kill_one(settings(tmp_path), "R", "D.md", now=NOW, seams=seams)
    assert "not killed" in out and "ambiguous" in out
    assert "terminate" not in seams.calls["order"]


def test_kill_one_refuses_a_run_nothing_recorded(tmp_path):
    """No runs.jsonl record for the name - there is nothing safe to aim at."""
    seams = sweep_seams([])
    out = kill.kill_one(settings(tmp_path), "R", "D.md", now=NOW, seams=seams)
    assert out == "R/D.md: not killed - not recorded in runs.jsonl"
    assert seams.calls["order"] == []


def test_kill_one_refuses_a_dead_recorded_pid(tmp_path):
    """The recorded pid is gone (or a recycled pid the proc_started check
    disproves): not stale at all - a dead run is the requeue path's case."""
    seams = sweep_seams([rec()], pid_alive=lambda pid, proc_started=None: False)
    out = kill.kill_one(settings(tmp_path), "R", "D.md", now=NOW, seams=seams)
    assert "not killed - not stale" in out and "not alive" in out
    assert seams.calls["order"] == []


def test_kill_one_refuses_a_young_run(tmp_path):
    """Younger than stalled_minutes is exempt even here - a run that just
    reported may still be shutting itself down."""
    seams = sweep_seams([rec(started=YOUNG)])
    out = kill.kill_one(settings(tmp_path), "R", "D.md", now=NOW, seams=seams)
    assert "not killed - not stale" in out and "stalled_minutes" in out
    assert seams.calls["order"] == []


def test_kill_one_never_kills_on_the_sweeps_pressure_call(tmp_path):
    """A tier-D verdict is a fleet headcount call, not a per-run verdict: the
    aimed kill refuses even when evaluate marks the run for triage."""
    seams = sweep_seams(
        [rec()],
        dirs={("r", "d.md"): directive()},
        mtimes={"R_D.md.log": FRESH},
        tips={("R", "directive/r-d"): FRESH},
        wts={("R", "D.md"): Path("/wt/x")},
        activity={str(Path("/wt/x")): True},
        cap=0, resources=(False, "saturated"))
    out = kill.kill_one(settings(tmp_path), "R", "D.md", now=NOW, seams=seams)
    assert "not killed - healthy" in out
    assert seams.calls["order"] == [] and seams.calls["statuses"] == []


def test_kill_one_aims_at_the_latest_record_for_the_file(tmp_path):
    """An older record under the same name is not the target: the verb resolves
    the recorded (latest) run, and a dead latest one refuses - it does not fall
    back to killing an earlier attempt."""
    seams = sweep_seams(
        [rec(pid=1000), rec(pid=2000)],
        dirs={("r", "d.md"): directive()},
        pid_alive=lambda pid, proc_started=None: pid == 1000)
    out = kill.kill_one(settings(tmp_path), "R", "D.md", now=NOW, seams=seams)
    assert "not killed" in out and "pid 2000 is not alive" in out
    assert seams.calls["order"] == []


def test_kill_one_survives_a_broken_records_read(tmp_path):
    seams = sweep_seams([])
    seams.run_records = lambda: 1 / 0
    out = kill.kill_one(settings(tmp_path), "R", "D.md", now=NOW, seams=seams)
    assert "not killed" in out and "unreadable" in out


def test_kill_one_never_triggers_the_worktree_reap(tmp_path):
    """Same rule as the pane kill: cleanup_worktrees is sweep business, so the
    aimed kill forces it off even when the install's [kill] table turns it on."""
    order = []
    seams = _stalled_b(tmp_path)
    seams.calls["order"] = order
    _kill_then_dead(seams, order)        # the pid exits in grace -> reap would be eligible
    s = settings(tmp_path, kill={"enabled": True, "grace_seconds": 0,
                                 "cleanup_worktrees": True})
    out = kill.kill_one(s, "R", "D.md", now=NOW, seams=seams)
    assert "killed" in out
    assert not any("worktree remove" in a or "unlink" in a for a in order)
