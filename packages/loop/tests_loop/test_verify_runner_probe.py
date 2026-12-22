"""verify_runner_probe: the xdist probe and the pytest usage-error triage.

RFDGameStudio #279 @00098271 (2026-10-12): the lane appended `-n <workers>` to a
repo whose dev group has no pytest-xdist, pytest exited 4 ("unrecognized
arguments: -n") in seconds, and the lane recorded `not_safe` for a diff that
was never tested. Real git against a local bare origin (test_verify's
helpers); only the suite command and the probe are faked.
"""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import verify, verify_lane, verify_runner_probe as probe_mod
from tests_loop.test_verify import branch, clone, git  # noqa: F401 - clone is a fixture
from tests_loop.test_verify_lane import (  # noqa: F401 - the autouse lock fixture
    _release_held_lane_locks, directive, scan_of)

SUITE = "uv run pytest -q -p no:cacheprovider -rfEs --durations=25 -n 3"
GREEN = "..........\n10 passed in 0.10s\n"
USAGE = ("ERROR: usage: pytest [options] [file_or_dir] [file_or_dir] [...]\n"
         "pytest: error: unrecognized arguments: -n 3\n"
         "  inifile: None\n")
XDIST_MISSING = ("Traceback (most recent call last):\n"
                 "ModuleNotFoundError: No module named 'xdist'\n")


@pytest.fixture(autouse=True)
def _fresh_probe_cache():
    probe_mod._CACHE.clear()
    yield
    probe_mod._CACHE.clear()


def fake_seams(out, code=0, probe=None, seen=None):
    """A seams whose suite run answers (code, out) and whose probe is `probe`
    (None = the seam is absent); `seen` collects the suite commands run."""
    def run(command, cwd, timeout):
        if seen is not None:
            seen.append(command)
        return code, out
    ns = SimpleNamespace(git=verify._git, run=run)
    if probe is not None:
        ns.probe = probe
    return ns


def run_verify(clone_dir, seams):
    branch(clone_dir, "feature", {"lib.py": "y = 2\n"})
    return verify.verify(clone_dir, "feature", suite=SUITE, seams=seams, no_cache=True)


# ---- (1) the probe: -n kept when xdist is importable, dropped when it is not -------------


def test_xdist_present_keeps_the_workers_flag(clone):
    asked, seen = [], []

    def probe(command, cwd, timeout):
        asked.append(command)
        return 0, ""
    rep = run_verify(clone, fake_seams(GREEN, probe=probe, seen=seen))
    assert rep.safe and seen == [SUITE] and rep.suite_workers == 3
    assert asked == ['uv run python -c "import xdist"']
    assert "xdist" not in rep.workers_why


def test_xdist_absent_drops_the_workers_flag_and_says_why(clone):
    seen = []
    rep = run_verify(clone, fake_seams(
        GREEN, probe=lambda c, d, t: (1, XDIST_MISSING), seen=seen))
    assert rep.safe
    assert seen == ["uv run pytest -q -p no:cacheprovider -rfEs --durations=25"]
    assert rep.suite_workers == 1 and rep.suite_cmd == seen[0]
    assert "pytest-xdist is not installed" in rep.workers_why
    assert "pytest-xdist is not installed" in verify.render(rep)


def test_the_probe_uses_the_suites_extra_prefix(clone):
    asked = []
    suite = "uv run --extra dev pytest -q -n 2"
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    verify.verify(clone, "feature", suite=suite, no_cache=True, seams=fake_seams(
        GREEN, probe=lambda c, d, t: asked.append(c) or (0, "")))
    assert asked == ['uv run --extra dev python -c "import xdist"']


def test_an_unreadable_probe_keeps_the_flag(clone):
    seen = []
    rep = run_verify(clone, fake_seams(
        GREEN, probe=lambda c, d, t: (127, "uv: command not found"), seen=seen))
    assert seen == [SUITE] and rep.suite_workers == 3


def test_a_probe_that_raises_keeps_the_flag(clone):
    def boom(command, cwd, timeout):
        raise OSError("no uv")
    seen = []
    run_verify(clone, fake_seams(GREEN, probe=boom, seen=seen))
    assert seen == [SUITE]


def test_no_probe_seam_means_no_probe(clone):
    seen = []
    run_verify(clone, fake_seams(GREEN, seen=seen))
    assert seen == [SUITE]


def test_a_serial_or_foreign_suite_is_never_probed():
    calls = []

    def probe(command, cwd, timeout):
        calls.append(command)
        return 1, XDIST_MISSING
    rep = SimpleNamespace(env_hash="", suite_cmd="", workers_why="")
    seams = SimpleNamespace(probe=probe)
    plain = "uv run pytest -q"
    check = "pwsh scripts/check.ps1 -n 4"
    assert probe_mod.adapt(plain, rep, ".", seams, 60) == plain
    assert probe_mod.adapt(check, rep, ".", seams, 60) == check
    assert calls == []


def test_the_answer_is_cached_per_env_hash():
    calls = []

    def probe(command, cwd, timeout):
        calls.append(command)
        return 1, XDIST_MISSING
    assert probe_mod.xdist_importable(probe, SUITE, ".", "envA") is False
    assert probe_mod.xdist_importable(probe, SUITE, ".", "envA") is False
    assert len(calls) == 1
    assert probe_mod.xdist_importable(probe, SUITE, ".", "envB") is False
    assert len(calls) == 2
    probe_mod.xdist_importable(probe, SUITE, ".", "")        # no hash: never cached
    probe_mod.xdist_importable(probe, SUITE, ".", "")
    assert len(calls) == 4


# ---- (2) a usage error is the runner failing, never a safety verdict ---------------------


def test_exit_4_is_a_verify_error_not_a_not_safe(clone):
    rep = run_verify(clone, fake_seams(USAGE, code=4))
    assert not rep.safe
    assert rep.verify_error.startswith("pytest usage error (exit 4)")
    assert "unrecognized arguments: -n 3" in rep.verify_error
    assert rep.reasons[0].startswith("verify-error: ")
    assert not any("no test summary" in r for r in rep.reasons)
    text = verify.render(rep)
    assert "VERIFY ERROR (no verdict)" in text and "NOT SAFE" not in text
    assert verify_lane._outcome(rep) == "verify-error"


def test_exit_5_is_a_distinct_no_tests_collected_verify_error(clone):
    rep = run_verify(clone, fake_seams("no tests ran in 0.01s\n", code=5))
    assert not rep.safe and "no tests collected" in rep.verify_error
    assert verify_lane._outcome(rep) == "verify-error"


def test_real_failures_are_still_not_safe(clone):
    out = "FAILED t/test_a.py::test_x - boom\n1 failed, 99 passed in 1s\n"
    rep = run_verify(clone, fake_seams(out, code=1))
    assert not rep.safe and rep.verify_error == ""
    assert rep.reasons[0].startswith("1 failed")
    assert verify_lane._outcome(rep) == "not_safe"
    assert "NOT SAFE" in verify.render(rep)


@pytest.mark.parametrize("code", [2, 3, 4, 127])
def test_an_unrecognized_arguments_tail_is_never_not_safe(clone, code):
    rep = run_verify(clone, fake_seams(USAGE, code=code))
    assert rep.safe is False
    assert verify_lane._outcome(rep) != "not_safe"
    assert verify_lane._outcome(rep) == "verify-error"


def test_a_repos_own_check_exiting_4_keeps_its_exit_code_verdict(clone):
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    rep = verify.verify(clone, "feature", suite="pwsh scripts/check.ps1",
                        seams=fake_seams("boom\n", code=4), no_cache=True)
    assert not rep.safe and rep.verify_error == ""
    assert "exited 4" in rep.reasons[0]


def test_the_verify_error_is_in_the_evidence_record(clone, tmp_path):
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    sd = tmp_path / "sd"
    rep = verify.verify(clone, "feature", suite=SUITE, seams=fake_seams(USAGE, code=4),
                        state_dir=sd, no_cache=True)
    record = json.loads(Path(rep.evidence).read_text(encoding="utf-8"))
    assert "unrecognized arguments" in record["suite"]["verify_error"]
    assert record["suite"]["failed"] == 0


# ---- (3) the lane: outcome, payload, and a bounded retry ---------------------------------


def _lane_seams(clone, rep, calls):
    def fake_verify(repo_root, branch_name, base, expected_sha=None):
        calls.append(branch_name)
        return rep
    return SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "D.md")),
        git=verify._git, free_ram=lambda: 20.0, verify=fake_verify)


def test_the_lane_files_a_verify_error_and_retries_it_once_old_enough(clone, tmp_path):
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    directive(clone, "D.md", branch_name="feat")
    sd = tmp_path / "sd"
    rep = verify.Report(branch="feat", reasons=["verify-error: pytest usage error"],
                        verify_error="pytest usage error (exit 4): x")
    calls = []
    seams = _lane_seams(clone, rep, calls)
    first = verify_lane.run_one(tmp_path, sd, "t", seams=seams)
    assert first["outcome"] == "verify-error" and first["safe"] is False
    assert first["verify_error"].startswith("pytest usage error")
    assert verify_lane.run_one(tmp_path, sd, "t", seams=seams) is None   # young: stands
    assert calls == ["feat"]
    path = verify_lane.report_path(sd, "work", "feat", first["sha"])
    old = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")
    path.write_text(json.dumps({**first, "checked_at": old}), encoding="utf-8")
    again = verify_lane.run_one(tmp_path, sd, "t", seams=seams)
    assert again is not None and calls == ["feat", "feat"]               # retried


def test_retry_due_only_for_old_verify_error_reports():
    now = datetime.now(timezone.utc)
    old = (now - timedelta(seconds=probe_mod.RETRY_AFTER_S + 5)).isoformat()
    young = (now - timedelta(seconds=5)).isoformat()
    assert probe_mod.retry_due({"outcome": "verify-error", "checked_at": old}, now)
    assert not probe_mod.retry_due({"outcome": "verify-error", "checked_at": young}, now)
    assert probe_mod.retry_due({"outcome": "verify-error", "checked_at": "junk"}, now)
    assert not probe_mod.retry_due({"outcome": "not_safe", "checked_at": old}, now)
    assert not probe_mod.retry_due({"outcome": "safe", "checked_at": old}, now)
    assert not probe_mod.retry_due(None, now)


_SUITE = "uv run pytest -q"
_SIG = "error: unrecognized arguments: --foo"


def test_run_error_exit1_with_signature_text_stays_a_real_failure():
    out = f"FAILED t.py::test_cli\n{_SIG}\n1 failed, 3 passed"
    assert probe_mod.run_error(_SUITE, 1, out) == ""


def test_run_error_exit4_is_usage_error_and_exit5_is_no_tests():
    assert "usage error (exit 4)" in probe_mod.run_error(_SUITE, 4, "boom")
    assert "no tests collected" in probe_mod.run_error(_SUITE, 5, "")


@pytest.mark.parametrize("code", [2, 3, 127])
def test_run_error_signature_with_runner_exit_codes_is_usage_error(code):
    assert "usage error" in probe_mod.run_error(_SUITE, code, _SIG)


def test_run_error_exit2_without_signature_is_not_verify_error():
    assert probe_mod.run_error(_SUITE, 2, "KeyboardInterrupt\n1 failed") == ""
