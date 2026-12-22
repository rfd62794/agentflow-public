import json
import logging
import re
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from directive_queue_mcp import config, runner
from directive_queue_mcp.venv_console import restore_venv_console
from tests_queue.conftest import run_git


def test_prompt_is_single_line_and_names_everything(tmp_path):
    prompt = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md", "directive/demo-d", tmp_path / "wt")
    assert "\n" not in prompt
    for needle in (str(tmp_path / "d.md"), "directive/demo-d", str(tmp_path / "wt"), "set_directive_status", "Review", "Blocked"):
        assert needle in prompt
    assert "never merge" in prompt


def test_tobor_prompt_has_no_branch_rules(tmp_path):
    prompt = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md", None, tmp_path)
    assert "branch" not in prompt.lower()


def test_prompt_no_servers_rule_for_code_agents(tmp_path):
    prompt = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md", "directive/demo-d", tmp_path / "wt")
    assert "\n" not in prompt
    assert "Do not start servers, background processes or interactive smoke tests" in prompt
    assert "verify with the test suite instead" in prompt
    assert "status='Blocked'" in prompt
    assert "refused command in note" in prompt


def test_prompt_has_the_scratch_and_serial_call_rules(tmp_path):
    prompt = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md", "directive/demo-d", tmp_path / "wt")
    assert "\n" not in prompt
    assert "Never create a file you would need to delete; scratch goes under .devin-scratch/ and stays." in prompt
    assert "Run one command per call when any of them might be refused; a refusal cancels the parallel calls with it." in prompt


def test_tobor_prompt_has_neither_new_rule(tmp_path):
    prompt = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md", None, tmp_path)
    # Assert on the rule's own words, not the bare token: a basetemp under a
    # *-scratch dir (dispatch_scratch, .devin-scratch) puts "scratch" into the
    # embedded directive path and false-positives the loose substring check.
    assert "scratch goes under .devin-scratch/" not in prompt
    assert "parallel calls" not in prompt.lower()


def test_prompt_requires_simple_one_at_a_time_commands(tmp_path):
    prompt = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md", "directive/demo-d", tmp_path / "wt")
    assert "one at a time" in prompt
    assert "no && or ; chains" in prompt and "no heredocs" in prompt
    assert 'git commit -m "<one line>"' in prompt


def test_tobor_prompt_has_no_no_servers_rule(tmp_path):
    prompt = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md", None, tmp_path)
    assert "Do not start servers" not in prompt


def test_devin_prompt_includes_granted_surface(tmp_path):
    prompt = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md", "directive/demo-d", tmp_path / "wt", agent="devin")
    assert "You may run:" in prompt or "You may call:" in prompt or "You may " in prompt
    assert "ENDS the run" in prompt
    assert "Exec(uv run pytest)" not in prompt  # inner prefix only
    assert "uv run pytest" in prompt


def test_claude_prompt_does_not_include_granted_surface(tmp_path):
    prompt = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md", "directive/demo-d", tmp_path / "wt", agent="claude")
    assert "ENDS the run" not in prompt


def test_devin_prompt_appends_extra_allow_to_granted_surface(tmp_path):
    prompt = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md", "directive/demo-d",
                                  tmp_path / "wt", agent="devin", extra_allow=["Exec(uv run foo)"])
    assert "uv run foo" in prompt


def test_prompt_names_already_merged_prerequisites(tmp_path):
    """A dispatch happens only after the Depends-on gate found every entry
    satisfied - the prompt now says so, so the run does not burn its two refusal
    strikes re-verifying them with git merge-base/diff probes."""
    prompt = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md", "directive/demo-d",
                                 tmp_path / "wt",
                                 depends_on=("X_Directive.md", "Y_Directive.md"))
    assert "X_Directive.md" in prompt and "Y_Directive.md" in prompt
    assert "already confirmed merged" in prompt
    assert "do not re-verify" in prompt


def test_prompt_without_depends_on_is_unchanged(tmp_path):
    """depends_on=() is the default and adds nothing - a no-deps dispatch's
    prompt is byte-for-byte what it was before the parameter existed."""
    default = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md", "directive/demo-d",
                                  tmp_path / "wt")
    explicit = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md", "directive/demo-d",
                                   tmp_path / "wt", depends_on=())
    assert explicit == default
    assert "confirmed merged" not in explicit


def test_prompt_carries_the_lessons_block(tmp_path):
    """§7a: a free/SWE-2 dispatch's prompt ends with the rendered silver-row
    lessons under their own heading."""
    prompt = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md", "directive/demo-d",
                                 tmp_path / "wt",
                                 lessons="Refused (`R/D.md`): `git merge` - Rejected")
    assert "Lessons from past attempts on similar work:" in prompt
    assert "Refused (`R/D.md`): `git merge` - Rejected" in prompt


def test_prompt_without_lessons_is_unchanged(tmp_path):
    """lessons="" is the default and adds nothing - a paid-Devin or Claude
    dispatch's prompt is byte-for-byte what it was before the parameter."""
    default = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md", "directive/demo-d",
                                  tmp_path / "wt")
    explicit = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md", "directive/demo-d",
                                   tmp_path / "wt", lessons="")
    assert explicit == default
    assert "Lessons from past attempts" not in explicit


def test_prompt_renders_depends_on_and_lessons_together(tmp_path):
    """The depends_on and lessons additions compose: both sections render,
    lessons appended after - neither overwrites the other."""
    prompt = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md", "directive/demo-d",
                                 tmp_path / "wt", depends_on=("A_Directive.md",),
                                 lessons="LESSONS-BLOCK")
    assert "confirmed merged" in prompt and "A_Directive.md" in prompt
    assert "Lessons from past attempts on similar work:" in prompt
    assert "LESSONS-BLOCK" in prompt
    assert prompt.index("confirmed merged") < prompt.index("Lessons from past attempts")


def test_prompt_has_environment_facts_before_probe_rule(tmp_path):
    """ENVIRONMENT_FACTS must come before PROBE_RULE so Devin knows the environment
    is ready and should not probe with interpreter one-liners."""
    prompt = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md", "directive/demo-d",
                                 tmp_path / "wt")
    assert "\n" not in prompt
    # ENVIRONMENT_FACTS content checks
    assert "The environment is ready" in prompt
    assert "already installed in this worktree" in prompt
    assert "Don't check versions or installed packages" in prompt
    assert "uv run python --version" in prompt
    # Order check: ENVIRONMENT_FACTS comes before PROBE_RULE
    env_facts_idx = prompt.find("The environment is ready")
    probe_rule_idx = prompt.find("READ FIRST - the #1 cause of a dead run")
    assert env_facts_idx > 0 and probe_rule_idx > 0
    assert env_facts_idx < probe_rule_idx


def test_tobor_prompt_has_no_environment_facts(tmp_path):
    """Tobor (OpenClaw) does not get branch rules, so ENVIRONMENT_FACTS (a branch-time
    rule) must not be in its prompt."""
    prompt = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md", None, tmp_path)
    assert "branch" not in prompt.lower()
    assert "The environment is ready" not in prompt


def test_the_prompt_names_the_shell_edit_and_process_probe_refusals(tmp_path):
    """2026-09-27: two refusal classes killed runs the prompt never named - a
    shell in-place edit (`sed -i`) and a machine-state probe (`Get-Process`).
    Both are terminal in a headless run, so ENVIRONMENT_FACTS names them, and
    PROBE_RULE's worked example moves off Get-Process so it can't read as
    permission to run it."""
    prompt = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md", "directive/demo-d",
                                 tmp_path / "wt")
    assert "sed -i" in prompt
    assert "Never edit through the shell" in prompt
    assert "Never probe processes" in prompt
    assert "Get-Process" in prompt
    assert "write that in the Status row" in prompt
    assert "Get-Process -Id 1234" not in prompt
    # Tobor gets no branch rules - the probe wording must not leak into its prompt.
    tobor = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md", None, tmp_path)
    assert "Never probe processes" not in tobor


def test_claude_command(tmp_path):
    cmd = runner.build_command("claude", "C:/bin/claude.exe", "do it", tmp_path / "m.json")
    assert cmd[:3] == ["C:/bin/claude.exe", "-p", "do it"]
    assert cmd[cmd.index("--permission-mode") + 1] == config.CLAUDE_PERMISSION_MODE
    assert cmd[cmd.index("--mcp-config") + 1] == str(tmp_path / "m.json")
    assert "--strict-mcp-config" in cmd
    assert "Bash(git commit:*)" in cmd


def test_claude_command_with_a_model_gets_the_flag(tmp_path):
    """The lane's launch difference (§3.1): `claude --model <slug>`."""
    cmd = runner.build_command("claude", "C:/bin/claude.exe", "do it", tmp_path / "m.json",
                               model="claude-haiku-4-5-20251001")
    assert cmd[cmd.index("--model") + 1] == "claude-haiku-4-5-20251001"


def test_claude_command_without_a_model_has_no_flag(tmp_path):
    cmd = runner.build_command("claude", "C:/bin/claude.exe", "do it", tmp_path / "m.json")
    assert "--model" not in cmd


def test_claude_lane_counts_tallies_only_live_laned_runs():
    """The allowance half of the counter (§3.3): live claude run records keyed
    by lane; dead pids, non-claude agents and pre-lanes records all skip."""
    live = lambda pid, proc_started=None: pid in (1, 2, 4)
    records = {
        ("r", "a.md"): {"agent": "claude", "pid": 1, "proc_started": 1.0, "lane": "sonnet"},
        ("r", "b.md"): {"agent": "claude-laptop", "pid": 2, "proc_started": 1.0,
                        "lane": "haiku"},
        ("r", "c.md"): {"agent": "claude", "pid": 9, "proc_started": 1.0, "lane": "opus"},
        ("r", "d.md"): {"agent": "devin", "pid": 4, "proc_started": 1.0, "lane": "cheap"},
        ("r", "e.md"): {"agent": "claude", "pid": 4, "proc_started": 1.0},
    }
    assert runner.claude_lane_counts(last_runs_fn=lambda: records, pid_check=live) \
        == {"sonnet": 1, "haiku": 1}


def test_devin_command():
    cmd = runner.build_command("devin", "C:/devin.exe", "do it", None)
    assert cmd == ["C:/devin.exe", "-p", "do it", "--permission-mode", config.DEVIN_PERMISSION_MODE, "--respect-workspace-trust", "false"]


def test_devin_command_with_devin_config_adds_flag(tmp_path):
    devin_config = tmp_path / "run.devin.json"
    cmd = runner.build_command("devin", "C:/devin.exe", "do it", None, devin_config)
    assert cmd[:7] == [
        "C:/devin.exe", "-p", "do it", "--permission-mode", config.DEVIN_PERMISSION_MODE,
        "--respect-workspace-trust", "false",
    ]
    assert "--config" in cmd
    assert cmd[cmd.index("--config") + 1] == str(devin_config)


def test_devin_command_with_a_model_gets_the_flag(tmp_path):
    """The cheap lane's launch difference: `devin --model <slug>` - the flag
    devin_cli_mcp's adapter verified against the installed CLI."""
    devin_config = tmp_path / "run.devin.json"
    cmd = runner.build_command("devin", "C:/devin.exe", "do it", None, devin_config,
                               model="swe-1")
    assert cmd[cmd.index("--model") + 1] == "swe-1"


def test_devin_command_without_a_model_has_no_flag(tmp_path):
    cmd = runner.build_command("devin", "C:/devin.exe", "do it", None,
                               tmp_path / "run.devin.json", model=None)
    assert "--model" not in cmd


def test_tobor_command():
    assert runner.build_command("tobor", "C:/openclaw.cmd", "do it", None) == ["C:/openclaw.cmd", "agent", "--agent", "main", "-m", "do it"]


def test_unknown_agent_rejected():
    with pytest.raises(runner.RunnerError, match="unknown agent"):
        runner.build_command("gemini", "x", "p", None)


def test_host_scoped_claude_agents_build_the_claude_command(tmp_path):
    cmd = runner.build_command("claude-tower", "C:/bin/claude.exe", "do it", tmp_path / "m.json")
    assert cmd[:3] == ["C:/bin/claude.exe", "-p", "do it"]
    assert cmd[cmd.index("--mcp-config") + 1] == str(tmp_path / "m.json")
    assert "--strict-mcp-config" in cmd


def test_host_scoped_devin_agents_build_the_devin_command(tmp_path):
    cmd = runner.build_command("devin-tower", "C:/devin.exe", "do it", None)
    assert cmd == ["C:/devin.exe", "-p", "do it", "--permission-mode",
                   config.DEVIN_PERMISSION_MODE, "--respect-workspace-trust", "false"]


def test_resolve_cli_maps_host_scoped_names_to_the_claude_cli(monkeypatch):
    monkeypatch.setattr(runner.shutil, "which", lambda name: f"/usr/bin/{name}")
    assert runner.resolve_cli("claude-tower") == "/usr/bin/claude"
    assert runner.resolve_cli("claude-laptop") == "/usr/bin/claude"


def test_resolve_cli_names_every_fix_when_no_devin_cli_resolves(monkeypatch):
    monkeypatch.setattr(runner.config, "devin_cli_path", lambda: None)
    with pytest.raises(runner.RunnerError, match="devin CLI not found") as err:
        runner.resolve_cli("devin")
    for fix in ("DEVIN_CLI_PATH", "[cli] devin", "PATH"):
        assert fix in str(err.value)


def test_resolve_cli_maps_host_scoped_names_to_the_devin_cli(monkeypatch, tmp_path):
    exe = tmp_path / "devin.exe"
    exe.write_text("")
    monkeypatch.setenv("DEVIN_CLI_PATH", str(exe))
    assert runner.resolve_cli("devin-tower") == str(exe)
    assert runner.resolve_cli("devin-laptop") == str(exe)


def test_mcp_config_marks_run_as_agent(tmp_path):
    path = runner.write_mcp_config(tmp_path / "m.json", "claude-dispatched")
    server = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["directive-queue"]
    assert server["command"] == sys.executable
    assert server["args"] == ["-m", "directive_queue_mcp.server"]
    assert server["env"]["DQ_ACTOR"] == "claude-dispatched"


def test_devin_config_registers_the_queue_server_as_devin_dispatched(tmp_path, monkeypatch):
    """A dispatched Devin run's --config file carries the same per-run queue
    registration a Claude run's --mcp-config does, under its own actor and with
    the mailbox env riding along the same way."""
    monkeypatch.setattr(config, "DEVIN_BASE_CONFIG", tmp_path / "missing.json")
    out_path = tmp_path / "run.devin.json"
    runner.write_devin_config(out_path, extra_env={"AGENTFLOW_MAILBOX_HUB": "http://h:8789"})
    server = json.loads(out_path.read_text(encoding="utf-8"))["mcpServers"]["directive-queue"]
    assert server["command"] == sys.executable
    assert server["args"] == ["-m", "directive_queue_mcp.server"]
    assert server["env"]["DQ_ACTOR"] == "devin-dispatched"
    assert server["env"]["AGENTFLOW_MAILBOX_HUB"] == "http://h:8789"


def test_resolve_cli_missing(monkeypatch):
    monkeypatch.setattr(runner.shutil, "which", lambda _name: None)
    with pytest.raises(runner.RunnerError, match="claude CLI not found"):
        runner.resolve_cli("claude")


def test_resolve_cli_devin_uses_configured_path(monkeypatch, tmp_path):
    exe = tmp_path / "devin.exe"
    exe.write_text("")
    monkeypatch.setenv("DEVIN_CLI_PATH", str(exe))
    assert runner.resolve_cli("devin") == str(exe)


def test_launch_is_detached_and_logged(tmp_path):
    fake = MagicMock(pid=4321)
    with patch("directive_queue_mcp.runner.subprocess.Popen", return_value=fake) as popen:
        process = runner.launch(["x", "-p", "y"], tmp_path, tmp_path / "logs" / "run.log")
    assert process is fake and process.pid == 4321
    kwargs = popen.call_args.kwargs
    assert kwargs["cwd"] == str(tmp_path)
    assert kwargs["stderr"] == subprocess.STDOUT
    assert (tmp_path / "logs" / "run.log").exists()


class _StartupInfo:
    """What CPython's Windows subprocess.STARTUPINFO starts as, for POSIX builds."""
    def __init__(self):
        self.dwFlags = 0
        self.wShowWindow = 0


class _OsAs:
    """The os module with only `name` overridden; everything else delegates."""
    def __init__(self, name):
        self.name = name

    def __getattr__(self, attr):
        return getattr(os, attr)


def _as_windows(monkeypatch):
    """Simulate Windows for launch(): os.name, plus the Windows-only subprocess names
    that POSIX builds of CPython lack. On Windows the real ones are left in place."""
    # Swap runner's `os` for a proxy rather than setting os.name on the real module:
    # os.name is global and pathlib picks WindowsPath from it, so patching it made any
    # Path() built meanwhile (even in unrelated modules) raise on POSIX.
    monkeypatch.setattr(runner, "os", _OsAs("nt"))
    for name, value in (("CREATE_NO_WINDOW", 0x08000000), ("CREATE_NEW_CONSOLE", 0x10),
                        ("BELOW_NORMAL_PRIORITY_CLASS", 0x00004000),
                        ("STARTF_USESHOWWINDOW", 1),
                        ("SW_HIDE", 0), ("STARTUPINFO", _StartupInfo)):
        if not hasattr(subprocess, name):
            monkeypatch.setattr(subprocess, name, value, raising=False)


def test_launch_hides_console_and_detaches_stdin(tmp_path, monkeypatch):
    fake = MagicMock(pid=1)
    _as_windows(monkeypatch)
    with patch("directive_queue_mcp.runner.subprocess.Popen", return_value=fake) as popen:
        process = runner.launch(["x"], tmp_path, tmp_path / "r.log")
    assert process is fake and process.pid == 1
    kwargs = popen.call_args.kwargs
    # A hidden console, not none: a console-less devin.exe allocates a visible one.
    # BelowNormal rides along unconditionally (Scheduled_Task_Priority).
    assert kwargs["creationflags"] == \
        subprocess.CREATE_NEW_CONSOLE | subprocess.BELOW_NORMAL_PRIORITY_CLASS
    si = kwargs["startupinfo"]
    assert si.dwFlags & subprocess.STARTF_USESHOWWINDOW and si.wShowWindow == subprocess.SW_HIDE
    assert kwargs["stdin"] == subprocess.DEVNULL


def test_launch_binds_the_tree_to_a_hidden_desktop(tmp_path, monkeypatch):
    """CREATE_NO_WINDOW hides the direct child only; devin.exe's own console
    children still flashed conhost windows all morning 2026-09-23, and again
    2026-10-09 when grandchildren spawned outside the run's console each got
    their own. subprocess.STARTUPINFO.lpDesktop never reaches Windows
    (CPython drops it), so the dispatch must spawn via _create_process, which
    calls CreateProcessW directly with lpDesktop set."""
    fake = MagicMock(pid=1)
    _as_windows(monkeypatch)
    monkeypatch.setattr(runner, "hidden_desktop", lambda: r"WinSta0\agentflow-dispatch")
    seen = {}
    monkeypatch.setattr(runner, "_create_process",
                        lambda cmd, cwd, **kw: (seen.setdefault("kw", kw), fake)[1])
    monkeypatch.setattr(runner.os, "open", lambda *a, **k: 0)
    monkeypatch.setattr(runner.os, "close", lambda fd: None)
    monkeypatch.setattr(runner, "_inheritable_os_handle", lambda fd: fd)
    process = runner.launch(["x"], tmp_path, tmp_path / "r.log")
    assert process is fake
    assert seen["kw"]["desktop"] == r"WinSta0\agentflow-dispatch"
    assert seen["kw"]["flags"] & 0x10                       # CREATE_NEW_CONSOLE
    assert seen["kw"]["flags"] & 0x00004000                # BELOW_NORMAL
    assert seen["kw"]["env"]["BROWSER"] == runner.NO_BROWSER_ENV["BROWSER"]


def test_launch_falls_back_to_hidden_console_when_desktop_spawn_fails(
        tmp_path, monkeypatch):
    """A desktop that exists but won't spawn (access denied, resource cap)
    degrades to today's hidden-console launch - and the run's own log must
    say the desktop path failed, not fail silently."""
    fake = MagicMock(pid=1)
    _as_windows(monkeypatch)
    monkeypatch.setattr(runner, "hidden_desktop", lambda: r"WinSta0\agentflow-dispatch")
    monkeypatch.setattr(runner, "_create_process",
                        lambda *a, **kw: (_ for _ in ()).throw(OSError("denied")))
    monkeypatch.setattr(runner.os, "open", lambda *a, **k: 0)
    monkeypatch.setattr(runner.os, "close", lambda fd: None)
    monkeypatch.setattr(runner, "_inheritable_os_handle", lambda fd: fd)
    with patch("directive_queue_mcp.runner.subprocess.Popen", return_value=fake) as popen:
        process = runner.launch(["x"], tmp_path, tmp_path / "r.log")
    assert process is fake
    si = popen.call_args.kwargs["startupinfo"]
    assert si.dwFlags & 1 and si.wShowWindow == 0
    assert "hidden console instead" in (tmp_path / "r.log").read_text()


def test_env_block_is_sorted_and_double_null_terminated():
    """CreateProcessW's lpEnvironment: sorted case-insensitively, NUL-separated,
    NUL-NUL terminated - GetEnvironmentVariable reads it wrong otherwise."""
    block = runner._env_block({"beta": "2", "ALPHA": "1", "zulu": "3"})
    assert block.endswith("\x00\x00")
    entries = [e for e in block.split("\x00") if e]
    assert entries == ["ALPHA=1", "beta=2", "zulu=3"]


@pytest.mark.windows_only(reason="the real probe needs CreateProcessW")
def test_create_process_runs_and_reports_exit_code(tmp_path):
    """Live spawn on the hidden desktop: the child runs, its stdout lands in
    the log handle, and wait/poll return the real exit code."""
    log_file = tmp_path / "child.log"
    nul_fd = os.open("NUL", os.O_RDONLY)
    log_fd = os.open(str(log_file), os.O_WRONLY | os.O_CREAT)
    try:
        proc = runner._create_process(
            ["cmd.exe", "/c", "echo DESKTOP_SPAWN & exit 7"],
            tmp_path, flags=0, env=dict(os.environ),
            stdin_handle=runner._inheritable_os_handle(nul_fd),
            stdout_handle=runner._inheritable_os_handle(log_fd),
            desktop=runner.hidden_desktop())
        assert proc.wait(timeout=20) == 7
        assert proc.poll() == 7
    finally:
        os.close(nul_fd)
        os.close(log_fd)
    assert "DESKTOP_SPAWN" in log_file.read_text()


@pytest.mark.windows_only(reason="the real probe needs CreateProcessW")
def test_desktop_child_spawns_50_sequential_grandchildren(tmp_path):
    """A child launched on the hidden desktop must spawn grandchildren of its
    own. 2026-10-09/10: runs intermittently died at DuplicateHandle with
    WinError 6/50 on grandchild spawns (the reproduced cause was the PR #661
    venv pythonw swap, reverted in #672; the launch shape kept here - NUL
    stdin plus an inherited file stdout - is what the loop pins down). 50
    sequential `cmd /c exit 0` grandchildren must all exit 0."""
    log_file = tmp_path / "child.log"
    nul_fd = os.open("NUL", os.O_RDONLY)
    log_fd = os.open(str(log_file), os.O_WRONLY | os.O_CREAT)
    child_src = (
        "import subprocess, sys\n"
        "for i in range(50):\n"
        "    try:\n"
        "        rc = subprocess.run(['cmd', '/c', 'exit', '0']).returncode\n"
        "    except OSError as exc:\n"
        "        print('GRANDCHILD_SPAWN_FAIL', i,"
        " getattr(exc, 'winerror', exc), flush=True)\n"
        "        sys.exit(90)\n"
        "    if rc:\n"
        "        print('GRANDCHILD_EXIT', i, rc, flush=True)\n"
        "        sys.exit(91)\n"
        "print('ALL_50_OK', flush=True)\n"
    )
    desktop = runner.hidden_desktop()
    # CREATE_NEW_CONSOLE mirrors launch()'s real flags; without a desktop the
    # child inherits this console instead, so no window can flash.
    flags = subprocess.CREATE_NEW_CONSOLE if desktop else 0
    try:
        proc = runner._create_process(
            [sys.executable, "-c", child_src],
            tmp_path, flags=flags, env=dict(os.environ),
            stdin_handle=runner._inheritable_os_handle(nul_fd),
            stdout_handle=runner._inheritable_os_handle(log_fd),
            desktop=desktop)
        rc = proc.wait(timeout=180)
    finally:
        os.close(nul_fd)
        os.close(log_fd)
    out = log_file.read_text()
    assert rc == 0, out
    assert "ALL_50_OK" in out


def test_launch_still_hides_the_child_when_no_desktop(tmp_path, monkeypatch):
    """A Windows without desktop APIs falls back to SW_HIDE on the direct
    child — the spawn must not fail for want of a dedicated desktop."""
    fake = MagicMock(pid=1)
    _as_windows(monkeypatch)
    monkeypatch.setattr(runner, "hidden_desktop", lambda: None)
    with patch("directive_queue_mcp.runner.subprocess.Popen", return_value=fake) as popen:
        runner.launch(["x"], tmp_path, tmp_path / "r.log")
    si = popen.call_args.kwargs["startupinfo"]
    assert getattr(si, "lpDesktop", None) is None and si.wShowWindow == 0


def test_launch_off_windows_passes_no_startupinfo(tmp_path, monkeypatch):
    fake = MagicMock(pid=1)
    monkeypatch.setattr(runner.os, "name", "posix")
    with patch("directive_queue_mcp.runner.subprocess.Popen", return_value=fake) as popen:
        runner.launch(["x"], tmp_path, tmp_path / "r.log")
    assert popen.call_args.kwargs["startupinfo"] is None


def test_gaming_flag_is_zero_when_the_install_cannot_answer(monkeypatch):
    """No agentflow.toml (or no agentflow_loop at all) is not an error - the
    dispatch just spawns at normal priority."""
    monkeypatch.setenv("AGENTFLOW_CONFIG", "/nonexistent/agentflow.toml")
    assert runner._gaming_flag() == 0


def test_gaming_flag_delegates_to_loop_power(monkeypatch):
    from agentflow_loop import config as loop_config, power as loop_power
    monkeypatch.setattr(loop_config, "load", lambda: object())
    monkeypatch.setattr(loop_power, "priority_flags", lambda settings: 0x00004000)
    assert runner._gaming_flag() == 0x00004000     # BELOW_NORMAL_PRIORITY_CLASS


def test_launch_ors_the_gaming_flag_into_creationflags(tmp_path, monkeypatch):
    fake = MagicMock(pid=1)
    _as_windows(monkeypatch)
    monkeypatch.setattr(runner, "_gaming_flag", lambda: 0x00004000)
    with patch("directive_queue_mcp.runner.subprocess.Popen", return_value=fake) as popen:
        runner.launch(["x"], tmp_path, tmp_path / "r.log")
    assert popen.call_args.kwargs["creationflags"] == \
        subprocess.CREATE_NEW_CONSOLE | 0x00004000


def test_launch_runs_below_normal_without_gaming(tmp_path, monkeypatch):
    """Scheduled_Task_Priority: BelowNormal is unconditional for dispatched
    runs - the task registrations moved to Normal (4), so a run that inherited
    Normal would compete with the pulse it was spawned to serve."""
    fake = MagicMock(pid=1)
    _as_windows(monkeypatch)
    monkeypatch.setattr(runner, "_gaming_flag", lambda: 0)
    with patch("directive_queue_mcp.runner.subprocess.Popen", return_value=fake) as popen:
        runner.launch(["x"], tmp_path, tmp_path / "r.log")
    assert popen.call_args.kwargs["creationflags"] == \
        subprocess.CREATE_NEW_CONSOLE | subprocess.BELOW_NORMAL_PRIORITY_CLASS


def test_launch_neutralises_browser_opening_for_every_subprocess(tmp_path, monkeypatch):
    """The 2026-09-29 billing loop: aider's API-error path called
    webbrowser.open under --yes-always and the user's browser opened
    repeatedly. launch() sets BROWSER to a command that exits having opened
    nothing (and AIDER_DETECT_URLS=false as a second net); a caller's
    extra_env may still override either deliberately."""
    fake = MagicMock(pid=1)
    with patch("directive_queue_mcp.runner.subprocess.Popen", return_value=fake) as popen:
        runner.launch(["x"], tmp_path, tmp_path / "r.log")
    env = popen.call_args.kwargs["env"]
    assert env["BROWSER"] == runner.NO_BROWSER_ENV["BROWSER"]
    assert env["AIDER_DETECT_URLS"] == "false"
    with patch("directive_queue_mcp.runner.subprocess.Popen", return_value=fake) as popen:
        runner.launch(["x"], tmp_path, tmp_path / "r.log",
                      extra_env={"BROWSER": "a-real-browser"})
    assert popen.call_args.kwargs["env"]["BROWSER"] == "a-real-browser"


def test_no_browser_env_makes_a_real_webbrowser_open_inert(tmp_path, monkeypatch):
    """The load-bearing proof: with BROWSER set the way launch() sets it, the
    real stdlib webbrowser resolves a GenericBrowser that runs the no-op
    command with the URL appended - so a subprocess's webbrowser.open can only
    ever spawn the no-op (exits at once, opens nothing), never a browser."""
    import importlib
    import webbrowser
    monkeypatch.setenv("BROWSER", runner.NO_BROWSER_ENV["BROWSER"])
    importlib.reload(webbrowser)          # BROWSER is read when registration runs
    calls = []
    proc = MagicMock()
    proc.wait.return_value = 0
    proc.poll.return_value = 0
    try:
        monkeypatch.setattr(webbrowser.subprocess, "Popen",
                            lambda argv, **kw: calls.append(list(argv)) or proc)
        url = "https://example.invalid/"
        assert webbrowser.open(url) is True
        [argv] = calls
        assert argv[-1] == url
        # The command portion is the no-op: the BROWSER string split into
        # parts, or the whole string as GenericBrowser's single `name`.
        assert argv[:-1] in (runner.NO_BROWSER_ENV["BROWSER"].split(),
                             [runner.NO_BROWSER_ENV["BROWSER"]])
        joined = " ".join(argv).lower()
        for name in ("chrome", "msedge", "firefox", "start", "explorer"):
            assert name not in joined
    finally:
        importlib.reload(webbrowser)      # leave the module as other tests found it


def test_write_devin_config_keeps_base_keys_but_not_its_permissions(tmp_path, monkeypatch):
    """Was: ..._merges_base_allow_deny_without_duplicates. The merge itself was the bug
    (2026-09-22): a base-config allow rule reached dispatched runs, so one saved click
    could grant network access or a bare Exec(git). Non-permission keys still carry over."""
    base = tmp_path / "base.json"
    base.write_text(
        json.dumps({"permissions": {"allow": ["Exec(git push)"], "deny": []}, "other_key": "keep-me"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(config, "DEVIN_BASE_CONFIG", base)
    out_path = tmp_path / "run.devin.json"

    result = runner.write_devin_config(out_path)

    assert result == out_path
    payload = json.loads(out_path.read_text(encoding="utf-8"))
    assert payload["other_key"] == "keep-me"
    assert "Exec(git push)" not in payload["permissions"]["allow"]
    assert payload["permissions"]["deny"].count("Exec(git merge )") == 1
    for rule in config.DEVIN_ALLOW_RULES:
        assert rule in payload["permissions"]["allow"]
    for rule in config.DEVIN_DENY_RULES:
        assert rule in payload["permissions"]["deny"]


def test_write_devin_config_missing_base_file(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DEVIN_BASE_CONFIG", tmp_path / "does_not_exist.json")
    out_path = tmp_path / "run.devin.json"

    result = runner.write_devin_config(out_path)

    payload = json.loads(result.read_text(encoding="utf-8"))
    assert set(config.DEVIN_ALLOW_RULES) <= set(payload["permissions"]["allow"])
    assert set(config.DEVIN_DENY_RULES) <= set(payload["permissions"]["deny"])


def test_write_devin_config_readonly_rules_grant_no_writes_or_pushes(tmp_path, monkeypatch):
    """The review-role sandbox (Devin_All_Pipeline_Roles): a `devin -p` review
    run's config grants reads only - no Write(), no git add/commit, no push, no
    queue writes - and denies the write shapes explicitly so the boundary is
    declarative, not merely absent from the allow list."""
    monkeypatch.setattr(config, "DEVIN_BASE_CONFIG", tmp_path / "no-base.json")
    out = runner.write_devin_config(
        tmp_path / "run.devin.json",
        rules=(config.READONLY_ALLOW_RULES,
               config.DEVIN_DENY_RULES + config.READONLY_EXTRA_DENY_RULES))
    payload = json.loads(out.read_text(encoding="utf-8"))
    allow, deny = payload["permissions"]["allow"], payload["permissions"]["deny"]
    for rule in config.READONLY_ALLOW_RULES:
        assert rule in allow
    # No Write() grant (no worktree passed), no push grant (no branch), no
    # queue writes, no git writes, no test/build runners.
    assert not any(r.startswith("Write(") for r in allow)
    assert not any("git push" in r for r in allow)
    for rule in ("Exec(git add)", "Exec(git commit)",
                 "mcp__directive-queue__set_directive_status",
                 "mcp__directive-queue__create_directive",
                 "Exec(uv run pytest)"):
        assert rule not in allow
    # The write boundary is denied explicitly; merge/push stay denied too.
    for rule in ("Exec(git add)", "Exec(git commit)", "Exec(git push)",
                 "Exec(git merge )", "Exec(git branch )",
                 "Exec(uv run agentflow merge)", "Exec(uv run agentflow queue)",
                 "Exec(uv run agentflow done)"):
        assert rule in deny
    # The queue MCP server still registers so the run can read status.
    assert payload["mcpServers"]["directive-queue"]["env"]["DQ_ACTOR"] == "devin-dispatched"


def test_write_devin_config_malformed_base_raises_runner_error(tmp_path, monkeypatch):
    base = tmp_path / "bad.json"
    base.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(config, "DEVIN_BASE_CONFIG", base)

    with pytest.raises(runner.RunnerError, match="could not be read"):
        runner.write_devin_config(tmp_path / "run.devin.json")


def test_record_run_and_last_runs_last_record_wins(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DISPATCH_LOG_DIR", tmp_path / "logs")
    runner.record_run("DemoRepo", "d.md", "devin", 111, tmp_path / "logs" / "a.log")
    runner.record_run("DemoRepo", "d.md", "devin", 222, tmp_path / "logs" / "b.log")

    runs = runner.last_runs()

    assert runs[("demorepo", "d.md")]["pid"] == 222
    assert "proc_started" in runs[("demorepo", "d.md")]


def test_last_runs_missing_file_returns_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DISPATCH_LOG_DIR", tmp_path / "nope")
    assert runner.last_runs() == {}


def test_last_runs_skips_malformed_lines(tmp_path, monkeypatch):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    good = json.dumps({"repo": "DemoRepo", "file": "d.md", "agent": "devin", "pid": 5, "started": "x", "log": "y"})
    (log_dir / "runs.jsonl").write_text("not json\n" + good + "\n", encoding="utf-8")
    monkeypatch.setattr(config, "DISPATCH_LOG_DIR", log_dir)

    runs = runner.last_runs()

    assert runs[("demorepo", "d.md")]["pid"] == 5


def test_pid_alive_true_for_current_process():
    assert runner.pid_alive(os.getpid()) is True


def test_pid_alive_false_for_exited_process():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    assert runner.pid_alive(proc.pid) is False


def test_pid_alive_false_when_the_pid_was_reused(monkeypatch):
    """A live pid whose creation time no longer matches the record is a different
    process - Windows recycles pids fast, so 'the number exists' is not 'the run lives'."""
    monkeypatch.setattr(runner, "_proc_started", lambda pid: 111.0)
    assert runner.pid_alive(os.getpid(), 222.0) is False


def test_pid_alive_true_when_proc_started_matches(monkeypatch):
    monkeypatch.setattr(runner, "_proc_started", lambda pid: 500.0)
    assert runner.pid_alive(os.getpid(), 500.0) is True


def test_pid_alive_without_proc_started_keeps_the_old_check(monkeypatch):
    """Older runs.jsonl records carry no proc_started: the start-time probe must
    not run at all for them, so pid-only behaviour is preserved."""
    def boom(pid):
        raise AssertionError("_proc_started must not be called without proc_started")

    monkeypatch.setattr(runner, "_proc_started", boom)
    assert runner.pid_alive(os.getpid()) is True


def test_devin_allow_rules_cover_the_tooling_agents_actually_reach_for():
    """Agents need ordinary inspection and build tooling without a confirmation prompt.

    2026-09-20: this test previously asserted `find` was NOT allowed, on the reasoning
    that `find -delete` / `-exec` can modify files and rules match by prefix. That
    exclusion was reversed deliberately, because four overnight runs died on allowlist
    gaps rather than misbehaviour - a `find` for listing, a `uv run pytest`, an npm
    build - after reaching 237, 135 and 66 turns of real work.

    The compensating control is the next test: rm is denied, and deny beats allow. An
    agent can now enumerate files; it still cannot delete them.
    """
    for rule in ("Exec(ls)", "Exec(cat)", "Exec(head)", "Exec(tail)", "Exec(wc)", "Exec(grep)",
                 "Exec(Get-ChildItem)", "Exec(Get-Content)", "Exec(git ls-files)",
                 "Exec(uv run pytest)", "Exec(npm run build)", "Exec(tasklist)"):
        assert rule in config.DEVIN_ALLOW_RULES, rule
    assert not set(config.DEVIN_ALLOW_RULES) & set(config.DEVIN_DENY_RULES)


def test_the_committed_rules_file_equals_the_fallback_constants():
    """devin_rules.json is what a dispatch actually loads; the constants only fire
    when that file is missing or malformed. If the two drift apart, a rule added
    to one silently never reaches the other - the fallback stops being the vetted
    set, and nobody notices until a run dies on the missing rule."""
    rules_file = Path(config.__file__).resolve().parents[1] / "devin_rules.json"
    data = json.loads(rules_file.read_text(encoding="utf-8"))
    assert tuple(data["allow"]) == config.DEVIN_ALLOW_RULES
    assert tuple(data["deny"]) == config.DEVIN_DENY_RULES


def test_no_allow_rule_is_a_bare_interpreter_or_package_manager():
    """Rules match by command prefix with no argument inspection, so a broad prefix
    grants everything beneath it. `Exec(uv)` would grant `uv pip install <anything>`
    and `uv run rm -rf`; `Exec(find)` would grant `find . -delete`. Denying Exec(rm)
    does not help, because it only matches a command whose prefix is literally rm.

    `python` is the deliberate exception, documented in config: the work needs it, and
    the boundary that actually holds is worktree isolation plus no push plus human
    merge - not this list.
    """
    forbidden_bare = {"Exec(uv)", "Exec(npm)", "Exec(find)", "Exec(npx)", "Exec(pip)",
                      "Exec(node)", "Exec(sh)", "Exec(bash)", "Exec(powershell)", "Exec(cmd)"}
    assert not forbidden_bare & set(config.DEVIN_ALLOW_RULES)


def test_devin_can_never_delete_or_integrate():
    """The rules that must not drift, whatever else is widened.

    rm is the real deletion vector and killed a run holding a finished 558-line report
    on 2026-09-19, when a directive asked the agent to tidy up after itself. Cleanup is
    the harness's job. merge and rebase stay denied because only Robert integrates
    work; push to main/master and force/delete push forms stay denied - the only
    allowed push is the run's own directive branch, a literal per-run grant, so
    there is deliberately no blanket Exec(git push) left to kill it.
    """
    for rule in ("Exec(rm)", "Exec(Remove-Item)",
                 "Exec(git merge )", "Exec(git rebase)", "Exec(git reset)",
                 "Exec(git push --)", "Exec(git push -f)", "Exec(git push -d)",
                 "Exec(git push origin main)", "Exec(git push origin master)",
                 "Exec(git push -u origin main)", "Exec(git push upstream)"):
        assert rule in config.DEVIN_DENY_RULES, rule
    assert "Exec(git push)" not in config.DEVIN_DENY_RULES
    assert not any(r.startswith("Exec(git push") for r in config.DEVIN_ALLOW_RULES)


def test_devin_can_never_delete_or_publish(tmp_path, monkeypatch):
    """The boundary this name always guarded, now read through the config a
    dispatched run actually receives rather than the raw deny constants.

    The pre-9a74ef2 version asserted a blanket Exec(git push) deny; the
    per-run own-branch grant replaced it (2026-09-22: three runs reported
    Review for work that never left their worktrees), so the test changed
    shape with the rule. Same boundary: deletes stay denied outright, and the
    only push that survives is the run's own directive branch - publication,
    not integration, which stays Robert's. See _verdict for the engine
    semantics exercised here.
    """
    for rule in ("Exec(rm)", "Exec(Remove-Item)", "Exec(git clean)", "Exec(git rm)"):
        assert rule in config.DEVIN_DENY_RULES, rule
    payload = _run_config(tmp_path, monkeypatch, branch="directive/foo")
    verdict = lambda cmd: _verdict(payload, cmd)
    for cmd in ("rm -rf x", "Remove-Item x", "git clean -fd", "git rm -r x"):
        assert verdict(cmd) == "denied", cmd
    assert verdict("git push origin directive/foo") == "allowed"
    assert verdict("git push -u origin directive/foo") == "allowed"
    for cmd in ("git push origin main", "git push origin master",
                "git push -u origin main", "git push --force",
                "git push -f origin directive/foo", "git push --delete origin x",
                "git push origin directive/other", "git push upstream directive/foo",
                "git push origin directive/foo:main", "git push", "git push origin"):
        assert verdict(cmd) != "allowed", cmd


def test_launch_strips_the_controller_virtualenv(tmp_path, monkeypatch):
    monkeypatch.setenv("VIRTUAL_ENV", r"C:\GitHub\DirectiveQueueMCP\.venv")
    monkeypatch.setenv("PATH", r"C:\GitHub\DirectiveQueueMCP\.venv\Scripts;C:\Windows\system32")
    monkeypatch.setenv("PYTHONHOME", r"C:\bogus")
    fake = MagicMock(pid=11)
    with patch("directive_queue_mcp.runner.subprocess.Popen", return_value=fake) as popen:
        runner.launch(["x"], tmp_path, tmp_path / "r.log")
    env = popen.call_args.kwargs["env"]
    assert "VIRTUAL_ENV" not in env and "PYTHONHOME" not in env
    assert ".venv" not in env["PATH"]
    assert r"C:\Windows\system32" in env["PATH"]


def test_rules_are_read_at_dispatch_time_not_import_time(tmp_path, monkeypatch):
    """The bug this guards: on 2026-09-20 a rule committed at 21:54 was absent from a
    dispatch at 21:59, because the MCP server imports config once and holds the
    constants. Every rule change during a running session was silently inert, and it
    looked like an agent misbehaving rather than a permission that never arrived.

    Editing the rules file must affect the very next dispatch, with no restart.
    """
    import json

    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps({"allow": ["Exec(only-this)"], "deny": ["Exec(not-this)"]}),
                     encoding="utf-8")
    monkeypatch.setattr(config, "DEVIN_RULES_FILE", rules)

    base = tmp_path / "base.json"
    base.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(config, "DEVIN_BASE_CONFIG", base)

    out = runner.write_devin_config(tmp_path / "run1.json")
    first = json.loads(out.read_text(encoding="utf-8"))["permissions"]
    assert "Exec(only-this)" in first["allow"]

    # Change the file with nothing reloaded or restarted.
    rules.write_text(json.dumps({"allow": ["Exec(changed)"], "deny": []}), encoding="utf-8")
    out2 = runner.write_devin_config(tmp_path / "run2.json")
    second = json.loads(out2.read_text(encoding="utf-8"))["permissions"]
    assert "Exec(changed)" in second["allow"], "a rules edit did not reach the next dispatch"
    assert "Exec(only-this)" not in second["allow"]


def test_a_malformed_rules_file_falls_back_to_the_vetted_constants(tmp_path, monkeypatch):
    """A bad edit must degrade to the reviewed set, never to no rules at all."""
    bad = tmp_path / "rules.json"
    bad.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(config, "DEVIN_RULES_FILE", bad)
    allow, deny = config.load_devin_rules()
    assert allow == config.DEVIN_ALLOW_RULES
    assert deny == config.DEVIN_DENY_RULES

    # Right shape, wrong types: also falls back rather than trusting it.
    bad.write_text('{"allow": [1, 2], "deny": []}', encoding="utf-8")
    allow2, _ = config.load_devin_rules()
    assert allow2 == config.DEVIN_ALLOW_RULES


# ANTHROPIC_API_KEY is set at Windows User scope on Robert's machine, so every dispatch
# inherits it. The CLI prefers an API key over his Max login and that key has no credit,
# so a dispatched `claude -p` dies in ~6s with "Credit balance is too low". The same trap
# killed 11 of 12 Trinity heartbeat wakes on 2026-09-20 before it was found.
def test_clean_env_drops_the_anthropic_api_key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-zero-credit")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "tok")
    env = runner.clean_env()
    assert "ANTHROPIC_API_KEY" not in env
    assert "ANTHROPIC_AUTH_TOKEN" not in env


def test_clean_env_keeps_unrelated_variables(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-zero-credit")
    monkeypatch.setenv("DQ_ACTOR", "claude-dispatched")
    assert runner.clean_env()["DQ_ACTOR"] == "claude-dispatched"


# 7 of the 14 dispatches up to 2026-09-20 died at the same point: the agent ran the
# repo's tests with the PATH python instead of its own runner (RFDGameStudio is a uv
# workspace, so bare pytest cannot import itch_publisher), read the collection error as
# a broken environment, reached for `uv sync` / `uv pip install` — correctly denied —
# and exited without reporting. devin_rules.json already allows the right command.
def test_code_agent_prompt_says_how_to_run_tests_and_forbids_env_changes(tmp_path):
    prompt = runner.build_prompt(tmp_path / "D.md", "R", "D.md", "directive/r-d", tmp_path)
    assert "uv run pytest" in prompt
    assert "install" in prompt
    assert "refused" in prompt


def test_tobor_prompt_has_no_test_runner_rule(tmp_path):
    prompt = runner.build_prompt(tmp_path / "D.md", "R", "D.md", None, tmp_path)
    assert "uv run pytest" not in prompt


def test_code_agent_prompt_documents_the_sub_tasks_expander(tmp_path):
    """A run whose directive carries a `## Sub-tasks` checklist must know the
    spawn verb exists (sub-tasks spec S7): the prompt documents the section and
    create_directive so expansion happens inside the parent's own run."""
    prompt = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md", "directive/demo-d", tmp_path / "wt")
    assert "Sub-tasks" in prompt
    assert "create_directive" in prompt
    assert "Queued" in prompt


def test_tobor_prompt_has_no_subtasks_rule(tmp_path):
    prompt = runner.build_prompt(tmp_path / "D.md", "R", "D.md", None, tmp_path)
    assert "create_directive" not in prompt


def test_diagnose_log_names_a_permission_rejection(tmp_path):
    log = tmp_path / "run.log"
    log.write_text("I'll read the module.Let me check the env setup."
                   "warning: rejected a tool call that requires confirmation. "
                   "Running in non-interactive mode.\n", encoding="utf-8")
    assert "permission" in runner.diagnose_log(log)


def test_diagnose_log_is_none_for_a_clean_log(tmp_path):
    log = tmp_path / "run.log"
    log.write_text("Wrote the tests. All 13 pass.\n", encoding="utf-8")
    assert runner.diagnose_log(log) is None


def test_diagnose_log_is_none_for_a_missing_log(tmp_path):
    assert runner.diagnose_log(tmp_path / "nope.log") is None


def test_diagnose_run_prefixes_the_refused_command(tmp_path, monkeypatch):
    from devin_cli_mcp import registry

    log = tmp_path / "run.log"
    log.write_text("warning: rejected a tool call that requires confirmation\n",
                   encoding="utf-8")
    monkeypatch.setattr(registry, "refused_for",
                        lambda repo, file: ["exec uv pip install x: Rejected"])
    out = runner.diagnose_run("R", "D.md", log)
    assert out.startswith("refused: exec uv pip install x: Rejected")
    assert "permission" in out


def test_diagnose_run_counts_the_extra_refusals(tmp_path, monkeypatch):
    from devin_cli_mcp import registry

    log = tmp_path / "run.log"
    log.write_text("warning: rejected a tool call that requires confirmation\n",
                   encoding="utf-8")
    monkeypatch.setattr(registry, "refused_for",
                        lambda repo, file: ["exec a: Rejected", "write b: Rejected",
                                            "exec c: Rejected"])
    assert "(+2 more)" in runner.diagnose_run("R", "D.md", log)


def test_diagnose_run_names_a_refusal_the_log_never_showed(tmp_path, monkeypatch):
    from devin_cli_mcp import registry

    log = tmp_path / "run.log"
    log.write_text("worked for a while\n", encoding="utf-8")
    monkeypatch.setattr(registry, "refused_for",
                        lambda repo, file: ["exec rm x: Rejected"])
    assert runner.diagnose_run("R", "D.md", log) == "refused: exec rm x: Rejected"


def test_diagnose_run_falls_back_to_the_log_diagnosis(tmp_path, monkeypatch):
    from devin_cli_mcp import registry

    log = tmp_path / "run.log"
    log.write_text("warning: rejected a tool call that requires confirmation\n",
                   encoding="utf-8")
    monkeypatch.setattr(registry, "refused_for", lambda repo, file: [])
    assert runner.diagnose_run("R", "D.md", log) == runner.diagnose_log(log)


def test_diagnose_run_is_none_when_nothing_is_known(tmp_path, monkeypatch):
    from devin_cli_mcp import registry

    log = tmp_path / "run.log"
    log.write_text("quiet\n", encoding="utf-8")
    monkeypatch.setattr(registry, "refused_for", lambda repo, file: [])
    assert runner.diagnose_run("R", "D.md", log) is None


def test_diagnose_run_works_when_devin_cli_mcp_is_not_importable(tmp_path, monkeypatch):
    import sys

    log = tmp_path / "run.log"
    log.write_text("warning: rejected a tool call that requires confirmation\n",
                   encoding="utf-8")
    monkeypatch.setitem(sys.modules, "devin_cli_mcp", None)
    out = runner.diagnose_run("R", "D.md", log)
    assert out == runner.diagnose_log(log)
    assert "refused:" not in out


def test_devin_sessions_parses_json_listing(tmp_path, monkeypatch):
    payload = [{"id": "s-1", "last_activity_at": 100},
               {"id": "s-2", "last_activity_at": 200}]
    seen = {}

    class _Out:
        returncode = 0
        stdout = json.dumps(payload)

    def fake_run(cmd, **kw):
        seen["cmd"], seen["cwd"] = cmd, kw["cwd"]
        return _Out()

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    sessions = runner.devin_sessions(tmp_path, "C:/devin.exe")
    assert [s["id"] for s in sessions] == ["s-1", "s-2"]
    assert seen["cmd"] == ["C:/devin.exe", "list", "--format", "json"]
    assert seen["cwd"] == str(tmp_path)


def test_devin_sessions_returns_empty_on_failure(tmp_path, monkeypatch):
    for out in (type("O", (), {"returncode": 1, "stdout": ""}),
                type("O", (), {"returncode": 0, "stdout": "not json"}),
                type("O", (), {"returncode": 0, "stdout": "{}"})):
        monkeypatch.setattr(runner.subprocess, "run", lambda *a, **k: out)
        assert runner.devin_sessions(tmp_path, "C:/devin.exe") == []

    def boom(*a, **k):
        raise OSError("no cli")
    monkeypatch.setattr(runner.subprocess, "run", boom)
    assert runner.devin_sessions(tmp_path, "C:/devin.exe") == []


def test_devin_sessions_rides_the_hidden_desktop(tmp_path, monkeypatch):
    """`devin list` gets launch()'s spawn too: subprocess.run drops lpDesktop
    the same way Popen does, so on Windows the listing must go through
    _create_process or its children render on the interactive desktop."""
    payload = [{"id": "s-1", "last_activity_at": 7}]
    _as_windows(monkeypatch)
    monkeypatch.setattr(runner, "hidden_desktop",
                        lambda: r"WinSta0\agentflow-dispatch")
    seen = {}

    class _Proc:
        returncode = 0

        def wait(self, timeout=None):
            return 0

    def fake_create(cmd, cwd, **kw):
        seen["cmd"], seen["cwd"], seen["kw"] = cmd, cwd, kw
        os.write(kw["stdout_handle"], json.dumps(payload).encode())
        return _Proc()

    real_open, real_close = os.open, os.close
    monkeypatch.setattr(runner, "_create_process", fake_create)
    # Only the NUL stdin open/close is faked; the stdout temp file keeps the
    # real calls so the fake child can write the listing into it.
    monkeypatch.setattr(runner.os, "open",
                        lambda p, *a, **k: 0 if p == "NUL" else real_open(p, *a, **k))
    monkeypatch.setattr(runner.os, "close",
                        lambda fd: None if fd == 0 else real_close(fd))
    monkeypatch.setattr(runner, "_inheritable_os_handle", lambda fd: fd)
    sessions = runner.devin_sessions(tmp_path, "C:/devin.exe")
    assert [s["id"] for s in sessions] == ["s-1"]
    assert seen["cmd"] == ["C:/devin.exe", "list", "--format", "json"]
    assert seen["cwd"] == tmp_path
    assert seen["kw"]["desktop"] == r"WinSta0\agentflow-dispatch"
    assert seen["kw"]["flags"] & subprocess.CREATE_NEW_CONSOLE


def test_devin_sessions_falls_back_to_hidden_console_when_desktop_spawn_fails(
        tmp_path, monkeypatch):
    """The listing degrades exactly like launch(): a desktop that exists but
    won't spawn drops to the hidden-console subprocess.run - never a crash,
    never a visible window by default."""
    payload = [{"id": "s-2", "last_activity_at": 9}]
    _as_windows(monkeypatch)
    monkeypatch.setattr(runner, "hidden_desktop",
                        lambda: r"WinSta0\agentflow-dispatch")
    monkeypatch.setattr(runner, "_create_process",
                        lambda *a, **kw: (_ for _ in ()).throw(OSError("denied")))
    real_open, real_close = os.open, os.close
    monkeypatch.setattr(runner.os, "open",
                        lambda p, *a, **k: 0 if p == "NUL" else real_open(p, *a, **k))
    monkeypatch.setattr(runner.os, "close",
                        lambda fd: None if fd == 0 else real_close(fd))
    monkeypatch.setattr(runner, "_inheritable_os_handle", lambda fd: fd)

    class _Out:
        returncode = 0
        stdout = json.dumps(payload)

    monkeypatch.setattr(runner.subprocess, "run", lambda *a, **k: _Out())
    sessions = runner.devin_sessions(tmp_path, "C:/devin.exe")
    assert [s["id"] for s in sessions] == ["s-2"]


def test_devin_sessions_kills_and_returns_empty_on_desktop_timeout(
        tmp_path, monkeypatch):
    """subprocess.run kills the child on timeout; the desktop spawn must do
    the same - and a timed-out listing already failed, so [] with no
    hidden-console retry doubling the stall."""
    _as_windows(monkeypatch)
    monkeypatch.setattr(runner, "hidden_desktop",
                        lambda: r"WinSta0\agentflow-dispatch")
    killed = []

    class _Proc:
        returncode = None

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired(cmd="devin", timeout=timeout)

        def kill(self):
            killed.append(True)

    monkeypatch.setattr(runner, "_create_process", lambda *a, **kw: _Proc())
    real_open, real_close = os.open, os.close
    monkeypatch.setattr(runner.os, "open",
                        lambda p, *a, **k: 0 if p == "NUL" else real_open(p, *a, **k))
    monkeypatch.setattr(runner.os, "close",
                        lambda fd: None if fd == 0 else real_close(fd))
    monkeypatch.setattr(runner, "_inheritable_os_handle", lambda fd: fd)
    assert runner.devin_sessions(tmp_path, "C:/devin.exe") == []
    assert killed == [True]


def test_latest_session_picks_most_recent():
    assert runner.latest_session([]) is None
    s = runner.latest_session([{"id": "a", "last_activity_at": 5},
                               {"id": "b", "last_activity_at": 9}])
    assert s["id"] == "b"


def test_resume_command(tmp_path):
    cmd = runner.build_resume_command("C:/devin.exe", "sess-1", "finish verify",
                                      tmp_path / "run.devin.json")
    assert cmd[:4] == ["C:/devin.exe", "--resume", "sess-1", "-p"]
    assert "finish verify" in cmd
    assert cmd[cmd.index("--config") + 1] == str(tmp_path / "run.devin.json")
    assert "--resume" not in runner.build_command("devin", "C:/devin.exe", "p", None)


def test_nudge_record_refuses_a_live_run(tmp_path):
    from datetime import datetime
    record = {"pid": os.getpid(), "started": datetime.now().isoformat(timespec="seconds")}
    result = runner.nudge_record(record, tmp_path, "C:/devin.exe", "go",
                                 tmp_path / "n.log",
                                 sessions_fn=lambda *a: [{"id": "s"}],
                                 launch_fn=lambda *a: pytest.fail("must not launch"))
    assert "still alive" in result["error"]


def test_nudge_record_refuses_without_a_session(tmp_path):
    record = {"pid": -1, "log": str(tmp_path / "old.log")}
    result = runner.nudge_record(record, tmp_path, "C:/devin.exe", "go",
                                 tmp_path / "n.log",
                                 sessions_fn=lambda *a: [],
                                 launch_fn=lambda *a: pytest.fail("must not launch"))
    assert "no devin session" in result["error"]


def test_nudge_record_resumes_with_the_runs_sandbox_config(tmp_path):
    devin_json = tmp_path / "old.devin.json"
    devin_json.write_text("{}", encoding="utf-8")
    log = tmp_path / "old.log"
    log.write_text("", encoding="utf-8")
    record = {"pid": -1, "log": str(log)}
    launched = {}

    class _Proc:
        pid = 4321

    def fake_launch(command, cwd, log_path, **kw):
        launched.update(command=command, cwd=cwd, log_path=log_path)
        return _Proc()

    result = runner.nudge_record(record, tmp_path, "C:/devin.exe", "finish the verify",
                                 tmp_path / "n.log",
                                 sessions_fn=lambda *a: [{"id": "sess-9", "last_activity_at": 1}],
                                 launch_fn=fake_launch)
    assert result == {"pid": 4321, "session": "sess-9",
                      "log_path": str(tmp_path / "n.log")}
    assert launched["cwd"] == tmp_path
    assert launched["command"][:3] == ["C:/devin.exe", "--resume", "sess-9"]
    assert launched["command"][launched["command"].index("--config") + 1] == str(devin_json)


class _Proc:
    pid = 4321


def _nudge_fixture(tmp_path, permissions):
    """A dead run's record plus the .devin.json snapshot beside its log."""
    devin_json = tmp_path / "old.devin.json"
    devin_json.write_text(json.dumps(permissions), encoding="utf-8")
    log_file = tmp_path / "old.log"
    log_file.write_text("", encoding="utf-8")
    return {"pid": -1, "log": str(log_file)}, devin_json


def test_nudge_never_refreshes_rules_when_the_flag_is_off(tmp_path, monkeypatch):
    """Default off (class-(d) fix is opt-in): the seam makes zero calls to
    write_devin_config and the resume re-uses the snapshot verbatim."""
    record, devin_json = _nudge_fixture(
        tmp_path, {"permissions": {"allow": [], "deny": []}})
    monkeypatch.setattr(config, "rule_refresh_enabled", lambda env=None: False)
    monkeypatch.setattr(runner, "write_devin_config",
                        lambda *a, **k: pytest.fail("write_devin_config called with the flag off"))
    result = runner.nudge_record(record, tmp_path, "C:/devin.exe", "go",
                                 tmp_path / "n.log",
                                 sessions_fn=lambda *a: [{"id": "s"}],
                                 launch_fn=lambda *a, **k: _Proc())
    assert result["pid"] == 4321


def test_nudge_dry_run_logs_the_diff_and_writes_nothing(tmp_path, monkeypatch, caplog):
    """Flag on + dry-run on (the shipped default): the seam reports what a
    refresh would add and launches on the snapshot unchanged."""
    record, devin_json = _nudge_fixture(
        tmp_path, {"permissions": {"allow": [], "deny": []}})
    monkeypatch.setattr(config, "rule_refresh_enabled", lambda env=None: True)
    monkeypatch.setattr(config, "rule_refresh_dry_run", lambda env=None: True)
    monkeypatch.setattr(config, "load_devin_rules",
                        lambda: (("Exec(new-allow)",), ()))
    monkeypatch.setattr(runner, "write_devin_config",
                        lambda *a, **k: pytest.fail("a dry run must not write"))
    launched = {}
    with caplog.at_level(logging.INFO, logger="directive_queue_mcp.runner"):
        runner.nudge_record(record, tmp_path, "C:/devin.exe", "go",
                            tmp_path / "n.log",
                            sessions_fn=lambda *a: [{"id": "s"}],
                            launch_fn=lambda *a, **k: launched.update(command=a[0]) or _Proc())
    assert "rule refresh would add: ['Exec(new-allow)']" in caplog.text
    assert launched["command"][launched["command"].index("--config") + 1] == str(devin_json)


def test_nudge_no_rule_diff_means_no_refresh_write(tmp_path, monkeypatch):
    """An unchanged live set never rewrites the snapshot, flag on or off."""
    record, devin_json = _nudge_fixture(
        tmp_path, {"permissions": {"allow": ["Exec(a)"], "deny": ["Exec(d)"]}})
    monkeypatch.setattr(config, "rule_refresh_enabled", lambda env=None: True)
    monkeypatch.setattr(config, "rule_refresh_dry_run", lambda env=None: False)
    monkeypatch.setattr(config, "load_devin_rules", lambda: (("Exec(a)",), ("Exec(d)",)))
    monkeypatch.setattr(runner, "write_devin_config",
                        lambda *a, **k: pytest.fail("refresh fired on an identical rule set"))
    runner.nudge_record(record, tmp_path, "C:/devin.exe", "go", tmp_path / "n.log",
                        sessions_fn=lambda *a: [{"id": "s"}],
                        launch_fn=lambda *a, **k: _Proc())


def test_nudge_per_run_push_denies_are_not_a_dropped_deny(tmp_path, monkeypatch):
    """The push grant's suffix denies live only in the file: unfiltered they
    read as 'the live set dropped a deny' and the refresh could never fire.
    A snapshot carrying them must still refresh on a plain added allow."""
    record, devin_json = _nudge_fixture(
        tmp_path, {"permissions": {
            "allow": ["Exec(git push origin directive/foo)"],
            "deny": ["Exec(git push origin directive/foo!)"]}})
    monkeypatch.setattr(config, "rule_refresh_enabled", lambda env=None: True)
    monkeypatch.setattr(config, "rule_refresh_dry_run", lambda env=None: False)
    monkeypatch.setattr(config, "load_devin_rules", lambda: (("Exec(new-allow)",), ()))
    monkeypatch.setattr(config, "DEVIN_BASE_CONFIG", tmp_path / "no-base.json")
    launched = {}
    runner.nudge_record(record, tmp_path, "C:/devin.exe", "go",
                        tmp_path / "n.log",
                        sessions_fn=lambda *a: [{"id": "s"}],
                        launch_fn=lambda *a, **k: launched.update(command=a[0]) or _Proc())
    refreshed = tmp_path / "n.devin.json"
    assert launched["command"][launched["command"].index("--config") + 1] == str(refreshed)
    payload = json.loads(refreshed.read_text(encoding="utf-8"))
    assert "Exec(new-allow)" in payload["permissions"]["allow"]
    # The run's own branch grant is regenerated, not dropped or widened.
    assert "Exec(git push origin directive/foo)" in payload["permissions"]["allow"]
    assert any(r.startswith("Exec(git push origin directive/foo")
               for r in payload["permissions"]["deny"])
    # The snapshot itself is left untouched.
    assert json.loads(devin_json.read_text(encoding="utf-8")) == {
        "permissions": {"allow": ["Exec(git push origin directive/foo)"],
                        "deny": ["Exec(git push origin directive/foo!)"]}}


def test_nudge_a_dropped_deny_blocks_the_refresh_and_is_reported(tmp_path, monkeypatch, caplog):
    record, devin_json = _nudge_fixture(
        tmp_path, {"permissions": {"allow": [], "deny": ["Exec(d-old)"]}})
    monkeypatch.setattr(config, "rule_refresh_enabled", lambda env=None: True)
    monkeypatch.setattr(config, "rule_refresh_dry_run", lambda env=None: False)
    monkeypatch.setattr(config, "load_devin_rules", lambda: (("Exec(new-allow)",), ()))
    monkeypatch.setattr(runner, "write_devin_config",
                        lambda *a, **k: pytest.fail("a dropped deny must not be refreshed over"))
    with caplog.at_level(logging.INFO, logger="directive_queue_mcp.runner"):
        runner.nudge_record(record, tmp_path, "C:/devin.exe", "go", tmp_path / "n.log",
                            sessions_fn=lambda *a: [{"id": "s"}],
                            launch_fn=lambda *a, **k: _Proc())
    assert "Exec(d-old)" in caplog.text and "dropped" in caplog.text
    assert not (tmp_path / "n.devin.json").exists()


def test_rule_refresh_flags_read_the_install_config(tmp_path, monkeypatch):
    """Both flags fail safe on every broken/missing path: refresh defaults off,
    dry-run defaults on, and a bad TOML file cannot turn either around."""
    monkeypatch.delenv("AGENTFLOW_CONFIG", raising=False)
    assert config.rule_refresh_enabled() is False
    assert config.rule_refresh_dry_run() is True
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text("[queue]\nrule_refresh = true\n", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    assert config.rule_refresh_enabled() is True
    assert config.rule_refresh_dry_run() is True          # key absent -> dry
    cfg.write_text("[queue]\nrule_refresh = true\nrule_refresh_dry_run = false\n",
                   encoding="utf-8")
    assert config.rule_refresh_dry_run() is False
    cfg.write_text("{not toml", encoding="utf-8")
    assert config.rule_refresh_enabled() is False
    assert config.rule_refresh_dry_run() is True


def test_log_tail_returns_the_last_400_chars(tmp_path):
    log = tmp_path / "run.log"
    log.write_text("x" * 500 + "tail-end\n", encoding="utf-8")
    tail = runner.log_tail(log)
    assert len(tail) == 400 and tail.endswith("tail-end")


def test_log_tail_is_empty_for_missing_or_empty_logs(tmp_path):
    assert runner.log_tail(tmp_path / "nope.log") == ""
    log = tmp_path / "empty.log"
    log.write_text("   \n", encoding="utf-8")
    assert runner.log_tail(log) == ""


def test_every_policy_suite_command_has_an_allow_rule():
    """A repo's declared suite command must be runnable inside a dispatch.

    2026-09-22: Portfolio's suite runs through `uv run --no-project ...` because the
    repo has no project venv. No allow rule matched it, so every dispatched Portfolio
    run was refused at the exact step the directive told it to perform. The policy
    file and the allow list have to agree, or the floor check is unreachable.
    """
    commands = ["uv run pytest -q",
                "uv run --no-project --python 3.12 --with pytest --with pyyaml pytest -q",
                "npx vitest run"]
    prefixes = tuple(r[len("Exec("):].rstrip(")") for r in config.DEVIN_ALLOW_RULES
                     if r.startswith("Exec("))
    for command in commands:
        assert command.startswith(prefixes), command


def test_every_dispatch_rule_is_shaped_so_devin_accepts_it():
    """A rule missing its closing paren is silently ignored by the Devin CLI.

    2026-09-22: 64 of the allow rules were written unclosed (`Exec(npx tsc`,
    `Exec(uv run python -m pytest`, `Exec(diff`, ...). Every one was inert, which is
    why dispatched runs kept dying on commands the rules appeared to grant - npx tsc
    in RFDGameStudio, Portfolio's own suite command. The shape is the contract -
    and it holds for deny too: unclosed denies were dead text that left
    `git branch -d`, `git commit --amend` and `ls env:` inside allowed prefixes.
    """
    shape = re.compile(r"^[A-Za-z]+\(.*\)$|^mcp__[A-Za-z0-9_-]+__[A-Za-z0-9_-]+$")
    for rule in (*config.DEVIN_ALLOW_RULES, *config.DEVIN_DENY_RULES):
        assert shape.match(rule), rule
    rules_file = Path(config.__file__).resolve().parents[1] / "devin_rules.json"
    data = json.loads(rules_file.read_text(encoding="utf-8"))
    for rule in (*data["allow"], *data["deny"]):
        assert shape.match(rule), rule


def test_run_config_does_not_inherit_the_base_configs_permissions(tmp_path, monkeypatch):
    """A dispatched run gets our reviewed rules and nothing the base config collected.

    2026-09-22: the live base config carried Fetch(domain:*), bare Exec(python),
    bare Exec(git) - which defeats Exec(git push) by prefix - and an empty Write().
    Every dispatched run inherited them, and no rule granted its own worktree.
    """
    base = tmp_path / "config.json"
    base.write_text(json.dumps({
        "version": 1,
        "theme_mode": "dark",
        "permissions": {"allow": ["Fetch(domain:*)", "Exec(python)", "Exec(git)", "Write()"],
                        "deny": []},
    }), encoding="utf-8")
    monkeypatch.setattr(config, "DEVIN_BASE_CONFIG", base)
    worktree = tmp_path / "wt"
    out = json.loads(runner.write_devin_config(tmp_path / "run.devin.json", worktree)
                     .read_text(encoding="utf-8"))
    allow = out["permissions"]["allow"]
    assert "Fetch(domain:*)" not in allow
    assert "Exec(python)" not in allow and "Exec(git)" not in allow
    assert "Write()" not in allow
    assert f"Write({worktree})" in allow and f"Read({worktree})" in allow
    assert "Exec(git status)" in allow                 # our reviewed set is there
    assert "Exec(git merge )" in out["permissions"]["deny"]
    assert out["theme_mode"] == "dark"                 # non-permission keys carry over


def test_write_devin_config_grants_read_of_devins_own_overflow_dir(tmp_path, monkeypatch):
    """devin.exe writes long shell output under %TEMP%\\devin.exe-overflows\\... and
    then reads it back itself - without a grant that read is refused (seen live:
    `sed -n 95,113p "C:\\Users\\...\\Temp\\devin.exe-overflows\\shell-...\\content.txt"`).
    The grant must be present whether or not a worktree was passed."""
    monkeypatch.setattr(config, "DEVIN_BASE_CONFIG", tmp_path / "no-base.json")
    monkeypatch.setenv("TEMP", str(tmp_path / "temp"))
    out = json.loads(runner.write_devin_config(tmp_path / "run.devin.json")
                     .read_text(encoding="utf-8"))
    expected = f"Read({tmp_path / 'temp' / 'devin.exe-overflows'})"
    assert expected in out["permissions"]["allow"]


def test_write_devin_config_overflow_grant_survives_a_worktree_too(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DEVIN_BASE_CONFIG", tmp_path / "no-base.json")
    monkeypatch.setenv("TEMP", str(tmp_path / "temp"))
    worktree = tmp_path / "wt"
    out = json.loads(runner.write_devin_config(tmp_path / "run.devin.json", worktree)
                     .read_text(encoding="utf-8"))
    allow = out["permissions"]["allow"]
    assert f"Write({worktree})" in allow and f"Read({worktree})" in allow
    assert f"Read({tmp_path / 'temp' / 'devin.exe-overflows'})" in allow


def test_write_devin_config_passes_through_a_declared_extra_read_root(tmp_path, monkeypatch):
    """A directive's `## Sandbox needs` Read(...) line, already vetted by
    sandbox.validate, rides into the run's own config as a plain extra allow rule."""
    monkeypatch.setattr(config, "DEVIN_BASE_CONFIG", tmp_path / "no-base.json")
    extra_root = tmp_path / "sibling-repo"
    out = json.loads(runner.write_devin_config(
        tmp_path / "run.devin.json", extra_allow=[f"Read({extra_root})"]
    ).read_text(encoding="utf-8"))
    assert f"Read({extra_root})" in out["permissions"]["allow"]


def test_one_command_rule_is_prominent_and_forbids_compound_shells(tmp_path):
    """2026-09-26 Tower forensics: refusals were not limited to a regex "|" - a
    plain `Get-ChildItem ... | Select-Object`, a `cd <wt> && grep ...`, and
    multi-`&&` git chains all died the same way. The rule must be explicit and
    stated first among the branch rules, not buried after NO_SERVERS_RULE."""
    for needle in ("One command per shell call", "no cd prefix", "python -c",
                  "Read, Grep and Glob"):
        assert needle in runner.ONE_COMMAND_RULE
    prompt = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md", "directive/demo-d",
                                 tmp_path / "wt")
    assert runner.ONE_COMMAND_RULE in prompt
    assert prompt.index(runner.ONE_COMMAND_RULE) < prompt.index(runner.NO_SERVERS_RULE)


def test_tobor_prompt_has_no_one_command_rule(tmp_path):
    prompt = runner.build_prompt(tmp_path / "D.md", "R", "D.md", None, tmp_path)
    assert "One command per shell call" not in prompt


def test_build_prompt_appends_the_focus_pack_after_everything(tmp_path):
    """Focus_Pack_Context_Directive: the hyper-focus repo pack rides in as one
    appended `parts` entry, after every rule and instruction already there."""
    base = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md", "directive/demo-d",
                               tmp_path / "wt")
    prompt = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md", "directive/demo-d",
                                 tmp_path / "wt", focus_pack="Roadmap: M1\n- M1.1: step (S)")
    assert "Context on this repo:" in prompt and "Roadmap: M1" in prompt
    assert prompt.startswith(base)          # appended, nothing restructured
    assert prompt.index("Only Robert marks work Done.") < prompt.index("Context on this repo:")


def test_build_prompt_default_focus_pack_is_byte_identical(tmp_path):
    args = (tmp_path / "d.md", "DemoRepo", "d.md", "directive/demo-d", tmp_path / "wt")
    assert runner.build_prompt(*args, focus_pack="") == runner.build_prompt(*args)


def test_sed_dash_n_is_granted_in_both_rule_sets():
    """`sed -n "25,37p" file` had no rule at all and was refused even standalone
    (2026-09-26 Tower forensics), not only as part of a chained command."""
    import json as _json
    rules = _json.loads((Path(config.__file__).resolve().parents[1] / "devin_rules.json")
                        .read_text(encoding="utf-8"))["allow"]
    assert "Exec(sed -n)" in config.DEVIN_ALLOW_RULES
    assert "Exec(sed -n)" in rules
    assert "Exec(sed)" not in config.DEVIN_ALLOW_RULES  # narrow: -n only, not the bare binary


def test_probe_rule_forbids_pipe_characters_in_search_patterns():
    """A Select-String -Pattern with a regex alternation ("|") reads as a shell
    pipe to the compound-command detector and gets refused - a false positive on
    an in-worktree read the run genuinely needs."""
    assert "built-in Grep/Read tools" in runner.PROBE_RULE
    assert "never put |, ( or ) inside a pattern argument" in runner.PROBE_RULE
    assert "run separate searches instead" in runner.PROBE_RULE


def test_diagnose_log_names_a_dropped_permission_stream_before_the_generic_marker(tmp_path):
    """The Tower incident: `sse stream error` appeared right before a wall of
    rejections. It must win over the generic "rejected a tool call" diagnosis so
    the run is not misread as a real permission refusal."""
    log = tmp_path / "run.log"
    log.write_text(
        "working...\n"
        "sse stream error: error decoding response body\n"
        "rejected a tool call that requires confirmation\n",
        encoding="utf-8",
    )
    diagnosis = runner.diagnose_log(log)
    assert diagnosis is not None
    assert "transient" in diagnosis.lower()
    assert "resume" in diagnosis.lower()


def test_diagnose_log_treats_sse_alone_as_transient(tmp_path):
    """No confirmation-refusal text at all - just the transport error - still
    reads as transient, not as "nothing recognised"."""
    log = tmp_path / "run.log"
    log.write_text("sse stream error: error decoding response body\n", encoding="utf-8")
    assert "transient" in runner.diagnose_log(log).lower()


def test_diagnose_log_prefers_a_prior_real_refusal_over_a_later_sse_line(tmp_path):
    """devin-overseer, 2026-09-26: the SSE line can be a coincident symptom sitting
    after a genuine rule refusal that has nothing to do with it. When the
    confirmation-refusal marker comes FIRST, that is the real, terminal diagnosis -
    a later SSE line must not retroactively wave it away as transient."""
    log = tmp_path / "run.log"
    log.write_text(
        "rejected a tool call that requires confirmation\n"
        "sse stream error: error decoding response body\n",
        encoding="utf-8",
    )
    diagnosis = runner.diagnose_log(log)
    assert diagnosis is not None
    assert "blocked by permission policy" in diagnosis
    assert "transient" not in diagnosis.lower()


def test_diagnose_log_matches_the_clipped_refusal_variant(tmp_path):
    """2026-09-28 (mail #1073/#1074): the near-variant "rejected a tool call"
    printed WITHOUT "that requires confirmation" is the same death class."""
    log = tmp_path / "run.log"
    log.write_text("setting up the worktree\nrejected a tool call\n",
                   encoding="utf-8")
    diagnosis = runner.diagnose_log(log)
    assert diagnosis is not None and "blocked by permission policy" in diagnosis


def test_diagnose_log_ignores_a_rejection_the_run_survived(tmp_path):
    """mail #1073's cleanroom case: the rejection sat mid-log and the run worked
    ~25 minutes past it before vanishing. Ending on real output, not on the
    rejection, is not a refusal-death - the generic dead-run note applies."""
    log = tmp_path / "run.log"
    log.write_text(
        "rejected a tool call that requires confirmation\n"
        "uv run pytest -q\n"
        "1742 passed\n",
        encoding="utf-8",
    )
    assert runner.diagnose_log(log) is None


def test_diagnose_log_still_names_a_refusal_before_only_noise(tmp_path):
    """A refusal-death's real tail is a wall of rejection lines and transport
    noise - lines that cannot disprove the death. Only real output after the
    last rejection's own line does."""
    log = tmp_path / "run.log"
    log.write_text(
        "rejected a tool call\n"
        "rejected a tool call that requires confirmation\n"
        "sse stream error: error decoding response body\n"
        "\n",
        encoding="utf-8",
    )
    diagnosis = runner.diagnose_log(log)
    assert diagnosis is not None and "blocked by permission policy" in diagnosis


def test_prompt_forbids_pipes_and_redirects(tmp_path):
    r"""Both killed real runs on 2026-09-22: `diff ... | head -100` in Portfolio and
    `ls docs\directives 2>$null` in VoidDrift. A pipe or a redirect makes the call
    confirmation-gated, and a refusal ends the run, so the prompt has to say so."""
    prompt = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md", "directive/demo-d", tmp_path / "wt")
    assert "no pipes" in prompt
    assert "no redirects" in prompt


def _verdict(payload: dict, command: str) -> str:
    """What the run's config does with a command, in the engine's own semantics:
    case-insensitive prefix match, deny always wins, no match means refused."""
    def prefixes(section):
        return [r[len("Exec("):-1].lower() for r in payload["permissions"][section]
                if r.startswith("Exec(")]
    cmd = command.lower()
    if any(cmd.startswith(p) for p in prefixes("deny")):
        return "denied"
    if any(cmd.startswith(p) for p in prefixes("allow")):
        return "allowed"
    return "refused"


def _run_config(tmp_path, monkeypatch, branch=None):
    monkeypatch.setattr(config, "DEVIN_BASE_CONFIG", tmp_path / "no-base.json")
    out = runner.write_devin_config(tmp_path / "run.devin.json", tmp_path / "wt",
                                    branch=branch)
    return json.loads(out.read_text(encoding="utf-8"))


def test_per_run_config_grants_push_of_the_runs_own_branch_only(tmp_path, monkeypatch):
    """The completion criterion: a directive/foo run can publish that branch and
    nothing else. 2026-09-22 three runs marked Review while their commits never
    left the worktree - this is the grant that was missing. It is injected per
    run, never into the global file, because deny wins over allow: a global push
    deny kills the grant, a global allow broad enough to work leaks pushes."""
    payload = _run_config(tmp_path, monkeypatch, branch="directive/foo")
    verdict = lambda cmd: _verdict(payload, cmd)
    assert verdict("git push origin directive/foo") == "allowed"
    assert verdict("git push -u origin directive/foo") == "allowed"
    for cmd in (
            # main/master and integration shapes
            "git push origin main", "git push origin master",
            "git push -u origin main", "git push upstream directive/foo",
            "git push origin HEAD:main", "git push origin refs/heads/main",
            "git push origin :main", "git push . HEAD:main",
            # force/delete forms, wherever the flag sits
            "git push --force", "git push --force-with-lease",
            "git push -f origin directive/foo", "git push -d origin directive/foo",
            "git push origin --delete directive/foo", "git push --delete origin x",
            "git push origin -f", "git push -u origin --force",
            # other branches and remotes simply have no allow
            "git push origin directive/bar", "git push origin feature/x",
            "git push origin", "git push", "git push upstream main",
            # extensions of the granted literal itself
            "git push origin directive/foo --force",
            "git push origin directive/foo:main",
            "git push origin directive/foo extra",
            "git push origin directive/foo^:main",
            "git push origin directive/foo~2:main",
            "git push origin directive/foobar",
            "git push origin directive/foo-bar",
            "git push -u origin directive/foo:main",
            "git push -u origin directive/foo --force",
            # every other tier-b verb
            "git merge main", "git rebase main", "git reset --hard",
            "git checkout main", "git switch main", "git stash",
            "git restore .", "git commit --amend", "git tag v1",
            "git branch -D x", "git branch -f x y", "git remote add o u",
            "git remote set-url o u", "git worktree add x", "git config x y",
            "git -C repo status"):
        assert verdict(cmd) != "allowed", cmd


def test_per_run_config_without_a_directive_branch_grants_no_push(tmp_path, monkeypatch):
    """Overseer configs and non-directive branches get no push grant at all -
    the global file stays maximally tight."""
    for branch in (None, "main", "feature/x", "directive/with space"):
        payload = _run_config(tmp_path, monkeypatch, branch=branch)
        assert not any(r.startswith("Exec(git push") for r in payload["permissions"]["allow"]), branch
        assert _verdict(payload, "git push origin directive/foo") != "allowed", branch


def test_push_grant_rules_are_well_formed(tmp_path, monkeypatch):
    """An unclosed Exec( rule is silently ignored by the CLI - the injected
    rules protect a real allow, so they must all be parseable."""
    payload = _run_config(tmp_path, monkeypatch, branch="directive/foo")
    shape = re.compile(r"^[A-Za-z]+\(.*\)$|^mcp__[A-Za-z0-9_-]+__[A-Za-z0-9_-]+$")
    for section in ("allow", "deny"):
        for rule in payload["permissions"][section]:
            assert shape.match(rule), rule


def test_devin_prompt_tells_the_run_to_publish_its_branch(tmp_path):
    """The grant is useless if the run never tries it - the prompt names the one
    push that works. Claude runs do not get the line: their allowedTools cannot
    express the scoped deny set, so for them every push stays refused."""
    prompt = runner.build_prompt(tmp_path / "d.md", "R", "d.md", "directive/r-d",
                                 tmp_path / "wt", agent="devin")
    assert "git push -u origin directive/r-d" in prompt
    for agent in ("devin-tower", "devin-laptop"):
        assert "git push -u origin directive/r-d" in runner.build_prompt(
            tmp_path / "d.md", "R", "d.md", "directive/r-d", tmp_path / "wt", agent=agent)
    for agent in ("claude", "claude-tower", "tobor", None):
        assert "git push -u" not in runner.build_prompt(
            tmp_path / "d.md", "R", "d.md", "directive/r-d", tmp_path / "wt", agent=agent)


def test_a_code_run_is_told_how_to_probe_without_a_confirmation(tmp_path):
    prompt = runner.build_prompt(tmp_path / "D.md", "R", "D.md", "directive/r-d", tmp_path,
                                 agent="devin")
    assert runner.PROBE_RULE in prompt
    assert "never git -C" in runner.PROBE_RULE and "node -e" in runner.PROBE_RULE
    assert runner.PROBE_RULE not in runner.build_prompt(tmp_path / "D.md", "R", "D.md", None,
                                                        tmp_path, agent="tobor")


def test_version_probes_are_granted_exactly_in_both_rule_sets():
    import json as _json
    rules = _json.loads((Path(config.__file__).resolve().parents[1] / "devin_rules.json")
                        .read_text(encoding="utf-8"))["allow"]
    for probe in ("Exec(node --version)", "Exec(npm --version)", "Exec(npx --version)",
                  "Exec(uv --version)"):
        assert probe in config.DEVIN_ALLOW_RULES and probe in rules
    for broad in ("Exec(node)", "Exec(npm)", "Exec(npx)", "Exec(uv)", "Exec(node -e)"):
        assert broad not in config.DEVIN_ALLOW_RULES and broad not in rules


def test_refusal_class_evidence_rules_are_granted_exactly_in_both_rule_sets():
    """2026-09-26 evidence review (452 headless-dispatch refusals over 7 days): these seven
    narrow shapes were the missing-allow-rule refusals worth a permanent grant - each read-only
    or a repo's own declared build/test runner, none granting install/delete/push/arbitrary-code.
    """
    import json as _json
    rules = _json.loads((Path(config.__file__).resolve().parents[1] / "devin_rules.json")
                        .read_text(encoding="utf-8"))["allow"]
    granted = (
        "Exec(test -n)",                       # 2/wk - pure boolean predicate, no side effects
        "Exec(git merge-base)",                # 4/wk - read-only, not the denied `git merge`
        "Exec(git count-objects)",             # 3/wk - read-only git diagnostic
        "Exec(devin --help)",                  # 2/wk - self-probe, same class as --version probes
        "Exec(uv run --extra dev pytest)",     # 35/wk - the single largest missing-rule shape
        "Exec(./hugo.exe --config)",           # 5/wk combined - the repo's own build runner
        "Exec(hugo.exe --config)",
    )
    for rule in granted:
        assert rule in config.DEVIN_ALLOW_RULES and rule in rules
    # Narrow: none of these open a broader, unvetted surface through the same binary.
    for broad in ("Exec(test)", "Exec(git merge)", "Exec(git count)", "Exec(devin)",
                  "Exec(uv run --extra dev)", "Exec(uv run)", "Exec(./hugo.exe)", "Exec(hugo.exe)"):
        assert broad not in config.DEVIN_ALLOW_RULES and broad not in rules


def test_git_merge_base_is_allowed_while_git_merge_stays_denied(tmp_path, monkeypatch):
    """`git merge-base` starts with the string "git merge" but is a different, read-only
    subcommand; the deny rule must not swallow it (sandbox.py's own token-wise model of this
    engine's semantics already treats them as distinct - test_sandbox.py pins the same fact)."""
    payload = _run_config(tmp_path, monkeypatch, branch="directive/foo")
    verdict = lambda cmd: _verdict(payload, cmd)
    assert verdict("git merge-base HEAD origin/main") == "allowed"
    assert verdict("git merge-base --is-ancestor HEAD origin/main") == "allowed"
    assert verdict("git merge origin/main") == "denied"
    assert verdict("git merge --ff-only origin/main") == "denied"


def test_devin_prompt_tells_the_run_how_to_reach_a_sibling_repo(tmp_path):
    """git -C is always refused (tier c, flag bypass) and a chained `cd <path> && ...` is
    refused too (compound); the only working shape is `cd <path>` as its own call, then a
    separate call - the prompt has to spell this out or a run just keeps retrying git -C."""
    prompt = runner.build_prompt(tmp_path / "D.md", "R", "D.md", "directive/r-d", tmp_path,
                                 agent="devin")
    assert "cd <path>` as its own call" in prompt
    assert "never git -C" in prompt


def test_test_runner_rule_forbids_direct_interpreter_and_node_modules_paths():
    """2026-09-26 evidence: a `.venv/Scripts/python.exe -m agentflow_loop.cli news` and a
    `node_modules/.bin/vitest` relative path both died even though the wrapped command
    (`uv run agentflow news`, `npx vitest run`) is granted - the direct path is a different,
    ungranted string."""
    assert "node_modules/.bin" in runner.TEST_RUNNER_RULE
    assert "venv interpreter path" in runner.TEST_RUNNER_RULE


def test_no_servers_rule_says_stop_not_retry_a_denied_variant():
    """2026-09-26 evidence: `git checkout --`, `git push --force`/`--no-verify`, `git reset
    --hard` and `git rm` were all retried variants of an already-denied operation - the prompt
    has to say not to try a different flag/form, not just to report the first refusal."""
    assert "never retry it with a different flag or form" in runner.NO_SERVERS_RULE


def test_no_servers_rule_names_the_safe_branch_alternative():
    """2026-09-26/27 eval-ledger review: on a detached-HEAD checkout, 7 of 15 recorded eval
    trials tried `git checkout -b <name>` to make a work branch, got refused (bare `git
    checkout` is denied in every form, not just `git checkout --`), retried the identical
    command once, and then the run just stopped - zero files ever touched. The rule named
    `git checkout --` as an intentional refusal but never said branch-creation checkout/switch
    forms are refused too, or what to do instead - `git branch <name>` stays on the same
    detached commit and is not denied."""
    assert "git checkout -b" in runner.NO_SERVERS_RULE
    assert "git switch -c" in runner.NO_SERVERS_RULE
    assert "git branch <name>" in runner.NO_SERVERS_RULE


# --- the free lane: an `aider` dispatch launches `agentflow free-run`, not a model CLI

def test_aider_command_runs_the_free_run_wrapper():
    """The wrapper does the lifecycle a model CLI cannot (test, push, report), so
    the process argv is `python -m agentflow_loop.cli free-run <repo> <file>`."""
    cmd = runner.build_command("aider", sys.executable, "", None,
                               repo="DemoRepo", filename="Phase_1_Directive.md")
    assert cmd == [sys.executable, "-m", "agentflow_loop.cli", "free-run",
                   "DemoRepo", "Phase_1_Directive.md"]


def test_aider_command_through_the_uv_fallback():
    """A venv-less queue resolves "uv" and the wrapper runs through the AgentFlow
    project instead - one checkout, and the code package must see it."""
    cmd = runner.build_command("aider", "uv", "", None,
                               repo="DemoRepo", filename="D.md")
    assert cmd[0] == "uv" and cmd[1:3] == ["run", "--project"]
    assert cmd[-4:] == ["agentflow", "free-run", "DemoRepo", "D.md"]


def test_aider_host_scoped_names_build_the_same_wrapper():
    for agent in ("aider-tower", "aider-laptop"):
        cmd = runner.build_command(agent, sys.executable, "", None,
                                   repo="DemoRepo", filename="D.md")
        assert cmd[-3:] == ["free-run", "DemoRepo", "D.md"]


def test_aider_command_needs_the_directive_coordinates():
    with pytest.raises(runner.RunnerError, match="repo"):
        runner.build_command("aider", sys.executable, "", None)


def test_aider_is_a_code_agent_on_every_route():
    assert set(runner.FREE_AGENTS) <= set(runner.AGENTS)
    assert set(runner.FREE_AGENTS) <= set(runner.CODE_AGENTS)


def test_resolve_cli_for_aider_is_this_interpreter():
    """agentflow_loop is importable from the workspace interpreter, so the
    wrapper runs under the queue's own Python."""
    assert runner.resolve_cli("aider") == sys.executable


def test_resolve_cli_for_aider_falls_back_to_uv(monkeypatch):
    monkeypatch.setitem(sys.modules, "agentflow_loop", None)
    monkeypatch.setitem(sys.modules, "agentflow_loop.cli", None)
    monkeypatch.setattr(runner.shutil, "which",
                        lambda name: "/usr/bin/uv" if name == "uv" else None)
    assert runner.resolve_cli("aider") == "uv"


def test_resolve_cli_for_aider_fails_closed_without_either(monkeypatch):
    monkeypatch.setitem(sys.modules, "agentflow_loop", None)
    monkeypatch.setitem(sys.modules, "agentflow_loop.cli", None)
    monkeypatch.setattr(runner.shutil, "which", lambda name: None)
    with pytest.raises(runner.RunnerError, match="free run"):
        runner.resolve_cli("aider")


# --- the antigravity lane: an `antigravity` dispatch launches `agentflow antigravity-run`

def test_antigravity_command_runs_the_wrapper_not_agy():
    """`agy -p` cannot report to the queue and its denials are soft (exit 0 with
    a denied_actions array), so the process argv is the wrapper, never agy
    itself - the wrapper resolves the agy binary at run time."""
    cmd = runner.build_command("antigravity", sys.executable, "", None,
                               repo="DemoRepo", filename="D.md")
    assert cmd == [sys.executable, "-m", "agentflow_loop.cli", "antigravity-run",
                   "DemoRepo", "D.md"]
    # argv[0] is the interpreter - check its basename so a checkout path
    # containing 'agy' (e.g. worktree wt-agy) cannot false-positive.
    assert "agy" not in os.path.basename(str(cmd[0])).lower()
    assert not any("agy" in str(part).lower() for part in cmd[1:])


def test_antigravity_command_through_the_uv_fallback():
    cmd = runner.build_command("antigravity", "uv", "", None,
                               repo="DemoRepo", filename="D.md")
    assert cmd[0] == "uv" and cmd[1:3] == ["run", "--project"]
    assert cmd[-4:] == ["agentflow", "antigravity-run", "DemoRepo", "D.md"]


def test_antigravity_host_scoped_names_build_the_same_wrapper():
    for agent in runner.ANTIGRAVITY_AGENTS:
        cmd = runner.build_command(agent, sys.executable, "", None,
                                   repo="DemoRepo", filename="D.md")
        assert cmd[-3:] == ["antigravity-run", "DemoRepo", "D.md"]


def test_antigravity_command_needs_the_directive_coordinates():
    with pytest.raises(runner.RunnerError, match="repo"):
        runner.build_command("antigravity", sys.executable, "", None)


def test_antigravity_is_a_code_agent_on_every_route():
    assert runner.ANTIGRAVITY_AGENTS == ("antigravity", "tower-d",
                                       "antigravity-laptop", "antigravity-cleanroom")
    assert set(runner.ANTIGRAVITY_AGENTS) <= set(runner.AGENTS)
    assert set(runner.ANTIGRAVITY_AGENTS) <= set(runner.CODE_AGENTS)


def test_resolve_cli_for_antigravity_is_this_interpreter():
    assert runner.resolve_cli("antigravity") == sys.executable
    assert runner.resolve_cli("tower-d") == sys.executable


def test_resolve_cli_for_antigravity_falls_back_to_uv(monkeypatch):
    monkeypatch.setitem(sys.modules, "agentflow_loop", None)
    monkeypatch.setitem(sys.modules, "agentflow_loop.cli", None)
    monkeypatch.setattr(runner.shutil, "which",
                        lambda name: "/usr/bin/uv" if name == "uv" else None)
    assert runner.resolve_cli("antigravity") == "uv"


def test_resolve_cli_for_antigravity_fails_closed_without_either(monkeypatch):
    monkeypatch.setitem(sys.modules, "agentflow_loop", None)
    monkeypatch.setitem(sys.modules, "agentflow_loop.cli", None)
    monkeypatch.setattr(runner.shutil, "which", lambda name: None)
    with pytest.raises(runner.RunnerError, match="antigravity run"):
        runner.resolve_cli("antigravity")


# --- canonical-remote push routing (Canonical_Remote_Directive item b) -------------


def _remote_repo(tmp_path, remotes: dict) -> Path:
    """A real checkout with the remotes named so canonical_remote_name can
    resolve the account. The URLs are identities only - nothing is fetched."""
    root = tmp_path / "DemoRepo"
    root.mkdir()
    run_git(root, "init", "-q", "-b", "main")
    for name, url in remotes.items():
        run_git(root, "remote", "add", name, url)
    return root


def _publish_config(tmp_path, monkeypatch, url="git@github.com-personal:rfd62794/DemoRepo.git"):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f'[publish]\nurl = "{url}"\n', encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    return cfg


def test_push_grant_is_byte_identical_when_origin_is_canonical(tmp_path, monkeypatch):
    """The laptop's shape - origin names the canonical account, so the grant is
    exactly the plain push pair and deny set today's dispatch writes."""
    repo_root = _remote_repo(tmp_path, {
        "origin": "git@github.com-personal:rfd62794/DemoRepo.git"})
    allow, deny = runner._push_grant(repo_root, "DemoRepo", "directive/foo")
    assert allow == ["Exec(git push origin directive/foo)",
                     "Exec(git push -u origin directive/foo)"]
    assert {r[:-2] + ")" for r in deny} == {
        f"Exec({form} origin directive/foo)"
        for form in ("git push", "git push -u")}


def test_push_grant_is_byte_identical_when_no_canonical_exists(tmp_path, monkeypatch):
    """Item (f): a team repo whose remotes carry no canonical account keeps
    the plain-origin grant - 'nothing to check' must not remove the run's only
    publish path."""
    repo_root = _remote_repo(tmp_path, {
        "origin": "https://github.com/SomeTeam/DemoRepo.git"})
    allow, deny = runner._push_grant(repo_root, "DemoRepo", "directive/foo")
    assert allow == ["Exec(git push origin directive/foo)",
                     "Exec(git push -u origin directive/foo)"]


def test_push_grant_routes_through_publish_when_canonical_is_not_origin(tmp_path, monkeypatch):
    """The Tower's shape: origin is the fork (mirror-org) and canonical
    is reachable as `upstream`. A plain `git push origin` would land on the
    mirror - the grant is the audited publish tool instead."""
    repo_root = _remote_repo(tmp_path, {
        "origin": "https://github.com/mirror-org/DemoRepo.git",
        "upstream": "git@github.com-personal:rfd62794/DemoRepo.git"})
    _publish_config(tmp_path, monkeypatch)
    allow, deny = runner._push_grant(repo_root, "DemoRepo", "directive/foo")
    assert allow == ["Exec(uv run agentflow publish branch directive/foo)"]
    assert all("git push" not in rule for rule in allow + deny)


def test_publish_route_grants_only_the_exact_command(tmp_path, monkeypatch):
    """The publish grant closes off the same way the push grant does: suffix
    variants - --dry-run, another branch, an extra token - all refuse."""
    repo_root = _remote_repo(tmp_path, {
        "origin": "https://github.com/mirror-org/DemoRepo.git",
        "upstream": "git@github.com-personal:rfd62794/DemoRepo.git"})
    _publish_config(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "DEVIN_BASE_CONFIG", tmp_path / "no-base.json")
    out = runner.write_devin_config(tmp_path / "run.devin.json", tmp_path / "wt",
                                    branch="directive/foo",
                                    repo_root=repo_root, repo="DemoRepo")
    payload = json.loads(out.read_text(encoding="utf-8"))
    verdict = lambda cmd: _verdict(payload, cmd)
    assert verdict("uv run agentflow publish branch directive/foo") == "allowed"
    for cmd in ("uv run agentflow publish branch directive/foo --dry-run",
                "uv run agentflow publish branch directive/foobar",
                "uv run agentflow publish branch directive/foo extra",
                "uv run agentflow publish branch main",
                "uv run agentflow publish main",
                "git push origin directive/foo",
                "git push -u origin directive/foo",
                "git push upstream directive/foo"):
        assert verdict(cmd) != "allowed", cmd


def test_push_grant_is_empty_when_canonical_is_unreachable(tmp_path, monkeypatch):
    """Canonical exists under another local name but [publish] names no url:
    the run gets NO push at all. A silent mirror push is worse than an honest
    stop - the prompt tells the run to say so instead."""
    repo_root = _remote_repo(tmp_path, {
        "origin": "https://github.com/mirror-org/DemoRepo.git",
        "upstream": "git@github.com-personal:rfd62794/DemoRepo.git"})
    allow, deny = runner._push_grant(repo_root, "DemoRepo", "directive/foo")
    assert allow == [] and deny == []


def test_devin_prompt_routes_through_publish_when_canonical_is_not_origin(tmp_path, monkeypatch):
    repo_root = _remote_repo(tmp_path, {
        "origin": "https://github.com/mirror-org/DemoRepo.git",
        "upstream": "git@github.com-personal:rfd62794/DemoRepo.git"})
    _publish_config(tmp_path, monkeypatch)
    prompt = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md",
                                 "directive/foo", tmp_path / "wt",
                                 agent="devin", repo_root=repo_root)
    assert "uv run agentflow publish branch directive/foo" in prompt
    assert "git push -u origin" not in prompt
    assert "mirror" in prompt


def test_devin_prompt_says_stop_when_canonical_is_unreachable(tmp_path, monkeypatch):
    """No [publish] url + a non-origin canonical: the prompt names the account,
    says publishing is not possible, and forbids the mirror fallback."""
    repo_root = _remote_repo(tmp_path, {
        "origin": "https://github.com/mirror-org/DemoRepo.git",
        "upstream": "git@github.com-personal:rfd62794/DemoRepo.git"})
    prompt = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md",
                                 "directive/foo", tmp_path / "wt",
                                 agent="devin", repo_root=repo_root)
    assert "rfd62794" in prompt
    assert "not possible from here" in prompt
    assert "do not fall back to git push origin" in prompt
    assert "git push -u origin directive" not in prompt


def test_devin_prompt_keeps_the_plain_push_line_without_canonical(tmp_path, monkeypatch):
    """No canonical remote at all -> the prompt is today's prompt, byte for byte."""
    repo_root = _remote_repo(tmp_path, {
        "origin": "https://github.com/SomeTeam/DemoRepo.git"})
    prompt = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md",
                                 "directive/foo", tmp_path / "wt",
                                 agent="devin", repo_root=repo_root)
    assert "git push -u origin directive/foo" in prompt
    assert "publish branch" not in prompt


# --- dispatcher-side provisioning (Run_Death_Classifier_Refusal (B)) ---------
#
# Setup runs as the dispatcher, never as the sandboxed run: `git worktree add`,
# `uv sync` and friends reach a confirmation prompt a headless run cannot
# answer, which is the refusal death these tests' sibling section classifies.


def _no_recipe(monkeypatch):
    """No install recipe for the fixture repo, whatever this machine's
    agentflow.toml says - the same fail-soft None recipe_for returns live."""
    from agentflow_loop import verify as loop_verify
    monkeypatch.setattr(loop_verify, "recipe_for", lambda repo_root, git=None: None)


def test_provision_plan_uses_the_recorded_recipe_setup(tmp_path, monkeypatch):
    """The repo's recorded bootstrap is [verify.recipes.<repo>].setup - the same
    steps verify's setup stage runs - and it wins over the uv.lock default."""
    from agentflow_loop import verify as loop_verify
    workdir = tmp_path / "wt"
    workdir.mkdir()
    (workdir / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    monkeypatch.setattr(loop_verify, "recipe_for", lambda repo_root, git=None:
                        loop_verify.Recipe(setup=["uv sync --frozen", "npm ci"],
                                           build=[], test=["uv run pytest -q"],
                                           timeouts={"setup 2": 900}))
    commands, timeouts = runner._provision_plan(tmp_path, workdir)
    assert commands == ["uv sync --frozen", "npm ci"]
    assert timeouts == {"setup 2": 900}


def test_provision_plan_defaults_to_uv_sync_for_a_locked_worktree(tmp_path, monkeypatch):
    """A uv project's .venv is never linked into the worktree (worktree.py), so
    the worktree builds its own from the lock + the uv cache."""
    _no_recipe(monkeypatch)
    workdir = tmp_path / "wt"
    workdir.mkdir()
    (workdir / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    commands, timeouts = runner._provision_plan(tmp_path, workdir)
    assert commands == ["uv sync --frozen"] and timeouts == {}


def test_provision_plan_is_empty_without_a_recipe_or_lockfile(tmp_path, monkeypatch):
    _no_recipe(monkeypatch)
    assert runner._provision_plan(tmp_path, tmp_path) == ([], {})


def test_provision_worktree_runs_each_command_in_the_worktree(tmp_path, monkeypatch):
    _no_recipe(monkeypatch)
    workdir = tmp_path / "wt"
    workdir.mkdir()
    (workdir / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    calls = []
    ran = runner.provision_worktree(tmp_path, workdir,
                                    run=lambda cmd, cwd, t: calls.append((cmd, cwd)) or (0, ""))
    assert calls == [("uv sync --frozen", workdir)]
    assert ran == ["uv sync --frozen"]


def test_provision_worktree_fails_closed_on_a_nonzero_step(tmp_path, monkeypatch):
    """A step that exits non-zero names the command in RunnerError - the
    dispatcher never spawns a run that would die on the same setup call."""
    _no_recipe(monkeypatch)
    workdir = tmp_path / "wt"
    workdir.mkdir()
    (workdir / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    with pytest.raises(runner.RunnerError, match="uv sync --frozen"):
        runner.provision_worktree(tmp_path, workdir,
                                  run=lambda cmd, cwd, t: (1, "network unreachable"))


def test_provision_worktree_names_a_timed_out_step(tmp_path, monkeypatch):
    _no_recipe(monkeypatch)
    workdir = tmp_path / "wt"
    workdir.mkdir()
    (workdir / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    def slow(cmd, cwd, t):
        raise subprocess.TimeoutExpired(cmd, t)
    with pytest.raises(runner.RunnerError, match="timed out"):
        runner.provision_worktree(tmp_path, workdir, run=slow)


def test_provision_worktree_needs_no_setup_runs_nothing(tmp_path, monkeypatch):
    """No recipe, no lockfile - an empty plan is a no-op, not a failure."""
    _no_recipe(monkeypatch)
    calls = []
    ran = runner.provision_worktree(tmp_path, tmp_path,
                                    run=lambda cmd, cwd, t: calls.append(cmd) or (0, ""))
    assert ran == [] and calls == []


def test_prompt_says_setup_is_already_done(tmp_path):
    """The prompt half of PREPROVISIONED_ENV: the run must be told not to repeat
    setup commands it cannot run without a confirmation prompt."""
    prompt = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md",
                                 "directive/demo-d", tmp_path / "wt")
    assert "ran the dependency install itself" in prompt


def test_record_run_stamps_free_ram_and_runs_alive(tmp_path, monkeypatch):
    """The dispatch-side evidence a post-mortem needs: free RAM at spawn and
    how many recorded runs were still live - additive keys beside the record."""
    monkeypatch.setattr(config, "DISPATCH_LOG_DIR", tmp_path)
    monkeypatch.setattr(runner, "last_runs", lambda: {
        ("a", "a.md"): {"pid": 1, "proc_started": None},
        ("b", "b.md"): {"pid": 2, "proc_started": None},
    })
    monkeypatch.setattr(runner, "record_alive", lambda r: r["pid"] == 1)
    monkeypatch.setattr(runner, "_free_ram_gb", lambda: 3.25)

    runner.record_run("DemoRepo", "d.md", "devin", 9, tmp_path / "run.log")

    record = json.loads((tmp_path / "runs.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert record["runs_alive"] == 1
    assert record["free_ram_gb"] == 3.25
    assert record["pid"] == 9                                     # the record itself, unchanged


def test_record_run_survives_an_unreadable_facts_source(tmp_path, monkeypatch):
    """An unimportable agentflow_loop or an unreadable ledger omits its key,
    never fails the record - the run must still log itself."""
    monkeypatch.setattr(config, "DISPATCH_LOG_DIR", tmp_path)
    monkeypatch.setattr(runner, "_free_ram_gb",
                        lambda: (_ for _ in ()).throw(ImportError("no loop package")))
    monkeypatch.setattr(runner, "last_runs",
                        lambda: (_ for _ in ()).throw(OSError("no ledger")))

    runner.record_run("DemoRepo", "d.md", "devin", 9, tmp_path / "run.log")

    record = json.loads((tmp_path / "runs.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert "free_ram_gb" not in record and "runs_alive" not in record
    assert record["pid"] == 9


def test_diagnose_run_prepends_the_exit_evidence(tmp_path):
    """<log>.exit.json's line leads the diagnosis: the fact everything after it
    explains."""
    from directive_queue_mcp import exitwatch

    log = tmp_path / "run.log"
    log.write_text("worked for a while\n", encoding="utf-8")
    exitwatch.write_record(log, {"pid": 1, "exit_code": 0xC0000017,
                                 "exited_at": "2026-09-29T02:55:31",
                                 "peak_working_set_mb": 6140,
                                 "free_ram_gb_at_death": 1.9})

    out = runner.diagnose_run("R", "D.md", log)
    assert out.startswith("process exited 0xC0000017 at 02:55:31")
    assert "peak 6140 MB RSS" in out and "1.9 GB RAM free" in out


def test_diagnose_run_rides_the_exit_evidence_over_a_log_diagnosis(tmp_path, monkeypatch):
    from devin_cli_mcp import registry

    log = tmp_path / "run.log"
    log.write_text("warning: rejected a tool call that requires confirmation\n",
                   encoding="utf-8")
    monkeypatch.setattr(registry, "refused_for", lambda repo, file: [])
    from directive_queue_mcp import exitwatch
    exitwatch.write_record(log, {"pid": 1, "exit_code": 1})

    out = runner.diagnose_run("R", "D.md", log)
    assert out.startswith("process exited 0x00000001; ")
    assert "permission" in out                                   # the log diagnosis still lands


def test_diagnose_run_ignores_a_malformed_exit_file(tmp_path, monkeypatch):
    """A half-written or corrupt .exit.json is absent evidence, not an error:
    the diagnosis is exactly what the log itself says."""
    from devin_cli_mcp import registry
    from directive_queue_mcp import exitwatch

    log = tmp_path / "run.log"
    log.write_text("worked for a while\n", encoding="utf-8")
    monkeypatch.setattr(registry, "refused_for", lambda repo, file: [])
    exitwatch.exit_path(log).write_text("not json{", encoding="utf-8")

    assert runner.diagnose_run("R", "D.md", log) is None


def test_diagnose_run_without_an_exit_file_is_unchanged(tmp_path, monkeypatch):
    from devin_cli_mcp import registry

    log = tmp_path / "run.log"
    log.write_text("worked for a while\n", encoding="utf-8")
    monkeypatch.setattr(registry, "refused_for", lambda repo, file: ["exec a: Rejected"])

    assert runner.diagnose_run("R", "D.md", log) == "refused: exec a: Rejected"


# --- setup env + classified retry (Dispatch_Setup_Uv_Link_Mode_Directive) ---
#
# `uv sync` in a dispatch worktree hard-links the shared cache into the new
# .venv; enough worktrees push a cached file past NTFS's per-file link cap
# (error 1142). Setup steps therefore run with UV_LINK_MODE=copy, and the two
# transient deaths (hardlink cap, connection reset) get exactly one retry.


def _locked_worktree(tmp_path):
    """The tmp_path/wt + uv.lock fixture shape: with no recipe the provision
    plan is the single `uv sync --frozen` default."""
    workdir = tmp_path / "wt"
    workdir.mkdir()
    (workdir / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    return workdir


def test_setup_env_forces_uv_link_mode_copy_and_keeps_the_rest(tmp_path, monkeypatch):
    """UV_LINK_MODE=copy is forced into the provisioning env even when the
    controller's own env says otherwise; every other variable rides through,
    and clean_env() (the spawned run's env) stays free of the override."""
    monkeypatch.setenv("UV_LINK_MODE", "hardlink")
    monkeypatch.setenv("SOME_PROXY", "x")
    seen = {}

    def fake_run(*args, **kwargs):
        seen["env"] = kwargs.get("env")
        return subprocess.CompletedProcess(args[0] if args else "", 0, "", "")

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    code, _ = runner._run_setup("uv sync --frozen", tmp_path, 5)
    assert code == 0
    env = seen["env"]
    assert env["UV_LINK_MODE"] == "copy"
    assert env["SOME_PROXY"] == "x"
    assert env["AGENTFLOW_DISPATCHED"] == "1"
    monkeypatch.delenv("UV_LINK_MODE")
    assert "UV_LINK_MODE" not in runner.clean_env()


def test_hardlink_failure_is_retried_once_then_succeeds(tmp_path, monkeypatch):
    _no_recipe(monkeypatch)
    monkeypatch.setattr(runner, "SETUP_RETRY_PAUSE", 0)
    workdir = _locked_worktree(tmp_path)
    outs = iter([(2, "Downloading\nfailed to hardlink file from A to B"), (0, "")])
    calls = []
    ran = runner.provision_worktree(
        tmp_path, workdir, run=lambda cmd, cwd, t: calls.append(cmd) or next(outs))
    # the hardlink retry names copy mode on the uv sync command itself, on
    # top of the UV_LINK_MODE env override
    assert calls == ["uv sync --frozen", "uv sync --frozen --link-mode copy"]
    assert ran == ["uv sync --frozen"]


def test_connection_reset_is_retried_once_then_succeeds(tmp_path, monkeypatch):
    _no_recipe(monkeypatch)
    monkeypatch.setattr(runner, "SETUP_RETRY_PAUSE", 0)
    workdir = _locked_worktree(tmp_path)
    outs = iter([(1, "error: 10054"), (0, "")])
    calls = []
    ran = runner.provision_worktree(
        tmp_path, workdir, run=lambda cmd, cwd, t: calls.append(cmd) or next(outs))
    assert calls == ["uv sync --frozen"] * 2
    assert ran == ["uv sync --frozen"]


def test_hardlink_failure_twice_blocks_with_the_cause_class(tmp_path, monkeypatch):
    _no_recipe(monkeypatch)
    monkeypatch.setattr(runner, "SETUP_RETRY_PAUSE", 0)
    workdir = _locked_worktree(tmp_path)
    calls = []
    with pytest.raises(runner.RunnerError) as excinfo:
        runner.provision_worktree(
            tmp_path, workdir,
            run=lambda cmd, cwd, t: calls.append(cmd)
            or (2, "failed to hardlink file from A to B"))
    assert calls == ["uv sync --frozen", "uv sync --frozen --link-mode copy"]
    msg = str(excinfo.value)
    assert msg.startswith("[setup-hardlink] ")
    assert "uv sync --frozen" in msg


def test_network_failure_twice_blocks_with_the_cause_class(tmp_path, monkeypatch):
    _no_recipe(monkeypatch)
    monkeypatch.setattr(runner, "SETUP_RETRY_PAUSE", 0)
    workdir = _locked_worktree(tmp_path)
    calls = []
    with pytest.raises(runner.RunnerError) as excinfo:
        runner.provision_worktree(
            tmp_path, workdir,
            run=lambda cmd, cwd, t: calls.append(cmd)
            or (1, "error: connection reset by peer"))
    assert calls == ["uv sync --frozen"] * 2
    msg = str(excinfo.value)
    assert msg.startswith("[setup-network] ")
    assert "uv sync --frozen" in msg


def test_unrecognised_failure_is_not_retried(tmp_path, monkeypatch):
    """A non-zero exit with no recognised cause keeps today's behaviour: no
    retry, no class prefix, just the command and its last output line."""
    _no_recipe(monkeypatch)
    workdir = _locked_worktree(tmp_path)
    calls = []
    with pytest.raises(runner.RunnerError) as excinfo:
        runner.provision_worktree(
            tmp_path, workdir,
            run=lambda cmd, cwd, t: calls.append(cmd) or (1, "network unreachable"))
    assert calls == ["uv sync --frozen"]
    assert not str(excinfo.value).startswith("[")


def test_cause_class_survives_the_blocked_note_cut(tmp_path, monkeypatch):
    """service.py writes `setup failed before spawn: {exc}` cut at 300 chars;
    a 300+-char command would push a trailing cause off the note, so the class
    must lead the RunnerError message."""
    monkeypatch.setattr(runner, "SETUP_RETRY_PAUSE", 0)
    from agentflow_loop import verify as loop_verify
    command = "setup-" + "x" * 400
    monkeypatch.setattr(loop_verify, "recipe_for", lambda repo_root, git=None:
                        loop_verify.Recipe(setup=[command], build=[], test=["t"]))
    with pytest.raises(runner.RunnerError) as excinfo:
        runner.provision_worktree(
            tmp_path, tmp_path,
            run=lambda cmd, cwd, t: (2, "failed to hardlink file from A to B"))
    note = f"setup failed before spawn: {excinfo.value}"[:300]
    assert "[setup-hardlink]" in note


def test_error_tail_surfaces_real_error_when_hint_is_last(tmp_path, monkeypatch):
    """uv's output ends with a `help:` line; the real error sits above it. The
    classified tail joins the last six non-empty lines so the Blocked note
    carries the real error, not just the hint."""
    _no_recipe(monkeypatch)
    monkeypatch.setattr(runner, "SETUP_RETRY_PAUSE", 0)
    workdir = _locked_worktree(tmp_path)
    out = ("Downloading cpython-3.12\n"
           "error: connection reset by peer (os error 10054)\n"
           "help: `pluggy` was included because `agentflow` depends on `pluggy`")
    with pytest.raises(runner.RunnerError) as excinfo:
        runner.provision_worktree(tmp_path, workdir,
                                  run=lambda cmd, cwd, t: (1, out))
    msg = str(excinfo.value)
    assert msg.startswith("[setup-network] ")
    assert "connection reset" in msg
    assert "help:" in msg


# --- os error 1142 recognition + copy-mode retry flag -----------------------
#
# Dispatch_Setup_Hardening_Directive: the NTFS link cap also surfaces as
# `supports. (os error 1142)` - no `failed to hardlink` text - which the old
# classifier never matched. The hardlink retry now also names copy mode on
# the uv sync command itself, belt and braces for an env var that cannot
# reach uv (a recipe shell, a uv process older than the variable).


def test_os_error_1142_is_retried_once_with_link_mode_copy(tmp_path, monkeypatch):
    """The 1142 line is a setup-hardlink cause: one retry, and the retried
    `uv sync` command carries --link-mode copy on top of the env override."""
    _no_recipe(monkeypatch)
    monkeypatch.setattr(runner, "SETUP_RETRY_PAUSE", 0)
    workdir = _locked_worktree(tmp_path)
    outs = iter([(1, "Downloading cpython-3.12\nerror: supports. (os error 1142)"), (0, "")])
    calls = []
    ran = runner.provision_worktree(
        tmp_path, workdir, run=lambda cmd, cwd, t: calls.append(cmd) or next(outs))
    assert calls == ["uv sync --frozen", "uv sync --frozen --link-mode copy"]
    assert ran == ["uv sync --frozen"]          # the plan's commands list is unchanged


def test_os_error_1142_twice_blocks_with_the_cause_class(tmp_path, monkeypatch):
    _no_recipe(monkeypatch)
    monkeypatch.setattr(runner, "SETUP_RETRY_PAUSE", 0)
    workdir = _locked_worktree(tmp_path)
    calls = []
    with pytest.raises(runner.RunnerError) as excinfo:
        runner.provision_worktree(
            tmp_path, workdir,
            run=lambda cmd, cwd, t: calls.append(cmd)
            or (1, "error: supports. (os error 1142)"))
    assert calls == ["uv sync --frozen", "uv sync --frozen --link-mode copy"]
    assert str(excinfo.value).startswith("[setup-hardlink] ")


def test_uv_sync_with_a_link_mode_flag_is_retried_unchanged(tmp_path, monkeypatch):
    """A command that already names --link-mode is not given a second one."""
    monkeypatch.setattr(runner, "SETUP_RETRY_PAUSE", 0)
    from agentflow_loop import verify as loop_verify
    command = "uv sync --frozen --link-mode hardlink"
    monkeypatch.setattr(loop_verify, "recipe_for", lambda repo_root, git=None:
                        loop_verify.Recipe(setup=[command], build=[], test=["t"]))
    outs = iter([(1, "os error 1142"), (0, "")])
    calls = []
    runner.provision_worktree(tmp_path, tmp_path,
                              run=lambda cmd, cwd, t: calls.append(cmd) or next(outs))
    assert calls == [command, command]


def test_non_uv_sync_command_is_retried_unchanged(tmp_path, monkeypatch):
    """A recognised cause on a step that is not `uv sync` retries the same
    command - the copy-mode flag is a uv sync flag, not a generic one."""
    monkeypatch.setattr(runner, "SETUP_RETRY_PAUSE", 0)
    from agentflow_loop import verify as loop_verify
    monkeypatch.setattr(loop_verify, "recipe_for", lambda repo_root, git=None:
                        loop_verify.Recipe(setup=["npm ci"], build=[], test=["t"]))
    outs = iter([(1, "os error 1142"), (0, "")])
    calls = []
    runner.provision_worktree(tmp_path, tmp_path,
                              run=lambda cmd, cwd, t: calls.append(cmd) or next(outs))
    assert calls == ["npm ci", "npm ci"]


# --- worktree venv python.exe must stay a console python ---------------------
#
# PR #661 swapped a worktree venv's python.exe for pythonw.exe; pythonw has no
# std handles so subprocess tests died with WinError 6 (reverted 2026-10-10).


def _fake_venv_scripts(workdir):
    scripts = workdir / ".venv" / "Scripts"
    scripts.mkdir(parents=True)
    (scripts / "python.exe").write_bytes(b"console-python")
    (scripts / "pythonw.exe").write_bytes(b"windowless-python")
    return scripts


def test_provision_leaves_the_venv_python_untouched(tmp_path, monkeypatch):
    _no_recipe(monkeypatch)
    _as_windows(monkeypatch)
    workdir = _locked_worktree(tmp_path)
    scripts = _fake_venv_scripts(workdir)
    ran = runner.provision_worktree(tmp_path, workdir,
                                    run=lambda cmd, cwd, t: (0, ""))
    assert ran == ["uv sync --frozen"]
    assert (scripts / "python.exe").read_bytes() == b"console-python"
    assert (scripts / "python.exe").read_bytes() != (scripts / "pythonw.exe").read_bytes()
    assert not (scripts / "python-console.exe").exists()


def test_provision_heals_an_already_swapped_venv(tmp_path, monkeypatch):
    _no_recipe(monkeypatch)
    _as_windows(monkeypatch)
    workdir = _locked_worktree(tmp_path)
    scripts = _fake_venv_scripts(workdir)
    (scripts / "python-console.exe").write_bytes(b"console-python")
    (scripts / "python.exe").write_bytes(b"windowless-python")
    ran = runner.provision_worktree(tmp_path, workdir,
                                    run=lambda cmd, cwd, t: (0, ""))
    assert ran == ["uv sync --frozen", "venv console restored"]
    assert (scripts / "python.exe").read_bytes() == b"console-python"


def test_restore_venv_console_is_idempotent(tmp_path):
    scripts = tmp_path / ".venv" / "Scripts"
    scripts.mkdir(parents=True)
    (scripts / "pythonw.exe").write_bytes(b"w")
    (scripts / "python-console.exe").write_bytes(b"c")
    (scripts / "python.exe").write_bytes(b"w")
    assert restore_venv_console(tmp_path / ".venv") is True
    assert (scripts / "python.exe").read_bytes() == b"c"
    assert restore_venv_console(tmp_path / ".venv") is False


def test_restore_venv_console_ignores_unswapped_and_missing(tmp_path):
    assert restore_venv_console(tmp_path / "nope") is False
    scripts = tmp_path / ".venv" / "Scripts"
    scripts.mkdir(parents=True)
    (scripts / "pythonw.exe").write_bytes(b"w")
    (scripts / "python.exe").write_bytes(b"c")
    assert restore_venv_console(tmp_path / ".venv") is False
    (scripts / "python-console.exe").write_bytes(b"other")
    assert restore_venv_console(tmp_path / ".venv") is False   # python.exe is not pythonw
    assert (scripts / "python.exe").read_bytes() == b"c"


def test_postmortem_line_names_the_first_call_and_counts_the_rest():
    line = runner.postmortem_line(["exec uv pip install x", "write a.md", "exec b"])
    assert line == ("postmortem: rejected a tool call was: "
                    "exec uv pip install x (+2 more)")


def test_postmortem_line_falls_back_when_nothing_is_described():
    assert runner.postmortem_line([]) == (
        "postmortem: rejected a tool call was: a tool call (arguments not captured)")


def test_refusal_terminal_gates_on_the_diagnosis(tmp_path):
    refusal = tmp_path / "dead.log"
    refusal.write_text("warning: rejected a tool call that requires confirmation\n",
                       encoding="utf-8")
    fine = tmp_path / "fine.log"
    fine.write_text("worked for a while\n", encoding="utf-8")
    assert runner.refusal_terminal(refusal) is True
    assert runner.refusal_terminal(fine) is False
    assert runner.refusal_terminal(None) is False


def test_append_postmortem_writes_once_and_keeps_the_death_class(tmp_path):
    log = tmp_path / "dead.log"
    log.write_text("warning: rejected a tool call that requires confirmation\n",
                   encoding="utf-8")
    runner.append_postmortem(log, ["exec uv pip install x"])
    text = log.read_text(encoding="utf-8")
    assert text.count("postmortem:") == 1 and "uv pip install x" in text
    assert runner.diagnose_log(log) == runner._REFUSAL_DIAGNOSIS
    runner.append_postmortem(log, ["exec uv pip install x"])
    assert log.read_text(encoding="utf-8").count("postmortem:") == 1


def test_append_postmortem_never_touches_a_non_refusal_log(tmp_path):
    log = tmp_path / "fine.log"
    log.write_text("worked for a while\n", encoding="utf-8")
    runner.append_postmortem(log, ["exec a"])
    assert "postmortem" not in log.read_text(encoding="utf-8")


def test_the_postmortem_line_cannot_move_the_terminal_anchor(tmp_path):
    # An sse line between the real rejection and the post-mortem must not read
    # as a transport drop: _without_postmortem strips the appended line first.
    log = tmp_path / "dead.log"
    log.write_text("warning: rejected a tool call that requires confirmation\n"
                   "sse stream error\n", encoding="utf-8")
    # the sse line sits AFTER the terminal rejection: tolerated noise, not a drop
    assert runner.diagnose_log(log) == runner._REFUSAL_DIAGNOSIS
    runner.append_postmortem(log, ["exec a"])
    assert runner.diagnose_log(log) == runner._REFUSAL_DIAGNOSIS
