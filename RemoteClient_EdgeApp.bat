@echo off
setlocal
rem Zero-install client: Edge in app mode (own window, no tabs or address bar).
rem First run asks for the host (Tailscale device name or IP) and remembers it in RemoteClient_EdgeApp.host
rem next to this file (git-ignored). Delete that file to change host.
cd /d "%~dp0"
set "HOSTFILE=%~dp0RemoteClient_EdgeApp.host"
set "RHOST="
if exist "%HOSTFILE%" set /p RHOST=<"%HOSTFILE%"
if not defined RHOST (
  echo Enter the host PC's Tailscale device name ^(e.g. my-gaming-pc^) or IP.
  echo Tip: run "tailscale status" to list your devices.
  set /p RHOST=Host: 
)
if not defined RHOST exit /b 1
>"%HOSTFILE%" echo %RHOST%
set "URL=http://%RHOST%:8080"
rem The insecure-origin flag lets the clipboard API (Auto clip) work over plain http on your tailnet.
start "" msedge --app=%URL% --user-data-dir="%LOCALAPPDATA%\RemoteDesktopEdge" --unsafely-treat-insecure-origin-as-secure=%URL% --no-first-run --start-maximized
