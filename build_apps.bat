@echo off
setlocal
cd /d "%~dp0"
rem Builds portable RemoteHost.exe and RemoteClient.exe (+ SHA256SUMS.txt) into .\dist
rem rd_common.py must be next to remote_host.py / remote_client.py (PyInstaller bundles it automatically).
rem   build_apps.bat            both
rem   build_apps.bat host       host only
rem   build_apps.bat client     client only
rem To build with a specific Python:  set BUILD_PY=py -3.12   (then run this script)

set "WHAT=%~1"
if "%WHAT%"=="" set "WHAT=all"
set "PY="
if defined BUILD_PY set "PY=%BUILD_PY%"
if not defined PY ( where py >nul 2>nul && set "PY=py -3" )
if not defined PY ( where python >nul 2>nul && set "PY=python" )
if not defined PY ( echo [!] Python 3 not found. & pause & exit /b 1 )
echo Using: %PY%
%PY% --version

rem Some Python installs ship without pip: bootstrap it instead of failing
%PY% -m pip --version >nul 2>nul
if errorlevel 1 (
  echo pip is missing - installing it with ensurepip...
  %PY% -m ensurepip --upgrade || (
    echo [!] Couldn't install pip. Re-run the Python installer, choose Modify, and tick "pip".
    pause
    exit /b 1
  )
)

if /i "%WHAT%"=="client" goto client

:host
echo.
echo === Building RemoteHost.exe ===
%PY% -m pip install --upgrade pyinstaller pystray fastapi uvicorn websockets mss pillow pyperclip || goto fail
%PY% -m PyInstaller --noconfirm --clean --onefile --windowed --name RemoteHost --icon assets\host.ico ^
  --collect-submodules uvicorn --collect-submodules websockets --hidden-import pystray._win32 ^
  remote_host.py || goto fail
if /i "%WHAT%"=="host" goto done

:client
echo.
echo === Building RemoteClient.exe ===
%PY% -m pip install --upgrade pyinstaller pywebview pyperclip || goto clientfail
%PY% -m PyInstaller --noconfirm --clean --onefile --windowed --name RemoteClient --icon assets\client.ico ^
  remote_client.py || goto clientfail
goto done

:clientfail
echo.
echo [!] Client build failed. pywebview depends on pythonnet, which can lag behind the newest Python.
echo     Install Python 3.12 or 3.13 from python.org, then run these two lines:
echo         set BUILD_PY=py -3.12
echo         build_apps.bat client
pause
exit /b 1

:fail
echo.
echo [!] Build failed - see the output above.
pause
exit /b 1

:done
echo.
echo Writing dist\SHA256SUMS.txt (attach it to the release: the in-app updater verifies downloads with it)
powershell -NoProfile -Command "Get-ChildItem dist\*.exe | Get-FileHash -Algorithm SHA256 | ForEach-Object { '{0}  {1}' -f $_.Hash.ToLower(), (Split-Path $_.Path -Leaf) } | Set-Content -Encoding ascii dist\SHA256SUMS.txt"
type dist\SHA256SUMS.txt
echo.
echo Done. Apps are in %~dp0dist
explorer "%~dp0dist"
pause
