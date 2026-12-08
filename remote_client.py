#!/usr/bin/env python3
"""
remote_client.py - tiny native window for remote_host.py (runs on laptop).

Uses the Edge WebView2 runtime already built into Windows 11, so no browser chrome and no
Electron. Its own advantages over a plain browser tab:
  * native clipboard bridge -> "Auto clip" works (Ctrl+V on laptop pastes on desktop, Ctrl+C pulls back)
  * Ctrl+W / Ctrl+T / Ctrl+N etc. go to the remote instead of closing tabs
  * remembers your login (persistent cookie store in %LOCALAPPDATA%\\RemoteDesktopClient)

pip install pywebview pyperclip
Run:  pythonw remote_client.py              (or RemoteClient.bat)
      pythonw remote_client.py http://PC-TAILSCALE-IP:8080
"""
from __future__ import annotations

import json
import os
import socket
import sys
import threading
from pathlib import Path
from urllib.parse import urlparse

try:
    import pyperclip
    import webview
except ImportError as e:  # pragma: no cover
    print(f"Missing dependency: {e.name}\nRun: pip install pywebview pyperclip")
    sys.exit(1)

# Frozen (PyInstaller) builds unpack to a temp dir; keep config next to the .exe instead.
APP_DIR = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
CFG_PATH = APP_DIR / "remote_client_config.json"
DEFAULTS = {"url": "http://PC-TAILSCALE-IP:8080", "width": 1600, "height": 940, "maximized": True}

window = None
cfg: dict = {}


def load_cfg() -> dict:
    c = dict(DEFAULTS)
    if CFG_PATH.exists():
        try:
            c.update(json.loads(CFG_PATH.read_text("utf-8")))
        except Exception:
            pass
    else:
        CFG_PATH.write_text(json.dumps(c, indent=2), "utf-8")
    return c


def reachable(url: str, timeout=2.5) -> bool:
    u = urlparse(url)
    try:
        with socket.create_connection((u.hostname, u.port or 80), timeout=timeout):
            return True
    except OSError:
        return False


OFFLINE_HTML = """<!doctype html><html><body style="margin:0;height:100vh;display:flex;align-items:center;
justify-content:center;background:#0e0f12;color:#ddd;font:14px Segoe UI,sans-serif">
<div style="text-align:center;max-width:440px">
<h2 style="font-weight:600">Can't reach the host</h2>
<p style="color:#8b8f98">__URL__</p>
<p style="color:#8b8f98;font-size:12px">Check: remote_host is running on the desktop, Tailscale is connected on both
machines, and the Windows Firewall rule for port 8080 exists.</p>
<button onclick="this.textContent='Checking...';pywebview.api.retry()" style="padding:8px 18px;background:#4f8cff;
color:#fff;border:0;border-radius:6px;cursor:pointer">Retry</button>
<p style="font-size:12px;color:#666;margin-top:18px">Edit remote_client_config.json to change the address.</p>
</div></body></html>"""


class Api:
    # Exposed to the page as window.pywebview.api.*  (no attributes, only methods: pywebview walks attributes)
    def get_clipboard(self):
        try:
            return pyperclip.paste()
        except Exception:
            return None

    def set_clipboard(self, text):
        try:
            pyperclip.copy(text if isinstance(text, str) else "")
            return True
        except Exception:
            return False

    def toggle_fullscreen(self):
        window.toggle_fullscreen()
        return True

    def retry(self):
        def _go():
            if reachable(cfg["url"]):
                window.load_url(cfg["url"])
            else:
                window.load_html(OFFLINE_HTML.replace("__URL__", cfg["url"]))
        threading.Thread(target=_go, daemon=True).start()
        return True


def main():
    global window, cfg
    cfg = load_cfg()
    if len(sys.argv) > 1:
        cfg["url"] = sys.argv[1]
    storage = Path(os.environ.get("LOCALAPPDATA", str(APP_DIR))) / "RemoteDesktopClient"
    storage.mkdir(parents=True, exist_ok=True)

    online = reachable(cfg["url"])
    kwargs = {"url": cfg["url"]} if online else {"html": OFFLINE_HTML.replace("__URL__", cfg["url"])}
    window = webview.create_window(
        "Remote Desktop", js_api=Api(), width=cfg["width"], height=cfg["height"],
        min_size=(640, 400), background_color="#000000", text_select=False, **kwargs)

    def on_start():
        if cfg.get("maximized"):
            try:
                window.maximize()
            except Exception:
                pass

    start_kw = {"private_mode": False, "storage_path": str(storage)}
    if sys.platform == "win32":
        start_kw["gui"] = "edgechromium"
    webview.start(on_start, **start_kw)


if __name__ == "__main__":
    main()
