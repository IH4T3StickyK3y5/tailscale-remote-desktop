@echo off
setlocal
cd /d "%~dp0"
rem Builds the portable app into .\dist:
rem   RemoteDesktop.exe   the one app (host + client)
rem   RemoteHost.exe      identical copy  - lets v1.3.x host updaters install v1.4+
rem   RemoteClient.exe    identical copy  - lets v1.3.x client updaters install v1.4+
rem   SHA256SUMS.txt      the in-app updater verifies downloads with it
rem Upload all four to the release.
rem To build with a specific Python:  set BUILD_PY=py -3.13   (then run this script)
rem GitHub Actions runs this too (.github/workflows/build.yml); CI=true skips the pauses.

set "PY="
if defined BUILD_PY set "PY=%BUILD_PY%"
if not defined PY ( where py >nul 2>nul && set "PY=py -3" )
if not defined PY ( where python >nul 2>nul && set "PY=python" )
if not defined PY ( echo [!] Python 3 not found. & exit /b 1 )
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

echo.
echo === Installing build dependencies ===
%PY% -m pip install -r requirements.txt || goto depfail

echo.
echo === Building RemoteDesktop.exe ===
if exist dist rmdir /s /q dist
%PY% -m PyInstaller --noconfirm --clean --onefile --windowed --name RemoteDesktop --icon assets\host.ico ^
  --collect-submodules uvicorn --collect-submodules websockets --hidden-import pystray._win32 ^
  --hidden-import remote_host --hidden-import remote_client ^
  remote_desktop.py || goto fail

copy /y dist\RemoteDesktop.exe dist\RemoteHost.exe >nul || goto fail
copy /y dist\RemoteDesktop.exe dist\RemoteClient.exe >nul || goto fail

echo.
echo Writing dist\SHA256SUMS.txt
powershell -NoProfile -Command "Get-ChildItem dist\*.exe | Get-FileHash -Algorithm SHA256 | ForEach-Object { '{0}  {1}' -f $_.Hash.ToLower(), (Split-Path $_.Path -Leaf) } | Set-Content -Encoding ascii dist\SHA256SUMS.txt"
type dist\SHA256SUMS.txt
echo.
echo Done. Upload all 4 files in %~dp0dist to the release.
if defined CI exit /b 0
explorer "%~dp0dist"
pause
exit /b 0

:depfail
echo.
echo [!] pip install failed. pywebview depends on pythonnet, which can lag behind the newest Python.
echo     If that's the cause, install an older Python from python.org and run:
echo         set BUILD_PY=py -3.13
echo         build_apps.bat
if not defined CI pause
exit /b 1

:fail
echo.
echo [!] Build failed - see the output above.
if not defined CI pause
exit /b 1
