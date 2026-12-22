"""The pre-warmed dispatch worktree pool (Dispatch_Prewarm_Directive):
claim on faked git seams, refresh over the real repo fixture, the
_dispatch integration, and the [dispatch.prewarm] config reader."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from directive_queue_mcp import config, prewarm, runner, service, store, worktree
from tests_queue.conftest import run_git


def _ok(stdout="", code=0, stderr=""):
    return SimpleNamespace(returncode=code, stdout=stdout, stderr=stderr)


def _cfg(**over):
    base = {"enabled": True, "size": 1, "repos": ["DemoRepo"],
            "max_stale_commits": 50, "min_free_gb": 10}
    base.update(over)
    return base


@pytest.fixture
def pool_cfg(monkeypatch):
    """claim/refresh read [dispatch.prewarm] through config.prewarm_settings;
    tests dial the dict directly."""
    monkeypatch.setattr(config, "prewarm_settings", lambda env=None: _cfg())


def _slot(tmp_path, name="DemoRepo--0", marker=True, sidecar=None):
    """A parked slot on disk: the dir, the in-tree marker, the sibling json."""
    slot = tmp_path / "wt" / "_prewarm" / name
    slot.mkdir(parents=True)
    if marker:
        (slot / prewarm.SLOT_MARKER).write_text("slot\n", encoding="utf-8")
    if sidecar is not None:
        slot.with_name(slot.name + prewarm.SIDECAR_SUFFIX).write_text(
            json.dumps(sidecar), encoding="utf-8")
    return slot


def _fake_git(calls, slot, *, status="", registered=True, move_code=0,
              branch_exists=False, base_tip="a" * 40):
    """store.git's shape: (repo_root, *argv) -> CompletedProcess-ish, every
    call logged so tests can assert the retarget order."""
    def git(root, *args, **kw):
        calls.append((Path(str(root)).name, args))
        if args[:2] == ("worktree", "list"):
            return _ok(f"worktree {slot}\n" if registered else "")
        if args == ("status", "--porcelain"):
            return _ok(status)
        if args[:3] == ("rev-parse", "--verify", "--quiet"):
            ref = args[3]
            if ref.startswith("directive/"):
                return _ok("", code=0 if branch_exists else 1)
            return _ok(base_tip)
        if args[:2] == ("worktree", "move"):
            return _ok("", code=move_code, stderr="move refused" if move_code else "")
        return _ok("")
    return git


# --- claim -------------------------------------------------------------------


def test_claim_retargets_a_slot_to_the_conventional_path(tmp_path, pool_cfg):
    """checkout -B creates the branch at the fresh base, worktree move lands
    the slot at the <repo>--<slug> path every downstream tool recomputes,
    the marker pair is deleted, and the returned path is that target."""
    repo_root = tmp_path / "DemoRepo"
    repo_root.mkdir()
    slot = _slot(tmp_path)
    calls = []
    info = {}
    out = prewarm.claim(repo_root, "directive/demo-x", "origin/main",
                        tmp_path / "wt", info_out=info,
                        git=_fake_git(calls, slot))
    target = tmp_path / "wt" / "DemoRepo--demo-x"
    assert out == target
    argv = [args for _, args in calls]
    checkout_i = argv.index(("checkout", "-B", "directive/demo-x", "origin/main"))
    move_i = argv.index(("worktree", "move", str(slot), str(target)))
    assert checkout_i < move_i
    assert not (tmp_path / "wt" / "_prewarm" / "DemoRepo--0.prewarm.json").exists()
    assert info["result"] == "hit"


def test_claim_needs_the_enabled_flag(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "prewarm_settings",
                        lambda env=None: _cfg(enabled=False))
    repo_root = tmp_path / "DemoRepo"
    repo_root.mkdir()
    _slot(tmp_path)
    calls = []
    assert prewarm.claim(repo_root, "directive/demo-x", "main",
                         tmp_path / "wt", git=_fake_git(calls, tmp_path)) is None
    assert calls == []          # short-circuit: no git touched at all


def test_claim_with_no_slot_is_a_miss(tmp_path, pool_cfg):
    repo_root = tmp_path / "DemoRepo"
    repo_root.mkdir()
    info = {}
    assert prewarm.claim(repo_root, "directive/demo-x", "main", tmp_path / "wt",
                         info_out=info, git=_fake_git([], tmp_path)) is None
    assert info["result"] == "miss" and info["reason"] == "no warm slot"


def test_a_dirty_slot_is_dropped_and_missed(tmp_path, pool_cfg):
    repo_root = tmp_path / "DemoRepo"
    repo_root.mkdir()
    slot = _slot(tmp_path, sidecar={"lock_sha": ""})
    calls = []
    info = {}
    out = prewarm.claim(repo_root, "directive/demo-x", "main", tmp_path / "wt",
                        info_out=info,
                        git=_fake_git(calls, slot, status=" M work.py"))
    assert out is None and info["result"] == "miss" and info["reason"] == "slot dirty"
    argv = [args for _, args in calls]
    assert ("worktree", "remove", "--force", str(slot)) in argv
    assert not slot.exists() or not (slot / prewarm.SLOT_MARKER).exists()


def test_a_dropped_slot_releases_a_pool_venv_junction(tmp_path, pool_cfg):
    """A slot holding a `[janitor.venv_share]` junction: _drop runs
    `git worktree remove --force`, which refuses a dir still holding the link -
    unlink_shared_dirs must take the junction out first, pool untouched."""
    from directive_queue_mcp import venv_pool
    repo_root = tmp_path / "DemoRepo"
    repo_root.mkdir()
    slot = _slot(tmp_path, sidecar={"lock_sha": ""})
    pool_venv = tmp_path / "state" / venv_pool.POOL_DIR / "DemoRepo-abc" / ".venv"
    pool_venv.mkdir(parents=True)
    (pool_venv / "dep.py").write_text("x")
    assert venv_pool.link_venv(pool_venv, slot)
    calls = []
    info = {}
    out = prewarm.claim(repo_root, "directive/demo-x", "main", tmp_path / "wt",
                        info_out=info,
                        git=_fake_git(calls, slot, status=" M work.py"))
    assert out is None and info["reason"] == "slot dirty"
    assert ("worktree", "remove", "--force", str(slot)) in [a for _, a in calls]
    assert not (slot / ".venv").exists()
    assert (pool_venv / "dep.py").is_file()      # the shared pool survived


def test_an_unregistered_slot_is_dropped(tmp_path, pool_cfg):
    repo_root = tmp_path / "DemoRepo"
    repo_root.mkdir()
    slot = _slot(tmp_path)
    calls = []
    info = {}
    out = prewarm.claim(repo_root, "directive/demo-x", "main", tmp_path / "wt",
                        info_out=info,
                        git=_fake_git(calls, slot, registered=False))
    assert out is None and info["reason"] == "slot not registered"
    assert ("worktree", "remove", "--force", str(slot)) in [a for _, a in calls]


def test_the_marker_itself_is_not_dirt(tmp_path, pool_cfg):
    """The in-tree marker shows as `?? .agentflow-prewarm` in status output;
    a slot must still read clean - it is pool metadata, not worktree dirt."""
    repo_root = tmp_path / "DemoRepo"
    repo_root.mkdir()
    slot = _slot(tmp_path)
    calls = []
    info = {}
    out = prewarm.claim(repo_root, "directive/demo-x", "main", tmp_path / "wt",
                        info_out=info,
                        git=_fake_git(calls, slot,
                                      status=f"?? {prewarm.SLOT_MARKER}"))
    assert out is not None and info["result"] == "hit"


def test_a_failed_move_cleans_the_worktree_and_the_created_branch(tmp_path, pool_cfg):
    """checkout -B already cut the branch when the move fails: the dispatcher
    created it this attempt and destroys both, then the claim reports miss."""
    repo_root = tmp_path / "DemoRepo"
    repo_root.mkdir()
    slot = _slot(tmp_path)
    calls = []
    info = {}

    def git(root, *args, **kw):
        calls.append((Path(str(root)).name, args))
        if args[:2] == ("worktree", "list"):
            return _ok(f"worktree {slot}\n")
        if args == ("status", "--porcelain"):
            return _ok("")
        if args[:3] == ("rev-parse", "--verify", "--quiet"):
            # absent before the claim's checkout, present after -B created it
            created = any(a[:2] == ("checkout", "-B") for _, a in calls)
            return _ok("", code=0 if created else 1)
        if args[:2] == ("worktree", "move"):
            return _ok("", code=1, stderr="move refused")
        return _ok("")

    out = prewarm.claim(repo_root, "directive/demo-x", "main", tmp_path / "wt",
                        info_out=info, git=git)
    argv = [args for _, args in calls]
    assert out is None and info["result"] == "miss"
    assert ("worktree", "remove", "--force", str(slot)) in argv
    assert ("branch", "-D", "directive/demo-x") in argv


def test_claim_never_raises_on_a_git_error(tmp_path, pool_cfg):
    repo_root = tmp_path / "DemoRepo"
    repo_root.mkdir()
    _slot(tmp_path)

    def boom(root, *args, **kw):
        raise OSError("git binary missing")

    info = {}
    assert prewarm.claim(repo_root, "directive/demo-x", "main", tmp_path / "wt",
                         info_out=info, git=boom) is None
    assert info["result"] == "miss"


def test_claim_never_resets_a_branch_that_already_exists(tmp_path, pool_cfg):
    """The cold path refuses an existing branch outright; a claim must not
    smuggle a `checkout -B` reset past that refusal."""
    repo_root = tmp_path / "DemoRepo"
    repo_root.mkdir()
    slot = _slot(tmp_path)
    calls = []
    info = {}
    out = prewarm.claim(repo_root, "directive/demo-x", "main", tmp_path / "wt",
                        info_out=info,
                        git=_fake_git(calls, slot, branch_exists=True))
    assert out is None and info["reason"] == "branch already exists"
    assert not any(a[:2] == ("checkout", "-B") for _, a in calls)


def test_a_stale_slot_still_claims_but_records_it(tmp_path, pool_cfg):
    """Staleness governs pool health, not correctness: a slot built on an
    older base is claimed anyway, and the record says stale, not hit."""
    repo_root = tmp_path / "DemoRepo"
    repo_root.mkdir()
    slot = _slot(tmp_path, sidecar={"base_sha": "old" * 10, "base_ref": "origin/main",
                                    "lock_sha": ""})
    calls = []
    info = {}
    out = prewarm.claim(repo_root, "directive/demo-x", "origin/main",
                        tmp_path / "wt", info_out=info, git=_fake_git(calls, slot))
    assert out is not None
    assert info["result"] == "stale" and info["reason"] == "base moved"


# --- refresh -----------------------------------------------------------------


def _settings(repo):
    return SimpleNamespace(workspace=repo.parent, protected=frozenset())


def test_enabled_false_and_empty_repos_are_no_ops(repo, tmp_path):
    s = _settings(repo)
    wt = tmp_path / "wt"
    assert prewarm.refresh(s, cfg=_cfg(enabled=False), worktrees_root=wt,
                           provision=lambda *a: []) == []
    assert prewarm.refresh(s, cfg=_cfg(repos=[]), worktrees_root=wt,
                           provision=lambda *a: []) == []
    assert not wt.exists()          # nothing was even scanned into being


def test_refresh_builds_at_most_one_slot_per_pass(repo, tmp_path):
    s = _settings(repo)
    wt = tmp_path / "wt"
    cfg = _cfg(size=2, min_free_gb=0)
    lines = prewarm.refresh(s, cfg=cfg, worktrees_root=wt, provision=lambda *a: ["uv sync --frozen"])
    pool = wt / "_prewarm"
    assert (pool / "DemoRepo--0" / prewarm.SLOT_MARKER).is_file()
    assert (pool / "DemoRepo--0.prewarm.json").is_file()
    assert not (pool / "DemoRepo--1").exists()
    assert lines == [l for l in lines if l.startswith("prewarm: built DemoRepo-0 at")]

    lines = prewarm.refresh(s, cfg=cfg, worktrees_root=wt, provision=lambda *a: [])
    assert (pool / "DemoRepo--1").is_dir()
    assert lines == [l for l in lines if l.startswith("prewarm: built DemoRepo-1 at")]


def test_a_stale_slot_is_rebuilt(repo, tmp_path):
    s = _settings(repo)
    wt = tmp_path / "wt"
    cfg = _cfg(max_stale_commits=0, min_free_gb=0)
    prewarm.refresh(s, cfg=cfg, worktrees_root=wt, provision=lambda *a: [])
    (repo / "new.txt").write_text("main moved\n", encoding="utf-8")
    run_git(repo, "add", "new.txt")
    run_git(repo, "commit", "-q", "-m", "main moved on")

    lines = prewarm.refresh(s, cfg=cfg, worktrees_root=wt, provision=lambda *a: [])
    assert lines == ["prewarm: rebuilt DemoRepo-0 (1 commits behind)"]


def test_a_lock_changed_slot_is_rebuilt(repo, tmp_path):
    s = _settings(repo)
    wt = tmp_path / "wt"
    cfg = _cfg(min_free_gb=0)
    prewarm.refresh(s, cfg=cfg, worktrees_root=wt, provision=lambda *a: [])
    (repo / "uv.lock").write_text("locked\n", encoding="utf-8")

    lines = prewarm.refresh(s, cfg=cfg, worktrees_root=wt, provision=lambda *a: [])
    assert lines == ["prewarm: rebuilt DemoRepo-0 (lock changed)"]


def test_a_dirty_slot_is_dropped_then_rebuilt(repo, tmp_path):
    s = _settings(repo)
    wt = tmp_path / "wt"
    cfg = _cfg(min_free_gb=0)
    prewarm.refresh(s, cfg=cfg, worktrees_root=wt, provision=lambda *a: [])
    slot = wt / "_prewarm" / "DemoRepo--0"
    (slot / "stray.txt").write_text("dirt\n", encoding="utf-8")

    lines = prewarm.refresh(s, cfg=cfg, worktrees_root=wt, provision=lambda *a: [])
    assert "prewarm: dropped DemoRepo-0 (dirty)" in lines
    assert any(l.startswith("prewarm: built DemoRepo-0") for l in lines)


def test_the_disk_floor_skips_a_build(repo, tmp_path):
    s = _settings(repo)
    wt = tmp_path / "wt"
    lines = prewarm.refresh(s, cfg=_cfg(min_free_gb=10), worktrees_root=wt,
                            provision=lambda *a: [], disk_free=lambda p: 0)
    assert lines == ["prewarm: skipped DemoRepo-0 (disk below 10GB floor)"]
    assert not (wt / "_prewarm" / "DemoRepo--0").exists()


def test_protected_repos_never_get_slots(repo, tmp_path):
    s = _settings(repo)
    s.protected = frozenset({"DemoRepo"})
    wt = tmp_path / "wt"
    lines = prewarm.refresh(s, cfg=_cfg(min_free_gb=0), worktrees_root=wt,
                            provision=lambda *a: [])
    assert lines == []
    assert not wt.exists()


def test_a_failed_provision_parks_nothing(repo, tmp_path):
    s = _settings(repo)
    wt = tmp_path / "wt"

    def fail(repo_root, workdir):
        raise runner.RunnerError("setup command 'uv sync --frozen' exited 1")

    lines = prewarm.refresh(s, cfg=_cfg(min_free_gb=0), worktrees_root=wt,
                            provision=fail)
    slot = wt / "_prewarm" / "DemoRepo--0"
    assert not slot.exists()
    assert lines and "build failed" in lines[0]


def test_claim_a_real_slot_end_to_end(repo, tmp_path, monkeypatch):
    """The whole seam, real git: refresh parks a detached slot, claim cuts the
    directive branch onto it and moves it to the conventional path."""
    monkeypatch.setattr(config, "prewarm_settings", lambda env=None: _cfg())
    s = _settings(repo)
    wt = tmp_path / "wt"
    prewarm.refresh(s, cfg=_cfg(min_free_gb=0), worktrees_root=wt,
                    provision=lambda *a: [])
    info = {}
    out = prewarm.claim(repo, "directive/demo-x", "main", wt, info_out=info)
    assert out == wt / "DemoRepo--demo-x" and out.is_dir()
    assert info["result"] == "hit"
    assert not (out / prewarm.SLOT_MARKER).exists()
    assert not (wt / "_prewarm" / "DemoRepo--0.prewarm.json").exists()
    assert store.branch_exists(repo, "directive/demo-x")
    assert run_git(out, "branch", "--show-current").strip() == "directive/demo-x"
    assert run_git(out, "status", "--porcelain").strip() == ""


# --- _dispatch integration -----------------------------------------------------


class FakeProc:
    def __init__(self, pid, exit_code=None):
        self.pid = pid
        self._exit_code = exit_code

    def poll(self):
        return self._exit_code


@pytest.fixture
def ws(repo, tmp_path, monkeypatch):
    """test_service.py's dispatch fixture, narrowed to what these tests need."""
    monkeypatch.setattr(config, "WORKSPACE_ROOT", repo.parent)
    monkeypatch.setattr(config, "WORKTREES_ROOT", tmp_path / "wt")
    monkeypatch.setattr(config, "DISPATCH_LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset())
    monkeypatch.setattr(config, "commit_status_enabled", lambda env=None: False)
    monkeypatch.setattr(config, "DEVIN_BASE_CONFIG", tmp_path / "no_such_devin_config.json")
    monkeypatch.setattr(runner, "resolve_cli", lambda agent: f"C:/bin/{agent}.exe")
    monkeypatch.setattr(runner, "SPAWN_CHECK_SECONDS", 0)
    launched = []
    monkeypatch.setattr(runner, "launch",
                        lambda cmd, cwd, log, **kw: launched.append((cmd, cwd)) or FakeProc(999))
    try:
        from devin_cli_mcp import dispatch as devin_dispatch, registry as devin_registry
    except ImportError:
        pass
    else:
        monkeypatch.setattr(devin_registry, "sessions_for", lambda wd: [])
        monkeypatch.setattr(devin_dispatch, "supervise_launched",
                            lambda *a, **k: SimpleNamespace(note=None))
    return repo, launched


def _add_directive(repo, status="Queued", assigned="devin",
                   name="Phase_1_Directive.md", branch=None):
    from directive_queue_mcp import queue_block as qb
    path = repo / "docs" / "directives" / name
    path.write_text("# Phase 1\n\n" + qb.render(
        qb.QueueState(status, assigned, branch=branch)) + "\n",
        encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "directive")
    run_git(repo, "push", "-q", "origin", "main")
    return path


def _last_run(tmp_path):
    lines = (tmp_path / "logs" / "runs.jsonl").read_text(encoding="utf-8").splitlines()
    return json.loads(lines[-1])


def test_a_claimed_slot_skips_create_worktree(ws, tmp_path, monkeypatch):
    repo, launched = ws
    path = _add_directive(repo)
    target = tmp_path / "wt" / "DemoRepo--demorepo-phase-1-directive"
    created = []
    monkeypatch.setattr(worktree, "create_worktree",
                        lambda *a, **k: created.append(a) or target)

    def fake_claim(repo_root, branch, base, wt_root, *, info_out=None, **kw):
        target.mkdir(parents=True)
        if info_out is not None:
            info_out.update(result="hit")
        return target
    monkeypatch.setattr(prewarm, "claim", fake_claim)

    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "In progress", out
    assert created == []                    # no cold build on a hit
    assert len(launched) == 1
    log = store.read_state(path).log[-1]
    assert "; prewarm: hit" in log
    record = _last_run(tmp_path)
    assert record["prewarm"] == "hit" and isinstance(record["setup_seconds"], int)


def test_a_miss_falls_back_to_the_cold_path(ws, tmp_path, monkeypatch):
    repo, launched = ws
    path = _add_directive(repo)
    created = []
    real_create = worktree.create_worktree
    monkeypatch.setattr(worktree, "create_worktree",
                        lambda *a, **k: created.append(a) or real_create(*a, **k))
    def miss_claim(*a, **kw):
        if kw.get("info_out") is not None:
            kw["info_out"].update(result="miss", reason="no warm slot")
        return None
    monkeypatch.setattr(prewarm, "claim", miss_claim)

    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "In progress", out
    assert len(created) == 1 and len(launched) == 1
    assert "; prewarm: miss (no warm slot)" in store.read_state(path).log[-1]
    assert _last_run(tmp_path)["prewarm"] == "miss"


def test_a_claim_that_raises_still_dispatches_cold(ws, monkeypatch):
    repo, launched = ws
    _add_directive(repo)

    def boom(*a, **k):
        raise RuntimeError("pool exploded")
    monkeypatch.setattr(prewarm, "claim", boom)

    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert len(launched) == 1


def test_a_retry_records_cold_and_never_claims(ws, tmp_path, monkeypatch):
    """A directive with a recorded branch keeps its own worktree and venv -
    retries were never the pool's target."""
    repo, launched = ws
    branch = "directive/demorepo-phase-1-directive"
    worktree.create_worktree(repo, branch, "main", tmp_path / "wt")
    path = _add_directive(repo, branch=branch)
    claimed = []
    monkeypatch.setattr(prewarm, "claim",
                        lambda *a, **k: claimed.append(a) or a[0])
    monkeypatch.setattr(runner, "provision_worktree", lambda *a, **k: [])

    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert claimed == []
    assert _last_run(tmp_path)["prewarm"] == "cold"


# --- the config reader ---------------------------------------------------------


def test_prewarm_settings_defaults_are_inert():
    assert config.prewarm_settings(env={}) == {
        "enabled": False, "size": 1, "repos": [],
        "max_stale_commits": 50, "min_free_gb": 10}


def test_prewarm_settings_reads_the_sub_table(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(
        '[dispatch.prewarm]\nenabled = true\nsize = 9\n'
        'repos = ["AgentFlow", "OtherRepo"]\nmax_stale_commits = 5\n'
        'min_free_gb = 2.5\n', encoding="utf-8")
    out = config.prewarm_settings(env={"AGENTFLOW_CONFIG": str(cfg)})
    assert out["enabled"] is True
    assert out["size"] == 4                    # the cap
    assert out["repos"] == ["AgentFlow", "OtherRepo"]
    assert out["max_stale_commits"] == 5 and out["min_free_gb"] == 2.5
