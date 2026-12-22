# bootstrap.ps1 - the one file a fresh machine runs to install AgentFlow.
#
# Installs uv and git via winget when absent, clones the repo, runs `uv sync`,
# then hands off to the wizard (`uv run agentflow setup`). No prompts beyond the
# wizard's own. On any failure it stops and prints the one thing to fix.
#
# Usage (PowerShell):
#   irm https://raw.githubusercontent.com/rfd62794/AgentFlow/main/install/bootstrap.ps1 | iex
# or from a clone:
#   .\install\bootstrap.ps1 [-Dest C:\Github\AgentFlow] [-Repo owner/repo]

[CmdletBinding()]
param(
    [string]$Repo = "rfd62794/AgentFlow",
    [string]$Dest = (Join-Path $HOME "Github\AgentFlow")
)

$ErrorActionPreference = "Stop"

function Stop-With([string]$fix) {
    # throw, not exit: piped through `irm | iex` an exit would close Newcomer's
    # terminal; a throw stops the script and leaves the shell open.
    Write-Host ""
    Write-Host "SETUP STOPPED - fix this one thing, then re-run the script:"
    Write-Host "  $fix"
    throw "setup stopped"
}

function Refresh-Path {
    # winget installs do not reach this session's PATH; reload it from the registry.
    $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" +
                [Environment]::GetEnvironmentVariable("Path", "User")
}

Write-Host "==> AgentFlow bootstrap"
Write-Host "    repo: $Repo"
Write-Host "    dest: $Dest"
Write-Host ""

if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
    Stop-With "winget is missing. Install 'App Installer' from the Microsoft Store, then re-run."
}

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "==> Installing uv (winget install astral-sh.uv)"
    winget install --id astral-sh.uv -e --accept-source-agreements --accept-package-agreements
    if ($LASTEXITCODE -ne 0) { Stop-With "winget could not install uv. Install it from https://docs.astral.sh/uv/ then re-run." }
    Refresh-Path
    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        Stop-With "uv installed but is not on PATH yet. Open a new terminal and re-run this script."
    }
} else {
    Write-Host "==> uv found: $(uv --version)"
}

if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    Write-Host "==> Installing git (winget install Git.Git)"
    winget install --id Git.Git -e --accept-source-agreements --accept-package-agreements
    if ($LASTEXITCODE -ne 0) { Stop-With "winget could not install git. Install it from https://git-scm.com/ then re-run." }
    Refresh-Path
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
        Stop-With "git installed but is not on PATH yet. Open a new terminal and re-run this script."
    }
} else {
    Write-Host "==> git found: $(git --version)"
}

if (Test-Path (Join-Path $Dest ".git")) {
    Write-Host "==> $Dest already cloned - updating"
    git -C $Dest pull --ff-only
    if ($LASTEXITCODE -ne 0) { Stop-With "git pull in $Dest failed. Check the checkout is clean, then re-run." }
} else {
    Write-Host "==> Cloning $Repo to $Dest"
    $parent = Split-Path $Dest -Parent
    if (-not (Test-Path $parent)) { New-Item -ItemType Directory -Path $parent -Force | Out-Null }
    git clone "https://github.com/$Repo.git" $Dest
    if ($LASTEXITCODE -ne 0) {
        Stop-With "git clone failed. Check you can reach https://github.com/$Repo and that your account has access."
    }
}

Write-Host "==> uv sync"
Push-Location $Dest
try {
    uv sync
    if ($LASTEXITCODE -ne 0) { Stop-With "'uv sync' failed in $Dest. Read the error above, fix it, re-run." }

    Write-Host ""
    Write-Host "==> Handing off to the setup wizard (uv run agentflow setup)"
    uv run agentflow setup
    if ($LASTEXITCODE -ne 0) { Stop-With "the setup wizard reported a problem. Read its output above; re-running is safe." }
} finally {
    Pop-Location
}

Write-Host ""
Write-Host "Done. The wizard printed a doctor verdict above - 'functional' or 'ready'"
Write-Host "means the install works. Missing pieces are listed as 'not yet' and bolt on"
Write-Host "later: re-run 'uv run agentflow setup' from $Dest after adding them."
