import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import bookkeeping, levels

NOW = datetime(2026, 9, 23, 12, 0)


def s(tmp_path, **kw):
    sd = tmp_path / "state"
    base = dict(workspace=tmp_path / "ws", state_dir=sd,
                log_file=sd / "agentflow.log", protected=frozenset(),
                queue={"push_bookkeeping": True})
    base.update(kw)
    return SimpleNamespace(**base)


def d(repo):
    return SimpleNamespace(repo=repo)


def seams(scan_result, git_fn):
    return SimpleNamespace(scan=lambda workspace: scan_result, git=git_fn)


def fake_git(per_repo=None, default=(0, "")):
    """per_repo: {repo folder name: {full args tuple: (code, out)}}; unmatched -> default."""
    per_repo = per_repo or {}
    calls = []

    def git(repo, *args):
        name = Path(repo).name
        calls.append((name, args))
        return per_repo.get(name, {}).get(tuple(args), default)

    return git, calls


def on_main_with(script):
    """A script fragment for a checkout on main with an origin/main upstream."""
    return {("rev-parse", "--abbrev-ref", "HEAD"): (0, "main"),
            ("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"): (0, "origin/main"),
            **script}


# --- sweep ----------------------------------------------------------------------


def test_only_bookkeeping_commits_ahead_get_pushed(tmp_path):
    git, calls = fake_git({"RepoA": on_main_with({
        ("rev-list", "--left-right", "--count", "@{u}...HEAD"): (0, "0\t2"),
        ("log", "--format=%s", "@{u}..HEAD"):
            (0, "Queue: X.md Review -> Done (robert)\nRoadmap approved (robert-claude)")})})
    out = bookkeeping.sweep(s(tmp_path), seams([d("RepoA")], git))
    assert out == [{"repo": "RepoA", "action": "pushed", "reason": "", "count": 2}]
    assert ("fetch",) in [args for _, args in calls]               # ahead > 0 earns the fetch
    pushed = [args for _, args in calls if args[:1] == ("push",)]
    assert pushed == [("push",)]                                    # a plain push, no flags


def test_a_real_commit_ahead_skips_the_push(tmp_path):
    git, calls = fake_git({"RepoA": on_main_with({
        ("rev-list", "--left-right", "--count", "@{u}...HEAD"): (0, "0\t2"),
        ("log", "--format=%s", "@{u}..HEAD"):
            (0, "Queue: X.md Queued -> Approved (robert)\nFix the widget")})})
    out = bookkeeping.sweep(s(tmp_path), seams([d("RepoA")], git))
    assert out[0]["action"] == "skipped"
    assert out[0]["reason"] == "has non-bookkeeping commits" and out[0]["count"] == 2
    assert not [args for _, args in calls if args[:1] == ("push",)]


def test_a_coverage_snapshot_commit_is_bookkeeping(tmp_path):
    """The daily pass commits docs/coverage/latest.{json,md} as `coverage: ...` -
    the sweep must carry it like any other bookkeeping commit."""
    git, calls = fake_git({"RepoA": on_main_with({
        ("rev-list", "--left-right", "--count", "@{u}...HEAD"): (0, "0\t1"),
        ("log", "--format=%s", "@{u}..HEAD"):
            (0, "coverage: snapshot refresh (tower-b)")})})
    out = bookkeeping.sweep(s(tmp_path), seams([d("RepoA")], git))
    assert out == [{"repo": "RepoA", "action": "pushed", "reason": "", "count": 1}]
    assert [args for _, args in calls if args[:1] == ("push",)] == [("push",)]


def test_behind_upstream_is_skipped_without_a_push(tmp_path):
    """A behind count on the stale tracking ref can only grow after a fetch -
    the repo is refused up front, no network round-trip needed."""
    git, calls = fake_git({"RepoA": on_main_with({
        ("rev-list", "--left-right", "--count", "@{u}...HEAD"): (0, "3\t1")})})
    out = bookkeeping.sweep(s(tmp_path), seams([d("RepoA")], git))
    assert out[0]["action"] == "skipped" and out[0]["reason"] == "behind upstream"
    assert ("fetch",) not in [args for _, args in calls]
    assert not [args for _, args in calls if args[:1] in (("push",), ("merge",), ("rebase",))]


def test_a_behind_only_repo_skips_before_the_fetch_too(tmp_path):
    git, calls = fake_git({"RepoA": on_main_with({
        ("rev-list", "--left-right", "--count", "@{u}...HEAD"): (0, "5\t0")})})
    out = bookkeeping.sweep(s(tmp_path), seams([d("RepoA")], git))
    assert out[0] == {"repo": "RepoA", "action": "skipped",
                      "reason": "behind upstream", "count": 0}
    assert ("fetch",) not in [args for _, args in calls]


def test_a_protected_repo_gets_no_git_call_at_all(tmp_path):
    git, calls = fake_git()
    st_ = s(tmp_path, protected=frozenset({"ProtRepo"}))
    out = bookkeeping.sweep(st_, seams([d("ProtRepo")], git))
    assert out == [{"repo": "ProtRepo", "action": "skipped", "reason": "protected repo",
                    "count": 0}]
    assert calls == []


def test_a_feature_branch_checkout_is_skipped(tmp_path):
    git, calls = fake_git({"RepoA": {
        ("rev-parse", "--abbrev-ref", "HEAD"): (0, "directive/some-work")}})
    out = bookkeeping.sweep(s(tmp_path), seams([d("RepoA")], git))
    assert out[0]["action"] == "skipped" and "not main/master" in out[0]["reason"]
    assert not [args for _, args in calls if args[:1] in (("fetch",), ("push",))]


def test_a_repo_without_an_upstream_is_skipped(tmp_path):
    git, calls = fake_git({"RepoA": {
        ("rev-parse", "--abbrev-ref", "HEAD"): (0, "main"),
        ("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"): (1, "")}})
    out = bookkeeping.sweep(s(tmp_path), seams([d("RepoA")], git))
    assert out[0]["action"] == "skipped" and out[0]["reason"] == "no upstream"
    assert not [args for _, args in calls if args[:1] == ("push",)]


def test_nothing_ahead_is_skipped_quietly(tmp_path):
    """A level repo is the common case: the count says ahead == 0 and the
    sweep never spends the fetch."""
    git, calls = fake_git({"RepoA": on_main_with({
        ("rev-list", "--left-right", "--count", "@{u}...HEAD"): (0, "0\t0")})})
    out = bookkeeping.sweep(s(tmp_path), seams([d("RepoA")], git))
    assert out[0] == {"repo": "RepoA", "action": "skipped", "reason": "nothing to push",
                      "count": 0}
    assert ("fetch",) not in [args for _, args in calls]
    assert not [args for _, args in calls if args[:1] == ("push",)]


def test_a_push_failure_in_one_repo_still_sweeps_the_next(tmp_path):
    git, calls = fake_git({
        "RepoA": on_main_with({
            ("rev-list", "--left-right", "--count", "@{u}...HEAD"): (0, "0\t1"),
            ("log", "--format=%s", "@{u}..HEAD"): (0, "Queue: X.md Queued -> Approved (robert)"),
            ("push",): (1, "rejected: non-fast-forward")}),
        "RepoB": on_main_with({
            ("rev-list", "--left-right", "--count", "@{u}...HEAD"): (0, "0\t1"),
            ("log", "--format=%s", "@{u}..HEAD"): (0, "Queue: Y.md Review -> Done (robert)")})})
    out = bookkeeping.sweep(s(tmp_path), seams([d("RepoA"), d("RepoB")], git))
    by_repo = {r["repo"]: r for r in out}
    assert by_repo["RepoA"]["action"] == "skipped"
    assert "push failed" in by_repo["RepoA"]["reason"]
    assert by_repo["RepoB"] == {"repo": "RepoB", "action": "pushed", "reason": "", "count": 1}


def test_the_sweep_pushes_every_remote_the_checkout_has(tmp_path):
    """A checkout whose @{u} names a non-canonical remote still gets its queue
    bookkeeping onto every remote it has - the plain `git push` only ever
    reached the tracked one (the forkcopy-only failure, Small_Fixes_5 (f))."""
    git, calls = fake_git({"RepoA": on_main_with({
        ("rev-list", "--left-right", "--count", "@{u}...HEAD"): (0, "0\t1"),
        ("log", "--format=%s", "@{u}..HEAD"): (0, "Queue: X.md Queued -> Approved (robert)"),
        ("remote",): (0, "origin\nforkcopy")})})
    out = bookkeeping.sweep(s(tmp_path), seams([d("RepoA")], git))
    assert out == [{"repo": "RepoA", "action": "pushed", "reason": "", "count": 1}]
    pushed = [args for _, args in calls if args[:1] == ("push",)]
    assert pushed == [("push", "origin", "HEAD"), ("push", "forkcopy", "HEAD")]


def test_a_secondary_remote_failure_does_not_fail_the_sweep(tmp_path):
    """Per-remote best-effort, same as store.push_status: a remote that refuses
    is named in the reason, not a failed sweep, when another remote took it."""
    git, calls = fake_git({"RepoA": on_main_with({
        ("rev-list", "--left-right", "--count", "@{u}...HEAD"): (0, "0\t1"),
        ("log", "--format=%s", "@{u}..HEAD"): (0, "Queue: X.md Queued -> Approved (robert)"),
        ("remote",): (0, "origin\nforkcopy"),
        ("push", "forkcopy", "HEAD"): (1, "rejected: non-fast-forward")})})
    out = bookkeeping.sweep(s(tmp_path), seams([d("RepoA")], git))
    assert out[0]["action"] == "pushed" and out[0]["count"] == 1
    assert "forkcopy" in out[0]["reason"]


def test_every_remote_failing_is_the_old_push_failure(tmp_path):
    git, calls = fake_git({"RepoA": on_main_with({
        ("rev-list", "--left-right", "--count", "@{u}...HEAD"): (0, "0\t1"),
        ("log", "--format=%s", "@{u}..HEAD"): (0, "Queue: X.md Queued -> Approved (robert)"),
        ("remote",): (0, "origin\nforkcopy"),
        ("push", "origin", "HEAD"): (1, "rejected: non-fast-forward"),
        ("push", "forkcopy", "HEAD"): (1, "rejected: non-fast-forward")})})
    out = bookkeeping.sweep(s(tmp_path), seams([d("RepoA")], git))
    assert out[0]["action"] == "skipped" and "push failed" in out[0]["reason"]
    assert "origin" in out[0]["reason"] and "forkcopy" in out[0]["reason"]


def test_a_git_call_that_raises_is_that_repos_result_not_a_crash(tmp_path):
    def git(repo, *args):
        if Path(repo).name == "RepoA":
            raise RuntimeError("git exploded")
        return (0, "main" if args == ("rev-parse", "--abbrev-ref", "HEAD") else
                "origin/main" if args[:2] == ("rev-parse", "--abbrev-ref") else
                "0\t0" if args[:2] == ("rev-list", "--left-right") else "")

    out = bookkeeping.sweep(s(tmp_path), seams([d("RepoA"), d("RepoB")], git))
    by_repo = {r["repo"]: r for r in out}
    assert by_repo["RepoA"]["action"] == "skipped" and "git exploded" in by_repo["RepoA"]["reason"]
    assert by_repo["RepoB"]["reason"] == "nothing to push"


# --- the fast-path announce beside a landed push -----------------------------------


def capture_announce(monkeypatch):
    from directive_queue_mcp import relay
    sent = []
    monkeypatch.setattr(relay, "announce",
                        lambda kind, payload, **kw: sent.append((kind, payload)) or {})
    return sent


def test_a_pushed_sweep_announces_main_advanced_with_the_new_sha(tmp_path, monkeypatch):
    """The push the sweep landed is exactly what a sibling install's stale mirror
    cannot see; the announce closes that window to seconds."""
    sent = capture_announce(monkeypatch)
    git, _ = fake_git({"RepoA": on_main_with({
        ("rev-list", "--left-right", "--count", "@{u}...HEAD"): (0, "0\t1"),
        ("log", "--format=%s", "@{u}..HEAD"): (0, "Queue: X.md Queued -> Approved (robert)"),
        ("rev-parse", "HEAD"): (0, "cafe" * 10)})})
    out = bookkeeping.sweep(s(tmp_path), seams([d("RepoA")], git))
    assert out[0]["action"] == "pushed"
    assert sent == [("main_advanced", {"repo": "RepoA", "remote": "origin",
                                       "sha": "cafe" * 10, "suite": None})]


def test_a_skipped_or_failed_sweep_announces_nothing(tmp_path, monkeypatch):
    sent = capture_announce(monkeypatch)
    git, _ = fake_git({"RepoA": on_main_with({
        ("rev-list", "--left-right", "--count", "@{u}...HEAD"): (0, "0\t1"),
        ("log", "--format=%s", "@{u}..HEAD"): (0, "Queue: X.md Queued -> Approved (robert)"),
        ("push",): (1, "rejected")}),
        "RepoB": on_main_with({
            ("rev-list", "--left-right", "--count", "@{u}...HEAD"): (0, "0\t0")})})
    bookkeeping.sweep(s(tmp_path), seams([d("RepoA"), d("RepoB")], git))
    assert sent == []


def test_an_announce_failure_never_changes_the_sweep_result(tmp_path, monkeypatch):
    from directive_queue_mcp import relay
    monkeypatch.setattr(relay, "announce",
                        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("down")))
    git, _ = fake_git({"RepoA": on_main_with({
        ("rev-list", "--left-right", "--count", "@{u}...HEAD"): (0, "0\t1"),
        ("log", "--format=%s", "@{u}..HEAD"): (0, "Queue: X.md Queued -> Approved (robert)"),
        ("rev-parse", "HEAD"): (0, "cafe" * 10)})})
    out = bookkeeping.sweep(s(tmp_path), seams([d("RepoA")], git))
    assert out[0]["action"] == "pushed"


# --- the sweep's time budget, rotation and push backoff ---------------------------


def scripted_clock(*times):
    """A fake monotonic clock: each call pops the next scripted value, then
    holds the last one - `sweep` reads it once for the deadline and once
    before each repo."""
    seq = list(times)

    def clock():
        return seq.pop(0) if len(seq) > 1 else seq[0]

    return clock


def level_repo():
    """The cheapest sweepable checkout: on main, upstream set, nothing ahead."""
    return on_main_with(
        {("rev-list", "--left-right", "--count", "@{u}...HEAD"): (0, "0\t0")})


def test_budget_exhaustion_reports_honest_truncation(tmp_path):
    repos = [d("RepoA"), d("RepoB"), d("RepoC")]
    git, calls = fake_git({r: level_repo() for r in ("RepoA", "RepoB", "RepoC")})
    # clock: deadline = 0 + 60; RepoA is checked at t=0, then t=999 ends the pass
    out = bookkeeping.sweep(s(tmp_path), seams(repos, git),
                            budget_s=60, clock=scripted_clock(0, 0, 999))
    assert out == [
        {"repo": "RepoA", "action": "skipped", "reason": "nothing to push", "count": 0},
        {"repo": "*", "action": "skipped",
         "reason": "sweep budget exhausted: 2 repos unchecked", "count": 0}]
    assert all(name == "RepoA" for name, _args in calls)


def test_rotation_reaches_every_repo_across_bounded_passes(tmp_path):
    names = ["RepoA", "RepoB", "RepoC", "RepoD"]
    git, _ = fake_git({r: level_repo() for r in names})
    st_, sm_ = s(tmp_path), seams([d(r) for r in names], git)
    clock = scripted_clock(0, 0, 0, 999)               # two repos per pass, then out
    pass1 = bookkeeping.sweep(st_, sm_, budget_s=60, clock=clock)
    pass2 = bookkeeping.sweep(st_, sm_, budget_s=60, clock=scripted_clock(0, 0, 0, 999))
    assert [r["repo"] for r in pass1[:2]] == ["RepoA", "RepoB"]
    assert pass1[-1]["reason"] == "sweep budget exhausted: 2 repos unchecked"
    assert [r["repo"] for r in pass2[:2]] == ["RepoC", "RepoD"]   # started past RepoB
    assert pass2[-1]["reason"] == "sweep budget exhausted: 2 repos unchecked"
    swept = {r["repo"] for p in (pass1, pass2) for r in p if r["repo"] != "*"}
    assert swept == set(names)                                  # no starvation
    saved = json.loads((st_.state_dir / "bookkeeping-sweep.json").read_text())
    assert saved["last"] == "RepoD"                             # cursor under state_dir


def test_rotation_falls_back_to_an_in_process_cursor_without_state_dir(tmp_path):
    names = ["RepoA", "RepoB", "RepoC"]
    git, _ = fake_git({r: level_repo() for r in names})
    st_ = s(tmp_path)
    del st_.state_dir
    sm_ = seams([d(r) for r in names], git)
    pass1 = bookkeeping.sweep(st_, sm_, budget_s=60, clock=scripted_clock(0, 0, 999))
    pass2 = bookkeeping.sweep(st_, sm_, budget_s=60, clock=scripted_clock(0, 0, 0, 999))
    swept = [r["repo"] for p in (pass1, pass2) for r in p if r["repo"] != "*"]
    assert sorted(swept) == names


def test_the_budget_is_checked_between_repos_never_mid_push(tmp_path):
    """RepoA's clock blows the budget while its fetch/push run; the check sits
    at the repo boundary, so RepoA still finishes pushed and only RepoB is
    reported unchecked."""
    git, calls = fake_git({
        "RepoA": on_main_with({
            ("rev-list", "--left-right", "--count", "@{u}...HEAD"): (0, "0\t1"),
            ("log", "--format=%s", "@{u}..HEAD"):
                (0, "Queue: X.md Queued -> Approved (robert)")}),
        "RepoB": level_repo()})
    out = bookkeeping.sweep(s(tmp_path), seams([d("RepoA"), d("RepoB")], git),
                            budget_s=5, clock=scripted_clock(0, 0, 999))
    assert out[0] == {"repo": "RepoA", "action": "pushed", "reason": "", "count": 1}
    assert [a for _, a in calls if a[:1] == ("push",)] == [("push",)]
    assert out[1]["repo"] == "*" and "1 repos unchecked" in out[1]["reason"]


def test_a_repo_whose_push_failed_backs_off_then_retries(tmp_path):
    git, calls = fake_git({"FlakyRepo": on_main_with({
        ("rev-list", "--left-right", "--count", "@{u}...HEAD"): (0, "0\t1"),
        ("log", "--format=%s", "@{u}..HEAD"): (0, "Queue: X.md Queued -> Approved (robert)"),
        ("push",): (1, "rejected: non-fast-forward")})})
    st_, sm_ = s(tmp_path), seams([d("FlakyRepo")], git)
    out = bookkeeping.sweep(st_, sm_)
    assert out[0]["action"] == "skipped" and "push failed" in out[0]["reason"]
    for _ in range(bookkeeping.PUSH_BACKOFF_PASSES):
        calls.clear()
        out = bookkeeping.sweep(st_, sm_)
        assert out[0]["repo"] == "FlakyRepo" and "push backoff" in out[0]["reason"]
        assert calls == []                  # not even the cheap git calls during backoff
    calls.clear()
    out = bookkeeping.sweep(st_, sm_)
    assert "push failed" in out[0]["reason"]                # retried after the backoff
    assert [a for _, a in calls if a[:1] == ("push",)] == [("push",)]


# --- the full level's wiring ------------------------------------------------------


def _level_seams(git_fn, scan_result=()):
    return SimpleNamespace(spawn_tick=lambda: None, scan=lambda ws: list(scan_result),
                           git=git_fn)


def test_full_never_calls_the_sweep_with_the_flag_off(tmp_path):
    git, calls = fake_git()
    for queue in ({}, {"push_bookkeeping": False}, None):
        st_ = s(tmp_path) if queue is None else s(tmp_path, queue=queue)
        if queue is None:
            del st_.queue                                # a settings without the key at all
        out = levels.full(st_, {}, NOW, _level_seams(git, [d("RepoA")]))
        assert out == {"spawned": True} and calls == []


def test_full_runs_the_sweep_with_the_flag_on(tmp_path):
    git, calls = fake_git({"RepoA": on_main_with({
        ("rev-list", "--left-right", "--count", "@{u}...HEAD"): (0, "0\t1"),
        ("log", "--format=%s", "@{u}..HEAD"): (0, "Queue: X.md Queued -> Approved (robert)")})})
    out = levels.full(s(tmp_path), {}, NOW, _level_seams(git, [d("RepoA")]))
    assert out["spawned"] is True
    assert out["bookkeeping"] == [{"repo": "RepoA", "action": "pushed", "reason": "",
                                   "count": 1}]
