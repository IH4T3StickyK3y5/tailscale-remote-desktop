# 🖥️ Tailscale Remote Desktop

A lightweight, private remote desktop for Windows 11 that runs over a Tailscale network.
Built to watch and control a busy gaming/dev PC (Roblox Studio, Blender, Claude...) from a laptop, without using noticeable CPU, GPU or RAM.

```
  Laptop (client)                                   Gaming PC (host)
  RemoteClient.exe   ──── Tailscale (WireGuard) ───▶  RemoteHost.exe (tray)
  picks the PC by its Tailscale name                finds its own Tailscale IP
```

> **Current version: v1.2.0**: Tailscale linking (no hard-coded IPs), VMware-style key capture, local-user priority, in-app updates.
> Using an older copy? See [Older versions](#-older-versions).

---

## 📑 Contents
- [Features](#-features)
- [Quick start](#-quick-start)
- [Building the apps](#-building-the-apps)
- [Using it](#-using-it)
- [Updates](#-updates)
- [Configuration](#%EF%B8%8F-configuration)
- [Security](#-security)
- [Troubleshooting](#-troubleshooting)
- [Running from source](#-running-from-source)
- [Older versions](#-older-versions)
- [Project files](#-project-files)

---

## ✨ Features

| | |
|---|---|
| **Linked to Tailscale** | The host detects its own Tailscale IP. The client lists your tailnet devices and saves them **by name**, so nothing stores an IP and an IP change doesn't break anything. |
| **Key capture (like VMware)** | Click the remote screen and **every** key goes to the PC: Win, Alt+Tab, Ctrl+Esc and so on. **Left Ctrl + Left Alt** gives the keyboard back. |
| **The person at the PC wins** | If someone uses the PC's own mouse or keyboard, remote input pauses until they stop, and the client shows a banner. |
| **Light on resources** | Skips unchanged frames, stops capturing while the client is minimised, runs at below-normal priority, and lowers JPEG quality automatically on a slow link. Input hooks only run during a session. |
| **Eco / Auto / Normal** | ~3 fps for watching, ~25 fps for controlling. Auto switches up the moment you touch input. |
| **2-way clipboard** | Buttons plus **Auto clip**: Ctrl+V pastes the laptop's clipboard on the PC, Ctrl+C copies back. |
| **Private by default** | PIN login, allowlist of Tailscale devices, one viewer at a time, a notification on every connection, optional lock-on-disconnect. |
| **In-app updates** | Check for and install new releases from GitHub. Downloads are verified with SHA-256 and self-tested before they replace anything, with automatic rollback if the new version fails. |

---

## 🚀 Quick start

**Both PCs need [Tailscale](https://tailscale.com/download) installed and signed in to the same account.**

### Gaming PC (host)
1. Download **`RemoteHost.exe`** from [Releases](../../releases) and put it somewhere permanent, e.g. `C:\Tools\RemoteHost\`.
2. Run **`AddFirewallRule_8080.bat`** once (it asks for admin). It opens port 8080 to Tailscale addresses only.
3. Start **`RemoteHost.exe`**. A blue monitor icon appears in the tray (check the **^** overflow).
4. Right-click it and choose **Copy PIN**. Optionally turn on **Start with Windows**.

### Laptop (client)
1. Download **`RemoteClient.exe`** from [Releases](../../releases) and run it.
2. Click **Find on Tailscale**, then **Add** next to your gaming PC. A green dot means the host is running.
3. Click **Connect** and enter the PIN once. You stay logged in for 30 days.

> 💡 No exe? Any browser on your tailnet works: `http://<pc-tailscale-name>:8080` (with MagicDNS on) or `http://<tailscale-ip>:8080`.

---

## 🔨 Building the apps

On the gaming PC, in the source folder:

```bat
build_apps.bat            :: both apps
build_apps.bat host       :: RemoteHost.exe only
build_apps.bat client     :: RemoteClient.exe only
```

This writes `RemoteHost.exe`, `RemoteClient.exe` and **`SHA256SUMS.txt`** to `dist\`. Attach all three to a release, because the updater needs the checksums.

> ⚠️ **Client build fails on the newest Python?** pywebview needs `pythonnet`, which can lag behind new Python releases.
> Install Python 3.12, then run `set BUILD_PY=py -3.12` and `build_apps.bat client`.

---

## 🎮 Using it

### Host tray icon
| Icon | Meaning |
|:---:|---|
| 🔵 | Idle, waiting for a connection |
| 🟢 | Someone is connected (you also get a notification) |
| ⚪ | Paused, refusing connections |

**Right-click menu**

| Item | What it does |
|---|---|
| Copy PIN / Copy URL / New PIN | New PIN logs every client out |
| Accept connections | Pause switch: untick it to refuse everyone |
| Disconnect current viewer | Kicks the active session |
| **Allowed devices ▸** | *Any device on my Tailscale network*, or tick specific devices. Matched by name, live |
| Pause remote input while I use this PC | Local-user priority (on by default) |
| Lock this PC when the viewer disconnects | Locks Windows after each session |
| Start with Windows | Adds or removes the startup entry |
| Check for updates... | See [Updates](#-updates) |
| Open locally / config / log, Quit | |

### Client app
- **Hosts screen:** your saved PCs with online dots, **Find on Tailscale**, add manually, auto-connect to the last host, **Check for updates**.
- **Toolbar** (while connected):

| Control | What it does |
|---|---|
| **Mode** | Eco ≈ 3 fps · Auto (Eco until you use input, then 25 fps for 8 s) · Normal ≈ 25 fps |
| **Scale / Q** | 50 / 75 / 100 % resolution · JPEG quality 30–95 (lowers itself on a slow link) |
| **Monitor** | Which screen to view |
| **Control / View only** | Turn input off to watch without misclicks |
| **Capture keys** | Same as clicking the screen: Win, Alt+Tab etc. go to the PC. The blue **Keys captured** badge shows while it's on. **Left Ctrl + Left Alt** (or clicking the badge) releases it |
| **Clip → / ← Clip / Auto clip** | Clipboard to the PC / back / automatic with Ctrl+V and Ctrl+C |
| **Fullscreen / ▲ / Disconnect** | Disconnect offers Reconnect, Log out, or back to **Hosts** |

An amber **Local user active** badge means someone is using the PC itself, so your input is paused.

> Ctrl+Alt+Del can never be captured (Windows reserves it). AltGr (right Alt) does **not** release capture, so UK/EU characters still work.

---

## ⬆️ Updates

**Tray → Check for updates...** on the host, or **Check for updates** on the client's Hosts screen. The host also checks quietly at startup and notifies you.

Installing an update goes like this:
1. It downloads the new exe from the latest GitHub release.
2. It verifies the **SHA-256** against GitHub's asset digest or the release's `SHA256SUMS.txt`. A mismatch means nothing changes.
3. It runs the new exe's **self-test** (does it start, and does it have every module?).
4. It swaps the files, keeping a backup, and starts the new version.
5. It waits for the new version to report **ready**. If it doesn't, it kills it, **restores the old exe** and carries on.

> 🔐 **Private repo?** GitHub hides private releases from anonymous requests. Either make the repo public, or create a
> [fine-grained token](https://github.com/settings/personal-access-tokens/new) for this repo only with **Contents: Read-only**,
> then put it in `github_token` in both configs.

Running from source (`.py`) instead of the exe? The updater opens the release page so you can update manually.

---

## ⚙️ Configuration

| File | Location |
|---|---|
| Host config + log | `%APPDATA%\RemoteDesktopHost\remote_host_config.json`, `remote_host.log` |
| Client config | `%APPDATA%\RemoteDesktopClient\config.json` |

Most settings are in the tray menu. For the rest, use **Open config file** and restart the host.

| Key | Default | Notes |
|---|---|---|
| `pin` | random 8 digits | Any length or passphrase works. Changing it logs every client out |
| `allowed_devices` | `[]` | Tailscale device names allowed in. `[]` = any device on your tailnet |
| `allowed` | `127.0.0.1, ::1, 100.64.0.0/10` | IP/CIDR filter applied first. `[]` = everyone (not recommended) |
| `tailscale_ip` | `auto` | Detected via the Tailscale CLI. Only set an IP if the CLI isn't available |
| `bind` / `port` | `0.0.0.0` / `8080` | `bind: "tailscale"` listens on the Tailscale interface only |
| `local_priority` / `local_priority_ms` | `true` / `1500` | Pause remote input while the PC is used locally |
| `lock_on_disconnect` | `false` | Lock Windows after each session |
| `eco_fps` / `normal_fps` / `auto_boost_seconds` | `3` / `25` / `8` | |
| `default_mode` / `default_scale` / `default_quality` | `auto` / `0.75` / `70` | Starting values for each session |
| `low_priority` | `true` | Below-normal CPU priority for the host |
| `session_days` | `30` | How long a login lasts |
| `update_check` / `github_repo` / `github_token` | `true` / `""` / `""` | See [Updates](#-updates) |

---

## 🔒 Security

The traffic itself is already end-to-end encrypted by Tailscale (WireGuard). These layers make sure only *you* get in:

| Layer | What it does |
|---|---|
| **Tailscale ACLs** *(recommended, set up once)* | Lets only your laptop reach port 8080 on the PC, enforced by Tailscale before anything reaches the app. See below |
| **Allowed devices** | The host checks every connection against its live tailnet device list |
| **IP allowlist** | Only Tailscale (`100.64.0.0/10`) and the PC itself. Your LAN is refused |
| **Windows Firewall** | `AddFirewallRule_8080.bat` opens 8080 to the Tailscale range only |
| **PIN + lockout** | 5 wrong attempts lock that IP out for 60 s, doubling on repeats. Login cookie is signed, HttpOnly and SameSite |
| **Origin check + headers** | Blocks cross-site WebSocket hijacking and framing |
| **Visibility** | Tray turns green and notifies on every connection, one viewer at a time, everything logged with the device name |
| **Lock on disconnect** | Optional: nobody can walk up to an unlocked PC after a session |

**Tailscale ACL example** (admin console → Access controls). Replace the device names with yours:
```jsonc
{
  "grants": [
    // your normal rule(s) for everything else
    { "src": ["autogroup:member"], "dst": ["autogroup:self"], "ip": ["*"] }
  ],
  // optional, stricter: only the laptop may reach the remote-desktop port
  // { "src": ["tag:laptop"], "dst": ["tag:gaming-pc"], "ip": ["tcp:8080"] }
}
```
`remote_host_config.json` holds your PIN and cookie key. It's in `.gitignore`, so never commit it.

---

## 🧰 Troubleshooting

| Problem | Fix |
|---|---|
| "Tailscale: not detected" in the tray | Tailscale isn't running or signed in on the PC. The host still works, but can't name devices |
| **Find on Tailscale** is greyed out | The Tailscale CLI wasn't found on the laptop. Install Tailscale, or add the host manually |
| The laptop can't connect | Check the host's dot is green, run `tailscale ping <pc-name>`, check the firewall rule, try **Open locally (test)** on the PC |
| **Forbidden** | Blocked by **Allowed devices** or the IP allowlist. The host log names the device |
| Keys still go to the laptop | Key capture needs **RemoteClient.exe** (a browser can't capture Win/Alt+Tab). Click the remote screen first |
| My input stops working | Someone (or something) is using the PC's mouse or keyboard. Turn off *Pause remote input while I use this PC* if that's unwanted |
| Can't control Task Manager / installers | Windows blocks input into admin windows. Run the host as admin if you need that |
| Update says "No releases found" | The repo is private, so add `github_token` (see [Updates](#-updates)) |
| Update says "No checksum published" | Attach `SHA256SUMS.txt` (made by `build_apps.bat`) to the release |
| "Already running" / port in use | Quit the other copy (tray icon or `StartRemoteHost.bat` console) |
| Defender / SmartScreen warning | Common with PyInstaller one-file exes. If you built it yourself: More info → Run anyway |
| Laggy | Use Scale 50 % or Eco. `tailscale status` showing *relay* means traffic isn't going direct |

---

## 🐍 Running from source

`rd_common.py` must sit next to both scripts.

**Host**
```bat
pip install fastapi uvicorn websockets mss pillow pyperclip pystray
StartRemoteHost.bat                 :: console window
python remote_host.py --tray        :: tray app
```
Options: `--bind tailscale`, `--port 9000`, `--pin 12345678`, `--console`, `--tray`

**Client**
```bat
pip install pywebview pyperclip
RemoteClient.bat                    :: app window
RemoteClient_EdgeApp.bat            :: no install: Edge app mode (asks for the host once; no key capture)
```

---

## 🕰️ Older versions

| | v1.0.x | v1.1.x | v1.2.x |
|---|---|---|---|
| Host | `StartRemoteHost.bat` console | `RemoteHost.exe` tray | tray + updater, allowed devices, local priority |
| Client | `RemoteClient.bat` / browser | `RemoteClient.exe` hosts list | + Find on Tailscale, key capture, updater |
| Host address | IP in config | IP in config | **detected from Tailscale** |
| Host config | next to the script | `%APPDATA%\RemoteDesktopHost\` | same |
| Client config | `remote_client_config.json` next to the script | `%APPDATA%\RemoteDesktopClient\` | same, hosts saved by device name |

**Upgrading is automatic.** v1.2 keeps your PIN and converts saved hosts that used a Tailscale IP into device names (when Tailscale is running).

<details>
<summary><b>v1.0.x instructions</b> (console host)</summary>

1. Host: run `AddFirewallRule_8080.bat` once, then `StartRemoteHost.bat`. The URL and PIN are printed in the console.
2. Laptop: `RemoteClient.bat` (needs `pip install pywebview pyperclip`), `RemoteClient_EdgeApp.bat`, or a browser at `http://<host-tailscale-ip>:8080`.
3. The PIN lives in `remote_host_config.json` beside `remote_host.py`. Each new unzipped folder created a new PIN (fixed in v1.1).

Fixed since v1.0.0: startup crash in `set_low_priority` (v1.0.1); deprecation warnings and the missing Disconnect button (v1.0.2).
</details>

<details>
<summary><b>v1.1.x instructions</b> (tray host, IP-based hosts)</summary>

Same as the current quick start, but the client's hosts list held URLs with IPs, typed in manually, and there was no key capture, local priority or updater. Update by downloading the v1.2 exes once. After that, the in-app updater handles it.
</details>

Full history: [CHANGELOG.md](CHANGELOG.md)

---

## 📁 Project files

| File | Purpose |
|---|---|
| `remote_host.py` | Host: server, capture, input, built-in web client, tray app |
| `remote_client.py` | Client app: hosts list, Tailscale discovery, key capture |
| `rd_common.py` | Shared code: Tailscale lookup, low-level hooks, updater, key map |
| `build_apps.bat` | Builds both exes and `SHA256SUMS.txt` |
| `StartRemoteHost.bat` / `RemoteClient.bat` | Run from source |
| `RemoteClient_EdgeApp.bat` | Client with no install (Edge app mode) |
| `AddFirewallRule_8080.bat` | One-time firewall rule (Tailscale range only) |
| `assets/` | App icons |
