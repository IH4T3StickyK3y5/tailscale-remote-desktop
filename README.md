# Remote Desktop over Tailscale

Lightweight remote desktop for my own two PCs: **gaming-pc** (gaming PC, host, `PC-TAILSCALE-IP`) and
**laptop** (client, `LAPTOP-TAILSCALE-IP`). It uses FastAPI + mss + JPEG over WebSockets, with Win32 `SendInput` for input.

## Apps (v1.1)
Build once on the gaming PC with **`build_apps.bat`**. It installs what it needs and writes both exes to `dist\`.

| App | Where | What it is |
|---|---|---|
| `RemoteHost.exe` | gaming PC | Tray icon (blue = idle, green = streaming, grey = paused). Menu: copy PIN or URL, new PIN, accept connections on/off, disconnect viewer, **Start with Windows**, open config/log, quit. Shows a notification when someone connects. |
| `RemoteClient.exe` | laptop | Host list with online dots, add/remove hosts, optional auto-connect. Full clipboard link. **Hosts** button on the Disconnect screen. |

Both are portable single files with no install. Copy `RemoteClient.exe` to the laptop.

- Host config + log: `%APPDATA%\RemoteDesktopHost\` (the PIN stays the same when you move or rebuild the exe)
- Client config: `%APPDATA%\RemoteDesktopClient\config.json`

**First run:** run `AddFirewallRule_8080.bat` once on the gaming PC. If Windows Firewall then asks about
`RemoteHost.exe`, click **Allow**. Clicking Cancel creates a hidden block rule that overrides the allow rule.

## Script mode (no build)
- Host: `pip install fastapi uvicorn websockets mss pillow pyperclip`, then `StartRemoteHost.bat` (console) or
  `python remote_host.py --tray`. Tray mode also needs `pip install pystray`.
- Client: `pip install pywebview pyperclip`, then `RemoteClient.bat`. Or use `RemoteClient_EdgeApp.bat` (no install),
  or any browser at http://PC-TAILSCALE-IP:8080.

## Toolbar
Mode: Eco (~3 fps) / Auto (Eco until you touch input, then 25 fps for 8 s) / Normal (~25 fps). Also Scale, JPEG quality,
Monitor, Control (off = view only), Clip -> / <- Clip, Auto clip (Ctrl+V pushes your clipboard, Ctrl+C pulls it back),
Fullscreen, hide bar, Disconnect.

## Config (remote_host_config.json)
- `allowed`: IPs/CIDRs. Laptop only: `["127.0.0.1", "LAPTOP-TAILSCALE-IP"]`. `[]` allows everyone.
- `bind`: "0.0.0.0" | "tailscale" | an IP. Also `eco_fps`, `normal_fps`, `auto_boost_seconds`, `default_*`, `low_priority`.
- Changing `pin` (or tray > New PIN) logs every client out.

## Gotchas
- **Admin windows:** apps running as admin (Task Manager, installers, UAC prompts) ignore input unless the host also runs as admin.
- **Antivirus:** PyInstaller one-file exes sometimes trigger false positives in Defender/SmartScreen. Because you built
  them yourself, choose "More info > Run anyway" if prompted.
- **Startup:** the one-file exes take 1-2 s to start (they unpack to a temp folder).
