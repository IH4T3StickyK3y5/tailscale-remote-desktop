@echo off
setlocal
rem Runs the combined app from source (same as RemoteDesktop.exe). Extra args pass through:
rem   RemoteDesktop.bat            host and/or client, per your choice on first run
rem   RemoteDesktop.bat --host     tray host        RemoteDesktop.bat --client   the window
cd /d "%~dp0"

set "PY=" & set "PYW="
where py >nul 2>nul && ( set "PY=py -3" & set "PYW=pyw -3" )
if not defined PY ( where python >nul 2>nul && ( set "PY=python" & set "PYW=pythonw" ) )
if not defined PY (
  echo [!] Python 3 not found. Install from https://www.python.org/downloads/ ^(tick "Add to PATH"^).
  pause & exit /b 1
)

%PY% -m pip --version >nul 2>nul || %PY% -m ensurepip --upgrade >nul 2>nul
%PY% -c "import fastapi, uvicorn, websockets, mss, PIL, pyperclip, pystray, webview" >nul 2>nul
if errorlevel 1 (
  echo Installing dependencies...
  %PY% -m pip install --upgrade fastapi uvicorn websockets mss pillow pyperclip pystray pywebview
  if errorlevel 1 ( echo [!] pip install failed. & pause & exit /b 1 )
)

start "" %PYW% remote_desktop.py %*
