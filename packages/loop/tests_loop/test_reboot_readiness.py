"""reboot_readiness.evaluate (Safe_Reboot_And_Recovery, phase 0): READY / DEFER / HOLD
from fakes only - no real process, file, clock or power read. Every probe alone flips
READY; any probe error fails closed."""

import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import leases
from agentflow_loop import reboot_readiness as rr

NOW = 1_000_000_000.0


def _settings(**reboot):
    return SimpleNamespace(state_dir="unused", reboot=reboot)


def _seams(**over):
    """A quiet, long-up, AC-powered desktop: every probe answers 'safe'."""
    base = dict(
        uptime_s=lambda: 3 * 86400.0,
        boot_times=lambda: [NOW - 3 * 86400.0],
        live_runs=lambda: [],
        pid_alive=lambda pid: True,
        proc_started=lambda pid: None,
        expected_end=lambda item: None,
        gates=lambda: [],
        verifies=lambda: [],
        heavy_slot=lambda: None,
        claims=lambda: [],
        unpushed_worktrees=lambda: [],
        online=lambda: True,
        held_orders=lambda: [],
        interactive_idle_min=lambda: None,
        power_mode=lambda: "normal",
        on_battery=lambda: False,
        is_laptop=lambda: False,
        update_pending=lambda: False,
        pool_gb=lambda: 0.5,
    )
    base.update(over)
    return SimpleNamespace(**base)


def _eval(seams=None, **reboot):
    return rr.evaluate(_settings(**reboot), seams or _seams(), NOW)


def test_a_quiet_host_is_ready():
    verdict = _eval()
    assert verdict.state == rr.READY and verdict.reasons == ()


BUSY = [
    ("runs", dict(live_runs=lambda: [{"name": "a.md", "pid": 5}]), rr.DEFER),
    ("protected run", dict(live_runs=lambda: [{"name": "a.md", "pid": 5, "protected": True}]),
     rr.HOLD),
    ("gates", dict(gates=lambda: [{"name": "town-gate", "age_s": 60}]), rr.DEFER),
    ("verifies", dict(verifies=lambda: [{"name": "v"}]), rr.DEFER),
    ("heavy slot", dict(heavy_slot=lambda: {"holder": "verify"}), rr.DEFER),
    ("claims", dict(claims=lambda: ["claim-1"]), rr.DEFER),
    ("unpushed", dict(unpushed_worktrees=lambda: ["wt1"]), rr.DEFER),
    ("offline", dict(online=lambda: False), rr.DEFER),
    ("held order", dict(held_orders=lambda: ["robert: hold"]), rr.HOLD),
    ("interactive", dict(interactive_idle_min=lambda: 2.0), rr.HOLD),
    ("gaming power", dict(power_mode=lambda: "gaming"), rr.DEFER),
    ("battery", dict(is_laptop=lambda: True, on_battery=lambda: True), rr.DEFER),
]


@pytest.mark.parametrize("label,over,want", BUSY, ids=[b[0] for b in BUSY])
def test_each_busy_probe_defers_or_holds_with_a_named_reason(label, over, want):
    verdict = _eval(_seams(**over))
    assert verdict.state == want
    assert verdict.reasons and all(isinstance(r, str) and r for r in verdict.reasons)
    assert label.split()[0] in " ".join(verdict.reasons).lower()


def test_an_idle_interactive_session_does_not_hold():
    assert _eval(_seams(interactive_idle_min=lambda: 90.0)).state == rr.READY


def test_a_pid_that_cannot_be_compared_counts_as_live():
    run = {"name": "a.md", "pid": 7, "proc_started": NOW - 100}
    verdict = _eval(_seams(live_runs=lambda: [run], proc_started=lambda pid: None))
    assert verdict.state == rr.DEFER
    # a pid probe that raises is the same: never skipped
    def boom(pid):
        raise OSError("denied")
    assert _eval(_seams(live_runs=lambda: [run], pid_alive=boom)).state == rr.DEFER


def test_a_provably_recycled_or_dead_pid_is_not_live():
    run = {"name": "a.md", "pid": 7, "proc_started": NOW - 100}
    assert _eval(_seams(live_runs=lambda: [run], pid_alive=lambda p: False)).state == rr.READY
    # same pid, different process start time (> 5 s apart): a recycled pid
    assert _eval(_seams(live_runs=lambda: [run],
                        proc_started=lambda p: NOW - 5000)).state == rr.READY
    # matching start time: live
    assert _eval(_seams(live_runs=lambda: [run],
                        proc_started=lambda p: NOW - 98)).state == rr.DEFER


def test_a_gate_near_its_learned_finish_defers_with_retry_after():
    gate = {"name": "town-gate", "age_s": 3000}
    verdict = _eval(_seams(gates=lambda: [gate], expected_end=lambda item: NOW + 600))
    assert verdict.state == rr.DEFER and verdict.retry_after == pytest.approx(600)
    # capped, and unknown falls back to the cap
    far = _eval(_seams(gates=lambda: [gate], expected_end=lambda item: NOW + 10 ** 6))
    assert far.retry_after == rr.RETRY_CAP_S
    assert _eval(_seams(gates=lambda: [gate])).retry_after == rr.RETRY_CAP_S


def test_hold_wins_over_defer_and_carries_no_retry_after():
    verdict = _eval(_seams(claims=lambda: ["c"], interactive_idle_min=lambda: 1.0))
    assert verdict.state == rr.HOLD and verdict.retry_after is None
    assert len(verdict.reasons) >= 2


PROBES = ["uptime_s", "boot_times", "live_runs", "gates", "verifies", "heavy_slot", "claims",
          "unpushed_worktrees", "online", "held_orders", "interactive_idle_min",
          "power_mode", "on_battery", "is_laptop", "update_pending", "pool_gb"]


@pytest.mark.parametrize("name", PROBES)
def test_a_probe_error_never_returns_ready(name):
    def boom(*a, **k):
        raise RuntimeError("probe broke")
    verdict = _eval(_seams(**{name: boom}))
    assert verdict.state in (rr.HOLD, rr.DEFER)
    assert any(name in r for r in verdict.reasons)


def test_a_missing_seam_or_missing_settings_never_returns_ready():
    partial = _seams()
    del partial.claims
    assert _eval(partial).state != rr.READY
    assert rr.evaluate(SimpleNamespace(), _seams(), NOW).state in (rr.READY, rr.HOLD)
    assert rr.evaluate(None, _seams(), NOW).state == rr.HOLD


def test_restart_storm_bounds_hold():
    day = _eval(_seams(boot_times=lambda: [NOW - 3 * 3600, NOW - 3 * 86400]))
    assert day.state == rr.HOLD and "1 boot" in " ".join(day.reasons)
    week = _eval(_seams(boot_times=lambda: [NOW - 2 * 86400, NOW - 4 * 86400]))
    assert week.state == rr.HOLD and "week" in " ".join(week.reasons)
    # the configured bounds apply
    assert _eval(_seams(boot_times=lambda: [NOW - 3 * 3600]), max_reboots_per_day=2,
                 max_reboots_per_week=5).state == rr.READY


def test_min_uptime_since_last_boot_holds():
    verdict = _eval(_seams(uptime_s=lambda: 20 * 60.0, boot_times=lambda: []))
    assert verdict.state == rr.HOLD and "uptime" in " ".join(verdict.reasons)
    assert _eval(_seams(uptime_s=lambda: 20 * 60.0, boot_times=lambda: []),
                 min_uptime_minutes=10, max_reboots_per_day=5).state == rr.READY


def test_wanted_reasons_are_reported_but_never_block():
    verdict = _eval(_seams(uptime_s=lambda: 9 * 86400.0, boot_times=lambda: [],
                           pool_gb=lambda: 13.7, update_pending=lambda: True))
    assert verdict.state == rr.READY
    text = " ".join(verdict.wanted)
    assert "uptime" in text and "pool" in text and "update" in text


def test_evaluate_calls_no_effect(monkeypatch):
    import subprocess
    def no(*a, **k):
        raise AssertionError("effect during evaluate")
    monkeypatch.setattr(subprocess, "run", no)
    monkeypatch.setattr(subprocess, "Popen", no)
    monkeypatch.setattr("builtins.open", no)
    assert _eval().state == rr.READY


def test_a_heavy_slot_already_named_as_a_gate_is_reported_once():
    lease = {"holder": "devin-launch", "pid": 9}
    verdict = _eval(_seams(gates=lambda: [lease], heavy_slot=lambda: dict(lease)))
    assert verdict.state == rr.DEFER
    assert len(verdict.reasons) == 1 and verdict.reasons[0].startswith("gates:")


# -- the real seams (review of PR #1550: the fakes hid both blockers) ---------------
#
# These read real files and run real git in tmp_path; nothing touches the live
# state dir, the network, a process or power.

def _real(tmp_path, monkeypatch, worktrees=None):
    """real_seams over a temp state dir (and worktrees root), the rest faked: the
    claims and worktree seams are the real ones."""
    from agentflow_loop import kill
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    root = worktrees or (tmp_path / "no-worktrees")
    monkeypatch.setattr(kill, "_worktrees_root", lambda settings: root)
    real = rr.real_seams(SimpleNamespace(state_dir=str(state), workspace=str(tmp_path)))
    seams = _seams(claims=real.claims, unpushed_worktrees=real.unpushed_worktrees)
    return state, real, seams


def _write_claims(state, now, live=("directive:x",), expired=("review:old",)):
    rows = {}
    for ck in live:
        kind, key = ck.split(":", 1)
        rows[ck] = {"kind": kind, "key": key, "holder": "t", "ttl_s": 600,
                    "claimed_at": now - 10, "expires_at": now + 600}
    for ck in expired:
        kind, key = ck.split(":", 1)
        rows[ck] = {"kind": kind, "key": key, "holder": "t", "ttl_s": 60,
                    "claimed_at": now - 600, "expires_at": now - 540}
    assert leases.save(state, rows)


def test_a_live_claim_written_through_leases_blocks_the_plan(tmp_path, monkeypatch):
    import time
    state, real, seams = _real(tmp_path, monkeypatch)
    now = time.time()
    _write_claims(state, now)
    before = (state / leases.CLAIMS_FILE).read_bytes()
    assert real.claims() == ["directive:x"]
    # read-only: the expired row is still on disk (leases.load would have pruned it)
    assert (state / leases.CLAIMS_FILE).read_bytes() == before
    # the same liveness leases itself answers
    assert real.claims() == sorted(leases.load(state, now=now))
    verdict = rr.evaluate(_settings(), seams, NOW)
    assert verdict.state == rr.DEFER
    assert any("directive:x" in r for r in verdict.reasons)


def test_no_claims_file_is_no_claim_but_a_corrupt_one_holds(tmp_path, monkeypatch):
    state, real, seams = _real(tmp_path, monkeypatch)
    assert real.claims() == []
    assert rr.evaluate(_settings(), seams, NOW).state == rr.READY
    (state / leases.CLAIMS_FILE).write_text("{not json", encoding="utf-8")
    verdict = rr.evaluate(_settings(), seams, NOW)
    assert verdict.state == rr.HOLD and any("claims" in r for r in verdict.reasons)


def test_protected_repo_match_is_case_insensitive(monkeypatch, tmp_path):
    from directive_queue_mcp import config as qconfig
    from directive_queue_mcp import runner
    monkeypatch.setattr(qconfig, "PROTECTED_REPOS", {"Secret-Repo"}, raising=False)
    monkeypatch.setattr(runner, "last_runs", lambda: {
        ("secret-REPO", "a.md"): {"state": "running", "pid": 5},
        ("other", "b.md"): {"state": "running", "pid": 6}})
    real = rr.real_seams(SimpleNamespace(state_dir=str(tmp_path)))
    runs = {r["name"]: r["protected"] for r in real.live_runs()}
    assert runs == {"secret-REPO/a.md": True, "other/b.md": False}


needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")

def _git(cwd, *args):
    """Test-only git: no signing, no user hooks, a fixed identity and branch."""
    hooks = Path(cwd).parent / "no-hooks"
    hooks.mkdir(exist_ok=True)
    cfg = ["-c", "user.name=t", "-c", "user.email=t@example.invalid",
           "-c", "commit.gpgsign=false", "-c", f"core.hooksPath={hooks}",
           "-c", "init.defaultBranch=main"]
    res = subprocess.run(["git", *cfg, *args], cwd=str(cwd), capture_output=True,
                         text=True, stdin=subprocess.DEVNULL, check=False)
    assert res.returncode == 0, res.stderr
    return res.stdout


def _remote_and_clone(tmp_path, name="wt1"):
    """A bare 'origin' with one commit on main, and a worktree cloned from it."""
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q")
    (seed / "f.txt").write_text("1\n", encoding="utf-8")
    _git(seed, "add", "f.txt")
    _git(seed, "commit", "-q", "-m", "seed")
    origin = tmp_path / "origin.git"
    _git(tmp_path, "clone", "-q", "--bare", str(seed), str(origin))
    root = tmp_path / "worktrees"
    root.mkdir(exist_ok=True)
    tree = root / name
    _git(tmp_path, "clone", "-q", str(origin), str(tree))
    return root, tree


@needs_git
def test_a_clean_tracking_worktree_is_pushed(tmp_path):
    _, tree = _remote_and_clone(tmp_path)
    assert rr.worktree_unpushed(tree) is False


@needs_git
def test_a_branch_with_no_upstream_and_one_commit_is_unpushed(tmp_path, monkeypatch):
    root, tree = _remote_and_clone(tmp_path)
    _git(tree, "switch", "-q", "-c", "feature")          # no upstream
    # a fresh branch with nothing new is not unpushed: HEAD is on origin
    assert rr.worktree_unpushed(tree) is False
    (tree / "g.txt").write_text("2\n", encoding="utf-8")
    _git(tree, "add", "g.txt")
    _git(tree, "commit", "-q", "-m", "local only")
    assert rr.worktree_unpushed(tree) is True
    # through the real seam and evaluate: never READY
    _, real, seams = _real(tmp_path, monkeypatch, worktrees=root)
    assert real.unpushed_worktrees() == ["wt1"]
    verdict = rr.evaluate(_settings(), seams, NOW)
    assert verdict.state == rr.DEFER and any("wt1" in r for r in verdict.reasons)


@needs_git
def test_commits_ahead_of_the_upstream_and_a_dirty_tree_are_unpushed(tmp_path):
    _, tree = _remote_and_clone(tmp_path)
    (tree / "f.txt").write_text("dirty\n", encoding="utf-8")
    assert rr.worktree_unpushed(tree) is True
    _git(tree, "commit", "-q", "-am", "ahead")
    assert rr.worktree_unpushed(tree) is True


@needs_git
def test_a_git_failure_is_unknown_and_holds(tmp_path, monkeypatch):
    root = tmp_path / "worktrees"
    tree = root / "broken"
    tree.mkdir(parents=True)
    (tree / ".git").write_text("gitdir: " + str(tmp_path / "missing"), encoding="utf-8")
    with pytest.raises(OSError, match="broken"):
        rr.worktree_unpushed(tree)
    _, _, seams = _real(tmp_path, monkeypatch, worktrees=root)
    verdict = rr.evaluate(_settings(), seams, NOW)
    assert verdict.state == rr.HOLD
    assert any("unpushed_worktrees" in r and "broken" in r for r in verdict.reasons)


def test_a_git_that_cannot_run_is_unknown_not_pushed(tmp_path):
    def missing(*a, **k):
        raise FileNotFoundError("git")
    with pytest.raises(OSError):
        rr.worktree_unpushed(tmp_path, run=missing)
    # a git that exits non-zero with empty stdout (the old false 'pushed')
    def fails(*a, **k):
        return subprocess.CompletedProcess(a[0], 128, "", "fatal: no upstream")
    with pytest.raises(OSError):
        rr.worktree_unpushed(tmp_path, run=fails)
