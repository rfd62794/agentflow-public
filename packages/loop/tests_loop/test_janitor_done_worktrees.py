"""done_worktrees: reap of `<repo>--<slug>` dispatch worktrees whose queue row
is Done or Superseded - the 2026-10-10 disk-fill kind. Hermetic throughout: a
real `git init` repo for shape only, a hand-fabricated `.git` file + admin dir
per worktree, a fake git seam recording argv - never a real `git worktree`
command, process or live config."""

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import janitor, janitor_done_worktrees as jdw

NOW = datetime(2026, 10, 10, 15, 0, 0, tzinfo=timezone.utc)
LIVE = {"enabled": True, "dry_run": False, "kinds": {"done_worktrees": True}}


def settings(tmp_path, janitor_cfg=None, protected=frozenset()):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return SimpleNamespace(state_dir=tmp_path / "sd", workspace=ws,
                           protected=protected, janitor=janitor_cfg or {})


class FakeGit:
    """Answerable git: `status` and `merge-base` come from the constructor;
    every argv is recorded - `worktree remove`/`prune` never execute."""

    def __init__(self, status=(0, ""), pushed=True):
        self.calls = []
        self.status = status
        self.pushed = pushed

    def __call__(self, repo, *args):
        self.calls.append((str(repo),) + tuple(args))
        if args[0] == "status":
            return self.status
        if args[:2] == ("merge-base", "--is-ancestor"):
            return (0, "") if self.pushed else (1, "")
        return (0, "")

    def worktree_calls(self, *verbs):
        return [c for c in self.calls if c[1:2] == ("worktree",)
                and (not verbs or c[2:3] and c[2] in verbs)]


def proc(pid, name, cmdline="", created=None):
    return {"pid": pid, "ppid": 1, "name": name,
            "created": (NOW - timedelta(hours=3)).timestamp() if created is None
            else created, "cmdline": cmdline}


def seams(tmp_path, *, git=None, procs=None, protected=()):
    root = tmp_path / "wt"
    root.mkdir(exist_ok=True)
    if procs is None:                                     # a readable, benign table
        procs = [proc(1, "System", "system idle")]
    return SimpleNamespace(
        worktrees_root=lambda: root, git=git or FakeGit(),
        pid_alive=lambda pid: False,
        list_processes=lambda: list(procs),
        is_protected=lambda r: r in protected,
        repos=lambda: [], temp_root=lambda: tmp_path / "temp")


def git(repo: Path, *args) -> None:
    subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                   text=True, check=True)


def directive_text(status, branch="directive/repo-thing-directive"):
    return ("# Thing Directive\n\n"
            "<!-- queue:start -->\n"
            "## Queue\n\n"
            "| Field | Value |\n|---|---|\n"
            f"| Status | {status} |\n"
            f"| Branch | {branch} |\n\n"
            "**Status log**\n- created\n"
            "<!-- queue:end -->\n")


def repo(tmp_path, name="Repo", status="Done", filename="Thing_Directive.md"):
    """A real git repo (init + one commit) carrying one directive file whose
    queue block says `status`. Returns the repo root."""
    r = tmp_path / "ws" / name
    directives = r / "docs" / "directives"
    directives.mkdir(parents=True, exist_ok=True)
    (directives / filename).write_text(directive_text(status), encoding="utf-8")
    git(r, "init")
    git(r, "add", "-A")
    git(r, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", "init")
    return r


def worktree(root: Path, repo_dir: Path, name: str, *, admin=True, hours_old=3,
             owned=True) -> Path:
    """A fake linked worktree: `<root>/<name>` holding a `.git` FILE pointing at
    `<repo>/.git/worktrees/<name>`; the admin dir is fabricated only when
    `admin` (admin=False makes it an orphan folder). `owned` writes the queue's
    owner marker into the admin dir, as create_worktree does. Never
    `git worktree add`."""
    d = root / name
    d.mkdir(parents=True)
    admin_dir = repo_dir / ".git" / "worktrees" / name
    if admin:
        admin_dir.mkdir(parents=True)
        (admin_dir / "HEAD").write_text("ref: refs/heads/x\n", encoding="utf-8")
        (admin_dir / "commondir").write_text("../..", encoding="utf-8")
        (admin_dir / "gitdir").write_text(str(d / ".git"), encoding="utf-8")
    (d / ".git").write_text(f"gitdir: {admin_dir}\n", encoding="utf-8")
    if admin and owned:
        from directive_queue_mcp.worktree_owner import mark_owned
        assert mark_owned(d, "directive/repo-thing-directive")
    (d / "work.txt").write_text("the bulk", encoding="utf-8")
    t = (NOW - timedelta(hours=hours_old)).timestamp()
    os.utime(d, (t, t))
    return d


def remote_ref(repo_dir: Path, branch="directive/repo-thing-directive", sha="a" * 40) -> None:
    ref = repo_dir / ".git" / "refs" / "remotes" / "origin" / branch
    ref.parent.mkdir(parents=True, exist_ok=True)
    ref.write_text(sha + "\n", encoding="utf-8")


def run(st, sm, now=NOW, kinds=frozenset({"done_worktrees"}), **kw):
    return janitor.janitor_pass(st, now, kinds=kinds, seams=sm, **kw)


def made(tmp_path, name="Repo--repo-thing-directive", status="Done", *,
         admin=True, hours_old=3, filename="Thing_Directive.md", repo_name="Repo",
         owned=True):
    """settings + seams + one fabricated worktree of `repo_name` at `status`."""
    repo_dir = repo(tmp_path, name=repo_name, status=status, filename=filename)
    remote_ref(repo_dir)
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path)
    d = worktree(sm.worktrees_root(), repo_dir, name, admin=admin, hours_old=hours_old,
                 owned=owned)
    return st, sm, d, repo_dir


# --- the reapable class ---------------------------------------------------------


def test_a_done_clean_pushed_worktree_is_reaped(tmp_path):
    st, sm, d, repo_dir = made(tmp_path)
    sm.git = FakeGit(status=(0, "## x...origin/x\n"))
    out = run(st, sm)
    assert not d.exists()
    assert any("done_worktrees" in r and "deleted" in r for r in out["reaped"])
    calls = sm.git.worktree_calls("remove", "prune")
    assert any(c[1:3] == ("worktree", "remove") and str(d) in c[-1] for c in calls)
    assert any(c[1:3] == ("worktree", "prune") and c[0] == str(repo_dir) for c in calls)
    cand = out["candidates"][0]
    assert cand["class"] == "reapable" and cand["row"] == "Done" and cand["bytes"] > 0
    lines = [json.loads(l) for l in
             (tmp_path / "sd" / "janitor.jsonl").read_text().splitlines()]
    assert any(l.get("kind") == "done_worktrees" and l.get("row") == "Done"
               and l.get("bytes") for l in lines)


def test_a_superseded_row_reaps_too(tmp_path):
    st, sm, d, _ = made(tmp_path, status="Superseded")
    out = run(st, sm)
    assert not d.exists() and len(out["reaped"]) == 1


def test_links_are_unlinked_before_git_removes_the_worktree(tmp_path, monkeypatch):
    """`git worktree remove` refuses a dir still holding junctions (a pooled
    .venv included): the unlink pass must run first or the reap leaves a shell."""
    st, sm, d, _ = made(tmp_path)
    sm.git = FakeGit(status=(0, "## x...origin/x\n"))
    order = []
    real = janitor._unlink_links
    def spy(path, *a, **k):
        order.append(len(sm.git.calls))
        return real(path)
    monkeypatch.setattr(janitor, "_unlink_links", spy)
    out = run(st, sm)
    assert not d.exists()
    remove_idx = next(i for i, c in enumerate(sm.git.calls)
                      if c[1:3] == ("worktree", "remove"))
    assert order and order[0] <= remove_idx


def test_a_reaped_worktrees_pool_venv_junction_dies_not_the_pool(tmp_path):
    from directive_queue_mcp import venv_pool
    st, sm, d, _ = made(tmp_path)
    sm.git = FakeGit(status=(0, "## x...origin/x\n"))
    pool_venv = tmp_path / "state" / venv_pool.POOL_DIR / "Repo-abc" / ".venv"
    pool_venv.mkdir(parents=True)
    (pool_venv / "dep.py").write_text("x")
    assert venv_pool.link_venv(pool_venv, d)
    t = (NOW - timedelta(hours=3)).timestamp()   # linking bumps the dir's mtime
    os.utime(d, (t, t))                          # back to the 3h-old reapable age
    out = run(st, sm)
    assert not d.exists()
    assert (pool_venv / "dep.py").is_file()      # the shared pool survived


# --- the keep classes -------------------------------------------------------------


def test_a_dirty_worktree_is_kept(tmp_path):
    st, sm, d, _ = made(tmp_path)
    sm.git = FakeGit(status=(0, "## x...origin/x\n M file.py\n"))
    out = run(st, sm)
    assert d.exists() and not out["reaped"]
    assert any("dirty" in s for s in out["skipped"])


def test_an_unpushed_worktree_is_kept(tmp_path):
    st, sm, d, _ = made(tmp_path)
    sm.git = FakeGit(status=(0, "## x...origin/x\n"), pushed=False)
    out = run(st, sm)
    assert d.exists() and any("unpushed" in s for s in out["skipped"])


def test_a_detached_head_is_never_pushed(tmp_path):
    st, sm, d, _ = made(tmp_path)
    sm.git = FakeGit(status=(0, "## HEAD (no branch)\n"))
    out = run(st, sm)
    assert d.exists() and any("detached" in s for s in out["skipped"])


def test_an_open_row_is_kept(tmp_path):
    st, sm, d, _ = made(tmp_path, status="In progress")
    out = run(st, sm)
    assert d.exists() and any("row In progress" in s for s in out["skipped"])


def test_an_unmatched_worktree_is_kept(tmp_path):
    st, sm, d, _ = made(tmp_path, name="Repo--no-such-directive")
    out = run(st, sm)
    assert d.exists() and any("no matching directive row" in s for s in out["skipped"])


def test_a_held_worktree_is_kept(tmp_path):
    st, sm, d, _ = made(tmp_path)
    sm.list_processes = lambda: [proc(7, "python.exe", f"cd {d} && uv run x")]
    out = run(st, sm)
    assert d.exists() and any("in use" in s for s in out["skipped"])
    sm.list_processes = lambda: []                            # unreadable table
    out = run(st, sm)
    assert d.exists() and any("process list unavailable" in s for s in out["skipped"])


def test_a_young_worktree_is_kept(tmp_path):
    st, sm, d, _ = made(tmp_path, hours_old=0.2)              # 12 min < 60
    out = run(st, sm)
    assert d.exists() and any("young" in s for s in out["skipped"])


def test_a_protected_repo_is_kept(tmp_path):
    repo_dir = repo(tmp_path, name="ProtectedApp")
    st = settings(tmp_path, LIVE, protected={"ProtectedApp"})
    sm = seams(tmp_path, protected={"ProtectedApp"})
    d = worktree(sm.worktrees_root(), repo_dir, "ProtectedApp--x-thing")
    out = run(st, sm)
    assert d.exists() and any("protected repo" in s for s in out["skipped"])


# --- orphan folders and junction shells -------------------------------------------


def test_an_orphan_folder_of_a_done_row_is_reported_never_deleted(tmp_path):
    """The `.git` file points at an admin dir that is gone - no git status is
    possible, so clean/pushed/owned cannot be proven: report only (this was
    `reaped as a plain dir` until the 2026-12-14 ExampleMCP loss)."""
    st, sm, d, _ = made(tmp_path, admin=False)
    out = run(st, sm)
    assert d.exists() and not out["reaped"]
    assert any("orphan" in r and "report only" in r for r in out["reported"])
    assert not sm.git.worktree_calls()


def test_an_orphan_folder_of_an_open_row_is_reported_only(tmp_path):
    st, sm, d, _ = made(tmp_path, admin=False, status="In progress")
    out = run(st, sm)
    assert d.exists() and any("row In progress" in s for s in out["reported"])


def test_junction_shells_are_reported_never_deleted(tmp_path):
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path)
    repo(tmp_path)
    plain = sm.worktrees_root() / "Repo--shell-plain"      # no .git at all
    plain.mkdir()
    clone = sm.worktrees_root() / "Repo--shell-clone"      # .git as a directory
    (clone / ".git").mkdir(parents=True)
    out = run(st, sm)
    assert plain.exists() and clone.exists()
    assert sum("Repo--shell" in s for s in out["reported"]) == 2
    assert not out["reaped"]


def test_infrastructure_dirs_are_skipped_silently(tmp_path):
    st, sm, _, _ = made(tmp_path)
    pool = sm.worktrees_root() / "_prewarm"
    pool.mkdir()
    warm = sm.worktrees_root() / "sa-slot"
    warm.mkdir()
    (warm / ".agentflow-prewarm").touch()
    out = run(st, sm)
    assert pool.exists() and warm.exists()
    assert not any("_prewarm" in s or "sa-slot" in s
                   for s in out["skipped"] + out["reported"] + out["reaped"])


# --- the delete itself -------------------------------------------------------------


def test_a_worktree_with_a_read_only_file_is_deleted(tmp_path):
    st, sm, d, _ = made(tmp_path)
    ro = d / "pack.pack"
    ro.write_text("binary", encoding="utf-8")
    os.chmod(ro, 0o444)
    t = (NOW - timedelta(hours=3)).timestamp()               # the write re-aged d: fix it back
    os.utime(d, (t, t))
    out = run(st, sm)
    assert not d.exists() and len(out["reaped"]) == 1, out["errors"]


def test_dry_run_deletes_nothing_and_calls_no_worktree_verb(tmp_path):
    st, sm, d, _ = made(tmp_path)
    out = run(st, sm, dry_run=True)
    assert d.exists()
    assert any("would delete" in r for r in out["reaped"])
    assert not sm.git.worktree_calls()
    assert not (tmp_path / "sd" / "janitor.jsonl").exists()     # preview logs nothing


def test_apply_reaps_each_worktree_but_prunes_once_per_repo(tmp_path):
    repo_dir = repo(tmp_path)
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path)
    a = worktree(sm.worktrees_root(), repo_dir, "Repo--repo-thing-directive")
    b = worktree(sm.worktrees_root(), repo_dir, "Repo--thing-directive")
    out = run(st, sm)
    assert not a.exists() and not b.exists()
    removes = sm.git.worktree_calls("remove")
    prunes = sm.git.worktree_calls("prune")
    assert len(removes) == 2 and len(prunes) == 1
    assert prunes[0][0] == str(repo_dir)
    assert len(out["reaped"]) == 2


# --- the doctor cache ----------------------------------------------------------------


def test_the_pass_refreshes_the_cache_doctor_reads(tmp_path):
    st, sm, d, _ = made(tmp_path)
    run(st, sm)
    data = json.loads((tmp_path / "sd" / "janitor" / "done_worktrees.json")
                      .read_text(encoding="utf-8"))
    assert data["reapable"] == 1 and data["bytes"] > 0
    ok, text = jdw.doctor_line(st)
    assert ok and "1 reapable" in text


def test_doctor_line_warns_above_10_gb_and_never_walks(tmp_path):
    st = settings(tmp_path, LIVE)
    ok, text = jdw.doctor_line(st)
    assert ok and "no measurement" in text                  # cache absent: no walk
    jdw._save_state(st, 3, 11 * 2 ** 30)
    ok, text = jdw.doctor_line(st)
    assert not ok and "11.0 GB" in text
    jdw._save_state(st, 1, 100)
    ok, text = jdw.doctor_line(st)
    assert ok and "1 reapable" in text


# --- registration ---------------------------------------------------------------------


def test_the_kind_is_registered(tmp_path):
    assert "done_worktrees" in janitor.KINDS
    st, sm, d, _ = made(tmp_path)
    cfg = {"enabled": True, "dry_run": False, "kinds": {"done_worktrees": False}}
    out = run(settings(tmp_path, cfg), sm)
    assert d.exists()
    assert any("done_worktrees: disabled" in s for s in out["skipped"])


# --- 2026-12-14: six hand-made ExampleMCP worktree folders were deleted ------------
# Their git registrations vanished (~13:30 ET), their `<repo>--<slug>` names
# matched Done rows, and the orphan branch above reaped them with no dirty or
# pushed proof: uncommitted work was lost. These pin every leg of the fix.


def _servicetwo(tmp_path, name, *, admin, owned=False, status="Done"):
    return made(tmp_path, name=name, status=status, admin=admin, owned=owned,
                repo_name="ExampleMCP", filename="Live_Into_Dev.md")


def test_examplemcp_orphans_with_uncommitted_work_survive_a_live_pass(tmp_path):
    """The incident, reproduced: Done row, name matches, registration gone,
    uncommitted files inside. Live (not dry-run) pass: nothing is deleted."""
    st, sm, d, repo_dir = _servicetwo(tmp_path, "ExampleMCP--live-into-dev", admin=False)
    (d / "scratch_notes.md").write_text("uncommitted work", encoding="utf-8")
    t = (NOW - timedelta(hours=3)).timestamp()
    os.utime(d, (t, t))
    out = run(st, sm)
    assert d.exists() and (d / "scratch_notes.md").read_text() == "uncommitted work"
    assert not out["reaped"] and not out["errors"]
    assert any("ExampleMCP--live-into-dev" in r and "orphan" in r and "row Done" in r
               for r in out["reported"])
    assert not sm.git.worktree_calls()
    cand = out["candidates"][0]
    assert cand["class"] == "reported"


def test_six_examplemcp_orphans_none_reaped_even_with_room_in_the_caps(tmp_path):
    repo_dir = repo(tmp_path, name="ExampleMCP", filename="Live_Into_Dev.md")
    st, sm = settings(tmp_path, LIVE), seams(tmp_path)
    dirs = [worktree(sm.worktrees_root(), repo_dir, f"ExampleMCP--live-into-dev-{i:06x}",
                     admin=False) for i in range(6)]
    out = run(st, sm)
    assert all(d.exists() for d in dirs) and not out["reaped"]
    assert sum("orphan" in r and "row Done" in r for r in out["reported"]) == 6


def test_a_hand_made_registered_tree_on_another_branch_is_kept(tmp_path):
    """Registered, clean, pushed and its name matches a Done row - but no queue
    owner marker and not on the row's branch: a session made it, not the
    queue. Ownership unclear = keep."""
    st, sm, d, _ = _servicetwo(tmp_path, "ExampleMCP--live-into-dev", admin=True)
    sm.git = FakeGit(status=(0, "## fix/pin-off-8995...origin/fix/pin-off-8995\n"))
    out = run(st, sm)
    assert d.exists() and not out["reaped"]
    assert any("ownership unclear" in s for s in out["skipped"])
    assert not sm.git.worktree_calls()


def test_an_unmarked_tree_on_the_rows_own_branch_is_still_reaped(tmp_path):
    """Legacy dispatch trees (made before the marker existed) prove ownership
    by being checked out on the row's Branch."""
    st, sm, d, _ = made(tmp_path, owned=False)
    sm.git = FakeGit(status=(0, "## directive/repo-thing-directive"
                                "...origin/directive/repo-thing-directive\n"))
    out = run(st, sm)
    assert not d.exists() and len(out["reaped"]) == 1


def test_a_marker_naming_another_path_proves_nothing(tmp_path):
    import json as _json
    from directive_queue_mcp.worktree_owner import OWNER_MARKER, admin_dir_of
    st, sm, d, _ = made(tmp_path)
    marker = admin_dir_of(d) / OWNER_MARKER
    data = _json.loads(marker.read_text())
    data["path"] = str(tmp_path / "elsewhere")
    marker.write_text(_json.dumps(data))
    sm.git = FakeGit(status=(0, "## other...origin/other\n"))
    out = run(st, sm)
    assert d.exists() and any("ownership unclear" in s for s in out["skipped"])


def test_a_refused_git_worktree_remove_keeps_the_folder(tmp_path):
    """The registration vanished between classify and delete: git refuses
    `worktree remove` - the folder must NOT fall through to rmtree."""
    st, sm, d, _ = made(tmp_path)

    class Refusing(FakeGit):
        def __call__(self, repo, *args):
            if args[:2] == ("worktree", "remove"):
                self.calls.append((str(repo),) + tuple(args))
                return 128, f"fatal: '{d}' is not a working tree"
            return super().__call__(repo, *args)

    sm.git = Refusing()
    out = run(st, sm)
    assert d.exists() and (d / "work.txt").exists()
    assert not out["reaped"] and any("remove refused" in e for e in out["errors"])


def test_git_directory_not_empty_leftover_still_follows_through(tmp_path):
    st, sm, d, _ = made(tmp_path)

    class Leftover(FakeGit):
        def __call__(self, repo, *args):
            if args[:2] == ("worktree", "remove"):
                self.calls.append((str(repo),) + tuple(args))
                return 1, f"error: failed to delete '{d}': Directory not empty"
            return super().__call__(repo, *args)

    sm.git = Leftover()
    out = run(st, sm)
    assert not d.exists() and len(out["reaped"]) == 1


def test_inside_refuses_paths_outside_the_managed_root(tmp_path):
    root = tmp_path / "wt"
    (root / "a").mkdir(parents=True)
    (tmp_path / "b").mkdir()
    (root / "a" / "c").mkdir()
    assert jdw._inside(root / "a", root)
    assert not jdw._inside(tmp_path / "b", root)
    assert not jdw._inside(root / "a" / "c", root)
    assert not jdw._inside(root / ".." / "b", root)


def test_dry_run_of_the_incident_lists_nothing_to_delete(tmp_path):
    st, sm, d, _ = _servicetwo(tmp_path, "ExampleMCP--live-into-dev", admin=False)
    out = run(st, sm, dry_run=True)
    assert d.exists() and not out["reaped"]
    assert any("orphan" in r and "row Done" in r for r in out["reported"])
