"""The queue bookkeeping sweep's bound (Bookkeeping_Sweep_Bounded): a per-pass
wall-clock budget checked before each network measurement, a rotation cursor
that resumes where a spent budget stopped, a row cache so an unchanged row is
not re-measured, a fetch-failure backoff, and one summary line per pass. Every
git read and verb is a seam; the clocks are injected, so no test sleeps."""
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import bookkeeping_pass as bpass
from agentflow_loop import queue_bookkeeping as qb

NOW = datetime(2026, 11, 18, 10, 0)


class Clock:
    """A monotonic + wall clock the seams advance by hand."""

    def __init__(self):
        self.t = 0.0
        self.w = 1_000_000.0

    def mono(self):
        return self.t

    def wall(self):
        return self.w

    def advance(self, seconds):
        self.t += seconds
        self.w += seconds


def settings(tmp_path, protected=frozenset(), state=True, **queue):
    return SimpleNamespace(workspace=tmp_path / "ws", protected=protected,
                           queue=queue,
                           state_dir=(tmp_path / "state") if state else None)


def row(repo, name, label="Review", branch="b", log=()):
    return SimpleNamespace(repo=repo,
                           path=Path(f"C:/ws/{repo}/docs/directives/{name}"),
                           queue_label=label, branch=branch, base_branch="main",
                           queue_log=tuple(log))


def seams(clock, *, cost=1.0, verdict=("unmerged", "", ""), **over):
    """Every seam the sweep may call; evidence spends `cost` seconds on the
    injected clock and records its calls."""
    calls = {"fetch": [], "evidence": [], "mark_done": [], "set_status": [],
             "ahead": []}

    def evidence(repo, file):
        calls["evidence"].append((repo, file))
        clock.advance(cost)
        return verdict(repo, file) if callable(verdict) else verdict

    ns = SimpleNamespace(
        repo_root=lambda repo: Path(f"C:/ws/{repo}"),
        fetch=lambda root: calls["fetch"].append(root.name) or None,
        done_target=lambda root, base: base or "main",
        into_ref=lambda root, into: f"origin/{into}",
        ahead=lambda root, branch, base_ref:
            calls["ahead"].append(branch) or 0,
        tip_on_main=lambda root, branch, into: False,
        evidence=evidence,
        mark_done=lambda repo, file:
            calls["mark_done"].append((repo, file)) or {"status": "Done"},
        set_status=lambda repo, file, status, expected, **kw:
            calls["set_status"].append((repo, file, status)) or {"status": status},
        pid_alive=lambda pid, proc_started=None: False,
    )
    for key, fn in over.items():
        setattr(ns, key, fn)
    return ns, calls


def run(tmp_path, rows, sm, clock, *, logs=None, **queue):
    queue.setdefault("bookkeeping_done", True)
    queue.setdefault("bookkeeping_done_dry_run", True)
    return qb.sweep(settings(tmp_path, **queue), None, rows, {}, NOW,
                    log=(logs.append if logs is not None else None), seams=sm,
                    clock=clock.mono, wall=clock.wall)


# --- the budget ----------------------------------------------------------------


def test_budget_stops_between_rows_and_names_the_rest(tmp_path):
    clock = Clock()
    sm, calls = seams(clock, cost=4.0)
    rows = [row(f"R{i}", "A.md") for i in range(5)]
    out = run(tmp_path, rows, sm, clock, queue_bookkeeping_budget_s=10)
    # Checked at t=0, 4, 8 (< 10); the budget is spent before the fourth.
    assert [c[0] for c in calls["evidence"]] == ["R0", "R1", "R2"]
    assert out["pass"]["checked"] == 3
    assert out["pass"]["deferred"] == 2
    assert out["pass"]["budget_hit"] is True
    assert out["pass"]["resume"] == {"a": "R3/A.md"}


def test_a_row_in_flight_finishes_when_the_budget_expires_mid_row(tmp_path):
    clock = Clock()
    sm, calls = seams(clock, cost=100.0,
                      verdict=("merged", "abc", "ancestor"))
    out = run(tmp_path, [row("R0", "A.md"), row("R1", "A.md")], sm, clock,
              queue_bookkeeping_budget_s=5)
    # R0's measurement blew the budget but was never torn: its plan is in.
    assert [c[0] for c in calls["evidence"]] == ["R0"]
    assert any("would mark Done: R0/A.md" in p for p in out["planned"])
    assert out["pass"]["deferred"] == 1


def test_default_budget_and_config_parsing(tmp_path):
    assert bpass.budget_s(settings(tmp_path)) == bpass.DEFAULT_BUDGET_S == 60.0
    assert bpass.budget_s(settings(tmp_path, queue_bookkeeping_budget_s=7)) == 7.0
    assert bpass.budget_s(settings(tmp_path, queue_bookkeeping_budget_s=0)) is None
    assert bpass.budget_s(settings(tmp_path, queue_bookkeeping_budget_s="x")) \
        == bpass.DEFAULT_BUDGET_S


def test_unbounded_budget_measures_everything(tmp_path):
    clock = Clock()
    sm, calls = seams(clock, cost=500.0)
    rows = [row(f"R{i}", "A.md") for i in range(4)]
    out = run(tmp_path, rows, sm, clock, queue_bookkeeping_budget_s=0)
    assert len(calls["evidence"]) == 4 and out["pass"]["budget_hit"] is False


def test_slow_measurement_defers_the_rest_of_that_repo_only(tmp_path):
    clock = Clock()
    sm, calls = seams(clock, cost=bpass.SLOW_ROW_S + 1)
    rows = [row("Slow", "A.md"), row("Slow", "B.md"), row("Fast", "A.md")]
    out = run(tmp_path, rows, sm, clock, queue_bookkeeping_budget_s=1000)
    assert [c for c in calls["evidence"]] == [("Slow", "A.md"), ("Fast", "A.md")]
    assert out["pass"]["resume"] == {"a": "Slow/B.md"}


def test_one_summary_line_per_pass(tmp_path):
    clock = Clock()
    sm, _ = seams(clock, cost=4.0)
    logs: list[str] = []
    run(tmp_path, [row(f"R{i}", "A.md") for i in range(3)], sm, clock,
        logs=logs, queue_bookkeeping_budget_s=5)
    lines = [ln for ln in logs if ln.startswith("bookkeeping sweep:")]
    assert len(lines) == 1
    assert "checked=2" in lines[0] and "deferred=1" in lines[0]
    assert "budget=5s" in lines[0] and "budget_hit=yes" in lines[0]
    assert "resume=" in lines[0]


def test_flags_off_still_makes_zero_calls_and_logs_nothing(tmp_path):
    clock = Clock()
    sm, calls = seams(clock)
    logs: list[str] = []
    out = qb.sweep(settings(tmp_path), None, [row("R", "A.md")], {}, NOW,
                   log=logs.append, seams=sm, clock=clock.mono, wall=clock.wall)
    assert "pass" not in out and not logs and not calls["fetch"]


# --- rotation ------------------------------------------------------------------


def test_rotation_resumes_where_the_budget_stopped_so_no_row_starves(tmp_path):
    clock = Clock()
    sm, calls = seams(clock, cost=4.0)
    rows = [row(f"R{i}", "A.md") for i in range(5)]
    run(tmp_path, rows, sm, clock, queue_bookkeeping_budget_s=10)
    run(tmp_path, rows, sm, clock, queue_bookkeeping_budget_s=10)
    seen = [c[0] for c in calls["evidence"]]
    # Pass 1 reached R0-R2; pass 2 starts at R3 and wraps to R0 - all five seen.
    assert seen[:3] == ["R0", "R1", "R2"]
    assert seen[3:5] == ["R3", "R4"]
    assert set(seen) == {f"R{i}" for i in range(5)}


def test_cursor_resets_after_a_complete_pass(tmp_path):
    clock = Clock()
    sm, _ = seams(clock, cost=1.0)
    rows = [row(f"R{i}", "A.md") for i in range(3)]
    out = run(tmp_path, rows, sm, clock, queue_bookkeeping_budget_s=100)
    assert out["pass"]["resume"] == {} and out["pass"]["budget_hit"] is False


def test_state_without_a_state_dir_still_rotates_in_process(tmp_path):
    clock = Clock()
    sm, calls = seams(clock, cost=4.0)
    rows = [row(f"N{i}", "A.md") for i in range(5)]
    st = settings(tmp_path, state=False, bookkeeping_done=True,
                  bookkeeping_done_dry_run=True, queue_bookkeeping_budget_s=10)
    for _ in range(2):
        qb.sweep(st, None, rows, {}, NOW, seams=sm, clock=clock.mono,
                 wall=clock.wall)
    assert len({c[0] for c in calls["evidence"]}) == 3   # no state: restarts


def test_corrupt_state_file_reads_empty_never_raises(tmp_path):
    clock = Clock()
    state = tmp_path / "state"
    state.mkdir()
    (state / bpass.CACHE_FILE).write_text("{not json", encoding="utf-8")
    sm, calls = seams(clock)
    out = run(tmp_path, [row("R", "A.md")], sm, clock)
    assert calls["evidence"] == [("R", "A.md")] and out["errors"] == []


# --- the row cache ---------------------------------------------------------------

MERGED = ("merged", "abc123", "ancestor")


def test_unchanged_planned_row_is_replayed_not_remeasured(tmp_path):
    clock = Clock()
    sm, calls = seams(clock, verdict=MERGED)
    rows = [row("R", "A.md")]
    first = run(tmp_path, rows, sm, clock)
    clock.advance(60)
    logs: list[str] = []
    second = run(tmp_path, rows, sm, clock, logs=logs)
    assert len(calls["evidence"]) == 1 and calls["fetch"] == ["R"]
    assert first["planned"] == second["planned"] != []
    assert second["pass"]["cached"] == 1 and second["pass"]["checked"] == 0
    assert not any("would mark Done" in ln for ln in logs)   # logged once


def test_cached_answer_expires_after_its_ttl(tmp_path):
    clock = Clock()
    sm, calls = seams(clock, verdict=MERGED)
    rows = [row("R", "A.md")]
    run(tmp_path, rows, sm, clock)
    clock.advance(bpass.POSITIVE_TTL_S + 1)
    run(tmp_path, rows, sm, clock)
    assert len(calls["evidence"]) == 2


def test_not_merged_answer_is_remeasured_after_the_short_ttl(tmp_path):
    clock = Clock()
    sm, calls = seams(clock)
    rows = [row("R", "A.md")]
    run(tmp_path, rows, sm, clock)
    clock.advance(bpass.NEGATIVE_TTL_S - 10)
    run(tmp_path, rows, sm, clock)
    assert len(calls["evidence"]) == 1
    clock.advance(20)
    run(tmp_path, rows, sm, clock)
    assert len(calls["evidence"]) == 2


def test_a_changed_row_is_remeasured(tmp_path):
    clock = Clock()
    sm, calls = seams(clock, verdict=MERGED)
    run(tmp_path, [row("R", "A.md", log=("- x",))], sm, clock)
    run(tmp_path, [row("R", "A.md", log=("- x", "- y"))], sm, clock)
    run(tmp_path, [row("R", "A.md", log=("- x", "- y"), branch="other")], sm, clock)
    assert len(calls["evidence"]) == 3


def test_flipping_dry_run_off_never_replays_the_dry_run_plan(tmp_path):
    clock = Clock()
    sm, calls = seams(clock, verdict=MERGED)
    rows = [row("R", "A.md")]
    run(tmp_path, rows, sm, clock)
    out = run(tmp_path, rows, sm, clock, bookkeeping_done_dry_run=False)
    assert calls["mark_done"] == [("R", "A.md")] and out["done"] == ["R/A.md"]


def test_live_refusal_is_not_repeated_inside_its_ttl(tmp_path):
    clock = Clock()
    sm, calls = seams(
        clock, verdict=MERGED,
        mark_done=lambda r, f: {"error": "merged gate: not proven"})
    rows = [row("R", "A.md")]
    first = run(tmp_path, rows, sm, clock, bookkeeping_done_dry_run=False)
    second = run(tmp_path, rows, sm, clock, bookkeeping_done_dry_run=False)
    assert len(calls["evidence"]) == 1
    assert first["refused"] == second["refused"] == \
        ["R/A.md: merged gate: not proven"]


def test_never_diverged_is_cached_too(tmp_path):
    clock = Clock()
    sm, calls = seams(clock, verdict=MERGED,
                      tip_on_main=lambda root, branch, into: True)
    rows = [row("R", "A.md")]
    first = run(tmp_path, rows, sm, clock)
    second = run(tmp_path, rows, sm, clock)
    assert first["never_diverged"] == second["never_diverged"] == ["R/A.md"]
    assert len(calls["evidence"]) == 1


def test_cached_rows_replay_first_and_cost_no_budget(tmp_path):
    clock = Clock()
    sm, calls = seams(clock, cost=4.0, verdict=MERGED)
    cached = row("Old", "A.md")
    run(tmp_path, [cached], sm, clock)                 # warm the cache
    calls["evidence"].clear()
    rows = [row("New1", "A.md"), row("New2", "A.md"), cached]
    out = run(tmp_path, rows, sm, clock, queue_bookkeeping_budget_s=5)
    # The cached row replays free; the budget buys two network rows (t=0, 4).
    assert out["pass"]["cached"] == 1
    assert [c[0] for c in calls["evidence"]] == ["New1", "New2"]
    assert any("Old/A.md" in p for p in out["planned"])


# --- the fetch-failure backoff ---------------------------------------------------


def test_failed_fetch_backs_off_across_passes_then_retries(tmp_path):
    clock = Clock()
    sm, calls = seams(clock, fetch=lambda root: "git fetch origin: timed out")
    fetched: list[str] = []
    sm.fetch = lambda root: fetched.append(root.name) or "git fetch origin: timed out"
    rows = [row("Dead", "A.md"), row("Dead", "B.md")]
    first = run(tmp_path, rows, sm, clock)
    second = run(tmp_path, rows, sm, clock)
    assert fetched == ["Dead"]                          # once, not once per pass
    assert not calls["evidence"]
    assert any("fetch failed" in s for s in first["skipped"])
    assert any("backing off" in s for s in second["skipped"])
    clock.advance(bpass.FETCH_FAIL_TTL_S + 1)
    run(tmp_path, rows, sm, clock)
    assert fetched == ["Dead", "Dead"]


def test_a_backed_off_repo_is_skipped_free_even_with_the_budget_spent(tmp_path):
    clock = Clock()
    sm, calls = seams(clock, cost=100.0)
    sm.fetch = lambda root: "dead"
    rows = [row("Live", "A.md"), row("Dead", "A.md")]
    sm.fetch = lambda root: "dead" if root.name == "Dead" else None
    run(tmp_path, [row("Dead", "A.md")], sm, clock)     # records the failure
    out = run(tmp_path, rows, sm, clock, queue_bookkeeping_budget_s=5)
    # Live burns the budget; Dead is skipped by the backoff, not deferred.
    assert out["pass"]["deferred"] == 0


# --- behavior that must not change -----------------------------------------------


def test_protected_repo_is_never_measured_or_cached(tmp_path):
    clock = Clock()
    sm, calls = seams(clock, verdict=MERGED)
    out = qb.sweep(settings(tmp_path, protected=frozenset({"P"}),
                            bookkeeping_done=True), None,
                   [row("P", "A.md")], {}, NOW, seams=sm, clock=clock.mono,
                   wall=clock.wall)
    assert out["skipped"] == ["P/A.md: protected repo"]
    assert not calls["evidence"] and not calls["fetch"]


def test_requeue_step_runs_in_full_when_the_budget_is_spent(tmp_path):
    clock = Clock()
    sm, calls = seams(clock, cost=100.0)
    blocked = row("R", "C.md", label="Blocked", branch=None, log=(
        "2026-11-18 08:30 · dispatcher · In progress → Blocked — "
        "uv sync --frozen exited 1: supports. (os error 1142); "
        "started 2026-11-18T08:00:00",))
    rows = [row("R0", "A.md"), row("R1", "A.md"), blocked]
    out = run(tmp_path, rows, sm, clock, bookkeeping_requeue=True,
              queue_bookkeeping_budget_s=5)
    assert out["pass"]["deferred"] == 1
    assert any("would requeue: R/C.md" in p for p in out["planned"])


# --- (a) cannot starve (b); step (b) bounded and cached; hostile state ----------


def test_step_a_cannot_starve_step_b_across_passes(tmp_path):
    """The reviewer's probe: 40 Review rows (step a) + 1 Approved row (step b
    only), 4s a measurement, budget 60, a pass every 120s, both flags on."""
    clock = Clock()
    sm, calls = seams(clock, cost=4.0)
    sm.ahead = lambda root, branch, base_ref: (
        calls["ahead"].append(branch), clock.advance(4.0), 2)[2]
    rows = [row(f"R{i:02d}", "A.md") for i in range(40)] + \
        [row("Rb", "B.md", label="Approved", branch="feat")]
    for _ in range(3):
        out = run(tmp_path, rows, sm, clock, bookkeeping_review=True,
                  bookkeeping_review_dry_run=True, queue_bookkeeping_budget_s=60)
        clock.advance(120)
    assert calls["ahead"][0] == "feat"          # measured in the very first pass
    # (a) was held to half the budget: 8 rows at 4s, not 15.
    assert len(calls["evidence"]) <= 3 * 8
    assert any("would set Review: Rb/B.md" in p for p in out["planned"])


def test_step_a_alone_still_gets_the_whole_budget(tmp_path):
    clock = Clock()
    sm, calls = seams(clock, cost=4.0)
    rows = [row(f"R{i:02d}", "A.md") for i in range(40)]
    run(tmp_path, rows, sm, clock, queue_bookkeeping_budget_s=60)
    assert len(calls["evidence"]) == 15


def test_step_b_is_budgeted_rotated_and_cached(tmp_path):
    clock = Clock()
    sm, calls = seams(clock, cost=4.0)
    sm.ahead = lambda root, branch, base_ref: (
        calls["ahead"].append(branch), clock.advance(4.0), 3)[2]
    rows = [row(f"R{i}", "A.md", label="Approved", branch=f"f{i}")
            for i in range(5)]
    first = run(tmp_path, rows, sm, clock, bookkeeping_done=False,
                bookkeeping_review=True, bookkeeping_review_dry_run=True,
                queue_bookkeeping_budget_s=10)
    assert calls["ahead"] == ["f0", "f1", "f2"]
    assert first["pass"]["deferred"] == 2
    assert first["pass"]["resume"] == {"b": "R3/A.md"}
    second = run(tmp_path, rows, sm, clock, bookkeeping_done=False,
                 bookkeeping_review=True, bookkeeping_review_dry_run=True,
                 queue_bookkeeping_budget_s=10)
    # The three planned rows replay free; the two deferred ones are measured.
    assert calls["ahead"] == ["f0", "f1", "f2", "f3", "f4"]
    assert second["pass"]["cached"] == 3 and second["pass"]["deferred"] == 0
    assert len(second["planned"]) == 5


def test_wrongly_typed_state_entries_read_as_absent(tmp_path):
    clock = Clock()
    state = tmp_path / "state"
    state.mkdir()
    import json
    (state / bpass.CACHE_FILE).write_text(json.dumps({
        "rows": {"a:R0/A.md": "junk", "a:R1/A.md": ["x"],
                 "a:R2/A.md": {"fp": "z", "at": "soon", "ttl": None}},
        "fetch_fail": {"R0": "junk", "R1": {"at": "x"}},
        "resume": {"a": 7, "b": "R9/A.md"}}), encoding="utf-8")
    sm, calls = seams(clock)
    rows = [row(f"R{i}", "A.md") for i in range(3)]
    out = run(tmp_path, rows, sm, clock)
    assert len(calls["evidence"]) == 3 and out["errors"] == []
    saved = json.loads((state / bpass.CACHE_FILE).read_text(encoding="utf-8"))
    assert all(isinstance(v, dict) for v in saved["rows"].values())


def test_wrongly_typed_entries_in_memory_do_not_raise(tmp_path):
    clock = Clock()
    p = qb.bpass.BookkeepingPass(settings(tmp_path), clock=clock.mono,
                                 wall=clock.wall)
    p.rows["a:R/A.md"] = "junk"
    p.fails["R"] = "junk"
    assert p.lookup("a", "R", "A.md", "fp") is None
    assert p.fetch_backoff("R") is None
    p.seen.add("a:R/A.md")
    p.save()                                       # prunes the junk, no raise


def test_a_pass_that_raises_keeps_the_untouched_steps_cursor(tmp_path):
    import json

    import pytest
    clock = Clock()
    sm, calls = seams(clock, cost=4.0)
    sm.ahead = lambda root, branch, base_ref: (clock.advance(4.0), 2)[1]
    rows = [row(f"A{i}", "A.md") for i in range(6)] + \
        [row(f"B{i}", "B.md", label="Approved", branch=f"f{i}") for i in range(6)]
    flags = dict(bookkeeping_review=True, bookkeeping_review_dry_run=True,
                 queue_bookkeeping_budget_s=20)
    first = run(tmp_path, rows, sm, clock, **flags)
    assert set(first["pass"]["resume"]) == {"a", "b"}
    before = first["pass"]["resume"]

    def boom(repo, file):
        raise RuntimeError("evidence blew up")
    sm.evidence = boom
    with pytest.raises(RuntimeError):
        run(tmp_path, rows, sm, clock, **flags)
    saved = json.loads((tmp_path / "state" / bpass.CACHE_FILE)
                       .read_text(encoding="utf-8"))
    assert saved["resume"] == before     # (a) never finished; (b) never ran
