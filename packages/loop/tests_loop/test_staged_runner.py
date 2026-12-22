"""Staged per-unit test runner: enumeration, records, resume, pause and ledger."""

import csv
import json
import subprocess
import sys
from pathlib import Path

import pytest

from agentflow_loop import cli, config, resources, staged_runner, staged_runner_records

SHA = "a" * 40


def write_settings(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f"""
[install]
name = "t"
workspace = "{ws.as_posix()}"
state_dir = "{(tmp_path / 'state').as_posix()}"
[approvers]
humans = ["robert"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "o"
[accounts.devin]
team_id = "d"
""", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    return config.load()


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@e",
                           *args], check=True, capture_output=True, text=True).stdout


def make_repo(tmp_path, files=None) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    for rel, text in (files or {}).items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "init")
    return repo


def head(repo) -> str:
    return git(repo, "rev-parse", "HEAD").strip()


def clock():
    box = {"now": 0.0}
    return box, lambda: box["now"]


def ok_ram(settings):
    return True, ""


def test_enumerates_one_unit_per_test_file_and_applies_unit_glob(tmp_path):
    repo = make_repo(tmp_path, {
        "tests/test_alpha.py": "def test_a():\n    assert True\n",
        "tests/test_beta.py": "class TestB:\n    def test_b(self):\n        assert True\n",
        "tests/helper.py": "VALUE = 1\n",
    })
    units = staged_runner.enumerate_units(repo, "pytest-files",
                                        pytest_cmd=[sys.executable, "-m", "pytest"])
    assert {u.id for u in units} == {"tests/test_alpha.py", "tests/test_beta.py"}
    assert all(u.kind == "pytest-file" for u in units)
    filtered = staged_runner.enumerate_units(repo, "pytest-files", unit_glob="tests/test_al*.py",
                                           pytest_cmd=[sys.executable, "-m", "pytest"])
    assert [u.id for u in filtered] == ["tests/test_alpha.py"]


def test_pass_and_fail_rows_have_the_schema_rc_secs_and_summary(tmp_path, monkeypatch):
    settings = write_settings(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    units = [staged_runner.Unit("tests/test_pass.py", "pytest-file"),
             staged_runner.Unit("tests/test_fail.py", "pytest-file")]
    box, monotonic = clock()
    outputs = {
        "tests/test_pass.py": (0, 1.25, "1 passed in 1.25s\n"),
        "tests/test_fail.py": (1, 0.5,
                                "FAILED tests/test_fail.py::test_bad - assert False\n"
                                "1 failed in 0.50s\n"),
    }
    calls = []

    def fake_run(cmd, cwd=None, **kw):
        unit = cmd[-1]
        rc, secs, out = outputs[unit]
        box["now"] += secs
        calls.append((cmd, kw))
        return rc, out

    result = staged_runner.run_suite(
        settings, repo, "pytest-files", run_id="rid", units=units, sha=SHA,
        runner=fake_run, monotonic=monotonic, enough_ram=ok_ram, ledger=False)
    assert result.exit_code == 1
    csv_path = result.run_dir / "units.csv"
    with csv_path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        rows = list(reader)
        assert reader.fieldnames == staged_runner.UNIT_FIELDS
    assert [r["status"] for r in rows] == ["PASS", "FAIL"]
    assert rows[0]["rc"] == "0" and rows[0]["secs"] == "1.25"
    assert rows[0]["summary"] == "1 passed in 1.25s"
    assert rows[1]["rc"] == "1" and rows[1]["secs"] == "0.5"
    assert rows[1]["summary"].startswith("FAILED tests/test_fail.py::test_bad")
    assert {r["sha"] for r in rows} == {SHA}
    assert {r["platform"] for r in rows} == {staged_runner.platform_name()}
    json_rows = [json.loads(line) for line in
                 (result.run_dir / "units.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [list(row) for row in json_rows] == [staged_runner.UNIT_FIELDS, staged_runner.UNIT_FIELDS]
    run_doc = json.loads((result.run_dir / "run.json").read_text(encoding="utf-8"))
    assert list(run_doc) == ["run_id", "suite", "repo", "sha", "started", "finished", "totals"]
    assert list(run_doc["totals"]) == ["units", "pass", "fail", "timeout", "skip",
                                       "error", "empty", "unrun", "secs"]
    assert run_doc["totals"] == {"units": 2, "pass": 1, "fail": 1, "timeout": 0,
                                 "skip": 0, "error": 0, "empty": 0, "unrun": 0,
                                 "secs": 1.75}
    assert all(kw["timeout"] == staged_runner.DEFAULT_TIMEOUT_S for _cmd, kw in calls)


def test_timeout_unit_is_recorded_and_the_run_continues(tmp_path, monkeypatch):
    repo = make_repo(tmp_path, {
        "tests/test_00_sleep.py": "import time\n\ndef test_sleep():\n    time.sleep(15)\n",
        "tests/test_99_pass.py": "def test_pass():\n    assert True\n",
    })
    settings = write_settings(tmp_path, monkeypatch)
    result = staged_runner.run_suite(
        settings, repo, "pytest-files", run_id="timeout-rid", timeout_per_unit=6.0,
        pytest_cmd=[sys.executable, "-m", "pytest"], enough_ram=ok_ram, ledger=False)
    rows = staged_runner._read_rows(result.run_dir / "units.csv")
    assert [r["unit"] for r in rows] == ["tests/test_00_sleep.py", "tests/test_99_pass.py"]
    assert [r["status"] for r in rows] == ["TIMEOUT", "PASS"]
    assert rows[0]["rc"] == "-1" and "timed out after" in rows[0]["summary"]
    assert rows[0]["sha"] == head(repo)
    assert result.totals["timeout"] == 1 and result.totals["pass"] == 1
    assert result.exit_code == 1


def test_resume_skips_units_with_completed_rows(tmp_path, monkeypatch):
    settings = write_settings(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = settings.state_dir / "test_runs" / "rid"
    run_dir.mkdir(parents=True)
    first = {"run_id": "rid", "unit": "tests/test_done.py", "kind": "pytest-file",
             "status": "PASS", "rc": 0, "secs": 0.2, "summary": "1 passed",
             "sha": SHA, "platform": staged_runner.platform_name(), "started_utc": "t"}
    staged_runner._append_unit_row(run_dir, first)
    units = [staged_runner.Unit("tests/test_done.py", "pytest-file"),
             staged_runner.Unit("tests/test_new.py", "pytest-file")]
    box, monotonic = clock()
    calls = []

    def fake_run(cmd, cwd=None, **kw):
        calls.append(cmd[-1])
        box["now"] += 0.3
        return 0, "1 passed in 0.3s\n"

    result = staged_runner.run_suite(
        settings, repo, "pytest-files", run_id="rid", resume=True, units=units, sha=SHA,
        runner=fake_run, monotonic=monotonic, enough_ram=ok_ram, ledger=False)
    assert calls == ["tests/test_new.py"]
    assert result.totals["pass"] == 2 and result.exit_code == 0
    rows = staged_runner._read_rows(result.run_dir / "units.csv")
    assert [r["unit"] for r in rows] == ["tests/test_done.py", "tests/test_new.py"]


def test_low_memory_pauses_before_the_next_unit_and_resume_reruns_that_unit(
        tmp_path, monkeypatch):
    settings = write_settings(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    units = [staged_runner.Unit("tests/test_one.py", "pytest-file")]
    low_ram = lambda st: resources.enough_ram(st, free=lambda: 0.0)
    fail_if_run = lambda *a, **kw: (_ for _ in ()).throw(AssertionError("unit ran"))

    paused = staged_runner.run_suite(
        settings, repo, "pytest-files", run_id="rid", units=units, sha=SHA,
        runner=fail_if_run, enough_ram=low_ram, ledger=False)
    assert paused.exit_code == 2 and paused.paused
    rows = staged_runner._read_rows(paused.run_dir / "units.csv")
    assert rows[0]["status"] == "PAUSED" and rows[0]["rc"] == "-1"
    assert "free RAM" in rows[0]["summary"]

    box, monotonic = clock()

    def fake_run(cmd, cwd=None, **kw):
        box["now"] += 0.4
        return 0, "1 passed in 0.4s\n"

    resumed = staged_runner.run_suite(
        settings, repo, "pytest-files", run_id="rid", resume=True, units=units, sha=SHA,
        runner=fake_run, monotonic=monotonic, enough_ram=ok_ram, ledger=False)
    assert resumed.exit_code == 0 and not resumed.paused
    rows = staged_runner._read_rows(paused.run_dir / "units.csv")
    assert [r["status"] for r in rows] == ["PAUSED", "PASS"]
    assert resumed.totals["pass"] == 1


def test_slow_test_and_slow_file_rows_append_to_the_in_repo_ledger(tmp_path, monkeypatch):
    settings = write_settings(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    units = [staged_runner.Unit("tests/test_slow.py", "pytest-file")]
    box, monotonic = clock()
    output = ("6.25s call     tests/test_slow.py::test_slow\n"
              "5.00s call     tests/test_slow.py::test_boundary\n"
              "1 passed in 31.2s\n")

    def fake_run(cmd, cwd=None, **kw):
        box["now"] += 31.2
        return 0, output

    result = staged_runner.run_suite(
        settings, repo, "pytest-files", run_id="rid", units=units, sha=SHA,
        runner=fake_run, monotonic=monotonic, enough_ram=ok_ram, ledger=True)
    assert result.ledger_added == 2
    ledger = repo / "docs" / "state" / "slow-tests.csv"
    with ledger.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        rows = list(reader)
        assert reader.fieldnames == staged_runner_records.LEDGER_FIELDS
    assert [(r["test_or_file"], r["kind"], r["secs"], r["file"], r["sha"]) for r in rows] == [
        ("tests/test_slow.py::test_slow", "test", "6.25", "tests/test_slow.py", SHA),
        ("tests/test_slow.py", "file", "31.2", "tests/test_slow.py", SHA),
    ]
    assert all(r["first_seen_utc"] for r in rows)

    before = ledger.read_text(encoding="utf-8")
    staged_runner.run_suite(settings, repo, "pytest-files", run_id="scratch", units=units,
                          sha=SHA, runner=fake_run, monotonic=monotonic,
                          enough_ram=ok_ram, ledger=False)
    assert ledger.read_text(encoding="utf-8") == before


def test_command_suite_runs_one_fixed_command_as_one_unit(tmp_path, monkeypatch):
    settings = write_settings(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    seen = {}

    def fake_run(cmd, cwd=None, **kw):
        seen.update(cmd=cmd, shell=kw["shell"])
        return 0, "ok\n"

    result = staged_runner.run_suite(
        settings, repo, "command", command="echo ok", run_id="cmd-rid", sha=SHA,
        runner=fake_run, enough_ram=ok_ram, ledger=False)
    row = staged_runner._read_rows(result.run_dir / "units.csv")[0]
    assert seen == {"cmd": "echo ok", "shell": True}
    assert row["unit"] == "echo ok" and row["kind"] == "command" and row["status"] == "PASS"


def test_cli_list_prints_the_unit_plan_without_writing_state(tmp_path, monkeypatch, capsys):
    write_settings(tmp_path, monkeypatch)
    repo = make_repo(tmp_path, {
        "tests/test_alpha.py": "def test_a():\n    assert True\n",
        "tests/test_beta.py": "def test_b():\n    assert True\n",
    })
    monkeypatch.setattr(staged_runner, "DEFAULT_PYTEST_CMD", (sys.executable, "-m", "pytest"))
    rc = cli.main(["test-runner", "run", "--suite", "pytest-files", "--repo", str(repo),
                   "--unit-glob", "tests/*.py", "--list"])
    assert rc == 0
    assert capsys.readouterr().out.splitlines() == ["tests/test_alpha.py", "tests/test_beta.py"]
    assert not (tmp_path / "state" / "test_runs").exists()


def test_cli_exit_codes_are_zero_one_and_two(tmp_path, monkeypatch, capsys):
    write_settings(tmp_path, monkeypatch)

    def outcome(pass_=1, fail=0, timeout=0, error=0, paused=False):
        totals = {"units": 1, "pass": pass_, "fail": fail, "timeout": timeout,
                  "skip": 0, "error": error, "empty": 0, "unrun": 0, "secs": 1.0}
        return staged_runner.RunResult("rid", tmp_path / "run", totals, [], 0, paused)

    outcomes = iter([outcome(), outcome(pass_=0, fail=1), outcome(pass_=0, paused=True)])
    seen = {}
    monkeypatch.setattr(staged_runner, "run_suite",
                        lambda *a, **kw: seen.update(kw) or next(outcomes))
    base = ["test-runner", "run", "--suite", "pytest-files", "--repo", str(tmp_path)]
    assert cli.main([*base, "--ledger", "off"]) == 0
    assert seen["ledger"] is False
    assert cli.main(base) == 1
    assert cli.main(base) == 2
    out = capsys.readouterr().out
    assert ("units=1 pass=1 fail=0 timeout=0 skip=0 error=0 empty=0 unrun=0 "
            "secs=1 ledger=+0") in out


def test_resume_refuses_a_different_commit_for_a_named_run(tmp_path, monkeypatch):
    """--run-id reuse across commits must fail loudly, never mix units."""
    settings = write_settings(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = settings.state_dir / "test_runs" / "rid"
    run_dir.mkdir(parents=True)
    staged_runner._append_unit_row(run_dir, {
        "run_id": "rid", "unit": "tests/test_done.py", "kind": "pytest-file",
        "status": "PASS", "rc": 0, "secs": 0.2, "summary": "1 passed",
        "sha": SHA, "platform": staged_runner.platform_name(), "started_utc": "t"})
    units = [staged_runner.Unit("tests/test_done.py", "pytest-file")]
    other = "b" * 40
    with pytest.raises(staged_runner.TestRunnerError, match="refusing to resume"):
        staged_runner.run_suite(
            settings, repo, "pytest-files", run_id="rid", resume=True, units=units,
            sha=other, runner=lambda *a, **kw: (0, ""), enough_ram=ok_ram, ledger=False)
    # Same sha resumes fine.
    result = staged_runner.run_suite(
        settings, repo, "pytest-files", run_id="rid", resume=True, units=units,
        sha=SHA, runner=lambda *a, **kw: (0, "1 passed\n"), enough_ram=ok_ram,
        ledger=False)
    assert result.exit_code == 0


def test_unit_counts_must_sum_to_the_collected_plan(tmp_path, monkeypatch):
    """A planned unit with no terminal row is an incomplete run: exit 1."""
    settings = write_settings(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    dup = staged_runner.Unit("tests/test_dup.py", "pytest-file")
    result = staged_runner.run_suite(
        settings, repo, "pytest-files", run_id="rid", units=[dup, dup], sha=SHA,
        runner=lambda *a, **kw: (0, "1 passed in 0.1s\n"), enough_ram=ok_ram,
        ledger=False)
    assert result.totals["units"] == 2 and result.totals["pass"] == 1
    assert result.totals["unrun"] == 1 and result.exit_code == 1


def test_empty_collection_is_a_distinct_failure_not_a_skip(tmp_path, monkeypatch):
    settings = write_settings(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    units = [staged_runner.Unit("tests/test_nothing.py", "pytest-file")]

    def no_tests(cmd, cwd=None, **kw):
        return 5, "no tests ran in 0.01s\n"

    result = staged_runner.run_suite(
        settings, repo, "pytest-files", run_id="rid", units=units, sha=SHA,
        runner=no_tests, enough_ram=ok_ram, ledger=False)
    row = staged_runner._read_rows(result.run_dir / "units.csv")[0]
    assert row["status"] == "EMPTY" and row["rc"] == "5"
    assert result.totals["empty"] == 1 and result.totals["skip"] == 0
    assert result.exit_code == 1

    # A plan that collects zero units is a loud failure, not a pass.
    with pytest.raises(staged_runner.TestRunnerError, match="collected no units"):
        staged_runner.run_suite(
            settings, repo, "pytest-files", run_id="empty", units=[], sha=SHA,
            runner=no_tests, enough_ram=ok_ram, ledger=False)


def test_unit_glob_flows_through_run_and_resume(tmp_path, monkeypatch):
    settings = write_settings(tmp_path, monkeypatch)
    repo = make_repo(tmp_path, {
        "tests/test_alpha.py": "def test_a():\n    assert True\n",
        "tests/test_beta.py": "def test_b():\n    assert True\n",
    })
    pytest_cmd = [sys.executable, "-m", "pytest"]
    first = staged_runner.run_suite(
        settings, repo, "pytest-files", run_id="rid", unit_glob="tests/test_a*.py",
        pytest_cmd=pytest_cmd, enough_ram=ok_ram, ledger=False)
    assert first.totals["units"] == 1 and first.totals["pass"] == 1
    assert first.exit_code == 0
    # Resuming the same glob skips the recorded unit; widening the plan runs
    # only the newly collected unit.
    again = staged_runner.run_suite(
        settings, repo, "pytest-files", run_id="rid", resume=True,
        unit_glob="tests/test_*.py", pytest_cmd=pytest_cmd, enough_ram=ok_ram,
        ledger=False)
    assert again.totals["units"] == 2 and again.totals["pass"] == 2
    assert again.totals["unrun"] == 0 and again.exit_code == 0


def test_a_unit_dropped_from_the_plan_fails_the_run(tmp_path, monkeypatch):
    """The collector's total is ground truth: a plan missing a unit must fail."""
    settings = write_settings(tmp_path, monkeypatch)
    repo = make_repo(tmp_path, {
        "tests/test_alpha.py": "def test_a():\n    assert True\n",
        "tests/test_beta.py": "def test_b():\n    assert True\n",
    })
    plan = staged_runner.enumerate_units(
        repo, "pytest-files", pytest_cmd=[sys.executable, "-m", "pytest"])
    assert plan.expected_tests == 2
    dropped = staged_runner.UnitPlan(
        list(plan[:-1]), expected_tests=plan.expected_tests,
        accounted_tests=plan.accounted_tests)
    with pytest.raises(staged_runner.TestRunnerError, match="does not account"):
        staged_runner.run_suite(
            settings, repo, "pytest-files", run_id="rid", units=dropped, sha=SHA,
            pytest_cmd=[sys.executable, "-m", "pytest"], enough_ram=ok_ram,
            ledger=False)


def test_unit_glob_matching_nothing_fails_run_and_list(tmp_path, monkeypatch, capsys):
    settings = write_settings(tmp_path, monkeypatch)
    repo = make_repo(tmp_path, {
        "tests/test_alpha.py": "def test_a():\n    assert True\n",
    })
    pytest_cmd = [sys.executable, "-m", "pytest"]
    monkeypatch.setattr(staged_runner, "DEFAULT_PYTEST_CMD", tuple(pytest_cmd))
    with pytest.raises(staged_runner.TestRunnerError, match="collected no units"):
        staged_runner.run_suite(
            settings, repo, "pytest-files", run_id="rid",
            unit_glob="tests/test_zzz*.py", pytest_cmd=pytest_cmd,
            enough_ram=ok_ram, ledger=False)
    # --list on the same empty plan fails nonzero instead of printing nothing.
    rc = cli.main(["test-runner", "run", "--suite", "pytest-files", "--repo",
                   str(repo), "--unit-glob", "tests/test_zzz*.py", "--list"])
    assert rc == 2
    assert "collected no units" in capsys.readouterr().err


def test_unit_glob_rejects_parent_traversal_and_absolute_paths(tmp_path, monkeypatch):
    write_settings(tmp_path, monkeypatch)
    repo = make_repo(tmp_path, {
        "tests/test_alpha.py": "def test_a():\n    assert True\n",
    })
    pytest_cmd = [sys.executable, "-m", "pytest"]
    for bad in ("../*.py", "tests/../../outside.py", "C:/Windows/*.py", "/etc/*.py"):
        with pytest.raises(staged_runner.TestRunnerError, match="repo-relative"):
            staged_runner.enumerate_units(repo, "pytest-files", unit_glob=bad,
                                          pytest_cmd=pytest_cmd)


def test_resume_retries_units_whose_latest_status_is_not_a_pass(tmp_path, monkeypatch):
    """FAIL/TIMEOUT/ERROR/EMPTY are retryable; only PASS/SKIP are skipped."""
    settings = write_settings(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = settings.state_dir / "test_runs" / "rid"
    run_dir.mkdir(parents=True)
    for status in ("FAIL", "TIMEOUT", "ERROR", "EMPTY"):
        staged_runner._append_unit_row(run_dir, {
            "run_id": "rid", "unit": f"tests/test_{status.lower()}.py",
            "kind": "pytest-file", "status": status, "rc": 1, "secs": 0.1,
            "summary": status.lower(), "sha": SHA,
            "platform": staged_runner.platform_name(), "started_utc": "t"})
    staged_runner._append_unit_row(run_dir, {
        "run_id": "rid", "unit": "tests/test_pass.py", "kind": "pytest-file",
        "status": "PASS", "rc": 0, "secs": 0.1, "summary": "1 passed", "sha": SHA,
        "platform": staged_runner.platform_name(), "started_utc": "t"})
    units = [staged_runner.Unit(f"tests/test_{s.lower()}.py", "pytest-file")
             for s in ("FAIL", "TIMEOUT", "ERROR", "EMPTY", "PASS")]
    calls = []

    def fake_run(cmd, cwd=None, **kw):
        calls.append(cmd[-1])
        return 0, "1 passed in 0.1s\n"

    result = staged_runner.run_suite(
        settings, repo, "pytest-files", run_id="rid", resume=True, units=units,
        sha=SHA, runner=fake_run, enough_ram=ok_ram, ledger=False)
    # The PASS unit is skipped; every non-pass unit is retried.
    assert calls == ["tests/test_fail.py", "tests/test_timeout.py",
                     "tests/test_error.py", "tests/test_empty.py"]
    assert result.totals["pass"] == 5 and result.exit_code == 0


def test_records_redact_env_secret_values(tmp_path, monkeypatch):
    """A secret on a command line or in a failure summary never reaches the CSV."""
    settings = write_settings(tmp_path, monkeypatch)
    monkeypatch.setenv("STAGED_TEST_TOKEN", "s3cr3t-value-12345")
    repo = tmp_path / "repo"
    repo.mkdir()
    secret = "s3cr3t-value-12345"

    def fake_run(cmd, cwd=None, **kw):
        return 1, f"FAILED cmd - token {secret} rejected\n"

    result = staged_runner.run_suite(
        settings, repo, "command", command=f"deploy --token {secret}",
        run_id="rid", sha=SHA, runner=fake_run, enough_ram=ok_ram, ledger=False)
    csv_text = (result.run_dir / "units.csv").read_text(encoding="utf-8")
    jsonl_text = (result.run_dir / "units.jsonl").read_text(encoding="utf-8")
    assert secret not in csv_text and secret not in jsonl_text
    row = staged_runner._read_rows(result.run_dir / "units.csv")[0]
    assert row["unit"] == "deploy --token ***"
    assert "***" in row["summary"] and secret not in row["summary"]


def test_ledger_warns_once_when_the_ledger_path_is_gitignored(tmp_path, monkeypatch, capsys):
    settings = write_settings(tmp_path, monkeypatch)
    repo = make_repo(tmp_path, {".gitignore": "docs/state/\n"})
    units = [staged_runner.Unit("tests/test_one.py", "pytest-file")]

    def runner(cmd, cwd=None, **kw):
        if isinstance(cmd, list) and cmd and cmd[0] == "git":
            return subprocess.run(cmd, cwd=cwd, capture_output=True,
                                  text=True).returncode, ""
        return 0, "1 passed in 0.1s\n"

    staged_runner.run_suite(
        settings, repo, "pytest-files", run_id="rid", units=units, sha=SHA,
        runner=runner, enough_ram=ok_ram, ledger=True)
    assert "gitignored" in capsys.readouterr().err


def test_collected_counts_dedupe_nodeids_but_keep_parametrized_ids():
    out = ("tests/test_a.py::test_x[1]\n"
           "tests/test_a.py::test_x[2]\n"
           "tests/test_a.py::test_x[1]\n"
           "2 tests collected in 0.10s\n")
    order, counts = staged_runner._collected_counts(out)
    assert order == ["tests/test_a.py"] and counts == {"tests/test_a.py": 2}
    assert staged_runner._collect_total(out) == 2


def test_parametrized_ids_make_expected_tests_equal_the_reported_total(
        tmp_path, monkeypatch):
    repo = make_repo(tmp_path, {
        "tests/test_param.py": (
            "import pytest\n\n"
            "@pytest.mark.parametrize('n', [1, 2, 3])\n"
            "def test_p(n):\n    assert n\n"),
        "tests/test_plain.py": "def test_a():\n    assert True\n",
    })
    plan = staged_runner.enumerate_units(
        repo, "pytest-files", pytest_cmd=[sys.executable, "-m", "pytest"])
    # 3 parametrized items + 1 plain = pytest's reported total of 4.
    assert plan.expected_tests == 4
    assert {u.id: u.collected for u in plan} == {
        "tests/test_param.py": 3, "tests/test_plain.py": 1}
    assert sum(u.collected for u in plan) == plan.expected_tests


def test_resume_with_a_narrower_glob_reports_only_the_plan(tmp_path, monkeypatch):
    """units/tally are plan-scoped: a narrower --unit-glob counts only its units."""
    settings = write_settings(tmp_path, monkeypatch)
    repo = make_repo(tmp_path, {
        "tests/test_alpha.py": "def test_a():\n    assert True\n",
        "tests/test_beta.py": "def test_b():\n    assert True\n",
    })
    pytest_cmd = [sys.executable, "-m", "pytest"]
    full = staged_runner.run_suite(
        settings, repo, "pytest-files", run_id="rid", pytest_cmd=pytest_cmd,
        enough_ram=ok_ram, ledger=False)
    assert full.totals["units"] == 2 and full.totals["pass"] == 2
    narrow = staged_runner.run_suite(
        settings, repo, "pytest-files", run_id="rid", resume=True,
        unit_glob="tests/test_a*.py", pytest_cmd=pytest_cmd,
        enough_ram=ok_ram, ledger=False)
    # The plan is the glob's one unit; beta's recorded row stays in units.csv
    # but does not count toward this run's totals.
    assert narrow.totals["units"] == 1 and narrow.totals["pass"] == 1
    assert narrow.totals["unrun"] == 0 and narrow.exit_code == 0
    rows = staged_runner._read_rows(narrow.run_dir / "units.csv")
    assert {r["unit"] for r in rows} == {"tests/test_alpha.py", "tests/test_beta.py"}
