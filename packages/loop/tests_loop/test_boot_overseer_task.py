"""boot_overseer_task: the registration command's shape, the elevation gate,
--logon-fallback, --uninstall and the doctor rows. Fakes only - no real
PowerShell or schtasks anywhere here."""

from types import SimpleNamespace

from agentflow_loop import boot_overseer_task as bot
from agentflow_loop import doctor

ST = SimpleNamespace(name="test-install")


def _recorder(rc=0, out="", err=""):
    """A subprocess seam that records its command and returns a canned result."""
    calls = []

    def run(cmd):
        calls.append(cmd)
        return SimpleNamespace(returncode=rc, stdout=out, stderr=err)

    return calls, run


def _seams(elevated=True, run=None):
    return SimpleNamespace(elevated=lambda: elevated,
                           run=run or _recorder()[1])


def _assert_logontype_only_on_principal(cmd: str) -> None:
    """Register-ScheduledTask has no -LogonType/-RunLevel/-User: they may
    appear only on the New-ScheduledTaskPrincipal segment, and Register gets
    -Principal instead."""
    segments = [seg.strip() for seg in cmd.split(";")]
    for seg in segments:
        if seg.startswith("Register-ScheduledTask"):
            assert "-Principal $p" in seg
            for bad in ("-LogonType", "-RunLevel", "-User "):
                assert bad not in seg, (bad, seg)
        elif "-LogonType" in seg:
            assert seg.startswith("$p = New-ScheduledTaskPrincipal"), seg
    assert any(seg.startswith("Register-ScheduledTask") for seg in segments)
    assert cmd.count("-LogonType") == 1


def test_register_command_shape():
    cmd = bot.register_command(ST)
    assert "New-ScheduledTaskTrigger -AtStartup" in cmd
    assert "$t.Delay = 'PT2M'" in cmd                          # 2-minute delay
    assert "-RestartCount 3" in cmd
    assert "-RestartInterval (New-TimeSpan -Minutes 1)" in cmd
    assert "-MultipleInstances IgnoreNew" in cmd
    assert "-ExecutionTimeLimit (New-TimeSpan -Minutes 30)" in cmd
    assert "-StartWhenAvailable" in cmd
    assert "-AllowStartIfOnBatteries" in cmd
    assert "-DontStopIfGoingOnBatteries" in cmd
    assert ("$p = New-ScheduledTaskPrincipal -UserId $env:USERNAME "
            "-LogonType S4U -RunLevel Limited") in cmd
    _assert_logontype_only_on_principal(cmd)
    assert "pythonw.exe" in cmd
    assert "-m agentflow_loop.cli boot-overseer" in cmd
    assert f"-TaskName '{bot.TASK}'" in cmd


def test_logon_fallback_command_keeps_logontype_off_register():
    cmd = bot.register_command(ST, trigger=bot.LOGON)
    assert "-AtLogOn -User $env:USERNAME" in cmd
    assert "-AllowStartIfOnBatteries" in cmd
    _assert_logontype_only_on_principal(cmd)


def test_apostrophe_in_repo_root_is_escaped(monkeypatch):
    from pathlib import Path
    monkeypatch.setattr(bot, "REPO_ROOT", Path("C:/O'Brien/AgentFlow"))
    cmd = bot.register_command(ST)
    assert "-WorkingDirectory 'C:/O''Brien/AgentFlow'" in cmd.replace("\\", "/")
    assert "O'Brien" not in cmd


def test_dry_run_prints_and_touches_nothing(capsys):
    calls, run = _recorder()
    assert bot.install(ST, dry_run=True, seams=_seams(elevated=False, run=run)) == 0
    assert calls == []                                         # no PowerShell, no schtasks
    out = capsys.readouterr().out
    assert bot.TASK in out and "AtStartup" in out


def test_uninstall_command(capsys):
    calls, run = _recorder()
    assert bot.install(ST, uninstall=True, seams=_seams(run=run)) == 0
    assert calls == ["Unregister-ScheduledTask -TaskName 'AgentFlow Boot Overseer' "
                     "-Confirm:$false"]
    assert "unregistered" in capsys.readouterr().out


def test_uninstall_of_a_missing_task_is_a_success(capsys):
    _calls, run = _recorder(rc=1, err="Unregister-ScheduledTask : No "
                            "MSFT_ScheduledTask objects found with property "
                            "'TaskName' equal to 'AgentFlow Boot Overseer'")
    assert bot.install(ST, uninstall=True, seams=_seams(run=run)) == 0
    assert "not registered" in capsys.readouterr().out


def test_non_elevated_install_refuses_before_any_subprocess(capsys):
    calls, run = _recorder()
    rc = bot.install(ST, seams=_seams(elevated=False, run=run))
    assert rc == 1 and calls == []
    out = capsys.readouterr().out
    assert ("needs an elevated PowerShell" in out
            and "as Administrator" in out and "--logon-fallback" in out)


def test_elevated_registers(capsys):
    calls, run = _recorder()
    assert bot.install(ST, seams=_seams(elevated=True, run=run)) == 0
    assert calls and "-AtStartup" in calls[0]


def test_elevated_access_error_is_printed_raw_and_fails(capsys):
    _calls, run = _recorder(rc=1, err="Register-ScheduledTask : Access is denied")
    rc = bot.install(ST, seams=_seams(elevated=True, run=run))
    assert rc == 1 and "Access is denied" in capsys.readouterr().out


def test_logon_fallback_needs_no_elevation(capsys):
    calls, run = _recorder()
    rc = bot.install(ST, logon_fallback=True, seams=_seams(elevated=False, run=run))
    assert rc == 0 and len(calls) == 1
    assert "-AtLogOn -User $env:USERNAME" in calls[0]
    _assert_logontype_only_on_principal(calls[0])
    assert "$t.Delay = 'PT2M'" in calls[0]                     # same 2-minute delay
    assert "logs on" in capsys.readouterr().out


def test_doctor_missing_task_is_informational_and_warns():
    rows = bot.doctor_checks(
        ST, task_lister=lambda: "TaskName,Status\n\\AgentFlow Pulse,Ready")
    assert rows == [(True, 'scheduled task "AgentFlow Boot Overseer": not '
                           'registered - run "agentflow install-task '
                           'boot-overseer" (needs an elevated shell, or add '
                           '--logon-fallback)')]
    assert doctor.severity(False, rows[0][1]) == "warn"


def test_doctor_present_and_ready_is_ok():
    rows = bot.doctor_checks(
        ST, task_lister=lambda: "TaskName,Status\n\\AgentFlow Boot Overseer,Ready")
    assert rows == [(True, 'scheduled task "AgentFlow Boot Overseer": ready')]


def test_doctor_disabled_task_fails():
    rows = bot.doctor_checks(
        ST, task_lister=lambda: "TaskName,Status\n\\AgentFlow Boot Overseer,Disabled")
    assert rows == [(False, 'scheduled task "AgentFlow Boot Overseer": disabled')]


def test_doctor_unreadable_schtasks_skips_and_has_a_rule():
    assert bot.doctor_checks(ST, task_lister=lambda: "") == \
        [(True, "boot overseer task: schtasks unreadable - skipped")]
    cid, sev, _hint = doctor._classify("boot overseer task: schtasks unreadable - skipped", 1)
    assert (cid, sev) == ("task.boot_overseer.readable", "warn")
