@echo off
rem news-hook: the UserPromptSubmit hook's resilient entry point. Register this
rem instead of the raw `python.exe -m agentflow_loop.cli news --hook`.
rem --no-fetch keeps the hook off git (the ambient pulse fetches keep origin/main
rem fresh; a fetch inside the hook's time budget is a silent 127). A nonzero exit
rem - e.g. a `uv sync` relinking .venv mid-run - gets one retry after ~2s (ping,
rem not timeout: timeout refuses piped stdin, which a prompt hook always has).
rem Whatever happens this exits 0: a prompt hook must never surface a failure.
"%~dp0..\.venv\Scripts\python.exe" -m agentflow_loop.cli news --hook --no-fetch
if %errorlevel% neq 0 (
    ping -n 3 127.0.0.1 >nul
    "%~dp0..\.venv\Scripts\python.exe" -m agentflow_loop.cli news --hook --no-fetch
)
exit /b 0
