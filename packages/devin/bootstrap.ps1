# Install the harness editable into system Python (for Portfolio/trinity) and into
# DirectiveQueueMCP's uv environment. Run once after cloning.
$ErrorActionPreference = "Stop"
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path

Write-Output "installing devin-cli-mcp editable into system Python"
python -m pip install -e $Here

$Queue = "C:\GitHub\DirectiveQueueMCP"
if (Test-Path $Queue) {
    Write-Output "adding the path dependency to DirectiveQueueMCP"
    Push-Location $Queue
    uv add --editable $Here
    Pop-Location
} else {
    Write-Output "DirectiveQueueMCP not found at $Queue; skipping"
}

Write-Output "done. Verify with: python -c 'import devin_cli_mcp; print(devin_cli_mcp.__file__)'"
