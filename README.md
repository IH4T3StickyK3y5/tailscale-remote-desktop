# Remote Desktop (Tailscale) - quick reference

## Desktop (gaming-pc, host)
    pip install fastapi uvicorn websockets mss pillow pyperclip
1. Run `AddFirewallRule_8080.bat` once (it asks for admin). It opens TCP 8080 to the Tailscale range only.
2. Run `StartRemoteHost.bat`. The console shows the URL and PIN. The PIN is saved in `remote_host_config.json`.

## Laptop (laptop, client)
Copy `remote_client.py` + `RemoteClient.bat` + `RemoteClient_EdgeApp.bat` over. Then pick one:
- `RemoteClient.bat`: native window (pywebview). Full clipboard bridge, remembers login.  `pip install pywebview pyperclip`
- `RemoteClient_EdgeApp.bat`: no install, Edge app window.
- Any browser: http://PC-TAILSCALE-IP:8080 (clipboard falls back to a paste panel)

## Toolbar
Mode Eco (~3 fps) / Auto (Eco until you touch input, then 25 fps for 8 s) / Normal (~25 fps) | Scale | JPEG quality |
Monitor | Control (off = view only) | Clip -> / <- Clip | Auto clip (Ctrl+V pushes, Ctrl+C pulls) | Fullscreen | hide bar

## Config (remote_host_config.json)
- `allowed`: IPs/CIDRs. Lock it to the laptop only with `["127.0.0.1", "LAPTOP-TAILSCALE-IP"]`. Use `[]` to allow everyone.
- `bind`: "0.0.0.0" | "tailscale" | an IP.  `eco_fps`, `normal_fps`, `auto_boost_seconds`, `default_*`, `low_priority`.
- Changing `pin` logs every client out.
