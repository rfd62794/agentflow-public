"""junction_shells: quarantine of proven-dead worktree shells - dirs under the
worktrees roots with no `.git` entry of any kind, owned by no registration,
row, or process (Janitor_Junction_Shell_Reaper_Directive.md). Hermetic: a
tmp_path workspace, a fake `git worktree list`, fake process tables and
sentinel dirs - never a real git, process, gh or config."""

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import janitor

NOW = datetime(2026, 10, 17, 15, 0, 0, tzinfo=timezone.utc)
LIVE = {"enabled": True, "dry_run": False, "kinds": {"junction_shells": True}}


def settings(tmp_path, janitor_cfg=None, protected=frozenset()):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return SimpleNamespace(state_dir=tmp_path / "sd", workspace=ws,
                           protected=protected, janitor=janitor_cfg or {})


class FakeGit:
    """Answerable git: `worktree list --porcelain` is built from `listed`
    (paths the owning repo still registers); every argv is recorded."""

    def __init__(self, listed=(), code=0):
        self.calls = []
        self.listed, self.code = listed, code

    def __call__(self, repo, *args):
        self.calls.append((str(repo),) + tuple(args))
        if args[:2] == ("worktree", "list"):
            blocks = [f"worktree {p}\nHEAD {'a' * 40}\ndetached"
                      for p in self.listed]
            return self.code, "\n\n".join(blocks) + ("\n" if blocks else "")
        return 0, ""


def proc(pid, name, cmdline=""):
    return {"pid": pid, "ppid": 1, "name": name,
            "created": (NOW - timedelta(hours=3)).timestamp(), "cmdline": cmdline}


def seams(tmp_path, *, git=None, procs=None, protected=()):
    root = tmp_path / "wt"
    root.mkdir(exist_ok=True)
    if procs is None:                                     # a readable, benign table
        procs = [proc(1, "System", "system idle")]
    return SimpleNamespace(
        worktrees_root=lambda: root, git=git or FakeGit(),
        pid_alive=lambda pid: False, list_processes=lambda: list(procs),
        is_protected=lambda r: r in protected,
        repos=lambda: [], temp_root=lambda: tmp_path / "temp")


def repo_dir(tmp_path, name="Repo") -> Path:
    """A fake owning repo: <ws>/<name> carrying a .git dir is enough - the kind
    proves 'is a git repo' by the .git entry, then asks git itself."""
    r = tmp_path / "ws" / name
    (r / ".git").mkdir(parents=True, exist_ok=True)
    return r


def directive(repo_dir: Path, status, filename="Old_Slug.md") -> None:
    """A queue-block directive row: 'Old_Slug.md' matches shell Repo--old-slug."""
    d = repo_dir / "docs" / "directives"
    d.mkdir(parents=True, exist_ok=True)
    (d / filename).write_text(
        "# Old Slug Directive\n\n"
        "<!-- queue:start -->\n## Queue\n\n"
        "| Field | Value |\n|---|---|\n"
        f"| Status | {status} |\n\n"
        "**Status log**\n- created\n<!-- queue:end -->\n",
        encoding="utf-8")


def shell(root: Path, name="Repo--old-slug", *, hours_old=5) -> Path:
    """A worktree shell: a plain dir with NO .git entry, backdated."""
    d = root / name
    d.mkdir(parents=True)
    _age(d, hours_old)
    return d


def _age(d: Path, hours: float) -> None:
    """Edits bump the dir mtime; put it back to `hours` before NOW."""
    t = (NOW - timedelta(hours=hours)).timestamp()
    os.utime(d, (t, t))


def _touch(f: Path, hours_ago: float, text="x") -> Path:
    f.write_text(text, encoding="utf-8")
    t = (NOW - timedelta(hours=hours_ago)).timestamp()
    os.utime(f, (t, t))
    return f


def _link(target: Path, link: Path) -> None:
    """A directory link for the never-follow tests: try a symlink first, and
    on Windows fall back to an NTFS junction (`mklink /J` needs no
    SeCreateSymbolicLinkPrivilege - symlink creation does). A host that can
    make neither is a real failure, not a skip: the merge floor is 0
    skipped, and without a link the never-follow guarantee is unproven."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except (OSError, NotImplementedError):
        if os.name != "nt":
            raise
        import subprocess
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                           capture_output=True, text=True)
        if r.returncode != 0:
            pytest.fail("cannot create a symlink or junction here: "
                        f"{(r.stderr or r.stdout).strip()}")


def run(st, sm, now=NOW, **kw):
    return janitor.janitor_pass(st, now, kinds=frozenset({"junction_shells"}),
                                seams=sm, **kw)


def made(tmp_path, name="Repo--old-slug", *, hours_old=5, git=None,
         repo_name="Repo", protected=()):
    """settings + seams + one owner repo + one shell under the worktrees root."""
    rdir = repo_dir(tmp_path, name=repo_name)
    st = settings(tmp_path, LIVE, protected=protected)
    sm = seams(tmp_path, git=git, protected=protected)
    d = shell(sm.worktrees_root(), name, hours_old=hours_old)
    return st, sm, d, rdir


# --- the reapable class ---------------------------------------------------------------


def test_a_proven_dead_shell_is_quarantined(tmp_path):
    st, sm, d, _ = made(tmp_path)
    out = run(st, sm)
    assert not d.exists()
    trash = list((tmp_path / "sd" / "janitor" / "trash").rglob("Repo--old-slug-*"))
    assert len(trash) == 1
    assert any("junction_shells" in r and "old-slug" in r for r in out["reaped"])


def test_a_junction_child_is_unlinked_and_its_target_survives(tmp_path):
    """The headline test: a node_modules junction into a LIVE dir is unlinked,
    never followed - the sentinel and its nested file survive whole."""
    st, sm, d, _ = made(tmp_path)
    target = tmp_path / "live_node_modules"
    (target / "nested").mkdir(parents=True)
    (target / "sentinel.txt").write_text("still here", encoding="utf-8")
    (target / "nested" / "deep.txt").write_text("deep", encoding="utf-8")
    _link(target, d / "node_modules")
    _age(d, 5)
    run(st, sm)
    assert not d.exists()
    assert (target / "sentinel.txt").is_file()
    assert (target / "nested" / "deep.txt").is_file()
    quarantined = next((tmp_path / "sd" / "janitor" / "trash")
                       .rglob("Repo--old-slug-*"))
    assert not (quarantined / "node_modules").exists()   # the link did not move


def test_a_shell_whose_root_is_a_link_is_never_touched(tmp_path):
    """The ENTRY itself is a link: reported, never moved, target intact."""
    st, sm, _, _ = made(tmp_path)
    sentinel = tmp_path / "sentinel_dir"
    (sentinel / "keep.txt").parent.mkdir(parents=True, exist_ok=True)
    (sentinel / "keep.txt").write_text("x", encoding="utf-8")
    link = sm.worktrees_root() / "Repo--linked-shell"
    _link(sentinel, link)
    out = run(st, sm)
    assert (sentinel / "keep.txt").is_file()
    assert link.exists()                                  # the pointer stays
    assert not any("linked-shell" in r for r in out["reaped"])
    assert any("linked-shell" in r and "never deleted" in r
               for r in out["reported"])


def test_a_worktrees_root_that_is_a_link_is_never_walked(tmp_path):
    repo_dir(tmp_path)
    real = tmp_path / "real-wt"
    d = shell(real, "Repo--old-slug")
    sm = seams(tmp_path)
    link = sm.worktrees_root()
    link.rmdir()
    _link(real, link)
    out = run(settings(tmp_path, LIVE), sm)
    assert d.exists() and not out["reaped"]
    assert any("root is a link" in e for e in out["errors"])


@pytest.mark.parametrize("git_kind", ["file", "dir"])
def test_a_directory_with_a_git_file_or_git_dir_is_not_this_kinds_business(
        tmp_path, git_kind):
    st, sm, d, _ = made(tmp_path)
    if git_kind == "file":
        (d / ".git").write_text("gitdir: /x", encoding="utf-8")
    else:
        (d / ".git").mkdir()
    _age(d, 5)
    out = run(st, sm)
    lines = out["reported"] + out["skipped"] + out["reaped"] + out["errors"]
    assert d.exists() and not any("old-slug" in line for line in lines)


# --- the failed proofs keep the shell ------------------------------------------------


@pytest.mark.parametrize("spelling", ["same", "slashes_and_case"])
def test_a_shell_registered_in_git_worktree_list_is_kept(tmp_path, spelling):
    st, sm, d, _ = made(tmp_path)
    listed = str(d) if spelling == "same" else str(d).replace("\\", "/").lower()
    sm.git = FakeGit(listed=[listed])
    out = run(st, sm)
    assert d.exists() and any("registered" in r for r in out["reported"])


def test_a_nonzero_worktree_list_is_a_skip(tmp_path):
    st, sm, d, _ = made(tmp_path, git=FakeGit(code=1))
    out = run(st, sm)
    assert d.exists() and not out["reaped"]
    assert any("git worktree list unreadable" in s for s in out["skipped"])


@pytest.mark.parametrize("status", ["In progress", "Review", "Approved"])
def test_a_live_row_keeps_the_shell(tmp_path, status):
    st, sm, d, rdir = made(tmp_path)
    directive(rdir, status)
    out = run(st, sm)
    assert d.exists() and any(f"row {status}" in r for r in out["reported"])


@pytest.mark.parametrize("status", ["IN PROGRESS", "review"])
def test_live_row_statuses_compare_case_insensitively(tmp_path, status):
    st, sm, d, rdir = made(tmp_path)
    directive(rdir, status)
    out = run(st, sm)
    assert d.exists() and not out["reaped"]


def test_an_ambiguous_row_keeps_the_shell(tmp_path):
    """Two rows matching one slug is ambiguity - fail closed, keep the shell."""
    st, sm, d, rdir = made(tmp_path, name="Repo--repo-old-slug")
    directive(rdir, "Done", filename="Old_Slug.md")
    directive(rdir, "Done", filename="Repo_Old_Slug.md")
    out = run(st, sm)
    assert d.exists() and any("ambiguous" in r for r in out["reported"])


def test_an_unreadable_row_keeps_the_shell(tmp_path, monkeypatch):
    from directive_queue_mcp import scanner
    st, sm, d, rdir = made(tmp_path)
    directive(rdir, "Done")
    monkeypatch.setattr(scanner, "parse_directive",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("nope")))
    out = run(st, sm)
    assert d.exists() and any("directive row unreadable" in r
                              for r in out["reported"])


def test_an_empty_process_table_fails_closed(tmp_path):
    st, sm, d, _ = made(tmp_path)
    sm.list_processes = lambda: []                          # unreadable table
    out = run(st, sm)
    assert d.exists() and any("process list unavailable" in s
                              for s in out["skipped"])


def test_a_process_naming_the_shell_keeps_it(tmp_path):
    st, sm, d, _ = made(tmp_path)
    sm.list_processes = lambda: [proc(7, "python.exe", f"cd {d} && uv run x")]
    out = run(st, sm)
    assert d.exists() and any("in use" in s for s in out["skipped"])


def test_a_young_shell_is_kept(tmp_path):
    st, sm, d, _ = made(tmp_path, hours_old=0.5)            # 30m < 120m default
    out = run(st, sm)
    assert d.exists() and any("young" in s for s in out["skipped"])


@pytest.mark.parametrize("depth", ["top", "nested"])
def test_a_recently_touched_file_keeps_the_shell(tmp_path, depth):
    st, sm, d, _ = made(tmp_path)
    target = d if depth == "top" else d / "a" / "b"
    target.mkdir(parents=True, exist_ok=True)
    _touch(target / "fresh.txt", 1)                         # 1h < 24h window
    _age(d, 5)
    out = run(st, sm)
    assert d.exists() and any("file activity" in s for s in out["skipped"])


def test_old_files_inside_do_not_block_the_reap(tmp_path):
    st, sm, d, _ = made(tmp_path)
    _touch(d / "old.txt", 30)                               # outside the window
    _age(d, 5)
    out = run(st, sm)
    assert not d.exists() and out["reaped"]


def test_a_shell_whose_owning_repo_is_missing_is_reported(tmp_path):
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path)
    d = shell(sm.worktrees_root(), "Ghost--old-slug")       # no Ghost in ws
    out = run(st, sm)
    assert d.exists() and any("not found" in r for r in out["reported"])


def test_a_shell_whose_owner_is_not_a_git_repo_is_reported(tmp_path):
    st = settings(tmp_path, LIVE)
    (tmp_path / "ws" / "Repo").mkdir()                      # exists, no .git
    sm = seams(tmp_path)
    d = shell(sm.worktrees_root(), "Repo--old-slug")
    out = run(st, sm)
    assert d.exists() and any("not a git repo" in r for r in out["reported"])


def test_a_protected_owner_repo_keeps_the_shell(tmp_path):
    st, sm, d, _ = made(tmp_path, name="ProtectedApp--old-slug",
                            repo_name="ProtectedApp",
                            protected={"ProtectedApp"})
    out = run(st, sm)
    assert d.exists() and any("protected repo" in r for r in out["reported"])


def test_a_name_without_a_double_dash_is_reported(tmp_path):
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path)
    d = shell(sm.worktrees_root(), "plain-dir")
    out = run(st, sm)
    assert d.exists() and any("not a <repo>--<slug> name" in r
                              for r in out["reported"])


def test_no_matching_row_is_fine_and_a_done_row_is_fine(tmp_path):
    st, sm, d, rdir = made(tmp_path)                        # no row at all
    other = shell(sm.worktrees_root(), "Repo--second-slug")
    directive(rdir, "Done", filename="Second_Slug.md")
    out = run(st, sm)
    assert not d.exists() and not other.exists()
    assert len(out["reaped"]) == 2
    assert any("no row" in r for r in out["reaped"])
    assert any("row Done" in r for r in out["reaped"])


# --- size is not a proof ----------------------------------------------------------------


def test_an_empty_zero_byte_shell_is_reaped(tmp_path):
    st, sm, d, _ = made(tmp_path)                           # mkdir: zero bytes
    out = run(st, sm)
    assert not d.exists() and any("old-slug" in r for r in out["reaped"])


def test_a_473mb_class_shell_is_judged_by_the_same_proofs(tmp_path):
    """A few KB stand in for ~473 MB: size appears in no proof, so a big shell
    reaps on exactly the same evidence as an empty one."""
    st, sm, d, _ = made(tmp_path)
    _touch(d / "payload.bin", 30, "x" * 4096)
    _age(d, 5)
    out = run(st, sm)
    assert not d.exists() and out["reaped"]


# --- caps, dry run, pass isolation ------------------------------------------------------


def test_dry_run_moves_nothing_but_lists_it(tmp_path):
    st, sm, d, _ = made(tmp_path)
    out = run(st, sm, dry_run=True)
    assert d.exists() and any("old-slug" in r for r in out["reaped"])
    assert not (tmp_path / "sd" / "janitor" / "trash").exists()
    assert not (tmp_path / "sd" / "janitor.jsonl").exists()  # preview logs nothing


def test_max_per_pass_is_honored(tmp_path):
    repo_dir(tmp_path)
    st = settings(tmp_path, {**LIVE, "caps": {"max_per_pass": 1}})
    sm = seams(tmp_path)
    a = shell(sm.worktrees_root(), "Repo--a-slug")
    b = shell(sm.worktrees_root(), "Repo--b-slug")
    out = run(st, sm)
    assert len(out["reaped"]) == 1
    assert (not a.exists()) != (not b.exists())
    assert any("max_per_pass reached" in s for s in out["skipped"])


def test_a_failing_entry_does_not_stop_the_pass(tmp_path, monkeypatch):
    from agentflow_loop import janitor_junction_shells as jjs
    repo_dir(tmp_path)
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path)
    bad = shell(sm.worktrees_root(), "Repo--a-bad")
    good = shell(sm.worktrees_root(), "Repo--b-good")
    real = jjs._classify

    def boom(st_, path, *a, **k):
        if path == bad:
            raise OSError("classify died")
        return real(st_, path, *a, **k)

    monkeypatch.setattr(jjs, "_classify", boom)
    out = run(st, sm)
    assert bad.exists() and not good.exists()
    assert len(out["errors"]) == 1 and "classify failed" in out["errors"][0]


def test_the_tmp_root_is_scanned_too(tmp_path):
    repo_dir(tmp_path)
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path)
    wt = sm.worktrees_root()
    d = shell(wt.parent / (wt.name + "-tmp"), "Repo--old-slug")
    out = run(st, sm)
    assert not d.exists() and len(out["reaped"]) == 1


# --- the never-follow guarantee ----------------------------------------------------------


def test_the_scan_never_follows_a_link(tmp_path):
    """A junction child's target holds a file that is fresh RIGHT NOW: it is
    not under the shell, so it must not make the shell look busy - and it must
    survive the reap untouched."""
    st, sm, d, _ = made(tmp_path)
    target = tmp_path / "live_dir"
    target.mkdir()
    fresh = _touch(target / "fresh.txt", 0)                 # mtime = NOW itself
    _link(target, d / "node_modules")
    _age(d, 5)
    out = run(st, sm)
    assert not d.exists() and out["reaped"]                 # quiet: link never walked
    assert fresh.is_file()


# --- registration and config --------------------------------------------------------------


def test_the_kind_is_registered_and_off_by_default(tmp_path):
    assert "junction_shells" in janitor.KINDS
    st, sm, d, _ = made(tmp_path)
    cfg = {"enabled": True, "dry_run": False, "kinds": {"junction_shells": False}}
    out = run(settings(tmp_path, cfg), sm)
    assert d.exists()
    assert any("junction_shells: disabled" in s for s in out["skipped"])


def test_old_config_without_the_section_defaults_apply(tmp_path):
    """An old process's [janitor] has no [janitor.junction_shells] table: it
    still loads, the 120m/24h defaults apply, and a present section is honored."""
    from agentflow_loop import janitor_junction_shells as jjs
    bare = SimpleNamespace(janitor={"kinds": {"junction_shells": True}})
    assert jjs._kind_cfg(bare) == {"min_age_minutes": 120.0, "recent_hours": 24.0}
    st, sm, d, _ = made(tmp_path, hours_old=1)              # 60m: young by default
    out = run(st, sm)
    assert d.exists() and any("young" in s for s in out["skipped"])
    cfg = {**LIVE, "junction_shells": {"min_age_minutes": 30}}
    out = run(settings(tmp_path, cfg), sm)
    assert not d.exists() and out["reaped"]
