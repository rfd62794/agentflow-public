"""Tests for venv_pool - the [janitor.venv_share] dependency-only pool.

Everything runs on tmp_path fixtures and injected build/run seams: no real uv,
no real venv, no real worktree. Junctions are real ones under tmp_path (the
mklink /J branch on Windows, os.symlink elsewhere) - creating one is the
mechanism under test, and needs no admin.
"""
import hashlib
import os
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from directive_queue_mcp import runner, venv_pool

PYPROJECT = '[project]\nname = "demo"\nversion = "1"\n'
LOCK = b"lock-content-1"


def _repo(tmp_path, lock=LOCK, pyproject=PYPROJECT, name="TestRepo"):
    """(repo_root, worktree) carrying the same uv.lock/pyproject - the default
    eligible pair: the worktree's manifests are identical to the base's."""
    root, wt = tmp_path / name, tmp_path / "wt-1"
    for d in (root, wt):
        d.mkdir(parents=True, exist_ok=True)
        (d / "uv.lock").write_bytes(lock)
        (d / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    return root, wt


def _cfg(**over):
    """An enabled [janitor.venv_share] shape for TestRepo."""
    return {"enabled": True, "repos": ["TestRepo"], **over}


def _pool_root(tmp_path):
    return tmp_path / "state" / venv_pool.POOL_DIR


def _built_pool(pool_root, repo_root, lock=LOCK):
    pool = pool_root / f"{repo_root.name}-{hashlib.sha256(lock).hexdigest()[:12]}"
    (pool / ".venv").mkdir(parents=True)
    (pool / "meta.json").write_text("{}")           # the ready marker
    return pool


def _fake_build(calls):
    """uv's half of the pool build: write the venv the env var names."""
    def build(cmd, cwd, timeout, env):
        calls.append((cmd, cwd, dict(env)))
        Path(env["UV_PROJECT_ENVIRONMENT"]).mkdir(parents=True)
        return 0, ""
    return build


# --- eligibility ---------------------------------------------------------


def test_share_returns_none_when_disabled(tmp_path):
    root, wt = _repo(tmp_path)
    got = venv_pool.share_venv(root, wt, ["uv sync --frozen"], build=_fake_build([]),
                               cfg=_cfg(enabled=False), pool_root=_pool_root(tmp_path))
    assert got is None


def test_share_returns_none_for_a_repo_not_listed(tmp_path):
    """An unlisted repo is not opted in: the decision is None and the private
    plan runs byte-for-byte, with no note at all."""
    root, wt = _repo(tmp_path)
    got = venv_pool.share_venv(root, wt, ["uv sync --frozen"], build=_fake_build([]),
                               cfg=_cfg(repos=["OtherRepo"]), pool_root=_pool_root(tmp_path))
    assert got is None


def test_ineligible_without_uv_lock(tmp_path):
    root, wt = _repo(tmp_path)
    (wt / "uv.lock").unlink()
    reason = venv_pool.ineligible_reason(root, wt, ["uv sync --frozen"])
    assert "uv.lock" in reason


def test_ineligible_for_a_uv_workspace(tmp_path):
    root, wt = _repo(tmp_path, pyproject=PYPROJECT + "[tool.uv.workspace]\nmembers = []\n")
    reason = venv_pool.ineligible_reason(root, wt, ["uv sync --frozen"])
    assert "workspace" in reason


def test_ineligible_for_a_path_or_editable_source(tmp_path):
    root, wt = _repo(
        tmp_path,
        pyproject=PYPROJECT + '[tool.uv.sources]\nfoo = {path = "../foo"}\n')
    reason = venv_pool.ineligible_reason(root, wt, ["uv sync --frozen"])
    assert "sources" in reason


def test_ineligible_when_the_branch_changes_the_lockfile(tmp_path):
    root, wt = _repo(tmp_path)
    (wt / "uv.lock").write_bytes(b"lock-content-2")
    reason = venv_pool.ineligible_reason(root, wt, ["uv sync --frozen"])
    assert "differs" in reason


def test_ineligible_when_the_branch_changes_pyproject(tmp_path):
    root, wt = _repo(tmp_path)
    (wt / "pyproject.toml").write_text(PYPROJECT + 'description = "x"\n', encoding="utf-8")
    reason = venv_pool.ineligible_reason(root, wt, ["uv sync --frozen"])
    assert "differs" in reason


def test_ineligible_for_a_non_default_setup_plan(tmp_path):
    """A bespoke [verify.recipes.<repo>] setup is not the default uv sync - the
    pool can never stand in for it."""
    root, wt = _repo(tmp_path)
    reason = venv_pool.ineligible_reason(root, wt, ["uv sync --frozen", "npm ci"])
    assert "plan" in reason


# --- link / build ---------------------------------------------------------


def test_eligible_worktree_links_an_existing_pool(tmp_path):
    root, wt = _repo(tmp_path)
    pool_root = _pool_root(tmp_path)
    pool = _built_pool(pool_root, root)
    calls = []
    linked, note = venv_pool.share_venv(root, wt, ["uv sync --frozen"],
                                        build=_fake_build(calls), cfg=_cfg(),
                                        pool_root=pool_root)
    assert linked is True and pool.name in note
    assert calls == []                              # an existing pool is never rebuilt
    assert venv_pool._is_link(wt / ".venv")
    assert (wt / ".venv").resolve() == (pool / ".venv").resolve()
    assert venv_pool.run_env(wt) == {"UV_NO_SYNC": "1"}


def test_missing_pool_triggers_exactly_one_no_install_project_build(tmp_path):
    root, wt = _repo(tmp_path)
    pool_root = _pool_root(tmp_path)
    calls = []
    linked, _ = venv_pool.share_venv(root, wt, ["uv sync --frozen"],
                                     build=_fake_build(calls), cfg=_cfg(),
                                     pool_root=pool_root)
    assert linked is True
    assert len(calls) == 1
    cmd, cwd, env = calls[0]
    assert cmd == "uv sync --frozen --no-install-project" and cwd == wt
    assert env["UV_PROJECT_ENVIRONMENT"].endswith(".venv")
    meta = (Path(env["UV_PROJECT_ENVIRONMENT"]).parent / "meta.json").read_text(
        encoding="utf-8")
    assert '"repo": "TestRepo"' in meta and '"lock_sha"' in meta


def test_a_live_build_lock_keeps_the_worktree_private(tmp_path):
    root, wt = _repo(tmp_path)
    pool_root = _pool_root(tmp_path)
    pool = _built_pool(pool_root, root)
    (pool / ".venv").rmdir()                        # pool exists but not yet built
    (pool / "meta.json").unlink()
    (pool / ".build.lock").write_text("")
    calls = []
    linked, note = venv_pool.share_venv(root, wt, ["uv sync --frozen"],
                                        build=_fake_build(calls), cfg=_cfg(),
                                        pool_root=pool_root)
    assert linked is False and "pool build failed" in note
    assert calls == []                              # another dispatcher is building
    assert not (wt / ".venv").exists()


def test_a_stale_build_lock_is_taken_over(tmp_path):
    root, wt = _repo(tmp_path)
    pool_root = _pool_root(tmp_path)
    pool = _built_pool(pool_root, root)
    (pool / ".venv").rmdir()
    (pool / "meta.json").unlink()
    lock = pool / ".build.lock"
    lock.write_text("")
    old = time.time() - venv_pool.BUILD_LOCK_STALE_S - 60
    os.utime(lock, (old, old))
    calls = []
    linked, _ = venv_pool.share_venv(root, wt, ["uv sync --frozen"],
                                     build=_fake_build(calls), cfg=_cfg(),
                                     pool_root=pool_root)
    assert linked is True and len(calls) == 1       # the abandoned lock was ignored
    assert not lock.exists()                        # released after the build


def test_failed_build_leaves_no_partial_venv_and_next_call_rebuilds(tmp_path):
    root, wt = _repo(tmp_path)
    pool_root = _pool_root(tmp_path)
    calls = []

    def failing(cmd, cwd, timeout, env):            # uv makes .venv first, then dies
        calls.append(cmd)
        (Path(env["UV_PROJECT_ENVIRONMENT"]) / "half").mkdir(parents=True)
        return 1, "boom"
    linked, note = venv_pool.share_venv(root, wt, ["uv sync --frozen"], build=failing,
                                        cfg=_cfg(), pool_root=pool_root)
    assert linked is False and "pool build failed" in note
    pool = next(pool_root.iterdir())
    assert not (pool / ".venv").exists() and not (pool / "meta.json").exists()
    assert not (pool / ".build.lock").exists()
    calls2 = []
    linked, _ = venv_pool.share_venv(root, wt, ["uv sync --frozen"],
                                     build=_fake_build(calls2), cfg=_cfg(),
                                     pool_root=pool_root)
    assert linked is True and len(calls2) == 1      # rebuilt, not linked half-built
    assert (pool / "meta.json").is_file()


def test_timed_out_build_is_cleaned_up(tmp_path):
    import subprocess
    root, wt = _repo(tmp_path)

    def hangs(cmd, cwd, timeout, env):
        Path(env["UV_PROJECT_ENVIRONMENT"]).mkdir(parents=True)
        raise subprocess.TimeoutExpired(cmd, timeout)
    linked, _ = venv_pool.share_venv(root, wt, ["uv sync --frozen"], build=hangs,
                                     cfg=_cfg(), pool_root=_pool_root(tmp_path))
    assert linked is False
    assert not (next(_pool_root(tmp_path).iterdir()) / ".venv").exists()


def test_unmarked_venv_is_never_linked_and_is_rebuilt(tmp_path):
    root, wt = _repo(tmp_path)
    pool = _built_pool(_pool_root(tmp_path), root)
    (pool / "meta.json").unlink()                   # a partial left by a dead build
    calls = []
    linked, _ = venv_pool.share_venv(root, wt, ["uv sync --frozen"],
                                     build=_fake_build(calls), cfg=_cfg(),
                                     pool_root=_pool_root(tmp_path))
    assert linked is True and len(calls) == 1


def test_second_provision_racing_a_build_does_not_link_it_half_built(tmp_path):
    root, wt = _repo(tmp_path)
    wt2 = tmp_path / "wt-2"
    wt2.mkdir()
    (wt2 / "uv.lock").write_bytes(LOCK)
    (wt2 / "pyproject.toml").write_text(PYPROJECT, encoding="utf-8")
    pool_root = _pool_root(tmp_path)
    seen = {}

    def slow_build(cmd, cwd, timeout, env):
        Path(env["UV_PROJECT_ENVIRONMENT"]).mkdir(parents=True)    # half-built, lock held
        seen["second"] = venv_pool.share_venv(root, wt2, ["uv sync --frozen"],
                                              build=_fake_build([]), cfg=_cfg(),
                                              pool_root=pool_root)
        return 0, ""
    linked, _ = venv_pool.share_venv(root, wt, ["uv sync --frozen"], build=slow_build,
                                     cfg=_cfg(), pool_root=pool_root)
    assert linked is True
    assert seen["second"][0] is False and not (wt2 / ".venv").exists()
    again, _ = venv_pool.share_venv(root, wt2, ["uv sync --frozen"],
                                    build=_fake_build([]), cfg=_cfg(), pool_root=pool_root)
    assert again is True                            # ready now: linked, no rebuild


def test_an_existing_venv_is_never_replaced(tmp_path):
    root, wt = _repo(tmp_path)
    real = wt / ".venv"
    real.mkdir()
    (real / "marker").write_text("private")
    linked, note = venv_pool.share_venv(root, wt, ["uv sync --frozen"],
                                        build=_fake_build([]), cfg=_cfg(),
                                        pool_root=_pool_root(tmp_path))
    assert linked is False and "existing .venv" in note
    assert (real / "marker").is_file() and not venv_pool._is_link(real)


def test_unlink_venv_drops_the_link_not_the_target(tmp_path):
    root, wt = _repo(tmp_path)
    pool = _built_pool(_pool_root(tmp_path), root)
    (pool / ".venv" / "dep.py").write_text("x")
    assert venv_pool.link_venv(pool / ".venv", wt)
    assert venv_pool.unlink_venv(wt) is True
    assert not (wt / ".venv").exists()
    assert (pool / ".venv" / "dep.py").is_file()    # the pool itself is untouched


def test_unlink_venv_leaves_a_real_venv_alone(tmp_path):
    root, wt = _repo(tmp_path)
    (wt / ".venv").mkdir()
    assert venv_pool.unlink_venv(wt) is False
    assert (wt / ".venv").is_dir()


def test_run_env_is_empty_for_a_private_venv(tmp_path):
    root, wt = _repo(tmp_path)
    (wt / ".venv").mkdir()
    assert venv_pool.run_env(wt) == {}
    wt2 = tmp_path / "wt-2"
    wt2.mkdir()
    foreign = tmp_path / "elsewhere" / "v"          # a link outside the pool dir
    foreign.mkdir(parents=True)
    assert venv_pool.link_venv(foreign, wt2)
    assert venv_pool.run_env(wt2) == {}


# --- GC + reporting -------------------------------------------------------


def test_unused_pools_lists_only_unreferenced_old_dirs(tmp_path):
    root, wt = _repo(tmp_path)
    pool_root = _pool_root(tmp_path)
    referenced = _built_pool(pool_root, root)
    unreferenced = pool_root / "OtherRepo-deadbeef0000"
    fresh = pool_root / "FreshRepo-cafe00000000"
    for p in (unreferenced, fresh):
        (p / ".venv").mkdir(parents=True)
    old = time.time() - venv_pool.UNUSED_AGE_S - 60
    for p in (referenced, unreferenced):
        os.utime(p, (old, old))
    # wt lives under a worktrees root whose children hold .venv links.
    assert venv_pool.link_venv(referenced / ".venv", wt)
    got = venv_pool.unused_pools(pool_root, tmp_path)
    assert got == [unreferenced]
    assert referenced.is_dir() and unreferenced.is_dir() and fresh.is_dir()


def test_unused_pools_deletes_nothing_and_ignores_fresh(tmp_path):
    root, wt = _repo(tmp_path)
    pool_root = _pool_root(tmp_path)
    orphan = pool_root / "TestRepo-0000deadbeef"
    (orphan / ".venv").mkdir(parents=True)
    assert venv_pool.unused_pools(pool_root, tmp_path) == []    # not yet 7 days old
    assert orphan.is_dir()


def test_weight_report_counts_bytes_and_never_descends_a_junction(tmp_path):
    root, wt = _repo(tmp_path)
    pool = _built_pool(_pool_root(tmp_path), root)
    torch = pool / ".venv" / "Lib" / "site-packages" / "torch"
    torch.mkdir(parents=True)
    (torch / "__init__.py").write_text("x" * 100)
    assert venv_pool.link_venv(pool / ".venv", wt)
    private = tmp_path / "wt-2"
    (private / ".venv").mkdir(parents=True)
    (private / ".venv" / "dep.py").write_text("y" * 50)
    rows = {r["path"]: r for r in venv_pool.weight_report(tmp_path)}
    assert rows[str(wt)]["is_junction"] is True
    assert rows[str(wt)]["venv_bytes"] == 0            # the pool is weighed at its own path
    assert rows[str(wt)]["has_torch"] is True          # detected through the link
    assert rows[str(private)]["is_junction"] is False
    assert rows[str(private)]["venv_bytes"] == 50
    assert rows[str(private)]["has_torch"] is False


# --- runner integration ---------------------------------------------------


def _no_recipe(monkeypatch):
    from agentflow_loop import verify as loop_verify
    monkeypatch.setattr(loop_verify, "recipe_for", lambda repo_root, git=None: None)


def test_provision_worktree_is_byte_for_byte_when_share_is_off(tmp_path, monkeypatch):
    _no_recipe(monkeypatch)
    monkeypatch.setattr(venv_pool, "share_venv", lambda *a, **k: None)
    workdir = tmp_path / "wt"
    workdir.mkdir()
    (workdir / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    calls = []
    ran = runner.provision_worktree(tmp_path, workdir,
                                    run=lambda cmd, cwd, t: calls.append(cmd) or (0, ""))
    assert calls == ["uv sync --frozen"] and ran == ["uv sync --frozen"]


def test_provision_worktree_linked_runs_no_setup(tmp_path, monkeypatch):
    _no_recipe(monkeypatch)
    workdir = tmp_path / "wt"
    workdir.mkdir()
    (workdir / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    monkeypatch.setattr(venv_pool, "share_venv",
                        lambda *a, **k: (True, "venv-share: TestRepo-abc123"))
    calls = []
    ran = runner.provision_worktree(tmp_path, workdir,
                                    run=lambda cmd, cwd, t: calls.append(cmd) or (0, ""))
    assert calls == [] and ran == ["venv-share: TestRepo-abc123"]


def test_provision_worktree_fallback_runs_the_private_plan_with_a_note(
        tmp_path, monkeypatch):
    _no_recipe(monkeypatch)
    workdir = tmp_path / "wt"
    workdir.mkdir()
    (workdir / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    monkeypatch.setattr(venv_pool, "share_venv",
                        lambda *a, **k: (False, "venv-share skipped: TestRepo not in [janitor.venv_share] repos"))
    calls = []
    ran = runner.provision_worktree(tmp_path, workdir,
                                    run=lambda cmd, cwd, t: calls.append(cmd) or (0, ""))
    assert calls == ["uv sync --frozen"]
    assert ran == ["uv sync --frozen",
                   "venv-share skipped: TestRepo not in [janitor.venv_share] repos"]


def test_launch_sets_uv_no_sync_for_a_pool_worktree(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "hidden_desktop", lambda: None)
    root, wt = _repo(tmp_path)
    pool = _built_pool(_pool_root(tmp_path), root)
    assert venv_pool.link_venv(pool / ".venv", wt)
    fake = MagicMock(pid=1)
    with patch("directive_queue_mcp.runner.subprocess.Popen", return_value=fake) as popen:
        runner.launch(["x"], wt, tmp_path / "r.log")
    assert popen.call_args.kwargs["env"]["UV_NO_SYNC"] == "1"


def test_launch_leaves_a_private_worktree_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "hidden_desktop", lambda: None)
    workdir = tmp_path / "wt"
    workdir.mkdir()
    fake = MagicMock(pid=1)
    with patch("directive_queue_mcp.runner.subprocess.Popen", return_value=fake) as popen:
        runner.launch(["x"], workdir, tmp_path / "r.log")
    assert "UV_NO_SYNC" not in popen.call_args.kwargs["env"]
