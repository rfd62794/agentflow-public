"""janitor_scratch_gate.evaluate: the six-proof scratch-dir gate - one test per
proof, every keep-path asserting the dir still exists. Hermetic: tmp_path
dirs, a fake git seam, a fake process table, fake pid_alive; never a real
workspace path."""

import json
import os
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import config, janitor_scratch_gate as gate
from agentflow_loop import janitor_scratch_paths as paths
from agentflow_loop.janitor_scratch_paths import busy_reason
from agentflow_loop.janitor_scratch_gate import evaluate, is_never, never_paths

NOW = datetime(2026, 10, 20, 12, 0, 0, tzinfo=timezone.utc)


def settings(tmp_path, scratch=None, protected=frozenset()):
    """A Settings-shaped namespace with the gate's default config unless
    `scratch` overrides it."""
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    cfg = dict(scratch or {})
    return SimpleNamespace(state_dir=tmp_path / "sd", workspace=ws,
                           protected=protected, janitor={"scratch": cfg})


class FakeGit:
    """Canned git: `status` and `branch -r --contains` answers; argv recorded."""

    def __init__(self, status=(0, "## x...origin/x\n"), branches=(0, "  origin/x\n")):
        self.calls = []
        self.status, self.branches = status, branches

    def __call__(self, repo, *args):
        self.calls.append((str(repo),) + tuple(args))
        if args[0] == "status":
            return self.status
        if args[:3] == ("branch", "-r", "--contains"):
            return self.branches
        return (0, "")


def proc(pid, cmdline=""):
    return {"pid": pid, "ppid": 1, "name": "p.exe", "created": 0.0,
            "cmdline": cmdline}


def seams(tmp_path, *, git=None, procs=None, protected=(), repos=("Repo",),
          pid_alive="dead"):
    """The seam namespace the gate reads; pid_alive="absent" leaves the
    attribute off entirely, procs="raise" makes the table read throw."""
    wt = tmp_path / "wt"
    wt.mkdir(exist_ok=True)
    ns = SimpleNamespace(worktrees_root=lambda: wt, git=git or FakeGit(),
                         is_protected=lambda r: r in protected,
                         repos=lambda: list(repos))
    if procs == "raise":
        def _raise():
            raise OSError("no table")
        ns.list_processes = _raise
    else:
        if procs is None:
            procs = [proc(1, "system idle")]
        ns.list_processes = lambda: list(procs)
    if pid_alive == "dead":
        ns.pid_alive = lambda pid: False
    elif pid_alive == "raises":
        def _raise_pid(pid):
            raise OSError("no pid lookup")
        ns.pid_alive = _raise_pid
    elif callable(pid_alive):
        ns.pid_alive = pid_alive
    return ns


def cand(path, set_name="scratch"):
    return SimpleNamespace(path=path, set=set_name)


def aged(d, days=10):
    """Point every mtime in the fixture at `days` before NOW - tests never rely
    on the wall clock."""
    t = (NOW - timedelta(days=days)).timestamp()
    for p in [d, *d.iterdir()]:
        os.utime(p, (t, t))
    return d


def scratch_dir(root, name="scratch-x", days=10, git_dir=False):
    """A plain old-enough candidate dir under `root` holding one file."""
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "junk.txt").write_text("payload", encoding="utf-8")
    if git_dir:
        (d / ".git").mkdir()
    return aged(d, days)


def marker(d, pid=4242):
    m = d.parent / (d.name + ".janitor.json")
    m.write_text(json.dumps({"pid": pid}), encoding="utf-8")
    return m


def directive_row(tmp_path, repo="Repo", status="In progress",
                  filename="Thing_Directive.md"):
    """A queue-block directive file under ws/<repo>/docs/directives/."""
    d = tmp_path / "ws" / repo / "docs" / "directives"
    d.mkdir(parents=True, exist_ok=True)
    (d / filename).write_text(
        "# Thing Directive\n\n<!-- queue:start -->\n## Queue\n\n"
        "| Field | Value |\n|---|---|\n"
        f"| Status | {status} |\n\n**Status log**\n- created\n"
        "<!-- queue:end -->\n", encoding="utf-8")


# --- all proofs pass ---------------------------------------------------------


def test_every_proof_passing_returns_true(tmp_path):
    st, sm = settings(tmp_path), seams(tmp_path)
    d = scratch_dir(st.workspace)
    ok, reason = evaluate(cand(d), st, NOW, sm)
    assert ok and "all proofs" in reason
    assert d.exists() and not sm.git.calls         # a plain dir never probes git


def test_a_done_row_git_candidate_passes(tmp_path):
    """A clean+pushed `<repo>--<slug>` dir whose row is Done: the one shape that
    exercises every proof including git."""
    st, sm = settings(tmp_path), seams(tmp_path)
    directive_row(tmp_path, status="Done")
    d = scratch_dir(sm.worktrees_root(), "Repo--thing-directive", git_dir=True)
    ok, reason = evaluate(cand(d), st, NOW, sm)
    assert ok and d.exists()


def test_the_worktrees_tmp_sibling_is_an_allowed_root(tmp_path):
    st, sm = settings(tmp_path), seams(tmp_path)
    tmp_root = sm.worktrees_root().parent / (sm.worktrees_root().name + "-tmp")
    d = scratch_dir(tmp_root)
    ok, _ = evaluate(cand(d), st, NOW, sm)
    assert ok and d.exists()


# --- ownership rules ----------------------------------------------------------


@pytest.mark.parametrize("name", ["agentflow-verify-abc123",
                                  "agentflow-verify-tmp-x"])
def test_verify_owned_names_are_never_removable(tmp_path, name):
    st, sm = settings(tmp_path, scratch={"patterns": ["agentflow-verify-*"]}), \
        seams(tmp_path)
    d = scratch_dir(st.workspace, name)
    ok, reason = evaluate(cand(d), st, NOW, sm)
    assert not ok and reason == "owned by verify_dirs" and d.exists()


def test_an_rfd_merge_name_without_an_extra_pattern_is_report_only(tmp_path):
    st, sm = settings(tmp_path), seams(tmp_path)
    d = scratch_dir(st.workspace, "rfd-merge-Repo-aa", days=30)
    ok, reason = evaluate(cand(d), st, NOW, sm)
    assert not ok and reason == "no owning kind; report-only" and d.exists()


def test_an_allowlisted_rfd_merge_can_pass(tmp_path):
    st = settings(tmp_path, scratch={"patterns": ["rfd-merge-*"]})
    sm = seams(tmp_path)
    d = scratch_dir(st.workspace, "rfd-merge-Repo-aa", git_dir=True)
    ok, _ = evaluate(cand(d), st, NOW, sm)
    assert ok and d.exists()


def test_an_allowlisted_rfd_merge_still_needs_every_proof(tmp_path):
    """Time alone never authorizes deleting dirty work: an old, allowlisted
    rfd-merge dir with a dirty tree still keeps."""
    st = settings(tmp_path, scratch={"patterns": ["rfd-merge-*"]})
    sm = seams(tmp_path, git=FakeGit(status=(0, "## x...origin/x\n M f.py\n")))
    d = scratch_dir(st.workspace, "rfd-merge-Repo-aa", days=30, git_dir=True)
    ok, reason = evaluate(cand(d), st, NOW, sm)
    assert not ok and reason == "dirty" and d.exists()


# --- proof 1: location -------------------------------------------------------


def test_the_state_dir_and_its_contents_are_never(tmp_path):
    st, sm = settings(tmp_path), seams(tmp_path)
    for d in (st.state_dir, st.state_dir / "janitor", tmp_path):
        ok, reason = evaluate(cand(d), st, NOW, sm)
        assert not ok and reason == "never path", (d, reason)


def test_a_workspace_repo_root_is_never(tmp_path):
    st, sm = settings(tmp_path), seams(tmp_path, repos=["Repo"])
    d = scratch_dir(st.workspace, "Repo")
    ok, reason = evaluate(cand(d), st, NOW, sm)
    assert not ok and reason == "never path" and d.exists()


def test_the_live_checkout_is_never(tmp_path):
    st, sm = settings(tmp_path), seams(tmp_path)
    ok, reason = evaluate(cand(config.REPO_ROOT), st, NOW, sm)
    assert not ok and reason == "never path"


def test_the_live_checkout_is_never_even_when_named_like_a_verify_tree(
        tmp_path, monkeypatch):
    # `agentflow verify` runs the suite from an `agentflow-verify-*` tree, so
    # there the live checkout carries the verify_dirs name.
    live = tmp_path / "agentflow-verify-abc123"
    live.mkdir()
    monkeypatch.setattr(config, "REPO_ROOT", live)
    st, sm = settings(tmp_path), seams(tmp_path)
    ok, reason = evaluate(cand(live), st, NOW, sm)
    assert not ok and reason == "never path" and live.exists()


def test_a_verify_tree_that_is_not_the_live_checkout_is_left_to_verify_dirs(
        tmp_path):
    d = scratch_dir(tmp_path / "wt", "agentflow-verify-old")
    st, sm = settings(tmp_path), seams(tmp_path)
    ok, reason = evaluate(cand(d), st, NOW, sm)
    assert not ok and reason == "owned by verify_dirs" and d.exists()


def test_an_allowed_root_itself_is_kept(tmp_path):
    st, sm = settings(tmp_path), seams(tmp_path)
    ok, reason = evaluate(cand(sm.worktrees_root()), st, NOW, sm)
    assert not ok and reason == "allowed root itself"


def test_a_dir_not_directly_under_an_allowed_root_is_kept(tmp_path):
    st, sm = settings(tmp_path), seams(tmp_path)
    d = scratch_dir(st.workspace / "nested", "scratch-x")
    ok, reason = evaluate(cand(d), st, NOW, sm)
    assert not ok and reason == "not a direct child of an allowed root"
    assert d.exists()


def test_a_protected_name_is_kept(tmp_path):
    st = settings(tmp_path, protected={"Repo"})
    sm = seams(tmp_path, protected={"Repo"}, repos=["Repo"])
    d = scratch_dir(sm.worktrees_root(), "Repo--thing-directive")
    ok, reason = evaluate(cand(d), st, NOW, sm)
    assert not ok and reason == "protected repo (Repo)" and d.exists()


def test_a_secret_named_entry_keeps_the_whole_dir(tmp_path):
    st, sm = settings(tmp_path), seams(tmp_path)
    d = scratch_dir(st.workspace)
    (d / ".env").write_text("names only", encoding="utf-8")
    aged(d)
    ok, reason = evaluate(cand(d), st, NOW, sm)
    assert not ok and reason == "holds secret-named file" and d.exists()


def test_an_unreadable_dir_is_kept(tmp_path):
    st, sm = settings(tmp_path), seams(tmp_path)
    d = st.workspace / "ghost"                       # never created
    ok, reason = evaluate(cand(d), st, NOW, sm)
    assert not ok and reason == "unreadable" and not d.exists()


# --- proof 2: link ------------------------------------------------------------


def test_a_link_candidate_is_kept(tmp_path, monkeypatch):
    st, sm = settings(tmp_path), seams(tmp_path)
    d = scratch_dir(st.workspace)
    monkeypatch.setattr(gate, "is_link", lambda p: True)
    ok, reason = evaluate(cand(d), st, NOW, sm)
    assert not ok and reason == "link" and d.exists()


# --- proof 3: idle ------------------------------------------------------------


def test_a_process_naming_the_path_keeps(tmp_path):
    st, sm = settings(tmp_path), seams(tmp_path)
    d = scratch_dir(st.workspace)
    sm.list_processes = lambda: [proc(7, f"uv run x --cwd {d}")]
    ok, reason = evaluate(cand(d), st, NOW, sm)
    assert not ok and reason == "in use" and d.exists()


def test_an_unreadable_process_table_keeps(tmp_path):
    st = settings(tmp_path)
    for sm in (seams(tmp_path, procs=[]), seams(tmp_path, procs="raise")):
        d = scratch_dir(st.workspace, f"s-{len(list(st.workspace.iterdir()))}")
        ok, reason = evaluate(cand(d), st, NOW, sm)
        assert not ok and reason == "process list unavailable" and d.exists()


@pytest.mark.parametrize("name,set_name,extra", [
    (".pytest_cache", "scratch", {}),                    # a scratch-default name
    ("custom-tmp", "extra", {}),                         # an extra-pattern name
    ("rfd-merge-Repo-aa", "extra", {"patterns": ["rfd-merge-*"]}),
])
def test_a_live_marker_pid_keeps_every_candidate(tmp_path, name, set_name, extra):
    st = settings(tmp_path, scratch=extra)
    sm = seams(tmp_path, pid_alive=lambda pid: pid == 4242)
    d = scratch_dir(st.workspace, name)
    marker(d)
    ok, reason = evaluate(cand(d, set_name), st, NOW, sm)
    assert not ok and reason == "marker pid alive" and d.exists()


@pytest.mark.parametrize("pid_alive", ["absent", "raises"])
def test_an_unprovable_marker_pid_keeps(tmp_path, pid_alive):
    st = settings(tmp_path)
    sm = seams(tmp_path, pid_alive=pid_alive)
    d = scratch_dir(st.workspace)
    marker(d)
    ok, reason = evaluate(cand(d), st, NOW, sm)
    assert not ok and reason == "marker pid alive" and d.exists()


def test_an_idle_dir_answers_the_same_every_time_and_writes_nothing(tmp_path):
    """Default config: no retry counter, and the gate keeps no state."""
    st, sm = settings(tmp_path), seams(tmp_path)
    d = scratch_dir(st.workspace)
    answers = {evaluate(cand(d), st, NOW, sm) for _ in range(8)}
    assert answers == {(True, "all proofs pass")}
    assert not st.state_dir.exists()


def _nested(d, days=10):
    """`d/a/b/c/held.txt`, below the recent-write scan, with every mtime old."""
    deep = d / "a" / "b" / "c"
    deep.mkdir(parents=True)
    held = deep / "held.txt"
    held.write_text("x", encoding="utf-8")
    t = (NOW - timedelta(days=days)).timestamp()
    for p in [held, deep, deep.parent, deep.parent.parent, d]:
        os.utime(p, (t, t))
    return held


windows_only = pytest.mark.windows_only(reason="share locks are Windows-only")


@windows_only
def test_an_open_file_keeps_for_as_long_as_it_is_held(tmp_path):
    st, sm = settings(tmp_path), seams(tmp_path)
    d = scratch_dir(st.workspace)
    with open(_nested(d), "rb"):
        for _ in range(8):                  # past the old six-retry ledger
            assert evaluate(cand(d), st, NOW, sm) == (False, "busy")
    assert evaluate(cand(d), st, NOW, sm)[0] and d.exists()


@windows_only
@pytest.mark.parametrize("sub", [".", "a/b/c"])
def test_a_process_cwd_inside_keeps(tmp_path, monkeypatch, sub):
    st, sm = settings(tmp_path), seams(tmp_path)
    d = scratch_dir(st.workspace)
    _nested(d)
    monkeypatch.chdir(d / sub)
    assert evaluate(cand(d), st, NOW, sm) == (False, "busy")
    monkeypatch.chdir(tmp_path)
    assert evaluate(cand(d), st, NOW, sm)[0]


@windows_only
def test_a_read_only_file_is_not_busy(tmp_path):
    """Git object files are read-only; that is not a holder."""
    st, sm = settings(tmp_path), seams(tmp_path)
    d = scratch_dir(st.workspace)
    os.chmod(d / "junk.txt", stat.S_IREAD)
    try:
        assert evaluate(cand(d), st, NOW, sm) == (True, "all proofs pass")
    finally:
        os.chmod(d / "junk.txt", stat.S_IREAD | stat.S_IWRITE)


@windows_only
def test_the_busy_test_never_follows_a_junction(tmp_path):
    import _winapi
    d, outside = tmp_path / "d", tmp_path / "outside"
    d.mkdir()
    outside.mkdir()
    (outside / "held.txt").write_text("x", encoding="utf-8")
    _winapi.CreateJunction(str(outside), str(d / "j"))
    with open(outside / "held.txt", "rb"):
        assert busy_reason(d) is None
        assert busy_reason(outside) == "busy"


@windows_only
def test_an_unanswerable_busy_probe_keeps(tmp_path, monkeypatch):
    st, sm = settings(tmp_path), seams(tmp_path)
    d = scratch_dir(st.workspace)
    monkeypatch.setattr(paths, "_open_error", lambda p: 5)      # access denied
    assert evaluate(cand(d), st, NOW, sm) == (False, "busy probe unreadable")


def test_a_recent_write_keeps(tmp_path):
    st, sm = settings(tmp_path), seams(tmp_path)
    d = scratch_dir(st.workspace)
    sub = d / "sub"
    sub.mkdir()
    (sub / "f.txt").write_text("x", encoding="utf-8")
    fresh = (NOW - timedelta(seconds=60)).timestamp()    # grandchild, 60s ago
    os.utime(sub / "f.txt", (fresh, fresh))
    os.utime(sub, ((NOW - timedelta(days=10)).timestamp(),) * 2)
    ok, reason = evaluate(cand(d), st, NOW, sm)
    assert not ok and reason == "recent write" and d.exists()


# --- proof 4: unclaimed -------------------------------------------------------


@pytest.mark.parametrize("status", ["In progress", "Approved", "Review"])
def test_an_open_row_keeps(tmp_path, status):
    st, sm = settings(tmp_path), seams(tmp_path)
    directive_row(tmp_path, status=status)
    d = scratch_dir(sm.worktrees_root(), "Repo--thing-directive")
    ok, reason = evaluate(cand(d), st, NOW, sm)
    assert not ok and reason == f"row {status}" and d.exists()


def test_an_ambiguous_row_keeps(tmp_path):
    st, sm = settings(tmp_path), seams(tmp_path)
    directive_row(tmp_path)
    directive_row(tmp_path, filename="Thing-Directive.md")   # same normalised slug
    d = scratch_dir(sm.worktrees_root(), "Repo--thing-directive")
    ok, reason = evaluate(cand(d), st, NOW, sm)
    assert not ok and reason.startswith("row ambiguous") and d.exists()


# --- proof 5: git -------------------------------------------------------------


def test_a_dirty_git_dir_is_kept(tmp_path):
    st = settings(tmp_path)
    sm = seams(tmp_path, git=FakeGit(status=(0, "## x...origin/x\n M f.py\n")))
    d = scratch_dir(st.workspace, "Repo--thing-directive", git_dir=True)
    ok, reason = evaluate(cand(d), st, NOW, sm)
    assert not ok and reason == "dirty" and d.exists()


def test_an_unpushed_head_is_kept(tmp_path):
    st = settings(tmp_path)
    sm = seams(tmp_path, git=FakeGit(branches=(0, "")))
    d = scratch_dir(st.workspace, "Repo--thing-directive", git_dir=True)
    ok, reason = evaluate(cand(d), st, NOW, sm)
    assert not ok and reason == "unpushed (HEAD on no remote)" and d.exists()


def test_an_unreadable_git_dir_is_kept(tmp_path):
    st = settings(tmp_path)
    sm = seams(tmp_path, git=FakeGit(status=(128, "fatal")))
    d = scratch_dir(st.workspace, "Repo--thing-directive", git_dir=True)
    ok, reason = evaluate(cand(d), st, NOW, sm)
    assert not ok and reason == "git unreadable" and d.exists()


def test_an_ignored_nonjunk_file_is_kept(tmp_path):
    st = settings(tmp_path)
    sm = seams(tmp_path, git=FakeGit(status=(0, "## x...origin/x\n!! data\n")))
    d = scratch_dir(st.workspace, "Repo--thing-directive", git_dir=True)
    ok, reason = evaluate(cand(d), st, NOW, sm)
    assert not ok and reason == "ignored file (data)" and d.exists()


# --- proof 6: age -------------------------------------------------------------


def test_a_too_young_dir_is_kept(tmp_path):
    st, sm = settings(tmp_path), seams(tmp_path)
    d = scratch_dir(st.workspace, days=0)
    t = (NOW - timedelta(hours=1)).timestamp()           # past recent-write, < 3d
    for p in [d, *d.iterdir()]:
        os.utime(p, (t, t))
    ok, reason = evaluate(cand(d), st, NOW, sm)
    assert not ok and "too young" in reason and d.exists()


# --- never_paths / is_never ----------------------------------------------------


def test_never_paths_and_is_never_cover_the_four_protected_paths(tmp_path):
    st, sm = settings(tmp_path), seams(tmp_path, repos=["Repo"])
    never = never_paths(st, sm)
    assert st.state_dir in never and st.workspace in never
    assert st.workspace / "Repo" in never and config.REPO_ROOT in never
    assert is_never(st.state_dir, st, sm)
    assert is_never(st.workspace, st, sm)
    assert is_never(st.workspace / "Repo", st, sm)
    assert is_never(config.REPO_ROOT, st, sm)
    assert is_never(st.state_dir / "janitor", st, sm)      # a descendant too
    assert not is_never(st.workspace / "scratch-x", st, sm)


# --- review fixes: fail closed ----------------------------------------------------


def _raising_repos():
    raise OSError("repos table unreadable")


def test_a_raising_repos_seam_keeps_and_is_never(tmp_path):
    st, sm = settings(tmp_path), seams(tmp_path)
    sm.repos = _raising_repos
    d = scratch_dir(st.workspace)
    ok, reason = evaluate(cand(d), st, NOW, sm)
    assert not ok and reason == "repos lookup failed" and d.exists()
    assert is_never(d, st, sm)                       # fail closed, not "no repos"
    assert is_never(st.workspace / "Repo", st, sm)
    with pytest.raises(gate.ReposUnavailable):
        never_paths(st, sm)


@pytest.mark.parametrize("repos", [(), None])
def test_an_empty_or_absent_repos_seam_keeps(tmp_path, repos):
    st, sm = settings(tmp_path), seams(tmp_path, repos=())
    if repos is None:
        del sm.repos
    d = scratch_dir(st.workspace)
    ok, reason = evaluate(cand(d), st, NOW, sm)
    assert not ok and reason.startswith("repos lookup") and d.exists()
    assert is_never(d, st, sm)


BS = chr(92)                                  # a backslash, spelled unambiguously
EXT, DEV = BS * 2 + "?" + BS, BS * 2 + "." + BS      # the \\?\ and \\.\ prefixes


@pytest.mark.windows_only(reason="the extended prefix is Windows-only")
def test_extended_length_spellings_of_never_paths_are_never(tmp_path):
    st, sm = settings(tmp_path), seams(tmp_path, repos=["Repo"])
    live = st.workspace / "Repo"
    live.mkdir()
    for p in (live, live / "sub", st.state_dir, st.state_dir / "janitor",
              st.workspace):
        assert is_never(EXT + str(p), st, sm), p
    ok, reason = evaluate(cand(EXT + str(live)), st, NOW, sm)
    assert not ok and reason == "never path" and live.exists()
    assert is_never(DEV + str(live), st, sm)               # device path: unprovable
    assert not is_never(EXT + str(st.workspace / "scratch-x"), st, sm)


def test_the_unc_extended_prefix_maps_to_a_plain_unc_path():
    from agentflow_loop.janitor_scratch_paths import _strip_prefix
    unc = EXT + "UNC" + BS + "host" + BS + "share"
    assert _strip_prefix(unc) == BS * 2 + "host" + BS + "share"
    assert _strip_prefix(EXT + "C:" + BS + "x") == "C:" + BS + "x"
    assert _strip_prefix(DEV + "C:" + BS + "x") is None
    assert _strip_prefix("C:" + BS + "x") == "C:" + BS + "x"


def _short_name(path):
    """The 8.3 spelling of an existing path, or None when the volume has none."""
    if os.name != "nt":
        return None
    import ctypes
    buf = ctypes.create_unicode_buffer(1024)
    n = ctypes.windll.kernel32.GetShortPathNameW(str(path), buf, 1024)
    short = buf.value if 0 < n < 1024 else None
    return short if short and short.lower() != str(path).lower() else None


@pytest.mark.windows_only(reason="8.3 short names are a Windows volume feature")
def test_an_8_3_short_name_cannot_dodge_the_verify_ownership_rule(tmp_path):
    st, sm = settings(tmp_path), seams(tmp_path)
    d = scratch_dir(st.workspace, "agentflow-verify-abcdef0123")
    short = _short_name(d)
    if short is None:
        pytest.skip("this filesystem has no 8.3 short names")
    assert Path(short).name.lower() != d.name.lower()          # really the short form
    ok, reason = evaluate(cand(Path(short)), st, NOW, sm)
    assert not ok and reason == "owned by verify_dirs" and d.exists()


def test_an_empty_old_dir_is_reapable_not_a_gate_error(tmp_path):
    st, sm = settings(tmp_path), seams(tmp_path)
    d = st.workspace / "empty-scratch"
    d.mkdir()
    t = (NOW - timedelta(days=10)).timestamp()
    os.utime(d, (t, t))
    ok, reason = evaluate(cand(d), st, NOW, sm)
    assert ok and "gate error" not in reason and d.exists()
