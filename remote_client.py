#!/usr/bin/env python3
"""
remote_client.py - small native client for remote_host.py (runs on laptop).

Uses the Edge WebView2 runtime built into Windows 11, so no Electron and no browser bars.
  * host list: saved hosts with online dots, add/remove, optional auto-connect to the last one
  * native clipboard bridge so "Auto clip" works (Ctrl+V pushes your clipboard, Ctrl+C pulls it back)
  * Ctrl+W / Ctrl+T / Ctrl+N go to the remote PC instead of closing anything
  * remembers your login (cookies in %LOCALAPPDATA%\\RemoteDesktopClient)

pip install pywebview pyperclip
Run:  pythonw remote_client.py            (or RemoteClient.bat, or the built RemoteClient.exe)
      pythonw remote_client.py http://PC-TAILSCALE-IP:8080     (connect straight to a URL)
Config: %APPDATA%\\RemoteDesktopClient\\config.json
"""
from __future__ import annotations

import json
import os
import socket
import sys
import threading
from pathlib import Path
from urllib.parse import urlparse

__version__ = "1.1.0"
FROZEN = bool(getattr(sys, "frozen", False))
if sys.stdout is None or sys.stderr is None:  # PyInstaller --windowed
    _devnull = open(os.devnull, "w", encoding="utf-8")
    sys.stdout = sys.stdout or _devnull
    sys.stderr = sys.stderr or _devnull

try:
    import pyperclip
    import webview
except ImportError as e:  # pragma: no cover
    print(f"Missing dependency: {e.name}\nRun: pip install pywebview pyperclip")
    sys.exit(1)

HERE = Path(sys.executable if FROZEN else __file__).resolve().parent
DATA = Path(os.environ.get("APPDATA") or str(HERE)) / "RemoteDesktopClient"
CFG_PATH = DATA / "config.json"
WEB_STORAGE = Path(os.environ.get("LOCALAPPDATA") or str(DATA)) / "RemoteDesktopClient"
DEFAULTS = {
    "hosts": [{"name": "gaming-pc", "url": "http://PC-TAILSCALE-IP:8080"}],
    "last": None,
    "auto_connect": False,
    "width": 1600, "height": 940, "maximized": True,
}

window = None
cfg: dict = {}
_lock = threading.Lock()


# ------------------------------------------------------------------------------------------
def load_cfg() -> dict:
    DATA.mkdir(parents=True, exist_ok=True)
    c = json.loads(json.dumps(DEFAULTS))
    if CFG_PATH.exists():
        try:
            c.update(json.loads(CFG_PATH.read_text("utf-8")))
        except Exception:
            pass
    else:
        legacy = HERE / "remote_client_config.json"  # v1.0.x kept a single URL next to the script
        if legacy.exists():
            try:
                url = json.loads(legacy.read_text("utf-8")).get("url")
                if url and not any(h["url"] == url for h in c["hosts"]):
                    c["hosts"].insert(0, {"name": urlparse(url).hostname or url, "url": url})
            except Exception:
                pass
        save_cfg(c)
    return c


def save_cfg(c: dict | None = None) -> None:
    with _lock:
        CFG_PATH.write_text(json.dumps(c or cfg, indent=2), "utf-8")


def normalise_url(url: str) -> str | None:
    url = (url or "").strip().rstrip("/")
    if not url:
        return None
    if "://" not in url:
        url = "http://" + url
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        return None
    if u.port is None and u.scheme == "http":
        url += ":8080"
    return url


def reachable(url: str, timeout: float = 2.0) -> bool:
    u = urlparse(url)
    try:
        with socket.create_connection((u.hostname, u.port or (443 if u.scheme == "https" else 80)), timeout=timeout):
            return True
    except (OSError, ValueError):
        return False


def host_name(url: str) -> str:
    return next((h["name"] for h in cfg["hosts"] if h["url"] == url), urlparse(url).hostname or url)


# ------------------------------------------------------------------------------------------
class Api:
    """Exposed to every page in the window as window.pywebview.api.* (methods only, no attributes)."""

    # host list
    def get_state(self):
        return {"hosts": cfg["hosts"], "last": cfg.get("last"), "auto": bool(cfg.get("auto_connect")),
                "version": __version__}

    def ping(self, url):
        return reachable(url)

    def add_host(self, name, url):
        url = normalise_url(url)
        if not url:
            return {"ok": False, "error": "Enter an address like PC-TAILSCALE-IP:8080"}
        name = (name or "").strip() or urlparse(url).hostname
        cfg["hosts"] = [h for h in cfg["hosts"] if h["url"] != url] + [{"name": name, "url": url}]
        save_cfg()
        return {"ok": True}

    def remove_host(self, url):
        cfg["hosts"] = [h for h in cfg["hosts"] if h["url"] != url]
        if cfg.get("last") == url:
            cfg["last"] = None
        save_cfg()
        return True

    def set_auto(self, on):
        cfg["auto_connect"] = bool(on)
        save_cfg()
        return True

    def connect(self, url):
        if not reachable(url, timeout=3):
            return {"ok": False, "error": "Can't reach it. Is the host running, and is Tailscale connected on both PCs?"}
        cfg["last"] = url
        save_cfg()
        window.set_title(f"Remote Desktop: {host_name(url)}")
        window.load_url(url)
        return {"ok": True}

    def show_launcher(self):
        window.set_title("Remote Desktop")
        window.load_html(LAUNCHER_HTML)
        return True

    # used by the remote page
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


LAUNCHER_HTML = r"""<!doctype html><html><head><meta charset="utf-8"><title>Remote Desktop</title>
<style>
html,body{margin:0;height:100%;background:#0e0f12;color:#e6e6e6;font:14px 'Segoe UI',system-ui,sans-serif}
.wrap{max-width:560px;margin:0 auto;padding:48px 24px}
h1{font-size:20px;font-weight:600;margin:0 0 4px}.sub{color:#8b8f98;font-size:12px;margin-bottom:24px}
.host{display:flex;align-items:center;gap:12px;background:#17191e;border:1px solid #262930;border-radius:8px;padding:12px 14px;margin-bottom:8px}
.host:hover{border-color:#3a3f49}
.dot{width:10px;height:10px;border-radius:50%;background:#555;flex:none}.dot.up{background:#3c6}.dot.down{background:#c44}
.meta{flex:1;min-width:0}.name{font-weight:600}.url{color:#8b8f98;font-size:12px;overflow:hidden;text-overflow:ellipsis}
button{font:inherit;border:0;border-radius:6px;padding:7px 14px;cursor:pointer;background:#2f5fd0;color:#fff}
button:hover{background:#3b6be0}button.x{background:transparent;color:#777;padding:6px 8px}button.x:hover{color:#f66;background:#2a1c1c}
button:disabled{opacity:.6;cursor:default}
.err{color:#ff7b7b;font-size:12px;margin:4px 2px 0;min-height:16px}
.add{display:flex;gap:8px;margin-top:22px}
input[type=text]{flex:1;min-width:0;background:#0e0f12;color:#fff;border:1px solid #30333a;border-radius:6px;padding:8px 10px;font:inherit;outline:none}
input[type=text]:focus{border-color:#4f8cff}
label.chk{display:flex;gap:8px;align-items:center;color:#9aa0aa;font-size:13px;margin-top:18px;cursor:pointer}
.empty{color:#777;padding:18px 0}
.ver{position:fixed;bottom:10px;right:14px;color:#444;font-size:11px}
</style></head><body><div class="wrap">
<h1>Remote Desktop</h1><div class="sub">Pick a host to connect to.</div>
<div id="list"></div><div class="err" id="err"></div>
<div class="add"><input type="text" id="name" placeholder="Name (optional)" style="flex:0.6">
<input type="text" id="url" placeholder="PC-TAILSCALE-IP:8080"><button id="addb">Add</button></div>
<label class="chk"><input type="checkbox" id="auto"> Connect to the last host automatically when the app opens</label>
</div><div class="ver" id="ver"></div>
<script>
'use strict';
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let api = null;
async function render() {
  const s = await api.get_state();
  $('auto').checked = s.auto; $('ver').textContent = 'v' + s.version;
  const list = $('list'); list.innerHTML = '';
  if (!s.hosts.length) list.innerHTML = '<div class="empty">No hosts yet. Add one below.</div>';
  s.hosts.forEach((h) => {
    const row = document.createElement('div'); row.className = 'host';
    row.innerHTML = `<span class="dot"></span><div class="meta"><div class="name">${esc(h.name)}${h.url === s.last ? ' <span style="color:#666;font-weight:400;font-size:11px">last used</span>' : ''}</div>
      <div class="url">${esc(h.url)}</div></div><button class="go">Connect</button><button class="x" title="Remove">&#10005;</button>`;
    row.querySelector('.go').onclick = async (e) => {
      e.target.disabled = true; e.target.textContent = 'Connecting...'; $('err').textContent = '';
      const r = await api.connect(h.url);
      if (!r.ok) { $('err').textContent = r.error; e.target.disabled = false; e.target.textContent = 'Connect'; }
    };
    row.querySelector('.x').onclick = async () => { await api.remove_host(h.url); render(); };
    row.ondblclick = (e) => { if (e.target.tagName !== 'BUTTON') row.querySelector('.go').click(); };
    list.appendChild(row);
    api.ping(h.url).then((up) => { row.querySelector('.dot').classList.add(up ? 'up' : 'down'); });
  });
}
async function add() {
  const r = await api.add_host($('name').value, $('url').value);
  if (!r.ok) { $('err').textContent = r.error; return; }
  $('name').value = ''; $('url').value = ''; $('err').textContent = ''; render();
}
$('addb').onclick = add;
$('url').addEventListener('keydown', (e) => { if (e.key === 'Enter') add(); });
$('auto').onchange = (e) => api.set_auto(e.target.checked);
function boot() { api = window.pywebview.api; render(); }
if (window.pywebview && window.pywebview.api && window.pywebview.api.get_state) boot();
else window.addEventListener('pywebviewready', boot);
</script></body></html>"""


def main():
    global window, cfg
    cfg = load_cfg()
    WEB_STORAGE.mkdir(parents=True, exist_ok=True)

    direct = normalise_url(sys.argv[1]) if len(sys.argv) > 1 else None
    window = webview.create_window(
        "Remote Desktop", html=LAUNCHER_HTML, js_api=Api(), width=cfg["width"], height=cfg["height"],
        min_size=(640, 420), background_color="#0e0f12", text_select=False)

    def on_start():
        if cfg.get("maximized"):
            try:
                window.maximize()
            except Exception:
                pass
        target = direct or (cfg.get("last") if cfg.get("auto_connect") else None)
        if target and reachable(target):
            Api().connect(target)

    start_kw = {"private_mode": False, "storage_path": str(WEB_STORAGE)}
    if sys.platform == "win32":
        start_kw["gui"] = "edgechromium"
    webview.start(on_start, **start_kw)


if __name__ == "__main__":
    main()
