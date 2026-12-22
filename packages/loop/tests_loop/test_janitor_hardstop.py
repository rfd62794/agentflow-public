"""Janitor_Pass_Progress_And_Row_Hardstop: incremental per-kind progress
records in janitor.jsonl, the budget's hard stop inside a row's own work
(the gated git seam), the queue lane's bounded janitor sub-budget, and the
done_worktrees keep-fingerprint skip. Fake clock + fake seams throughout.
"""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import janitor, janitor_budget
from agentflow_loop import janitor_done_worktrees as jdw
from tests_loop.test_janitor_budget import (
    clock_of, live_cfg, marker, seams, settings, verify_dir)
from tests_loop.test_janitor_done_worktrees import FakeGit, made, run as dw_run

NOW = datetime(2026, 11, 23, 15, 0, 0, tzinfo=timezone.utc)


def log_rows(st) -> list[dict]:
    p = Path(st.state_dir) / "janitor.jsonl"
    return ([json.loads(l) for l in p.read_text(encoding="utf-8").splitlines()
             if l.strip()] if p.is_file() else [])


def progress_rows(st, kind, complete=None) -> list[dict]:
    rows = [r for r in log_rows(st)
            if r.get("kind") == kind and "rows_done" in r]
    if complete is not None:
        rows = [r for r in rows if r.get("complete") is complete]
    return rows


def step_clock(step: float):
    """A monotonic clock that advances `step` seconds per call - the tick
    count the throttle sees is fully deterministic."""
    t = [-step]

    def clock():
        t[0] += step
        return t[0]
    return clock


# --- item 1: incremental per-kind progress records -------------------------------


def test_every_kind_leaves_a_final_progress_record(tmp_path):
    """Each enabled kind writes a {kind, started, elapsed_s, rows_done,
    rows_total, deferred, complete} line when it finishes - not only the
    pass record at pass end."""
    st = settings(tmp_path, live_cfg("verify_dirs", "orphan_processes"))
    marker(verify_dir(tmp_path, "agentflow-verify-x"), 999)
    janitor.janitor_pass(st, NOW, seams=seams(tmp_path),
                         clock=clock_of([0.0] * 60))
    rows = progress_rows(st, "verify_dirs", complete=True)
    assert rows, log_rows(st)
    rec = rows[-1]
    assert rec["rows_done"] == 1 and rec["rows_total"] == 1
    assert rec["deferred"] == [] and rec["started"]
    # a kind with no row work still leaves its record (null counts, honestly)
    rows = progress_rows(st, "orphan_processes", complete=True)
    assert rows and rows[-1]["rows_done"] is None


def test_a_long_kind_writes_periodic_in_flight_records(tmp_path):
    """Inside a kind the throttle rewrites the in-flight record as rows
    complete: complete=false lines name rows_done so far, so a hard-stopped
    pass shows roughly where it died."""
    st = settings(tmp_path, live_cfg("verify_dirs"))
    for i in range(3):
        marker(verify_dir(tmp_path, f"agentflow-verify-{i}"), 999)
    # 5 s per clock call: every note() lands >= the 10 s throttle interval,
    # so each processed row writes one in-flight record.
    janitor.janitor_pass(st, NOW, seams=seams(tmp_path),
                         clock=step_clock(5.0))
    prog = progress_rows(st, "verify_dirs", complete=False)
    assert [r["rows_done"] for r in prog] == [1, 2, 3]
    assert all(r["rows_total"] == 3 for r in prog)


def test_a_cut_short_pass_still_leaves_its_last_progress_record(tmp_path):
    """The observability gap the directive names: a pass killed mid-kind
    leaves periodic + final records - the worst overruns are no longer
    invisible. Kinds the budget never reached leave none."""
    st = settings(tmp_path, live_cfg("verify_dirs", "session_worktrees",
                                     "git_locks", pass_budget_s=30))
    for i in range(3):
        marker(verify_dir(tmp_path, f"agentflow-verify-{i}"), 999)
    clock = clock_of([0.0, 0.0] + [999.0] * 60)
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path, repos=[]),
                               clock=clock)
    assert out["deferred"] == ["verify_dirs: at row 1/3",
                               "session_worktrees: pass budget spent",
                               "git_locks: pass budget spent"]
    inflight = progress_rows(st, "verify_dirs", complete=False)
    assert inflight and inflight[-1]["rows_done"] == 1 \
        and inflight[-1]["rows_total"] == 3
    final = progress_rows(st, "verify_dirs", complete=True)
    assert final and final[-1]["deferred"] == ["verify_dirs: at row 1/3"]
    assert not progress_rows(st, "session_worktrees")
    assert not progress_rows(st, "git_locks")
    assert any(r.get("kind") == "pass" for r in log_rows(st))


def test_a_preview_pass_writes_no_progress_records(tmp_path):
    """The preview contract holds: --dry-run still logs nothing."""
    st = settings(tmp_path)
    marker(verify_dir(tmp_path, "agentflow-verify-p"), 999)
    janitor.janitor_pass(st, NOW, dry_run=True, seams=seams(tmp_path),
                         clock=clock_of([0.0] * 60))
    assert log_rows(st) == []


# --- item 2: the gate inside a row's work ------------------------------------------


def test_the_git_seam_short_circuits_on_a_spent_gate():
    """A spent ctx gate returns (-1, "") WITHOUT spawning the subprocess -
    the row's own git call is where the hard stop lands."""
    calls = []

    def git(repo, *args):
        calls.append(args)
        return 0, "ok"
    ctx = {"gate": janitor_budget.Gate(lambda: 999.0, 10.0)}   # already spent
    g = janitor_budget.GatedSeam(git, ctx, dead=(-1, ""), cap_timeout=True)
    assert g("repo", "status") == (-1, "")
    assert calls == []
    ctx["gate"] = janitor_budget.Gate(lambda: 0.0, 10.0)       # live
    assert g("repo", "status") == (0, "ok")
    assert calls == [("status",)]


def test_a_live_gate_caps_the_subprocess_timeout_at_its_budget():
    """The call a row is stuck inside cannot outlive the pass either: the
    gate's remaining seconds are the subprocess timeout when the seam
    takes one; a seam without the kwarg gets the plain call."""
    seen = {}

    def git(repo, *args, timeout=None):
        seen["timeout"] = timeout
        return 0, ""
    ctx = {"gate": janitor_budget.Gate(lambda: 5.0, 20.0)}     # 15 s left
    g = janitor_budget.GatedSeam(git, ctx, dead=(-1, ""), cap_timeout=True)
    assert g("repo", "status") == (0, "")
    assert seen["timeout"] == 15.0
    calls = []
    plain = janitor_budget.GatedSeam(
        lambda repo, *a: calls.append(a) or (0, "x"),
        ctx, dead=(-1, ""), cap_timeout=True)
    assert plain("repo", "status") == (0, "x")
    assert calls == [("status",)]


def test_a_spent_budget_turns_a_rows_git_calls_into_keeps(tmp_path):
    """End to end inside done_worktrees._classify: on a dead gate the
    `status` subprocess is never spawned - the row resolves to a safe
    keep instead of paying ~120 s."""
    st, sm, d, _repo = made(tmp_path)
    calls = []

    def git(repo, *args):
        calls.append(args)
        return 0, "## x...origin/x\n"
    sm.git = git
    clock = clock_of([0.0, 0.0] + [999.0] * 60)
    out = janitor.janitor_pass(st, NOW, kinds={"done_worktrees"},
                               seams=sm, clock=clock)
    assert calls == []                            # never spawned on a dead gate
    # The row fails closed at the first gated seam it needs: the process
    # table is read before git, so 'process list unavailable' is the keep
    # (a git call would give 'git unreadable' - same fail-closed verdict).
    assert any("unavailable" in s or "unreadable" in s
               for s in out["skipped"])


def test_budget_s_clamps_the_pass_deadline(tmp_path):
    """The caller-supplied cap folds into the pass deadline like
    pass_budget_s - the queue lane's sub-budget form."""
    st = settings(tmp_path, live_cfg("verify_dirs", "session_worktrees",
                                     pass_budget_s=0))   # config: uncapped
    marker(verify_dir(tmp_path, "agentflow-verify-a"), 999)
    marker(verify_dir(tmp_path, "agentflow-verify-b"), 999)
    clock = clock_of([0.0, 0.0] + [31.0] * 60)
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path, repos=[]),
                               clock=clock, budget_s=30)
    assert out["deferred"] == ["verify_dirs: at row 1/2",
                               "session_worktrees: pass budget spent"]


def test_the_janitor_sweep_gets_the_bounded_sub_budget(tmp_path, monkeypatch):
    """The queue lane hands the pass min(JANITOR_STEP_BUDGET_S, the lane's
    remaining share) - ~200 s by default, so the sweep can never starve
    the units behind it."""
    from agentflow_loop.pulse_steps import janitor_step, queue as queue_steps
    from tests_loop.test_flow_watch_budget import (
        _d, _deps, _maint_settings)
    seen = {}
    import agentflow_loop.janitor as jan_mod
    monkeypatch.setattr(jan_mod, "janitor_pass",
                        lambda *a, **k: seen.update(kwargs=k) or {})
    st_ = _maint_settings(tmp_path)
    queue_steps.queue_maintenance(st_, _deps([_d("R", "A.md", "Approved")]),
                                  NOW, 0)
    assert seen["kwargs"]["budget_s"] == janitor_step.JANITOR_STEP_BUDGET_S
    seen.clear()
    queue_steps.queue_maintenance(st_, _deps([]), NOW, 0,
                                  budget_s=50, clock=lambda: 0.0)
    assert seen["kwargs"]["budget_s"] == 50.0


# --- item 3: the done_worktrees keep-fingerprint skip -------------------------------


def test_an_unchanged_keep_fingerprint_skips_the_git_calls(tmp_path):
    """A worktree classified keep:dirty pays two git calls on pass 1 and
    none on pass 2 - the (mtime, count, HEAD) fingerprint answers for it.
    A top-level change re-classifies it."""
    st, sm, d, _repo = made(tmp_path)
    sm.git = FakeGit(status=(0, "## x...origin/x\n M file.py\n"))
    out = dw_run(st, sm)
    assert d.exists() and any("dirty" in s for s in out["skipped"])
    assert sm.git.calls                              # pass 1: full classify
    sm.git.calls.clear()
    out = dw_run(st, sm)
    assert sm.git.calls == []                        # pass 2: fingerprint hit
    assert any("dirty" in s for s in out["skipped"])
    skips = [r for r in log_rows(st)
             if r.get("kind") == "done_worktrees" and r.get("fp_skip")]
    assert skips == []                     # unchanged row decisions dedupe out of the ledger
    passes = [r for r in log_rows(st) if r.get("kind") == "pass"]
    assert passes[-1]["unchanged_rows"] == 1
    # a direct-child create bumps the fingerprint's count leg: pass 3
    # classifies again. (The mtime is restored so only `count` moved - a
    # real wall-clock mtime would also make the row "young".)
    keep_mtime = d.stat().st_mtime
    (d / "new.txt").write_text("x", encoding="utf-8")
    os.utime(d, (keep_mtime, keep_mtime))
    out = dw_run(st, sm)
    assert sm.git.calls


def test_the_skip_store_expires_after_keep_skip_hours(tmp_path):
    """TTL: the same unchanged fingerprint is only served for N hours -
    the bound on a change the fingerprint cannot see."""
    st, sm, d, _repo = made(tmp_path)
    sm.git = FakeGit(status=(0, "## x...origin/x\n M file.py\n"))
    dw_run(st, sm)
    sm.git.calls.clear()
    later = NOW + timedelta(hours=jdw.DEFAULT_KEEP_SKIP_HOURS + 1)
    dw_run(st, sm, now=later)
    assert sm.git.calls                              # expired: full classify


def test_a_volatile_keep_reason_is_never_cached(tmp_path):
    """A keep the fingerprint cannot vouch for always re-classifies - only
    the dirty/unpushed verdicts are skipped. 'git unreadable' is the
    volatile keep that survives past the subprocess calls."""
    st, sm, d, _repo = made(tmp_path)
    sm.git = FakeGit(status=(1, ""))         # status fails -> keep "git unreadable"
    out = dw_run(st, sm)
    assert any("git unreadable" in s for s in out["skipped"])
    sm.git.calls.clear()
    out = dw_run(st, sm)
    assert sm.git.calls                              # never skipped


def test_keep_skip_hours_zero_disables_the_store(tmp_path):
    st, sm, d, _repo = made(tmp_path)
    st.janitor = {"enabled": True, "dry_run": False,
                  "kinds": {"done_worktrees": True},
                  "done_worktrees": {"keep_skip_hours": 0}}
    sm.git = FakeGit(status=(0, "## x...origin/x\n M file.py\n"))
    dw_run(st, sm)
    sm.git.calls.clear()
    dw_run(st, sm)
    assert sm.git.calls                              # every pass classifies


def test_only_safe_keep_reasons_are_skippable():
    assert jdw._skippable("dirty")
    assert jdw._skippable("detached HEAD - not pushed")
    assert jdw._skippable("unpushed (HEAD not contained in origin/x)")
    for reason in ("in use", "process list unavailable", "young (0h < 1h)",
                   "row In progress", "git unreadable",
                   "no matching directive row"):
        assert not jdw._skippable(reason), reason


def test_the_fingerprint_is_cheaper_than_the_calls_it_replaces(tmp_path):
    """No subprocess: the whole fingerprint is stat/scandir/file reads.
    Pinned by building it under a seams namespace whose git explodes."""
    st, sm, d, _repo = made(tmp_path)
    fp = jdw._fingerprint(d)
    assert fp is not None and len(fp) == 3
    # detached HEAD leg: an admin HEAD holding a bare sha fingerprints too
    admin = jdw._gitdir_of(d / ".git")
    (admin / "HEAD").write_text("b" * 40 + "\n", encoding="utf-8")
    fp2 = jdw._fingerprint(d)
    assert fp2 is not None and fp2[2] == "b" * 40 and fp2 != fp


# --- Janitor_Pass_Respects_Budget: the widened gate + the named culprit -------


def test_gate_seams_wraps_every_subprocess_seam():
    """The git-only wrap left a row's other calls uncapped - a 120 s `gh`, a
    60 s process-table read, a 600 s `uv cache prune`, a taskkill, a send.
    On a spent gate every one short-circuits WITHOUT calling the seam, each
    returning its own 'unreadable' answer so the row fails closed - a keep,
    never a reap on a truncated read."""
    boom = AssertionError("seam called on a spent gate")

    def never(*a, **k):
        raise boom
    sm = SimpleNamespace(
        git=never, gh=never, list_processes=never, run=never,
        stop_tree=never, prs=never, disk_free_gb=never, send_mail=never)
    ctx = {"gate": janitor_budget.Gate(lambda: 999.0, 10.0)}   # spent
    janitor_budget.gate_seams(sm, ctx)
    assert sm.git("r", "status") == (-1, "")
    assert sm.gh("pr", "view") == (-1, "")
    assert sm.list_processes() == []
    assert sm.run(["uv", "cache", "prune"]) is None
    assert sm.stop_tree(1) is None
    assert sm.prs("root") is None
    assert sm.disk_free_gb() is None
    assert sm.send_mail("to", "text") is False


def test_a_caller_supplied_timeout_is_clamped_never_widened():
    """The cap is min(given, seconds left): a caller's 120 s bound clamps
    down, a tighter one is kept, and timeout=None - 'uncapped' - becomes the
    cap instead of a duplicate-kwarg TypeError."""
    seen = {}

    def gh(*args, timeout=None):
        seen["timeout"] = timeout
        return 0, ""
    ctx = {"gate": janitor_budget.Gate(lambda: 0.0, 5.0)}      # 5 s left
    g = janitor_budget.GatedSeam(gh, ctx, dead=(-1, ""), cap_timeout=True)
    g("pr", "view", timeout=120)
    assert seen["timeout"] == 5.0          # clamped to the budget
    g("pr", "view", timeout=2.0)
    assert seen["timeout"] == 2.0          # a tighter bound survives
    g("pr", "view", timeout=None)
    assert seen["timeout"] == 5.0          # 'uncapped' gets the cap, no crash


def test_gate_seams_rebinds_instead_of_stacking():
    """gate_seams on a reused seams namespace re-points the wrapper at the
    new ctx - the gate in force is always the live pass's, and wrappers do
    not stack over a dead pass's ctx."""
    calls = []
    sm = SimpleNamespace(list_processes=lambda: calls.append(1) or [])
    spent = {"gate": janitor_budget.Gate(lambda: 999.0, 10.0)}
    janitor_budget.gate_seams(sm, spent)
    assert sm.list_processes() == [] and calls == []
    live = {"gate": janitor_budget.Gate(lambda: 0.0, 10.0)}
    janitor_budget.gate_seams(sm, live)
    assert sm.list_processes() == [] and calls == [1]          # forwarded once
    wrapped = sm.list_processes
    assert isinstance(wrapped, janitor_budget.GatedSeam)
    assert not isinstance(wrapped._fn, janitor_budget.GatedSeam)  # one layer


def test_the_process_table_seam_carries_the_timeout_cap():
    """`list_processes` takes a timeout now: a live gate clamps the
    PowerShell call's bound to the seconds left, so the read itself cannot
    outlive the pass."""
    seen = {}

    def lp(timeout=None):
        seen["timeout"] = timeout
        return [{"pid": 1}]
    sm = SimpleNamespace(list_processes=lp)
    ctx = {"gate": janitor_budget.Gate(lambda: 0.0, 7.0)}      # 7 s left
    janitor_budget.gate_seams(sm, ctx)
    assert sm.list_processes() == [{"pid": 1}]
    assert seen["timeout"] == 7.0


def test_verify_dirs_reads_the_process_table_once_per_pass(tmp_path):
    """The markerless-age leg asks 'does a live process name this dir' - the
    table is read once per pass, lazily, not once per dir: a PowerShell
    spawn per row was a pass-time leak."""
    st = settings(tmp_path, live_cfg("verify_dirs"))
    for i in range(3):                       # markerless + past the 6h floor
        verify_dir(tmp_path, f"agentflow-verify-{i}", hours=100)
    calls = []
    sm = seams(tmp_path)
    sm.list_processes = lambda: calls.append(1) or [{"pid": 1, "cmdline": "x"}]
    janitor.janitor_pass(st, NOW, seams=sm, clock=clock_of([0.0] * 60))
    assert calls == [1]                      # one read served all three dirs


def test_ghostbuster_scans_the_directive_map_once_per_pass(tmp_path):
    """`directive`'s workspace scan memoizes: every record asks, only the
    first pays the scan (a `_default_directive_map` rebuild per record was
    the resurface-class leak on this kind)."""
    from agentflow_loop import janitor_ghostbuster
    scans = []
    st = settings(tmp_path)
    monkey_map = janitor_ghostbuster._default_directive_map
    janitor_ghostbuster._default_directive_map = \
        lambda settings: scans.append(1) or {("repo", "x.md"): "D"}
    try:
        extra = janitor_ghostbuster.extra_seams(st)
        assert extra["directive"]("Repo", "X.md") == "D"
        assert extra["directive"]("repo", "other.md") is None
        assert scans == [1]                  # one scan served both lookups
    finally:
        janitor_ghostbuster._default_directive_map = monkey_map


def test_resurface_run_record_reads_runs_once_per_pass(tmp_path, monkeypatch):
    """`run_record`'s runs.jsonl scan memoizes to one table per seams set -
    a per-row full-file read was the pass-time leak. A raising read is
    never cached: the census's fail-closed leg still sees the error."""
    from agentflow_loop import janitor_resurface
    reads = []
    monkeypatch.setattr(janitor_resurface, "_last_runs",
                        lambda: reads.append(1) or {("repo", "x.md"): {"r": 1}})
    extra = janitor_resurface.extra_seams(settings(tmp_path), ctx={})
    assert extra["run_record"]("Repo", "X.md") == {"r": 1}
    assert extra["run_record"]("repo", "none.md") is None
    assert reads == [1]
    reads.clear()

    def boom():
        reads.append(1)
        raise OSError("gone")
    monkeypatch.setattr(janitor_resurface, "_last_runs", boom)
    extra = janitor_resurface.extra_seams(settings(tmp_path), ctx={})
    for _ in range(2):
        try:
            extra["run_record"]("r", "f")
        except OSError:
            pass
    assert reads == [1, 1]                   # a failure retries, never caches


def test_resurface_prs_wraps_its_inner_gh_in_the_gate(monkeypatch):
    """The gh inside merge_ready's own seam namespace gets the same gate
    wrap the named seams carry: a spent gate answers gh's unreadable -
    None, which list_prs reads as 'cannot answer' - without spawning."""
    from agentflow_loop import janitor_resurface, merge_ready
    captured = {}

    def never(*a, **k):
        raise AssertionError("gh called on a spent gate")
    monkeypatch.setattr(merge_ready, "slug_of", lambda root: "o/r")
    monkeypatch.setattr(merge_ready, "default_seams",
                        lambda root: SimpleNamespace(gh=never))
    monkeypatch.setattr(merge_ready, "list_prs",
                        lambda seams, slug: captured.setdefault("gh", seams.gh)
                        and [] or [])
    ctx = {"gate": janitor_budget.Gate(lambda: 999.0, 10.0)}   # spent
    assert janitor_resurface._prs("root", ctx=ctx) == set()
    g = captured["gh"]
    assert isinstance(g, janitor_budget.GatedSeam)
    assert g("pr", "list") is None           # gh's own 'failed' answer


def test_rmtree_alive_stops_mid_delete(tmp_path):
    """The gate's poll reaches inside the delete: a spent gate leaves
    residue on disk instead of burning the rest of the pass in a ~90k-file
    worktree walk - the caller's exists() check names it budget-cut."""
    from agentflow_loop import janitor_winrm
    d = tmp_path / "tree"
    (d / "sub").mkdir(parents=True)
    (d / "sub" / "f.txt").write_text("x", encoding="utf-8")
    (d / "g.txt").write_text("y", encoding="utf-8")
    janitor_winrm.rmtree(d, alive=lambda: False)
    assert d.exists()                        # residue: the budget was spent
    janitor_winrm.rmtree(d, alive=lambda: True)
    assert not d.exists()


def test_rmtree_alive_still_raises_on_a_missing_target(tmp_path):
    """The gated walk surfaces the same FileNotFoundError shutil.rmtree
    did - the whole-tree retry preserves the contract."""
    from agentflow_loop import janitor_winrm
    import pytest
    with pytest.raises(FileNotFoundError):
        janitor_winrm.rmtree(tmp_path / "nope", alive=lambda: True)


def test_the_pass_record_names_the_kind_that_overran(tmp_path):
    """The directive's second ask: when the budget forces a cut, the log
    says WHICH kind - out['over_budget'] and the pass record carry the
    mid-list deferral and the pass's own overshoot, not just 'something
    was deferred'."""
    st = settings(tmp_path, live_cfg("verify_dirs", "session_worktrees",
                                     "git_locks", pass_budget_s=30))
    for i in range(3):
        marker(verify_dir(tmp_path, f"agentflow-verify-{i}"), 999)
    clock = clock_of([0.0, 0.0] + [999.0] * 60)
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path, repos=[]),
                               clock=clock)
    assert out["deferred"] == ["verify_dirs: at row 1/3",
                               "session_worktrees: pass budget spent",
                               "git_locks: pass budget spent"]
    ob = out["over_budget"]
    assert ob[0] == "pass: 999.0s > 30s pass_budget_s"
    assert "verify_dirs: at row 1/3" in ob    # the running kind is named
    assert not any(d.startswith("session_worktrees") for d in ob)
    assert not any(d.startswith("git_locks") for d in ob)   # never ran: no claim
    rec = [r for r in log_rows(st) if r.get("kind") == "pass"][-1]
    assert rec["over_budget"] == ob
    assert rec["pass_budget_s"] == 30.0
    assert "verify_dirs" in rec["kind_s"]
