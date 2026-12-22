@echo off
rem DEPRECATED (Headless_Overseers_Directive): the pulse's `overseer` level keeps a hidden
rem resident Devin ACP session and the `controller` level a hidden `claude -p` beat - watch
rem them in `agentflow watch`. This deck stays for interactive use: open it when you want a
rem live overseer window (it claims the controller lease, so the hidden beat yields to it).
rem
rem overseer_deck: this install's Claude (overseer, /loop) + Devin in Windows Terminal, laid
rem out by scripts\overseer_layout.ps1 (side-by-side, right-stack, left-stack, panes, tabs;
rem remembered per workstation). Set OVERSEER_LAYOUT to pick one (saved like -Layout); change the
rem saved one with: scripts\overseer_layout.ps1 -Layout right-stack
rem Close any other Claude overseer session first, or two overseers will beat at once.
setlocal
if not "%OVERSEER_PROJECT_DIR%"=="" (set "PROJECT_DIR=%OVERSEER_PROJECT_DIR%") else (set "PROJECT_DIR=%CD%")
if not "%OVERSEER_INSTALL_NAME%"=="" (set "INSTALL_NAME=%OVERSEER_INSTALL_NAME%") else (set "INSTALL_NAME=%COMPUTERNAME%")
if "%PROJECT_DIR:~-1%"=="\" if not "%PROJECT_DIR:~-2%"==":\" set "PROJECT_DIR=%PROJECT_DIR:~0,-1%"
set "LAYOUT_ARGS="
if not "%OVERSEER_LAYOUT%"=="" set "LAYOUT_ARGS=-Layout %OVERSEER_LAYOUT%"
if "%~1"=="/dry" set "LAYOUT_ARGS=%LAYOUT_ARGS% -DryRun"

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0overseer_layout.ps1" -ProjectDir "%PROJECT_DIR%" -InstallName "%INSTALL_NAME%" %LAYOUT_ARGS%
exit /b %ERRORLEVEL%
