@echo off
setlocal
rem Laptop side: native window client (Edge WebView2). Put this folder anywhere on the client PC.
cd /d "%~dp0"

set "PY=" & set "PYW="
where py >nul 2>nul && ( set "PY=py -3" & set "PYW=pyw -3" )
if not defined PY ( where python >nul 2>nul && ( set "PY=python" & set "PYW=pythonw" ) )
if not defined PY (
  echo [!] Python 3 not found. Use RemoteClient_EdgeApp.bat instead ^(no install needed^).
  pause & exit /b 1
)

%PY% -m pip --version >nul 2>nul || %PY% -m ensurepip --upgrade >nul 2>nul
%PY% -c "import webview, pyperclip" >nul 2>nul
if errorlevel 1 (
  echo Installing pywebview + pyperclip...
  %PY% -m pip install --upgrade pywebview pyperclip
  if errorlevel 1 ( echo [!] pip install failed. & pause & exit /b 1 )
)

start "" %PYW% remote_client.py %*
