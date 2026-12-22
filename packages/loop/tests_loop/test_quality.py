"""The suite/coverage measurer behind the quality-floor finders.

Every seam is faked: no real subprocess runs here, the "repos" are tmp_path
folders, and the measurement cache lives in a tmp_path state dir.
"""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from agentflow_loop import procs, quality

NOW = datetime(2026, 9, 22, 10, 0)


def seams(git=(0, ""), run=(0, "")):
    """Canned seams: `git` answers every call the same, `run` returns one result."""
    calls = {"git": [], "run": []}

    def _git(root, *args):
        calls["git"].append((root, *args))
        return git

    def _run(command, cwd, timeout):
        calls["run"].append((command, cwd, timeout))
        return run

    return SimpleNamespace(git=_git, run=_run, calls=calls)


ALL_NONE = {"passed": None, "failed": None, "skipped": None, "errors": None}


@pytest.mark.parametrize("output, expected", [
    ("===== 12 passed, 1 failed, 2 skipped, 1 error in 3.2s =====",
     {"passed": 12, "failed": 1, "skipped": 2, "errors": 1}),
    ("10 passed in 0.51s", {"passed": 10, "failed": None, "skipped": None, "errors": None}),
    ("2 failed, 5 passed in 1.0s", {"passed": 5, "failed": 2, "skipped": None, "errors": None}),
    ("3 errors in 0.2s", {"passed": None, "failed": None, "skipped": None, "errors": 3}),
    ("1 failed, 2 skipped in 0.4s", {"passed": None, "failed": 1, "skipped": 2, "errors": None}),
    ("Tests  1639 passed | 35 skipped (1674)",
     {"passed": 1639, "failed": None, "skipped": 35, "errors": None}),
    ("Tests  2 failed | 10 passed (12)",
     {"passed": 10, "failed": 2, "skipped": None, "errors": None}),
])
def test_parse_reads_pytest_and_vitest_summaries(output, expected):
    assert quality.parse(output) == expected


@pytest.mark.parametrize("output", ["", "no counts anywhere", "Tests ran fine", "12 green apples"])
def test_parse_unknown_output_is_all_none(output):
    assert quality.parse(output) == ALL_NONE


def test_a_dirty_checkout_is_never_run(tmp_path):
    sm = seams(git=(0, " M src/foo.py\n"))
    assert quality.run(tmp_path, "fake suite", 60, sm) is None
    assert sm.calls["run"] == []


def test_an_unreadable_checkout_is_never_run(tmp_path):
    sm = seams(git=(128, "fatal: not a git repository\n"))
    assert quality.run(tmp_path, "fake suite", 60, sm) is None
    assert sm.calls["run"] == []


def test_a_clean_checkout_runs_the_command_in_the_repo_root(tmp_path):
    sm = seams(git=(0, ""), run=(1, "the output"))
    assert quality.run(tmp_path, "fake suite", 60, sm) == (1, "the output")
    assert sm.calls["run"] == [("fake suite", tmp_path, 60)]


def repo(tmp_path):
    root = tmp_path / "R"
    root.mkdir()
    return root


def test_the_suite_is_measured_once_then_read_from_the_cache(tmp_path):
    root, state_dir, sm = repo(tmp_path), tmp_path / "state", seams(run=(0, "10 passed"))
    for _ in range(3):
        entry = quality.measure(root, "R", "suite", "fake suite", quality.SUITE_MAX_AGE,
                                state_dir, sm, NOW)
    assert len(sm.calls["run"]) == 1
    assert entry["code"] == 0 and "10 passed" in entry["output"]
    data = json.loads((state_dir / "quality.json").read_text(encoding="utf-8"))
    assert data["R"]["suite"]["code"] == 0


def test_a_stale_suite_entry_is_remeasured(tmp_path):
    root, state_dir, sm = repo(tmp_path), tmp_path / "state", seams()
    quality.measure(root, "R", "suite", "fake suite", quality.SUITE_MAX_AGE, state_dir, sm, NOW)
    quality.measure(root, "R", "suite", "fake suite", quality.SUITE_MAX_AGE, state_dir, sm,
                    NOW + timedelta(days=1, seconds=1))
    assert len(sm.calls["run"]) == 2


def test_the_coverage_interval_is_the_longer_one(tmp_path):
    root, state_dir, sm = repo(tmp_path), tmp_path / "state", seams()
    age = timedelta(days=7)
    quality.measure(root, "R", "coverage", "fake cov", age, state_dir, sm, NOW)
    quality.measure(root, "R", "coverage", "fake cov", age, state_dir, sm,
                    NOW + timedelta(days=3))                     # fresh: no rerun
    assert len(sm.calls["run"]) == 1
    quality.measure(root, "R", "coverage", "fake cov", age, state_dir, sm,
                    NOW + timedelta(days=8))                     # stale: rerun
    assert len(sm.calls["run"]) == 2


def test_a_dirty_checkout_does_not_refresh_a_stale_entry(tmp_path):
    root, state_dir = repo(tmp_path), tmp_path / "state"
    quality.measure(root, "R", "suite", "fake suite", quality.SUITE_MAX_AGE,
                    state_dir, seams(), NOW)
    dirty = seams(git=(0, " M x\n"))
    assert quality.measure(root, "R", "suite", "fake suite", quality.SUITE_MAX_AGE,
                           state_dir, dirty, NOW + timedelta(days=2)) is None
    assert dirty.calls["run"] == []
    # The stale entry stays: the dirty pass did not stamp a fake measurement over it.
    data = json.loads((state_dir / "quality.json").read_text(encoding="utf-8"))
    assert data["R"]["suite"]["at"] == NOW.isoformat(timespec="seconds")


def test_no_command_or_no_state_dir_measures_nothing(tmp_path):
    root, sm = repo(tmp_path), seams()
    assert quality.measure(root, "R", "suite", None, quality.SUITE_MAX_AGE,
                           tmp_path / "state", sm, NOW) is None
    assert quality.measure(root, "R", "suite", "fake suite", quality.SUITE_MAX_AGE,
                           None, sm, NOW) is None
    assert sm.calls["git"] == [] and sm.calls["run"] == []


def test_a_corrupt_cache_is_treated_as_no_measurement(tmp_path):
    root, state_dir = repo(tmp_path), tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "quality.json").write_text("not json", encoding="utf-8")
    sm = seams(run=(0, "ok"))
    entry = quality.measure(root, "R", "suite", "fake suite", quality.SUITE_MAX_AGE,
                            state_dir, sm, NOW)
    assert entry["code"] == 0 and len(sm.calls["run"]) == 1


# --- gaming mode: suite runs drop to below-normal priority while it is on -------


def test_gaming_flag_is_zero_when_the_install_cannot_answer(monkeypatch):
    """A suite run must never break over a missing/unreadable agentflow.toml."""
    monkeypatch.setenv("AGENTFLOW_CONFIG", "/nonexistent/agentflow.toml")
    assert quality._gaming_flag() == 0


def test_gaming_flag_delegates_to_loop_power(monkeypatch):
    from agentflow_loop import config as loop_config, power as loop_power
    monkeypatch.setattr(loop_config, "load", lambda: SimpleNamespace())
    monkeypatch.setattr(loop_power, "priority_flags", lambda settings: 0x00004000)
    assert quality._gaming_flag() == 0x00004000    # BELOW_NORMAL_PRIORITY_CLASS


class _FakeProc:
    """A fake Popen: `run_killing_tree` is what quality.default_seams().run calls now
    (procs.py, tree-killing timeouts), so the seam to fake is Popen, not subprocess.run."""

    def __init__(self, returncode=0, stdout="", stderr=""):
        self._returncode, self._stdout, self._stderr = returncode, stdout, stderr

    def communicate(self, timeout=None):
        return self._stdout, self._stderr

    @property
    def returncode(self):
        return self._returncode


def test_the_suite_subprocess_ors_the_flag_into_creationflags(monkeypatch, tmp_path):
    seen = {}

    def fake_popen(*args, **kwargs):
        seen.update(kwargs)
        return _FakeProc(returncode=0, stdout="1 passed")

    monkeypatch.setattr(procs.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(quality, "_gaming_flag", lambda: 0x00004000)
    assert quality.default_seams().run("fake suite", tmp_path, 60) == (0, "1 passed")
    assert seen["creationflags"] == procs._NO_WINDOW | 0x00004000


def test_the_suite_subprocess_keeps_no_window_alone_when_not_gaming(monkeypatch, tmp_path):
    seen = {}

    def fake_popen(*args, **kwargs):
        seen.update(kwargs)
        return _FakeProc()

    monkeypatch.setattr(procs.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(quality, "_gaming_flag", lambda: 0)
    quality.default_seams().run("fake suite", tmp_path, 60)
    assert seen["creationflags"] == procs._NO_WINDOW
