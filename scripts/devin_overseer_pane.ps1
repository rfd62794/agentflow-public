param(
    [string]$RepoDir = (Split-Path -Parent $PSScriptRoot),
    [int]$MaxRestartsPerHour = 6
)

# The `AgentFlow Devin Overseer` pane wrapper: keeps an interactive
# `devin --permission-mode smart -c` session alive from the AgentFlow checkout
# (project skills + MCP config load), falling back to a fresh smart session
# when -c has nothing to resume. A mid-day `devin` exit (crash, CLI update,
# closed session) used to leave the task's `cmd /k` at a dead prompt until the
# next logon; this wrapper relaunches devin instead - the Devin-side twin of
# the claude overseer_terminal.ps1 restart loop (Overseer_Survives_Session_Death
# WP2). Robert's interactive use is unaffected: the loop only acts when the
# devin process exits, and Ctrl+C or closing the window ends it.
#
# Restart cap: at most $MaxRestartsPerHour launches per rolling hour, jittered,
# so a crash-looping CLI cannot respin forever - when the cap is reached the
# wrapper waits out the window rather than giving up, keeping the pane a
# durable service.

try { $host.ui.rawui.WindowTitle = "AgentFlow Devin Overseer" } catch {}
Set-Location $RepoDir
$env:PYTHONIOENCODING = 'utf-8'

$launches = New-Object 'System.Collections.Generic.List[datetime]'

while ($true) {
    # Drop launches older than the rolling hour; a cap reached means waiting
    # out the window (plus jitter), never a hard give-up.
    $cutoff = (Get-Date).AddHours(-1)
    [void]$launches.RemoveAll({ param($t) $t -lt $cutoff })
    if ($launches.Count -ge $MaxRestartsPerHour) {
        $wait = [int]($launches[0].AddHours(1) - (Get-Date)).TotalSeconds
        if ($wait -gt 0) {
            Write-Host ("Devin pane restart cap reached ({0}/hour); next launch in ~{1}s" -f $MaxRestartsPerHour, $wait)
            Start-Sleep -Seconds ($wait + (Get-Random -Minimum 5 -Maximum 30))
        }
        continue
    }
    $launches.Add((Get-Date))

    & devin --permission-mode smart -c
    $exitCode = $LASTEXITCODE
    if ($exitCode -ne 0) {
        # -c found nothing to resume (or resume failed): a fresh smart session.
        & devin --permission-mode smart
        $exitCode = $LASTEXITCODE
    }

    $delay = 5 + (Get-Random -Minimum 0 -Maximum 25)
    Write-Host "devin exited (code $exitCode); relaunching in ${delay}s - Ctrl+C closes this pane"
    Start-Sleep -Seconds $delay
}
