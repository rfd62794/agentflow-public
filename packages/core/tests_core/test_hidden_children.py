"""agentflow_core.hidden_children.install: default CREATE_NO_WINDOW for Popen
children of a console-less Windows process. Popen.__init__ is swapped for a
recorder first, so nothing is ever spawned."""

import subprocess

import pytest

from agentflow_core import hidden_children as hc

NO_WINDOW = 0x08000000
NEW_CONSOLE = 0x00000010
DETACHED = 0x00000008


@pytest.fixture
def recorder(monkeypatch):
    """Popen.__init__ replaced by a recorder; install() will wrap it. Windows
    flag constants are supplied for other platforms."""
    calls = []

    def fake_init(self, *args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(subprocess.Popen, "__init__", fake_init)
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", NO_WINDOW, raising=False)
    monkeypatch.setattr(subprocess, "CREATE_NEW_CONSOLE", NEW_CONSOLE, raising=False)
    monkeypatch.setattr(subprocess, "DETACHED_PROCESS", DETACHED, raising=False)
    monkeypatch.setattr(hc.os, "name", "nt")
    monkeypatch.setattr(hc, "_has_console", lambda: False)
    return calls


def test_install_ors_no_window_into_default_flags(recorder):
    assert hc.install() is True
    subprocess.Popen(["git", "status"])
    assert recorder[-1][1]["creationflags"] == NO_WINDOW


def test_install_keeps_other_flags_and_adds_no_window(recorder):
    hc.install()
    subprocess.Popen(["git"], creationflags=0x200)              # CREATE_NEW_PROCESS_GROUP
    assert recorder[-1][1]["creationflags"] == 0x200 | NO_WINDOW


@pytest.mark.parametrize("flag", [NEW_CONSOLE, DETACHED, NO_WINDOW, NEW_CONSOLE | 0x200])
def test_explicit_console_flags_are_untouched(recorder, flag):
    hc.install()
    subprocess.Popen(["git"], creationflags=flag)
    assert recorder[-1][1]["creationflags"] == flag


def test_positional_creationflags_is_left_to_the_caller(recorder):
    hc.install()
    args = (["git"],) + (None,) * 12 + (0,)                     # creationflags is args[13]
    subprocess.Popen(*args)
    assert "creationflags" not in recorder[-1][1]


def test_install_is_idempotent(recorder):
    assert hc.install() is True
    wrapped = subprocess.Popen.__init__
    assert hc.install() is False
    assert subprocess.Popen.__init__ is wrapped
    subprocess.Popen(["git"])
    assert len(recorder) == 1                                   # wrapped once, not twice


def test_noop_off_windows(recorder, monkeypatch):
    monkeypatch.setattr(hc.os, "name", "posix")
    before = subprocess.Popen.__init__
    assert hc.install() is False
    assert subprocess.Popen.__init__ is before


def test_noop_when_the_process_has_a_console(recorder, monkeypatch):
    monkeypatch.setattr(hc, "_has_console", lambda: True)
    before = subprocess.Popen.__init__
    assert hc.install() is False
    assert subprocess.Popen.__init__ is before


def test_install_never_raises(recorder, monkeypatch):
    def boom():
        raise OSError("no kernel32")
    monkeypatch.setattr(hc, "_has_console", boom)
    assert hc.install() is False
