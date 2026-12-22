import subprocess
import sys

from devin_cli_mcp import preflight


def _git(tmp_path, *args):
    subprocess.run(["git", *args], cwd=str(tmp_path), check=True, capture_output=True)


def test_passes_on_a_clean_worktree_with_a_working_check(tmp_path, monkeypatch):
    _git(tmp_path, "init")
    monkeypatch.setattr(preflight, "_doctor_ok", lambda: (True, ""))
    # no inner quotes: cmd /c mangles a line that both starts and ends with one
    report = preflight.check(tmp_path, f"{sys.executable} -c pass")
    assert report.ok, report.failures


def test_fails_when_the_check_command_does_not_run(tmp_path, monkeypatch):
    _git(tmp_path, "init")
    monkeypatch.setattr(preflight, "_doctor_ok", lambda: (True, ""))
    report = preflight.check(tmp_path, f"{sys.executable} -c nonsense_name")
    assert not report.ok
    assert any("check command" in f for f in report.failures)


def test_fails_on_a_dirty_worktree(tmp_path, monkeypatch):
    _git(tmp_path, "init")
    (tmp_path / "dirty.txt").write_text("x", encoding="utf-8")
    monkeypatch.setattr(preflight, "_doctor_ok", lambda: (True, ""))
    report = preflight.check(tmp_path, None)
    assert not report.ok
    assert any("uncommitted" in f for f in report.failures)


def test_fails_when_doctor_fails(tmp_path, monkeypatch):
    _git(tmp_path, "init")
    monkeypatch.setattr(preflight, "_doctor_ok", lambda: (False, "config broken"))
    report = preflight.check(tmp_path, None)
    assert not report.ok
    assert any("doctor" in f for f in report.failures)


def test_a_missing_check_command_is_allowed_but_noted(tmp_path, monkeypatch):
    _git(tmp_path, "init")
    monkeypatch.setattr(preflight, "_doctor_ok", lambda: (True, ""))
    report = preflight.check(tmp_path, None)
    assert report.ok


def test_an_ignored_output_path_fails_preflight(tmp_path, monkeypatch):
    _git(tmp_path, "init")
    # .git/info/exclude ignores like .gitignore but never dirties the worktree,
    # which would itself fail preflight and mask what this test is about.
    (tmp_path / ".git" / "info" / "exclude").write_text(
        "ignored-output.md\n", encoding="utf-8"
    )
    monkeypatch.setattr(preflight, "_doctor_ok", lambda: (True, ""))
    report = preflight.check(tmp_path, None, output_paths=["ignored-output.md"])
    assert not report.ok
    assert any("ignored-output.md" in f for f in report.failures)


def test_a_committable_output_path_passes(tmp_path, monkeypatch):
    _git(tmp_path, "init")
    monkeypatch.setattr(preflight, "_doctor_ok", lambda: (True, ""))
    report = preflight.check(tmp_path, None, output_paths=["docs/report.md"])
    assert report.ok, report.failures
