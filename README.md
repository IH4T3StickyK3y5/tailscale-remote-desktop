# 🖥️ Tailscale Remote Desktop

A lightweight, private remote desktop for Windows 11 that runs over a Tailscale network.
Built to watch and control a busy gaming/dev PC (Roblox Studio, Blender, Claude...) from a laptop, without using noticeable CPU, GPU or RAM.

```
  Laptop                                            Gaming PC
  RemoteDesktop.exe  ──── Tailscale (WireGuard) ───▶  RemoteDesktop.exe (tray, hosting)
  window: picks the PC by its Tailscale name        finds its own Tailscale IP
```

> **Current version: v1.5.0**: the video now adjusts its bitrate to your connection, you see the PC's real pointer, each device's settings are remembered, and the toolbar shows latency and whether Tailscale is connecting directly.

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
- [Development & tests](#-development--tests)
- [Running from source](#-running-from-source)
- [Project files](#-project-files)

---

## ✨ Features

| | |
|---|---|
| **Hardware H.264 video** | The PC's GPU captures and encodes the screen (NVIDIA NVENC, AMD AMF or Intel Quick Sync via FFmpeg), so it's smooth at 30 fps, sharp and light on bandwidth, and the CPU barely works. A still screen sends nothing. Falls back to JPEG automatically. |
| **Automatic bitrate** | The video steps its bitrate down quickly when the connection can't keep up and climbs back once it's healthy, never above the **Quality** setting. The level it settles on is remembered for next time. |
| **The PC's real pointer** | Over the remote screen, your pointer takes the PC's shape: arrow, text I-beam, resize arrows, hand, or hidden when a game or video player hides it. |
| **Settings remembered per device** | Mode, Quality, Monitor, Scale and Video are saved on each PC for each device that connects, so your laptop gets back what it last used on that PC. |
| **Connection readout** | Latency, and whether Tailscale is connecting **directly** or **relayed** through a DERP server (amber), next to the fps. Hover it for the current bitrate and skipped frames. |
| **Linked to Tailscale** | The host detects its own Tailscale IP. The client lists your tailnet devices and saves them **by name**, so nothing stores an IP and an IP change doesn't break anything. |
| **Key capture (like VMware)** | Click the remote screen and **every** key goes to the PC: Win, Alt+Tab, Ctrl+Esc and so on. **Left Ctrl + Left Alt** gives the keyboard back. |
| **The person at the PC wins** | If someone uses the PC's own mouse or keyboard, remote input pauses until they stop, and the client shows a banner. |
| **Light on resources** | Skips unchanged frames, stops capturing while the client is minimised, runs at below-normal priority, and lowers JPEG quality automatically on a slow link. Input hooks only run during a session. |
| **Eco / Auto / Normal** | ~3 fps for watching, ~25 fps for controlling. Auto switches up the moment you touch input. |
| **Sharp text** | A full-resolution screen is never stretched past 1:1 device pixels, even on a 125%/150% laptop. A **1:1** button shows exact pixels. |
| **Keys menu** | Lock, Task Manager, Start, Win+D, Alt+Tab, Alt+F4, Snipping Tool and more, one click each. |
| **2-way clipboard** | Buttons plus **Auto clip**: Ctrl+V pastes the laptop's clipboard on the PC, Ctrl+C copies back. |
| **Private by default** | PIN login, allowlist of Tailscale devices, one viewer at a time, a notification on every connection, optional lock-on-disconnect. |
| **One app** | The same `RemoteDesktop.exe` on every PC. Hosting is a switch: on for your gaming PC, off for a laptop that only connects. A PC can do both. |
| **In-app updates** | Check for and install new releases from GitHub. Downloads are verified with SHA-256 and self-tested before they replace anything, with automatic rollback if the new version fails. |

---

## 🚀 Quick start

**Both PCs need [Tailscale](https://tailscale.com/download) installed and signed in to the same account.**

Download **`RemoteDesktop.exe`** from [Releases](../../releases) on each PC and put it somewhere permanent, e.g. `C:\Tools\RemoteDesktop\`. On first start it asks one question: *should other devices be able to connect to this PC?*

### Gaming PC (answer **Yes**)
1. Run **`AddFirewallRule_8080.bat`** once (it asks for admin). It opens port 8080 to Tailscale addresses only.
2. **Recommended:** install FFmpeg for hardware H.264 video. Open a terminal and run `winget install Gyan.FFmpeg`. Without it everything still works over JPEG.
3. A blue monitor icon appears in the tray (check the **^** overflow). The menu shows *Video: H.264 (h264_nvenc)* (or amf/qsv) when the GPU encoder is ready.
4. Right-click it and choose **Copy PIN**. Optionally turn on **Start with Windows**.

### Laptop (answer **No**)
1. The window opens. Click **Find on Tailscale**, then **Add** next to your gaming PC. A green dot means the host is running.
2. Click **Connect** and enter the PIN once. You stay logged in for 30 days.

Changed your mind? The window's **This PC** section turns hosting on or off, and the tray's **Connect to another PC...** opens the window from a host.

> 🔁 **Coming from v1.3?** Use the in-app update. Your existing `RemoteHost.exe` / `RemoteClient.exe` become the new app and keep their role, settings, PIN and saved hosts. You can rename either one to `RemoteDesktop.exe` whenever you like.

> 💡 No exe? Any browser on your tailnet works: `http://<pc-tailscale-name>:8080` (with MagicDNS on) or `http://<tailscale-ip>:8080`.
> Browsers use JPEG: they only allow the H.264 decoder (WebCodecs) on HTTPS or localhost. The app gets around this with a built-in localhost relay, and `RemoteClient_EdgeApp.bat` with a browser flag.

---

## 🔨 Building the apps

**Automatic (recommended):** publish a release on GitHub with a tag that matches the version in `rd_common.py` (e.g. `v1.4.2`) and **don't attach any files**. The **build** workflow builds the exe on GitHub's Windows machines, self-tests it and attaches all four files to the release within about 5 minutes. Check the **Actions** tab for progress. Each build also gets a provenance record, so anyone can confirm an exe came from this repo:

```bat
gh attestation verify RemoteDesktop.exe --repo IH4T3StickyK3y5/tailscale-remote-desktop
```

To try a build without releasing: **Actions → build → Run workflow**. The files appear as a download on the run's page.

**Locally**, on a Windows PC, in the source folder:

```bat
build_apps.bat
```

This writes **`RemoteDesktop.exe`**, two identical copies named `RemoteHost.exe` and `RemoteClient.exe` (so v1.3.x updaters can find the new version), and **`SHA256SUMS.txt`** to `dist\`. Attach all four to the release, because the updater needs the checksums.

> ⚠️ **Build fails on the newest Python?** pywebview needs `pythonnet`, which can lag behind new Python releases.
> Install an older Python, then run `set BUILD_PY=py -3.13` and `build_apps.bat`.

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
| Video: H.264 (...) / JPEG (...) | Which video path is active, and why. If it says JPEG, install FFmpeg, then **click this line** to re-check without restarting |
| Copy PIN / Copy URL / New PIN | New PIN logs every client out |
| Accept connections | Pause switch: untick it to refuse everyone |
| Disconnect current viewer | Kicks the active session |
| **Allowed devices ▸** | *Any device on my Tailscale network*, or tick specific devices. Matched by name, live |
| Pause remote input while I use this PC | Local-user priority (on by default) |
| Lock this PC when the viewer disconnects | Locks Windows after each session |
| Start with Windows | Adds or removes the startup entry |
| Connect to another PC... | Opens the window (hosts list) |
| Check for updates... | See [Updates](#-updates) |
| Open locally / config / log, Quit | |

### Client app
- **Hosts screen:** your saved PCs with online dots, **Find on Tailscale**, add manually, auto-connect to the last host, **This PC** (hosting on/off), **Check for updates**.
- **Toolbar** (while connected):

| Control | What it does |
|---|---|
| **Control / View only** | Turn input off to watch without misclicks |
| **Capture keys** | Same as clicking the screen: Win, Alt+Tab etc. go to the PC. The blue **Captured** badge shows while it's on. **Left Ctrl + Left Alt** (or clicking the badge) releases it |
| **Keys ▾** | Lock PC, Task Manager, Start, Show desktop, Task view, Alt+Tab, Alt+F4, Explorer, Run, Settings, Snipping Tool, Ctrl+Esc, Print Screen |
| **View ▾** | **Video** H.264 (default) / JPEG · **Mode** Eco ≈ 3 fps / Auto (fast for 8 s after input) / Normal · **Monitor** · **Scale** (JPEG only) · **Quality** (JPEG quality or H.264 bitrate, about 1.5 to 20 Mbit/s) · **1:1 pixels** · **Fullscreen** · **Hide bar** (hover the top-right corner to bring it back) |
| **Clipboard ▾** | Send your clipboard to the PC · Get the PC's clipboard · **Auto clip** (Ctrl+V pushes, Ctrl+C pulls; app or Edge launcher) |
| **Disconnect** | Ends the session, then Reconnect, Log out, or back to **Hosts** |

The status on the right shows live **fps**, **KB/s**, the video path (e.g. `H.264 nvenc`), then the **connection**: round-trip latency and `direct` or `relayed (lhr)`. It turns amber when relayed or above 120 ms, red above 250 ms. Hover it for the video bitrate (it adjusts itself, up to the Quality setting) and how many frames were skipped to catch up. On narrow windows the badges shrink to icons.
An amber **Local user active** badge means someone is using the PC itself, so your input is paused.

> Ctrl+Alt+Del can't be captured or sent (Windows reserves it), so **Keys → Lock PC** and **Task Manager** cover the usual reasons for it. AltGr (right Alt) does **not** release capture, so UK/EU characters still work.

---

## ⬆️ Updates

**Tray → Check for updates...** on the host, or **Check for updates** on the client's Hosts screen. The host also checks quietly at startup and notifies you. While it updates, the host shows a small progress window (download %, verify, test, install, start), and the client shows the same steps on its Hosts screen.

Installing an update goes like this:
1. It downloads the new exe from the latest GitHub release.
2. It verifies the **SHA-256** against GitHub's asset digest or the release's `SHA256SUMS.txt`. A mismatch means nothing changes.
3. It runs the new exe's **self-test** (does it start, and does it have every module?).
4. It swaps the files, keeping a backup, and starts the new version.
5. It waits for the new version to report **ready** (with a one-time token). If it doesn't, it kills it, **restores the old exe** and carries on.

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
| `video` | `auto` | `auto` = hardware H.264 when possible, `jpeg` = never use H.264 |
| `ffmpeg_path` | `""` | Only if FFmpeg isn't found automatically (PATH, next to the exe, or winget's install) |
| `video_fps` | `30` | H.264 frame-rate cap for Auto/Normal (Eco uses `eco_fps`) |
| `video_encoders` | `[]` | Order to try. `[]` = `h264_nvenc`, `h264_amf`, `h264_qsv` |
| `ddagrab_output_map` | `{}` | Only if H.264 shows the wrong screen: e.g. `{"1": 1, "2": 0}` maps monitor # to GPU output |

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
| Video says **JPEG (FFmpeg not found)** | `winget install Gyan.FFmpeg`, then click the Video line in the tray |
| Video says **JPEG (No hardware H.264 encoder worked)** | Update your GPU driver. Check the log for each encoder's error. Older GPUs (pre-2014) may lack H.264 encode |
| Status shows **JPEG** in a browser | Expected: browsers only allow H.264 decoding on HTTPS or localhost. Use RemoteClient.exe or the Edge launcher |
| H.264 shows the wrong monitor | Set `ddagrab_output_map` in the config (see above) |
| Choppy, and the readout says **relayed** | Tailscale couldn't connect the two devices directly, so traffic goes through a relay server. Usually a strict router or mobile network: enabling UPnP on the router, or `tailscale netcheck` on both PCs, helps find why. Lowering **Quality** helps meanwhile |
| Picture stuck while input still works, `0 KB/s` (H.264) | Fixed in v1.4.1. **Update the host**: the fix is on the PC side. Still happening? Run `tools\video_test.bat` on the host and open an issue with its `summary.txt` |
| Picture freezes for a moment, then jumps | The link or decoder fell behind, so the host skipped to the next keyframe (≤ 2 s). Lower **Q** or use Eco |
| "Tailscale: not detected" in the tray | Tailscale isn't running or signed in on the PC. The host still works, but can't name devices |
| **Find on Tailscale** is greyed out | The Tailscale CLI wasn't found on the laptop. Install Tailscale, or add the host manually |
| The laptop can't connect | Check the host's dot is green, run `tailscale ping <pc-name>`, check the firewall rule, try **Open locally (test)** on the PC |
| **Forbidden** | Blocked by **Allowed devices** or the IP allowlist. The host log names the device |
| Keys still go to the laptop | Key capture needs **RemoteClient.exe** (a browser can't capture Win/Alt+Tab). Click the remote screen first |
| My input stops working | Someone (or something) is using the PC's mouse or keyboard. Turn off *Pause remote input while I use this PC* if that's unwanted |
| Can't control Task Manager / installers | Windows blocks input into admin windows. Run the host as admin if you need that |
| Update rolls back: "The new version didn't start properly" | Fixed in v1.3.2 (see CHANGELOG). Coming from v1.3.0/v1.3.1, replace the exes by hand once. Otherwise check `remote_host.log` for the exit code and `crash.log` in the same folder |
| Update says "No releases found" | The repo is private, so add `github_token` (see [Updates](#-updates)) |
| Update says "No checksum published" | Attach `SHA256SUMS.txt` (made by `build_apps.bat`) to the release |
| "Already running" / port in use | Quit the other copy (tray icon or `StartRemoteHost.bat` console) |
| Defender / SmartScreen warning | Common with PyInstaller one-file exes. If you built it yourself: More info → Run anyway |
| Laggy | Use Scale 50 % or Eco. `tailscale status` showing *relay* means traffic isn't going direct |

---

## 🧪 Development & tests

```bash
pip install -r requirements-dev.txt    # + ffmpeg, node + `npm i playwright` and Chrome for the full set
python -m pytest
```
- **`tests/`** runs everything that doesn't need Windows. Tailscale, FastAPI, the screen and input are stubbed, but the logic is real: allowlists, tokens, local-user priority, the updater (against a fake GitHub with redirects), the tray menu, and key capture.
- **`test_video.py`** runs the real FFmpeg pipeline (libx264 stands in for the GPU encoder) and checks every frame decodes back.
- **`test_browser.py`** loads the real web client in headless Chrome and checks H.264 decoding via WebCodecs, the JPEG fallback, the Keys menu and sharp scaling.
- **GitHub Actions** (`.github/workflows/tests.yml`) runs the whole suite on every push.

---

## 🐍 Running from source

`rd_common.py` and `rd_video.py` must sit next to the scripts.

**Combined app** (same as the exe)
```bat
RemoteDesktop.bat                   :: installs dependencies, then asks host / client on first run
RemoteDesktop.bat --host            :: tray host     RemoteDesktop.bat --client   :: the window
```

**Host only**
```bat
pip install fastapi uvicorn websockets mss pillow pyperclip pystray
StartRemoteHost.bat                 :: console window
python remote_host.py --tray        :: tray app
```
Options: `--bind tailscale`, `--port 9000`, `--pin 12345678`, `--console`, `--tray`

**Client only**
```bat
pip install pywebview pyperclip
RemoteClient.bat                    :: app window
RemoteClient_EdgeApp.bat            :: no install: Edge app mode (asks for the host once; no key capture)
```

---

Version history: [CHANGELOG.md](CHANGELOG.md)

---

## 📁 Project files

| File | Purpose |
|---|---|
| `remote_desktop.py` | The app's entry point: picks the host and/or client role |
| `remote_host.py` | Host: server, capture, input, built-in web client, tray app |
| `remote_client.py` | Client app: hosts list, Tailscale discovery, key capture |
| `rd_common.py` | Shared code: Tailscale lookup, low-level hooks, updater, key map |
| `rd_video.py` | Hardware H.264: FFmpeg ddagrab + GPU encoder, FLV stream parser |
| `tests/`, `pytest.ini`, `.github/workflows/tests.yml` | Test suite + CI |
| `.github/workflows/build.yml` | Builds the exe on GitHub and attaches it to each release |
| `requirements.txt` / `requirements-dev.txt` | Exact package versions for the app / the tests (kept current by Dependabot) |
| `build_apps.bat` | Builds `RemoteDesktop.exe` (+ v1.3-compatible copies) and `SHA256SUMS.txt` |
| `RemoteDesktop.bat` / `StartRemoteHost.bat` / `RemoteClient.bat` | Run from source |
| `RemoteClient_EdgeApp.bat` | Client with no install (Edge app mode) |
| `AddFirewallRule_8080.bat` | One-time firewall rule (Tailscale range only) |
| `assets/` | App icons |
