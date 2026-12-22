"""janitor_pass: the three D1 kinds against tmp_path fixtures - fake process tables and
fake git, never a real process and never the real %LOCALAPPDATA%/Temp."""

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import janitor, janitor_trash

NOW = datetime(2026, 9, 27, 15, 0, 0, tzinfo=timezone.utc)
LIVE = {"enabled": True, "dry_run": False,
        "kinds": {"verify_dirs": True, "orphan_processes": True, "session_worktrees": True}}


def settings(tmp_path, janitor_cfg=None, protected=frozenset()):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return SimpleNamespace(state_dir=tmp_path / "sd", workspace=ws,
                           protected=protected, janitor=janitor_cfg or {})


def seams(tmp_path, *, pid_alive=None, procs=(), git=None, repos=(), protected=()):
    return SimpleNamespace(
        temp_root=lambda: tmp_path / "temp",
        pid_alive=pid_alive or (lambda pid: False),
        list_processes=lambda: list(procs),
        git=git or (lambda repo, *a: (1, "")),
        repos=lambda: list(repos),
        is_protected=lambda r: r in protected,
    )


def old(d: Path, hours: float) -> Path:
    """A dir whose mtime is `hours` before NOW."""
    d.mkdir(parents=True)
    t = (NOW - timedelta(hours=hours)).timestamp()
    os.utime(d, (t, t))
    return d


def marker(d: Path, pid: int, text=None) -> Path:
    m = d.with_name(d.name + ".janitor.json")
    m.write_text(text if text is not None
                 else json.dumps({"pid": pid, "started": NOW.isoformat()}),
                 encoding="utf-8")
    return m


def log_lines(st) -> list[dict]:
    log = Path(st.state_dir) / "janitor.jsonl"
    return ([json.loads(l) for l in log.read_text(encoding="utf-8").splitlines() if l.strip()]
            if log.is_file() else [])


# --- gating ----------------------------------------------------------------------


def test_a_disabled_install_is_a_no_op(tmp_path):
    st = settings(tmp_path)                                     # no [janitor] at all
    d = old(tmp_path / "temp" / "agentflow-verify-dead", 10)
    marker(d, 999)
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path))
    assert out == {"reaped": [], "reported": [], "skipped": [], "purged": [], "errors": []}
    assert d.exists() and log_lines(st) == []                   # nothing moved, nothing logged


def test_dry_run_previews_everything_without_config_or_writes(tmp_path):
    st = settings(tmp_path)                                     # enabled=false
    d = old(tmp_path / "temp" / "agentflow-verify-dead", 1)
    marker(d, 999)                                              # dead pid: provably dead
    out = janitor.janitor_pass(st, NOW, dry_run=True, seams=seams(tmp_path))
    assert len(out["reaped"]) == 1 and "verify_dirs" in out["reaped"][0]
    assert d.exists()                                           # simulated: nothing moved
    assert (tmp_path / "temp" / "agentflow-verify-dead.janitor.json").exists()
    assert not (tmp_path / "sd" / "janitor").exists()           # no trash, no log file


def test_a_not_yet_built_kind_reports_not_implemented(tmp_path):
    st = settings(tmp_path)
    out = janitor.janitor_pass(st, NOW, kinds={"review_clones"})
    assert out["errors"] == ["review_clones: not implemented (D2)"]
    out = janitor.janitor_pass(st, NOW, dry_run=True, kinds={"logs", "review_clones"})
    assert "review_clones: not implemented (D2)" in out["errors"]
    assert "logs: not implemented (D3)" in out["errors"]


def test_an_unknown_kind_is_an_error_not_a_silent_pass(tmp_path):
    out = janitor.janitor_pass(settings(tmp_path), NOW, dry_run=True, kinds={"verfy_dirs"})
    assert out["errors"] == ["verfy_dirs: unknown kind"]


def test_a_disabled_kind_is_reported_skipped_on_a_live_pass(tmp_path):
    cfg = {"enabled": True, "dry_run": False, "kinds": {"orphan_processes": True}}
    st = settings(tmp_path, cfg)
    d = old(tmp_path / "temp" / "agentflow-verify-dead", 10)
    marker(d, 999)
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path))
    assert "verify_dirs: disabled ([janitor.kinds] verify_dirs = false)" in out["skipped"]
    assert any("session_worktrees: disabled" in s for s in out["skipped"])
    assert d.exists()                                           # a disabled kind never reaps


# --- _cfg -------------------------------------------------------------------------


def test_cfg_defaults_everything_off():
    cfg = janitor._cfg(SimpleNamespace())                       # no .janitor at all
    assert cfg["enabled"] is False and cfg["dry_run"] is True
    assert cfg["kinds"] == {k: k == "publish_temp" for k in janitor.KINDS}
    assert cfg["max_per_pass"] == 20 and cfg["max_bytes_per_pass"] == 2_000_000_000


def test_cfg_reads_the_permissive_dict():
    st = SimpleNamespace(janitor={"enabled": True, "dry_run": False,
                                  "kinds": {"verify_dirs": True},
                                  "caps": {"max_per_pass": 3}})
    cfg = janitor._cfg(st)
    assert cfg["enabled"] is True and cfg["dry_run"] is False
    assert cfg["kinds"]["verify_dirs"] is True and cfg["kinds"]["session_worktrees"] is False
    assert cfg["max_per_pass"] == 3


# --- verify_dirs --------------------------------------------------------------------


def test_a_marker_with_a_dead_pid_reaps_at_any_age(tmp_path):
    st = settings(tmp_path, LIVE)
    d = old(tmp_path / "temp" / "agentflow-verify-k1lled", 1)   # fresh - age would not prove it
    m = marker(d, 4242)
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path))
    assert len(out["reaped"]) == 1 and "marker: pid 4242 dead" in out["reaped"][0]
    assert not d.exists() and not m.exists()                    # dir quarantined, marker removed
    trash = list((tmp_path / "sd" / "janitor" / "trash" / "2026-09-27").iterdir())
    assert len(trash) == 1 and trash[0].name.startswith("agentflow-verify-k1lled-")
    line = next(l for l in log_lines(st) if l["kind"] == "verify_dirs")
    assert line["proof"] == "marker: pid 4242 dead" and line["dry_run"] is False


def test_a_marker_with_a_live_pid_is_never_touched(tmp_path):
    st = settings(tmp_path, LIVE)
    d = old(tmp_path / "temp" / "agentflow-verify-live", 100)   # very old, but alive
    marker(d, 777)
    out = janitor.janitor_pass(st, NOW,
                               seams=seams(tmp_path, pid_alive=lambda pid: pid == 777))
    assert out["reaped"] == [] and d.exists()


def test_a_markerless_dir_reaps_on_age_alone(tmp_path):
    st = settings(tmp_path, LIVE)
    d = old(tmp_path / "temp" / "agentflow-verify-before", 7)
    procs = [proc(9, 1, "svchost.exe", 0.1)]    # a readable table that names nobody
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path, procs=procs))
    assert len(out["reaped"]) == 1 and "no marker: age" in out["reaped"][0]
    assert not d.exists()


def test_a_markerless_young_dir_is_kept(tmp_path):
    st = settings(tmp_path, LIVE)
    d = old(tmp_path / "temp" / "agentflow-verify-young", 2)
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path))
    assert out["reaped"] == [] and d.exists()


def test_an_unparseable_marker_falls_back_to_the_age_rule(tmp_path):
    st = settings(tmp_path, LIVE)
    d = old(tmp_path / "temp" / "agentflow-verify-badmark", 9)
    marker(d, 0, text="not json")
    procs = [proc(9, 1, "svchost.exe", 0.1)]    # readable table, no claimant
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path, procs=procs))
    assert len(out["reaped"]) == 1 and "no marker: age" in out["reaped"][0]
    assert not d.exists()
    assert not (tmp_path / "temp" / "agentflow-verify-badmark.janitor.json").exists()


def test_the_marker_sibling_glob_never_matches_the_dir_glob(tmp_path):
    """The glob must not treat a stray *.janitor.json file as a reapable dir."""
    st = settings(tmp_path, LIVE)
    (tmp_path / "temp").mkdir()
    (tmp_path / "temp" / "agentflow-verify-x.janitor.json").write_text("{}", encoding="utf-8")
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path))
    assert out["reaped"] == []


def test_max_per_pass_bounds_one_pass(tmp_path):
    cfg = dict(LIVE, caps={"max_per_pass": 1})
    st = settings(tmp_path, cfg)
    for name in ("agentflow-verify-a", "agentflow-verify-b"):
        marker(old(tmp_path / "temp" / name, 10), 1)
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path))
    assert len(out["reaped"]) == 1
    assert any("max_per_pass" in s for s in out["skipped"])


def test_verify_dirs_also_sweeps_repo_sibling_roots(tmp_path):
    """verify.py and precheck_recheck now mkdtemp next to the repo under check
    (the basetemp/TMPDIR boundary rule), so a leaked agentflow-verify-* lands
    beside the checkout - the sweep must follow it into the workspace and the
    worktrees root, not only the temp root."""
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path)
    sm.worktrees_root = lambda: tmp_path / "wt"
    d1 = old(tmp_path / "ws" / "agentflow-verify-dead-ws", 10)   # beside a live checkout
    d2 = old(tmp_path / "wt" / "agentflow-verify-dead-wt", 10)   # beside a worktree
    marker(d1, 999)
    marker(d2, 999)
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert len(out["reaped"]) == 2
    assert not d1.exists() and not d2.exists()


# --- orphan_processes (detect + report only) -----------------------------------------


def proc(pid, ppid, name, age_h, cmdline=""):
    return {"pid": pid, "ppid": ppid, "name": name, "cmdline": cmdline,
            "created": (NOW - timedelta(hours=age_h)).timestamp()}


def test_an_orphan_test_process_is_reported_never_killed(tmp_path):
    st = settings(tmp_path, LIVE)
    procs = [proc(9, 5, "pytest.exe", 3),                       # ppid 5 is gone: orphan
             proc(8, 1, "svchost.exe", 30)]                     # not a test process
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path, procs=procs))
    assert out["reported"] == ["orphan_processes: pid 9 pytest.exe (ppid 5 gone, age 3.0h)"]
    assert out["reaped"] == []                                  # report-only: nothing moves
    line = next(l for l in log_lines(st) if l["kind"] == "orphan_processes")
    assert line["pid"] == 9 and line["reported"] is True


def test_a_test_process_with_a_live_parent_is_not_an_orphan(tmp_path):
    st = settings(tmp_path, LIVE)
    procs = [proc(9, 7, "pytest", 5),                           # parent 7 alive
             proc(7, 1, "python -m agentflow_loop.cli tick", 10)]
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path, procs=procs))
    assert out["reported"] == []                                # a live tick owns it


def test_a_young_orphan_is_not_reported(tmp_path):
    st = settings(tmp_path, LIVE)
    out = janitor.janitor_pass(st, NOW,
                               seams=seams(tmp_path, procs=[proc(9, 5, "vitest", 1)]))
    assert out["reported"] == []


def test_a_live_employee_process_is_enumerated_and_never_reported_as_orphan(tmp_path):
    from agentflow_loop import employees
    st = settings(tmp_path, LIVE)
    employees.write_record(
        st.state_dir, kind="devin", pid=9, console="new-console:pid:9",
        lanes=["queue"], model="m", proc_started=1.0, now=NOW)
    employees.write_record(
        st.state_dir, kind="claude", pid=10, console="stale",
        lanes=["queue"], model="m", proc_started=1.0,
        now=NOW - timedelta(seconds=employees.STALE_AFTER_S + 60))
    procs = [proc(9, 5, "pytest.exe", 3), proc(10, 5, "pytest.exe", 3)]
    out = janitor.janitor_pass(
        st, NOW, kinds={"orphan_processes"},
        seams=seams(tmp_path, procs=procs, pid_alive=lambda pid: pid in (9, 10)))
    assert out["reported"] == ["orphan_processes: pid 10 pytest.exe (ppid 5 gone, age 3.0h)"]


# --- session_worktrees ----------------------------------------------------------------


def wt_porcelain(repo_root: Path, entries) -> str:
    blocks = [f"worktree {repo_root}\nHEAD {'a' * 40}\nbranch refs/heads/main"]
    for path, head in entries:
        blocks.append(f"worktree {path}\nHEAD {head}\ndetached")
    return "\n\n".join(blocks) + "\n"


def session_git(repo_root, porcelain, *, merged=(), dirty=()):
    calls = []

    def git(repo, *args):
        calls.append((Path(repo), args))
        if args[:2] == ("worktree", "list"):
            return 0, porcelain
        if args[:2] == ("merge-base", "--is-ancestor"):
            return (0, "") if args[2] in merged else (1, "")
        if args[0] == "status":
            return (0, " M dirty\n" if str(repo) in dirty else "")
        return 0, ""
    git.calls = calls
    return git


def test_a_merged_clean_old_session_worktree_is_reaped_and_deregistered(tmp_path):
    repo_root = tmp_path / "ws" / "Repo"
    wt = old(tmp_path / "claude" / "sess-1" / "scratchpad" / "wt" / "w1", 30)
    head = "b" * 40
    git = session_git(repo_root, wt_porcelain(repo_root, [(wt, head)]), merged={head})
    st = settings(tmp_path, LIVE)
    out = janitor.janitor_pass(st, NOW,
                               seams=seams(tmp_path, git=git, repos=["Repo"]))
    assert len(out["reaped"]) == 1 and "merged+clean, age 30.0h" in out["reaped"][0]
    assert not wt.exists()                                      # quarantined
    repo_calls = [a for r, a in git.calls if r == repo_root]
    assert ("worktree", "remove", "--force", str(wt)) in repo_calls
    assert ("worktree", "prune") in repo_calls                  # registration dropped too


def test_session_dir_gone_is_a_proof_of_death(tmp_path):
    """A merged+clean scratchpad worktree whose owning session dir vanished is dead
    even when it is younger than 24h (proof checked directly: a worktree dir cannot
    outlive its own ancestor on disk, so the branch is exercised at the seam)."""
    repo = tmp_path / "ws" / "Repo"
    wt = tmp_path / "claude" / "sess-2" / "scratchpad" / "wt" / "w2"
    proof = janitor._session_proof(repo, str(wt), "b" * 40, tmp_path / "claude" / "sess-2",
                                   NOW, SimpleNamespace(git=lambda r, *a: (0, "")))
    assert proof == "merged+clean, session dir gone"


def test_unmerged_or_dirty_session_worktrees_are_kept(tmp_path):
    repo_root = tmp_path / "ws" / "Repo"
    base = tmp_path / "claude" / "sess" / "scratchpad" / "wt"
    unmerged, dirty = old(base / "u", 30), old(base / "d", 30)
    merged_head = "c" * 40
    git = session_git(repo_root,
                      wt_porcelain(repo_root, [(unmerged, "d" * 40), (dirty, merged_head)]),
                      merged={merged_head}, dirty={str(dirty)})
    st = settings(tmp_path, LIVE)
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path, git=git, repos=["Repo"]))
    assert out["reaped"] == [] and unmerged.exists() and dirty.exists()


def test_a_young_worktree_in_a_live_session_is_kept(tmp_path):
    repo_root = tmp_path / "ws" / "Repo"
    wt = old(tmp_path / "claude" / "sess-3" / "scratchpad" / "wt" / "w3", 2)
    head = "e" * 40
    git = session_git(repo_root, wt_porcelain(repo_root, [(wt, head)]), merged={head})
    st = settings(tmp_path, LIVE)
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path, git=git, repos=["Repo"]))
    assert out["reaped"] == [] and wt.exists()


def test_protected_repos_are_never_scanned(tmp_path):
    st = settings(tmp_path, LIVE, protected={"Repo"})
    git = session_git(tmp_path / "ws" / "Repo", "", merged=set())
    out = janitor.janitor_pass(st, NOW,
                               seams=seams(tmp_path, git=git, repos=["Repo"],
                                           protected={"Repo"}))
    assert git.calls == [] and out["reaped"] == []


def test_session_dir_of_names_the_owner_two_levels_up():
    p = "C:/Users/x/Temp/claude/sess-9/scratchpad/wt/name"
    assert janitor._session_dir_of(p) == Path("C:/Users/x/Temp/claude/sess-9")
    assert janitor._session_dir_of("C:/Github/.worktrees/AgentFlow--x") is None
    assert janitor._session_dir_of("wt") is None


# --- quarantine + trash purge ----------------------------------------------------------


def test_quarantine_moves_and_dry_run_only_reports(tmp_path):
    st = settings(tmp_path)
    d = old(tmp_path / "temp" / "agentflow-verify-q", 10)
    dest = janitor._quarantine(st, d, NOW, dry_run=True)
    assert d.exists() and not Path(dest).exists()               # dry run: untouched
    dest = janitor._quarantine(st, d, NOW, dry_run=False)
    assert not d.exists() and Path(dest).is_dir()
    assert f"{NOW:%Y-%m-%d}" in dest


def test_quarantine_never_raises_on_a_failed_move(tmp_path):
    dest = janitor._quarantine(settings(tmp_path), tmp_path / "missing", NOW, dry_run=False)
    assert "trash" in dest                                      # caller detects via path.exists()


def test_the_trash_purge_drops_day_dirs_older_than_seven(tmp_path):
    st = settings(tmp_path, LIVE)
    trash = tmp_path / "sd" / "janitor" / "trash"
    for name in ("2026-09-19", "2026-09-20", "2026-09-26", "notaday"):
        (trash / name / "x").mkdir(parents=True)
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path))
    assert not (trash / "2026-09-19").exists()                  # 8 days old: purged
    assert (trash / "2026-09-20").exists()                      # exactly 7: kept
    assert (trash / "2026-09-26").exists()
    assert (trash / "notaday").exists()                         # not a day dir: left alone
    assert out["purged"] == [str(trash / "2026-09-19")]


def test_the_purge_never_runs_on_a_dry_run(tmp_path):
    st = settings(tmp_path, LIVE)
    trash = tmp_path / "sd" / "janitor" / "trash" / "2026-09-01"
    (trash / "x").mkdir(parents=True)
    janitor.janitor_pass(st, NOW, dry_run=True, seams=seams(tmp_path))
    assert trash.exists()                                       # preview: nothing purged


# --- honest trash purge: removed flags, attempt cap, rename-aside --------------------


def _expired_trash_day(tmp_path, name="2026-09-19"):
    d = tmp_path / "sd" / "janitor" / "trash" / name
    (d / "x").mkdir(parents=True)
    return d


def _attempts_file(tmp_path):
    return tmp_path / "sd" / "janitor" / "purge_attempts.json"


def test_a_successful_purge_logs_removed_true_and_leaves_no_aside(tmp_path):
    st = settings(tmp_path, LIVE)
    trash = tmp_path / "sd" / "janitor" / "trash"
    day = _expired_trash_day(tmp_path)
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path))
    assert out["purged"] == [str(day)] and not day.exists()
    assert not list(trash.glob("*.deleting-*"))                 # rename-aside cleaned up
    line = next(l for l in log_lines(st) if l["kind"] == "trash_purge")
    assert line["removed"] is True and line["errors"] == 0
    assert line["renamed_aside"] is True


def test_a_failing_rmtree_is_removed_false_and_never_counted_purged(tmp_path, monkeypatch):
    """The 2026-11-11 defect: rmtree that leaves residue must not log success."""
    st = settings(tmp_path, LIVE)
    _expired_trash_day(tmp_path)
    monkeypatch.setattr(janitor_trash.shutil, "rmtree", lambda *a, **k: None)
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path))
    assert out["purged"] == []
    leftover = list((tmp_path / "sd" / "janitor" / "trash").glob("*.deleting-*"))
    assert len(leftover) == 1 and leftover[0].is_dir()          # residue, honestly kept
    line = next(l for l in log_lines(st) if l["kind"] == "trash_purge")
    assert line["removed"] is False and line["attempts"] == 1
    assert line["renamed_aside"] is True
    att = json.loads(_attempts_file(tmp_path).read_text(encoding="utf-8"))
    assert att["2026-09-19"]["attempts"] == 1                   # keyed by day, not dir name


def test_a_deleting_aside_residue_is_retried_on_the_next_pass(tmp_path):
    """A <day>.deleting-<ts> leftover from a failed purge is itself a purge
    candidate - the counter survives the rename because it is keyed by day."""
    st = settings(tmp_path, LIVE)
    aside = tmp_path / "sd" / "janitor" / "trash" / "2026-09-19.deleting-20260920T000000"
    (aside / "x").mkdir(parents=True)
    _attempts_file(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    _attempts_file(tmp_path).write_text(
        json.dumps({"2026-09-19": {"attempts": 1, "last_error": "locked"}}),
        encoding="utf-8")
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path))
    assert out["purged"] == [str(aside)] and not aside.exists()
    att = json.loads(_attempts_file(tmp_path).read_text(encoding="utf-8"))
    assert att == {}                                            # success clears the counter


def test_a_locked_rename_counts_a_failed_attempt_and_never_deletes(tmp_path, monkeypatch):
    """os.rename failure = the tree is locked: cheap fail, counted, retried
    later - never a multi-minute rmtree grind into silent residue."""
    st = settings(tmp_path, LIVE)
    day = _expired_trash_day(tmp_path)
    real_rename = os.rename

    def fake_rename(src, dst):
        if "trash" in str(src):
            raise OSError("locked by another process")
        return real_rename(src, dst)

    monkeypatch.setattr(os, "rename", fake_rename)
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path))
    assert out["purged"] == [] and day.exists()                 # untouched, original name
    line = next(l for l in log_lines(st) if l["kind"] == "trash_purge")
    assert line["removed"] is False and line["stage"] == "rename-aside"
    assert line["attempts"] == 1
    att = json.loads(_attempts_file(tmp_path).read_text(encoding="utf-8"))
    assert att["2026-09-19"]["attempts"] == 1


def test_the_attempt_cap_stops_retrying_and_surfaces_attention(tmp_path, monkeypatch):
    """After TRASH_PURGE_MAX_ATTEMPTS failed purges the day is left alone and
    named in reported - no rmtree, no rename, every pass."""
    st = settings(tmp_path, LIVE)
    day = _expired_trash_day(tmp_path)
    _attempts_file(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    _attempts_file(tmp_path).write_text(
        json.dumps({"2026-09-19": {"attempts": janitor.TRASH_PURGE_MAX_ATTEMPTS,
                                   "last_error": "locked"}}),
        encoding="utf-8")
    calls = []
    monkeypatch.setattr(janitor_trash.shutil, "rmtree",
                        lambda *a, **k: calls.append(a))
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path))
    assert calls == []                                          # never retried
    assert day.exists()                                         # original name kept
    assert any("needs attention" in r and "2026-09-19" in r
               for r in out["reported"])
    line = next(l for l in log_lines(st) if l["kind"] == "trash_purge")
    assert line["removed"] is False and line["stuck"] is True


def test_the_third_failed_rmtree_attempt_surfaces_attention_same_pass(tmp_path, monkeypatch):
    """Counter at 2 + one more residue- leaving rmtree = give-up this pass."""
    st = settings(tmp_path, LIVE)
    _expired_trash_day(tmp_path)
    _attempts_file(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    _attempts_file(tmp_path).write_text(
        json.dumps({"2026-09-19": {"attempts": 2, "last_error": "locked"}}),
        encoding="utf-8")
    monkeypatch.setattr(janitor_trash.shutil, "rmtree", lambda *a, **k: None)
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path))
    assert out["purged"] == []
    assert any("needs attention" in r for r in out["reported"])
    att = json.loads(_attempts_file(tmp_path).read_text(encoding="utf-8"))
    assert att["2026-09-19"]["attempts"] == janitor.TRASH_PURGE_MAX_ATTEMPTS


def test_a_real_rmtree_deletes_siblings_and_counts_the_one_failing_file(
        tmp_path, monkeypatch):
    """The failure tests above stub shutil.rmtree outright; this one runs the
    REAL rmtree through _rmtree_collect against a real tree with one file
    whose unlink is refused - the siblings must actually be deleted, the
    failure honestly counted (the onexc chmod+retry runs and fails too), and
    one failed file must not declare the day stuck."""
    st = settings(tmp_path, LIVE)
    day = _expired_trash_day(tmp_path)
    keep = day / "keep-me.txt"
    keep.write_text("x", encoding="utf-8")
    stubborn = day / "stubborn.txt"
    stubborn.write_text("x", encoding="utf-8")
    real_unlink = os.unlink

    def refuse_one(p, *a, **k):
        if Path(p).name == stubborn.name:
            raise PermissionError("denied by test")
        return real_unlink(p, *a, **k)

    monkeypatch.setattr(os, "unlink", refuse_one)
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path))
    assert out["purged"] == []
    leftover = list((tmp_path / "sd" / "janitor" / "trash").glob("*.deleting-*"))
    assert len(leftover) == 1                               # aside residue kept
    assert not (leftover[0] / keep.name).exists()           # real rmtree ran:
    assert not (leftover[0] / "x").exists()                 # siblings really deleted
    assert (leftover[0] / stubborn.name).exists()           # only the refused file
    line = next(row for row in log_lines(st) if row["kind"] == "trash_purge")
    assert line["removed"] is False and line["attempts"] == 1
    # exactly two failures counted: the refused unlink, and the day dir's own
    # rmdir which then fails non-empty - the removed siblings cost nothing.
    assert line["errors"] == 2
    assert not line.get("stuck")                            # retryable: not stuck
    assert not any("needs attention" in r for r in out["reported"])


def test_a_read_only_file_is_cleared_by_the_onexc_chmod_retry(tmp_path):
    """Windows read-only attribute (real .git pack files, copies out of a
    read-only dir) makes DeleteFile raise PermissionError every pass - the
    onexc handler adds the owner write bit and retries the remove once, so
    the day purges clean instead of earning a bogus attempt. On POSIX a
    read-only file unlinks anyway (the parent dir owns the permission), so
    the same assertions hold there without the retry ever firing."""
    st = settings(tmp_path, LIVE)
    day = _expired_trash_day(tmp_path)
    ro = day / "readonly-pack.pack"
    ro.write_text("x", encoding="utf-8")
    ro.chmod(0o444)                                         # Windows: read-only attr
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path))
    assert out["purged"] == [str(day)] and not day.exists()
    line = next(row for row in log_lines(st) if row["kind"] == "trash_purge")
    assert line["removed"] is True and line["errors"] == 0  # retry is not an error
    att = json.loads(_attempts_file(tmp_path).read_text(encoding="utf-8"))
    assert att == {}                                        # no bogus failed attempt


def test_a_stuck_day_is_logged_once_not_every_tick(tmp_path):
    """A day at the attempt cap announces itself on the first pass that sees
    it - row plus attention line - then later ticks skip it quietly: the row
    already in janitor.jsonl is what --report names, re-logging only adds
    noise (and out["reported"] noise) every 30 minutes forever."""
    st = settings(tmp_path, LIVE)
    day = _expired_trash_day(tmp_path)
    _attempts_file(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    _attempts_file(tmp_path).write_text(
        json.dumps({"2026-09-19": {"attempts": janitor.TRASH_PURGE_MAX_ATTEMPTS,
                                   "last_error": "locked"}}),
        encoding="utf-8")
    first = janitor.janitor_pass(st, NOW, seams=seams(tmp_path))
    assert any("needs attention" in r for r in first["reported"])
    second = janitor.janitor_pass(st, NOW + timedelta(minutes=30),
                                  seams=seams(tmp_path))
    assert day.exists()                                     # still left for a human
    assert not any("2026-09-19" in r for r in second["reported"])
    rows = [row for row in log_lines(st)
            if row["kind"] == "trash_purge" and "2026-09-19" in row["path"]]
    assert len(rows) == 1 and rows[0]["stuck"] is True      # logged once


# --- junction safety: rmtree/move must never walk a link into a live repo -------------


def make_junction(link: Path, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                   capture_output=True, text=True, check=True)


@pytest.mark.windows_only(reason="junctions are a Windows concept")
def test_purge_trash_never_follows_a_junction_into_a_live_repo(tmp_path):
    """A trash dir inheriting a killed verify's node_modules junction: purge must
    delete the junction, not recurse through it and wipe the real shared folder."""
    live_target = tmp_path / "live_node_modules"
    sentinel = live_target / "sentinel.txt"
    sentinel.parent.mkdir(parents=True)
    sentinel.write_text("still here", encoding="utf-8")

    st = settings(tmp_path, LIVE)
    trash_day = Path(st.state_dir) / "janitor" / "trash" / "2026-09-19"   # >7 days old
    doomed = trash_day / "agentflow-verify-killed-abc123"
    doomed.mkdir(parents=True)
    make_junction(doomed / "node_modules", live_target)

    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path))

    assert not trash_day.exists()                          # the whole day dir purged
    assert live_target.is_dir() and sentinel.is_file()      # target and sentinel survive
    assert sentinel.read_text(encoding="utf-8") == "still here"


@pytest.mark.windows_only(reason="junctions are a Windows concept")
def test_quarantine_never_follows_a_junction_in_the_verify_dir(tmp_path):
    """A verify dir killed mid-run, still holding a node_modules junction, gets
    quarantined without the move recursing through the junction."""
    live_target = tmp_path / "live_venv"
    sentinel = live_target / "sentinel.txt"
    sentinel.parent.mkdir(parents=True)
    sentinel.write_text("still here", encoding="utf-8")

    st = settings(tmp_path, LIVE)
    d = old(tmp_path / "temp" / "agentflow-verify-midkill", 7)   # markerless, old: reaps
    make_junction(d / ".venv", live_target)
    t = (NOW - timedelta(hours=7)).timestamp()      # mklink refreshed d's mtime: re-age it
    os.utime(d, (t, t))
    procs = [proc(9, 1, "svchost.exe", 0.1)]        # readable table, no claimant

    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path, procs=procs))

    assert len(out["reaped"]) == 1 and not d.exists()
    assert live_target.is_dir() and sentinel.is_file()
    assert sentinel.read_text(encoding="utf-8") == "still here"


@pytest.mark.windows_only(reason="junctions are a Windows concept")
def test_unlink_links_removes_the_junction_and_keeps_the_target(tmp_path):
    target = tmp_path / "target"
    sentinel = target / "sentinel.txt"
    sentinel.parent.mkdir(parents=True)
    sentinel.write_text("x", encoding="utf-8")
    doomed = tmp_path / "doomed"
    doomed.mkdir()
    make_junction(doomed / "link", target)

    count = janitor._unlink_links(doomed)

    assert count == 1
    assert not (doomed / "link").exists()      # link gone
    assert target.is_dir() and sentinel.is_file()   # target untouched


@pytest.mark.windows_only(reason="junctions are a Windows concept")
def test_unlink_links_never_descends_into_a_junction_it_cannot_remove(tmp_path, monkeypatch):
    """A junction that refuses both rmdir and unlink must be pruned from the walk, not
    descended into - descending would unlink real links inside the LIVE target (the
    send-back on the old keep.append branch). The caller's junction-aware rmtree/move
    stays the fallback for the locked link itself."""
    inner_target = tmp_path / "inner_target"
    inner_target.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    make_junction(target / "inner", inner_target)   # a real link inside the live dir
    doomed = tmp_path / "doomed"
    doomed.mkdir()
    locked = doomed / "link"
    make_junction(locked, target)

    real_rmdir, real_unlink = os.rmdir, os.unlink

    def refuse_locked(fn):
        def wrapped(p, *a, **k):
            if Path(p) == locked:
                raise OSError("locked")             # the outer link only, held open
            return fn(p, *a, **k)
        return wrapped

    monkeypatch.setattr(os, "rmdir", refuse_locked(real_rmdir))
    monkeypatch.setattr(os, "unlink", refuse_locked(real_unlink))

    count = janitor._unlink_links(doomed)

    assert count == 0                               # the locked link could not be removed
    assert os.path.isjunction(locked)               # ...but stays for rmtree/move to retry
    assert os.path.isjunction(target / "inner")     # never descended: the live target's
                                                  # own junction was not unlinked


# --- lost-marker liveness: age alone does not prove a markerless dir dead --------------


def test_a_markerless_dir_with_a_live_process_naming_it_is_kept(tmp_path):
    st = settings(tmp_path, LIVE)
    d = old(tmp_path / "temp" / "agentflow-verify-inuse", 7)   # old enough to reap...
    procs = [proc(123, 1, "uv.exe", 0.1, cmdline=f'uv run pytest {d}\\some\\test.py')]
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path, procs=procs))
    assert out["reaped"] == [] and d.exists()                   # ...but a live proc owns it
    assert any("in use" in s for s in out["skipped"])


def test_a_markerless_dir_with_no_matching_process_still_reaps_on_age(tmp_path):
    st = settings(tmp_path, LIVE)
    d = old(tmp_path / "temp" / "agentflow-verify-free", 7)
    procs = [proc(9, 1, "svchost.exe", 0.1, cmdline="C:\\Windows\\System32\\svchost.exe")]
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path, procs=procs))
    assert len(out["reaped"]) == 1 and not d.exists()            # unrelated process: reaps


def test_an_unreadable_process_table_keeps_the_markerless_dir(tmp_path):
    """list_processes() returning [] (PowerShell unreadable) fails CLOSED: on Windows a
    readable table is never empty, so an empty one means the read failed, and a
    markerless dir is kept with an audible skip - age alone is never proof of death."""
    st = settings(tmp_path, LIVE)
    d = old(tmp_path / "temp" / "agentflow-verify-noproc", 7)
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path, procs=[]))
    assert out["reaped"] == [] and d.exists()
    assert any("process list unavailable" in s for s in out["skipped"])


def test_a_process_table_that_raises_keeps_the_markerless_dir(tmp_path):
    """The 'errors' half of the fail-closed rule: a list_processes seam that raises is
    the same unreadable table, not an exception up through the proof."""
    st = settings(tmp_path, LIVE)
    d = old(tmp_path / "temp" / "agentflow-verify-badproc", 7)

    def boom():
        raise OSError("process table denied")

    s = seams(tmp_path)
    s.list_processes = boom
    out = janitor.janitor_pass(st, NOW, seams=s)
    assert out["reaped"] == [] and d.exists()
    assert any("process list unavailable" in s for s in out["skipped"])


def test_list_processes_survives_a_raw_control_char_in_a_command_line(monkeypatch):
    """PowerShell 5.1's ConvertTo-Json can emit a raw tab/newline inside a CommandLine
    string. A strict json.loads then threw, the table read as empty, and every
    process-dependent janitor kind skipped as 'process list unavailable'
    (2026-10-08: no pass reaped for 45h)."""
    import json as _json
    import subprocess as _sp
    from types import SimpleNamespace as _NS

    raw = ('[{"ProcessId":4,"ParentProcessId":0,"Name":"a","CommandLine":"x\ty","Created":5},'
           '{"ProcessId":9,"ParentProcessId":4,"Name":"b","CommandLine":null,"Created":6}]')
    assert _json.loads(raw, strict=False)                    # the fixture really is non-strict
    monkeypatch.setattr(janitor.os, "name", "nt")
    monkeypatch.setattr(_sp, "run", lambda *a, **k: _NS(returncode=0, stdout=raw, stderr=""))
    rows = janitor._list_processes()
    assert [r["pid"] for r in rows] == [4, 9]
    assert rows[0]["cmdline"] == "x\ty"


# --- ledgers --------------------------------------------------------------------
#
# NOW is 2026-09-27; machine-samples carries a 7-day retention and beat-ledger 30,
# so a ts older than 2026-09-20 makes machine-samples overdue. Every other
# registered ledger has retention_days=None.


def write_ledger(state_dir: Path, relpath: str, stamps) -> Path:
    p = Path(state_dir) / relpath
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps({"v": 1, "ts": ts, "n": i}) + "\n"
                         for i, ts in enumerate(stamps)), encoding="utf-8")
    return p


def ledgers_cfg():
    return {"enabled": True, "dry_run": False, "kinds": {"ledgers": True}}


def test_the_ledgers_kind_is_registered(tmp_path):
    assert "ledgers" in janitor.KINDS
    assert "ledgers" not in janitor.NOT_YET_BUILT


def test_an_overdue_registered_ledger_is_quarantined(tmp_path):
    st = settings(tmp_path, ledgers_cfg())
    p = write_ledger(st.state_dir, "machine-samples.jsonl",
                     ["2026-09-01T00:00:00+00:00", NOW.isoformat()])
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path))
    assert not p.exists()                                    # the whole file moved
    assert len(out["reaped"]) == 1 and "ledgers:" in out["reaped"][0]
    assert "machine-samples.jsonl" in out["reaped"][0]
    assert "past 7d retention" in out["reaped"][0]
    trash = list((tmp_path / "sd" / "janitor" / "trash" / "2026-09-27").iterdir())
    assert len(trash) == 1 and trash[0].name.startswith("machine-samples.jsonl-")
    assert len(trash[0].read_text(encoding="utf-8").splitlines()) == 2   # line-preserving
    line = next(l for l in log_lines(st)
                if l["kind"] == "ledgers" and "name" in l)
    assert line["name"] == "machine-samples" and line["lines"] == 2
    assert line["oldest_ts"].startswith("2026-09-01") and line["bytes"] > 0
    assert line["quarantined_to"] == str(trash[0]) and line["dry_run"] is False


def test_a_retention_none_ledger_is_never_touched(tmp_path):
    st = settings(tmp_path, ledgers_cfg())
    p = write_ledger(st.state_dir, "ledger.jsonl", ["2020-01-01T00:00:00+00:00"])
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path))
    assert p.exists() and out["reaped"] == []                # ancient, but no retention


def test_an_unregistered_jsonl_is_never_touched(tmp_path):
    st = settings(tmp_path, ledgers_cfg())
    p = write_ledger(st.state_dir, "random.jsonl", ["2020-01-01T00:00:00+00:00"])
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path))
    assert p.exists() and out["reaped"] == []                # not in LEDGERS


def test_a_fresh_ledger_within_its_retention_is_kept(tmp_path):
    st = settings(tmp_path, ledgers_cfg())
    p = write_ledger(st.state_dir, "machine-samples.jsonl",
                     [(NOW - timedelta(days=2)).isoformat()])
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path))
    assert p.exists() and out["reaped"] == []                # 2d < 7d retention


def test_dry_run_reports_the_rotation_without_moving(tmp_path):
    st = settings(tmp_path)                                  # unconfigured: preview all
    p = write_ledger(st.state_dir, "machine-samples.jsonl",
                     ["2020-01-01T00:00:00+00:00"])
    out = janitor.janitor_pass(st, NOW, dry_run=True, seams=seams(tmp_path))
    assert p.exists()                                        # simulated: nothing moved
    assert len(out["reaped"]) == 1 and "ledgers:" in out["reaped"][0]
    assert not (tmp_path / "sd" / "janitor" / "trash").exists()
    assert log_lines(st) == []                               # a preview never logs


def test_a_disabled_ledgers_kind_reports_skipped(tmp_path):
    st = settings(tmp_path, {"enabled": True, "dry_run": False,
                             "kinds": {"ledgers": False}})
    p = write_ledger(st.state_dir, "machine-samples.jsonl",
                     ["2020-01-01T00:00:00+00:00"])
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path))
    assert p.exists()
    assert "ledgers: disabled ([janitor.kinds] ledgers = false)" in out["skipped"]


def test_a_nested_registered_ledger_moves_just_the_file(tmp_path):
    """A relpath with a directory part (dispatch_logs/*) quarantines the file and
    leaves its parent dir in place for the next writer."""
    st = settings(tmp_path, ledgers_cfg())
    overdue = write_ledger(st.state_dir, "machine-samples.jsonl",
                           ["2020-01-01T00:00:00+00:00"])
    sibling = write_ledger(st.state_dir, "dispatch_logs/runs.jsonl",
                           ["2020-01-01T00:00:00+00:00"])    # retention None: untouched
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path))
    assert not overdue.exists() and sibling.exists()
    assert (tmp_path / "sd" / "dispatch_logs").is_dir()


def test_the_ledgers_kind_runs_before_the_dir_kinds():
    """The per-pass caps are shared across kinds: ledgers first means a deep
    dir backlog reaping max_per_pass items a pass can never starve the cheap
    rotation out of a turn (WP5 - the caps-exhaustion cause)."""
    assert janitor.KINDS[0] == "ledgers"


def test_an_over_cap_ledger_is_quarantined_naming_the_cap(tmp_path, monkeypatch):
    """max_bytes enforcement rides the same `overdue` flag: a fresh file over
    its cap rotates with the cap named as the cause, not a 'retention' lie -
    and the kind's status read is tail-bounded, so a giant file is sampled,
    never scanned whole inside the tick."""
    import dataclasses as _dc
    from agentflow_loop import ledgers as _ledgers
    monkeypatch.setattr(_ledgers, "LEDGERS", tuple(
        _dc.replace(e, max_bytes=1024 * 1024)
        if e.name == "overseer_events" else e
        for e in _ledgers.LEDGERS))
    st = settings(tmp_path, ledgers_cfg())
    p = write_ledger(st.state_dir, "overseer_events.jsonl", [NOW.isoformat()])
    with p.open("a", encoding="utf-8") as fh:
        fh.write("x" * (1024 * 1024 + 1))
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path))
    assert not p.exists()                                    # the whole file moved
    line = next(r for r in out["reaped"] if "overseer_events.jsonl" in r)
    assert "over the 1 MB cap" in line and "retention" not in line
    row = next(r for r in log_lines(st)
               if r["kind"] == "ledgers" and "name" in r)
    assert row["name"] == "overseer_events" and row["bytes"] > 1024 * 1024


# --- WP2: the trash purge is budgeted and resumable ------------------------------


def test_the_purge_stops_at_max_folders_and_resumes_next_pass(tmp_path):
    """purge_max_folders folders per pass, oldest first; the rest defer to the
    next pass with a trash_purge_deferred line naming what is left."""
    st = settings(tmp_path)
    trash = tmp_path / "sd" / "janitor" / "trash"
    for name in ("2026-09-15", "2026-09-16", "2026-09-17"):
        (trash / name / "x").mkdir(parents=True)
    cfg = {"purge_budget_s": 30, "purge_max_folders": 1}
    assert janitor._purge_trash(st, NOW, cfg=cfg) == [str(trash / "2026-09-15")]
    assert not (trash / "2026-09-15").exists()
    assert (trash / "2026-09-16").exists() and (trash / "2026-09-17").exists()
    log = (tmp_path / "sd" / "janitor.jsonl").read_text()
    assert "trash_purge_deferred" in log and '"remaining": 2' in log
    # next pass picks up where the budget stopped, oldest first
    assert janitor._purge_trash(st, NOW, cfg=cfg) == [str(trash / "2026-09-16")]


def test_the_purge_stops_mid_folder_when_the_clock_runs_out(tmp_path):
    """A folder that takes minutes to delete cannot hold the pass: the clock is
    re-checked between files and a half-removed folder resumes next pass."""
    st = settings(tmp_path)
    trash = tmp_path / "sd" / "janitor" / "trash" / "2026-09-15"
    trash.mkdir(parents=True)
    for i in range(6):
        (trash / f"f{i}.txt").write_text("x" * 100, encoding="utf-8")
    ticks = iter([0.0, 0.0] + [40.0] * 60)          # clock jumps past the budget
    out = janitor._purge_trash(
        st, NOW, cfg={"purge_budget_s": 30, "purge_max_folders": 5},
        clock=lambda: next(ticks, 999.0))
    assert out == []                                # the folder half-deleted stays
    log = (tmp_path / "sd" / "janitor.jsonl").read_text()
    assert "trash_purge_deferred" in log and "partial" in log
    aside, = trash.parent.glob("2026-09-15.deleting-*")   # renamed aside, resumed
    assert janitor._purge_trash(st, NOW, cfg={"purge_budget_s": 30,
                                              "purge_max_folders": 5}) \
        == [str(aside)]                             # next pass finishes it


def _dir_link(target: Path, link: Path, *, junction=False) -> None:
    """A directory link for the never-follow tests. junction=True forces an NTFS
    junction on Windows (`DirEntry.is_symlink()` is False for those - the case a
    plain symlink never exercises); otherwise a symlink, falling back to a
    junction where symlinks need a privilege. A host that can make neither is
    a failure, not a skip: the merge floor is 0 skipped."""
    if not (junction and os.name == "nt"):
        try:
            os.symlink(target, link, target_is_directory=True)
            return
        except (OSError, NotImplementedError):
            if os.name != "nt":
                raise
    r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                       capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        pytest.fail(f"cannot create a directory link: {r.stdout}{r.stderr}")


def _trash_day_with_link(tmp_path, junction):
    """An expired trash day holding a link to a sibling LIVE dir (outside trash)."""
    day = tmp_path / "sd" / "janitor" / "trash" / "2026-09-15"
    day.mkdir(parents=True)
    (day / "junk.txt").write_text("x", encoding="utf-8")
    live = tmp_path / "live"
    (live / "sub").mkdir(parents=True)
    keep = [live / "a.txt", live / "sub" / "b.txt"]
    for f in keep:
        f.write_text("precious", encoding="utf-8")
    link = day / "node_modules"
    _dir_link(live, link, junction=junction)
    return day, link, keep


@pytest.mark.parametrize("junction", [False, True], ids=["auto-link", "junction"])
def test_the_budgeted_purge_never_walks_into_a_link(tmp_path, monkeypatch, junction):
    """A link that survives the _unlink_links pre-pass must not be followed:
    os.walk(topdown=False) descends into an NTFS junction (is_symlink() is
    False) and used to delete the files in its LIVE target. The link is a leaf:
    removed itself, never walked."""
    st = settings(tmp_path)
    day, link, keep = _trash_day_with_link(tmp_path, junction)
    monkeypatch.setattr(janitor, "_unlink_links", lambda root: 0)   # the link survives
    cfg = {"purge_budget_s": 30, "purge_max_folders": 5}
    assert janitor._purge_trash(st, NOW, cfg=cfg) == [str(day)]
    assert all(f.read_text(encoding="utf-8") == "precious" for f in keep)
    assert not day.exists()


@pytest.mark.parametrize("junction", [False, True], ids=["auto-link", "junction"])
def test_a_link_that_cannot_be_removed_is_residue_not_purged(tmp_path, monkeypatch,
                                                              junction):
    """Both rmdir and unlink refusing the link (locked): nothing beneath it is
    deleted, the folder is NOT reported purged, and the failed attempt counts."""
    st = settings(tmp_path)
    day, link, keep = _trash_day_with_link(tmp_path, junction)
    monkeypatch.setattr(janitor, "_unlink_links", lambda root: 0)
    real_rmdir, real_unlink = os.rmdir, os.unlink

    def locked(real):
        def fn(path, *a, **k):
            if Path(os.fsdecode(path)).name == "node_modules":
                raise PermissionError("locked")
            return real(path, *a, **k)
        return fn
    with monkeypatch.context() as m:
        m.setattr(os, "rmdir", locked(real_rmdir))
        m.setattr(os, "unlink", locked(real_unlink))
        out = janitor._purge_trash(st, NOW, cfg={"purge_budget_s": 30,
                                                 "purge_max_folders": 5})
    try:
        assert out == []
        assert all(f.read_text(encoding="utf-8") == "precious" for f in keep)
        aside, = day.parent.glob("2026-09-15.deleting-*")
        assert os.path.lexists(aside / "node_modules")        # the link is the residue
        attempts = json.loads(_attempts_file(tmp_path).read_text(encoding="utf-8"))
        assert attempts["2026-09-15"]["attempts"] == 1
    finally:
        for p in day.parent.glob("2026-09-15.deleting-*"):
            for fn in (os.rmdir, os.unlink):
                try:
                    fn(p / "node_modules")
                    break
                except OSError:
                    pass


def test_janitor_log_writes_through_the_registry(tmp_path):
    """janitor.jsonl is a registered ledger now: _log stamps v + ts so the
    file self-rotates at its retention/cap instead of growing forever."""
    st = settings(tmp_path)
    janitor._log(st, {"kind": "test", "path": "x"})
    rec, = (tmp_path / "sd" / "janitor.jsonl").read_text().splitlines()
    row = json.loads(rec)
    assert row["v"] == 1 and row["kind"] == "test" and "ts" in row
