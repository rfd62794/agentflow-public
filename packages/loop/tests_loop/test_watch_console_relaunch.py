"""`watch_console` — the pythonw/console relaunch planner (Watch Console
Relaunch directive): plan() over synthetic facts only, so no Windows needed."""

import sys
from pathlib import Path

from agentflow_loop import watch_console

EXE = "C:/venv/Scripts/python.exe"
CONSOLE = str(Path(EXE).with_name("python-console.exe"))


class _Stream:
    """A std stream stand-in: isatty() answers, or blows up like a dead one."""

    def __init__(self, ok: bool = True):
        self._ok = ok

    def isatty(self) -> bool:
        if not self._ok:
            raise OSError("no console")
        return True


def _plan(**over) -> watch_console.Plan:
    facts = dict(stdin=_Stream(), stdout=_Stream(), platform="win32",
                 executable=EXE, argv_tail=["watch"], relaunched=False,
                 exists=True)
    facts.update(over)
    return watch_console.plan(**facts)


def test_linux_always_runs():
    assert _plan(platform="linux").action == "run"


def test_windows_with_usable_streams_runs():
    assert _plan().action == "run"


def test_windows_no_console_relaunches_with_the_sibling_exe():
    decided = _plan(stdin=None, stdout=None)
    assert decided.action == "relaunch"
    assert decided.argv == (CONSOLE, "-m", "agentflow_loop.cli", "watch")


def test_windows_no_console_and_no_sibling_refuses_with_the_command():
    decided = _plan(stdin=None, stdout=None, exists=False)
    assert decided.action == "refuse"
    assert "python-console.exe -m agentflow_loop.cli watch" in decided.message


def test_the_relaunched_flag_turns_a_second_relaunch_into_refuse():
    decided = _plan(stdin=None, stdout=None, relaunched=True)
    assert decided.action == "refuse"


def test_an_isatty_that_raises_counts_as_unusable():
    assert _plan(stdin=_Stream(ok=False)).action == "relaunch"


def test_ensure_console_spawns_the_child_and_returns_its_code(tmp_path,
                                                            monkeypatch):
    """Real facts bent by monkeypatch: console-less streams, a fabricated venv
    whose python-console.exe exists, and an injected run that records argv."""
    scripts = tmp_path / "Scripts"
    scripts.mkdir()
    (scripts / "python-console.exe").write_text("", encoding="utf-8")
    monkeypatch.setattr(sys, "__stdin__", None)
    monkeypatch.setattr(sys, "__stdout__", None)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "executable", str(scripts / "python.exe"))
    monkeypatch.delenv(watch_console.RELAUNCHED_ENV, raising=False)
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        seen["env"] = kwargs.get("env")
        return 0

    rc = watch_console.ensure_console(["watch"], run=fake_run)
    assert rc == 0
    assert seen["argv"] == [str(scripts / "python-console.exe"),
                            "-m", "agentflow_loop.cli", "watch"]
    assert seen["env"][watch_console.RELAUNCHED_ENV] == "1"
