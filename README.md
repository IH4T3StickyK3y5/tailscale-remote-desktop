# 🖥️ Tailscale Remote Desktop

A lightweight, private remote desktop for Windows 11 that runs over a Tailscale network.
Built to watch and control a gaming PC from a laptop while it's busy running Roblox Studio, Blender and Claude, without using noticeable CPU, GPU or RAM.

```
 laptop (client)                         gaming-pc (host)
 LAPTOP-TAILSCALE-IP          ── Tailscale ──▶        PC-TAILSCALE-IP:8080
 RemoteClient.exe                                RemoteHost.exe (tray)
```

> **Current version: v1.1.0**: tray app for the host and a launcher app for the client.
> Using an older copy? See [Legacy setup (v1.0.x)](#-legacy-setup-v10x).

---

## 📑 Contents
- [Features](#-features)
- [Quick start](#-quick-start)
- [Building the apps](#-building-the-apps)
- [Using it](#-using-it)
- [Configuration](#%EF%B8%8F-configuration)
- [Security](#-security)
- [Troubleshooting](#-troubleshooting)
- [Running from source (no build)](#-running-from-source-no-build)
- [Legacy setup (v1.0.x)](#-legacy-setup-v10x)
- [Project files](#-project-files)

---

## ✨ Features

| | |
|---|---|
| **Light on resources** | Skips unchanged frames entirely, stops capturing while the client is minimised, runs at below-normal priority, and lowers JPEG quality automatically on a slow link. |
| **Eco / Auto / Normal** | ~3 fps for watching, ~25 fps for controlling. **Auto** switches to full speed the moment you touch the mouse or keyboard. |
| **Accurate input** | Per-monitor DPI aware, layout-independent keys (scancodes), multi-monitor support, and held keys are released if you switch away or disconnect. |
| **2-way clipboard** | Buttons both ways, plus **Auto clip**: Ctrl+V on the laptop pastes your laptop's clipboard on the PC, and Ctrl+C copies back. |
| **Private by default** | PIN login, Tailscale-only allowlist, a single viewer at a time, and a notification whenever someone connects. |
| **Tray host app** | Status icon, copy PIN/URL, pause connections, new PIN, **Start with Windows**. |
| **Client app** | Saved hosts with online indicators, auto-connect, and a full-screen window with no browser bars. |

---

## 🚀 Quick start

### On the gaming PC (host)
1. Download **`RemoteHost.exe`** from [Releases](../../releases), or [build it](#-building-the-apps).
2. Put it somewhere permanent, for example `C:\Tools\RemoteHost\`.
3. Run **`AddFirewallRule_8080.bat`** once (it asks for admin). It opens port 8080 to Tailscale addresses only.
4. Start **`RemoteHost.exe`**. A blue monitor icon appears in the system tray (check the **^** overflow).
5. Right-click the icon and choose **Copy PIN**.

### On the laptop (client)
1. Download **`RemoteClient.exe`** from [Releases](../../releases).
2. Run it, click **Connect** on `gaming-pc`, and enter the PIN once. You stay logged in for 30 days.

> 💡 No exe? Any browser works: open `http://PC-TAILSCALE-IP:8080`.

---

## 🔨 Building the apps

On the gaming PC, in the project folder:

```bat
build_apps.bat            :: both apps
build_apps.bat host       :: RemoteHost.exe only
build_apps.bat client     :: RemoteClient.exe only
```

It installs PyInstaller and the dependencies, then writes both portable `.exe` files to `dist\`.

> ⚠️ **Client build fails on the newest Python?** pywebview needs `pythonnet`, which can lag behind new Python releases.
> Install Python 3.12, then run:
> ```bat
> set BUILD_PY=py -3.12
> build_apps.bat client
> ```

---

## 🎮 Using it

### Host tray icon
| Icon | Meaning |
|:---:|---|
| 🔵 | Idle, waiting for a connection |
| 🟢 | Someone is connected |
| ⚪ | Paused, refusing connections |

**Right-click menu:** status · Copy PIN · Copy URL · New PIN (logs everyone out) · Accept connections · Disconnect current viewer · Start with Windows · Open locally (test) · Open config file · Open log · Quit

### Client toolbar
| Control | What it does |
|---|---|
| **Mode** | Eco ≈ 3 fps · Auto (Eco until you use input, then 25 fps for 8 s) · Normal ≈ 25 fps |
| **Scale** | 50 / 75 / 100 % resolution |
| **Q** | JPEG quality 30–95 (lowers itself automatically on a slow link) |
| **Monitor** | Pick which screen to view |
| **Control / View only** | Turn input off to watch without misclicks |
| **Clip → / ← Clip** | Send your clipboard to the PC / pull the PC's clipboard back |
| **Auto clip** | Ctrl+V pushes your clipboard first, Ctrl+C copies back (app or Edge launcher) |
| **Fullscreen / ▲** | Full screen / hide the toolbar (hover the top-right corner to bring it back) |
| **Disconnect** | End the session, then Reconnect, Log out, or go back to the **Hosts** list |

The status at the right shows the live **fps** and **KB/s**. When nothing on screen is moving it should read about 0 KB/s.

---

## ⚙️ Configuration

| File | Location |
|---|---|
| Host config + log | `%APPDATA%\RemoteDesktopHost\remote_host_config.json`, `remote_host.log` |
| Client config | `%APPDATA%\RemoteDesktopClient\config.json` |

Open the host config from the tray (**Open config file**) and restart the host after editing.

| Key | Default | Notes |
|---|---|---|
| `pin` | random 6 digits | Any length works. Changing it logs every client out. |
| `allowed` | `127.0.0.1, ::1, 100.64.0.0/10` | IPs/CIDRs. Laptop only: `["127.0.0.1", "LAPTOP-TAILSCALE-IP"]`. `[]` allows everyone. |
| `bind` | `0.0.0.0` | `0.0.0.0`, `tailscale`, or a specific IP |
| `port` | `8080` | Update the firewall rule if you change it |
| `eco_fps` / `normal_fps` | `3` / `25` | |
| `auto_boost_seconds` | `8` | How long Auto mode stays fast after input |
| `default_mode` / `default_scale` / `default_quality` | `auto` / `0.75` / `70` | Starting values for each session |
| `low_priority` | `true` | Below-normal CPU priority so your games and apps get first call |
| `session_days` | `30` | How long a login lasts |

---

## 🔒 Security
- **PIN login.** 5 wrong attempts lock that IP out for 60 s, and the lockout doubles on repeats.
- **IP allowlist.** Only Tailscale addresses (`100.64.0.0/10`) and the PC itself can connect by default. Your LAN is refused.
- **Signed login cookie.** It's HttpOnly and SameSite, and WebSocket connections from other origins are rejected.
- **One viewer at a time.** A new login takes over the session, and the tray notifies you on every connection.
- `remote_host_config.json` holds your PIN and signing key. It's in `.gitignore`, so never commit it.

---

## 🧰 Troubleshooting

| Problem | Fix |
|---|---|
| The laptop can't load the page | Run `tailscale ping PC-TAILSCALE-IP` from the laptop, check the firewall rule exists, and try **Open locally (test)** from the tray. |
| It worked locally but not from the laptop | Windows Firewall: look for a **Block** rule on `RemoteHost.exe` / `python.exe` (block rules beat allow rules). |
| **Forbidden** | The allowlist blocked you. Check the log for the IP, then add it to `allowed`. |
| "Already running" / port in use | Quit the other copy (tray icon or `StartRemoteHost.bat` console). |
| Can't control Task Manager / installers | Windows blocks input into admin windows. Run the host as admin if you need that. |
| Clicks land in the wrong place | Open an issue with your monitor resolutions and Windows scale %. |
| Defender / SmartScreen warning | Common with PyInstaller one-file exes. If you built it yourself: More info → Run anyway. |
| Laggy | Use Scale 50 % or Eco. `tailscale status` showing *relay* means traffic isn't going direct between the machines. |

---

## 🐍 Running from source (no build)

**Host**
```bat
pip install fastapi uvicorn websockets mss pillow pyperclip pystray
StartRemoteHost.bat                 :: console window
python remote_host.py --tray        :: tray app
```
Options: `--bind tailscale`, `--port 9000`, `--pin 123456`, `--console`, `--tray`

**Client**
```bat
pip install pywebview pyperclip
RemoteClient.bat                    :: app window
RemoteClient_EdgeApp.bat            :: no install: Edge in app mode
```

---

## 🕰️ Legacy setup (v1.0.x)

If you're still running a **v1.0.x** download, this is how it works. Upgrading is recommended.

| | v1.0.x | v1.1.0 |
|---|---|---|
| Host | `StartRemoteHost.bat` console window | `RemoteHost.exe` tray app (console still available) |
| Client | `RemoteClient.bat` single URL, or a browser | `RemoteClient.exe` with a hosts list |
| Host config | `remote_host_config.json` **next to the script** | `%APPDATA%\RemoteDesktopHost\` |
| Client config | `remote_client_config.json` next to the script | `%APPDATA%\RemoteDesktopClient\config.json` |
| Autostart | manual | tray toggle |

**v1.0.x quick start**
1. Host: run `AddFirewallRule_8080.bat` once, then `StartRemoteHost.bat`. The URL and PIN are printed in the console.
2. Laptop: `RemoteClient.bat` (needs `pip install pywebview pyperclip`), `RemoteClient_EdgeApp.bat`, or a browser at `http://PC-TAILSCALE-IP:8080`.
3. The PIN lives in `remote_host_config.json` beside `remote_host.py`. Each new unzipped folder created a **new** PIN, which v1.1 fixes.

**Upgrading:** just run v1.1. On first start, the host copies `remote_host_config.json` from its own folder into `%APPDATA%`, and the client imports the URL from `remote_client_config.json`. Your PIN and host carry over.

**Known issues fixed since v1.0.0:** the startup crash in `set_low_priority` (v1.0.1), uvicorn and mss deprecation warnings, and the missing Disconnect button (v1.0.2). See [CHANGELOG.md](CHANGELOG.md).

---

## 📁 Project files

| File | Purpose |
|---|---|
| `remote_host.py` | Host: server, capture, input, built-in web client, tray app |
| `remote_client.py` | Client app (pywebview + hosts launcher) |
| `build_apps.bat` | Builds `RemoteHost.exe` and `RemoteClient.exe` |
| `StartRemoteHost.bat` | Run the host from source in a console |
| `RemoteClient.bat` | Run the client app from source |
| `RemoteClient_EdgeApp.bat` | Client with no install (Edge app mode) |
| `AddFirewallRule_8080.bat` | One-time firewall rule (Tailscale range only) |
| `assets/` | App icons |
| `CHANGELOG.md` | Version history |
