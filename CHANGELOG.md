# Changelog

## v1.5.0
**Automatic bitrate**
- H.264 no longer streams at one fixed bitrate. The host watches how many frames are waiting for the laptop, how long acknowledgements take, and frames it had to skip, and steps the bitrate down by 40% (at most every 3 s) when the link can't keep up. After 10 s of a healthy link it climbs back by 35% (at most every 12 s), never above the **Quality** setting, which is now the ceiling.
- Each change restarts the encoder (about half a second), which is why it drops fast and climbs slowly.
- The bitrate a device settles on is remembered, so the next session starts there instead of at the top.

**The PC's real pointer**
- Over the remote screen your pointer now takes the PC's actual shape (arrow, I-beam, resize, hand, busy...) and disappears when the PC hides it (games, video players). With your pointer off the screen, the shape is drawn where the PC's pointer is, instead of the yellow dot.
- Each shape is sent once per session as a small PNG, then by id. Inverting pointers such as the text I-beam are drawn black with a white outline so they show on any background.

**Settings remembered per device**
- Mode, Quality, Monitor, Scale and Video are saved on the host for each device that connects (`client_prefs.json` in the host's data folder), and restored when that device connects again. A remembered monitor that no longer exists falls back to monitor 1.

**Connection readout**
- Next to the fps: latency (measured every 2 s) and whether Tailscale is connecting **direct** or **relayed** through a DERP server, in amber when relayed or slow. The tooltip adds the current bitrate and frames skipped to catch up.

**Releases are built by GitHub**
- Publish a release with a matching tag and no files: the `build` workflow builds `RemoteDesktop.exe` on Windows, self-tests it, attaches the four files and records signed build provenance (`gh attestation verify`). `build_apps.bat` still works locally and is what the workflow runs.

**Tests:** 80 (new: cursor bitmaps incl. inverting pointers, bitrate stepping, bitrate restart and memory, per-device settings, Tailscale direct/relayed, ping; browser: pointer shape, hidden pointer, connection readout).

## v1.4.1
**Fixed: the frozen H.264 picture (the actual root cause)**
- When the laptop falls behind (a busy link, a video playing at full bitrate), the host skips frames until the next keyframe so the picture can catch up cleanly.
- NVENC was asked for a keyframe every 2 seconds, but it made ordinary I-frames instead of the IDR frames a decoder can restart from, so after the first one a "next keyframe" never came. The host waited forever: FFmpeg kept running, nothing was sent, and the picture froze at `0 KB/s`.
- Confirmed from a capture on the affected PC: 298 frames, one IDR at the start, and the forced frames at 2 s, 4 s, 6 s and 8 s were all plain I-frames.
- The encoder now makes real IDR frames (`-forced-idr` for NVENC, `forced_idr` for Quick Sync). As a safety net, if no keyframe arrives within 1 s of falling behind, the host restarts the stream, which always starts with one. AMD AMF relies on that safety net.
- The host now waits a little longer (12 frames instead of 8) before skipping, so short hiccups no longer cause a skip.
- Earlier "fixes" (v1.3.1 header, v1.3.3 FLV) were real issues but not this one. The test suite used a software encoder that does make IDR frames, which is why it never showed up there.

**Fixed: video dropping to JPEG after "Error during demuxing"**
- Windows briefly interrupts screen capture on UAC prompts, the lock screen and display changes. If the stream had been running, the host now restarts it (up to 3 times a minute) instead of falling back to JPEG for the rest of the session.

**New: `tools/video_test.bat`**, a 50-second diagnostic that checks screen capture and the GPU encoder on the host.

## v1.4.0
**One app: `RemoteDesktop.exe`**
- Host and client are now one exe. Every PC runs the same file; the first start asks whether other devices may connect to this PC.
- **Hosting on:** runs in the tray as before. Double-clicking the exe again, or the tray's new **Connect to another PC...**, opens the window.
- **Hosting off:** opens the window. Its new **This PC** section starts or stops hosting at any time.
- The two roles run as separate processes, so closing the window never stops hosting, and quitting the tray never ends a session you're viewing.
- Settings, PIN and saved hosts stay where they were (`%APPDATA%\RemoteDesktopHost`, `%APPDATA%\RemoteDesktopClient`).
- **Start with Windows** now runs `RemoteDesktop.exe --host`; an existing entry updates itself.

**Fixed**
- **In-app updates from v1.3.2/v1.3.3 rolled back after 45 s.** Starting the new version with a clean environment makes PyInstaller run it as two processes, and the new version reported the inner one's process ID, which the updater didn't recognise. The handover now uses a one-time token. v1.4.0 also answers with the ID the old updaters expect, so **v1.3.2/v1.3.3 can update to v1.4.0 from the app**.

**Upgrading:** v1.3.x updaters download `RemoteHost.exe` / `RemoteClient.exe`. The release ships both as identical copies of `RemoteDesktop.exe`; an exe with either old name keeps its old role. From v1.4.0 the updater downloads `RemoteDesktop.exe`.

**Tests:** 67 (new: token handshake, compatibility with old updaters, role choice, update asset choice).

## v1.3.3
**Fixed: the real cause of the frozen H.264 picture** (input worked, status showed `0 KB/s`)
- The video was packaged as fragmented MP4, and FFmpeg's MP4 writer holds every frame until the **next** one arrives (it needs the frame's duration). The host only makes a frame when the screen changes, so on a quiet screen you saw an old picture, or nothing at all, until something else changed.
- Measured with FFmpeg, screen changes at 0 s and 3 s: with MP4 the first frame arrived at 2.75 s and the second only when FFmpeg stopped. With **FLV** (the live-streaming/RTMP format) they arrive at 0.2 s and 2.7 s, exactly when made.
- The stream is now FLV, with a new parser that also reads the picture size from the stream header. A still screen sends nothing, and every change shows immediately.
- The v1.3.1 header fix (no frame reordering) and the decoder-stall watchdog stay. They're correct and harmless, but they weren't this bug.
- Regression tests: screen-change frames must arrive immediately, steady frames as they're made, and the picture size is checked for 1080p, 768p and 1440p.

## v1.3.2
**Fixed**
- **Updates rolling back with "The new version didn't start properly".** A PyInstaller one-file app passes private environment variables to programs it starts. Because the update starts the new version from the same exe path, its bootloader reused the *old* version's unpacked files instead of unpacking its own. v1.3.1 added compiled parts (tkinter for the progress window) that weren't there, so it died silently at startup. v1.3.0 only "worked" by luck. The updater now starts the new version (and its self-test) with a clean environment and `PYINSTALLER_RESET_ENVIRONMENT=1`.
- **One-time manual step:** the updater in v1.3.0/v1.3.1 still has the bug, so replace both exes by hand once. From v1.3.2 on, the update button handles it.

**Diagnostics**
- The log gets a `Start vX pid N` line the instant the host starts. Hard crashes are written to `%APPDATA%\RemoteDesktopHost\crash.log`. A failed handover logs the new version's exit code, and the client shows it.

## v1.3.1
**Fixed**
- **Frozen picture with H.264** (input still worked). GPU encoders like NVENC write stream headers without the "frames are never reordered" flag, so decoders that follow the H.264 spec hold several frames back, and a still screen never pushes them out. The host now rewrites the header (VUI `max_num_reorder_frames = 0`) and drops in-band copies. Decoding is bit-identical.
- **Safety net:** if the client's decoder ever holds frames back anyway, it flushes them, asks the host for a fresh keyframe, switches to software decoding if it happens again, and falls back to JPEG as a last resort.

**New**
- **Compact toolbar:** Control, Capture keys and Keys stay on the bar. Video and display settings move into **View ▾**, clipboard tools into **Clipboard ▾**. It fits a 900px-wide window even with every badge showing.
- **Update progress window on the host:** download %, SHA-256 verified, self-test, install, start, done (or rolled back). The client's update shows the same steps on the Hosts screen.

**Tests:** 59 (new: header fix on real High-profile streams, decoder-stall watchdog in Chrome, toolbar layout, full host and client update flows including rollback).

## v1.3.0
**New**
- **Hardware H.264 video.** FFmpeg's `ddagrab` captures the screen on the GPU and NVENC, AMF or Quick Sync encodes it (the first that works is picked at startup). It's streamed as fragmented MP4 and decoded with WebCodecs in the client: smooth 30 fps, sharp text, and almost no CPU on the PC. A still screen costs almost nothing. Falls back to JPEG automatically if FFmpeg is missing, the GPU can't encode, or the stream fails mid-session.
- **Localhost relay in RemoteClient.exe**, so the page counts as a secure context (needed for WebCodecs and the clipboard API).
- **Keys menu:** Lock PC and Task Manager (done on the host, since Windows ignores injected Win+L), Start, Show desktop, Task view, Alt+Tab, Alt+F4, Explorer, Run, Settings, Snipping Tool, Ctrl+Esc, Print Screen.
- **Sharp text:** full-resolution frames are never scaled past 1:1 device pixels (correct on 125%/150% laptops), plus a **1:1** button. The cursor marker moved to its own overlay.
- **Video selector** (H.264 / JPEG) and a status readout. The tray shows the video path. Click it to re-check after installing FFmpeg.
- **Test suite in the repo** (`tests/`, 47 tests including real FFmpeg and headless Chrome) plus **GitHub Actions** CI.

**Changed**
- The quality slider sets the H.264 bitrate when H.264 is active. The Scale selector applies to JPEG only.
- WebSocket sends are serialised per session (video and control messages never interleave).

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
