@echo off
setlocal
title Remote Host - gaming-pc
cd /d "%~dp0"

rem Prefer the py launcher (avoids the Microsoft Store "python" alias stub)
set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY (where python >nul 2>nul && set "PY=python")
if not defined PY (
  echo [!] Python 3 not found. Install from https://www.python.org/downloads/ ^(tick "Add to PATH"^).
  pause & exit /b 1
)

%PY% -c "import fastapi, uvicorn, websockets, mss, PIL, pyperclip" >nul 2>nul
if errorlevel 1 (
  echo Installing dependencies...
  %PY% -m pip install --upgrade fastapi uvicorn websockets mss pillow pyperclip
  if errorlevel 1 ( echo [!] pip install failed. & pause & exit /b 1 )
)

%PY% remote_host.py %*
if errorlevel 1 pause
