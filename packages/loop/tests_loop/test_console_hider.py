"""console_hider: the ancestry decision, the event handler, the capped log, the
config switch, the start/supervise path and the doctor row - all over fakes.
No real window is shown, hidden or enumerated here."""

import json
import os
import time
from types import SimpleNamespace

import pytest

from agentflow_loop import config, console_hider as ch, doctor, tick_watchdog

GOOD = """
[install]
name = "test"
workspace = "{ws}"
state_dir = "{sd}"
[approvers]
humans = ["robert"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "org-1"
[accounts.devin]
team_id = "team-1"
"""


def write(tmp_path, text):
    ws, sd = tmp_path / "ws", tmp_path / "state"
    ws.mkdir(exist_ok=True)
    path = tmp_path / "agentflow.toml"
    path.write_text(text.format(ws=ws.as_posix(), sd=sd.as_posix()), encoding="utf-8")
    return path

CONSOLE = "ConsoleWindowClass"


def procs(*rows):
    """{pid: (ppid, name)} from (pid, ppid, name) rows."""
    return {pid: (ppid, name) for pid, ppid, name in rows}


# explorer(1) -> devin.exe(10) -> uv.exe(20) -> python.exe(30) -> conhost-owned console
BACKGROUND = procs((1, 0, "explorer.exe"), (10, 1, "devin.exe"), (20, 10, "uv.exe"),
                   (30, 20, "python.exe"), (31, 30, "conhost.exe"))


def test_background_console_of_an_ide_agent_is_hidden():
    d = ch.decide(31, BACKGROUND)
    assert d.hide is True
    assert (d.client_pid, d.client, d.parent) == (30, "python.exe", "uv.exe")


def test_windows_that_name_the_client_as_the_window_owner_are_handled():
    """Observed on Windows 11: GetWindowThreadProcessId returns the console's
    first client (python.exe), not its conhost.exe."""
    d = ch.decide(30, BACKGROUND)
    assert d.hide is True and (d.client_pid, d.client, d.parent) == (30, "python.exe", "uv.exe")
    tree = procs((1, 0, "explorer.exe"), (5, 1, "WindowsTerminal.exe"), (10, 5, "pwsh.exe"),
                 (30, 10, "python.exe"))
    assert ch.decide(30, tree).hide is False
    assert ch.decide(10, tree).hide is False


def test_a_non_python_spawner_chain_is_hidden_too():
    tree = procs((1, 0, "explorer.exe"), (10, 1, "devin.exe"), (20, 10, "python.exe"),
                 (30, 20, "gcloud.cmd"), (40, 30, "plink.exe"), (41, 40, "conhost.exe"))
    d = ch.decide(41, tree)
    assert d.hide and d.client == "plink.exe" and d.parent == "gcloud.cmd"


@pytest.mark.parametrize("host", ["WindowsTerminal.exe", "wt.exe", "OpenConsole.exe"])
def test_a_terminal_host_anywhere_in_the_ancestry_keeps_the_console(host):
    tree = procs((1, 0, "explorer.exe"), (5, 1, host), (10, 5, "pwsh.exe"), (20, 10, "claude.exe"),
                 (30, 20, "node.exe"), (31, 30, "conhost.exe"))
    d = ch.decide(31, tree)
    assert d.hide is False and "terminal ancestor" in d.reason


def test_an_interactive_shell_from_explorer_keeps_its_descendants_consoles():
    tree = procs((1, 0, "explorer.exe"), (10, 1, "cmd.exe"), (20, 10, "python.exe"),
                 (21, 20, "conhost.exe"))
    assert ch.decide(21, tree).hide is False


def test_a_shell_not_started_from_explorer_is_not_interactive():
    tree = procs((1, 0, "explorer.exe"), (9, 1, "devin.exe"), (10, 9, "cmd.exe"),
                 (20, 10, "python.exe"), (21, 20, "conhost.exe"))
    assert ch.decide(21, tree).hide is True


def test_a_double_clicked_program_keeps_its_console():
    tree = procs((1, 0, "explorer.exe"), (20, 1, "python.exe"), (21, 20, "conhost.exe"))
    d = ch.decide(21, tree)
    assert d.hide is False and "explorer" in d.reason


def test_scheduled_task_and_service_chains_are_hidden():
    tree = procs((1, 0, "services.exe"), (5, 1, "svchost.exe"), (10, 5, "pythonw.exe"),
                 (20, 10, "git.exe"), (21, 20, "conhost.exe"))
    assert ch.decide(21, tree).hide is True


def test_the_overseer_tab_title_is_protected():
    d = ch.decide(31, BACKGROUND, title="AgentFlow Devin Overseer - claude")
    assert d.hide is False and d.reason == "protected title"


def test_only_classic_console_windows_are_ever_candidates():
    d = ch.decide(31, BACKGROUND, window_class="CASCADIA_HOSTING_WINDOW_CLASS")
    assert d.hide is False


@pytest.mark.parametrize("owner,rows", [
    (99, [(30, 20, "python.exe")]),                                    # owner not in snapshot
    (31, [(31, 30, "OpenConsole.exe"), (30, 1, "python.exe")]),        # terminal-host owner
    (31, [(31, 30, "csrss.exe"), (30, 1, "python.exe")]),              # plumbing owner
    (31, [(31, 77, "conhost.exe")]),                                   # client vanished
])
def test_every_doubt_keeps_the_window(owner, rows):
    assert ch.decide(owner, procs(*rows)).hide is False


def test_a_cyclic_or_deep_chain_terminates():
    tree = procs((10, 20, "a.exe"), (20, 10, "b.exe"), (31, 10, "conhost.exe"))
    assert ch.decide(31, tree).hide is False                           # cycle: never reaches a root
    deep = {i: (i + 1, "x.exe") for i in range(1, 500)}
    deep[1000] = (1, "conhost.exe")
    assert ch.decide(1000, deep).hide is False                         # depth cap: unknown, kept
    ok = {i: (i + 1, "x.exe") for i in range(1, 10)}
    ok[10] = (0, "explorer.exe")
    ok[1000] = (1, "conhost.exe")
    assert ch.decide(1000, ok).hide is True


def test_a_dead_direct_parent_keeps_the_window():
    tree = procs((30, 999, "python.exe"), (31, 30, "conhost.exe"))      # 999 exited
    d = ch.decide(31, tree)
    assert d.hide is False and "not a normal root" in d.reason
    assert ch.decide(30, tree).hide is False


def test_a_dead_mid_chain_parent_keeps_the_window():
    tree = procs((10, 999, "devin.exe"), (20, 10, "uv.exe"), (30, 20, "python.exe"))
    assert ch.decide(30, tree).hide is False


@pytest.mark.parametrize("root", ["explorer.exe", "services.exe", "wininit.exe",
                                  "svchost.exe", "userinit.exe"])
def test_a_chain_that_ends_at_a_normal_root_is_hidden(root):
    tree = procs((1, 0, root), (10, 1, "tool.exe"), (30, 10, "plink.exe"))
    assert ch.decide(30, tree).hide is True


def test_a_reused_parent_pid_keeps_the_window():
    """pid 10 now belongs to a process created AFTER the python.exe that names it
    as parent: the real parent is gone, so the chain above it means nothing."""
    tree = procs((1, 0, "explorer.exe"), (10, 1, "devin.exe"), (30, 10, "python.exe"))
    times = {30: 100, 10: 200, 1: 50}
    assert ch.decide(30, tree, created=times.get).hide is False
    times = {30: 100, 10: 60, 1: 50}                                   # parent older: genuine
    assert ch.decide(30, tree, created=times.get).hide is True
    assert ch.decide(30, tree, created=lambda pid: None).hide is True  # unreadable: dead-parent rule only


def test_task_manager_run_new_task_is_an_interactive_launcher():
    direct = procs((1, 0, "explorer.exe"), (5, 1, "taskmgr.exe"), (30, 5, "cmd.exe"))
    assert ch.decide(30, direct).hide is False
    shell = procs((1, 0, "explorer.exe"), (5, 1, "taskmgr.exe"), (10, 5, "powershell.exe"),
                  (30, 10, "python.exe"))
    assert ch.decide(30, shell).hide is False


# --- the handler --------------------------------------------------------------------

class FakeSeams:
    def __init__(self, tree, windows):
        self.tree, self.windows, self.hidden, self.shown = tree, windows, [], []

    def window_info(self, hwnd):
        return self.windows.get(hwnd)

    def procs(self):
        return self.tree

    def hide(self, hwnd):
        self.hidden.append(hwnd)
        return True

    def show(self, hwnd):
        self.shown.append(hwnd)
        return True


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def hider(tmp_path, windows, tree=BACKGROUND, **kw):
    seams = FakeSeams(tree, windows)
    kw.setdefault("clock", Clock())
    return ch.Hider(tmp_path, seams, **kw), seams


def lines(tmp_path):
    return ch.log_path(tmp_path).read_text(encoding="utf-8").splitlines()


def test_handler_hides_logs_and_counts_a_background_console(tmp_path):
    h, seams = hider(tmp_path, {100: (CONSOLE, "a task title", 31)})
    assert h.on_show(100).hide is True
    assert seams.hidden == [100] and h.hidden == 1
    [line] = lines(tmp_path)
    assert " hide pid=30 image=python.exe parent=uv.exe conhost=31 hwnd=100 " in line


def test_handler_ignores_other_window_classes_without_touching_anything(tmp_path):
    h, seams = hider(tmp_path, {7: ("CASCADIA_HOSTING_WINDOW_CLASS", "wt", 5), 8: None})
    assert h.on_show(7) is None and h.on_show(8) is None and h.on_show(9) is None
    assert seams.hidden == [] and not ch.log_path(tmp_path).exists()


def test_handler_keeps_an_interactive_console_and_never_hides_it(tmp_path):
    tree = procs((1, 0, "explorer.exe"), (5, 1, "WindowsTerminal.exe"), (10, 5, "pwsh.exe"),
                 (20, 10, "python.exe"), (21, 20, "conhost.exe"))
    h, seams = hider(tmp_path, {100: (CONSOLE, "pwsh", 21)}, tree)
    assert h.on_show(100).hide is False
    assert seams.hidden == [] and h.kept == 1 and h.hidden == 0
    assert " keep " in lines(tmp_path)[0]


@pytest.mark.parametrize("title", ["", "C:/w/.venv/Scripts/python.exe", '"C:/x/plink.exe"'])
def test_a_background_console_is_hidden_immediately_even_with_a_provisional_title(tmp_path, title):
    h, seams = hider(tmp_path, {100: (CONSOLE, title, 31)})
    assert h.on_show(100).hide is True and seams.hidden == [100]       # t=0: no flash
    h.clock.now = 0.5
    assert h.poll() == 0
    h.clock.now = 2.0                                                  # grace over, still unprotected
    assert h.poll() == 0 and seams.shown == [] and h.hidden == 1
    assert h._watch == {}
    assert [ln.split()[1] for ln in lines(tmp_path)] == ["hide"]


def test_a_protected_title_appearing_in_the_grace_restores_the_window(tmp_path):
    windows = {100: (CONSOLE, "C:/x/python.exe", 31)}
    h, seams = hider(tmp_path, windows)
    h.on_show(100)
    assert seams.hidden == [100]
    windows[100] = (CONSOLE, "AgentFlow Devin Overseer", 31)          # SetConsoleTitle landed
    h.clock.now = 1.0                                                  # inside the grace
    assert h.poll() == 1
    assert seams.shown == [100] and h.restored == 1 and h.hidden == 0
    assert [ln.split()[1] for ln in lines(tmp_path)] == ["hide", "restore"]
    assert "protected title" in lines(tmp_path)[1]
    h.clock.now = 1.2
    assert h.poll() == 0 and seams.shown == [100]                      # watch ended


def test_a_protected_title_after_the_grace_is_too_late_to_restore(tmp_path):
    windows = {100: (CONSOLE, "", 31)}
    h, seams = hider(tmp_path, windows)
    h.on_show(100)
    h.clock.now = 1.6
    h.poll()                                                           # grace over: watch dropped
    windows[100] = (CONSOLE, "AgentFlow Devin Overseer", 31)
    h.clock.now = 2.0
    assert h.poll() == 0 and seams.shown == []


def test_a_kept_window_is_never_hidden_nor_watched(tmp_path):
    tree = procs((1, 0, "explorer.exe"), (5, 1, "WindowsTerminal.exe"), (10, 5, "pwsh.exe"),
                 (20, 10, "python.exe"), (21, 20, "conhost.exe"))
    h, seams = hider(tmp_path, {100: (CONSOLE, "", 21)}, tree)
    assert h.on_show(100).hide is False and seams.hidden == [] and h._watch == {}


def test_a_window_that_vanishes_during_the_grace_is_dropped(tmp_path):
    windows = {100: (CONSOLE, "", 31)}
    h, seams = hider(tmp_path, windows)
    h.on_show(100)
    windows.clear()
    h.clock.now = 0.5
    assert h.poll() == 0 and h._watch == {} and seams.shown == []


def test_dry_run_logs_would_hide_and_hides_nothing(tmp_path):
    h, seams = hider(tmp_path, {100: (CONSOLE, "t", 31)}, dry_run=True)
    h.on_show(100)
    assert seams.hidden == [] and " would-hide " in lines(tmp_path)[0]


def test_a_reshow_of_the_same_window_is_hidden_again_but_logged_once(tmp_path):
    h, seams = hider(tmp_path, {100: (CONSOLE, "t", 31)})
    h.on_show(100)
    h.on_show(100)
    assert seams.hidden == [100, 100] and len(lines(tmp_path)) == 1


def test_a_failing_hide_is_logged_as_failed(tmp_path):
    h, seams = hider(tmp_path, {100: (CONSOLE, "t", 31)})
    seams.hide = lambda hwnd: False
    h.on_show(100)
    assert " hide-failed " in lines(tmp_path)[0] and h.hidden == 0


def test_the_log_is_capped_on_a_line_boundary(tmp_path):
    for i in range(400):
        ch.append_log(tmp_path, f"line {i:04d} " + "x" * 40, cap=4096)
    data = ch.log_path(tmp_path).read_bytes()
    assert len(data) <= 4096 + 100
    rows = data.decode().splitlines()
    assert rows[-1].startswith("line 0399") and all(r.startswith("line ") for r in rows)


def test_append_log_never_raises(tmp_path):
    (tmp_path / "watchdog").write_text("a file where the log directory should be")
    assert ch.append_log(tmp_path, "x") is False


# --- the config switch ----------------------------------------------------------------

def test_enabled_defaults_true_on_windows_and_follows_the_switch(monkeypatch):
    monkeypatch.setattr(ch.os, "name", "nt")
    assert ch.enabled(SimpleNamespace()) is True
    assert ch.enabled(SimpleNamespace(windows={})) is True
    assert ch.enabled(SimpleNamespace(windows={"hide_background_consoles": False})) is False
    assert ch.enabled(SimpleNamespace(windows={"hide_background_consoles": True})) is True
    assert ch.enabled(SimpleNamespace(windows={"hide_background_consoles": "no"})) is True
    monkeypatch.setattr(ch.os, "name", "posix")
    assert ch.enabled(SimpleNamespace(windows={})) is False


def test_the_windows_section_loads_without_a_warning_and_is_off_when_asked(tmp_path, monkeypatch):
    monkeypatch.setattr(ch.os, "name", "nt")
    on = config.load(write(tmp_path, GOOD))
    assert on.windows == {} and ch.enabled(on) is True
    sub = tmp_path / "off"
    sub.mkdir()
    off = config.load(write(sub, GOOD + "\n[windows]\nhide_background_consoles = false\n"))
    assert off.windows == {"hide_background_consoles": False} and ch.enabled(off) is False
    assert not [w for w in off.config_warnings if "windows" in w]
    # the pre-existing [context.windows] table is a different thing and still parses
    ctx = tmp_path / "ctx"
    ctx.mkdir()
    both = config.load(write(ctx, GOOD + "\n[context.windows]\nclaude = 1000\n"))
    assert both.windows == {} and both.context.windows


# --- start / supervise ------------------------------------------------------------------

@pytest.fixture
def nt(monkeypatch):
    monkeypatch.setattr(ch.os, "name", "nt")


def settings(tmp_path, **windows):
    return SimpleNamespace(state_dir=tmp_path, windows=windows)


def test_ensure_running_starts_once_and_then_attaches(tmp_path, nt):
    spawned = []
    alive = lambda pid, *a: pid == 4242                                    # noqa: E731
    s = settings(tmp_path)
    assert ch.ensure_running(s, spawn=lambda: spawned.append(1) or 4242, pid_alive=alive) == "started"
    assert json.loads((tmp_path / ch.PID_FILE).read_text())["pid"] == 4242
    assert ch.ensure_running(s, spawn=lambda: spawned.append(1) or 5, pid_alive=alive) == "already_running"
    assert spawned == [1]


def test_ensure_running_reclaims_a_dead_helper(tmp_path, nt):
    (tmp_path / ch.PID_FILE).write_text(json.dumps({"pid": 111, "started": None}))
    out = ch.ensure_running(settings(tmp_path), spawn=lambda: 222, pid_alive=lambda pid, *a: pid == 222)
    assert out == "reclaimed"
    assert json.loads((tmp_path / ch.PID_FILE).read_text())["pid"] == 222


def test_a_stale_alive_helper_is_killed_and_replaced(tmp_path, nt):
    (tmp_path / ch.PID_FILE).write_text(json.dumps({"pid": 777, "started": None}))
    (tmp_path / ch.HEARTBEAT_FILE).write_text(json.dumps({"at": "2000-01-01T00:00:00+00:00"}))
    alive, killed = {777}, []

    def terminate(pid):
        killed.append(pid)
        alive.discard(pid)
        return True

    def spawn():
        alive.add(888)
        return 888

    out = ch.ensure_running(settings(tmp_path), spawn=spawn,
                            pid_alive=lambda pid, *a: pid in alive, terminate=terminate)
    assert killed == [777] and out == "reclaimed"
    assert json.loads((tmp_path / ch.PID_FILE).read_text())["pid"] == 888


def test_a_stale_helper_that_cannot_be_terminated_is_reported_failed(tmp_path, nt):
    (tmp_path / ch.PID_FILE).write_text(json.dumps({"pid": 777, "started": None}))
    (tmp_path / ch.HEARTBEAT_FILE).write_text(json.dumps({"at": "2000-01-01T00:00:00+00:00"}))
    out = ch.ensure_running(settings(tmp_path), spawn=lambda: pytest.fail("no spawn"),
                            pid_alive=lambda pid, *a: True, terminate=lambda pid: False)
    assert out == "failed"
    assert json.loads((tmp_path / ch.PID_FILE).read_text())["pid"] == 777


def test_terminate_helper_only_kills_our_console_hider():
    killed = []
    ours = r'"C:\x\pythonw.exe" -m agentflow_loop.cli console-hider'
    assert ch.terminate_helper(5, cmdline=lambda pid: ours, kill=lambda pid: killed.append(pid) or True)
    assert killed == [5]
    for other in ("", "notepad.exe", "python.exe -m agentflow_loop.cli tick",
                  "python.exe console-hider.py"):
        assert not ch.terminate_helper(6, cmdline=lambda pid, o=other: o,
                                       kill=lambda pid: pytest.fail("must not kill"))


def test_ensure_running_failed_spawn_releases_the_claim(tmp_path, nt):
    s = settings(tmp_path)
    assert ch.ensure_running(s, spawn=lambda: None) == "failed"
    assert not (tmp_path / ch.PID_FILE).exists()
    assert ch.ensure_running(s, spawn=lambda: 1 / 0) == "failed"
    assert not (tmp_path / ch.PID_FILE).exists()


def test_ensure_running_does_nothing_when_disabled_or_off_windows(tmp_path, nt, monkeypatch):
    spawn = lambda: pytest.fail("must not spawn")                          # noqa: E731
    assert ch.ensure_running(settings(tmp_path, hide_background_consoles=False), spawn=spawn) == "disabled"
    monkeypatch.setattr(ch.os, "name", "posix")
    assert ch.ensure_running(settings(tmp_path), spawn=spawn) == "disabled"


def test_default_spawn_refuses_under_pytest(tmp_path):
    assert ch.default_spawn(settings(tmp_path)) is None


def test_the_tick_watchdog_step_never_raises():
    assert tick_watchdog.ensure_console_hider(SimpleNamespace(), ensure=lambda s: "started") == "started"
    boom = lambda s: 1 / 0                                                 # noqa: E731
    assert tick_watchdog.ensure_console_hider(SimpleNamespace(), ensure=boom) == "failed"


def test_serve_claims_pumps_beats_and_releases(tmp_path, nt):
    seen = {}

    def pump(on_show, tick):
        seen["claimed"] = (tmp_path / ch.PID_FILE).exists()
        assert tick() is False
        on_show(100)

    seams = FakeSeams(BACKGROUND, {100: (CONSOLE, "t", 31)})
    assert ch.serve(settings(tmp_path), seams=seams, pump=pump, reload=lambda: True) == 0
    assert seen["claimed"] and not (tmp_path / ch.PID_FILE).exists()
    assert seams.hidden == [100]
    beat = json.loads((tmp_path / ch.HEARTBEAT_FILE).read_text())
    assert beat["pid"] > 0


def test_serve_exits_when_another_helper_holds_the_pid_file(tmp_path, nt, monkeypatch):
    # The faked os.name == "nt" would route the real pid probe down the Win32 branch;
    # the owner is a live stranger (not our launcher), so say so through the seam.
    from directive_queue_mcp import runner
    monkeypatch.setattr(runner, "pid_alive", lambda pid, proc_started=None: True)
    (tmp_path / ch.PID_FILE).write_text(json.dumps({"pid": os.getppid() + 100000, "started": None}))
    out, naps = [], []
    code = ch.serve(settings(tmp_path), seams=FakeSeams({}, {}), out=out.append,
                    pump=lambda *a: pytest.fail("must not pump"), sleep=naps.append)
    assert code == 0 and "holds the pid file" in out[0]
    assert naps == [ch.CLAIM_RETRY_S] * (ch.CLAIM_ATTEMPTS - 1)          # bounded retry


def test_serve_exits_when_a_non_shim_parent_holds_the_pid_file(tmp_path, nt, monkeypatch):
    # Off a venv trampoline our parent is just another live owner - never overwritten.
    from agentflow_loop import shell_liveness
    from directive_queue_mcp import runner
    monkeypatch.setattr(runner, "pid_alive", lambda pid, proc_started=None: True)
    monkeypatch.setattr(shell_liveness, "_venv_shim", lambda: False)
    (tmp_path / ch.PID_FILE).write_text(json.dumps({"pid": os.getppid(), "started": None}))
    out = []
    code = ch.serve(settings(tmp_path), seams=FakeSeams({}, {}), out=out.append,
                    pump=lambda *a: pytest.fail("must not pump"), sleep=lambda s: None)
    assert code == 0 and "holds the pid file" in out[0]
    assert json.loads((tmp_path / ch.PID_FILE).read_text())["pid"] == os.getppid()


def test_serve_claims_a_pid_file_its_launcher_recorded(tmp_path, nt, monkeypatch):
    # Regression: a venv pythonw.exe is a trampoline. The spawner adopts the launcher's
    # pid, the real helper is its child, and the helper used to read that live owner as
    # "another helper", exit silently, and leave a dead pid for the doctor to flag.
    from agentflow_loop import shell_liveness
    from directive_queue_mcp import runner
    monkeypatch.setattr(runner, "pid_alive", lambda pid, proc_started=None: True)
    monkeypatch.setattr(shell_liveness, "_venv_shim", lambda: True)
    (tmp_path / ch.PID_FILE).write_text(json.dumps({"pid": os.getppid(), "started": None}))
    seen = {}

    def pump(on_show, tick):
        seen["owner"] = json.loads((tmp_path / ch.PID_FILE).read_text())["pid"]

    assert ch.serve(settings(tmp_path), seams=FakeSeams({}, {}), pump=pump,
                    reload=lambda: True) == 0
    assert seen["owner"] == os.getpid()                    # rewritten to the real helper
    assert not (tmp_path / ch.PID_FILE).exists()           # and released on exit


@pytest.fixture
def shim(monkeypatch):
    """A Windows venv trampoline: our own start time is 1000.0."""
    from agentflow_loop import shell_liveness
    monkeypatch.setattr(shell_liveness, "_venv_shim", lambda: True)
    monkeypatch.setattr(shell_liveness, "_proc_started",
                        lambda pid: 1000.0 if pid == os.getpid() else None)


def _alive(pid, started=None):
    return True


def test_claim_adopts_from_a_launcher_that_started_before_us(tmp_path, shim):
    (tmp_path / ch.PID_FILE).write_text(json.dumps({"pid": 4242, "started": 999.5}))
    assert ch.claim(tmp_path, os.getpid(), pid_alive=_alive, parent_pid=4242) is True
    assert json.loads((tmp_path / ch.PID_FILE).read_text())["pid"] == os.getpid()


def test_claim_refuses_a_recycled_parent_pid_held_by_a_newer_helper(tmp_path, shim):
    # The launcher died and its pid now belongs to a live helper that started after us.
    (tmp_path / ch.PID_FILE).write_text(json.dumps({"pid": 4242, "started": 2000.0}))
    assert ch.claim(tmp_path, os.getpid(), pid_alive=_alive, parent_pid=4242) is False
    assert json.loads((tmp_path / ch.PID_FILE).read_text()) == {"pid": 4242, "started": 2000.0}


def test_claim_never_adopts_on_behalf_of_another_pid(tmp_path, shim):
    (tmp_path / ch.PID_FILE).write_text(json.dumps({"pid": 4242, "started": None}))
    assert ch.claim(tmp_path, os.getpid() + 1, pid_alive=_alive, parent_pid=4242) is False
    assert json.loads((tmp_path / ch.PID_FILE).read_text())["pid"] == 4242


def test_serve_retries_until_ensure_running_adopts_its_launcher(tmp_path, nt, shim, monkeypatch):
    # Startup race: the helper claims before ensure_running's adopt(), while the file
    # still names the live tick. It must wait for the adoption rather than exit.
    from directive_queue_mcp import runner
    monkeypatch.setattr(runner, "pid_alive", lambda pid, proc_started=None: True)
    (tmp_path / ch.PID_FILE).write_text(json.dumps({"pid": os.getppid() + 100000, "started": None}))

    def adopt_launcher(_s):
        (tmp_path / ch.PID_FILE).write_text(json.dumps({"pid": os.getppid(), "started": None}))

    seen = {}

    def pump(on_show, tick):
        seen["owner"] = json.loads((tmp_path / ch.PID_FILE).read_text())["pid"]

    assert ch.serve(settings(tmp_path), seams=FakeSeams({}, {}), pump=pump,
                    reload=lambda: True, sleep=adopt_launcher) == 0
    assert seen["owner"] == os.getpid()


def test_serve_stops_when_the_switch_goes_off(tmp_path, nt):
    ticks = iter([0.0, 100.0, 100.0, 100.0])

    def pump(on_show, tick):
        assert tick() is True                                              # config re-check is due

    assert ch.serve(settings(tmp_path), seams=FakeSeams({}, {}), pump=pump,
                    reload=lambda: False, clock=lambda: next(ticks)) == 0
    assert "stop reason" in lines(tmp_path)[-1]


def test_once_prints_a_verdict_per_visible_console():
    seams = FakeSeams(BACKGROUND, {100: (CONSOLE, "t", 31)})
    seams.console_windows = lambda: [100, 101]
    out = []
    got = ch.once(seams, out=out.append)
    assert len(got) == 1 and got[0].hide and " would-hide " in out[0]
    seams.console_windows = lambda: []
    assert ch.once(seams, out=out.append) == []


# --- doctor ---------------------------------------------------------------------------------

def test_doctor_row_reports_running_not_running_stale_and_disabled(tmp_path, nt):
    s = settings(tmp_path)
    [(ok, msg)] = ch.doctor_checks(s)
    assert ok is True and msg.startswith("console hider: not running")

    (tmp_path / ch.PID_FILE).write_text(json.dumps({"pid": 4242, "started": None}))
    [(ok, msg)] = ch.doctor_checks(s, pid_alive=lambda pid, *a: False)
    assert ok is False and "crashed" in msg
    assert doctor._classify(msg, 1)[:2] == ("console_hider", "fail")
    ch.write_heartbeat(tmp_path)
    [(ok, msg)] = ch.doctor_checks(s, pid_alive=lambda pid, *a: True)
    assert ok is True and "running (pid 4242)" in msg

    [(ok, msg)] = ch.doctor_checks(s, pid_alive=lambda pid, *a: True, now=lambda: time.time() + 3600)
    assert ok is False and "heartbeat stale" in msg

    [(ok, msg)] = ch.doctor_checks(settings(tmp_path, hide_background_consoles=False))
    assert ok is True and "disabled" in msg


def test_doctor_row_is_inert_off_windows(tmp_path, monkeypatch):
    monkeypatch.setattr(ch.os, "name", "posix")
    assert ch.doctor_checks(settings(tmp_path))[0][0] is True
