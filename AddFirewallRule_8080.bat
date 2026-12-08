@echo off
rem Run ONCE on the host PC. Allows TCP 8080 inbound from the Tailscale range only (100.64.0.0/10).
net session >nul 2>nul || (
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
  exit /b
)
netsh advfirewall firewall delete rule name="RemoteHost 8080 (Tailscale)" >nul 2>nul
netsh advfirewall firewall add rule name="RemoteHost 8080 (Tailscale)" dir=in action=allow protocol=TCP localport=8080 remoteip=100.64.0.0/10 profile=any
echo.
echo Done. If you previously clicked "Cancel"/blocked Python at the Windows Security prompt, open
echo  "Windows Defender Firewall with Advanced Security" ^> Inbound Rules and delete any BLOCK rules for python.exe
echo  (block rules beat allow rules).
pause
