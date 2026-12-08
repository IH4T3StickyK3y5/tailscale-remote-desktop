@echo off
rem Zero-install client: Edge in app mode (own window, no tabs/address bar).
rem The insecure-origin flag makes the http:// Tailscale URL count as a secure context,
rem so the browser clipboard API (and Auto clip) works. Separate profile so it doesn't touch your main Edge.
set "URL=http://PC-TAILSCALE-IP:8080"
start "" msedge --app=%URL% --user-data-dir="%LOCALAPPDATA%\RemoteDesktopEdge" --unsafely-treat-insecure-origin-as-secure=%URL% --no-first-run --start-maximized
