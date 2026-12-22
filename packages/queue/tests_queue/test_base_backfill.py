"""Base commit backfill - the ruler already_on_main measures a landing against.

Rows that reached In progress, Review or Blocked by a road that never recorded
a `Base commit` row (a self-claiming assignee's claim, a retry on a branch cut
before the row existed, a hand-written Review) leave already_on_main.verdict
answering "none" forever: Free_Model_Quota_Gate carried a Head commit and no
Base commit, so its landed work could never be proven.

These fixtures build the real git shapes - a work branch cut from main, real
commits on it, optionally a merge commit folding it back - and exercise the
derivation, the write paths that now record the ruler, the historical-row
backfill and the tick's probe ordering against the real service and store.
"""

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import tick
from directive_queue_mcp import (already_on_main, base_backfill, config,
                                 queue_block as qb, runner, service, store)
from tests_queue.conftest import run_git


class FakeProc:
    """Stands in for the Popen runner.launch returns: a pid plus a pollable
    exit code (None = still running). Same stand-in test_service uses."""
    def __init__(self, pid, exit_code=None):
        self.pid = pid
        self._exit_code = exit_code
    def poll(self):
        return self._exit_code


@pytest.fixture
def ws(repo, tmp_path, monkeypatch):
    """test_service's fixture, replicated: the queue writes in these tests go
    through the same seams (WORKSPACE_ROOT, worktrees, no status commits, no
    real CLI launches)."""
    monkeypatch.setattr(config, "WORKSPACE_ROOT", repo.parent)
    monkeypatch.setattr(config, "WORKTREES_ROOT", tmp_path / "wt")
    monkeypatch.setattr(config, "DISPATCH_LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset())
    monkeypatch.setattr(config, "commit_status_enabled", lambda env=None: False)
    monkeypatch.setattr(config, "DEVIN_BASE_CONFIG", tmp_path / "no_such_devin_config.json")
    monkeypatch.setattr(runner, "resolve_cli", lambda agent: f"C:/bin/{agent}.exe")
    monkeypatch.setattr(runner, "SPAWN_CHECK_SECONDS", 0)
    launched = []
    monkeypatch.setattr(runner, "launch",
                        lambda cmd, cwd, log, **kw: launched.append((cmd, cwd)) or FakeProc(999))
    try:
        from devin_cli_mcp import dispatch as devin_dispatch, registry as devin_registry
    except ImportError:
        pass
    else:
        monkeypatch.setattr(devin_registry, "sessions_for", lambda wd: [])
        monkeypatch.setattr(devin_dispatch, "supervise_launched",
                            lambda *a, **k: SimpleNamespace(note=None))
    return repo, launched


def add_directive(repo, status=None, assigned=None, name="Phase_1_Directive.md",
                  base_commit=None, head_commit=None, branch=None,
                  base_branch=None, scope="work.txt"):
    """A directive with a queue block, committed and pushed - the claim checks
    read origin's copy, exactly like test_service's helper.

    `scope` renders the `<!-- scope: ... -->` marker the scope-strict landed
    verdict (PR 552) reads: _work_branch's real-work commit creates work.txt,
    so naming it is what lets a row prove its work landed. A marker glob needs
    no separator, which the `## Scope` section's path tokens would - work.txt
    sits at the repo root. Pass scope=None for a row that declares nothing."""
    path = repo / "docs" / "directives" / name
    body = "# Phase 1\n"
    if scope:
        body += f"\n<!-- scope: {scope} -->\n"
    if status:
        body += "\n" + qb.render(qb.QueueState(
            status, assigned, base_commit=base_commit, head_commit=head_commit,
            branch=branch, base_branch=base_branch)) + "\n"
    path.write_text(body, encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "directive")
    run_git(repo, "push", "-q", "origin", "main")
    return path


def _work_branch(repo, branch="directive/demo", *, merged=False, push=True):
    """A branch cut from main's current tip with one real-work commit on it -
    the shape every derivation measures. `merged` folds it back with a merge
    commit (the --no-ff landing shape); `push` publishes the branch. Returns
    (base, tip): the fork point and the branch tip."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", branch)
    (repo / "work.txt").write_text("real work\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "real work")
    tip = run_git(repo, "rev-parse", branch).strip()
    if push:
        run_git(repo, "push", "-q", "-u", "origin", branch)
    run_git(repo, "checkout", "-q", "main")
    if merged:
        run_git(repo, "merge", "-q", "--no-ff", "-m", f"merge {branch}", branch)
        run_git(repo, "push", "-q", "origin", "main")
    return base, tip


# --- derive_base: the git shapes -----------------------------------------------

def test_derive_base_is_the_fork_point_on_an_unmerged_branch(repo):
    base, tip = _work_branch(repo)
    sha, how = base_backfill.derive_base(repo, tip, "main")
    assert sha == base
    assert "merge-base" in how


def test_derive_base_walks_the_merge_commit_when_the_tip_is_an_ancestor(repo):
    """The landed shape: the tip is already an ancestor of main, so the plain
    merge-base is the tip itself and measures nothing. The derivation walks
    main's first-parent merges to the one that brought the tip in and takes the
    merge-base against that merge's first parent - the pre-merge main."""
    base, tip = _work_branch(repo, merged=True)
    sha, how = base_backfill.derive_base(repo, tip, "main")
    assert sha == base
    assert "^1" in how


def test_derive_base_refuses_a_fast_forwarded_tip(repo):
    """tip == main's tip: ancestor with no merge to measure - a fast-forwarded
    branch carries no boundary to record, so the answer is a refusal, not the
    tip itself (which would measure zero)."""
    _, tip = _work_branch(repo)
    run_git(repo, "merge", "-q", "--ff-only", "directive/demo")
    sha, why = base_backfill.derive_base(repo, tip, "main")
    assert sha is None and "no merge commit" in why


def test_derive_base_refuses_a_tip_on_the_first_parent_chain(repo):
    """A recorded tip that sits on main's own first-parent chain: a merge
    exists past it, but merge-base(tip, M^1) is the tip itself - still nothing
    to measure against."""
    _, _ = _work_branch(repo, push=False)
    (repo / "step.txt").write_text("main's own work\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "main advances")
    main_tip = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge directive/demo", "directive/demo")
    sha, why = base_backfill.derive_base(repo, main_tip, "main")
    assert sha is None and "tip itself" in why


def test_derive_base_never_raises_on_unresolvable_refs(repo):
    assert base_backfill.derive_base(repo, "refs/heads/nonexistent", "main")[0] is None
    assert base_backfill.derive_base(repo, "main", "refs/heads/nonexistent")[0] is None


def test_guarded_trips_when_a_base_is_already_recorded(repo):
    """The invariant every caller shares lives in one place: the assertion is
    what makes a call site that forgot its `not current.base_commit` check
    loud instead of silently overwriting the ruler."""
    recorded = "0" * 40
    state = qb.QueueState("Review", "devin", base_commit=recorded)
    with pytest.raises(AssertionError, match=recorded):
        base_backfill.guarded(repo, state, "main", "main")


# --- the write paths that record a Base commit --------------------------------

def test_a_review_write_records_a_derived_base_commit(ws):
    """A row driven to Review by hand (no dispatch ever wrote the ruler) gets
    its Base commit derived on the Review edge - from the remote tip the write
    just verified, against the merge target."""
    repo, _ = ws
    base, _ = _work_branch(repo)
    path = add_directive(repo, "In progress", "devin", branch="directive/demo")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Review",
                             "In progress", actor="devin")
    assert out["status"] == "Review", out
    state = store.read_state(path)
    assert state.base_commit == base
    assert "base commit derived:" in state.log[-1]


def test_a_review_write_never_overwrites_a_recorded_base(ws):
    """A recorded Base commit is kept even when it differs from what the
    derivation would produce - recorded here as the older root commit while
    the branch was cut from a later one."""
    repo, _ = ws
    older = run_git(repo, "rev-parse", "main").strip()   # the root commit
    (repo / "step.txt").write_text("step\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "main advances")
    base, _ = _work_branch(repo)
    assert base != older
    path = add_directive(repo, "In progress", "devin",
                         branch="directive/demo", base_commit=older)
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Review",
                             "In progress", actor="devin")
    assert out["status"] == "Review", out
    state = store.read_state(path)
    assert state.base_commit == older
    assert "base commit derived" not in state.log[-1]


def test_a_blocked_to_review_write_records_a_derived_base_commit(ws):
    """Free_Model_Quota_Gate's own road: a row pushed to Review straight out
    of Blocked, never dispatched. The Review edge derives the ruler from the
    remote tip it just verified, exactly as the In progress -> Review write."""
    repo, _ = ws
    base, _ = _work_branch(repo)
    path = add_directive(repo, "Blocked", "devin", branch="directive/demo")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Review",
                             "Blocked", actor="devin")
    assert out["status"] == "Review", out
    state = store.read_state(path)
    assert state.base_commit == base
    assert "base commit derived:" in state.log[-1]


def test_a_self_claim_records_a_derived_base_commit(ws):
    """claude-cloud works from a GitHub clone: its row is Approved with the
    branch already pushed, and the Approved -> In progress claim is the last
    write where the ruler can still be derived."""
    repo, _ = ws
    base, _ = _work_branch(repo)
    path = add_directive(repo, "Approved", "claude-cloud", branch="directive/demo")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "In progress",
                             "Approved", actor="claude-cloud")
    assert out["status"] == "In progress", out
    state = store.read_state(path)
    assert state.base_commit == base
    assert "base commit derived:" in state.log[-1]


def test_a_self_claim_never_overwrites_a_recorded_base(ws):
    repo, _ = ws
    older = run_git(repo, "rev-parse", "main").strip()
    (repo / "step.txt").write_text("step\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "main advances")
    base, _ = _work_branch(repo)
    assert base != older
    path = add_directive(repo, "Approved", "claude-cloud",
                         branch="directive/demo", base_commit=older)
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "In progress",
                             "Approved", actor="claude-cloud")
    assert out["status"] == "In progress", out
    state = store.read_state(path)
    assert state.base_commit == older


def test_a_retry_dispatch_derives_a_missing_base_commit(ws):
    """A retry on an existing branch whose first dispatch predates the Base
    commit row: the redispatch derives the fork point the branch was cut
    from instead of relaunching with no ruler."""
    repo, launched = ws
    base, _ = _work_branch(repo, push=False)
    path = add_directive(repo, "Approved", "claude", branch="directive/demo")
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert store.read_state(path).base_commit == base
    assert len(launched) == 1


def test_a_retry_dispatch_keeps_the_recorded_base_commit(ws):
    """A retry never rebases: the recorded base is carried forward exactly as
    the first dispatch left it."""
    repo, launched = ws
    older = run_git(repo, "rev-parse", "main").strip()
    (repo / "step.txt").write_text("step\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "main advances")
    base, _ = _work_branch(repo, push=False)
    assert base != older
    path = add_directive(repo, "Approved", "claude",
                         branch="directive/demo", base_commit=older)
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert store.read_state(path).base_commit == older
    assert len(launched) == 1


# --- service.backfill_base_commit: existing rows ------------------------------

def test_backfill_fills_a_review_row_from_its_recorded_head(ws):
    """The Free_Model_Quota_Gate shape: a Head commit recorded and no Base
    commit. The head sha is what the derivation measures even once the branch
    ref is gone - the merge-commit walk finds the fork point."""
    repo, _ = ws
    base, tip = _work_branch(repo, merged=True)
    path = add_directive(repo, "Review", "devin",
                         branch="directive/demo", head_commit=tip)
    out = service.backfill_base_commit("DemoRepo", "Phase_1_Directive.md")
    assert out.get("base_commit") == base, out
    state = store.read_state(path)
    assert state.status == "Review"
    assert state.base_commit == base
    assert "base commit derived:" in state.log[-1]
    # And the verdict that answered "none" on the empty row now reads the
    # landing: the branch's real work is an ancestor of the merge target.
    verdict = already_on_main.verdict(repo, state, "main", None,
                                      path.read_text(encoding="utf-8"))
    assert verdict.kind == "merged", verdict.reason


def test_backfill_lets_the_landed_verdict_read_merged(ws):
    """Before the backfill the row's scope-side proof is unprovable ("no Base
    commit recorded"); after it, already_on_main.verdict reads the landing.
    The merge_evidence verdict behind landed_sha needs no ruler at all here -
    the recorded Head commit is an ancestor outright - so the probe answers
    the tip sha both before and after the write."""
    repo, _ = ws
    base, tip = _work_branch(repo, merged=True)
    path = add_directive(repo, "Blocked", "devin",
                         branch="directive/demo", head_commit=tip)
    assert service.landed_sha("DemoRepo", "Phase_1_Directive.md") == tip
    out = service.backfill_base_commit("DemoRepo", "Phase_1_Directive.md")
    assert out.get("base_commit") == base, out
    assert service.landed_sha("DemoRepo", "Phase_1_Directive.md") == tip


def test_backfill_derives_from_the_branch_ref_when_no_head_commit(ws):
    """No Head commit recorded: the branch's resolved ref is the measured tip -
    remote-tracking first, the local branch when nothing pushed."""
    repo, _ = ws
    base, _ = _work_branch(repo, push=False)
    path = add_directive(repo, "In progress", "devin", branch="directive/demo")
    out = service.backfill_base_commit("DemoRepo", "Phase_1_Directive.md")
    assert out.get("base_commit") == base, out
    assert store.read_state(path).base_commit == base


def test_backfill_skips_a_row_that_already_has_a_base(ws):
    repo, _ = ws
    recorded = "0" * 40
    path = add_directive(repo, "Review", "devin",
                         branch="directive/demo", base_commit=recorded)
    out = service.backfill_base_commit("DemoRepo", "Phase_1_Directive.md")
    assert out.get("skipped"), out
    assert store.read_state(path).base_commit == recorded


def test_backfill_skips_a_status_that_cannot_land(ws):
    repo, _ = ws
    path = add_directive(repo, "Queued", "claude")
    out = service.backfill_base_commit("DemoRepo", "Phase_1_Directive.md")
    assert "not backfillable" in out.get("skipped", ""), out
    assert store.read_state(path).base_commit is None


def test_backfill_fabricates_nothing_when_there_is_nothing_to_measure(ws):
    """No branch and no head: there is no tip to derive from, so the row is
    reported skipped with the reason and stays without a base."""
    repo, _ = ws
    path = add_directive(repo, "Blocked", "devin")
    out = service.backfill_base_commit("DemoRepo", "Phase_1_Directive.md")
    assert out.get("skipped"), out
    assert store.read_state(path).base_commit is None


def test_backfill_reports_a_refusal_for_an_unmeasurable_shape(ws):
    """A head commit that is already on main's first-parent chain: the
    derivation refuses (nothing to measure against) and the row keeps no
    base - fail closed, never a guess."""
    repo, _ = ws
    _, _ = _work_branch(repo, merged=True)
    main_tip = run_git(repo, "rev-parse", "main").strip()
    path = add_directive(repo, "Blocked", "devin",
                         branch="directive/demo", head_commit=main_tip)
    out = service.backfill_base_commit("DemoRepo", "Phase_1_Directive.md")
    assert out.get("skipped"), out
    assert store.read_state(path).base_commit is None


def test_set_base_commit_refuses_a_row_that_already_has_a_base(repo):
    """The never-overwrite invariant enforced at the last write, not trusted
    to each caller."""
    path = add_directive(repo, "Review", "devin",
                         branch="directive/demo", base_commit="0" * 40)
    with pytest.raises(store.StoreError, match="already has a Base commit"):
        store.set_base_commit(path, repo, "1" * 40, "note", "actor")


# --- tick integration ----------------------------------------------------------

def _tick_d(path, label, base_commit=None, assigned="devin", branch="directive/demo"):
    """The scanner's DirectiveInfo shape queue_maintenance reads."""
    return SimpleNamespace(repo="DemoRepo", path=path, queue_label=label,
                           explicit_status=label, has_queue_block=True,
                           branch=branch, base_branch="main", title=path.name,
                           last_modified=datetime(2026, 9, 21).timestamp(),
                           assigned_to=assigned, queue_log=(),
                           base_commit=base_commit, depends_on=[])


def test_the_tick_backfills_then_surfaces_a_blocked_row_that_landed(ws):
    """End to end through the deps seam: the Blocked probe backfills the
    missing Base commit FIRST, then landed_sha's verdict can prove the merge -
    ordering is the point: before, the verdict read none and the row stayed."""
    repo, _ = ws
    base, tip = _work_branch(repo, merged=True)
    path = add_directive(repo, "Blocked", "devin",
                         branch="directive/demo", head_commit=tip)
    settings = SimpleNamespace(name="t",
                               limits=SimpleNamespace(max_concurrent_agents=1))
    deps = SimpleNamespace(
        directives=lambda: [_tick_d(path, "Blocked")],
        last_runs=lambda: {},
        service=service,
        set_status=lambda repo_, file, status, expected, **kw:
            service.set_status(repo_, file, status, expected,
                               actor="agentflow-tick", **kw))
    out = tick.queue_maintenance(settings, deps, datetime(2026, 10, 5, 10, 0), 0)
    assert out["surfaced"] == ["DemoRepo/Phase_1_Directive.md"], out
    state = store.read_state(path)
    assert state.status == "Review"
    assert state.base_commit == base


def test_the_tick_backfills_before_the_dead_run_merged_check(ws, monkeypatch):
    """The dead-run Review pass derives the missing base first too: an
    In progress row whose run died after its branch merged surfaces in
    Review, measured against the base the tick just recorded."""
    repo, _ = ws
    base, _ = _work_branch(repo, merged=True)
    path = add_directive(repo, "In progress", "claude", branch="directive/demo")
    # resume_logs reads the real install's devin log dir; silence means dead.
    from agentflow_loop import liveness
    monkeypatch.setattr(liveness, "recently_active", lambda *a, **k: False)
    settings = SimpleNamespace(name="t",
                               limits=SimpleNamespace(max_concurrent_agents=1))
    deps = SimpleNamespace(
        directives=lambda: [_tick_d(path, "In progress", assigned="claude")],
        last_runs=lambda: {("demorepo", "phase_1_directive.md"):
                           {"pid": 4242, "log": None,
                            "started": "2026-10-04T09:00:00"}},
        pid_alive=lambda pid: False,
        diagnose_run=lambda repo_, file, log: None,
        service=service,
        set_status=lambda repo_, file, status, expected, **kw:
            service.set_status(repo_, file, status, expected,
                               actor="agentflow-tick", **kw))
    out = tick.queue_maintenance(settings, deps, datetime(2026, 10, 5, 10, 0), 0)
    assert out["surfaced"] == ["DemoRepo/Phase_1_Directive.md"], out
    state = store.read_state(path)
    assert state.status == "Review"
    assert state.base_commit == base


def test_the_tick_logs_a_backfill_skip_and_probes_anyway(ws, monkeypatch):
    """Fail-soft: a refused derivation goes to the tick's own error channel and
    the landed probe still runs - one unreadable row must never stop the tick."""
    repo, _ = ws
    path = add_directive(repo, "Blocked", "devin")   # no branch, no head
    settings = SimpleNamespace(name="t",
                               limits=SimpleNamespace(max_concurrent_agents=1))
    deps = SimpleNamespace(
        directives=lambda: [_tick_d(path, "Blocked", branch=None)],
        last_runs=lambda: {},
        service=service,
        set_status=lambda *a, **k: {})
    out = tick.queue_maintenance(settings, deps, datetime(2026, 10, 5, 10, 0), 0)
    assert any("base backfill:" in line for line in out["errors"]), out
    assert out["surfaced"] == [] and out["blocked"] == []


def test_the_tick_skips_backfill_when_a_base_is_recorded(ws):
    """A row already carrying a Base commit is never re-derived: the probe
    runs straight to landed_sha without touching service.backfill."""
    repo, _ = ws
    _, tip = _work_branch(repo, merged=True)
    path = add_directive(repo, "Blocked", "devin",
                         branch="directive/demo", head_commit=tip,
                         base_commit="0" * 40)
    calls = []
    fake_svc = SimpleNamespace(
        backfill_base_commit=lambda *a: calls.append(a) or {},
        landed_sha=lambda repo_, file: None)
    settings = SimpleNamespace(name="t",
                               limits=SimpleNamespace(max_concurrent_agents=1))
    deps = SimpleNamespace(
        directives=lambda: [_tick_d(path, "Blocked", base_commit="0" * 40)],
        last_runs=lambda: {},
        service=fake_svc,
        set_status=lambda *a, **k: {})
    out = tick.queue_maintenance(settings, deps, datetime(2026, 10, 5, 10, 0), 0)
    assert calls == []
    assert not any("base backfill" in line for line in out["errors"])
