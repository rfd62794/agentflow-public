"""quiet_run: one summary line from a noisy run; the log keeps the rest."""

import sys
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import quiet_run as q

PYTEST_OUT = """\
collected 3 items
tests/test_a.py .F.
FAILED tests/test_a.py::test_two - assert 1 == 2
ERROR tests/test_b.py::test_setup - fixture
==== 1 failed, 2 passed, 3 skipped, 1 error in 12.50s ====
"""


def test_pytest_summary_and_ids():
    counts, ids, tool = q.summarize(PYTEST_OUT)
    assert tool == "pytest"
    assert counts == {"failed": 1, "passed": 2, "skipped": 3, "errors": 1}
    assert ids == ["tests/test_a.py::test_two", "tests/test_b.py::test_setup"]


def test_pytest_quiet_form_without_equals():
    counts, _, tool = q.summarize("....\n15189 passed, 20 skipped in 812.30s (0:13:32)\n")
    assert tool == "pytest" and counts == {"passed": 15189, "skipped": 20}


def test_vitest_jest_tap_cargo_tsc():
    assert q.summarize(" Tests  3 failed | 2991 passed | 23 skipped (3017)\n")[0] == \
        {"failed": 3, "passed": 2991, "skipped": 23}
    assert q.summarize("Tests:       1 failed, 41 passed, 42 total\n")[0] == \
        {"failed": 1, "passed": 41}
    counts, ids, tool = q.summarize("not ok 3 - parses mail\n# pass 41\n# fail 1\n")
    assert (tool, counts, ids) == ("tap", {"passed": 41, "failed": 1}, ["parses mail"])
    counts, ids, tool = q.summarize(
        "---- core::golden stdout ----\n"
        "test result: FAILED. 101 passed; 2 failed; 1 ignored; 0 measured\n")
    assert (tool, counts, ids) == ("cargo", {"passed": 101, "failed": 2, "skipped": 1},
                                   ["core::golden"])
    assert q.summarize("Found 3 errors in 2 files.\n")[:1] == ({"errors": 3},)


def test_render_known_red_split_and_caps():
    text = "".join(f"FAILED t.py::t{i}\n" for i in range(12)) + "12 failed in 1.0s\n"
    lines = q.render(1, 75, text, "L", known={"t.py::t0", "t.py::t1"})
    assert lines[0] == "RUN fail exit=1 1m15s pytest failed=12 known_red=2 new=10 log=L"
    assert lines[1] == "- t.py::t2"
    assert len(lines) == 1 + q.MAX_IDS + 1 and lines[-1] == "- (+2 more in log)"


def test_unparsed_failure_shows_a_short_tail():
    lines = q.render(2, 3, "a\nb\nboom: no such file\n", "L")
    assert lines[0] == "RUN fail exit=2 3s counts=? log=L"
    assert lines[-1] == "| boom: no such file"


def test_run_writes_log_and_returns_the_exit_code(tmp_path, capsys):
    log = tmp_path / "run.log"
    code = "print('noise ' * 50); print('2 passed in 0.1s'); raise SystemExit(0)"
    args = SimpleNamespace(command=["--", sys.executable, "-c", code], log=str(log),
                           known=None, label="tier=fast", timeout=60)
    assert q.run(args) == 0
    out = capsys.readouterr().out.splitlines()
    assert len(out) == 1
    assert out[0].startswith("RUN ok exit=0 ") and "tier=fast pytest passed=2" in out[0]
    assert "noise" in log.read_text()


def test_missing_command_and_timeout(tmp_path, capsys):
    assert q.run(SimpleNamespace(command=[], log=None, known=None, label="",
                                 timeout=None)) == 2
    args = SimpleNamespace(command=[sys.executable, "-c", "import time; time.sleep(5)"],
                           log=str(tmp_path / "t.log"), known=None, label="", timeout=0.5)
    assert q.run(args) == 124
    assert "timed out" in (tmp_path / "t.log").read_text()


def test_read_known_skips_comments_and_missing_file(tmp_path):
    f = tmp_path / "k"
    f.write_text("# base red\nt::a\n\nt::b\n")
    assert q.read_known(str(f)) == {"t::a", "t::b"}
    assert q.read_known(str(tmp_path / "nope")) is None


def test_new_is_a_lower_bound_when_ids_were_not_parsed():
    text = " Tests  3 failed | 10 passed (13)\n"
    assert " known_red=0 new=? " in q.render(1, 1, text, "L", known={"x"})[0]
    text = "FAILED t::a\nFAILED t::b\n5 failed in 1.0s\n"
    assert " known_red=1 new=>=1 " in q.render(1, 1, text, "L", known={"t::a"})[0]


def test_default_logs_are_unique(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTFLOW_QUIET_DIR", str(tmp_path))
    assert len({q.default_log() for _ in range(5)}) == 5


def test_timeout_kills_grandchildren(tmp_path):
    import os
    import time
    pidfile = tmp_path / "pid"
    code = ("import subprocess, sys; "
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
            f"open({str(pidfile)!r}, 'w').write(str(p.pid)); p.wait()")
    rc, _, _ = q.execute([sys.executable, "-c", code], str(tmp_path / "l"), timeout=2)
    assert rc == 124
    pid = int(pidfile.read_text())
    time.sleep(0.5)
    if os.name == "posix":
        # a killed grandchild whose parent died may linger as a zombie until
        # init reaps it; a zombie is dead, so only a live state fails
        deadline = time.time() + 5
        alive = True
        while alive and time.time() < deadline:
            try:
                state = Path(f"/proc/{pid}/status").read_text()
                alive = "\nState:\tZ" not in state and "\nState:\tX" not in state
            except FileNotFoundError:
                alive = False
            except OSError:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    alive = False
            if alive:
                time.sleep(0.2)
        assert not alive


def test_only_the_last_pytest_summary_counts_and_ids_keep_spaces():
    text = ("FAILED t.py::t[a b] - AssertionError: x\n"
            "== 3 passed in 1.0s ==\n"                  # a nested or echoed run
            "== 1 failed, 3 passed, 2 subtests passed in 2.0s ==\n")
    counts, ids, tool = q.summarize(text)
    assert tool == "pytest"
    assert counts == {"failed": 1, "passed": 3, "subtests passed": 2}
    assert ids == ["t.py::t[a b]"]


def test_a_signal_to_quiet_ends_the_child_tree(tmp_path):
    import os
    import signal
    import subprocess
    import time
    if os.name != "posix":
        return
    pidfile = tmp_path / "pid"
    child = ("import subprocess, sys; "
             "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
             f"open({str(pidfile)!r}, 'w').write(str(p.pid)); p.wait()")
    code = ("import sys; from agentflow_loop import quiet_run as q; "
            f"q.execute([sys.executable, '-c', {child!r}], {str(tmp_path / 'l')!r})")
    quiet = subprocess.Popen([sys.executable, "-c", code])
    deadline = time.time() + 20
    while not pidfile.exists() or not pidfile.read_text():
        assert time.time() < deadline
        time.sleep(0.1)
    quiet.send_signal(signal.SIGTERM)
    assert quiet.wait(timeout=10) == 128 + signal.SIGTERM
    pid = int(pidfile.read_text())
    deadline = time.time() + 5
    alive = True
    while alive and time.time() < deadline:
        try:
            state = Path(f"/proc/{pid}/status").read_text()
            alive = "\nState:\tZ" not in state and "\nState:\tX" not in state
        except FileNotFoundError:
            alive = False
        if alive:
            time.sleep(0.2)
    assert not alive


def test_background_jobs_end_when_the_command_exits(tmp_path):
    import os
    import time
    if os.name != "posix":
        return
    marker = tmp_path / "leaked"
    cmd = ["sh", "-c", f"(sleep 2; echo leaked > {marker}) & exit 0"]
    rc, _, _ = q.execute(cmd, str(tmp_path / "l"))
    assert rc == 0
    time.sleep(3)
    assert not marker.exists()


def test_log_lines_are_not_ids_and_the_evidence_phrase_never_prints(tmp_path, capsys):
    _, ids, _ = q.summarize("ERROR    root:x.py:5 msg\nFAILED t::a\n== 1 failed in 1s ==\n")
    assert ids == ["t::a"]
    rc = q.run(SimpleNamespace(command=["--", sys.executable, "-c", "print(1)"],
                               log=str(tmp_path / "l"), known=str(tmp_path / "missing"),
                               label="safe-merge: x", timeout=None))
    out = capsys.readouterr().out
    assert rc == 0 and "merge:" not in out
    assert out.splitlines()[-1].startswith("WARN quiet: cannot read --known")
