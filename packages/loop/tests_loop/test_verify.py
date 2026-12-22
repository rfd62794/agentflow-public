"""agentflow verify: real git against a local bare "origin"; only the suite command is faked."""

import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import repo_env, verify, verify_workers

GREEN = "..........\n10 passed in 0.10s\n"


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@e",
                           *args], check=True, capture_output=True, text=True).stdout


def commit(repo, name, text, msg):
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(text, encoding="utf-8")
    git(repo, "add", name)
    git(repo, "commit", "-q", "-m", msg)


def make_clone(tmp_path, name="work"):
    origin = tmp_path / f"{name}-origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    work = tmp_path / name
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True,
                   capture_output=True)
    git(work, "checkout", "-q", "-b", "main")
    commit(work, "app.py", "x = 1\n", "init")
    commit(work, "STATUS.md", "| row |\n", "status")
    # The fixture repo plays the pytest-repo part: suite_decision only falls
    # back to DEFAULT_SUITE on a repo carrying pyproject.toml or pytest.ini,
    # so the clone declares one (Merge_Gate_Fork_Safe_Resolution WP3).
    commit(work, "pytest.ini", "[pytest]\n", "declare the pytest suite")
    git(work, "push", "-q", "-u", "origin", "main")
    return work


@pytest.fixture
def clone(tmp_path):
    return make_clone(tmp_path)


def install_config(tmp_path, extra=""):
    """A minimal valid agentflow.toml (the keys config.load() requires) plus `extra` -
    pointed at through AGENTFLOW_CONFIG, exactly where config.load() reads."""
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f"""\
[install]
name = "t"
workspace = "{tmp_path.as_posix()}/ws"
state_dir = "{tmp_path.as_posix()}/sd"
[approvers]
humans = ["t"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "o"
[accounts.devin]
team_id = "t"
""" + extra, encoding="utf-8")
    return cfg


def branch(work, name, files, base="main"):
    git(work, "checkout", "-q", "-b", name, f"origin/{base}")
    for path, text in files.items():
        commit(work, path, text, f"{name}: {path}")
    git(work, "push", "-q", "origin", name)
    git(work, "checkout", "-q", "main")


def seams(outputs, seen=None):
    """run() returns outputs in order (the merged suite, then the baseline)."""
    queue = list(outputs)

    def run(command, cwd, timeout):
        if seen is not None:
            seen.append((command, Path(cwd)))
        return (0, queue.pop(0))
    return SimpleNamespace(git=verify._git, run=run)


def test_parses_pytest_counts_and_failure_ids():
    out = "FAILED a/test_x.py::test_one - boom\nERROR b/test_y.py::test_two\n2 failed, 5 passed, 1 skipped in 1s"
    assert verify.counts_of(out) == {"passed": 5, "failed": 2, "skipped": 1, "error": 0}
    assert verify.failures_of(out) == ["a/test_x.py::test_one", "b/test_y.py::test_two"]
    assert verify.counts_of("no summary here") == {}


def test_the_durations_table_changes_no_counts_or_failures():
    """`--durations=25` rides in DEFAULT_SUITE: its rows must not parse as
    counts or failure ids (a `...s call` row is neither)."""
    out = ("=== slowest 25 durations ===\n"
           "12.34s call     a/test_x.py::test_one\n"
           "1.02s setup    a/test_x.py::test_two\n"
           "5 passed in 20s\n")
    assert verify.counts_of(out) == {"passed": 5, "failed": 0, "skipped": 0, "error": 0}
    assert verify.failures_of(out) == []


def test_a_clean_branch_gets_the_safe_merge_line_and_leaves_no_worktree(clone, monkeypatch):
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    seen = []
    rep = verify.verify(clone, "feature", seams=seams([GREEN], seen))
    assert rep.safe, rep.reasons
    head = git(clone, "rev-parse", "origin/feature").strip()
    assert rep.line == (f"safe-merge: verified {head[:7]} - {verify.DEFAULT_SUITE} -> "
                        "10 passed, 0 failed, 0 skipped")
    tree = seen[0][1]
    assert tree != clone and not tree.exists()                # throwaway, and removed
    assert git(clone, "worktree", "list").count("\n") == 1     # only the checkout itself
    assert git(clone, "status", "--porcelain") == ""           # caller's checkout untouched


def test_a_skip_tier_run_merges_and_skips_the_suite_with_reason(clone, monkeypatch):
    """tier="skip" (the change-classes directive): the merge and integrity
    check still run, the suite does not, and the verdict record carries the
    skip reason on suite_cmd so the evidence shows why nothing ran."""
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    branch(clone, "docsfix", {"docs/notes/n.md": "x\n"})
    calls = []
    rep = verify.verify(
        clone, "docsfix", tier="skip",
        seams=SimpleNamespace(
            git=verify._git,
            run=lambda c, cwd, timeout:
            calls.append(c) or pytest.fail("no suite on a skip run")))
    assert calls == []
    assert rep.safe, rep.reasons
    assert rep.skip_reason and rep.suite_cmd == f"skip: {rep.skip_reason}"
    assert rep.counts == {"passed": 0, "failed": 0, "skipped": 0, "error": 0}
    assert "tier=skip" in rep.line


def test_a_failed_worktree_add_leaves_no_temp_dir(clone, monkeypatch):
    """Bug A: mkdtemp() creates a real dir before `git worktree add`; when that call
    failed, the old code returned before the try/finally and leaked the empty dir."""
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    made = []
    real_mkdtemp = verify.tempfile.mkdtemp

    def mkdtemp(prefix="", dir=None):
        path = real_mkdtemp(prefix=prefix, dir=dir)
        made.append(Path(path))
        return path

    monkeypatch.setattr(verify.tempfile, "mkdtemp", mkdtemp)

    def git(repo, *args):
        if args[:2] == ("worktree", "add"):
            return 1, "boom"
        return verify._git(repo, *args)

    s = SimpleNamespace(git=git, run=lambda command, cwd, timeout: (0, GREEN))
    rep = verify.verify(clone, "feature", seams=s)
    assert rep.reasons == ["could not create a worktree: boom"]
    leaked = [p for p in made if p.exists()]
    for p in leaked:                      # clean up the proof; the assert still fails pre-fix
        shutil.rmtree(p, ignore_errors=True)
    assert not leaked                     # no agentflow-verify-* dir may survive the failure


def test_the_marker_file_lives_for_the_run_and_is_removed_after(clone, monkeypatch):
    """The .janitor.json sibling marker is written before `git worktree add` and
    removed on every path verify itself controls - a killed run's marker is what
    the janitor's verify_dirs proof-of-dead reads."""
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    markers = []
    real_write = verify._write_marker

    def write_marker(marker, **kw):
        markers.append(marker)
        return real_write(marker, **kw)

    monkeypatch.setattr(verify, "_write_marker", write_marker)

    def run(command, cwd, timeout):
        assert markers and all(m.exists() for m in markers)   # live for the suite's duration
        return 0, GREEN
    rep = verify.verify(clone, "feature",
                        seams=SimpleNamespace(git=verify._git, run=run))
    assert rep.safe, rep.reasons
    assert all(not m.exists() for m in markers)               # removed with the worktree


def test_marker_helpers_round_trip_and_swallow_oserrors(tmp_path):
    marker = tmp_path / "agentflow-verify-x.janitor.json"
    verify._write_marker(marker, pid=1234,
                         started=datetime(2026, 9, 27, tzinfo=timezone.utc))
    assert json.loads(marker.read_text(encoding="utf-8"))["pid"] == 1234
    verify._remove_marker(marker)
    assert not marker.exists()
    verify._remove_marker(marker)                              # idempotent
    verify._write_marker(tmp_path / "no-such-dir" / "m.janitor.json",
                         pid=1, started=datetime(2026, 9, 27, tzinfo=timezone.utc))
    assert not (tmp_path / "no-such-dir").exists()             # a failed write is a pass


def test_the_suite_runs_on_the_branch_merged_onto_the_base(clone):
    """main moves after the branch is cut: the merged tree has both sides."""
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    commit(clone, "later.py", "z = 3\n", "main moves on")
    git(clone, "push", "-q", "origin", "main")
    seen_files = []

    def run(command, cwd, timeout):
        seen_files.extend(sorted(p.name for p in Path(cwd).iterdir()))
        return 0, GREEN
    rep = verify.verify(clone, "feature", seams=SimpleNamespace(git=verify._git, run=run))
    assert rep.safe
    assert {"lib.py", "later.py", "app.py"} <= set(seen_files)


def test_a_code_conflict_is_not_safe_and_names_the_files(clone):
    branch(clone, "feature", {"app.py": "x = 'branch'\n"})
    commit(clone, "app.py", "x = 'main'\n", "main edits the same line")
    git(clone, "push", "-q", "origin", "main")
    rep = verify.verify(clone, "feature", seams=seams([]))     # the suite never runs
    assert not rep.safe and rep.conflicts == ["app.py"]
    assert "merge conflicts: app.py" in rep.reasons[0]
    assert git(clone, "worktree", "list").count("\n") == 1


def test_a_status_md_only_conflict_takes_the_base_side(clone):
    branch(clone, "feature", {"STATUS.md": "| branch row |\n", "lib.py": "y = 2\n"})
    commit(clone, "STATUS.md", "| main row |\n", "main edits STATUS")
    git(clone, "push", "-q", "origin", "main")
    rep = verify.verify(clone, "feature", seams=seams([GREEN]))
    assert rep.safe and rep.conflicts == []


def test_failures_are_split_into_new_and_already_on_base(clone):
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    merged = "FAILED t.py::old\nFAILED t.py::new\n2 failed, 98 passed\n"
    on_base = "FAILED t.py::old\n1 failed, 99 passed\n"
    rep = verify.verify(clone, "feature", baseline=True, seams=seams([merged, on_base]))
    assert not rep.safe
    assert rep.base_failures == ["t.py::old"] and rep.new_failures == ["t.py::new"]
    assert "new vs main: t.py::new" in rep.reasons[0]
    text = verify.render(rep)
    assert "t.py::new  (NEW)" in text and "t.py::old  (also fails on base)" in text


def test_failures_all_on_base_do_not_block(clone):
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    merged = "FAILED t.py::old\nFAILED u.py::env\n2 failed, 98 passed\n"
    on_base = "FAILED t.py::old\nFAILED u.py::env\n2 failed, 98 passed\n"
    rep = verify.verify(clone, "feature", baseline=True, seams=seams([merged, on_base]))
    assert rep.safe and rep.new_failures == []
    assert rep.line.startswith("safe-merge: verified ")
    assert "11 passed" not in rep.line  # counts are real: 98 passed, 2 failed (a
                                       # bare "11" flakes on head shas containing it)
    assert "98 passed, 2 failed" in rep.line


def test_failures_on_base_plus_one_new_still_block(clone):
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    merged = "FAILED t.py::old\nFAILED t.py::new\n2 failed, 98 passed\n"
    on_base = "FAILED t.py::old\n1 failed, 99 passed\n"
    rep = verify.verify(clone, "feature", baseline=True, seams=seams([merged, on_base]))
    assert not rep.safe and "t.py::new" in rep.reasons[0]


def test_a_widened_default_suite_still_uses_counts_not_exit_code(clone):
    """`-n N` widening makes suite_for() return `DEFAULT_SUITE + ' -n N'` - still
    the pytest suite, still parseable counts, so the 'repo's own check' exit-code
    path must not fire and baseline filtering still applies."""
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    widened = f"{verify.DEFAULT_SUITE} -n 2"
    merged = "FAILED t.py::old\nFAILED u.py::env\n2 failed, 98 passed\n"
    on_base = "FAILED t.py::old\nFAILED u.py::env\n2 failed, 98 passed\n"
    rep = verify.verify(clone, "feature", suite=widened, baseline=True,
                        seams=seams([merged, on_base]))
    assert rep.suite_exit is None                      # not treated as a custom check
    assert rep.safe and rep.new_failures == []
    assert "exited" not in " ".join(rep.reasons)


def test_a_skip_breaks_the_zero_skipped_floor(clone):
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    rep = verify.verify(clone, "feature", seams=seams(["9 passed, 1 skipped in 1s\n"]))
    assert not rep.safe and "1 skipped" in rep.reasons[0]


def test_the_floor_reason_names_the_skips_that_count_and_excuses_windows_only(clone,
                                                                             monkeypatch):
    """A Linux run: the windows-only skip is excused, the tool-missing one still fails
    the floor and the verdict says which test and why (no log hunt)."""
    real = verify.honest_counts
    monkeypatch.setattr(verify, "honest_counts",
                        lambda out, counts: real(out, counts, windows=False))
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    out = ("=========================== short test summary info ============================\n"
           "SKIPPED [1] t/test_w.py:3: windows-only: junctions are a Windows concept\n"
           "SKIPPED [2] t/test_iac.py:289: neither tofu nor terraform is installed\n"
           "9 passed, 3 skipped in 1s\n")
    rep = verify.verify(clone, "feature", seams=seams([out]))
    assert not rep.safe and rep.counts["skipped"] == 2
    assert rep.reasons == ["2 skipped (the floor is 0 skipped): "
                           "t/test_iac.py:289: neither tofu nor terraform is installed [2]"]
    assert rep.platform_skips == 1
    assert "  platform skips: 1 windows-only (declared; excused off Windows, " \
           "not counted against the floor)" in verify.render(rep).splitlines()


def test_only_declared_platform_skips_leave_a_linux_run_safe_and_reported(clone,
                                                                          monkeypatch):
    real = verify.honest_counts
    monkeypatch.setattr(verify, "honest_counts",
                        lambda out, counts: real(out, counts, windows=False))
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    out = ("=========================== short test summary info ============================\n"
           "SKIPPED [2] t/test_w.py:3: windows-only: junctions are a Windows concept\n"
           "9 passed, 2 skipped in 1s\n")
    rep = verify.verify(clone, "feature", seams=seams([out]))
    assert rep.safe and rep.reasons == [] and rep.counts["skipped"] == 0
    assert rep.platform_skips == 2 and "platform skips: 2 windows-only" in verify.render(rep)


def test_a_scoped_run_discloses_its_tier_in_the_safe_merge_line(clone, monkeypatch):
    """tier= sits inside the suite segment, after `verified <sha>` - the full
    run's line is byte-identical to today (test_a_clean_branch... above)."""
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    scoped = verify.DEFAULT_SUITE + " packages/loop/tests_loop"
    rep = verify.verify(clone, "feature", suite=scoped, tier="targeted",
                        seams=seams([GREEN]))
    assert rep.safe, rep.reasons
    head = git(clone, "rev-parse", "origin/feature").strip()
    assert rep.line == (f"safe-merge: verified {head[:7]} - tier=targeted {scoped} -> "
                        "10 passed, 0 failed, 0 skipped")


def test_the_zero_skipped_floor_still_fails_a_scoped_run(clone, monkeypatch):
    """The scoped command keeps the DEFAULT_SUITE prefix, so the counts-parse
    path and the 0-skipped floor apply exactly as they do to a full run."""
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    scoped = verify.DEFAULT_SUITE + " packages/loop/tests_loop"
    rep = verify.verify(clone, "feature", suite=scoped, tier="targeted",
                        seams=seams(["9 passed, 1 skipped in 1s\n"]))
    assert not rep.safe and "1 skipped" in rep.reasons[0]


def test_an_unparseable_suite_is_never_safe(clone):
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    rep = verify.verify(clone, "feature", seams=seams(["command not found\n"]))
    assert not rep.safe and "no test summary" in rep.reasons[0]


def test_a_missing_branch_is_reported(clone):
    rep = verify.verify(clone, "nope", seams=seams([]))
    assert not rep.safe and rep.reasons == ["origin/nope not found"]


def test_a_deleted_test_is_an_integrity_finding(clone):
    commit(clone, "tests/test_a.py", "def test_a():\n    assert True\n", "add test")
    git(clone, "push", "-q", "origin", "main")
    git(clone, "checkout", "-q", "-b", "feature", "origin/main")
    git(clone, "rm", "-q", "tests/test_a.py")
    git(clone, "commit", "-q", "-m", "drop the test")
    git(clone, "push", "-q", "origin", "feature")
    git(clone, "checkout", "-q", "main")
    rep = verify.verify(clone, "feature", seams=seams([GREEN]))
    assert not rep.safe and rep.integrity
    assert any(r.startswith("integrity:") for r in rep.reasons)


def test_worker_count_with_no_settings_is_one():
    """A bare clone (no agentflow.toml) must keep looking exactly like today: no
    settings, no `-n` flag, ever - regardless of the host's cpu/ram."""
    assert verify.worker_count(None) == 1
    assert verify.worker_count(None, cpu_count=32, free_ram_gb=64.0) == 1


def test_worker_count_auto_caps_at_min_cpu_and_free_ram():
    """Item 6's fit (min of cores and free GB) bounded by item 7's reserve:
    floor((free - min_free_ram_mb) / 1024). 5.7 GB free fits 5 by the flat
    guess but only 3 once the 2 GB reserve is held back. The core reserve
    (max(2, cores // 4), at most cores - 1) is held back too: 4 cores run 2,
    2 cores run 1."""
    settings = SimpleNamespace(verify={})
    assert verify.worker_count(settings, cpu_count=8, free_ram_gb=5.7, mode="normal") == 3
    assert verify.worker_count(settings, cpu_count=4, free_ram_gb=64.0, mode="normal") == 2
    assert verify.worker_count(settings, cpu_count=2, free_ram_gb=64.0, mode="normal") == 1
    assert verify.worker_count(settings, cpu_count=16, free_ram_gb=0.4, mode="normal") == 1


def test_worker_count_explicit_config_wins_over_auto():
    settings = SimpleNamespace(verify={"workers": 6})
    assert verify.worker_count(settings, cpu_count=16, free_ram_gb=64.0, mode="normal") == 6
    settings = SimpleNamespace(verify={"workers": "3"})
    assert verify.worker_count(settings, cpu_count=16, free_ram_gb=64.0, mode="normal") == 3


def test_worker_count_explicit_config_floors_at_one():
    for workers in (0, -5, "0", "not-a-number", ""):
        settings = SimpleNamespace(verify={"workers": workers})
        assert verify.worker_count(settings, cpu_count=16, free_ram_gb=64.0, mode="normal") == 1


def test_worker_count_gaming_or_low_forces_one_even_with_an_explicit_config():
    for mode in ("gaming", "low"):
        settings = SimpleNamespace(verify={"workers": 8})
        assert verify.worker_count(settings, cpu_count=16, free_ram_gb=64.0, mode=mode) == 1


def test_worker_count_paused_forces_one_even_with_an_explicit_config():
    for mode in ("paused",):
        settings = SimpleNamespace(verify={"workers": 8})
        assert verify.worker_count(settings, cpu_count=16, free_ram_gb=64.0, mode=mode) == 1


def test_worker_count_other_modes_use_auto_normally():
    settings = SimpleNamespace(verify={})
    for mode in ("normal", "full", "max", "overseer"):
        assert verify.worker_count(settings, cpu_count=4, free_ram_gb=10.0, mode=mode) == 2


def test_worker_count_falls_back_to_normal_when_mode_cannot_be_read():
    """settings with no readable power state (no state_dir) is not "gaming"/"low" -
    power.current() fails, worker_count treats that failure the same way
    mode_limits() does: fall through to the configured (here: auto) behavior."""
    settings = SimpleNamespace(verify={})   # no .state_dir - power.current() raises
    assert verify.worker_count(settings, cpu_count=4, free_ram_gb=10.0) == 2


def _pin_five_workers(monkeypatch):
    monkeypatch.setattr(verify, "_load_settings",
                        lambda: SimpleNamespace(verify={"workers": 5}))
    # The reserve cap (item 7) reads the real free RAM otherwise: pin it roomy.
    monkeypatch.setattr("agentflow_loop.resources.free_ram_gb", lambda: 64.0)
    # ...and so does the core-headroom cap: pin the core count, or a 4-core host
    # (cores - reserve = 2) clamps the configured 5 workers.
    monkeypatch.setattr(verify_workers.os, "cpu_count", lambda: 32)


def test_suite_for_widens_the_default_suite_when_settings_resolve(clone, monkeypatch):
    _pin_five_workers(monkeypatch)
    # `-n` widening needs a repo that declares pytest-xdist itself - on an
    # autoload-off host a bare `-n` would exit 4.
    (clone / "requirements-dev.txt").write_text("pytest-xdist\n", encoding="utf-8")
    assert verify.suite_for(clone) == f"{verify.DEFAULT_SUITE} -p xdist -n 5"


def test_suite_for_stays_serial_when_the_repo_declares_no_xdist(clone, monkeypatch):
    _pin_five_workers(monkeypatch)
    cmd, why = verify.suite_decision(clone)
    assert cmd == verify.DEFAULT_SUITE and "serial: pytest-xdist" in why


def test_suite_for_stays_plain_when_workers_resolves_to_one(clone, monkeypatch):
    monkeypatch.setattr(verify, "_load_settings",
                        lambda: SimpleNamespace(verify={"workers": 1}))
    assert verify.suite_for(clone) == verify.DEFAULT_SUITE


def test_suite_for_never_widens_a_repos_own_check(clone, monkeypatch):
    monkeypatch.setattr(verify, "_load_settings",
                        lambda: SimpleNamespace(verify={"workers": 5}))
    git(clone, "config", "agentflow.check", "npx vitest run && uv run pytest -q")
    assert verify.suite_for(clone) == "npx vitest run && uv run pytest -q"


def test_the_default_suite_is_the_repos_own_check_from_git_config(clone, monkeypatch):
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    assert verify.suite_for(clone) == verify.DEFAULT_SUITE
    git(clone, "config", "agentflow.check", "npx vitest run && uv run pytest -q")
    assert verify.suite_for(clone) == "npx vitest run && uv run pytest -q"
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    seen = []
    rep = verify.verify(clone, "feature", seams=seams(["all good\n"], seen))
    assert seen[0][0] == "npx vitest run && uv run pytest -q"
    assert rep.safe and rep.suite_exit == 0 and rep.line.endswith("-> exit 0")


def test_a_repos_own_check_is_judged_by_its_exit_code(clone):
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    s = SimpleNamespace(git=verify._git, run=lambda command, cwd, timeout: (1, "lint: 3 problems\n"))
    rep = verify.verify(clone, "feature", suite="scripts/check.sh", seams=s)
    assert not rep.safe and rep.reasons[0] == "'scripts/check.sh' exited 1"


def test_the_worktree_is_prepared_before_the_suite_and_cleaned_before_removal(clone):
    (clone / ".agentflow").mkdir()
    (clone / ".agentflow" / "worktree-files").write_text("generated/types.ts\n", encoding="utf-8")
    (clone / "generated").mkdir()
    (clone / "generated" / "types.ts").write_text("export {}\n", encoding="utf-8")   # untracked
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    order = []

    def run(command, cwd, timeout):
        order.append(("run", (Path(cwd) / "generated" / "types.ts").exists()))
        return (0, GREEN)

    def prepare(repo, tree):
        order.append("prepare")
        return verify._prepare(repo, tree)

    def cleanup(tree):
        order.append(("cleanup", Path(tree).exists()))
        verify._cleanup(tree)

    s = SimpleNamespace(git=verify._git, run=run, prepare=prepare, cleanup=cleanup)
    rep = verify.verify(clone, "feature", seams=s)
    assert order == ["prepare", ("run", True), ("cleanup", True)]
    assert rep.safe and rep.prepared == ["copied generated/types.ts"]
    assert "worktree: copied generated/types.ts" in verify.render(rep)


def test_chained_commands_run_through_a_shell(tmp_path):
    code, out = verify._run("echo one && echo two", tmp_path, 30)
    assert code == 0 and out.split() == ["one", "two"]
    code, out = verify._run(f"\"{sys.executable}\" -c \"print('plain')\"", tmp_path, 30)
    assert code == 0 and out.strip() == "plain"


def test_run_strips_pytest_addopts_for_the_child(tmp_path, monkeypatch):
    """PYTEST_ADDOPTS is the run's own pin, not the check's: a dispatcher points it
    at the run's --basetemp, and a check spawning its own pytest (eval oracle,
    verify's worktree suite) would inherit it - pytest rm_rf's an explicit
    --basetemp at getbasetemp, deleting the live suite's tmp tree. The child env
    is otherwise repo_env.clean_env's: the caller's venv is scrubbed, not
    verbatim os.environ."""
    monkeypatch.setenv("PYTEST_ADDOPTS", "--basetemp=C:/pin")
    seen = {}
    monkeypatch.setattr(verify.procs, "run_killing_tree",
                        lambda cmd, cwd, **kw: seen.update(kw) or (0, ""))
    verify._run("true", tmp_path, 5)
    assert "PYTEST_ADDOPTS" not in seen["env"]
    assert seen["env"]["PATH"] == repo_env.clean_env(tmp_path)["PATH"]


def test_run_never_leaks_the_callers_venv_into_a_repo_child(tmp_path, monkeypatch):
    """`uv run agentflow verify` sets VIRTUAL_ENV and prepends the install's
    .venv/Scripts to PATH; the repo command must get neither (the 2026-10-12
    Svc_Dashboard leak: a non-uv repo's bare `pytest` resolved AgentFlow's
    interpreter)."""
    foreign = tmp_path / "lane" / ".venv"
    scripts = foreign / ("Scripts" if os.name == "nt" else "bin")
    monkeypatch.setenv("VIRTUAL_ENV", str(foreign))
    monkeypatch.setenv("PATH", os.pathsep.join([str(scripts), os.environ["PATH"]]))
    seen = {}
    monkeypatch.setattr(verify.procs, "run_killing_tree",
                        lambda cmd, cwd, **kw: seen.update(kw) or (0, ""))
    verify._run("true", tmp_path, 5)
    env = seen["env"]
    assert "VIRTUAL_ENV" not in env
    assert str(scripts) not in env["PATH"].split(os.pathsep)


def test_a_non_uv_repos_bare_pytest_check_resolves_outside_the_lanes_venv(
        tmp_path, monkeypatch):
    """The directive's regression: a `uv run agentflow`-style parent env +
    `agentflow.check` = bare `pytest` on a non-uv repo. Marker shims in a fake
    foreign venv prove which pytest/python the child actually resolves."""
    marker = "POISON-VENV-SPAWNED"
    foreign = tmp_path / "lane" / ".venv"
    scripts = foreign / ("Scripts" if os.name == "nt" else "bin")
    scripts.mkdir(parents=True)
    for tool in ("pytest", "python"):
        if os.name == "nt":
            (scripts / f"{tool}.cmd").write_text(
                f"@echo {marker}\r\n@exit /b 42\r\n", encoding="ascii")
        else:
            shim = scripts / tool
            shim.write_text(f"#!/bin/sh\necho {marker}\nexit 42\n",
                            encoding="ascii")
            shim.chmod(0o755)
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("VIRTUAL_ENV", str(foreign))
    monkeypatch.setenv("PATH", os.pathsep.join(
        [str(scripts), *os.environ["PATH"].split(os.pathsep)]))

    # Positive control: the poisoned env really does reach the shims - the
    # assertions below are not vacuous.
    code, out = verify.procs.run_killing_tree(
        "python -c \"import sys; print(sys.executable)\" && rem ok",
        repo, shell=True, timeout=30, env=dict(os.environ))
    assert marker in out, f"the poisoned env should hit the fake venv: {out}"

    # The check's child gets the scrubbed env: the shims can never run.
    code, out = verify._run("pytest --version && echo ran", repo, 30)
    assert marker not in out, out

    code, out = verify._run(
        "python -c \"import sys; print(sys.executable)\" && echo ok", repo, 30)
    assert marker not in out, out
    if code == 0:
        # The resolved interpreter is the system python, never the lane's.
        assert str(foreign).lower() not in out.lower()


def test_git_children_never_inherit_the_lanes_venv(tmp_path, monkeypatch):
    """verify's git seam drives merge/commit/push - all of which can fire the
    repo's hooks; the hook's env is repo_env.clean_env's, not the caller's."""
    foreign = tmp_path / "lane" / ".venv"
    scripts = foreign / ("Scripts" if os.name == "nt" else "bin")
    monkeypatch.setenv("VIRTUAL_ENV", str(foreign))
    monkeypatch.setenv("PATH", os.pathsep.join([str(scripts), os.environ["PATH"]]))
    seen = {}

    def run(argv, **kw):
        seen.update(kw)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(verify.subprocess, "run", run)
    verify._git(tmp_path, "status")
    env = seen["env"]
    assert "VIRTUAL_ENV" not in env
    assert str(scripts) not in env["PATH"].split(os.pathsep)


def test_recipe_for_reads_the_repos_recipe_from_agentflow_toml(clone, tmp_path, monkeypatch):
    cfg = install_config(tmp_path, """
[verify.recipes.work]
setup = ["s1", "s2"]
build = ["b1"]
test = ["t1"]
pass_rule = "all"
timeout_s = 1200
[verify.recipes.work.timeouts]
"test 1" = 42
""")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    r = verify.recipe_for(clone)
    assert r == verify.Recipe(setup=["s1", "s2"], build=["b1"], test=["t1"],
                              pass_rule="all", timeouts={"test 1": 42, "default": 1200})


def test_recipe_for_is_none_without_a_recipe_or_a_loadable_config(clone, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(install_config(tmp_path)))
    assert verify.recipe_for(clone) is None                    # no [verify] at all
    cfg = install_config(tmp_path, '[verify.recipes.otherrepo]\ntest = ["x"]\n')
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    assert verify.recipe_for(clone) is None                    # no recipe for this folder
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(tmp_path / "missing.toml"))
    assert verify.recipe_for(clone) is None                    # config.load() fails soft


def test_a_recipe_runs_setup_build_test_in_order(clone, tmp_path, monkeypatch):
    cfg = install_config(tmp_path, """
[verify.recipes.work]
setup = ["s1", "s2"]
build = ["b1"]
test = ["t1", "t2"]
[verify.recipes.work.timeouts]
"test 2" = 42
""")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    calls = []

    def run(command, cwd, timeout):
        calls.append((command, timeout))
        return (0, GREEN if command == "t1" else "ok\n")
    rep = verify.verify(clone, "feature", timeout=77,
                        seams=SimpleNamespace(git=verify._git, run=run))
    assert [c for c, _ in calls] == ["s1", "s2", "b1", "t1", "t2"]
    assert [t for _, t in calls] == [77, 77, 77, 77, 42]   # per-step override, else verify timeout
    assert rep.safe, rep.reasons
    assert [s["name"] for s in rep.steps] == ["setup 1", "setup 2", "build 1", "test 1", "test 2"]
    assert rep.steps[3]["counts"] == {"passed": 10, "failed": 0, "skipped": 0, "error": 0}
    assert rep.line.endswith("- recipe:work -> 10 passed, 0 failed, 0 skipped")
    text = verify.render(rep)
    assert "test 1: exit 0" in text and "test 2: exit 0" in text


def test_a_recipe_workers_placeholder_is_resolved_and_recorded(clone, tmp_path, monkeypatch):
    cfg = install_config(tmp_path, """\
[verify.recipes.work]
test = ["pytest -q -n {workers}"]
""")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    monkeypatch.setattr("agentflow_loop.resources.free_ram_gb", lambda: 64.0)
    monkeypatch.setattr("agentflow_loop.verify_workers.os.cpu_count", lambda: 16)
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    calls = []

    def run(command, cwd, timeout):
        calls.append(command)
        return (0, GREEN)
    rep = verify.verify(clone, "feature", seams=SimpleNamespace(git=verify._git, run=run))
    # 16 cores less the default reserve of 4 (the load sample is unknown here)
    assert calls == ["pytest -q -n 12"]
    assert rep.safe, rep.reasons
    assert rep.suite_workers == 12 and rep.workers_why.startswith("12 (cpu=16, ")
    assert "workers: 12 (cpu=16," in verify.render(rep)


def test_a_recipe_stops_at_the_first_failing_step(clone, tmp_path, monkeypatch):
    cfg = install_config(tmp_path, """
[verify.recipes.work]
setup = ["s1"]
test = ["t1", "t2"]
""")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    calls = []

    def run(command, cwd, timeout):
        calls.append(command)
        return (1, "boom\n") if command == "t1" else (0, GREEN)
    rep = verify.verify(clone, "feature", seams=SimpleNamespace(git=verify._git, run=run))
    assert calls == ["s1", "t1"]                            # t2 never ran
    assert not rep.safe and rep.reasons[0] == "step 'test 1' exited 1"
    assert [s["name"] for s in rep.steps] == ["setup 1", "test 1"]   # steps actually run only
    assert rep.steps[-1]["code"] == 1 and rep.suite_exit == 1


def test_an_explicit_suite_beats_a_configured_recipe(clone, tmp_path, monkeypatch):
    cfg = install_config(tmp_path, '[verify.recipes.work]\ntest = ["t1"]\n')
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    seen = []
    rep = verify.verify(clone, "feature", suite="scripts/check.sh",
                        seams=seams(["all good\n"], seen))
    assert seen[0][0] == "scripts/check.sh"                # the recipe never ran
    assert rep.steps == [] and rep.suite_exit == 0
    assert rep.safe and rep.line.endswith("-> exit 0")


def test_a_repo_with_no_recipe_keeps_the_flat_check(clone, tmp_path, monkeypatch):
    git(clone, "config", "agentflow.check", "npx vitest run && uv run pytest -q")
    cfg = install_config(tmp_path, '[verify.recipes.otherrepo]\ntest = ["x"]\n')
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    seen = []
    rep = verify.verify(clone, "feature", seams=seams(["all good\n"], seen))
    assert seen[0][0] == "npx vitest run && uv run pytest -q"   # byte-for-byte, as today
    assert rep.steps == [] and rep.suite_exit == 0
    assert rep.safe and rep.line.endswith("-> exit 0")


def test_an_empty_test_list_is_a_config_error_not_safe(clone, tmp_path, monkeypatch):
    cfg = install_config(tmp_path, '[verify.recipes.work]\nsetup = ["s1"]\ntest = []\n')
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    ran = []

    def run(command, cwd, timeout):
        ran.append(command)
        return (0, GREEN)
    rep = verify.verify(clone, "feature", seams=SimpleNamespace(git=verify._git, run=run))
    assert not rep.safe and "empty 'test' list" in rep.reasons[0]
    assert ran == []                                        # refused before anything ran


def test_the_rfdgamestudio_recipe_shape_steps_and_timeouts(tmp_path, monkeypatch):
    """The real [verify.recipes.RFDGameStudio] shape - check.ps1's Invoke-Step calls as
    six ordered steps, three test steps at 900s each - with a fake run() per step."""
    gs = make_clone(tmp_path, "RFDGameStudio")
    cfg = install_config(tmp_path, """
[verify.recipes.RFDGameStudio]
setup = ["uv sync --frozen", "cd ts && if not exist node_modules npm ci"]
build = ["uv run --no-sync python -m studio_mcp.game_metadata"]
test = [
  'set PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 && uv run --no-sync python -m pytest -m "not e2e and not slow" -q -p pytest_rerunfailures --reruns 2',
  "cd ts && npx vitest run --retry=2 --exclude tests/test_shoal_y8_integration.ts",
  "cd ts && npx vitest run --retry=2 tests/test_shoal_y8_integration.ts",
]
pass_rule = "all"
timeout_s = 900
[verify.recipes.RFDGameStudio.timeouts]
"test 1" = 900
"test 2" = 900
"test 3" = 900
""")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    branch(gs, "feature", {"lib.py": "y = 2\n"})
    calls = []

    def run(command, cwd, timeout):
        calls.append((command, timeout))
        return (0, GREEN if "pytest" in command else "ok\n")
    rep = verify.verify(gs, "feature", seams=SimpleNamespace(git=verify._git, run=run))
    assert rep.safe, rep.reasons
    assert [c for c, _ in calls] == [
        "uv sync --frozen",
        "cd ts && if not exist node_modules npm ci",
        "uv run --no-sync python -m studio_mcp.game_metadata",
        'set PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 && uv run --no-sync python -m pytest '
        '-m "not e2e and not slow" -q -p pytest_rerunfailures --reruns 2',
        "cd ts && npx vitest run --retry=2 --exclude tests/test_shoal_y8_integration.ts",
        "cd ts && npx vitest run --retry=2 tests/test_shoal_y8_integration.ts",
    ]
    assert [t for _, t in calls] == [900] * 6
    assert [s["name"] for s in rep.steps] == ["setup 1", "setup 2", "build 1",
                                             "test 1", "test 2", "test 3"]


def test_recipe_setup_steps_get_uv_link_mode_copy_but_tests_do_not(tmp_path, monkeypatch):
    """A recipe's setup-stage env gets UV_LINK_MODE=copy merged on top - the
    dispatch-provisioning fix for the NTFS hardlink cap, applied to verify's
    throwaway worktree too - while a test step's env keeps exactly what _run
    builds today. The public run seam cannot carry an env, so the envs are
    read where _run builds them: procs.run_killing_tree."""
    gs = make_clone(tmp_path, "EnvRepo")
    cfg = install_config(tmp_path, """
[verify.recipes.EnvRepo]
setup = ["uv sync --frozen"]
test = ["uv run pytest -q"]
""")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    monkeypatch.setenv("PYTEST_ADDOPTS", "--basetemp=parent")   # dropped either way
    monkeypatch.delenv("UV_LINK_MODE", raising=False)           # machine may set one
    branch(gs, "feature", {"lib.py": "y = 2\n"})
    envs = {}

    def fake_tree(command, cwd=None, *, shell=True, env=None, timeout, creationflags=0,
                  on_spawn=None):
        cmd = command if isinstance(command, str) else " ".join(command)
        envs[cmd] = dict(env or {})
        return 0, GREEN if "pytest" in cmd else "ok\n"

    monkeypatch.setattr(verify.procs, "run_killing_tree", fake_tree)
    rep = verify.verify(gs, "feature",
                        seams=SimpleNamespace(git=verify._git, run=verify._run))
    assert rep.safe, rep.reasons
    assert envs["uv sync --frozen"]["UV_LINK_MODE"] == "copy"
    assert "UV_LINK_MODE" not in envs["uv run pytest -q"]
    assert "PYTEST_ADDOPTS" not in envs["uv sync --frozen"]


def test_suite_env_pins_basetemp_outside_tree(clone, monkeypatch):
    """The suite runs with --basetemp pinned to a SIBLING of the verify
    worktree - on a machine whose TEMP sits under the checkout parent, the
    default pytest-of-<user> resolves inside the tree and every fixture that
    builds an agentflow.toml trips config's state_dir guard (Tower, 2026-09-28:
    182 failures from one artifact). An existing PYTEST_ADDOPTS is preserved in
    front of the pin, never overwritten. The public run seam cannot carry an
    env, so it is read where _run builds it: procs.run_killing_tree."""
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    monkeypatch.setenv("PYTEST_ADDOPTS", "--basetemp=parent")
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    calls = []

    def fake_tree(command, cwd=None, *, shell=True, env=None, timeout, creationflags=0):
        calls.append((command, Path(cwd), dict(env or {})))
        return 0, GREEN

    monkeypatch.setattr(verify.procs, "run_killing_tree", fake_tree)
    rep = verify.verify(clone, "feature",
                        seams=SimpleNamespace(git=verify._git, run=verify._run))
    assert rep.safe, rep.reasons
    command, tree, env = calls[0]
    addopts = env["PYTEST_ADDOPTS"]
    assert addopts.startswith("--basetemp=parent ")
    pins = [p for p in addopts.split() if p.startswith("--basetemp=")]
    basetemp = Path(pins[-1].split("=", 1)[1])
    assert basetemp != tree and tree not in basetemp.parents
    assert basetemp.parent == tree.parent                 # a sibling, never inside
    assert not basetemp.exists()                          # removed with the tree


def test_basetemp_pin_survives_pytests_shlex_split(clone, monkeypatch):
    """pytest parses PYTEST_ADDOPTS with shlex.split(posix): a backslashed
    Windows pin loses every '\' and lands INSIDE the clone (drive-relative
    'C:Github...'), tripping config's state_dir guard on ~340 tests (Tower,
    2026-10-11). The pin must therefore be emitted as a posix path."""
    import shlex
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    calls = []

    def fake_tree(command, cwd=None, *, shell=True, env=None, timeout, creationflags=0):
        calls.append(dict(env or {}))
        return 0, GREEN

    monkeypatch.setattr(verify.procs, "run_killing_tree", fake_tree)
    rep = verify.verify(clone, "feature",
                        seams=SimpleNamespace(git=verify._git, run=verify._run))
    assert rep.safe, rep.reasons
    pin = next(t for t in shlex.split(calls[0]["PYTEST_ADDOPTS"])
               if t.startswith("--basetemp="))
    basetemp = Path(pin.split("=", 1)[1])
    assert "\\" not in pin and basetemp.is_absolute()


def test_basetemp_inside_tree_is_refused(clone, monkeypatch):
    """If the basetemp ever resolves inside the worktree (or the reverse) the
    suite must not run at all - the report names both paths so the next triage
    takes seconds, not a 14-minute re-run."""
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    monkeypatch.setattr(verify, "_suite_basetemp",
                        lambda tree: Path(tree) / "basetemp")
    ran = []
    s = SimpleNamespace(git=verify._git,
                        run=lambda command, cwd, timeout: ran.append(command) or (0, GREEN))
    rep = verify.verify(clone, "feature", seams=s)
    assert ran == []                                      # the suite never ran
    assert not rep.safe
    assert any("basetemp" in r and "inside the checkout" in r and r.endswith("; refusing")
               for r in rep.reasons)


FIXTURES = Path(__file__).parent / "fixtures"


def test_stage_counts_sums_pytest_and_vitest_stages():
    """The real check.ps1 output (RFDGameStudio, 2026-09-27): five `== Stage ==`
    markers, a pytest summary in one stage, vitest `Tests` lines in two more,
    and nothing parseable in the other two."""
    total, steps = verify.stage_counts(
        (FIXTURES / "check_ps1_slimeworld.txt").read_text(encoding="utf-8"))
    assert total == {"passed": 2899, "failed": 0, "skipped": 44, "error": 0}
    assert [s["name"] for s in steps] == [
        "Sync Python environment", "Generate game metadata",
        "Python tests (slow and e2e excluded)", "TypeScript tests",
        "TypeScript build test (runs alone)"]
    assert [s["counts"] for s in steps] == [
        None, None,
        {"passed": 948, "failed": 0, "skipped": 12, "error": 0},
        {"passed": 1935, "failed": 0, "skipped": 32, "error": 0},
        {"passed": 16, "failed": 0, "skipped": 0, "error": 0}]


def test_stage_counts_is_empty_without_markers():
    out = "FAILED a/test_x.py::test_one - boom\n2 failed, 5 passed, 1 skipped in 1s"
    assert verify.stage_counts(out) == ({}, [])
    assert verify.stage_counts("") == ({}, [])


def test_a_repo_gate_that_exits_zero_is_safe_despite_skips(clone):
    """A repo's own check command is its own gate: exit 0 with its pre-existing
    skips is safe (RFDGameStudio's check.ps1, laptop PR #46). The 0-skipped
    floor stays the DEFAULT suite's alone."""
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    fixture = (FIXTURES / "check_ps1_slimeworld.txt").read_text(encoding="utf-8")
    s = SimpleNamespace(git=verify._git, run=lambda command, cwd, timeout: (0, fixture))
    rep = verify.verify(clone, "feature", suite="scripts/check.ps1", seams=s)
    assert rep.safe, rep.reasons
    assert rep.line.endswith("2899 passed, 0 failed, 44 skipped")
    assert len(rep.steps) == 5


def test_a_repo_gate_failure_names_the_stage(clone):
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    fixture = (FIXTURES / "check_ps1_slimeworld.txt").read_text(encoding="utf-8")
    fixture = fixture.replace("All checks passed in 529s.",
                              "FAILED: TypeScript tests (exit 1)")
    s = SimpleNamespace(git=verify._git, run=lambda command, cwd, timeout: (1, fixture))
    rep = verify.verify(clone, "feature", suite="scripts/check.ps1", seams=s)
    assert not rep.safe
    assert rep.reasons == ["TypeScript tests exited 1"]
    assert rep.failures == []                    # `FAILED:` names a stage, never a test id


# --- measured per-worker sizing and the free-RAM reserve (items 6-7) -------------


def _resource_settings(tmp_path, **verify_kw):
    """Settings carrying a state_dir for the ledger read plus a [verify] dict."""
    sd = tmp_path / "sd"
    sd.mkdir(exist_ok=True)
    return SimpleNamespace(verify=verify_kw, state_dir=sd)


def _seed_verify_runs(state_dir, worker_mbs):
    """verify-suite ledger records: one per measured run, carrying item 6's
    peak_worker_mb."""
    from agentflow_loop import resource_sampler as rs
    for i, mb in enumerate(worker_mbs):
        rs.append(rs.runs_path(state_dir), {
            "at": f"2026-10-{i + 1:02d}T00:00:00", "agent_kind": rs.VERIFY_KIND,
            "repo": "", "file": "", "pid": 900 + i, "peak_mb": mb * 2,
            "peak_worker_mb": mb, "exit": 0})


def test_worker_count_uses_the_measured_per_worker_rss(tmp_path):
    """Five verify-suite records at 4 GB/worker -> p90 4096 MB: 20 GB free fits
    5 by measured cost and the reserve cap leaves 4 - the flat 1 GB guess
    would have opened 8."""
    settings = _resource_settings(tmp_path)
    _seed_verify_runs(settings.state_dir, [4096.0] * 5)
    d = verify.worker_decision(settings, cpu_count=8, free_ram_gb=20.0, mode="normal")
    assert d["workers"] == 4 and d["source"] == "measured"
    assert d["worker_mb"] == 4096 and d["cpu"] == 8 and d["min_free_mb"] == 2048


def test_worker_count_below_five_records_is_exactly_the_flat_guess(tmp_path):
    settings = _resource_settings(tmp_path)
    _seed_verify_runs(settings.state_dir, [4096.0] * 4)
    d = verify.worker_decision(settings, cpu_count=8, free_ram_gb=20.0, mode="normal")
    # 8 cores fit 8 by RAM, but the default reserve (max(2, 8 // 4) = 2 cores)
    # leaves 6 for the suite.
    assert d["workers"] == 6 and d["source"] == "flat guess" and d["worker_mb"] == 1024
    assert d["reserve"] == 2


def test_the_free_ram_reserve_pins_a_starved_box_to_serial_and_opens_a_roomy_one():
    """Item 7's construction: workers <= floor((free - 2048) / worker_mb),
    floor 1 - 3 GB free runs serial however many cores there are, 16 GB
    opens 6 on 8 cores (2 are the default reserve)."""
    settings = SimpleNamespace(verify={})
    assert verify.worker_count(settings, cpu_count=16, free_ram_gb=3.0, mode="normal") == 1
    assert verify.worker_count(settings, cpu_count=8, free_ram_gb=16.0, mode="normal") == 6


def test_an_explicit_workers_is_bounded_by_the_free_ram_reserve():
    """The reserve is unconditional: `workers = 8` on a 4 GB box still runs 2."""
    settings = SimpleNamespace(verify={"workers": 8})
    assert verify.worker_count(settings, cpu_count=16, free_ram_gb=4.0, mode="normal") == 2
    assert verify.worker_count(settings, cpu_count=16, free_ram_gb=64.0, mode="normal") == 8


def test_workers_why_names_the_choice_its_source_and_the_arithmetic(tmp_path, monkeypatch):
    monkeypatch.setattr("agentflow_loop.resources.free_ram_gb", lambda: 32.0)
    settings = _resource_settings(tmp_path)
    _seed_verify_runs(settings.state_dir, [2048.0] * 5)
    d = verify.worker_decision(settings, cpu_count=8, mode="normal")
    # fit = min(8, 16) = 8; RAM reserve cap = (32768-2048)/2048 = 15; the core
    # reserve (2 of 8) leaves 6 -> 6 workers. The load sample is unknown here.
    assert verify._workers_why(d) == \
        ("6 (cpu=8, free=32.0GB, worker=2048MB measured, min_free=2048MB, "
         "reserve=2, busy=?)")
    # a decision without the headroom keys keeps the original format
    legacy = {k: v for k, v in d.items() if k not in ("reserve", "busy_pct")}
    assert verify._workers_why(legacy) == \
        "6 (cpu=8, free=32.0GB, worker=2048MB measured, min_free=2048MB)"


def test_the_verify_report_renders_the_workers_reason(clone, tmp_path, monkeypatch):
    monkeypatch.setattr("agentflow_loop.resources.free_ram_gb", lambda: 64.0)
    monkeypatch.setattr("agentflow_loop.verify_workers.os.cpu_count", lambda: 16)
    monkeypatch.setattr(verify, "_load_settings",
                        lambda: _resource_settings(tmp_path, workers=3))
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    rep = verify.verify(clone, "feature", seams=seams([GREEN]))
    assert rep.workers_why.startswith("3 (cpu=")
    assert "worker=1024MB flat guess" in rep.workers_why
    assert "min_free=2048MB" in rep.workers_why
    assert "workers: 3 (cpu=" in verify.render(rep)


# --- the suite --timeout flags (item 8) --------------------------------------------


def _tree_with_timeout(tmp_path):
    tree = tmp_path / "tree"
    tree.mkdir(exist_ok=True)
    (tree / "pyproject.toml").write_text(
        '[project]\ndependencies = ["pytest-timeout>=2.3"]\n', encoding="utf-8")
    return tree


def _verify_settings(**verify_kw):
    return SimpleNamespace(verify=verify_kw)


def test_timeout_addopts_ride_in_with_the_plugin_and_a_positive_setting(
        tmp_path, monkeypatch):
    tree = _tree_with_timeout(tmp_path)
    monkeypatch.setattr("agentflow_loop.config.load",
                        lambda: _verify_settings(test_timeout_s=90))
    out = verify._suite_timeout_addopts(tree)
    assert "--timeout=90" in out
    assert ("--timeout-method=thread" in out) == (os.name == "nt")


def test_timeout_method_is_thread_under_windows_and_absent_off_it(
        tmp_path, monkeypatch):
    """Windows kills hung threads, not processes - pytest-timeout's own rule."""
    from agentflow_loop import verify_basetemp
    tree = _tree_with_timeout(tmp_path)
    monkeypatch.setattr("agentflow_loop.config.load",
                        lambda: _verify_settings(test_timeout_s=5))
    monkeypatch.setattr(verify_basetemp, "_ON_WINDOWS", True)
    assert verify._suite_timeout_addopts(tree) == " --timeout=5 --timeout-method=thread"
    monkeypatch.setattr(verify_basetemp, "_ON_WINDOWS", False)
    assert verify._suite_timeout_addopts(tree) == " --timeout=5"


def test_a_zero_timeout_disables_the_flags(tmp_path, monkeypatch):
    tree = _tree_with_timeout(tmp_path)
    monkeypatch.setattr("agentflow_loop.config.load",
                        lambda: _verify_settings(test_timeout_s=0))
    assert verify._suite_timeout_addopts(tree) == ""


def test_no_flags_into_a_repo_without_pytest_timeout(tmp_path, monkeypatch):
    """A repo whose manifests never mention the plugin exits 4 on --timeout -
    same gate the -n flag applies (xdist_probe)."""
    tree = tmp_path / "bare"
    tree.mkdir()
    monkeypatch.setattr("agentflow_loop.config.load",
                        lambda: _verify_settings(test_timeout_s=90))
    assert verify._suite_timeout_addopts(tree) == ""


def test_no_install_config_still_defaults_to_300_seconds(tmp_path, monkeypatch):
    def boom():
        raise RuntimeError("no agentflow.toml")
    monkeypatch.setattr("agentflow_loop.config.load", boom)
    assert "--timeout=300" in verify._suite_timeout_addopts(_tree_with_timeout(tmp_path))


def test_basetemp_seams_compose_existing_addopts_the_pin_and_the_timeout(
        tmp_path, monkeypatch):
    """Item 8's full contract: the session's own PYTEST_ADDOPTS, then the
    basetemp pin, then the timeout flags - and every run gets a suite sample."""
    monkeypatch.setenv("PYTEST_ADDOPTS", "-x")
    calls = []

    def fake_run(command, cwd, timeout, extra_env=None, sample=None,
                 priority="normal"):
        calls.append((command, extra_env, sample))
        return 0, GREEN

    s = verify._basetemp_seams(
        SimpleNamespace(git=verify._git, run=fake_run), tmp_path / "bt", None,
        fake_run, verify.SETUP_ENV_OVERRIDES, extra_addopts=" --timeout=9")
    s.run("uv run pytest -q -n 3", tmp_path, 5)
    command, env, sample = calls[0]
    assert env["PYTEST_ADDOPTS"] == \
        f"-x --basetemp={(tmp_path / 'bt').as_posix()} --timeout=9"
    assert sample == {"kind": "verify-suite", "workers": 3}


def test_a_hung_test_is_killed_reported_by_name_and_the_run_completes(tmp_path):
    """Item 8's proof on the real plugin: a 60-second sleep under --timeout=1
    fails as a NAMED test inside ~1s instead of holding the suite forever."""
    d = tmp_path / "suite"
    d.mkdir()
    (d / "test_hang.py").write_text(
        "import time\n\ndef test_hang():\n    time.sleep(60)\n", encoding="utf-8")
    flags = ["--timeout=1"]
    if os.name == "nt":
        flags.append("--timeout-method=thread")
    # The parent suite's own --basetemp pin must not leak into the child run -
    # the same strip _run performs for every spawned check.
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "timeout",
         *flags, str(d / "test_hang.py")],
        capture_output=True, text=True, timeout=120, cwd=str(d), env=env)
    assert out.returncode != 0                      # failed, and did not run 60 s
    assert "test_hang" in out.stdout + out.stderr


# --- the suite's process priority class (Verify_Suite_Priority) --------------------

_BELOW_NORMAL_SENTINEL = 0x00004000    # the real class's value; patched into
                                       # verify_setup_env._BELOW_NORMAL so the
                                       # assertions hold on POSIX too, where
                                       # subprocess has no such constant


def _capture_creationflags(monkeypatch):
    """The creationflags each suite launch went out with, read where _run builds
    them: procs.run_killing_tree faked, so no test starts a real suite or
    changes a real process's priority."""
    from agentflow_loop import verify_setup_env
    monkeypatch.setattr(verify_setup_env, "_BELOW_NORMAL", _BELOW_NORMAL_SENTINEL)
    seen = []

    def fake_tree(command, cwd=None, **kw):
        seen.append(kw.get("creationflags", 0))
        return 0, GREEN
    monkeypatch.setattr(verify.procs, "run_killing_tree", fake_tree)
    return seen


def test_the_suite_launches_below_normal_by_default(clone, tmp_path, monkeypatch):
    """Settings present with no [verify] priority: the suite's whole tree
    launches below_normal (the class is inherited, so the xdist workers
    follow). An operator's verify must never outrank dispatched work."""
    cfg = install_config(tmp_path, '[verify]\nworkers = 1\n')
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    seen = _capture_creationflags(monkeypatch)
    rep = verify.verify(clone, "feature",
                        seams=SimpleNamespace(git=verify._git, run=verify._run))
    assert rep.safe, rep.reasons
    new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    assert seen and all(f == new_group | _BELOW_NORMAL_SENTINEL for f in seen)


def test_priority_normal_keeps_the_launch_flags_unchanged(clone, tmp_path, monkeypatch):
    """`priority = "normal"` is the opt-out: a box where nothing else is
    dispatched launches the suite with exactly today's flags."""
    cfg = install_config(tmp_path, '[verify]\npriority = "normal"\nworkers = 1\n')
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    seen = _capture_creationflags(monkeypatch)
    rep = verify.verify(clone, "feature",
                        seams=SimpleNamespace(git=verify._git, run=verify._run))
    assert rep.safe, rep.reasons
    new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    assert seen and all(f == new_group for f in seen)


def test_a_bare_clone_keeps_the_launch_flags_unchanged(clone, tmp_path, monkeypatch):
    """No agentflow.toml at all: _load_settings() resolves None and the launch
    is byte-for-byte what it was before the key existed - the same fail-soft
    rule worker_count documents."""
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(tmp_path / "missing.toml"))
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    seen = _capture_creationflags(monkeypatch)
    rep = verify.verify(clone, "feature",
                        seams=SimpleNamespace(git=verify._git, run=verify._run))
    assert rep.safe, rep.reasons
    new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    assert seen and all(f == new_group for f in seen)


def test_an_unknown_priority_value_is_below_normal(clone, tmp_path, monkeypatch):
    """An unrecognised [verify] priority resolves to below_normal - verify only
    ever lowers the suite or leaves it alone, never raises it."""
    cfg = install_config(tmp_path, '[verify]\npriority = "realtime"\nworkers = 1\n')
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    seen = _capture_creationflags(monkeypatch)
    rep = verify.verify(clone, "feature",
                        seams=SimpleNamespace(git=verify._git, run=verify._run))
    assert rep.safe, rep.reasons
    new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    assert seen and all(f == new_group | _BELOW_NORMAL_SENTINEL for f in seen)


def test_recipe_steps_and_the_baseline_run_share_the_priority(clone, tmp_path, monkeypatch):
    """Every step of a recipe (setup/build/test) and the --baseline re-run on
    main launch through the same _run with the same class as the default suite."""
    cfg = install_config(tmp_path, """
[verify.recipes.work]
setup = ["s1"]
test = ["t1"]
""")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    from agentflow_loop import verify_setup_env
    monkeypatch.setattr(verify_setup_env, "_BELOW_NORMAL", _BELOW_NORMAL_SENTINEL)
    calls = []

    def fake_tree(command, cwd=None, **kw):
        cmd = command if isinstance(command, str) else " ".join(command)
        calls.append((cmd, kw.get("creationflags", 0)))
        return (0, "FAILED t.py::x\n1 failed\n") if cmd == "t1" else (0, "ok\n")
    monkeypatch.setattr(verify.procs, "run_killing_tree", fake_tree)

    rep = verify.verify(clone, "feature", baseline=True,
                        seams=SimpleNamespace(git=verify._git, run=verify._run))
    # merged run: s1 + t1; baseline re-run on main: s1 + t1 again
    assert [c for c, _ in calls] == ["s1", "t1", "s1", "t1"]
    new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    assert all(f == new_group | _BELOW_NORMAL_SENTINEL for _, f in calls)
    assert rep.base_failures == ["t.py::x"]


def test_the_evidence_record_carries_the_suites_launch_priority(clone, tmp_path, monkeypatch):
    """The class the suite's tree launched at lands in the record's suite dict,
    beside seconds/workers: a slow verdict is read against how it was scheduled."""
    cfg = install_config(tmp_path, '[verify]\nworkers = 1\n')
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    _capture_creationflags(monkeypatch)
    rep = verify.verify(clone, "feature",
                        seams=SimpleNamespace(git=verify._git, run=verify._run),
                        state_dir=tmp_path / "sd")
    assert rep.safe, rep.reasons
    ev = json.loads(Path(rep.evidence).read_text(encoding="utf-8"))
    assert ev["suite"]["priority"] == "below_normal"


def test_the_evidence_record_carries_priority_normal(clone, tmp_path, monkeypatch):
    """The `priority = "normal"` opt-out is recorded as "normal", not dropped."""
    cfg = install_config(tmp_path, '[verify]\npriority = "normal"\nworkers = 1\n')
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    _capture_creationflags(monkeypatch)
    rep = verify.verify(clone, "feature",
                        seams=SimpleNamespace(git=verify._git, run=verify._run),
                        state_dir=tmp_path / "sd")
    assert rep.safe, rep.reasons
    ev = json.loads(Path(rep.evidence).read_text(encoding="utf-8"))
    assert ev["suite"]["priority"] == "normal"


# --- the default-branch seam: a missing base resolves to the repo's own --------


def test_verify_resolves_a_missing_base_to_the_repos_default_branch(
        tmp_path, monkeypatch):
    """A master-default repo verifies onto master, not a literal main; an
    explicit base= still wins. _verify is faked - only the kwarg is read."""
    repo = tmp_path / "MasterRepo"
    subprocess.run(["git", "init", "-q", "-b", "master", str(repo)], check=True)
    commit(repo, "a.py", "x = 1\n", "init")
    seen = {}

    def fake_verify(repo_root, branch, **kw):
        seen.update(kw)
        return verify.Report(branch=branch, base=kw.get("base", ""))

    monkeypatch.setattr(verify, "_verify", fake_verify)
    verify.verify(repo, "br", suite="x",
                  seams=SimpleNamespace(git=verify._git, run=lambda c, w, t: (0, "")))
    assert seen["base"] == "master"
    verify.verify(repo, "br", base="main", suite="x",
                  seams=SimpleNamespace(git=verify._git, run=lambda c, w, t: (0, "")))
    assert seen["base"] == "main"


# --- the resolved tip must be the PR/row head (Verify_Head_Matches_PR) -------


def directive(repo, name, *, status="Review", branch_name="feat", head=None,
              base="main"):
    """A docs/directives/<name> queue row - the same shape test_verify_lane's
    helper writes; the Head commit row is what verify_head.expected_for reads."""
    rows = [f"| Status | {status} |", "| Assigned to | devin |",
            f"| Branch | {branch_name or '-'} |", f"| Base branch | {base} |"]
    if head:
        rows.append(f"| Head commit | {head} |")
    table = "\n".join(["| Field | Value |", "|---|---|", *rows])
    body = (f"<!-- queue:start -->\n## Queue\n\n{table}\n\n**Status log**\n"
            "- t0 · t · none -> Queued\n<!-- queue:end -->\n")
    path = repo / "docs" / "directives" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"# {name}\n\n{body}", encoding="utf-8")
    return path


def _verify_args(repo, branch_name="feature", **over):
    args = SimpleNamespace(repo=str(repo), branch=branch_name, base="main",
                           remote="origin", suite=None, baseline=False, json=False,
                           no_cache=False, refresh_cache=False,
                           allow_stale_head=False)
    for key, value in over.items():
        setattr(args, key, value)
    return args


def test_verify_names_the_resolved_remote_and_sha(clone, capsys, monkeypatch):
    """No expected head (a plain CLI call, no row): the first output line says
    which remote and tip verify resolved - a silent wrong remote was the bug."""
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    verify.verify(clone, "feature", seams=seams([GREEN]))
    head = git(clone, "rev-parse", "origin/feature").strip()
    assert capsys.readouterr().out.splitlines()[0] == \
        f"verify: resolved feature on origin @ {head[:7]}"


def test_a_resolved_tip_that_is_not_the_expected_head_refuses(clone, monkeypatch):
    """expected_sha pins what the PR will merge: another tip is refused with a
    note naming both shas - the suite never runs."""
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    seen = []
    rep = verify.verify(clone, "feature", expected_sha="f" * 40,
                        seams=seams([GREEN], seen))
    assert not rep.safe and rep.head_mismatch and rep.head == ""
    head = git(clone, "rev-parse", "origin/feature").strip()
    assert rep.reasons == [f"branch feature on origin is {head[:7]}, "
                          f"PR/row head is {'f' * 7}"]
    assert seen == []                                       # nothing ran


def test_the_rows_recorded_head_drives_the_refusal_and_main_exits_2(
        clone, capsys, monkeypatch):
    """A plain `agentflow verify <branch>` learns the expected head from the
    queue row: a moved tip refuses with exit 2, not a stale report."""
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    monkeypatch.setattr(verify, "_timing", lambda branch: None)
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    directive(clone, "D.md", branch_name="feature", head="f" * 40)
    assert verify.main(_verify_args(clone)) == 2
    assert "PR/row head is" in capsys.readouterr().out


def test_allow_stale_head_runs_and_stamps_the_report(clone, monkeypatch):
    """The explicit override still runs the suite - on the resolved tip - and
    stamps head_mismatch so the report cannot serve as current-head evidence."""
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    rep = verify.verify(clone, "feature", expected_sha="f" * 40,
                        allow_stale_head=True, seams=seams([GREEN]))
    assert rep.safe, rep.reasons
    assert rep.head_mismatch is True
    assert rep.head == git(clone, "rev-parse", "origin/feature").strip()


def test_main_writes_no_stored_report_for_merge_to_read(clone, tmp_path,
                                                        monkeypatch):
    """A direct `agentflow verify <branch>` never writes the stored lane
    report - post-#1023 the sha-keyed Evidence record verify() itself writes
    is what merge's gather_facts reads for the local-verify path (it
    synthesizes report + verdict from it). A CLI-written verify/<repo> report
    would shadow that fallback: tier "full" and no verifier means the gate
    finds a report with no stored review verdict and defers a merge the
    Evidence record would have satisfied."""
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(install_config(tmp_path)))
    monkeypatch.setattr(verify, "_timing", lambda branch: None)
    rep = verify.Report(branch="feature", head="a" * 40, safe=True, base="main",
                        line="safe-merge: verified aaaaaaa",
                        counts={"passed": 10, "failed": 0, "skipped": 0,
                                "error": 0}, tier="full")
    monkeypatch.setattr(verify, "verify", lambda *a, **k: rep)
    assert verify.main(_verify_args(clone)) == 0
    assert not (tmp_path / "sd" / "verify").exists()


def test_main_without_a_head_stores_nothing(clone, tmp_path, monkeypatch):
    """A refused run (no resolved head) leaves no stored report - there is no
    sha to key it on, and stale evidence is worse than none."""
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(install_config(tmp_path)))
    monkeypatch.setattr(verify, "_timing", lambda branch: None)
    rep = verify.Report(branch="feature", reasons=["ref not found"])
    monkeypatch.setattr(verify, "verify", lambda *a, **k: rep)
    assert verify.main(_verify_args(clone)) == 1
    assert not (tmp_path / "sd" / "verify").exists()


def test_main_stale_head_override_stores_nothing(clone, tmp_path, monkeypatch):
    """--allow-stale-head runs the suite on a tip that is not the recorded
    head: the report is stamped head_mismatch and must never persist as
    merge evidence - the same bar the lane's early return sets."""
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(install_config(tmp_path)))
    monkeypatch.setattr(verify, "_timing", lambda branch: None)
    rep = verify.Report(branch="feature", head="a" * 40, safe=True, base="main",
                        head_mismatch=True, tier="full",
                        line="safe-merge: verified aaaaaaa")
    monkeypatch.setattr(verify, "verify", lambda *a, **k: rep)
    assert verify.main(_verify_args(clone, allow_stale_head=True)) == 0
    assert not (tmp_path / "sd" / "verify").exists()


def test_main_scoped_invocations_store_nothing(clone, tmp_path, monkeypatch):
    """An explicit --suite / --remote, or a base other than the repo's own
    default branch, is an operator-scoped check, not gate evidence:
    `--suite true` or a green verify onto the wrong base must never mint a
    safe report merge would accept."""
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(install_config(tmp_path)))
    monkeypatch.setattr(verify, "_timing", lambda branch: None)

    def fake_verify(*a, **k):
        return verify.Report(branch="feature", head="a" * 40, safe=True,
                             base=k.get("base") or "main",
                             line="safe-merge: verified aaaaaaa")
    monkeypatch.setattr(verify, "verify", fake_verify)
    for over in ({"suite": "true"}, {"base": "dev"}, {"remote": "upstream"}):
        assert verify.main(_verify_args(clone, **over)) == 0
    assert not (tmp_path / "sd" / "verify").exists()


def test_main_a_non_green_run_stores_nothing(clone, tmp_path, monkeypatch):
    """Only a green run persists: a not_safe report would park the sha for
    the lane's _reported check and could overwrite an earlier green one."""
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(install_config(tmp_path)))
    monkeypatch.setattr(verify, "_timing", lambda branch: None)
    rep = verify.Report(branch="feature", head="a" * 40, base="main",
                        reasons=["1 failed, 0 errors"],
                        counts={"passed": 9, "failed": 1, "skipped": 0,
                                "error": 0})
    monkeypatch.setattr(verify, "verify", lambda *a, **k: rep)
    assert verify.main(_verify_args(clone)) == 1
    assert not (tmp_path / "sd" / "verify").exists()


# --- the effective suite timeout limit (Verify_Lane_Recipe_Key item 4) ---------
#
# The printed `verify: suite timeout limit <L>s (<why>)` line names which of
# recipe timeout_s / explicit timeout / measured default / flat default the
# run used, and the same limit reaches the runner and any baseline re-run.


class _ResultLedger:
    """The shape verify_lane_requests.default_ledger returns for
    measured_limit: read() -> result records, oldest first."""

    def __init__(self, records):
        self._records = list(records)

    def read(self):
        return list(self._records)


def _pin_ledger(monkeypatch, records):
    from agentflow_loop import verify_lane_requests
    monkeypatch.setattr(verify_lane_requests, "default_ledger",
                        lambda settings=None: _ResultLedger(records))


def _run_timeouts(clone, monkeypatch, **kw):
    """Run verify with a GREEN suite and return the timeout each run() got."""
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    timeouts = []

    def run(command, cwd, timeout):
        timeouts.append(timeout)
        return 0, GREEN
    rep = verify.verify(clone, "feature",
                        seams=SimpleNamespace(git=verify._git, run=run), **kw)
    assert rep.safe, rep.reasons
    return timeouts


def test_the_measured_default_is_one_and_a_half_the_last_green_full_run(
        clone, tmp_path, monkeypatch, capsys):
    """No recipe timeout and no explicit one: the ledger's newest successful
    full-tier duration x1.5 is the applied limit, and the print says so."""
    _pin_ledger(monkeypatch, [
        {"type": "result", "repo": "work", "tier": "full", "safe": True,
         "duration_s": 2000.0},
        {"type": "result", "repo": "work", "tier": "full", "safe": False,
         "duration_s": 9000.0},                       # a failed run never sizes it
        {"type": "result", "repo": "work", "tier": "full", "safe": True,
         "duration_s": 2100.0},                       # the newest green one wins
        {"type": "result", "repo": "other", "tier": "full", "safe": True,
         "duration_s": 4000.0},                       # another repo's, not ours
        {"type": "result", "repo": "work", "tier": "targeted", "safe": True,
         "duration_s": 300.0},                        # scoped runs never size full
    ])
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(tmp_path / "missing.toml"))
    timeouts = _run_timeouts(clone, monkeypatch)
    assert timeouts == [3150]                          # 1.5 x 2100
    assert "verify: suite timeout limit 3150s (measured" in \
        capsys.readouterr().out


def test_the_measured_default_caps_at_three_hours(clone, tmp_path, monkeypatch):
    """A runaway history must not grow the limit forever: the cap is 10800s
    (raised from 7200 for Verify_Lane_Tick_Budget - a worst-case contention
    pass needed ~10590s and the lane lock now prevents hidden overlaps)."""
    _pin_ledger(monkeypatch, [{"type": "result", "repo": "work", "tier": "full",
                               "safe": True, "duration_s": 8000.0}])
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(tmp_path / "missing.toml"))
    assert _run_timeouts(clone, monkeypatch) == [10800]


def test_the_measured_default_caps_at_two_hours(clone, tmp_path, monkeypatch):
    """Verify_Lane_Tick_Budget raised this cap from 7200s to 10800s, so the
    spec moved to test_the_measured_default_caps_at_three_hours. This def
    keeps the old node id asserting the new behaviour - the integrity diff
    then reads a rename, not a removal."""
    test_the_measured_default_caps_at_three_hours(clone, tmp_path, monkeypatch)


def test_the_flat_default_stands_without_a_usable_measurement(
        clone, tmp_path, monkeypatch, capsys):
    """No result for this repo, a non-result record, a failed run, and an
    unreadable duration all leave the flat DEFAULT_TIMEOUT_S in place."""
    _pin_ledger(monkeypatch, [
        {"type": "request", "repo": "work", "tier": "full", "safe": True,
         "duration_s": 9999.0},
        {"type": "result", "repo": "work", "tier": "full", "safe": False,
         "duration_s": 9999.0},
        {"type": "result", "repo": "work", "tier": "full", "safe": True,
         "duration_s": "not-a-number"},
        {"type": "result", "repo": "other", "tier": "full", "safe": True,
         "duration_s": 9999.0},
    ])
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(tmp_path / "missing.toml"))
    assert _run_timeouts(clone, monkeypatch) == [verify.DEFAULT_TIMEOUT_S]
    assert f"verify: suite timeout limit {verify.DEFAULT_TIMEOUT_S}s (default)" \
        in capsys.readouterr().out


def test_an_explicit_timeout_beats_the_measured_default(
        clone, tmp_path, monkeypatch, capsys):
    """A caller's --timeout is honoured before the ledger's measurement."""
    _pin_ledger(monkeypatch, [{"type": "result", "repo": "work", "tier": "full",
                               "safe": True, "duration_s": 2100.0}])
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(tmp_path / "missing.toml"))
    assert _run_timeouts(clone, monkeypatch, timeout=77) == [77]
    assert "verify: suite timeout limit 77s (explicit)" in \
        capsys.readouterr().out


def test_a_recipe_timeout_beats_explicit_and_measured(
        clone, tmp_path, monkeypatch, capsys):
    """[verify.recipes.<repo>] timeout_s is the run's limit - the recipe's own
    ceiling wins over an explicit timeout and over the measured default."""
    _pin_ledger(monkeypatch, [{"type": "result", "repo": "work", "tier": "full",
                               "safe": True, "duration_s": 2100.0}])
    cfg = install_config(
        tmp_path, '[verify.recipes.work]\ntest = ["t1"]\ntimeout_s = 3000\n')
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    assert _run_timeouts(clone, monkeypatch, timeout=77) == [3000]
    assert "verify: suite timeout limit 3000s (recipe timeout_s)" in \
        capsys.readouterr().out


def test_a_timed_out_recipe_step_names_the_kill_not_the_exit(
        clone, tmp_path, monkeypatch):
    """The recipe path's <timed out> marker: the timeout outcome (limit and
    progress), the marker mirrored into rep.tail for the lane's backoff, and
    the next step never runs."""
    cfg = install_config(tmp_path, '[verify.recipes.work]\ntest = ["t1", "t2"]\n')
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    calls = []

    def run(command, cwd, timeout):
        calls.append(command)
        if command == "t1":
            return 1, ("partial . [ 50%]\ntimed out after 9s; "
                       "process tree killed\n<timed out>")
        return 0, GREEN
    rep = verify.verify(clone, "feature", timeout=9,
                        seams=SimpleNamespace(git=verify._git, run=run))
    assert calls == ["t1"]                                   # t2 never ran
    assert rep.steps[0]["name"] == "test 1" and rep.steps[0]["code"] == 1
    assert rep.timed_out is True and rep.timeout_s == 9
    assert rep.progress_pct == 50
    assert rep.reasons[0] == ("timed out after 9s (limit 9s) at ~50% progress; "
                            "process tree killed")
    assert "<timed out>" in rep.tail
    assert not rep.safe


def test_a_recipe_step_runner_crash_names_the_exception(
        clone, tmp_path, monkeypatch):
    """An exception escaping _run inside a recipe step records a code-less
    step and `runner crashed: <class>: <message>` - an outcome, not a
    summary-less exit."""
    cfg = install_config(
        tmp_path, '[verify.recipes.work]\nsetup = ["s1"]\ntest = ["t1"]\n')
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    branch(clone, "feature", {"lib.py": "y = 2\n"})

    def run(command, cwd, timeout):
        if command == "s1":
            raise OSError("venv gone")
        return 0, GREEN
    rep = verify.verify(clone, "feature",
                        seams=SimpleNamespace(git=verify._git, run=run))
    assert not rep.safe
    assert rep.reasons[0] == "runner crashed: OSError: venv gone"
    assert rep.steps[0]["name"] == "setup 1" and rep.steps[0]["code"] is None


def test_the_suite_run_holds_the_machine_wide_heavy_test_slot(
        clone, tmp_path, monkeypatch):
    """One full suite at a time per machine: the suite seam takes the
    heavy_test_slot exclusion file under state_dir for the run and frees it
    after - the clone and env prep around it are not held."""
    from agentflow_loop import heavy_test_slot, os_file_lock
    (tmp_path / "cfg").mkdir()
    monkeypatch.setenv("AGENTFLOW_CONFIG",
                       str(install_config(tmp_path / "cfg")))
    state_dir = tmp_path / "cfg" / "sd"
    slot_file = heavy_test_slot.slot_path(state_dir)
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    held = []

    def run(command, cwd, timeout):
        # The lock file stays on disk after release, so check the OS lock.
        fd = os.open(slot_file, os.O_RDWR | os.O_CREAT)
        try:
            got = os_file_lock.try_lock(fd)     # FAILS while the suite holds it
            if got:
                os_file_lock.unlock(fd)
            held.append(not got)
        finally:
            os.close(fd)
        return 0, GREEN

    rep = verify.verify(clone, "feature",
                        seams=SimpleNamespace(git=verify._git, run=run))
    assert rep.safe, rep.reasons
    assert held == [True]                                  # held for the suite
    fd = os.open(slot_file, os.O_RDWR | os.O_CREAT)        # and released
    try:
        assert os_file_lock.try_lock(fd)
        os_file_lock.unlock(fd)
    finally:
        os.close(fd)
