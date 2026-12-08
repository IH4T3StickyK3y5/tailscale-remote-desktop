# Changelog

## v1.2.0
**New**
- **Tailscale linking.** The host detects its own Tailscale IP. The client's **Find on Tailscale** lists your devices (green = host running) and saves hosts **by device name**, resolving the IP live. No IPs anywhere in the code or the repo.
- **Key capture (VMware-style)** in RemoteClient.exe. Click the remote screen and Win, Alt+Tab, Ctrl+Esc etc. go to the PC. **Left Ctrl + Left Alt** releases. AltGr doesn't trigger it.
- **Local-user priority.** Physical input on the PC pauses remote input (1.5 s hold) and releases any keys the remote was holding. The client shows a "Local user active" badge. Hooks run only during a session.
- **In-app updates** (tray and client). GitHub releases are checked and SHA-256 verified (asset digest or `SHA256SUMS.txt`). The new exe is self-tested, then swapped in with a backup and must report ready, or it rolls back automatically. The host also checks at startup.
- **Allowed devices** tray submenu: restrict access to specific Tailscale devices by name.
- **Lock this PC when the viewer disconnects** (optional).

**Security**
- New PINs are 8 digits. Security headers (no framing, nosniff, no-referrer) added.
- The log and notifications name the connecting Tailscale device.

**Changed**
- Shared code moved to `rd_common.py`. `build_apps.bat` also writes `SHA256SUMS.txt`.
- `RemoteClient_EdgeApp.bat` asks for the host once instead of having an address built in.
- Saved client hosts that use a Tailscale IP are converted to device names automatically.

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
