"""janitor_budget: per-kind time budgets, resume cursors, the worktree-size
cache, and the done_worktrees cheap-status pin (Janitor_Pass_Time_Budget
WP1-WP5). Fake clock + fake seams throughout; the measurement rows count
walks and git calls on a 228-row fixture rather than wall time.
"""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import janitor, janitor_budget, janitor_quarantine

NOW = datetime(2026, 11, 23, 15, 0, 0, tzinfo=timezone.utc)


def kinds(*on):
    """{every kind: False} plus the named ones True - publish_temp defaults on
    in _cfg, so an un-named kind must be explicitly off to keep a test's clock
    ticks and deferral list deterministic."""
    d = {k: False for k in janitor.KINDS}
    d.update({k: True for k in on})
    return d


def live_cfg(*on, **extra):
    return {"enabled": True, "dry_run": False, "kinds": kinds(*on), **extra}


def settings(tmp_path, janitor_cfg=None, protected=frozenset()):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return SimpleNamespace(state_dir=tmp_path / "sd", workspace=ws,
                           protected=protected, janitor=janitor_cfg or {})


def seams(tmp_path, *, pid_alive=None, procs=(), git=None, repos=(), protected=()):
    root = tmp_path / "wt"
    root.mkdir(exist_ok=True)
    return SimpleNamespace(
        temp_root=lambda: tmp_path / "temp",
        worktrees_root=lambda: root,
        pid_alive=pid_alive or (lambda pid: False),
        list_processes=lambda: list(procs),
        git=git or (lambda repo, *a: (1, "")),
        repos=lambda: list(repos),
        is_protected=lambda r: r in protected)


def clock_of(ticks):
    """A monotonic clock that consumes a scripted tick list; the last value
    repeats once the script runs out."""
    it = iter(ticks)
    last = [0.0]

    def clock():
        last[0] = next(it, last[0])
        return last[0]
    return clock


def marker(d: Path, pid: int) -> Path:
    m = d.with_name(d.name + ".janitor.json")
    m.write_text(json.dumps({"pid": pid, "started": NOW.isoformat()}),
                 encoding="utf-8")
    return m


def cursors_file(st) -> Path:
    return Path(st.state_dir) / "janitor" / "cursors.json"


def cursors(st) -> dict:
    p = cursors_file(st)
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}


def sizes_file(st) -> Path:
    return Path(st.state_dir) / "janitor" / "dir_sizes.json"


def verify_dir(tmp_path, name, hours=10) -> Path:
    d = tmp_path / "temp" / name
    d.mkdir(parents=True, exist_ok=True)
    t = (NOW - timedelta(hours=hours)).timestamp()
    os.utime(d, (t, t))
    return d


# --- WP1/WP4: budgets, cursors, isolation -----------------------------------------


def test_a_kind_over_budget_yields_mid_list_and_resumes_next_pass(tmp_path):
    """3 provably-dead verify dirs, a clock that dies after one row: the pass
    reaps one row, saves its cursor and names the deferral; the next pass
    resumes at the cursor. Reaping shrinks the list, so cursor 1 in the
    2-dir remainder is verify-2 - the ring then wraps to verify-1."""
    st = settings(tmp_path, live_cfg("verify_dirs"))
    for i in range(3):
        marker(verify_dir(tmp_path, f"agentflow-verify-{i}"), 999)
    # clock calls: pass_start, between-kind check, gate_for - then one
    # alive() per row after the first. 999 dies against kind_budget 60 and
    # pass_budget 600 alike; the deferral records the kind's own cursor.
    clock = clock_of([0.0, 0.0] + [999.0] * 50)
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path), clock=clock)
    assert len(out["reaped"]) == 1
    assert "agentflow-verify-0" in out["reaped"][0]
    assert out["deferred"] == ["verify_dirs: at row 1/3"]
    assert cursors(st) == {"verify_dirs": 1}
    # Pass 2: same dead-after-one clock - resumes at cursor 1 of the 2-row
    # remainder [verify-1, verify-2] -> verify-2 first, not verify-1
    clock = clock_of([1000.0, 1000.0] + [1999.0] * 50)
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path), clock=clock)
    assert len(out["reaped"]) == 1
    assert "agentflow-verify-2" in out["reaped"][0]
    assert cursors(st) == {"verify_dirs": 0}
    # Pass 3 processes the last row and clears the cursor
    clock = clock_of([2000.0, 2000.0] + [2999.0] * 50)
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path), clock=clock)
    assert len(out["reaped"]) == 1
    assert "agentflow-verify-1" in out["reaped"][0]
    assert cursors(st) == {}                      # finished: cursor cleared
    assert not (tmp_path / "temp" / "agentflow-verify-0.janitor.json").exists()


def test_a_kind_that_finishes_its_list_clears_and_restarts_at_zero(tmp_path):
    """Cursor wrap: a pass that completes the whole list clears the cursor, so
    the next pass starts at row 0 - the ring, not a one-shot offset."""
    st = settings(tmp_path, live_cfg("verify_dirs"))
    marker(verify_dir(tmp_path, "agentflow-verify-a"), 999)
    marker(verify_dir(tmp_path, "agentflow-verify-b"), 999)
    clock = clock_of([0.0] * 50)
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path), clock=clock)
    assert len(out["reaped"]) == 2 and cursors(st) == {}
    # a second pass over the (now empty) list leaves no cursor behind either
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path), clock=clock)
    assert out["reaped"] == [] and cursors(st) == {}


def test_a_mid_list_reap_still_visits_every_row_on_the_ring(tmp_path):
    """The cursor is an index into a list that shrinks under it: one-row passes
    still reach every survivor as the ring wraps."""
    st = settings(tmp_path, live_cfg("verify_dirs"))
    for c in "abcd":
        marker(verify_dir(tmp_path, f"agentflow-verify-{c}"), 999)
    # two one-row passes reap a then c (cursor 1 in the [b,c,d] remainder);
    # a full pass then reaps b and d - every row visited, none skipped
    for start in ([0.0, 0.0] + [999.0] * 50, [9.0, 9.0] + [1999.0] * 50):
        clock = clock_of(start)
        out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path), clock=clock)
    assert len(out["reaped"]) == 1
    clock = clock_of([0.0] * 50)
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path), clock=clock)
    assert len(out["reaped"]) == 2                    # b and d on the wrap
    assert not list((tmp_path / "temp").glob("agentflow-verify-?"))
    assert cursors(st) == {}


def test_a_slow_kind_cannot_starve_the_kinds_after_it(tmp_path):
    """WP1 isolation, pass cap off: verify_dirs defers mid-list;
    session_worktrees - a later kind - still runs its own rows this pass."""
    st = settings(tmp_path, live_cfg("verify_dirs", "session_worktrees",
                                     pass_budget_s=0))
    for i in range(3):
        marker(verify_dir(tmp_path, f"agentflow-verify-{i}"), 999)
    repo_root = tmp_path / "ws" / "Repo"
    wt = tmp_path / "claude" / "sess" / "scratchpad" / "wt" / "w1"
    wt.mkdir(parents=True)
    t = (NOW - timedelta(hours=30)).timestamp()
    os.utime(wt, (t, t))
    porcelain = (f"worktree {repo_root}\nHEAD {'a' * 40}\nbranch refs/heads/main"
                 f"\n\nworktree {wt}\nHEAD {'b' * 40}\ndetached\n")

    def git(repo, *args):
        if args[:2] == ("worktree", "list"):
            return 0, porcelain
        if args[:2] == ("merge-base", "--is-ancestor"):
            return 0, ""
        if args[0] == "status":
            return 0, ""
        return 0, ""
    clock = clock_of([0.0, 0.0] + [999.0] * 50)    # dies inside verify_dirs
    out = janitor.janitor_pass(st, NOW,
                               seams=seams(tmp_path, git=git, repos=["Repo"]),
                               clock=clock)
    assert out["deferred"] == ["verify_dirs: at row 1/3"]
    assert any("session_worktrees" in r for r in out["reaped"])   # it still ran
    assert not wt.exists()


def test_a_kind_failure_does_not_stop_the_next_kind(tmp_path, monkeypatch):
    """The existing per-kind exception isolation, pinned: a kind that raises
    is an errors line; the rest of the pass still runs."""
    from agentflow_loop import janitor_ledgers
    monkeypatch.setattr(janitor_ledgers, "ledgers_kind",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    st = settings(tmp_path, live_cfg("ledgers", "verify_dirs"))
    marker(verify_dir(tmp_path, "agentflow-verify-x"), 999)
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path),
                               clock=clock_of([0.0] * 50))
    assert any("ledgers: pass failed" in e for e in out["errors"])
    assert len(out["reaped"]) == 1                          # verify_dirs ran


def test_the_pass_cap_names_every_kind_it_never_reached(tmp_path):
    """WP4: pass_budget_s spent inside an early kind - every later enabled
    kind is named 'pass budget spent' in out["deferred"] and in janitor.jsonl."""
    st = settings(tmp_path, live_cfg("verify_dirs", "session_worktrees",
                                     "git_locks", pass_budget_s=30))
    for i in range(3):
        marker(verify_dir(tmp_path, f"agentflow-verify-{i}"), 999)
    # pass_deadline = 0+30; the between-kind check sees 999 >= 30: both later
    # kinds deferred wholesale.
    clock = clock_of([0.0, 0.0] + [999.0] * 50)
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path, repos=[]),
                               clock=clock)
    assert out["deferred"] == ["verify_dirs: at row 1/3",
                               "session_worktrees: pass budget spent",
                               "git_locks: pass budget spent"]
    rows = [json.loads(line) for line in
            (tmp_path / "sd" / "janitor.jsonl").read_text().splitlines()]
    pass_row = next(r for r in rows if r.get("kind") == "pass")
    assert "git_locks: pass budget spent" in pass_row["deferred"]
    assert pass_row["elapsed_s"] >= 999


def test_a_dry_run_preview_has_no_budgets_and_writes_no_state(tmp_path):
    """--dry-run keeps the old contract: the whole list runs, no cursors.json,
    no dir_sizes.json, no deferrals."""
    st = settings(tmp_path)
    for i in range(3):
        marker(verify_dir(tmp_path, f"agentflow-verify-{i}"), 999)
    clock = clock_of([0.0] + [999.0] * 50)
    out = janitor.janitor_pass(st, NOW, dry_run=True, seams=seams(tmp_path),
                               clock=clock)
    assert len(out["reaped"]) == 3                    # unbounded: all previewed
    assert "deferred" not in out
    assert not cursors_file(st).exists()
    assert not sizes_file(st).exists()


def test_kind_budget_s_parses_scalar_and_table(tmp_path):
    cfg = janitor._cfg(SimpleNamespace(janitor={"kind_budget_s": 42}))
    assert cfg["kind_budget_s"]["verify_dirs"] == 42.0
    assert cfg["kind_budget_s"]["done_worktrees"] == 42.0
    cfg = janitor._cfg(SimpleNamespace(
        janitor={"kind_budget_s": {"done_worktrees": 300, "verify_dirs": 15}}))
    assert cfg["kind_budget_s"]["done_worktrees"] == 300.0
    assert cfg["kind_budget_s"]["verify_dirs"] == 15.0
    assert cfg["kind_budget_s"]["ledgers"] == janitor_budget.DEFAULT_KIND_BUDGET_S
    cfg = janitor._cfg(SimpleNamespace(janitor={}))
    assert cfg["kind_budget_s"]["done_worktrees"] == 240.0
    assert cfg["pass_budget_s"] == janitor_budget.DEFAULT_PASS_BUDGET_S


def test_an_uncalled_kind_leaves_no_cursor(tmp_path):
    """A kind whose setup fails before the row loop writes no cursor row."""
    st = settings(tmp_path, live_cfg("done_worktrees"))
    sm = seams(tmp_path)
    sm.worktrees_root = lambda: tmp_path / "nonexistent-root"
    janitor.janitor_pass(st, NOW, seams=sm, clock=clock_of([0.0] * 10))
    assert cursors(st) == {}


# --- WP3: the worktree-size cache --------------------------------------------------


def test_the_size_cache_serves_the_second_read_without_a_walk(tmp_path, monkeypatch):
    d = tmp_path / "wt" / "Repo--x"
    (d / "sub").mkdir(parents=True)
    (d / "f.txt").write_text("x" * 100, encoding="utf-8")
    (d / "sub" / "g.txt").write_text("y" * 50, encoding="utf-8")
    st = settings(tmp_path)
    cache = janitor_budget.SizeCache(st, ttl_s=3600)
    calls = []
    real = janitor_quarantine._dir_bytes

    def spy(p, *a, **k):
        calls.append(str(p))
        return real(p)
    monkeypatch.setattr(janitor_quarantine, "_dir_bytes", spy)
    assert cache.dir_bytes(d, now_ts=NOW.timestamp()) == 150
    assert cache.dir_bytes(d, now_ts=NOW.timestamp()) == 150
    assert calls == [str(d)]                              # walked once


def test_the_cache_invalidates_on_a_fingerprint_change(tmp_path, monkeypatch):
    d = tmp_path / "wt" / "Repo--x"
    d.mkdir(parents=True)
    (d / "f.txt").write_text("x" * 100, encoding="utf-8")
    st = settings(tmp_path)
    cache = janitor_budget.SizeCache(st, ttl_s=3600)
    calls = []
    real = janitor_quarantine._dir_bytes
    monkeypatch.setattr(janitor_quarantine, "_dir_bytes",
                        lambda p, *a, **k: calls.append(str(p)) or real(p))
    assert cache.dir_bytes(d, now_ts=NOW.timestamp()) == 100
    (d / "new.txt").write_text("z" * 10, encoding="utf-8")   # top-level: new fp
    assert cache.dir_bytes(d, now_ts=NOW.timestamp()) == 110
    assert calls == [str(d), str(d)]                       # re-walked


def test_the_cache_rewalks_after_the_ttl(tmp_path, monkeypatch):
    d = tmp_path / "wt" / "Repo--x"
    d.mkdir(parents=True)
    (d / "f.txt").write_text("x" * 10, encoding="utf-8")
    st = settings(tmp_path)
    cache = janitor_budget.SizeCache(st, ttl_s=3600)
    calls = []
    real = janitor_quarantine._dir_bytes
    monkeypatch.setattr(janitor_quarantine, "_dir_bytes",
                        lambda p, *a, **k: calls.append(str(p)) or real(p))
    cache.dir_bytes(d, now_ts=NOW.timestamp())
    cache.dir_bytes(d, now_ts=NOW.timestamp() + 3599)        # inside TTL: cached
    assert calls == [str(d)]
    cache.dir_bytes(d, now_ts=NOW.timestamp() + 3601)        # past TTL: re-walk
    assert calls == [str(d), str(d)]


def test_the_cache_persists_and_prunes_gone_dirs(tmp_path):
    st = settings(tmp_path)
    d = tmp_path / "wt" / "Repo--x"
    d.mkdir(parents=True)
    (d / "f.txt").write_text("x" * 10, encoding="utf-8")
    gone = tmp_path / "wt" / "Repo--gone"
    cache = janitor_budget.SizeCache(st)
    cache.dir_bytes(d, now_ts=NOW.timestamp())
    assert cache.dir_bytes(gone, now_ts=NOW.timestamp()) == 0   # uncached
    stale = tmp_path / "wt" / "Repo--stale"
    cache._data[str(stale)] = {"bytes": 5, "fp": [0, 0], "ts": 0}
    cache._dirty = True
    cache.flush()
    data = json.loads(sizes_file(st).read_text(encoding="utf-8"))
    assert set(data) == {str(d)}                          # stale row pruned
    cache2 = janitor_budget.SizeCache(st)                  # reloads the file
    assert cache2.dir_bytes(d, now_ts=NOW.timestamp() + 60) == 10


def test_done_worktrees_uses_the_size_cache_across_passes(tmp_path, monkeypatch):
    """The 228-row measurement, hermetic: N reported worktree dirs (no .git -
    junction shell or plain dir) get bytes walked on pass 1; pass 2 with an
    unchanged fingerprint walks none. With the cache disabled (ttl 0) every
    pass pays all N walks - that pair of counts is the before/after number."""
    N = 228
    st = settings(tmp_path, live_cfg("done_worktrees"))
    sm = seams(tmp_path)
    for i in range(N):
        d = sm.worktrees_root() / f"Repo--shell-{i:03d}"
        (d / "sub").mkdir(parents=True)
        (d / "sub" / "f.bin").write_bytes(b"x" * 8)
    calls = []
    real = janitor_quarantine._dir_bytes
    monkeypatch.setattr(janitor_quarantine, "_dir_bytes",
                        lambda p, *a, **k: calls.append(str(p)) or real(p))
    out = janitor.janitor_pass(st, NOW, seams=sm, clock=clock_of([0.0] * 5000))
    assert len(out["reported"]) == N and len(calls) == N   # cold: one walk/row
    calls.clear()
    out = janitor.janitor_pass(st, NOW, seams=sm, clock=clock_of([0.0] * 5000))
    assert len(out["reported"]) == N and calls == []       # warm: zero walks
    # before-behaviour on demand: ttl 0 -> every pass walks all N rows
    p2 = tmp_path / "p2"
    p2.mkdir()
    st0 = settings(p2, live_cfg("done_worktrees", size_cache_ttl_s=0))
    sm2 = seams(p2)
    for i in range(N):
        d = sm2.worktrees_root() / f"Repo--shell-{i:03d}"
        (d / "sub").mkdir(parents=True)
        (d / "sub" / "f.bin").write_bytes(b"x" * 8)
    calls.clear()
    janitor.janitor_pass(st0, NOW, seams=sm2, clock=clock_of([0.0] * 5000))
    janitor.janitor_pass(st0, NOW, seams=sm2, clock=clock_of([0.0] * 5000))
    assert len(calls) == 2 * N                            # 228/pass, uncached


def test_done_worktrees_forgets_the_size_of_a_reaped_dir(tmp_path):
    """A deleted worktree's cached size must not survive to a same-named dir:
    pre-seed dir_sizes.json, reap the dir, the flushed cache lacks its row."""
    from tests_loop.test_janitor_done_worktrees import FakeGit, made
    st, sm, d, _repo_dir = made(tmp_path)
    sizes_file(st).parent.mkdir(parents=True, exist_ok=True)
    sizes_file(st).write_text(
        json.dumps({str(d): {"bytes": 999, "fp": [0, 0], "ts": 0}}),
        encoding="utf-8")
    sm.git = FakeGit(status=(0, "## x...origin/x\n"))
    out = janitor.janitor_pass(st, NOW, seams=sm, clock=clock_of([0.0] * 5000))
    assert not d.exists() and out["reaped"]
    data = json.loads(sizes_file(st).read_text(encoding="utf-8"))
    assert str(d) not in data


# --- WP3: the cheap git-status pin -------------------------------------------------


def test_done_worktrees_never_calls_status_with_ignored(tmp_path):
    """The Done+clean decision uses `git status --porcelain --branch` - no
    --ignored enumeration: an ignored .venv is not state worth counting dirty,
    and the flag's recursive listing is the expensive call (WP3). Pin the argv
    AND the decisions: ignored-only content still reaps; a real dirty line
    still keeps - identical to the old call on every shared fixture."""
    from tests_loop.test_janitor_done_worktrees import FakeGit, made
    st, sm, d, _repo_dir = made(tmp_path)
    (d / ".venv").mkdir()                                  # ignored-file fixture
    old = (NOW - timedelta(hours=3)).timestamp()           # a child create bumps
    os.utime(d, (old, old))                                # d's mtime - re-age it
    sm.git = FakeGit(status=(0, "## x...origin/x\n"))
    out = janitor.janitor_pass(st, NOW, seams=sm, clock=clock_of([0.0] * 5000))
    assert not out["errors"], f"pass errored: {out}"
    status_calls = [c for c in sm.git.calls if c[1] == "status"]
    assert status_calls and all("--ignored" not in c for c in status_calls), \
        f"no --porcelain status call: {out} / {sm.git.calls}"
    assert status_calls[0][2:] == ("--porcelain", "--branch")
    assert not d.exists() and out["reaped"]                # ignored .venv: reaps
    st, sm, d, _repo_dir = made(tmp_path / "dirty")
    sm.git = FakeGit(status=(0, "## x...origin/x\n M file.py\n"))
    out = janitor.janitor_pass(st, NOW, seams=sm, clock=clock_of([0.0] * 5000))
    assert d.exists() and any("dirty" in s for s in out["skipped"])


def test_dispatch_worktrees_still_needs_ignored_for_state_detection():
    """The OTHER worktree kind keeps --ignored: porcelain_junk reads `!!`
    entries to tell a .env (state quarantine would bury) from node_modules
    junk - the cheaper call would blind that check (F5)."""
    from agentflow_loop import janitor_worktree_proofs as proofs
    assert proofs.porcelain_junk("!! .env\n") == "ignored file (.env)"
    assert proofs.porcelain_junk("!! .venv\n") is None
    src = (Path(__file__).parent.parent
           / "agentflow_loop" / "janitor_worktrees.py").read_text(encoding="utf-8")
    assert '"status", "--porcelain", "--ignored"' in src


# --- cursor store shape -------------------------------------------------------------


def test_cursors_json_is_atomic_and_per_kind(tmp_path):
    st = settings(tmp_path)
    store = janitor_budget.CursorStore(st)
    store.save("done_worktrees", 5)
    store.save("verify_dirs", 2)
    assert json.loads(cursors_file(st).read_text(encoding="utf-8")) == \
        {"done_worktrees": 5, "verify_dirs": 2}
    store2 = janitor_budget.CursorStore(st)                # reloads the file
    assert store2.position("done_worktrees") == 5
    store2.clear("done_worktrees")
    assert cursors(st) == {"verify_dirs": 2}
    cursors_file(st).write_text("not json", encoding="utf-8")
    assert janitor_budget.CursorStore(st).position("x") == 0  # corrupt: fail open


def test_budgeted_rows_without_ctx_keys_is_the_old_contract():
    """A hand-built ctx (no gate, no cursors) iterates the whole list from
    row 0 and writes nothing - the pre-budget behaviour verbatim."""
    out = {}
    rows = list(janitor_budget.budgeted_rows({}, "k", [1, 2, 3], out))
    assert rows == [1, 2, 3] and "deferred" not in out


def test_budgeted_rows_processes_one_row_even_on_a_dead_gate(tmp_path):
    """The queue ring's own rule: a chronically spent share still completes
    one unit per pass, so the ring keeps advancing instead of pinning."""
    st = settings(tmp_path)
    store = janitor_budget.CursorStore(st)
    dead = janitor_budget.Gate(lambda: 999.0, 10.0)          # always past due
    ctx = {"cursors": store, "gate": dead}
    out = {}
    rows = list(janitor_budget.budgeted_rows(ctx, "k", [1, 2, 3], out))
    assert rows == [1]
    assert store.position("k") == 1
    assert out["deferred"] == ["k: at row 1/3"]


# --- Janitor_Pass_Budget_Inner: per-kind elapsed + budgets inside a row ---------


def test_the_pass_row_carries_per_kind_seconds(tmp_path):
    """Item 1: janitor.jsonl's pass row carries {kind: seconds} so an overrun
    is attributable to the kind - or to the trash purge - without a profiler."""
    st = settings(tmp_path, live_cfg("verify_dirs"))
    marker(verify_dir(tmp_path, "agentflow-verify-t"), 999)
    janitor.janitor_pass(st, NOW, seams=seams(tmp_path),
                         clock=clock_of([0.0] * 50))
    rows = [json.loads(line) for line in
            (tmp_path / "sd" / "janitor.jsonl").read_text().splitlines()]
    pass_row = next(r for r in rows if r.get("kind") == "pass")
    assert pass_row["kind_s"]["verify_dirs"] == 0.0
    assert "trash_purge" in pass_row["kind_s"]


def test_dir_bytes_stops_the_walk_when_the_gate_dies(tmp_path):
    """Item 3: _dir_bytes polls the gate inside the walk - a dead gate returns
    the partial total instead of finishing the tree."""
    d = tmp_path / "wt" / "big"
    d.mkdir(parents=True)
    for i in range(700):
        (d / f"f{i:03d}").write_bytes(b"x")
    assert janitor_quarantine._dir_bytes(d, alive=lambda: False) == 0
    calls = iter([True, True, False])
    partial = janitor_quarantine._dir_bytes(d, alive=lambda: next(calls, False))
    assert 0 < partial < 700


def test_a_spent_gate_skips_the_cached_size_walk(tmp_path):
    """Item 3, the skip half: a dead gate means the ctx-scoped size read pays
    no walk at all and caches nothing."""
    st = settings(tmp_path)
    d = tmp_path / "wt" / "Repo--x"
    (d / "sub").mkdir(parents=True)
    (d / "sub" / "f.bin").write_bytes(b"x" * 8)
    cache = janitor_budget.SizeCache(st, ttl_s=3600)
    assert cache.dir_bytes(d, now_ts=NOW.timestamp(),
                          alive=lambda: False) == 0
    assert str(d) not in cache._data
    assert cache.dir_bytes(d, now_ts=NOW.timestamp(),
                          alive=lambda: True) == 8


def test_a_gate_killed_walk_is_never_cached(tmp_path):
    """A walk the gate kills mid-way returns its partial total but is not
    remembered - a truncated size must never masquerade as measured."""
    st = settings(tmp_path)
    d = tmp_path / "wt" / "Repo--x"
    d.mkdir(parents=True)
    for i in range(600):
        (d / f"f{i:03d}").write_bytes(b"x")
    cache = janitor_budget.SizeCache(st, ttl_s=3600)
    calls = iter([True, True, False])
    size = cache.dir_bytes(d, now_ts=NOW.timestamp(),
                          alive=lambda: next(calls, False))
    assert 0 < size < 600 and str(d) not in cache._data


def test_purge_trash_folds_the_pass_deadline_into_its_budget(tmp_path):
    """Item 2: the 7-day purge honours the whole-pass deadline next to its
    own purge_budget_s - a spent pass defers every expired day."""
    st = settings(tmp_path)
    trash = tmp_path / "sd" / "janitor" / "trash"
    for name in ("2026-09-15", "2026-09-16"):
        (trash / name / "x").mkdir(parents=True)
    cfg = {"purge_budget_s": 30, "purge_max_folders": 5}
    out = janitor._purge_trash(st, NOW, cfg=cfg,
                               clock=clock_of([100.0] * 50), deadline=10.0)
    assert out == [] and (trash / "2026-09-15").is_dir()
    assert "trash_purge_deferred" in \
        (tmp_path / "sd" / "janitor.jsonl").read_text()


def test_a_spent_pass_budget_defers_the_purge_and_truncates_mid_walk(tmp_path):
    """End to end (items 2+3): a pass whose budget dies inside the row loop
    finishes the one row cheaply - the reap's size walk aborts on the dead
    gate - and the purge runs no folders on the pass's exhausted clock."""
    st = settings(tmp_path, live_cfg("verify_dirs", pass_budget_s=30))
    for i in range(3):
        marker(verify_dir(tmp_path, f"agentflow-verify-{i}"), 999)
    trash = tmp_path / "sd" / "janitor" / "trash" / "2026-09-15"
    trash.mkdir(parents=True)
    clock = clock_of([0.0, 0.0] + [999.0] * 60)
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path), clock=clock)
    assert len(out["reaped"]) == 1              # the one-row rule still applies
    assert out["deferred"] == ["verify_dirs: at row 1/3"]
    assert out["purged"] == [] and trash.is_dir()
    assert "trash_purge_deferred" in \
        (tmp_path / "sd" / "janitor.jsonl").read_text()
