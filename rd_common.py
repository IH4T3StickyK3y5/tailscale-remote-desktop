"""
rd_common.py - code shared by remote_host.py and remote_client.py.

  * version + key map (JS KeyboardEvent.code <-> set-1 scancodes)
  * Tailscale discovery (via the tailscale CLI: no IPs hard-coded anywhere)
  * Win32 low-level keyboard/mouse hooks (local-input priority on the host, key capture on the client)
  * GitHub-release updater: check, download, SHA-256 verify, self-test, swap, relaunch, roll back
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import queue
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

__version__ = "1.5.0"
GITHUB_REPO = "IH4T3StickyK3y5/tailscale-remote-desktop"
IS_WIN = sys.platform == "win32"
FROZEN = bool(getattr(sys, "frozen", False))
_NO_WINDOW = 0x08000000 if IS_WIN else 0  # CREATE_NO_WINDOW


# =========================================================================================
# Key map
# =========================================================================================
SCANCODES = {
    "Escape": (0x01, 0), "Minus": (0x0C, 0), "Equal": (0x0D, 0), "Backspace": (0x0E, 0), "Tab": (0x0F, 0),
    "BracketLeft": (0x1A, 0), "BracketRight": (0x1B, 0), "Enter": (0x1C, 0), "ControlLeft": (0x1D, 0),
    "Semicolon": (0x27, 0), "Quote": (0x28, 0), "Backquote": (0x29, 0), "ShiftLeft": (0x2A, 0),
    "Backslash": (0x2B, 0), "Comma": (0x33, 0), "Period": (0x34, 0), "Slash": (0x35, 0),
    "ShiftRight": (0x36, 0), "NumpadMultiply": (0x37, 0), "AltLeft": (0x38, 0), "Space": (0x39, 0),
    "CapsLock": (0x3A, 0), "NumLock": (0x45, 0), "ScrollLock": (0x46, 0),
    "Numpad7": (0x47, 0), "Numpad8": (0x48, 0), "Numpad9": (0x49, 0), "NumpadSubtract": (0x4A, 0),
    "Numpad4": (0x4B, 0), "Numpad5": (0x4C, 0), "Numpad6": (0x4D, 0), "NumpadAdd": (0x4E, 0),
    "Numpad1": (0x4F, 0), "Numpad2": (0x50, 0), "Numpad3": (0x51, 0), "Numpad0": (0x52, 0),
    "NumpadDecimal": (0x53, 0), "IntlBackslash": (0x56, 0), "F11": (0x57, 0), "F12": (0x58, 0),
    "NumpadEnter": (0x1C, 1), "ControlRight": (0x1D, 1), "NumpadDivide": (0x35, 1), "PrintScreen": (0x37, 1),
    "AltRight": (0x38, 1), "Home": (0x47, 1), "ArrowUp": (0x48, 1), "PageUp": (0x49, 1),
    "ArrowLeft": (0x4B, 1), "ArrowRight": (0x4D, 1), "End": (0x4F, 1), "ArrowDown": (0x50, 1),
    "PageDown": (0x51, 1), "Insert": (0x52, 1), "Delete": (0x53, 1),
    "MetaLeft": (0x5B, 1), "MetaRight": (0x5C, 1), "ContextMenu": (0x5D, 1),
}
for _i, _c in enumerate("1234567890"):
    SCANCODES[f"Digit{_c}"] = (0x02 + _i, 0)
for _row, _start in (("QWERTYUIOP", 0x10), ("ASDFGHJKL", 0x1E), ("ZXCVBNM", 0x2C)):
    for _i, _c in enumerate(_row):
        SCANCODES[f"Key{_c}"] = (_start + _i, 0)
for _i in range(10):
    SCANCODES[f"F{_i + 1}"] = (0x3B + _i, 0)

VK_FALLBACK = {
    "Pause": 0x13, "AudioVolumeMute": 0xAD, "AudioVolumeDown": 0xAE, "AudioVolumeUp": 0xAF,
    "MediaTrackNext": 0xB0, "MediaTrackPrevious": 0xB1, "MediaStop": 0xB2, "MediaPlayPause": 0xB3,
}
for _i in range(13, 25):
    VK_FALLBACK[f"F{_i}"] = 0x70 + _i - 1

_SC_TO_CODE = {v: k for k, v in SCANCODES.items()}
_VK_TO_CODE = {v: k for k, v in VK_FALLBACK.items()}
# low-level hooks report these by VK more reliably than by scancode
_VK_OVERRIDE = {0x13: "Pause", 0x90: "NumLock", 0x2C: "PrintScreen", 0x5B: "MetaLeft", 0x5C: "MetaRight",
                0x5D: "ContextMenu", 0xA2: "ControlLeft", 0xA3: "ControlRight", 0xA4: "AltLeft",
                0xA5: "AltRight", 0xA0: "ShiftLeft", 0xA1: "ShiftRight"}


def code_from_hook(vk: int, scan: int, extended: bool) -> str | None:
    """Low-level hook key -> JS KeyboardEvent.code (what the host expects)."""
    if vk in _VK_OVERRIDE:
        return _VK_OVERRIDE[vk]
    if vk in _VK_TO_CODE:
        return _VK_TO_CODE[vk]
    return _SC_TO_CODE.get((scan & 0xFF, 1 if extended else 0))


# =========================================================================================
# Tailscale
# =========================================================================================
_TS_CACHE: dict = {"t": 0.0, "data": None}
_TS_LOCK = threading.Lock()


def tailscale_cli() -> str | None:
    p = shutil.which("tailscale")
    if p:
        return p
    for cand in (r"C:\Program Files\Tailscale\tailscale.exe", r"C:\Program Files (x86)\Tailscale\tailscale.exe"):
        if os.path.exists(cand):
            return cand
    return None


def tailscale_status(max_age: float = 15.0) -> dict | None:
    """Parsed `tailscale status --json`, cached. None if Tailscale isn't installed/running."""
    with _TS_LOCK:
        if _TS_CACHE["data"] is not None and time.time() - _TS_CACHE["t"] < max_age:
            return _TS_CACHE["data"]
        cli = tailscale_cli()
        data = None
        if cli:
            try:
                r = subprocess.run([cli, "status", "--json"], capture_output=True, timeout=6,
                                   creationflags=_NO_WINDOW)
                if r.returncode == 0:
                    data = json.loads(r.stdout.decode("utf-8", "replace"))
            except (OSError, subprocess.SubprocessError, ValueError):
                data = None
        _TS_CACHE.update(t=time.time(), data=data)
        return data


def _node(n: dict, is_self: bool = False) -> dict:
    ips = [i for i in (n.get("TailscaleIPs") or []) if ":" not in i]
    dns = (n.get("DNSName") or "").rstrip(".")
    return {"name": n.get("HostName") or dns.split(".")[0], "dns": dns, "short": dns.split(".")[0] if dns else "",
            "ip": ips[0] if ips else None, "online": bool(n.get("Online", True)) or is_self,
            "os": n.get("OS") or "", "self": is_self,
            # CurAddr is set while WireGuard talks to the peer directly; empty = traffic goes via a DERP relay
            "direct": bool(n.get("CurAddr")), "relay": n.get("Relay") or ""}


def tailscale_self(max_age: float = 15.0) -> dict | None:
    st = tailscale_status(max_age)
    return _node(st["Self"], True) if st and st.get("Self") else None


def tailscale_peers(max_age: float = 15.0) -> list[dict]:
    st = tailscale_status(max_age)
    if not st:
        return []
    return sorted((_node(p) for p in (st.get("Peer") or {}).values()), key=lambda n: (not n["online"], n["name"].lower()))


def tailscale_path(ip: str, max_age: float = 10.0) -> dict:
    """How traffic to this Tailscale peer flows right now: {'path': 'direct'|'relayed'|None, 'relay': 'lhr'}."""
    st = tailscale_status(max_age)
    for p in ((st or {}).get("Peer") or {}).values():
        if ip in (p.get("TailscaleIPs") or []):
            n = _node(p)
            return {"path": "direct" if n["direct"] else "relayed", "relay": n["relay"]}
    return {"path": None, "relay": ""}


def tailscale_lookup_ip(ip: str, max_age: float = 15.0) -> dict | None:
    for n in tailscale_peers(max_age) + ([tailscale_self(max_age)] if tailscale_self(max_age) else []):
        if n["ip"] == ip:
            return n
    return None


def tailscale_resolve(name: str, max_age: float = 15.0) -> str | None:
    """Device name -> current Tailscale IPv4 (so nothing stores an IP)."""
    name = (name or "").lower()
    for n in tailscale_peers(max_age) + ([tailscale_self(max_age)] if tailscale_self(max_age) else []):
        if name in (n["name"].lower(), n["short"].lower(), n["dns"].lower()):
            return n["ip"]
    return None


# =========================================================================================
# Win32 low-level hooks
# =========================================================================================
class LowLevelHook:
    """WH_KEYBOARD_LL / WH_MOUSE_LL on a dedicated thread with its own message loop.
    callback(kind, msg, info) -> True to swallow the event.
      kind 'k': info = dict(vk, scan, flags, extended, injected)
      kind 'm': info = dict(x, y, flags, injected)
    Keep callbacks tiny: Windows drops hooks that take too long (~300 ms+)."""

    def __init__(self, keyboard: bool, mouse: bool, callback):
        self.keyboard, self.mouse, self.callback = keyboard, mouse, callback
        self._thread: threading.Thread | None = None
        self._tid = 0
        self._ready = threading.Event()
        self.ok = False

    def start(self) -> bool:
        if not IS_WIN:
            return False
        self._thread = threading.Thread(target=self._run, name="ll-hook", daemon=True)
        self._thread.start()
        self._ready.wait(3)
        return self.ok

    def stop(self):
        if self._tid:
            ctypes.windll.user32.PostThreadMessageW(self._tid, 0x0012, 0, 0)  # WM_QUIT
        if self._thread:
            self._thread.join(2)
        self._tid = 0

    def _run(self):
        from ctypes import wintypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        LRESULT = ctypes.c_ssize_t
        HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

        class KBD(ctypes.Structure):
            _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD), ("flags", wintypes.DWORD),
                        ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

        class MSLL(ctypes.Structure):
            _fields_ = [("pt", wintypes.POINT), ("mouseData", wintypes.DWORD), ("flags", wintypes.DWORD),
                        ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

        user32.SetWindowsHookExW.argtypes = (ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD)
        user32.SetWindowsHookExW.restype = wintypes.HHOOK
        user32.CallNextHookEx.argtypes = (wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
        user32.CallNextHookEx.restype = LRESULT
        user32.UnhookWindowsHookEx.argtypes = (wintypes.HHOOK,)
        user32.GetMessageW.argtypes = (ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT)
        k32.GetModuleHandleW.restype = wintypes.HMODULE
        k32.GetModuleHandleW.argtypes = (wintypes.LPCWSTR,)

        def kb_proc(n, w, l):
            if n == 0:
                k = ctypes.cast(l, ctypes.POINTER(KBD)).contents
                try:
                    if self.callback("k", int(w), {"vk": k.vkCode, "scan": k.scanCode, "flags": k.flags,
                                                   "extended": bool(k.flags & 0x01),
                                                   "injected": bool(k.flags & 0x10)}):
                        return 1
                except Exception:
                    pass
            return user32.CallNextHookEx(None, n, w, l)

        def ms_proc(n, w, l):
            if n == 0:
                m = ctypes.cast(l, ctypes.POINTER(MSLL)).contents
                try:
                    if self.callback("m", int(w), {"x": m.pt.x, "y": m.pt.y, "flags": m.flags,
                                                   "injected": bool(m.flags & 0x03)}):
                        return 1
                except Exception:
                    pass
            return user32.CallNextHookEx(None, n, w, l)

        self._procs = (HOOKPROC(kb_proc), HOOKPROC(ms_proc))  # keep references alive
        hmod = k32.GetModuleHandleW(None)
        hooks = []
        if self.keyboard:
            hooks.append(user32.SetWindowsHookExW(13, self._procs[0], hmod, 0))
        if self.mouse:
            hooks.append(user32.SetWindowsHookExW(14, self._procs[1], hmod, 0))
        self.ok = all(hooks) and bool(hooks)
        self._tid = k32.GetCurrentThreadId()
        self._ready.set()
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            pass
        for h in hooks:
            if h:
                user32.UnhookWindowsHookEx(h)


def own_window_is_foreground() -> bool:
    if not IS_WIN:
        return False
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    user32.GetForegroundWindow.restype = wintypes.HWND
    hwnd = user32.GetForegroundWindow()
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value == os.getpid()


# =========================================================================================
# Updater
# =========================================================================================
class UpdateError(Exception):
    pass


def parse_version(v: str) -> tuple:
    """'v1.2.0', '1.2.0', 'v.1.2.0', 'V1.2' -> (1, 2, 0). Anything unparseable -> (0,)."""
    v = (v or "").strip().lstrip("vV").lstrip(".").split("-")[0].split("+")[0]
    try:
        parts = tuple(int(p) for p in v.split(".") if p != "")
    except ValueError:
        return (0,)
    return (parts + (0, 0, 0))[:3] if parts else (0,)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def _get(url: str, token: str | None = None, accept: str = "application/vnd.github+json", timeout: float = 20):
    """GET following redirects manually: the Authorization header must NOT be sent on to the
    signed S3/CDN download URL (it rejects requests that carry it)."""
    headers = {"Accept": accept, "User-Agent": f"RemoteDesktop/{__version__}", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    opener = urllib.request.build_opener(_NoRedirect)
    for _ in range(5):
        try:
            return opener.open(urllib.request.Request(url, headers=headers), timeout=timeout)
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308) and e.headers.get("Location"):
                url = e.headers["Location"]
                headers.pop("Authorization", None)
                headers["Accept"] = "*/*"
                continue
            if e.code == 404:
                raise UpdateError("No releases found. If the repo is private, add a read-only GitHub token "
                                  "(github_token) to the config.") from None
            if e.code in (401, 403):
                raise UpdateError(f"GitHub refused the request ({e.code}). Check github_token, or try later "
                                  "(rate limit).") from None
            raise UpdateError(f"GitHub error {e.code}") from None
        except urllib.error.URLError as e:
            raise UpdateError(f"Can't reach GitHub: {e.reason}") from None
    raise UpdateError("Too many redirects")


def check_latest(repo: str = GITHUB_REPO, token: str | None = None) -> dict:
    """Latest published, non-prerelease release: {version, tag, url, notes, assets{name:{api,size,digest}}}."""
    with _get(f"https://api.github.com/repos/{repo}/releases/latest", token) as r:
        rel = json.loads(r.read().decode("utf-8"))
    assets = {a["name"]: {"api": a["url"], "size": a.get("size", 0), "digest": a.get("digest")}
              for a in rel.get("assets", [])}
    return {"version": ".".join(map(str, parse_version(rel.get("tag_name", "")))), "tag": rel.get("tag_name", ""),
            "url": rel.get("html_url", f"https://github.com/{repo}/releases"), "notes": rel.get("body") or "",
            "assets": assets, "newer": parse_version(rel.get("tag_name", "")) > parse_version(__version__)}


def _expected_sha256(info: dict, name: str, token: str | None) -> str:
    d = (info["assets"][name].get("digest") or "")
    if d.lower().startswith("sha256:"):
        return d.split(":", 1)[1].lower()
    if "SHA256SUMS.txt" in info["assets"]:
        with _get(info["assets"]["SHA256SUMS.txt"]["api"], token, "application/octet-stream") as r:
            for line in r.read().decode("utf-8", "replace").splitlines():
                parts = line.replace("*", " ").split()
                if len(parts) >= 2 and parts[-1] == name:
                    return parts[0].lower()
    raise UpdateError(f"No checksum published for {name}; refusing to install an unverified file.")


def download_asset(info: dict, name: str, dest: Path, token: str | None = None, progress=None) -> Path:
    if name not in info["assets"]:
        raise UpdateError(f"The release has no {name}.")
    want = _expected_sha256(info, name, token)
    tmp = dest.with_suffix(dest.suffix + ".part")
    h = hashlib.sha256()
    total, done = info["assets"][name]["size"] or 0, 0
    with _get(info["assets"][name]["api"], token, "application/octet-stream", timeout=60) as r, open(tmp, "wb") as f:
        while True:
            chunk = r.read(256 * 1024)
            if not chunk:
                break
            f.write(chunk)
            h.update(chunk)
            done += len(chunk)
            if progress and total:
                progress(done / total)
    if h.hexdigest().lower() != want:
        tmp.unlink(missing_ok=True)
        raise UpdateError("Download failed the SHA-256 check; nothing was changed.")
    with open(tmp, "rb") as f:
        if f.read(2) != b"MZ":
            tmp.unlink(missing_ok=True)
            raise UpdateError("Downloaded file isn't a Windows executable.")
    os.replace(tmp, dest)
    return dest


def clean_env() -> dict:
    """Environment for starting ANOTHER copy of a PyInstaller one-file app.
    A frozen app passes private _PYI_* variables to its children; if the child is the same exe path (exactly
    what an update does), its bootloader reuses the OLD version's unpacked files instead of unpacking its own.
    New compiled parts (e.g. tkinter in v1.3.1) are then missing and the new version dies silently at startup.
    PYINSTALLER_RESET_ENVIRONMENT=1 is PyInstaller's documented switch for app restarts; the _PYI_/_MEIPASS
    and Tcl/Tk paths (they point into the old unpack folder) are removed as well."""
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("_PYI_", "_MEIPASS")) and k.upper() not in ("TCL_LIBRARY", "TK_LIBRARY", "TKPATH")}
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def self_test(exe: Path, expect_version: str, timeout: float = 120) -> None:
    """Run `<exe> --selftest <file>`: the new build must start, import everything and report its version."""
    out = exe.with_suffix(".selftest.txt")
    out.unlink(missing_ok=True)
    try:
        r = subprocess.run([str(exe), "--selftest", str(out)], timeout=timeout, creationflags=_NO_WINDOW,
                           capture_output=True, env=clean_env())
    except subprocess.TimeoutExpired:
        raise UpdateError("New version didn't finish its self-test in time.") from None
    got = out.read_text("utf-8").strip() if out.exists() else ""
    out.unlink(missing_ok=True)
    if r.returncode != 0 or got != expect_version:
        raise UpdateError(f"New version failed its self-test (exit {r.returncode}, reported {got or 'nothing'}).")


def swap_in(current: Path, new: Path) -> Path:
    """Running exes can't be overwritten on Windows but can be renamed. Returns the backup path."""
    backup = current.with_name(current.stem + ".old" + current.suffix)
    if backup.exists():
        try:
            backup.unlink()
        except OSError:
            backup = current.with_name(f"{current.stem}.old{int(time.time())}{current.suffix}")
    os.replace(current, backup)
    try:
        os.replace(new, current)
    except OSError:
        os.replace(backup, current)
        raise
    return backup


def swap_back(current: Path, backup: Path) -> None:
    failed = current.with_name(current.stem + ".failed" + current.suffix)
    try:
        os.replace(current, failed)
    except OSError:
        pass
    os.replace(backup, current)


def ready_flag(app_data: Path) -> Path:
    return app_data / "update_ready.txt"


def _parent_image_is_own_exe() -> bool:
    """True when this process is the real app under PyInstaller's one-file launcher (same exe, parent process)."""
    if not (FROZEN and IS_WIN):
        return False
    try:
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        k32.QueryFullProcessImageNameW.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                   ctypes.POINTER(wintypes.DWORD))
        k32.CloseHandle.argtypes = (wintypes.HANDLE,)
        h = k32.OpenProcess(0x1000, False, os.getppid())  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            buf = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(buf))
            if not k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return False
            return os.path.normcase(os.path.abspath(buf.value)) == os.path.normcase(os.path.abspath(sys.executable))
        finally:
            k32.CloseHandle(h)
    except Exception:
        return False


def ready_id() -> int:
    """The process id the LAUNCHING updater knows. With a clean environment PyInstaller starts the exe as two
    processes (launcher -> real app); the updater only knows the launcher's pid, which is our parent."""
    return os.getppid() if _parent_image_is_own_exe() else os.getpid()


def new_token() -> str:
    return secrets.token_hex(8)


def mark_ready(app_data: Path, token: str | None = None) -> None:
    """'<id> <version>': id = the token from a v1.4+ updater, else the pid an older updater is waiting for."""
    ready_flag(app_data).write_text(f"{token or ready_id()} {__version__}", "utf-8")


def wait_ready(app_data: Path, proc: subprocess.Popen, version: str, timeout: float = 45,
               token: str | None = None) -> bool:
    flag = ready_flag(app_data)
    ok_ids = {str(proc.pid)} | ({token} if token else set())
    t0 = time.time()
    while time.time() - t0 < timeout:
        if flag.exists():
            try:
                rid, ver = flag.read_text("utf-8").split()
                if rid in ok_ids and ver == version:
                    flag.unlink(missing_ok=True)
                    return True
            except (ValueError, OSError):
                pass
        if proc.poll() is not None:
            return False
        time.sleep(0.25)
    return False


def cleanup_old_versions(exe: Path) -> None:
    """Called by the new version once it's up: remove the backup(s) left by the swap."""
    for p in list(exe.parent.glob(exe.stem + ".old*" + exe.suffix)) + \
            list(exe.parent.glob(exe.stem + ".failed" + exe.suffix)) + \
            list(exe.parent.glob(exe.stem + ".new" + exe.suffix)):
        for _ in range(20):
            try:
                p.unlink()
                break
            except FileNotFoundError:
                break
            except OSError:
                time.sleep(0.5)


def launch(exe: Path, args: list[str]) -> subprocess.Popen:
    flags = 0x00000008 | 0x00000200 if IS_WIN else 0  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    return subprocess.Popen([str(exe), *args], creationflags=flags, close_fds=True, cwd=str(exe.parent),
                            env=clean_env())


# =========================================================================================
# Combined app (v1.4): one RemoteDesktop.exe, host and/or client role
# =========================================================================================
APP_ASSET = "RemoteDesktop.exe"          # the one release file v1.4+ updates from
LEGACY_ASSETS = {"host": "RemoteHost.exe", "client": "RemoteClient.exe"}
APP_DIR_DATA = Path(os.environ.get("APPDATA") or str(Path.home())) / "RemoteDesktop"
APP_CFG = APP_DIR_DATA / "app.json"
HOST_DATA = Path(os.environ.get("APPDATA") or str(Path.home())) / "RemoteDesktopHost"
STOP_REQUEST = "stop_request"


def load_app() -> dict:
    try:
        return json.loads(APP_CFG.read_text("utf-8"))
    except (OSError, ValueError):
        return {}


def save_app(cfg: dict) -> None:
    APP_DIR_DATA.mkdir(parents=True, exist_ok=True)
    APP_CFG.write_text(json.dumps(cfg, indent=2), "utf-8")


def update_asset(info: dict, role: str) -> str:
    """Prefer the combined exe; fall back to the old per-role name (releases before v1.4)."""
    return APP_ASSET if APP_ASSET in info["assets"] else LEGACY_ASSETS[role]


def entry_script() -> Path | None:
    here = Path(__file__).resolve().parent
    p = here / "remote_desktop.py"
    return p if p.exists() else None


def spawn_role(role: str, *extra: str) -> subprocess.Popen:
    """Start the other role (host tray / client window) as its own process."""
    if FROZEN:
        return launch(Path(sys.executable), [f"--{role}", *extra])
    script = entry_script()
    if not script:
        raise OSError("remote_desktop.py not found next to rd_common.py")
    py = Path(sys.executable)
    pyw = py.with_name("pythonw.exe")
    return launch(pyw if pyw.exists() else py, [str(script), f"--{role}", *extra])


def host_already_running() -> bool:
    """Is the tray host up on this PC? Checks its single-instance mutex without creating it."""
    if not IS_WIN:
        return False
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenMutexW.restype = wintypes.HANDLE
    k32.OpenMutexW.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR)
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    h = k32.OpenMutexW(0x00100000, False, "Local\\RemoteDesktopHost_singleton")  # SYNCHRONIZE
    if h:
        k32.CloseHandle(h)
        return True
    return False


def can_spawn_roles() -> bool:
    return FROZEN or entry_script() is not None


class BackgroundQueue:
    """Single worker thread that drains a queue in batches (used to forward hooked keys to the page)."""

    def __init__(self, handler):
        self.q: queue.Queue = queue.Queue()
        self.handler = handler
        threading.Thread(target=self._run, daemon=True, name="bgq").start()

    def put(self, item):
        self.q.put(item)

    def _run(self):
        while True:
            batch = [self.q.get()]
            try:
                while True:
                    batch.append(self.q.get_nowait())
            except queue.Empty:
                pass
            try:
                self.handler(batch)
            except Exception:
                pass
