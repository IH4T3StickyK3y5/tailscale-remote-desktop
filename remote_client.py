#!/usr/bin/env python3
"""
remote_client.py - small native client for remote_host.py (runs on the laptop).

Uses the Edge WebView2 runtime built into Windows 11 (no Electron, no browser bars).
  * hosts list linked to Tailscale: pick devices from your tailnet; IPs are looked up live, never stored
  * key capture like VMware: click the remote screen and Win, Alt+Tab, Ctrl+Esc... go to the remote PC.
    Left Ctrl + Left Alt releases.
  * connects through a tiny localhost proxy: 127.0.0.1 counts as a secure context, which is what lets the
    page use WebCodecs (hardware H.264 video) and the clipboard API over your plain-http tailnet link
  * native clipboard bridge so "Auto clip" works
  * remembers your login, built-in updater (GitHub releases)

pip install pywebview pyperclip
Needs rd_common.py next to it.  Config: %APPDATA%\\RemoteDesktopClient\\config.json
"""
from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path
from urllib.parse import urlparse

if sys.stdout is None or sys.stderr is None:  # PyInstaller --windowed
    _devnull = open(os.devnull, "w", encoding="utf-8")
    sys.stdout = sys.stdout or _devnull
    sys.stderr = sys.stderr or _devnull

from rd_common import (HOST_DATA, STOP_REQUEST, can_spawn_roles, host_already_running, load_app, new_token, save_app,  # noqa: E402
                       spawn_role, update_asset)
from rd_common import (FROZEN, GITHUB_REPO, IS_WIN, BackgroundQueue, LowLevelHook, UpdateError,  # noqa: E402
                       __version__, check_latest, cleanup_old_versions, code_from_hook, download_asset, launch,
                       mark_ready, own_window_is_foreground, self_test, swap_back, swap_in, tailscale_cli,
                       tailscale_peers, tailscale_resolve, tailscale_lookup_ip, wait_ready)


def _selftest(out: str) -> int:
    import pyperclip  # noqa: F401
    import webview  # noqa: F401
    Path(out).write_text(__version__, "utf-8")
    return 0


if __name__ == "__main__" and len(sys.argv) >= 3 and sys.argv[1] == "--selftest":
    sys.exit(_selftest(sys.argv[2]))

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
    "hosts": [],                 # {"name", "ts": tailscale device name, "port"} or {"name", "url"} (manual)
    "last": None,                # host key ("ts:<name>" or the manual url)
    "auto_connect": False,
    "update_check": True,
    "github_repo": "",
    "github_token": "",
    "width": 1600, "height": 940, "maximized": True,
}

window = None
cfg: dict = {}
_lock = threading.Lock()


# ------------------------------------------------------------------------------------------
# config
# ------------------------------------------------------------------------------------------
def host_key(h: dict) -> str:
    return f"ts:{h['ts'].lower()}" if h.get("ts") else h.get("url", "")


def load_cfg() -> dict:
    DATA.mkdir(parents=True, exist_ok=True)
    c = json.loads(json.dumps(DEFAULTS))
    if CFG_PATH.exists():
        try:
            c.update(json.loads(CFG_PATH.read_text("utf-8")))
        except Exception:
            pass
    legacy = HERE / "remote_client_config.json"  # v1.0.x kept a single URL next to the script
    if not CFG_PATH.exists() and legacy.exists():
        try:
            url = json.loads(legacy.read_text("utf-8")).get("url")
            if url:
                c["hosts"].append({"name": urlparse(url).hostname or url, "url": url})
        except Exception:
            pass
    migrate_ip_hosts(c)
    save_cfg(c)
    return c


def migrate_ip_hosts(c: dict) -> None:
    """v1.1 stored URLs with Tailscale IPs. If Tailscale knows the device, store its name instead."""
    for h in c["hosts"]:
        if h.get("ts") or not h.get("url"):
            continue
        u = urlparse(h["url"])
        node = tailscale_lookup_ip(u.hostname or "") if u.hostname else None
        if node:
            h.pop("url")
            h.update(ts=node["name"], port=u.port or 8080, name=h.get("name") or node["name"])
            if c.get("last") in (f"{u.scheme}://{u.netloc}", u.geturl()):
                c["last"] = host_key(h)
    if isinstance(c.get("last"), str) and c["last"] and not any(host_key(h) == c["last"] for h in c["hosts"]):
        c["last"] = None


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


def resolve_host(h: dict) -> str | None:
    """Host entry -> URL to open right now. Tailscale names are resolved live (falls back to MagicDNS)."""
    if h.get("url"):
        return h["url"]
    ip = tailscale_resolve(h["ts"]) or tailscale_resolve(h["ts"], max_age=0)
    return f"http://{ip or h['ts']}:{h.get('port', 8080)}"


def find_host(key: str) -> dict | None:
    return next((h for h in cfg["hosts"] if host_key(h) == key), None)


# ------------------------------------------------------------------------------------------
# localhost proxy (secure context -> WebCodecs H.264 + clipboard API)
# ------------------------------------------------------------------------------------------
class LocalProxy:
    """Plain TCP relay 127.0.0.1:<random> -> host:port. HTTP and the WebSocket both just pass through.
    The host still sees this PC's Tailscale IP (allowlist/devices work) and still requires the PIN."""

    def __init__(self):
        self.target: tuple[str, int] | None = None
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if IS_WIN:
            self.srv.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_EXCLUSIVEADDRUSE", 0xFFFFFFFB), 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(64)
        self.port = self.srv.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True, name="proxy").start()

    def url_for(self, url: str) -> str:
        u = urlparse(url)
        self.target = (u.hostname, u.port or 80)
        return f"http://127.0.0.1:{self.port}/"

    def _accept(self):
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(c,), daemon=True).start()

    def _handle(self, c: socket.socket):
        tgt = self.target
        try:
            up = socket.create_connection(tgt, timeout=6) if tgt else None
        except OSError:
            up = None
        if not up:
            c.close()
            return
        up.settimeout(None)
        for sk in (c, up):
            sk.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        t = threading.Thread(target=self._pump, args=(c, up), daemon=True)
        t.start()
        self._pump(up, c)
        t.join()
        for sk in (c, up):
            try:
                sk.close()
            except OSError:
                pass

    @staticmethod
    def _pump(src: socket.socket, dst: socket.socket):
        try:
            while True:
                data = src.recv(1 << 16)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


PROXY: LocalProxy | None = None


def open_url(url: str) -> str:
    """Load url in the window via the localhost proxy (falls back to direct if the proxy is unavailable)."""
    target = PROXY.url_for(url) if PROXY else url
    window.load_url(target)
    return target


# ------------------------------------------------------------------------------------------
# key capture (VMware-style)
# ------------------------------------------------------------------------------------------
class KeyCapture:
    """While captured and our window is in front, a low-level hook swallows every key (Win, Alt+Tab,
    Ctrl+Esc...) and forwards it to the page, which sends it to the host. Left Ctrl + Left Alt releases.
    Ctrl+Alt+Del can't be captured: Windows reserves it."""

    def __init__(self):
        self.captured = False
        self.phys: set[int] = set()
        self.fwd = BackgroundQueue(self._deliver)
        self.hook = LowLevelHook(keyboard=True, mouse=False, callback=self._cb) if IS_WIN else None
        self.ok = bool(self.hook and self.hook.start())

    def set(self, on: bool):
        on = bool(on) and self.ok
        if on == self.captured:
            return
        self.captured = on
        self.phys.clear()
        self._js(f"window.rdCaptureChanged && rdCaptureChanged({'true' if on else 'false'})")

    def _cb(self, kind, msg, info):
        if not self.captured or info["injected"]:
            return False
        if not own_window_is_foreground():  # clicked away -> drop capture, let keys through
            self.captured = False
            self.fwd.put(("js", "window.rdCaptureChanged && rdCaptureChanged(false)"))
            return False
        down = msg in (0x0100, 0x0104)  # WM_KEYDOWN, WM_SYSKEYDOWN
        vk = info["vk"]
        if down:
            self.phys.add(vk)
        else:
            self.phys.discard(vk)
        if down and {0xA2, 0xA4} <= self.phys:  # Left Ctrl + Left Alt (AltGr = RAlt, so it doesn't trigger)
            self.captured = False
            self.phys.clear()
            self.fwd.put(("js", "window.rdCaptureChanged && rdCaptureChanged(false)"))
            return True
        code = code_from_hook(vk, info["scan"], info["extended"])
        if code:
            self.fwd.put(("key", code, down))
        return True  # swallow: the laptop never sees it

    def _deliver(self, batch):
        keys = [[b[1], b[2]] for b in batch if b[0] == "key"]
        if keys:
            self._js(f"window.rdKeys && rdKeys({json.dumps(keys)})")
        for b in batch:
            if b[0] == "js":
                self._js(b[1])

    @staticmethod
    def _js(code: str):
        try:
            if window:
                window.evaluate_js(code)
        except Exception:
            pass


CAPTURE: KeyCapture | None = None


# ------------------------------------------------------------------------------------------
# updates
# ------------------------------------------------------------------------------------------
def update_settings():
    return (cfg.get("github_repo") or GITHUB_REPO), (cfg.get("github_token") or None)


def _report(text: str):
    """Live progress line on the Hosts screen."""
    try:
        if window:
            window.evaluate_js(f"window.rdUpdProgress && rdUpdProgress({json.dumps(text)})")
    except Exception:
        pass


def install_update(info: dict, token) -> dict:
    """Download, verify, self-test, swap, start the new version and wait for it; roll back on failure."""
    if not FROZEN:
        webbrowser.open(info["url"])
        return {"ok": False, "error": "Running from source: opened the release page instead."}
    exe = Path(sys.executable)
    new = exe.with_name(exe.stem + ".new" + exe.suffix)
    last = {"pct": -1}

    def progress(frac):
        pct = int(frac * 100)
        if pct // 5 != last["pct"] // 5:
            last["pct"] = pct
            _report(f"Downloading v{info['version']}... {pct}%")
    try:
        _report("Connecting to GitHub...")
        download_asset(info, update_asset(info, "client"), new, token, progress=progress)
        _report("Download verified (SHA-256). Testing the new version...")
        self_test(new, info["version"])
    except (UpdateError, OSError) as e:
        new.unlink(missing_ok=True)
        return {"ok": False, "error": f"Update cancelled, nothing was changed: {e}"}
    backup = None
    try:
        _report("Installing (keeping a backup)...")
        backup = swap_in(exe, new)
        _report(f"Starting v{info['version']}...")
        handshake = new_token()
        proc = launch(exe, ["--client", "--post-update", handshake])
        if wait_ready(DATA, proc, info["version"], token=handshake):
            threading.Timer(0.3, lambda: os._exit(0)).start()
            return {"ok": True}
        try:
            proc.kill()
        except Exception:
            pass
        _report(f"The new version didn't start (exit code {proc.poll()}). Rolling back...")
        time.sleep(1)
        swap_back(exe, backup)
        return {"ok": False, "error": "The new version didn't start properly, so it was rolled back."}
    except Exception as e:
        if backup is not None:
            try:
                swap_back(exe, backup)
            except OSError:
                pass
        return {"ok": False, "error": f"Update failed and was rolled back: {e}"}


# ------------------------------------------------------------------------------------------
# JS API
# ------------------------------------------------------------------------------------------
def host_running() -> bool:
    return host_already_running()


def wait_port(up: bool, timeout: float) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        if host_running() == up:
            return True
        time.sleep(0.5)
    return False


class Api:
    """Exposed to every page in the window as window.pywebview.api.* (methods only, no attributes)."""

    # --- host list -----------------------------------------------------------------------
    def get_state(self):
        hosts = [{"key": host_key(h), "name": h.get("name") or h.get("ts") or h.get("url"),
                  "detail": (f"Tailscale: {h['ts']}" if h.get("ts") else h.get("url")), "ts": bool(h.get("ts"))}
                 for h in cfg["hosts"]]
        return {"hosts": hosts, "last": cfg.get("last"), "auto": bool(cfg.get("auto_connect")),
                "version": __version__, "tailscale": bool(tailscale_cli()), "frozen": FROZEN}

    def ping(self, key):
        h = find_host(key)
        url = resolve_host(h) if h else None
        return bool(url) and reachable(url)

    def ts_devices(self):
        peers = tailscale_peers(max_age=0)
        known = {h["ts"].lower() for h in cfg["hosts"] if h.get("ts")}
        return [{"name": p["name"], "online": p["online"], "os": p["os"], "added": p["name"].lower() in known}
                for p in peers]

    def ts_probe(self, name, port=8080):
        ip = tailscale_resolve(name)
        return bool(ip) and reachable(f"http://{ip}:{int(port)}", timeout=1.5)

    def add_ts_host(self, name, port=8080):
        if not any(h.get("ts", "").lower() == name.lower() for h in cfg["hosts"]):
            cfg["hosts"].append({"name": name, "ts": name, "port": int(port or 8080)})
            save_cfg()
        return True

    def add_host(self, name, url):
        url = normalise_url(url)
        if not url:
            return {"ok": False, "error": "Enter an address like my-pc:8080 or 100.x.y.z:8080"}
        node = tailscale_lookup_ip(urlparse(url).hostname or "")
        if node:  # typed a Tailscale IP: store the device name instead
            self.add_ts_host(node["name"], urlparse(url).port or 8080)
            return {"ok": True}
        name = (name or "").strip() or urlparse(url).hostname
        cfg["hosts"] = [h for h in cfg["hosts"] if h.get("url") != url] + [{"name": name, "url": url}]
        save_cfg()
        return {"ok": True}

    def remove_host(self, key):
        cfg["hosts"] = [h for h in cfg["hosts"] if host_key(h) != key]
        if cfg.get("last") == key:
            cfg["last"] = None
        save_cfg()
        return True

    def set_auto(self, on):
        cfg["auto_connect"] = bool(on)
        save_cfg()
        return True

    def connect(self, key):
        h = find_host(key)
        if not h:
            return {"ok": False, "error": "Unknown host."}
        url = resolve_host(h)
        if not url or not reachable(url, timeout=3):
            why = ("Is the host app running, and is Tailscale connected on both PCs?" if h.get("ts")
                   else "Is the host app running?")
            return {"ok": False, "error": f"Can't reach {h.get('name')}. {why}"}
        cfg["last"] = key
        save_cfg()
        window.set_title(f"Remote Desktop: {h.get('name')}")
        open_url(url)
        return {"ok": True}

    def show_launcher(self):
        if CAPTURE:
            CAPTURE.set(False)
        window.set_title("Remote Desktop")
        window.load_html(LAUNCHER_HTML)
        return True

    # --- this PC as a host (combined app) ---------------------------------------------------
    def host_state(self):
        return {"available": can_spawn_roles() and IS_WIN, "running": host_running()}

    def set_hosting(self, on):
        """Start/stop the tray host on THIS PC. Remembered for next launch of RemoteDesktop.exe."""
        app = load_app()
        app["host_enabled"] = bool(on)
        save_app(app)
        if on and not host_running():
            try:
                spawn_role("host")
            except OSError as e:
                return {"ok": False, "error": str(e), "running": False}
            ok = wait_port(True, 25)
            return {"ok": ok, "running": ok, "error": None if ok else "The host didn't start. Check its log."}
        if not on and host_running():
            HOST_DATA.mkdir(parents=True, exist_ok=True)
            (HOST_DATA / STOP_REQUEST).write_text("stop", "utf-8")
            ok = wait_port(False, 15)
            return {"ok": ok, "running": not ok, "error": None if ok else "The host didn't stop. Use its tray icon > Quit."}
        return {"ok": True, "running": host_running()}

    # --- updates -------------------------------------------------------------------------
    def check_update(self):
        repo, token = update_settings()
        try:
            info = check_latest(repo, token)
        except UpdateError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "newer": info["newer"], "version": info["version"], "current": __version__,
                "url": info["url"], "frozen": FROZEN}

    def install_update(self):
        repo, token = update_settings()
        try:
            info = check_latest(repo, token)
        except UpdateError as e:
            return {"ok": False, "error": str(e)}
        if not info["newer"]:
            return {"ok": False, "error": "Already up to date."}
        return install_update(info, token)

    # --- used by the remote page ---------------------------------------------------------
    def set_capture(self, on):
        if CAPTURE:
            CAPTURE.set(on)
        return bool(CAPTURE and CAPTURE.captured)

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
.wrap{max-width:600px;margin:0 auto;padding:40px 24px 60px}
.top{display:flex;align-items:flex-end;gap:12px;margin-bottom:22px}
h1{font-size:20px;font-weight:600;margin:0}.sub{color:#8b8f98;font-size:12px;margin-top:4px}
h2{font-size:12px;font-weight:600;color:#8b8f98;text-transform:uppercase;letter-spacing:.06em;margin:26px 0 8px}
.row{display:flex;align-items:center;gap:12px;background:#17191e;border:1px solid #262930;border-radius:8px;padding:11px 14px;margin-bottom:8px}
.row:hover{border-color:#3a3f49}
.dot{width:10px;height:10px;border-radius:50%;background:#555;flex:none}.dot.up{background:#3c6}.dot.down{background:#c44}
.meta{flex:1;min-width:0}.name{font-weight:600}.detail{color:#8b8f98;font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tag{color:#777;font-weight:400;font-size:11px;margin-left:6px}
button{font:inherit;border:0;border-radius:6px;padding:7px 14px;cursor:pointer;background:#2f5fd0;color:#fff;white-space:nowrap}
button:hover{background:#3b6be0}button.ghost{background:#22252b;color:#ddd}button.ghost:hover{background:#2c3038}
button.x{background:transparent;color:#777;padding:6px 8px}button.x:hover{color:#f66;background:#2a1c1c}
button:disabled{opacity:.55;cursor:default}
.msg{font-size:12px;margin:6px 2px 0;min-height:16px}.err{color:#ff7b7b}.ok{color:#7bd88f}
.add{display:flex;gap:8px}
input[type=text]{flex:1;min-width:0;background:#0e0f12;color:#fff;border:1px solid #30333a;border-radius:6px;padding:8px 10px;font:inherit;outline:none}
input[type=text]:focus{border-color:#4f8cff}
label.chk{display:flex;gap:8px;align-items:center;color:#9aa0aa;font-size:13px;margin-top:18px;cursor:pointer}
.empty{color:#777;padding:10px 2px}
.foot{display:flex;align-items:center;gap:10px;margin-top:28px;color:#666;font-size:12px}
.hint{color:#666;font-size:12px;margin-top:6px}
</style></head><body><div class="wrap">
<div class="top"><div style="flex:1"><h1>Remote Desktop</h1><div class="sub">Pick a host to connect to.</div></div>
<button class="ghost" id="tsb">Find on Tailscale</button></div>
<div id="list"></div><div class="msg err" id="err"></div>
<div id="tsbox" style="display:none"><h2>Devices on your Tailscale network</h2><div id="tslist"></div>
<div class="hint">Green = the host app is running on it (port 8080). Hosts are saved by device name, so a changed IP doesn't matter.</div></div>
<h2>Add manually</h2>
<div class="add"><input type="text" id="name" placeholder="Name (optional)" style="flex:0.6">
<input type="text" id="url" placeholder="device-name:8080 or IP:8080"><button id="addb">Add</button></div>
<label class="chk"><input type="checkbox" id="auto"> Connect to the last host automatically when the app opens</label>
<div id="hostbox" style="display:none"><h2>This PC</h2>
<div class="row"><span class="dot" id="hdot"></span><div class="meta"><div class="name">Let my other devices connect to this PC</div>
<div class="detail" id="hdetail">Runs in the tray. Turn on for your gaming PC, leave off on a laptop you only connect from.</div></div>
<button class="ghost" id="hbtn">...</button></div></div>
<div class="foot"><span id="ver"></span><button class="ghost" id="upd">Check for updates</button><span id="updmsg" class="msg"></span></div>
</div>
<script>
'use strict';
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let api = null, state = null;
async function render() {
  state = await api.get_state();
  $('auto').checked = state.auto; $('ver').textContent = 'v' + state.version;
  if (!state.tailscale) { $('tsb').disabled = true; $('tsb').title = 'Tailscale CLI not found'; }
  const list = $('list'); list.innerHTML = '';
  if (!state.hosts.length) list.innerHTML = '<div class="empty">No hosts yet. Use <b>Find on Tailscale</b> or add one below.</div>';
  state.hosts.forEach((h) => {
    const row = document.createElement('div'); row.className = 'row';
    row.innerHTML = `<span class="dot"></span><div class="meta"><div class="name">${esc(h.name)}${h.key === state.last ? '<span class="tag">last used</span>' : ''}</div>
      <div class="detail">${esc(h.detail)}</div></div><button class="go">Connect</button><button class="x" title="Remove">&#10005;</button>`;
    row.querySelector('.go').onclick = async (e) => {
      e.target.disabled = true; e.target.textContent = 'Connecting...'; $('err').textContent = '';
      const r = await api.connect(h.key);
      if (!r.ok) { $('err').textContent = r.error; e.target.disabled = false; e.target.textContent = 'Connect'; }
    };
    row.querySelector('.x').onclick = async () => { await api.remove_host(h.key); render(); };
    row.ondblclick = (e) => { if (e.target.tagName !== 'BUTTON') row.querySelector('.go').click(); };
    list.appendChild(row);
    api.ping(h.key).then((up) => { row.querySelector('.dot').classList.add(up ? 'up' : 'down'); });
  });
}
async function findTs() {
  $('tsbox').style.display = 'block'; const box = $('tslist');
  box.innerHTML = '<div class="empty">Asking Tailscale...</div>';
  const devs = await api.ts_devices();
  box.innerHTML = devs.length ? '' : '<div class="empty">No other devices found. Is Tailscale signed in?</div>';
  devs.forEach((d) => {
    const row = document.createElement('div'); row.className = 'row';
    row.innerHTML = `<span class="dot"></span><div class="meta"><div class="name">${esc(d.name)}</div>
      <div class="detail">${d.online ? 'online' : 'offline'}${d.os ? ' &middot; ' + esc(d.os) : ''}</div></div>
      <button class="${d.added ? 'ghost' : ''}" ${d.added ? 'disabled' : ''}>${d.added ? 'Added' : 'Add'}</button>`;
    row.querySelector('button').onclick = async (e) => { await api.add_ts_host(d.name, 8080); e.target.textContent = 'Added'; e.target.disabled = true; render(); };
    box.appendChild(row);
    if (d.online) api.ts_probe(d.name, 8080).then((up) => row.querySelector('.dot').classList.add(up ? 'up' : 'down'));
    else row.querySelector('.dot').classList.add('down');
  });
}
async function add() {
  const r = await api.add_host($('name').value, $('url').value);
  if (!r.ok) { $('err').textContent = r.error; return; }
  $('name').value = ''; $('url').value = ''; $('err').textContent = ''; render();
}
window.rdUpdProgress = (t) => { const m = $('updmsg'); m.className = 'msg'; m.textContent = t; };
async function checkUpdate() {
  const m = $('updmsg'), b = $('upd'); m.className = 'msg'; m.textContent = 'Checking...'; b.disabled = true;
  const r = await api.check_update(); b.disabled = false;
  if (!r.ok) { m.className = 'msg err'; m.textContent = r.error; return; }
  if (!r.newer) { m.className = 'msg ok'; m.textContent = `Up to date (v${r.current})`; return; }
  m.className = 'msg'; m.innerHTML = `v${esc(r.version)} available. `;
  const go = document.createElement('button'); go.textContent = r.frozen ? 'Update now' : 'Open release page'; m.appendChild(go);
  go.onclick = async () => {
    go.disabled = true; $('upd').disabled = true; rdUpdProgress('Starting update...');
    const res = await api.install_update();
    if (res.ok) { m.className = 'msg ok'; m.textContent = 'Updated, restarting...'; }
    else { m.className = 'msg err'; m.textContent = res.error; }
  };
}
$('addb').onclick = add;
$('url').addEventListener('keydown', (e) => { if (e.key === 'Enter') add(); });
$('auto').onchange = (e) => api.set_auto(e.target.checked);
$('tsb').onclick = findTs;
$('upd').onclick = checkUpdate;
async function hostUi() {
  const h = await api.host_state();
  if (!h.available) return;
  $('hostbox').style.display = 'block';
  $('hdot').className = 'dot ' + (h.running ? 'up' : 'down');
  $('hbtn').textContent = h.running ? 'Turn off' : 'Turn on';
  $('hbtn').disabled = false;
  $('hbtn').onclick = async () => {
    $('hbtn').disabled = true; $('hbtn').textContent = h.running ? 'Stopping...' : 'Starting...';
    const r = await api.set_hosting(!h.running);
    if (!r.ok) $('err').textContent = r.error;
    hostUi();
  };
}
async function boot() {
  api = window.pywebview.api; await render(); hostUi();
  if (!state.hosts.length && state.tailscale) findTs();
}
if (window.pywebview && window.pywebview.api && window.pywebview.api.get_state) boot();
else window.addEventListener('pywebviewready', boot);
</script></body></html>"""


def main(argv: list[str] | None = None):
    global window, cfg, CAPTURE, PROXY
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) >= 2 and argv[0] == "--selftest":
        return _selftest(argv[1])
    argv = [a for a in argv if a != "--client"]
    post_update, handshake = False, None
    if "--post-update" in argv:
        i = argv.index("--post-update")
        post_update = True
        if i + 1 < len(argv) and "://" not in argv[i + 1] and ":" not in argv[i + 1]:
            handshake = argv.pop(i + 1)  # token from a v1.4+ updater
        argv.pop(i)
    cfg = load_cfg()
    WEB_STORAGE.mkdir(parents=True, exist_ok=True)
    try:
        PROXY = LocalProxy()
    except OSError:
        PROXY = None  # very unlikely; the app still works, just without H.264

    direct = None
    if argv:
        u = normalise_url(argv[0])
        if u:
            direct = {"name": urlparse(u).hostname, "url": u}

    window = webview.create_window(
        "Remote Desktop", html=LAUNCHER_HTML, js_api=Api(), width=cfg["width"], height=cfg["height"],
        min_size=(640, 420), background_color="#0e0f12", text_select=False)

    def on_start():
        global CAPTURE
        CAPTURE = KeyCapture()
        if cfg.get("maximized"):
            try:
                window.maximize()
            except Exception:
                pass
        if post_update:
            mark_ready(DATA, handshake)
        if FROZEN:
            threading.Thread(target=cleanup_old_versions, args=(Path(sys.executable),), daemon=True).start()
        if direct and reachable(direct["url"]):
            open_url(direct["url"])
            return
        if cfg.get("auto_connect") and cfg.get("last"):
            Api().connect(cfg["last"])

    start_kw = {"private_mode": False, "storage_path": str(WEB_STORAGE)}
    if sys.platform == "win32":
        start_kw["gui"] = "edgechromium"
    webview.start(on_start, **start_kw)


if __name__ == "__main__":
    main()
