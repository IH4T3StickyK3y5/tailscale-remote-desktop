# Changelog

## v1.1.0
**Apps**
- **RemoteHost.exe**: tray app. The icon shows idle, live or paused. Notifications when someone connects. Copy PIN/URL, New PIN, pause connections, disconnect the viewer, **Start with Windows**, open config/log, Quit.
- **RemoteClient.exe**: hosts launcher with online dots, add/remove hosts and optional auto-connect. A **Hosts** button on the Disconnect screen.
- `build_apps.bat` builds both portable exes with PyInstaller. App icons added in `assets/`.

**Changes**
- Host config and log moved to `%APPDATA%\RemoteDesktopHost`, so the PIN stays the same across folders and rebuilds. The old config is migrated automatically.
- Client config moved to `%APPDATA%\RemoteDesktopClient`. The old single URL is imported automatically.
- Single-instance guard on the host. The log rotates at 1 MB.
- The client shows clear messages when the host is paused or disconnects you.

## v1.0.2
- Added a **Disconnect** button with Reconnect and Log out.
- Removed the uvicorn and `mss` deprecation warnings.
- Fixed a timing edge case in Auto mode right after boot.

## v1.0.1
- Fixed a startup crash: `OverflowError` in `set_low_priority`.

## v1.0.0
- First release: FastAPI host with a canvas client, Eco/Auto/Normal modes, scale and quality, monitor picker, PIN login, Tailscale allowlist, 2-way clipboard, Edge app launcher.
