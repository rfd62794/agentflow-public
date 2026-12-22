"""xdist_calibrate_run: the seam-driven calibration run - every guard path
returns the unchanged record with a reason and writes nothing, and a decided
run writes the record the pure module's shape promises. Fake seams only: no
real subprocess, git worktree, uv sync or pytest execution."""

import argparse
import contextlib
import json
import time
from types import SimpleNamespace

import pytest

from agentflow_loop import (config, heavy_gate, heavy_test_slot, verify, verify_setup_env,
                            verify_workers, verify_xdist, xdist_calibrate_run,
                            xdist_calibration)
from agentflow_loop.cli_commands import verify as verify_cli

XDIST_PYPROJECT = '[project]\nname = "x"\ndependencies = ["pytest-xdist"]\n'
PLAIN_PYPROJECT = '[project]\nname = "x"\n'

COLLECT = "tests/test_a.py::test_one\ntests/test_a.py::test_two\n" \
          "tests/test_b.py::test_three\n3 tests collected in 0.01s\n"
SERIAL_OUT = "PASSED tests/test_a.py::test_one\n" \
             "PASSED tests/test_a.py::test_two\n" \
             "SKIPPED [1] tests/test_b.py:12: needs x\n" \
             "2 passed, 1 skipped in 60.0s\n"


def _repo(tmp_path, name="repo", text=XDIST_PYPROJECT):
    repo = tmp_path / name
    repo.mkdir(exist_ok=True)
    if text is not None:
        (repo / "pyproject.toml").write_text(text, encoding="utf-8")
    return repo


def _settings(tmp_path, verify=None):
    return SimpleNamespace(verify=verify or {},
                           state_dir=tmp_path / "state", name="t")


def _seams(*, clock=(0.0, 60.0, 100.0, 130.0), serial=SERIAL_OUT,
           parallel=SERIAL_OUT, collect=COLLECT, runs=None, gits=None,
           add_code=0):
    """git/run/clock/free_ram fakes: rev-parse answers a sha, worktree add
    answers add_code and remove succeeds (every git call lands in gits),
    collect -> COLLECT, `-p xdist` -> parallel, the rest -> serial; clock()
    feeds serial 60s then parallel 30s."""
    seen = [] if runs is None else runs
    git_seen = [] if gits is None else gits
    times = iter(clock)

    def git(repo, *args):
        git_seen.append(args)
        if args[0] == "rev-parse":
            return 0, "abc123def\n"
        if args[:2] == ("worktree", "add"):
            return add_code, "" if add_code == 0 else "fatal: bad ref"
        return 0, ""

    def run(cmd, cwd, timeout):
        seen.append(cmd)
        if "--collect-only" in cmd:
            return 0, collect
        if "-p xdist" in cmd:
            return 0, parallel
        return 0, serial

    return SimpleNamespace(git=git, run=run, clock=lambda: next(times),
                           free_ram=lambda: 64.0,
                           pid_alive=lambda pid: True)


def _four_workers(monkeypatch):
    monkeypatch.setattr(verify_workers, "worker_decision",
                        lambda s: {"workers": 4, "source": "test"})


def test_calibrate_disabled_by_config(tmp_path):
    repo = _repo(tmp_path)
    out = xdist_calibrate_run.calibrate(
        repo, tmp_path / "state", _settings(
            tmp_path, verify={"calibrate_xdist": False}))
    assert "calibrate_xdist is false" in out["reason"]
    assert xdist_calibration.load(tmp_path / "state", "repo") is None


def test_calibrate_needs_a_manifest(tmp_path):
    repo = _repo(tmp_path, text=None)
    out = xdist_calibrate_run.calibrate(repo, tmp_path / "state",
                                        _settings(tmp_path))
    assert "no pyproject.toml or pytest.ini" in out["reason"]


def test_calibrate_fresh_record_skips_without_force(tmp_path):
    state = tmp_path / "state"
    xdist_calibration.save(state, "repo", {"enabled": True, "tests": 10,
                                           "pending": False})
    repo = _repo(tmp_path)
    out = xdist_calibrate_run.calibrate(repo, state, _settings(tmp_path))
    assert "record is fresh" in out["reason"]


def test_calibrate_xdist_absent_writes_the_disabled_record(tmp_path):
    state = tmp_path / "state"
    repo = _repo(tmp_path, text=PLAIN_PYPROJECT)
    out = xdist_calibrate_run.calibrate(repo, state, _settings(tmp_path))
    rec = xdist_calibration.load(state, "repo")
    assert out["reason"] == "pytest-xdist not declared"
    assert rec["enabled"] is False and rec["pending"] is False
    assert "dev dependency group" in rec["recommendation"]


def test_calibrate_workers_below_two_holds(tmp_path, monkeypatch):
    monkeypatch.setattr(verify_workers, "worker_decision",
                        lambda s: {"workers": 1, "source": "power:paused"})
    repo = _repo(tmp_path)
    out = xdist_calibrate_run.calibrate(repo, tmp_path / "state",
                                        _settings(tmp_path))
    assert "guards: power:paused" in out["reason"]
    assert xdist_calibration.load(tmp_path / "state", "repo") is None


def test_calibrate_heavy_gate_refusal_holds(tmp_path, monkeypatch):
    _four_workers(monkeypatch)
    repo = _repo(tmp_path)
    seams = _seams()
    seams.free_ram = lambda: 0.0                # far under the 4 GB floor
    out = xdist_calibrate_run.calibrate(repo, tmp_path / "state",
                                        _settings(tmp_path), seams=seams)
    assert out["reason"].startswith("held:")
    assert xdist_calibration.load(tmp_path / "state", "repo") is None


def test_calibrate_identical_and_faster_enables(tmp_path, monkeypatch):
    _four_workers(monkeypatch)
    state = tmp_path / "state"
    repo = _repo(tmp_path)
    runs = []
    rec = xdist_calibrate_run.calibrate(repo, state, _settings(tmp_path),
                                        seams=_seams(runs=runs),
                                        log=lambda line: None)
    assert rec["enabled"] is True and rec["n"] == 4 and rec["diff"] == []
    assert rec["serial_s"] == 60.0 and rec["parallel_s"] == 30.0
    assert rec["tests"] == 3 and rec["head"] == "abc123def"
    assert rec["sample_files"] == ["tests/test_a.py", "tests/test_b.py"]
    assert rec["pending"] is False
    assert any(" -p xdist -n 4 " in c for c in runs)   # explicit plugin flag
    assert any("--collect-only" in c for c in runs)
    assert xdist_calibration.load(state, "repo") == rec


def test_calibrate_differing_outcomes_disables(tmp_path, monkeypatch):
    _four_workers(monkeypatch)
    parallel = "PASSED tests/test_a.py::test_one\n" \
               "FAILED tests/test_a.py::test_two - flake\n" \
               "SKIPPED [1] tests/test_b.py:12: needs x\n"
    rec = xdist_calibrate_run.calibrate(
        _repo(tmp_path), tmp_path / "state", _settings(tmp_path),
        seams=_seams(parallel=parallel), log=lambda line: None)
    assert rec["enabled"] is False and "differ" in rec["reason"]
    assert "tests/test_a.py::test_two" in rec["diff"]


def test_calibrate_not_faster_disables(tmp_path, monkeypatch):
    _four_workers(monkeypatch)
    # serial 40s, parallel 35s: ~1.14x, under the 1.25 floor
    rec = xdist_calibrate_run.calibrate(
        _repo(tmp_path), tmp_path / "state", _settings(tmp_path),
        seams=_seams(clock=(0.0, 40.0, 100.0, 135.0)),
        log=lambda line: None)
    assert rec["enabled"] is False and "not faster" in rec["reason"]


def test_calibrate_timeout_and_crash_record_off(tmp_path, monkeypatch):
    _four_workers(monkeypatch)
    from agentflow_loop.verify_recipe import TIMED_OUT
    rec = xdist_calibrate_run.calibrate(
        _repo(tmp_path), tmp_path / "state", _settings(tmp_path),
        seams=_seams(serial=TIMED_OUT + "\n"), log=lambda line: None)
    assert rec["enabled"] is False and "timed out" in rec["reason"]

    def boom(cmd, cwd, timeout):
        if "--collect-only" in cmd:
            return 0, COLLECT
        raise RuntimeError("the run seam died")
    seams = _seams()
    seams.run = boom
    rec = xdist_calibrate_run.calibrate(
        _repo(tmp_path), tmp_path / "state", _settings(tmp_path),
        seams=seams, force=True, log=lambda line: None)
    assert rec["enabled"] is False and "runner crashed" in rec["reason"]
    assert rec["diff"] == []


def test_run_pending_picks_first_alpha_with_checkout(tmp_path, monkeypatch):
    _four_workers(monkeypatch)
    state = tmp_path / "state"
    workspace = tmp_path / "ws"
    workspace.mkdir()
    # aaa is pending but has no checkout; bbb is pending and does.
    xdist_calibration.save(state, "aaa", {"pending": True})
    xdist_calibration.save(state, "bbb", {"pending": True})
    _repo(workspace, "bbb")
    out = xdist_calibrate_run.run_pending(workspace, state, "lane",
                                          _settings(tmp_path),
                                          seams=_seams(),
                                          log=lambda line: None)
    assert out["enabled"] is True
    assert xdist_calibration.pending(state, "aaa")       # untouched, next pass
    assert xdist_calibration.load(state, "bbb")["pending"] is False


def test_run_pending_nothing_pending(tmp_path):
    out = xdist_calibrate_run.run_pending(
        tmp_path / "ws", tmp_path / "state", "lane", _settings(tmp_path),
        log=lambda line: None)
    assert out is None


def test_run_pending_fail_soft(tmp_path, monkeypatch):
    xdist_calibration.save(tmp_path / "state", "bbb", {"pending": True})
    monkeypatch.setattr(xdist_calibrate_run, "calibrate",
                        lambda *a, **k: 1 / 0)
    (tmp_path / "ws" / "bbb").mkdir(parents=True)
    logged = []
    out = xdist_calibrate_run.run_pending(
        tmp_path / "ws", tmp_path / "state", "lane", _settings(tmp_path),
        log=logged.append)
    assert out is None
    assert any("run_pending skipped" in line for line in logged)


def _removed(gits):
    """The worktree-remove calls the fake git saw (the `finally` cleanup)."""
    return [a for a in gits if a[:3] == ("worktree", "remove", "--force")]


def test_serial_and_parallel_command_shapes(tmp_path, monkeypatch):
    """Serial carries neither -n nor xdist; parallel carries the explicit
    plugin flag and -n; both carry -rA (the per-test outcome lines)."""
    _four_workers(monkeypatch)
    runs = []
    xdist_calibrate_run.calibrate(_repo(tmp_path), tmp_path / "state",
                                  _settings(tmp_path), seams=_seams(runs=runs),
                                  log=lambda line: None)
    serial, parallel = [c for c in runs if "--collect-only" not in c]
    assert "-rA" in serial and "-rA" in parallel
    assert " -n " not in serial and "xdist" not in serial
    assert " -p xdist -n 4 " in parallel


def test_the_worktree_is_removed_in_finally(tmp_path, monkeypatch):
    _four_workers(monkeypatch)
    gits = []
    xdist_calibrate_run.calibrate(_repo(tmp_path), tmp_path / "state",
                                  _settings(tmp_path), seams=_seams(gits=gits),
                                  log=lambda line: None)
    removed = _removed(gits)
    assert len(removed) == 1
    adds = [a for a in gits if a[:2] == ("worktree", "add")]
    assert removed[0][3] == adds[0][4]          # the same throwaway tree


def test_heavy_slot_timeout_holds_and_releases_the_lease(tmp_path, monkeypatch):
    _four_workers(monkeypatch)
    released = []
    monkeypatch.setattr(heavy_gate, "release", lambda s, lease: released.append(lease))

    @contextlib.contextmanager
    def busy(*a, **k):
        raise heavy_test_slot.HeavySlotTimeout("slot busy for 2700s")
        yield                                                    # pragma: no cover
    monkeypatch.setattr(heavy_test_slot, "slot", busy)
    runs, state = [], tmp_path / "state"
    xdist_calibration.save(state, "repo", {"pending": True})
    out = xdist_calibrate_run.calibrate(_repo(tmp_path), state, _settings(tmp_path),
                                        seams=_seams(runs=runs), log=lambda line: None)
    assert out["reason"].startswith("held:") and "slot busy" in out["reason"]
    assert runs == [] and len(released) == 1
    assert xdist_calibration.load(state, "repo") == {"pending": True}


def test_lease_released_and_worktree_removed_when_the_runner_raises(tmp_path,
                                                                   monkeypatch):
    """An exception the run guards do not catch (here: the collect run)
    still releases the heavy lease and removes the worktree."""
    _four_workers(monkeypatch)
    released = []
    monkeypatch.setattr(heavy_gate, "admit", lambda *a, **k: heavy_gate.Decision(
        ok=True, reason="", kind="verify", lease="lease-1"))
    monkeypatch.setattr(heavy_gate, "release", lambda s, lease: released.append(lease))
    gits = []
    seams = _seams(gits=gits)

    def boom(cmd, cwd, timeout):
        raise RuntimeError("the run seam died")
    seams.run = boom
    with pytest.raises(RuntimeError):
        xdist_calibrate_run.calibrate(_repo(tmp_path), tmp_path / "state",
                                      _settings(tmp_path), seams=seams,
                                      log=lambda line: None)
    assert released == ["lease-1"]
    assert len(_removed(gits)) == 1


def test_timeout_and_crash_mark_the_result_as_an_error(tmp_path, monkeypatch):
    """The CLI's exit 1 hangs on `error`: a timed-out or crashed run says so
    in the returned record (the saved record keeps the directive's shape)."""
    _four_workers(monkeypatch)
    from agentflow_loop.verify_recipe import TIMED_OUT
    state = tmp_path / "state"
    rec = xdist_calibrate_run.calibrate(
        _repo(tmp_path), state, _settings(tmp_path),
        seams=_seams(parallel=TIMED_OUT + "\n"), log=lambda line: None)
    assert rec["error"] is True and "parallel run timed out" in rec["reason"]
    assert "error" not in xdist_calibration.load(state, "repo")
    ok = xdist_calibrate_run.calibrate(_repo(tmp_path), state, _settings(tmp_path),
                                       seams=_seams(), force=True,
                                       log=lambda line: None)
    assert ok["enabled"] is True and "error" not in ok


# ---- a stuck repo cools down instead of blocking run_pending (review fix) ----


def test_a_stuck_pending_repo_is_stamped_and_stays_pending(tmp_path, monkeypatch):
    _four_workers(monkeypatch)
    state = tmp_path / "state"
    xdist_calibration.save(state, "repo", {"pending": True})
    out = xdist_calibrate_run.calibrate(
        _repo(tmp_path), state, _settings(tmp_path), seams=_seams(add_code=128),
        now=1000.0, log=lambda line: None)
    assert out["error"] is True and "could not create a worktree" in out["reason"]
    assert xdist_calibration.load(state, "repo") == {"pending": True, "tried_at": 1000.0}


@pytest.mark.parametrize("case", ["no-manifest", "uv-sync", "no-tests"])
def test_every_stuck_outcome_stamps_tried_at(tmp_path, monkeypatch, case):
    _four_workers(monkeypatch)
    state = tmp_path / "state"
    xdist_calibration.save(state, "repo", {"pending": True})
    seams = _seams(collect="no tests ran in 0.01s\n" if case == "no-tests" else COLLECT)
    if case == "uv-sync":
        monkeypatch.setattr(verify_setup_env, "env_prepare",
                            lambda seams, tree: (1, "resolution failed"))
    repo = _repo(tmp_path, text=None if case == "no-manifest" else XDIST_PYPROJECT)
    out = xdist_calibrate_run.calibrate(repo, state, _settings(tmp_path), seams=seams,
                                        now=5.0, log=lambda line: None)
    assert out.get("error", False) is (case != "no-manifest")
    rec = xdist_calibration.load(state, "repo")
    assert rec["pending"] is True and rec["tried_at"] == 5.0 and "enabled" not in rec


def test_a_stuck_force_run_leaves_a_decided_record_untouched(tmp_path, monkeypatch):
    _four_workers(monkeypatch)
    state = tmp_path / "state"
    decided = {"enabled": True, "n": 4, "tests": 3, "pending": False}
    xdist_calibration.save(state, "repo", decided)
    xdist_calibrate_run.calibrate(_repo(tmp_path), state, _settings(tmp_path),
                                  seams=_seams(add_code=1), force=True,
                                  log=lambda line: None)
    assert xdist_calibration.load(state, "repo") == decided


def test_run_pending_skips_a_cooling_repo_then_retries_it(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(xdist_calibrate_run, "calibrate",
                        lambda root, *a, **k: calls.append(root.name) or {})
    state, ws = tmp_path / "state", tmp_path / "ws"
    for name in ("aaa", "bbb"):
        (ws / name).mkdir(parents=True)
    xdist_calibration.save(state, "aaa", {"pending": True, "tried_at": 1000.0})
    xdist_calibration.save(state, "bbb", {"pending": True})
    log = lambda line: None
    xdist_calibrate_run.run_pending(ws, state, "lane", _settings(tmp_path),
                                    log=log, now=1000.0 + 60)
    assert calls == ["bbb"]                     # aaa cools down; bbb is not blocked
    later = 1000.0 + xdist_calibrate_run.RETRY_COOLDOWN_S + 1
    xdist_calibrate_run.run_pending(ws, state, "lane", _settings(tmp_path),
                                    log=log, now=later)
    assert calls == ["bbb", "aaa"]


def test_run_pending_calls_calibrate_once(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(xdist_calibrate_run, "calibrate",
                        lambda root, *a, **k: calls.append(root.name) or {"ok": 1})
    state, ws = tmp_path / "state", tmp_path / "ws"
    for name in ("aaa", "bbb"):
        (ws / name).mkdir(parents=True)
        xdist_calibration.save(state, name, {"pending": True})
    assert xdist_calibrate_run.run_pending(ws, state, "lane", _settings(tmp_path),
                                           log=lambda line: None) == {"ok": 1}
    assert calls == ["aaa"]


# ---- an outgrown "not declared" record is re-proved (review fix) ----


def test_a_not_declared_record_is_stale_once_xdist_is_declared(tmp_path, monkeypatch):
    _four_workers(monkeypatch)
    state = tmp_path / "state"
    xdist_calibration.save(state, "repo", {
        "enabled": False, "reason": verify_xdist.NOT_DECLARED, "pending": False,
        "tests": 0, "recommendation": "add pytest-xdist"})
    runs = []
    rec = xdist_calibrate_run.calibrate(_repo(tmp_path), state, _settings(tmp_path),
                                        seams=_seams(runs=runs), log=lambda line: None)
    assert runs and rec["enabled"] is True and rec["reason"] != verify_xdist.NOT_DECLARED
    # Still undeclared: the old answer stays fresh and nothing runs.
    xdist_calibration.save(state, "plain", {
        "enabled": False, "reason": verify_xdist.NOT_DECLARED, "pending": False})
    out = xdist_calibrate_run.calibrate(_repo(tmp_path, "plain", PLAIN_PYPROJECT), state,
                                        _settings(tmp_path), log=lambda line: None)
    assert "record is fresh" in out["reason"]


# ---- `agentflow verify calibrate` (the CLI verb, seams faked) ----


def _cli(argv):
    parser = argparse.ArgumentParser()
    verify_cli.add_parser(parser.add_subparsers(dest="cmd"))
    return parser.parse_args(["verify", *argv])


def _cli_env(tmp_path, monkeypatch, seams):
    settings = _settings(tmp_path)
    monkeypatch.setattr(config, "load", lambda *a, **k: settings)
    monkeypatch.setattr(verify, "default_seams", lambda: seams)
    _four_workers(monkeypatch)
    return settings


def test_cli_calibrate_writes_the_record_and_exits_0(tmp_path, monkeypatch, capsys):
    settings = _cli_env(tmp_path, monkeypatch, _seams())
    repo = _repo(tmp_path)
    assert verify_cli.dispatch(_cli(["calibrate", "--repo", str(repo)])) == 0
    out = capsys.readouterr().out
    assert "xdist calibration repo: enabled" in out and "serial 60.0s" in out
    assert xdist_calibration.load(settings.state_dir, "repo")["enabled"] is True
    # A fresh record: nothing to do is still exit 0; --force re-runs it.
    assert verify_cli.dispatch(_cli(["calibrate", "--repo", str(repo)])) == 0
    assert "record is fresh" in capsys.readouterr().out
    monkeypatch.setattr(verify, "default_seams", lambda: _seams())
    assert verify_cli.dispatch(_cli(["calibrate", "--repo", str(repo), "--force",
                                     "--json"])) == 0
    assert json.loads(capsys.readouterr().out.split("\n", 1)[1])["enabled"] is True


@pytest.mark.parametrize("which", ["timeout", "crash"])
def test_cli_calibrate_exits_1_on_a_runner_error(tmp_path, monkeypatch, which):
    from agentflow_loop.verify_recipe import TIMED_OUT
    seams = _seams(serial=TIMED_OUT + "\n")
    if which == "crash":
        def boom(cmd, cwd, timeout):
            if "--collect-only" in cmd:
                return 0, COLLECT
            raise RuntimeError("the run seam died")
        seams.run = boom
    _cli_env(tmp_path, monkeypatch, seams)
    assert verify_cli.dispatch(_cli(["calibrate", "--repo", str(_repo(tmp_path))])) == 1


def test_cli_calibrate_without_config_exits_2(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "load", lambda *a, **k: None)
    assert verify_cli.dispatch(_cli(["calibrate", "--repo", str(tmp_path)])) == 2


def test_run_pending_now_defaults_to_the_wall_clock(tmp_path, monkeypatch):
    """A stamp from a moment ago cools the repo with no `now` passed."""
    calls = []
    monkeypatch.setattr(xdist_calibrate_run, "calibrate",
                        lambda root, *a, **k: calls.append(root.name) or {})
    (tmp_path / "ws" / "aaa").mkdir(parents=True)
    xdist_calibration.save(tmp_path / "state", "aaa",
                           {"pending": True, "tried_at": time.time()})
    assert xdist_calibrate_run.run_pending(tmp_path / "ws", tmp_path / "state", "lane",
                                           _settings(tmp_path),
                                           log=lambda line: None) is None
    assert calls == []


def test_a_run_with_no_per_test_output_is_an_error_not_a_diff(tmp_path,
                                                              monkeypatch):
    """A governor kill before -rA's summary leaves no outcomes: that is no
    evidence, so nothing is decided - the record stays pending (stamped
    tried_at, retried after the cooldown) and the CLI exits 1."""
    _four_workers(monkeypatch)
    state = tmp_path / "state"
    xdist_calibration.save(state, "repo", {"pending": True})
    rec = xdist_calibrate_run.calibrate(
        _repo(tmp_path), state, _settings(tmp_path),
        seams=_seams(parallel="<resource-kill: memory>\n"), log=lambda line: None)
    assert rec["error"] is True and "no per-test output" in rec["reason"]
    saved = xdist_calibration.load(state, "repo")
    assert saved["pending"] is True and "enabled" not in saved
    assert isinstance(saved.get("tried_at"), float)
