"""dispatch_worktrees (D2): proof-gated reap of sa-*/<repo>--<slug> worktrees,
holder tree-stops, the busy retry, and the --report/doctor surfaces. Injected
seams + tmp_path throughout - never a real repo, worktree, process or kill."""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import janitor, janitor_worktrees as jw

NOW = datetime(2026, 10, 5, 15, 0, 0, tzinfo=timezone.utc)
LIVE = {"enabled": True, "dry_run": False,
        "kinds": {k: True for k in janitor.KINDS}}


def settings(tmp_path, janitor_cfg=None, protected=frozenset()):
    ws = tmp_path / "ws"
    (ws / "Repo").mkdir(parents=True, exist_ok=True)
    (ws / "ProtectedApp").mkdir(exist_ok=True)
    return SimpleNamespace(state_dir=tmp_path / "sd", workspace=ws,
                           protected=protected, janitor=janitor_cfg or {})


class FakeGit:
    """Answerable git: {(basename, 'arg0', 'arg1'...): (code, out)} falls back
    per verb. calls records every invocation for assertions."""

    def __init__(self, answers=None):
        self.answers = answers or {}
        self.calls = []

    def __call__(self, repo, *args):
        self.calls.append((str(repo),) + tuple(args))
        if " ".join(args).startswith("status --porcelain"):
            return self.answers.get("status", (0, ""))
        if " ".join(args).startswith("rev-parse --abbrev-ref --symbolic-full-name"):
            return self.answers.get("upstream", (1, ""))
        if " ".join(args).startswith("rev-parse --abbrev-ref"):
            return self.answers.get("branch", (0, "sa/x"))
        if " ".join(args).startswith("rev-parse --git-common-dir"):
            return self.answers.get("common", (0, str(self._repo / ".git")))
        if " ".join(args).startswith("rev-parse"):
            return self.answers.get("sha", (0, "abc123"))
        if " ".join(args).startswith("rev-list"):
            return self.answers.get("beyond", (0, "1"))
        if " ".join(args).startswith("branch -r"):
            return self.answers.get("remotes", (0, "origin/sa/x"))
        if " ".join(args).startswith("branch -d"):
            return self.answers.get("branch-d", (0, ""))
        if " ".join(args).startswith("log -g"):
            return self.answers.get("reflog", (1, ""))   # unreadable: mtime wins
        if " ".join(args).startswith("worktree"):
            return self.answers.get("worktree", (0, ""))
        return (0, "")


def seams(tmp_path, *, git=None, procs=None, records=(), claims=None, stops=None,
          protected=()):
    root = tmp_path / "wt-root"
    root.mkdir(exist_ok=True)
    git = git or FakeGit()
    git._repo = tmp_path / "ws" / "Repo"
    if procs is None:                                     # a readable, benign table
        procs = [{"pid": 1, "ppid": 0, "name": "System", "created": 0.0,
                  "cmdline": "system idle"}]
    return SimpleNamespace(
        worktrees_root=lambda: root, git=git,
        pid_alive=lambda pid, *a: False,
        list_processes=lambda: list(procs),
        run_records=lambda: list(records),
        leases=lambda: dict(claims or {}),
        stop_tree=(stops.append if isinstance(stops, list)
                   else (stops or (lambda pid: None))),
        is_protected=lambda r: r in protected,
        repos=lambda: [], temp_root=lambda: tmp_path / "temp",
    )


def worktree(root: Path, name: str, hours_old=5) -> Path:
    d = root / name
    d.mkdir(parents=True)
    # A linked worktree carries .git as a FILE; without one a dir is not a
    # candidate at all (F6).
    (d / ".git").write_text("gitdir: /fake/repo/.git/worktrees/x", encoding="utf-8")
    t = (NOW - timedelta(hours=hours_old)).timestamp()
    os.utime(d, (t, t))
    return d


def proc(pid, name, cmdline="", created=None):
    return {"pid": pid, "ppid": 1, "name": name,
            "created": (NOW - timedelta(hours=3)).timestamp() if created is None
            else created, "cmdline": cmdline}


def test_kind_is_registered_and_others_stay_not_built(tmp_path):
    assert "dispatch_worktrees" in janitor.KINDS
    assert "dispatch_worktrees" not in janitor.NOT_YET_BUILT
    assert janitor._NOT_YET_PHASE.get("dispatch_worktrees") is None
    assert janitor.NOT_YET_BUILT == ("review_clones", "leases", "logs", "queue_writes")
    out = janitor.janitor_pass(settings(tmp_path), NOW, kinds={"review_clones"})
    assert out["errors"] == ["review_clones: not implemented (D2)"]


def test_reaps_pushed_clean_worktree_with_proof(tmp_path):
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path)
    d = worktree(sm.worktrees_root(), "sa-helper")
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert any("dispatch_worktrees" in r and "sa-helper" in r for r in out["reaped"])
    assert not d.exists()                                     # quarantined
    assert (tmp_path / "sd" / "janitor" / "trash").is_dir()
    assert any(c[-2:] == ("-d", "sa/x") or "-d" in c for c in sm.git.calls)


def test_refuses_when_process_alive(tmp_path):
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path)
    d = worktree(sm.worktrees_root(), "sa-held")
    # A non-helper process naming the worktree is not ours to stop -> keep.
    sm.list_processes = lambda: [proc(7, "chrome.exe", f"app {d}")]
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert d.exists() and not out["reaped"]
    assert any("in use" in s for s in out["skipped"])
    sm.list_processes = lambda: []                            # unreadable table
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert d.exists()
    assert any("process list unavailable" in s for s in out["skipped"])


def test_refuses_when_dirty(tmp_path):
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path, git=FakeGit({"status": (0, " M file.py")}))
    d = worktree(sm.worktrees_root(), "sa-dirty")
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert d.exists() and not out["reaped"]
    assert any("dirty" in s for s in out["skipped"])


def test_refuses_when_branch_unpushed_with_commits(tmp_path):
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path, git=FakeGit({"remotes": (0, ""), "beyond": (0, "3")}))
    d = worktree(sm.worktrees_root(), "sa-wip")
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert d.exists() and not out["reaped"]
    assert any("unpushed work" in s for s in out["skipped"])


def test_reaps_empty_worktree_with_no_commits(tmp_path):
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path, git=FakeGit({"remotes": (0, ""), "beyond": (0, "0")}))
    d = worktree(sm.worktrees_root(), "sa-empty")
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert not d.exists()
    assert any("sa-empty" in r for r in out["reaped"])


def test_refuses_when_run_or_lease_active(tmp_path):
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path)
    d = worktree(sm.worktrees_root(), "Repo--repo-thing-directive")
    run = {"repo": "Repo", "file": "Thing_Directive.md", "pid": 4321, "proc_started": 1.0}
    sm.pid_alive = lambda pid, *a: pid == 4321
    sm.run_records = lambda: [run]
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert d.exists() and any("run active" in s for s in out["skipped"])
    sm.run_records = lambda: []
    sm.leases = lambda: {"dispatch:Repo/Thing": {"key": "Repo--repo-thing-directive",
                                               "holder": "agent-1"}}
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert d.exists() and any("lease held" in s for s in out["skipped"])


def test_dry_run_reaps_nothing(tmp_path):
    st = settings(tmp_path)                                   # preview mode
    sm = seams(tmp_path)
    d = worktree(sm.worktrees_root(), "sa-dry")
    sm.list_processes = lambda: [proc(7, "python", f"cd {d} && uv run x")]
    out = janitor.janitor_pass(st, NOW, dry_run=True, seams=sm)
    assert d.exists()
    assert any("would stop pid 7" in r for r in out["reported"])
    assert not any("stopped" in r for r in out["reported"])
    assert not (tmp_path / "sd" / "janitor" / "trash").exists()


def test_stops_holding_process_tree_first(tmp_path):
    stops = []
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path, stops=stops)
    d = worktree(sm.worktrees_root(), "sa-stuck")
    holder = proc(77, "python.exe", f"uv run agentflow lint --cwd {d}")
    other = proc(88, "chrome.exe", "an unrelated window")
    sm.list_processes = lambda: [holder, other]
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert stops == [77]                                      # helper-name tree only
    assert not d.exists()


def test_busy_directory_retries_next_pass(tmp_path, monkeypatch):
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path)
    d = worktree(sm.worktrees_root(), "sa-busy")
    sm.list_processes = lambda: [proc(9, "python", f"cd {d}")]
    # First pass: the quarantine rename fails busy -> skipped with blockers,
    # and never a partial copy (F4).
    monkeypatch.setattr(os, "rename",
                        lambda *a, **k: (_ for _ in ()).throw(PermissionError("busy")))
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert d.exists()
    assert any("busy" in s for s in out["skipped"]) and not out["errors"]
    assert not list((tmp_path / "sd" / "janitor" / "trash").rglob("sa-busy*"))
    lines = [json.loads(l) for l in
             (tmp_path / "sd" / "janitor.jsonl").read_text().splitlines()]
    assert any(l.get("blocked_by") for l in lines)
    # Next pass: the blocker is gone, the move succeeds.
    monkeypatch.undo()
    sm.list_processes = lambda: [proc(9, "python", "elsewhere")]
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert not d.exists() and any("sa-busy" in r for r in out["reaped"])


def test_unlisted_and_protected_names_never_touched(tmp_path):
    st = settings(tmp_path, LIVE,
                  protected=frozenset({"ProtectedApp"}))
    sm = seams(tmp_path, protected={"ProtectedApp"})
    root = sm.worktrees_root()
    weird = worktree(root, "random-dir")
    protected_wt = worktree(root, "ProtectedApp--x-branch")
    nested = worktree(root, "_prewarm")
    out = janitor.janitor_pass(st, NOW, seams=sm)
    for d in (weird, protected_wt, nested):
        assert d.exists()
    assert not out["reaped"]


def test_caps_respected(tmp_path):
    cfg = dict(LIVE, caps={"max_per_pass": 1, "max_bytes_per_pass": 10**9})
    st = settings(tmp_path, cfg)
    sm = seams(tmp_path)
    for i in range(3):
        worktree(sm.worktrees_root(), f"sa-{i}")
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert len(out["reaped"]) == 1
    assert sum("max_per_pass" in s for s in out["skipped"]) >= 1


def test_report_summarises_last_pass(tmp_path):
    sd = tmp_path / "sd"
    assert jw.report_text(sd) == "janitor: no pass recorded yet"
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path)
    worktree(sm.worktrees_root(), "sa-x")
    worktree(sm.worktrees_root(), "sa-y")
    janitor.janitor_pass(st, NOW, seams=sm)
    summary = jw.last_pass_summary(st.state_dir)
    assert summary["reaped"] == 2 and summary["errors"] == 0
    text = jw.report_text(st.state_dir, {"dry_run": True})
    assert "reaped 2" in text and "dry_run is true" in text


def test_report_names_a_trash_dir_stuck_in_purge(tmp_path):
    """A day dir that hit TRASH_PURGE_MAX_ATTEMPTS shows up in --report as
    needing attention, not just as another silent trash_purge line."""
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path)
    day = tmp_path / "sd" / "janitor" / "trash" / "2026-09-19"   # >7d before NOW
    (day / "x").mkdir(parents=True)
    att = tmp_path / "sd" / "janitor" / "purge_attempts.json"
    att.parent.mkdir(parents=True, exist_ok=True)
    att.write_text(json.dumps(
        {"2026-09-19": {"attempts": janitor.TRASH_PURGE_MAX_ATTEMPTS,
                        "last_error": "locked"}}), encoding="utf-8")
    janitor.janitor_pass(st, NOW, seams=sm)
    summary = jw.last_pass_summary(st.state_dir)
    assert summary["trash_failed"][-1]["stuck"] is True
    text = jw.report_text(st.state_dir, {})
    assert "trash needs attention" in text and "2026-09-19" in text
    assert day.exists()                                          # given up, not deleted


def test_doctor_line_summarises_last_pass(tmp_path):
    st = settings(tmp_path, LIVE)
    ok, text = jw.doctor_line(st)
    assert text == "janitor: enabled but no pass recorded yet" and not ok
    sm = seams(tmp_path)
    worktree(sm.worktrees_root(), "sa-z")
    janitor.janitor_pass(st, NOW, seams=sm)
    ok, text = jw.doctor_line(st)                       # log ts is real wall-clock
    assert ok and "last pass" in text and "reaped 1" in text
    st_off = settings(tmp_path, {"enabled": False})
    assert jw.doctor_line(st_off) == (True, "janitor off")


# --- review-hardening regressions (F1-F7) --------------------------------------


def test_a_worktree_of_a_protected_repo_is_never_touched(tmp_path):
    """F1: an sa-* name carries no repo part, so the old name check never fired.
    Protection must be proven against the repo that OWNS the worktree."""
    st = settings(tmp_path, LIVE,
                  protected=frozenset({"ProtectedApp"}))
    sm = seams(tmp_path, protected={"ProtectedApp"})
    sm.git._repo = tmp_path / "ws" / "ProtectedApp"
    d = worktree(sm.worktrees_root(), "sa-pulse-helper")
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert d.exists() and not out["reaped"]
    assert any("protected repo" in s for s in out["skipped"])
    # The default seam matches case-insensitively.
    assert janitor.default_seams(st).is_protected("protectedapp")


def test_holder_matching_needs_a_path_boundary(tmp_path):
    """F2: a process naming sa-foo-2 is not a holder of sa-foo - and is only
    ever stopped for the tree it actually holds."""
    st = settings(tmp_path, LIVE)
    stops = []
    sm = seams(tmp_path, stops=stops)
    d = worktree(sm.worktrees_root(), "sa-foo")
    d2 = worktree(sm.worktrees_root(), "sa-foo-2")
    sm.list_processes = lambda: [proc(7, "python", f"cd {d2} && uv run x")]
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert not d.exists() and not d2.exists()
    assert stops == [7]                              # stopped once, for sa-foo-2 only


def test_holder_match_covers_forward_slash_and_boundaries():
    from agentflow_loop.janitor_worktree_proofs import needle_hit
    assert not needle_hit(r"c:\wt\sa-foo", r"cd c:\wt\sa-foo-2 && x")
    assert not needle_hit(r"c:\wt\Repo--x", r"cd c:\wt\Repo--x-2 && x")
    assert not needle_hit(r"c:\wt\sa-foo", r"cd c:\wt\sa-foox && x")
    assert needle_hit(r"c:\wt\sa-foo", "cd c:/wt/sa-foo && x")
    assert needle_hit(r"c:\wt\sa-foo", r'git -C "c:\wt\sa-foo" push')
    assert needle_hit(r"c:\wt\sa-foo", r"cd c:\wt\sa-foo\sub && x")
    # , = ] tab are boundaries too (quoted lists, env assignments, arg glue)
    assert needle_hit(r"c:\wt\sa-foo", 'run["c:\\wt\\sa-foo"]')
    assert needle_hit(r"c:\wt\sa-foo", r"cd\tc:\wt\sa-foo\t--verbose")
    assert needle_hit(r"c:\wt\sa-foo", r"WT=c:\wt\sa-foo,x=1")


def test_holder_matching_also_sees_the_unresolved_spelling(tmp_path, monkeypatch):
    """A cmdline naming the path through its junction/8.3 spelling still hits -
    the literal spelling is a second needle beside the resolved one."""
    d = tmp_path / "wt"
    monkeypatch.setattr(jw, "_norm", lambda p: r"c:\real\wt")   # resolved form
    rows = [proc(7, "python", f"cd {d} && x")]                  # literal form
    assert jw._holders(d, rows) == rows


def test_no_force_is_ever_passed_to_git(tmp_path):
    """N1: a re-dispatch recreating the same name in the rename window must
    never be force-deleted - `worktree remove --force` is gone entirely."""
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path)
    worktree(sm.worktrees_root(), "sa-clean")
    janitor.janitor_pass(st, NOW, seams=sm)
    assert not any("--force" in c or "-D" in c for c in sm.git.calls)


def test_a_git_failure_mid_move_never_aborts_the_pass(tmp_path):
    """N2: _repo_root/_branch_info outside try would let one worktree's git
    error kill the whole pass; each is wrapped so later trees still reap."""
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path)
    a = worktree(sm.worktrees_root(), "sa-a")
    b = worktree(sm.worktrees_root(), "sa-b")
    real, calls = sm.git, {"n": 0}

    def git(repo, *args):
        if args == ("rev-parse", "--git-common-dir"):
            calls["n"] += 1
            if calls["n"] == 2:                       # sa-a's post-proof probe
                raise OSError("git died")
        return real(repo, *args)
    sm.git = git
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert a.exists() and not b.exists()
    assert any("pre-move probe" in e for e in out["errors"])
    assert not any("sa-b" in s for s in out["skipped"])


def test_a_janitor_never_kills_its_own_ancestry(tmp_path):
    """F2: self plus every ppid ancestor is excluded, not just the parent."""
    st = settings(tmp_path, LIVE)
    stops = []
    sm = seams(tmp_path, stops=stops)
    d = worktree(sm.worktrees_root(), "sa-nested")
    me = os.getpid()
    stale = (NOW - timedelta(hours=3)).timestamp()
    sm.list_processes = lambda: [
        {"pid": me, "ppid": 500, "name": "python", "created": stale,
         "cmdline": "agentflow janitor"},
        {"pid": 500, "ppid": 0, "name": "bash", "created": stale,
         "cmdline": f"bash --rcfile {d}/env.sh"},
        proc(88, "python", f"cd {d} && x"),
    ]
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert stops == [88]                                     # the ancestor is never stopped
    assert not d.exists()


def test_a_young_holder_is_never_killed(tmp_path):
    """F3: a helper naming the worktree but younger than min_age may be a live
    dispatch the records have not caught yet - never stopped, never reaped."""
    st = settings(tmp_path, LIVE)
    stops = []
    sm = seams(tmp_path, stops=stops)
    d = worktree(sm.worktrees_root(), "sa-young-holder")
    fresh = (NOW - timedelta(minutes=30)).timestamp()
    sm.list_processes = lambda: [proc(7, "python", f"cd {d}", created=fresh)]
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert stops == [] and d.exists()
    assert any("not provably stale" in s for s in out["skipped"])


def test_a_fresh_holder_seen_at_reap_time_is_a_keep(tmp_path):
    """F3/TOCTOU: the pass-start table was clean; a young holder appearing by
    the time the worktree's turn comes must be seen - it is a keep."""
    st = settings(tmp_path, LIVE)
    stops = []
    sm = seams(tmp_path, stops=stops)
    d = worktree(sm.worktrees_root(), "sa-toc")
    empty = [proc(1, "idle", "kernel")]
    fresh = [proc(7, "python", f"cd {d}",
                  created=(NOW - timedelta(minutes=10)).timestamp())]
    calls = [empty, fresh]
    sm.list_processes = lambda: calls.pop(0) if calls else fresh
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert stops == [] and d.exists()
    assert any("not provably stale" in s for s in out["skipped"])


def test_a_rename_failure_never_leaves_a_partial_copy(tmp_path, monkeypatch):
    """F4: quarantine is os.rename only - no copy+delete fallback. A failure
    leaves the source fully intact and no quarantined copy."""
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path)
    d = worktree(sm.worktrees_root(), "sa-locked")
    (d / "secret.txt").write_text("data", encoding="utf-8")
    monkeypatch.setattr(os, "rename",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("locked")))
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert d.exists() and (d / "secret.txt").exists()
    assert not list((tmp_path / "sd" / "janitor" / "trash").rglob("sa-locked*"))


def test_cross_volume_state_dir_is_an_error_not_a_half_move(tmp_path, monkeypatch):
    """F4: state_dir on another volume would force the copy fallback - the
    pass refuses it up front instead."""
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path)
    d = worktree(sm.worktrees_root(), "sa-crossvol")
    monkeypatch.setattr(jw, "same_volume", lambda a, b: False)
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert d.exists() and any("different volumes" in e for e in out["errors"])


def test_an_ignored_env_file_is_a_keep_not_junk(tmp_path):
    """F5: --ignored surfaces .env and local data; only named build junk passes."""
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path, git=FakeGit({"status": (0, "!! .env\n")}))
    d = worktree(sm.worktrees_root(), "sa-env")
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert d.exists() and any("ignored file" in s for s in out["skipped"])


def test_known_build_junk_still_reaps(tmp_path):
    """F5: node_modules/.venv/__pycache__ ignored entries are fine to reap."""
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path, git=FakeGit({
        "status": (0, "!! node_modules/\n!! .venv/\n!! pkg/__pycache__/\n")}))
    d = worktree(sm.worktrees_root(), "sa-junk")
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert not d.exists()


def test_a_dir_without_a_git_file_is_never_a_candidate(tmp_path):
    """F6: only linked worktrees carry .git as a file; a plain dir is ignored."""
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path)
    d = sm.worktrees_root() / "sa-plaindir"
    d.mkdir()
    t = (NOW - timedelta(hours=5)).timestamp()
    os.utime(d, (t, t))
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert d.exists() and not out["reaped"]


def test_a_link_entry_is_never_a_candidate(tmp_path, monkeypatch):
    """F6: a junction/symlink entry is a pointer, not a tree - never moved."""
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path)
    d = worktree(sm.worktrees_root(), "sa-link")
    monkeypatch.setattr(jw, "is_link", lambda p: Path(p) == d)
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert d.exists() and not out["reaped"]


def test_a_post_move_error_is_not_swallowed_as_busy(tmp_path, monkeypatch):
    """F7: busy is only diagnosed when the source still exists. A failure in
    the post-move steps is a real error, never popped as busy."""
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path)
    d = worktree(sm.worktrees_root(), "sa-deregfail")
    monkeypatch.setattr(jw, "_deregister",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("gone")))
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert not d.exists()                                # the rename itself landed
    assert any("post-reap" in e for e in out["errors"])
    assert not any("busy" in s for s in out["skipped"])


def test_no_kill_once_the_cap_is_reached(tmp_path):
    """F3: caps bind before _stop_holders - a worktree refused by the count cap
    never has its holder stopped for nothing."""
    cfg = dict(LIVE, caps={"max_per_pass": 1, "max_bytes_per_pass": 10**9})
    st = settings(tmp_path, cfg)
    stops = []
    sm = seams(tmp_path, stops=stops)
    a = worktree(sm.worktrees_root(), "sa-a")
    b = worktree(sm.worktrees_root(), "sa-b")
    sm.list_processes = lambda: [proc(7, "python", f"cd {b}"),
                                 proc(8, "python", f"cd {a}")]
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert stops == [8]                                   # only sa-a's holder
    assert len(out["reaped"]) == 1
    assert b.exists() and any("max_per_pass" in s for s in out["skipped"])


def test_bytes_cap_binds(tmp_path):
    """max_bytes_per_pass keeps later candidates - no reap, no kill."""
    cfg = dict(LIVE, caps={"max_per_pass": 20, "max_bytes_per_pass": 60})
    st = settings(tmp_path, cfg)
    stops = []
    sm = seams(tmp_path, stops=stops)
    a = worktree(sm.worktrees_root(), "sa-a")
    b = worktree(sm.worktrees_root(), "sa-b")
    sm.list_processes = lambda: [proc(7, "python", f"cd {b}")]
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert len(out["reaped"]) == 1 and b.exists()
    assert stops == [] and any("max_bytes" in s for s in out["skipped"])


def test_a_young_worktree_is_kept(tmp_path):
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path)
    d = worktree(sm.worktrees_root(), "sa-young", hours_old=0.5)
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert d.exists() and any("young" in s for s in out["skipped"])


def test_an_unreadable_beyond_count_is_a_keep(tmp_path):
    """beyond=None means unpushed-with-unprovable-count - always a keep."""
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path, git=FakeGit({"remotes": (0, ""), "beyond": (1, "")}))
    d = worktree(sm.worktrees_root(), "sa-sha")
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert d.exists() and any("unpushed work" in s for s in out["skipped"])


def test_branch_delete_is_never_forced(tmp_path):
    """-d only: -D/--force never reaches git branch, ever."""
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path)
    worktree(sm.worktrees_root(), "sa-clean")
    janitor.janitor_pass(st, NOW, seams=sm)
    branch_calls = [c for c in sm.git.calls if "branch" in c]
    assert branch_calls and any("-d" in c for c in branch_calls)
    assert not any("-D" in c or "--force" in c for c in branch_calls)


def test_mixed_keep_and_reap_are_isolated(tmp_path):
    """One young candidate never blocks the clean one."""
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path)
    good = worktree(sm.worktrees_root(), "sa-good")
    young = worktree(sm.worktrees_root(), "sa-young", hours_old=0.5)
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert not good.exists() and young.exists()
    assert len(out["reaped"]) == 1 and len(out["skipped"]) == 1


def test_prewarm_marker_is_never_a_candidate(tmp_path):
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path)
    d = worktree(sm.worktrees_root(), "sa-prewarm")
    (d / ".agentflow-prewarm").touch()
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert d.exists() and not out["reaped"]


def test_unlink_links_never_descends_into_a_link(tmp_path, monkeypatch):
    """A link is rmdir'd whole; its target's tree is never walked."""
    from directive_queue_mcp import worktree as wt
    root = tmp_path / "tree"
    real = tmp_path / "real" / "inner"
    real.mkdir(parents=True)
    link = root / "dep"
    link.mkdir(parents=True)
    monkeypatch.setattr(wt, "_is_link", lambda p: Path(p) == link)
    assert janitor._unlink_links(root) == 1
    assert not link.exists() and real.exists()
