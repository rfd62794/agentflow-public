"""The sweep's coverage fix (Bookkeeping_Sweep_Coverage, 2026-12-03): one fetch
and one ref snapshot per repo per pass, rows keyed on the git facts they read so
an unchanged row replays free ACROSS passes (the old 300s TTL never outlived the
30-60 minute gap between passes), every git call under the pass's deadline, a
stable rotation with rotation_complete_in, and - the contract that matters - the
same plans as before. Every git read and verb is a seam; the clocks are
injected, so no test sleeps and nothing touches a repo."""
import math
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import bookkeeping_pass as bpass
from agentflow_loop import bookkeeping_tips as btips
from agentflow_loop import queue_bookkeeping as qb
from directive_queue_mcp import git_memo, merge_evidence, store

NOW = datetime(2026, 12, 3, 12, 0)
HOUR = 3600.0


class Clock:
    def __init__(self):
        self.t, self.w = 0.0, 1_000_000.0

    def mono(self):
        return self.t

    def wall(self):
        return self.w

    def advance(self, seconds):
        self.t += seconds
        self.w += seconds


def row(repo, name, label="Review", branch=None, base="main"):
    return SimpleNamespace(repo=repo,
                           path=Path(f"C:/ws/{repo}/docs/directives/{name}"),
                           queue_label=label, branch=branch or f"b-{name}",
                           base_branch=base, queue_log=())


class World:
    """A fake workspace: ref tips per repo plus the git truth each row measures.
    `snapshot_mode` False builds the legacy seams (no tips / evidence_row) -
    what the sweep was before the fix - over the very same truth."""

    def __init__(self, clock, rows, *, merged=(), never=(), ahead=None, cost=0.0):
        self.clock, self.rows, self.cost = clock, rows, cost
        self.merged, self.never, self.ahead_n = set(merged), set(never), ahead or {}
        self.calls = {"fetch": [], "tips": [], "evidence": [], "ahead": []}
        self.refs = {d.repo: {f"refs/remotes/origin/{d.branch}": "a" * 40,
                              "refs/remotes/origin/main": "b" * 40}
                     for d in rows}

    def verdict(self, repo, file):
        if (repo, file) in self.merged:
            return ("merged", "c" * 40, "")
        return ("unmerged", "", "")

    def seams(self, snapshot_mode=True):
        w = self

        def evidence(repo, file):
            w.calls["evidence"].append((repo, file))
            w.clock.advance(w.cost)
            return w.verdict(repo, file)

        ns = SimpleNamespace(
            repo_root=lambda repo: Path(f"C:/ws/{repo}"),
            fetch=lambda root: w.calls["fetch"].append(root.name) or None,
            done_target=lambda root, base: base or "main",
            into_ref=lambda root, into: f"origin/{into}",
            ahead=lambda root, branch, base_ref: w.calls["ahead"].append(branch)
            or w.ahead_n.get(branch, 0),
            tip_on_main=lambda root, branch, into: (root.name, branch) in w.never,
            evidence=evidence,
            mark_done=lambda repo, file: {"status": "Done"},
            set_status=lambda repo, file, status, expected, **kw: {"status": status},
            pid_alive=lambda pid, proc_started=None: False,
            read_text=lambda path: f"text of {path}",
        )
        if snapshot_mode:
            ns.tips = lambda root: (w.calls["tips"].append(root.name)
                                    or dict(w.refs[root.name]))
            ns.evidence_row = lambda d, repo, file: evidence(repo, file)
        return ns


def sweep(tmp_path, world, rows, *, snapshot_mode=True, logs=None, budget=60,
          done=True, review=False, **queue):
    queue.update(bookkeeping_done=done, bookkeeping_done_dry_run=True,
                 bookkeeping_review=review, bookkeeping_review_dry_run=True,
                 queue_bookkeeping_budget_s=budget)
    settings = SimpleNamespace(workspace=tmp_path / "ws", protected=frozenset(),
                               queue=queue, state_dir=tmp_path / "state")
    return qb.sweep(settings, None, rows, {}, NOW,
                    log=(logs.append if logs is not None else None),
                    seams=world.seams(snapshot_mode),
                    clock=world.clock.mono, wall=world.clock.wall)


# --- one fetch + one snapshot per repo, reused by every row -------------------


def test_each_repo_is_fetched_and_snapshotted_once_for_all_its_rows(tmp_path):
    clock = Clock()
    rows = [row("A", f"{i}.md", label="Queued") for i in range(6)] \
        + [row("B", f"{i}.md", label="Queued") for i in range(4)]
    w = World(clock, rows)
    out = sweep(tmp_path, w, rows)
    assert sorted(w.calls["fetch"]) == ["A", "B"]
    assert sorted(w.calls["tips"]) == ["A", "B"]
    assert len(w.calls["evidence"]) == 10          # every row still measured
    assert out["pass"]["checked"] >= 10 and out["pass"]["deferred"] == 0


def test_snapshot_mode_never_fetches_for_a_repo_with_no_candidate(tmp_path):
    clock = Clock()
    rows = [row("A", "x.md", label="Done")]       # Done is neither (a) nor (b)
    w = World(clock, rows)
    sweep(tmp_path, w, rows)
    assert w.calls["fetch"] == [] and w.calls["tips"] == []


def test_a_repo_whose_fetch_fails_gets_no_snapshot_and_its_rows_skip(tmp_path):
    clock = Clock()
    rows = [row("A", "x.md", label="Queued"), row("B", "y.md", label="Queued")]
    w = World(clock, rows)
    sm = w.seams()
    sm.fetch = lambda root: "git fetch origin: down" if root.name == "A" else None
    settings = SimpleNamespace(workspace=tmp_path, protected=frozenset(),
                               queue={"bookkeeping_done": True,
                                      "bookkeeping_done_dry_run": True},
                               state_dir=tmp_path / "st")
    out = qb.sweep(settings, None, rows, {}, NOW, seams=sm,
                   clock=clock.mono, wall=clock.wall)
    assert out["skipped"] == ["A: fetch failed (git fetch origin: down)"]
    assert w.calls["tips"] == ["B"]
    assert [c[0] for c in w.calls["evidence"]] == ["B"]


# --- the row cache now hits across passes -------------------------------------


def test_unchanged_rows_replay_free_on_the_next_pass_an_hour_later(tmp_path):
    clock = Clock()
    rows = [row("A", f"{i}.md", label="Queued") for i in range(5)]
    w = World(clock, rows)
    sweep(tmp_path, w, rows)
    assert len(w.calls["evidence"]) == 5
    clock.advance(HOUR)             # far past the old 300s TTL, inside the keyed one
    out = sweep(tmp_path, w, rows)
    assert len(w.calls["evidence"]) == 5            # nothing re-measured
    assert out["pass"]["cached"] == 5 and out["pass"]["checked"] == 0
    assert w.calls["fetch"] == ["A", "A"]           # freshness still paid, once per repo


def test_a_moved_tip_remeasures_only_the_rows_that_read_it(tmp_path):
    clock = Clock()
    rows = [row("A", "1.md", label="Queued"), row("A", "2.md", label="Queued"),
            row("B", "3.md", label="Queued")]
    w = World(clock, rows)
    sweep(tmp_path, w, rows)
    w.calls["evidence"].clear()
    clock.advance(HOUR)
    w.refs["A"]["refs/remotes/origin/b-2.md"] = "9" * 40   # one branch moved
    out = sweep(tmp_path, w, rows)
    assert w.calls["evidence"] == [("A", "2.md")]
    assert out["pass"]["cached"] == 2


def test_a_moved_default_branch_remeasures_every_row_of_that_repo_only(tmp_path):
    clock = Clock()
    rows = [row("A", "1.md", label="Queued"), row("A", "2.md", label="Queued"),
            row("B", "3.md", label="Queued")]
    w = World(clock, rows)
    sweep(tmp_path, w, rows)
    w.calls["evidence"].clear()
    clock.advance(HOUR)
    w.refs["A"]["refs/remotes/origin/main"] = "8" * 40     # main advanced in A
    sweep(tmp_path, w, rows)
    assert sorted(w.calls["evidence"]) == [("A", "1.md"), ("A", "2.md")]


def test_an_unrelated_branch_moving_does_not_invalidate_anything(tmp_path):
    clock = Clock()
    rows = [row("A", "1.md", label="Queued")]
    w = World(clock, rows)
    sweep(tmp_path, w, rows)
    clock.advance(HOUR)
    w.refs["A"]["refs/remotes/origin/someone-elses-branch"] = "7" * 40
    out = sweep(tmp_path, w, rows)
    assert out["pass"]["cached"] == 1 and len(w.calls["evidence"]) == 1


def test_an_edited_directive_file_remeasures_its_row(tmp_path):
    clock = Clock()
    rows = [row("A", "1.md", label="Queued")]
    w = World(clock, rows)
    sweep(tmp_path, w, rows)
    clock.advance(HOUR)
    sm_text = {"v": "edited"}
    orig = w.seams

    def seams(snapshot_mode=True):
        ns = orig(snapshot_mode)
        ns.read_text = lambda path: sm_text["v"]
        return ns
    w.seams = seams
    sweep(tmp_path, w, rows)
    assert len(w.calls["evidence"]) == 2


def test_without_a_snapshot_the_short_ttl_still_applies(tmp_path):
    clock = Clock()
    rows = [row("A", "1.md", label="Queued")]
    w = World(clock, rows)
    sweep(tmp_path, w, rows, snapshot_mode=False)
    clock.advance(HOUR)
    out = sweep(tmp_path, w, rows, snapshot_mode=False)
    assert out["pass"]["cached"] == 0 and len(w.calls["evidence"]) == 2


def test_tips_digest_reads_only_the_refs_a_row_can_see():
    snap = {"refs/remotes/origin/main": "1", "refs/remotes/up/main": "2",
            "refs/remotes/origin/directive/x": "3", "refs/heads/directive/x": "4",
            "refs/remotes/origin/other": "5"}
    base = btips.tips_digest(snap, {"directive/x", "main"})
    assert btips.tips_digest({**snap, "refs/remotes/origin/other": "6"},
                             {"directive/x", "main"}) == base
    for ref in ("refs/remotes/up/main", "refs/heads/directive/x",
                "refs/remotes/origin/directive/x"):
        assert btips.tips_digest({**snap, ref: "z"}, {"directive/x", "main"}) != base


# --- the budget is honest ------------------------------------------------------


def test_the_pass_never_runs_past_its_budget(tmp_path):
    clock = Clock()
    rows = [row("A", f"{i}.md", label="Queued") for i in range(30)]
    w = World(clock, rows, cost=4.0)
    out = sweep(tmp_path, w, rows, budget=20)
    # (a) gets what is left after the prefetch: no row starts past the deadline.
    assert out["pass"]["elapsed_s"] <= 20 + 4.0           # at most one row in flight
    assert out["pass"]["budget_hit"] and out["pass"]["deferred"] > 0
    assert len(w.calls["evidence"]) + out["pass"]["deferred"] == 30


def test_every_git_call_in_a_measurement_carries_the_pass_deadline(tmp_path):
    clock = Clock()
    rows = [row("A", "1.md", label="Queued")]
    w = World(clock, rows)
    seen = []
    sm = w.seams()
    sm.fetch = lambda root: seen.append(("fetch", store._CALL_DEADLINE.get())) or None
    sm.evidence_row = lambda d, r, f: (seen.append(("evidence", store._CALL_DEADLINE.get()))
                                       or ("unmerged", "", ""))
    sm.ahead = lambda *a: seen.append(("ahead", store._CALL_DEADLINE.get())) or 0
    settings = SimpleNamespace(workspace=tmp_path, protected=frozenset(),
                               queue={"bookkeeping_done": True,
                                      "bookkeeping_done_dry_run": True,
                                      "queue_bookkeeping_budget_s": 30},
                               state_dir=tmp_path / "st")
    qb.sweep(settings, None, rows, {}, NOW, seams=sm, clock=clock.mono,
             wall=clock.wall)
    assert {name for name, _ in seen} == {"fetch", "evidence"}
    assert all(deadline is not None for _, deadline in seen)
    assert store._CALL_DEADLINE.get() is None             # the ceiling never leaks


def test_store_git_clamps_its_timeout_to_the_deadline(monkeypatch):
    got = {}

    class FakeProc:
        pid, args, returncode = 1, ["git"], 0

        def __init__(self, *a, **k):
            pass

        def communicate(self, timeout=None):
            got["timeout"] = timeout
            return "", ""

    monkeypatch.setattr(store.subprocess, "Popen", FakeProc)
    store.git(Path("."), "fetch", timeout=60)
    assert got["timeout"] == 60                           # no ceiling: unchanged
    with store.call_deadline(5):
        store.git(Path("."), "fetch", timeout=60)
        assert 2.0 <= got["timeout"] <= 5.0
        with store.call_deadline(0):                      # spent: floor, never 0
            store.git(Path("."), "fetch", timeout=60)
            assert got["timeout"] == store.MIN_CLAMPED_TIMEOUT
    store.git(Path("."), "fetch", timeout=60)
    assert got["timeout"] == 60


def test_a_fetch_cut_by_the_budget_is_deferred_not_marked_failed(tmp_path):
    clock = Clock()
    rows = [row("A", "1.md", label="Queued")]
    w = World(clock, rows)
    sm = w.seams(snapshot_mode=False)           # the lazy path: fetch on the row

    def slow_fetch(root):
        clock.advance(70)                       # runs past the 60s budget
        return "git fetch origin: timed out"
    sm.fetch = slow_fetch
    settings = SimpleNamespace(workspace=tmp_path, protected=frozenset(),
                               queue={"bookkeeping_done": True,
                                      "bookkeeping_done_dry_run": True},
                               state_dir=tmp_path / "st")
    out = qb.sweep(settings, None, rows, {}, NOW, seams=sm, clock=clock.mono,
                   wall=clock.wall)
    assert out["pass"]["deferred"] == 1 and out["skipped"] == []
    assert bpass.BookkeepingPass(settings).fetch_backoff("A") is None


def test_a_verdict_cut_by_the_budget_is_deferred_not_cached(tmp_path):
    clock = Clock()
    rows = [row("A", "1.md", label="Queued")]
    w = World(clock, rows)
    sm = w.seams()

    def cut(d, repo, file):
        clock.advance(70)
        return ("unknown", "", "git timed out")
    sm.evidence_row = cut
    settings = SimpleNamespace(workspace=tmp_path, protected=frozenset(),
                               queue={"bookkeeping_done": True,
                                      "bookkeeping_done_dry_run": True},
                               state_dir=tmp_path / "st")
    out = qb.sweep(settings, None, rows, {}, NOW, seams=sm, clock=clock.mono,
                   wall=clock.wall)
    assert out["errors"] == [] and out["pass"]["deferred"] == 1
    assert bpass.BookkeepingPass(settings).rows == {}


def test_refresh_false_skips_the_per_row_fetches(monkeypatch):
    calls = []
    monkeypatch.setattr(merge_evidence, "_refresh_target",
                        lambda *a: calls.append("target"))
    monkeypatch.setattr(merge_evidence, "_fetch_branch",
                        lambda *a: calls.append("branch"))
    state = SimpleNamespace(branch="b", head_commit=None, base_commit=None)
    fake = lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "")   # noqa: E731
    merge_evidence.evidence(Path("."), state, "main", "up", git=fake)
    assert calls == ["target", "branch"]                  # the default is unchanged
    calls.clear()
    merge_evidence.evidence(Path("."), state, "main", "up", git=fake, refresh=False)
    assert calls == []


# --- rotation ------------------------------------------------------------------


def test_rotation_visits_every_row_in_bounded_passes_whatever_the_scan_order(tmp_path):
    clock = Clock()
    rows = [row("A", f"{i:02d}.md", label="Queued") for i in range(10)]
    w = World(clock, rows, cost=10.0)
    visited, logs = set(), []
    # Budget for 4 rows a pass: cached rows replay free, the cursor walks the rest.
    for n in range(1, 8):
        order = list(reversed(rows)) if n % 2 else list(rows)    # scan reshuffles
        w.calls["evidence"].clear()
        out = sweep(tmp_path, w, order, budget=35, logs=logs)
        visited |= {f for _, f in w.calls["evidence"]}
        if not out["pass"]["deferred"]:
            break
    assert visited == {d.path.name for d in rows}
    assert n <= math.ceil(10 / 4)
    assert "rotation_complete_in=a:" in logs[-1]


def test_rotation_complete_in_is_estimated_while_deferring_and_exact_when_done(tmp_path):
    clock = Clock()
    rows = [row("A", f"{i:02d}.md", label="Queued") for i in range(9)]
    w = World(clock, rows, cost=10.0)
    logs = []
    first = sweep(tmp_path, w, rows, budget=35, logs=logs)
    assert first["pass"]["deferred"] > 0
    assert first["pass"]["rotation_complete_in"]["a"].startswith("~")
    assert "rotation_complete_in=a:~" in logs[-1]
    for _ in range(6):
        last = sweep(tmp_path, w, rows, budget=35, logs=logs)
        if not last["pass"]["deferred"]:
            break
    assert not last["pass"]["deferred"]
    done_in = last["pass"]["rotation_complete_in"]["a"]
    assert done_in.isdigit() and int(done_in) >= 2
    assert f"rotation_complete_in=a:{done_in}" in logs[-1]


def test_the_cursor_survives_its_row_vanishing(tmp_path):
    clock = Clock()
    rows = [row("A", f"{i:02d}.md", label="Queued") for i in range(8)]
    w = World(clock, rows, cost=10.0)
    first = sweep(tmp_path, w, rows, budget=35)
    resume = first["pass"]["resume"]["a"]
    gone = [d for d in rows if f"{d.repo}/{d.path.name}" == resume]
    rest = [d for d in rows if d not in gone]
    w.calls["evidence"].clear()
    sweep(tmp_path, w, rest, budget=35)
    assert w.calls["evidence"] and w.calls["evidence"][0][1] > resume.split("/")[1]


# --- why a pass logs checked=0 -------------------------------------------------


def test_the_summary_says_what_each_step_was_offered(tmp_path):
    clock = Clock()
    w = World(clock, [])
    logs = []
    sweep(tmp_path, w, [], logs=logs, review=True)
    assert "checked=0 cached=0 deferred=0" in logs[-1]
    assert "candidates=a:0,b:0" in logs[-1]
    logs.clear()
    sweep(tmp_path, w, [], logs=logs, done=False, bookkeeping_requeue=True)
    assert "candidates=none" in logs[-1]            # (a) and (b) never ran


# --- same plans as before -------------------------------------------------------


def _world(clock, rows):
    merged = {("A", "m1.md"), ("A", "m2.md"), ("B", "m3.md"), ("C", "n1.md")}
    return World(clock, rows, merged=merged, never={("C", "b-n1.md")},
                 ahead={"b-r1.md": 2, "b-r2.md": 1, "b-r3.md": 4})


def _rows():
    return [row("A", "m1.md", "Review"), row("A", "m2.md", "Blocked"),
            row("A", "q1.md", "Queued"), row("B", "m3.md", "Review"),
            row("B", "r1.md", "Queued"), row("B", "r2.md", "Approved"),
            row("C", "n1.md", "Review"), row("C", "r3.md", "Approved"),
            row("C", "q2.md", "Queued")]


def _plans(out):
    return {k: sorted(out[k]) for k in ("planned", "done", "reviewed", "refused",
                                        "never_diverged", "errors", "skipped")}


def test_old_and_new_planning_agree_over_the_same_queue(tmp_path):
    rows = _rows()
    old_clock, new_clock = Clock(), Clock()
    old = sweep(tmp_path / "old", _world(old_clock, rows), rows,
                snapshot_mode=False, review=True)
    new = sweep(tmp_path / "new", _world(new_clock, rows), rows,
                snapshot_mode=True, review=True)
    assert _plans(new) == _plans(old)
    assert _plans(old)["planned"], "the fixture must produce plans"
    assert _plans(old)["never_diverged"] == ["C/n1.md"]


def test_old_and_new_agree_when_the_new_one_needs_many_bounded_passes(tmp_path):
    rows = _rows()
    old = sweep(tmp_path / "old", _world(Clock(), rows), rows,
                snapshot_mode=False, review=True)
    clock = Clock()
    w = _world(clock, rows)
    w.cost = 10.0
    seen = {k: set() for k in _plans(old)}
    for _ in range(12):
        out = sweep(tmp_path / "new", w, rows, snapshot_mode=True, budget=34,
                    review=True)
        for k, v in _plans(out).items():
            seen[k] |= set(v)
        if not out["pass"]["deferred"]:
            break
        clock.advance(60)
    assert {k: sorted(v) for k, v in seen.items()} == _plans(old)


def test_old_and_new_agree_after_a_replay_pass(tmp_path):
    rows = _rows()
    old = sweep(tmp_path / "old", _world(Clock(), rows), rows,
                snapshot_mode=False, review=True)
    clock = Clock()
    w = _world(clock, rows)
    sweep(tmp_path / "new", w, rows, review=True)
    clock.advance(HOUR)
    replay = sweep(tmp_path / "new", w, rows, review=True)
    assert replay["pass"]["checked"] == 0 and replay["pass"]["cached"] > 0
    assert _plans(replay) == _plans(old)


def test_an_unreadable_snapshot_leaves_the_repo_on_the_short_ttl(tmp_path):
    clock = Clock()
    rows = [row("A", "1.md", label="Queued")]
    w = World(clock, rows)
    orig = w.seams

    def seams(snapshot_mode=True):
        ns = orig(snapshot_mode)
        ns.tips = lambda root: None             # for-each-ref failed
        return ns
    w.seams = seams
    sweep(tmp_path, w, rows)
    clock.advance(HOUR)
    out = sweep(tmp_path, w, rows)
    assert out["pass"]["cached"] == 0 and len(w.calls["evidence"]) == 2


# --- the per-pass read-only git memo ---------------------------------------------


def test_git_memo_answers_repeated_read_only_questions_once(monkeypatch):
    spawned = []

    def fake_run(repo_root, args, timeout, env):
        spawned.append(args)
        return subprocess.CompletedProcess(args, 0, "origin", "")

    monkeypatch.setattr(store, "_git_run", fake_run)
    root = Path("C:/ws/A")
    store.git(root, "remote")
    store.git(root, "remote")
    assert len(spawned) == 2                              # no scope: never memoized
    memo = {}
    with git_memo.scope(memo):
        for _ in range(3):
            store.git(root, "remote")
            store.git(root, "rev-parse", "--verify", "--quiet", "refs/remotes/o/main")
        store.git(root, "fetch", "origin")                # writes: never memoized
        store.git(root, "fetch", "origin")
        store.git(Path("C:/ws/B"), "remote")              # another repo: its own entry
    assert [a[0] for a in spawned[2:]] == ["remote", "rev-parse", "fetch", "fetch", "remote"]


def test_a_fetch_drops_that_repos_memo_and_only_that_repos(tmp_path):
    clock = Clock()
    rows = [row("A", "1.md", label="Queued")]
    w = World(clock, rows)
    pass_ = bpass.BookkeepingPass(SimpleNamespace(state_dir=None), 60.0,
                                  clock.mono, clock.wall)
    pass_.memo[("git", str(Path("C:/ws/A")), ("remote",))] = "stale"
    pass_.memo[("git", str(Path("C:/ws/B")), ("remote",))] = "kept"
    out = {"skipped": []}
    bpass.fetched(w.seams(), "A", {}, lambda line: None, out, pass_)
    assert list(pass_.memo.values()) == ["kept"]


def test_the_sweep_measures_inside_the_pass_memo(tmp_path):
    clock = Clock()
    rows = [row("A", "1.md", label="Queued")]
    w = World(clock, rows)
    seen = []
    sm = w.seams()
    sm.evidence_row = lambda d, r, f: (seen.append(git_memo.active() is not None)
                                       or ("unmerged", "", ""))
    settings = SimpleNamespace(workspace=tmp_path, protected=frozenset(),
                               queue={"bookkeeping_done": True,
                                      "bookkeeping_done_dry_run": True},
                               state_dir=tmp_path / "st")
    qb.sweep(settings, None, rows, {}, NOW, seams=sm, clock=clock.mono,
             wall=clock.wall)
    assert seen == [True] and git_memo.active() is None


# --- a git call killed at the deadline defers ITS row, never the pass -------------


def _run(tmp_path, clock, rows, sm, logs=None, **queue):
    queue.setdefault("bookkeeping_done", True)
    queue.setdefault("bookkeeping_done_dry_run", True)
    settings = SimpleNamespace(workspace=tmp_path, protected=frozenset(),
                               queue=queue, state_dir=tmp_path / "st")
    return qb.sweep(settings, None, rows, {}, NOW, seams=sm, clock=clock.mono,
                    wall=clock.wall, log=(logs.append if logs is not None else None))


def test_a_timeout_in_step_a_after_the_verdict_defers_that_row_only(tmp_path):
    clock = Clock()
    rows = [row("A", "1.md", label="Queued"), row("A", "2.md", label="Queued")]
    w = World(clock, rows, merged={("A", "1.md"), ("A", "2.md")})
    sm = w.seams()

    def tip_on_main(root, branch, into):
        if branch == "b-1.md":                  # the straddling call: killed at the floor
            raise subprocess.TimeoutExpired(["git", "rev-list"], 2.0)
        return False
    sm.tip_on_main = tip_on_main
    logs = []
    out = _run(tmp_path, clock, rows, sm, logs)
    assert out["pass"]["cut"] == 1 and out["pass"]["deferred"] == 1
    assert out["pass"]["resume"] == {"a": "A/1.md"}
    assert [p for p in out["planned"] if "A/2.md" in p] and \
        not [p for p in out["planned"] if "A/1.md" in p]
    assert out["errors"] == [] and out["refused"] == []
    assert " cut=1 " in logs[-1]
    st = bpass.BookkeepingPass(SimpleNamespace(state_dir=tmp_path / "st"))
    assert not [k for k in st.rows if "1.md" in k]     # not cached, not recorded


def test_a_timeout_in_step_b_defers_that_row_and_the_pass_ends_cleanly(tmp_path):
    clock = Clock()
    rows = [row("A", "1.md", label="Queued"), row("A", "2.md", label="Queued")]
    w = World(clock, rows, ahead={"b-1.md": 2, "b-2.md": 2})
    sm = w.seams()
    real = sm.done_target

    killed = []

    def done_target(root, base):
        if base == "main" and not killed:       # the first row's first git call
            killed.append(1)
            raise subprocess.TimeoutExpired(["git", "symbolic-ref"], 2.0)
        return real(root, base)
    sm.done_target = done_target
    out = _run(tmp_path, clock, rows, sm, bookkeeping_done=False,
               bookkeeping_review=True, bookkeeping_review_dry_run=True)
    assert out["pass"]["cut"] == 1 and out["pass"]["deferred"] == 1
    assert len(out["planned"]) == 1 and "A/2.md" in out["planned"][0]


def test_a_failed_fetch_memo_still_dropped_when_fetch_raises(tmp_path):
    class Boom(BaseException):
        pass

    clock = Clock()
    pass_ = bpass.BookkeepingPass(SimpleNamespace(state_dir=None), 60.0,
                                  clock.mono, clock.wall)
    root = Path("C:/ws/A")
    pass_.memo[("git", str(root), ("remote",))] = "stale"

    def boom(_root):
        raise Boom()
    sm = SimpleNamespace(fetch=boom, repo_root=lambda repo: root)
    try:
        bpass.fetched(sm, "A", {}, lambda line: None, {"skipped": []}, pass_)
    except Boom:
        pass
    assert pass_.memo == {}


def test_a_failed_rev_list_is_not_a_settled_zero(monkeypatch):
    from agentflow_loop import queue_bookkeeping_seams as seams_mod
    monkeypatch.setattr(store, "resolved_branch_ref", lambda root, branch: "b")
    monkeypatch.setattr(store, "git", lambda *a, **k: subprocess.CompletedProcess(
        a, 128, "", "fatal: bad revision"))
    try:
        seams_mod._ahead(Path("."), "b", "origin/main")
    except RuntimeError as exc:
        assert "128" in str(exc)
    else:
        raise AssertionError("a failed rev-list must raise, not read as 0")
    monkeypatch.setattr(store, "git", lambda *a, **k: subprocess.CompletedProcess(
        a, 0, "3\n", ""))
    assert seams_mod._ahead(Path("."), "b", "origin/main") == 3


def test_an_unmeasured_ahead_is_remeasured_after_the_short_ttl_not_the_keyed_one(tmp_path):
    clock = Clock()
    rows = [row("A", "1.md", label="Queued")]
    w = World(clock, rows)
    sm = w.seams()
    calls = []

    def ahead(root, branch, base_ref):
        calls.append(branch)
        raise RuntimeError("git rev-list exited 128")
    sm.ahead = ahead
    kw = dict(bookkeeping_done=False, bookkeeping_review=True,
              bookkeeping_review_dry_run=True)
    _run(tmp_path, clock, rows, sm, **kw)
    clock.advance(bpass.NEGATIVE_TTL_S + 1)
    out = _run(tmp_path, clock, rows, sm, **kw)
    assert len(calls) == 2 and out["pass"]["cached"] == 0 and out["planned"] == []
