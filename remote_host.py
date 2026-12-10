#!/usr/bin/env python3
"""
remote_host.py - lightweight remote desktop host for Windows 11 over Tailscale.

The host finds its own Tailscale IP at runtime (via the tailscale CLI); nothing is hard-coded.
Needs rd_common.py next to it.

pip install fastapi uvicorn websockets mss pillow pyperclip pystray

Usage:
  python remote_host.py                     # bind 0.0.0.0:8080 (allowlist still applies)
  python remote_host.py --bind tailscale    # bind only the Tailscale IP (falls back to 0.0.0.0 if absent)
  python remote_host.py --bind <ip> --port 9000
  python remote_host.py --pin 482913        # override + save PIN
  python remote_host.py --tray              # system tray app (default when built as RemoteHost.exe)

Config + log: %APPDATA%/RemoteDesktopHost/  (an old config next to this file is migrated once)
  pin, allowed (IPs/CIDRs), allowed_devices (Tailscale names), fps presets, local_priority ...
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import collections
import concurrent.futures
import ctypes
import hashlib
import hmac
import io
import ipaddress
import json
import logging
import logging.handlers
import os
import secrets
import shutil
import socket
import sys
import threading
import time
import zlib
from pathlib import Path

IS_WIN = sys.platform == "win32"
FROZEN = bool(getattr(sys, "frozen", False))  # PyInstaller exe

# PyInstaller --windowed: no console, sys.stdout/err are None and break print()/uvicorn/logging
if sys.stdout is None or sys.stderr is None:
    _devnull = open(os.devnull, "w", encoding="utf-8")
    sys.stdout = sys.stdout or _devnull
    sys.stderr = sys.stderr or _devnull

# --- DPI awareness FIRST, before anything queries screen metrics -------------------------
# Without this, a 150%-scaled monitor reports virtualised coords and clicks land in the wrong spot.
if IS_WIN:
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass

PIP_CMD = "pip install fastapi uvicorn websockets mss pillow pyperclip"
try:
    import mss
    import pyperclip
    import uvicorn
    from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
    from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
    from PIL import Image
except ImportError as _e:  # pragma: no cover
    print(f"[!] Missing dependency: {_e.name}\n    Run: {PIP_CMD}")
    sys.exit(1)

from rd_video import VideoStream, build_cmd, find_ffmpeg, kbps_for_quality, probe as probe_video  # noqa: E402
from rd_common import (GITHUB_REPO, SCANCODES, STOP_REQUEST, VK_FALLBACK, LowLevelHook, UpdateError,  # noqa: E402
                       __version__, can_spawn_roles, check_latest, cleanup_old_versions, download_asset, launch,
                       mark_ready, new_token, self_test, spawn_role, swap_back, swap_in, tailscale_lookup_ip,
                       tailscale_path, tailscale_peers, tailscale_self, update_asset, wait_ready)

APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "remote_host_config.json"
LOG_PATH = APP_DIR / "remote_host.log"
DATA_DIR = APP_DIR
COOKIE = "rd_session"

DEFAULT_CONFIG = {
    "pin": None,                       # generated on first run (8 digits). Longer passphrases are fine.
    "bind": "0.0.0.0",                 # "0.0.0.0", "tailscale", or an explicit IP
    "port": 8080,
    "tailscale_ip": "auto",            # "auto" = ask Tailscale; only set an IP if the CLI isn't available
    "allowed": ["127.0.0.1", "::1", "100.64.0.0/10"],  # IPs/CIDRs. [] = allow everyone
    "allowed_devices": [],             # Tailscale device names allowed to connect. [] = any device on your tailnet
    "session_days": 30,
    "eco_fps": 3,
    "normal_fps": 25,
    "auto_boost_seconds": 8,           # Auto mode: Normal fps for N s after any input, then Eco
    "default_mode": "auto",            # eco | auto | normal
    "default_scale": 0.75,
    "default_quality": 70,
    "low_priority": True,              # BELOW_NORMAL priority so Studio/Blender win CPU contention
    "local_priority": True,            # someone using this PC's own mouse/keyboard pauses remote input
    "local_priority_ms": 1500,         # ...for this long after their last input
    "lock_on_disconnect": False,       # lock Windows when the viewer disconnects
    "update_check": True,              # check GitHub for a newer release at startup
    "video": "auto",                   # "auto" = hardware H.264 when possible, "jpeg" = always JPEG
    "ffmpeg_path": "",                 # "" = find ffmpeg on PATH / next to the exe / winget
    "video_fps": 30,                   # H.264 frame-rate cap (Normal/Auto). Static screens send nothing
    "video_encoders": [],              # [] = try h264_nvenc, h264_amf, h264_qsv in that order
    "ddagrab_output_map": {},          # {"<monitor #>": <ddagrab output_idx>} if screens come out swapped
    "github_repo": "",                 # "" = default repo
    "github_token": "",                # only needed if the repo is private (fine-grained, read-only Contents)
    "secret": None,                    # cookie signing key, generated
}

log = logging.getLogger("rd")


# =========================================================================================
# Config / auth helpers
# =========================================================================================
def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    parse_failed = False
    if CONFIG_PATH.exists():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text("utf-8")))
        except Exception as e:
            parse_failed = True
            print(f"[!] Could not parse {CONFIG_PATH.name} ({e}). Using defaults; NOT overwriting your file.")
    changed = not CONFIG_PATH.exists()
    if not cfg.get("pin"):
        cfg["pin"] = f"{secrets.randbelow(10**8):08d}"
        changed = True
    if not cfg.get("secret"):
        cfg["secret"] = secrets.token_hex(32)
        changed = True
    cfg["pin"] = str(cfg["pin"])
    if changed and not parse_failed:
        save_config(cfg)
    return cfg


def save_config(cfg: dict) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2), "utf-8")


class Allowlist:
    def __init__(self, entries):
        self.nets = []
        for e in entries or []:
            try:
                self.nets.append(ipaddress.ip_network(str(e).strip(), strict=False))
            except ValueError:
                print(f"[!] Ignoring bad allowlist entry: {e!r}")

    def ok(self, ip: str) -> bool:
        if not self.nets:
            return True
        try:
            a = ipaddress.ip_address((ip or "").split("%")[0])
        except ValueError:
            return False
        if getattr(a, "ipv4_mapped", None):
            a = a.ipv4_mapped
        return any(a.version == n.version and a in n for n in self.nets)


def _sig_key(cfg) -> bytes:
    # PIN is part of the key: changing the PIN invalidates every existing session cookie.
    return (cfg["secret"] + ":" + cfg["pin"]).encode()


def make_token(cfg) -> str:
    exp = str(int(time.time() + cfg["session_days"] * 86400))
    sig = hmac.new(_sig_key(cfg), exp.encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def check_token(cfg, tok: str | None) -> bool:
    if not tok or "." not in tok:
        return False
    exp, sig = tok.split(".", 1)
    if not exp.isdigit() or int(exp) < time.time():
        return False
    good = hmac.new(_sig_key(cfg), exp.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, good)


class LoginLimiter:
    """5 bad PINs -> 60 s lockout per IP, doubling on repeat (cap 1 h)."""

    def __init__(self):
        self.state: dict[str, list] = {}  # ip -> [fails, locked_until, lock_seconds]

    def locked(self, ip) -> float:
        s = self.state.get(ip)
        return max(0.0, s[1] - time.time()) if s else 0.0

    def fail(self, ip):
        s = self.state.setdefault(ip, [0, 0.0, 60])
        s[0] += 1
        if s[0] >= 5:
            s[1] = time.time() + s[2]
            s[2] = min(s[2] * 2, 3600)
            s[0] = 0

    def success(self, ip):
        self.state.pop(ip, None)


# =========================================================================================
# Win32 input (SendInput, scancodes -> layout-independent, works with Studio/Blender/games)
# =========================================================================================
class _NoInput:
    """Non-Windows stub so the module imports/tests on other OSes."""

    def key(self, code, down): return False
    def move(self, x, y): pass
    def button(self, b, down): pass
    def wheel(self, dy, dx): pass
    def cursor(self): return (0, 0)


if IS_WIN:
    from ctypes import wintypes

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _ULONG_PTR = ctypes.c_size_t

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                    ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", _ULONG_PTR)]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("dwExtraInfo", _ULONG_PTR)]

    class _HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]

    class _INPUTUNION(ctypes.Union):
        _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]

    class _INPUT(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]

    _user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int)
    _user32.SendInput.restype = wintypes.UINT
    _user32.SetCursorPos.argtypes = (ctypes.c_int, ctypes.c_int)
    _user32.SetCursorPos.restype = wintypes.BOOL
    _user32.GetCursorPos.argtypes = (ctypes.POINTER(wintypes.POINT),)
    _user32.GetCursorPos.restype = wintypes.BOOL

    _INPUT_MOUSE, _INPUT_KEYBOARD = 0, 1
    _KEYUP, _SCANCODE, _EXTENDED = 0x0002, 0x0008, 0x0001
    _M = {  # button -> (down flag, up flag, mouseData)
        0: (0x0002, 0x0004, 0), 1: (0x0020, 0x0040, 0), 2: (0x0008, 0x0010, 0),
        3: (0x0080, 0x0100, 1), 4: (0x0080, 0x0100, 2),
    }
    _WHEEL, _HWHEEL = 0x0800, 0x1000

    class Win32Input:
        def _send(self, inp: "_INPUT"):
            _user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))

        def key(self, code: str, down: bool) -> bool:
            inp = _INPUT(type=_INPUT_KEYBOARD)
            if code in SCANCODES:
                sc, ext = SCANCODES[code]
                inp.ki = _KEYBDINPUT(0, sc, _SCANCODE | (_EXTENDED if ext else 0) | (0 if down else _KEYUP), 0, 0)
            elif code in VK_FALLBACK:
                inp.ki = _KEYBDINPUT(VK_FALLBACK[code], 0, 0 if down else _KEYUP, 0, 0)
            else:
                return False
            self._send(inp)
            return True

        last_move = (0, 0, 0.0)

        def move(self, x: int, y: int):
            self.last_move = (int(x), int(y), time.monotonic())
            _user32.SetCursorPos(int(x), int(y))

        def button(self, b: int, down: bool):
            if b not in _M:
                return
            fd, fu, data = _M[b]
            inp = _INPUT(type=_INPUT_MOUSE)
            inp.mi = _MOUSEINPUT(0, 0, data, fd if down else fu, 0, 0)
            self._send(inp)

        def wheel(self, dy: int, dx: int):
            for flag, val in ((_WHEEL, dy), (_HWHEEL, dx)):
                if val:
                    inp = _INPUT(type=_INPUT_MOUSE)
                    inp.mi = _MOUSEINPUT(0, 0, int(val) & 0xFFFFFFFF, flag, 0, 0)
                    self._send(inp)

        def cursor(self):
            p = wintypes.POINT()
            return (p.x, p.y) if _user32.GetCursorPos(ctypes.byref(p)) else (0, 0)

    INPUT = Win32Input()

    def set_low_priority():
        BELOW_NORMAL = 0x00004000
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            k32.GetCurrentProcess.argtypes = ()
            k32.SetPriorityClass.argtypes = (wintypes.HANDLE, wintypes.DWORD)
            k32.SetPriorityClass.restype = wintypes.BOOL
            if not k32.SetPriorityClass(k32.GetCurrentProcess(), BELOW_NORMAL):
                print(f"[!] Couldn't lower priority (WinError {ctypes.get_last_error()}); continuing.")
        except Exception as e:  # never fatal: it's an optimisation
            print(f"[!] Couldn't lower priority ({e}); continuing.")
else:
    INPUT = _NoInput()

    def set_low_priority():
        try:
            os.nice(5)
        except Exception:
            pass


# =========================================================================================
# Cursor shapes: the real Windows pointer (arrow, I-beam, resize...) as a PNG for the client
# =========================================================================================
def cursor_rgba(w: int, h: int, mask: bytes, mask_stride: int, color: bytes | None) -> bytes:
    """Windows cursor bitmaps -> straight RGBA.
    mask: 1 bpp, top-down, rows padded to mask_stride bytes. For a colour cursor it is the w x h AND mask;
    for a monochrome one it is w x 2h: AND mask on top, XOR mask below.
    color: 32 bpp BGRA top-down (colour cursors only).
    Monochrome 'invert screen' pixels (the I-beam) can't be shown as an image: they become black with a white
    outline, which reads on any background."""
    def bit(row: int, x: int) -> int:
        return (mask[row * mask_stride + (x >> 3)] >> (7 - (x & 7))) & 1

    out = bytearray(w * h * 4)
    if color is not None:
        has_alpha = any(color[i] for i in range(3, len(color), 4))
        for y in range(h):
            for x in range(w):
                i = (y * w + x) * 4
                b, g, r, a = color[i:i + 4]
                if not has_alpha:
                    a = 0 if bit(y, x) else 255
                if a and has_alpha and a < 255:  # premultiplied -> straight
                    r, g, b = (min(255, c * 255 // a) for c in (r, g, b))
                out[i:i + 4] = bytes((r, g, b, a))
        return bytes(out)
    invert = set()
    for y in range(h):
        for x in range(w):
            i = (y * w + x) * 4
            a_, x_ = bit(y, x), bit(y + h, x)
            if not a_:
                out[i:i + 4] = b"\xff\xff\xff\xff" if x_ else b"\x00\x00\x00\xff"
            elif x_:
                out[i:i + 4] = b"\x00\x00\x00\xff"
                invert.add((x, y))
    for (x, y) in invert:
        for nx, ny in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
            if 0 <= nx < w and 0 <= ny < h and (nx, ny) not in invert:
                j = (ny * w + nx) * 4
                if out[j + 3] == 0:
                    out[j:j + 4] = b"\xff\xff\xff\xff"
    return bytes(out)


def cursor_png(w: int, h: int, rgba: bytes) -> str:
    buf = io.BytesIO()
    img = Image.frombytes("RGBA", (w, h), rgba)
    bbox = img.getbbox()
    if bbox is None:
        return ""
    img.save(buf, "PNG", optimize=True)
    return base64.b64encode(buf.getvalue()).decode()


class _NoCursors:
    def current(self):
        return None


if IS_WIN:
    class _CURSORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD), ("hCursor", wintypes.HANDLE),
                    ("ptScreenPos", wintypes.POINT)]

    class _ICONINFO(ctypes.Structure):
        _fields_ = [("fIcon", wintypes.BOOL), ("xHotspot", wintypes.DWORD), ("yHotspot", wintypes.DWORD),
                    ("hbmMask", wintypes.HBITMAP), ("hbmColor", wintypes.HBITMAP)]

    class _BITMAP(ctypes.Structure):
        _fields_ = [("bmType", wintypes.LONG), ("bmWidth", wintypes.LONG), ("bmHeight", wintypes.LONG),
                    ("bmWidthBytes", wintypes.LONG), ("bmPlanes", wintypes.WORD), ("bmBitsPixel", wintypes.WORD),
                    ("bmBits", ctypes.c_void_p)]

    class _BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
                    ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                    ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                    ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                    ("biClrImportant", wintypes.DWORD)]

    class _BITMAPINFO(ctypes.Structure):
        _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 2)]

    class Win32Cursors:
        """current() -> ('none',) while the cursor is hidden, else (key, png_b64, hot_x, hot_y), shapes cached by
        handle. Any failure -> None, and the client falls back to its own pointer."""

        def __init__(self):
            u, g = _user32, ctypes.WinDLL("gdi32", use_last_error=True)
            u.GetCursorInfo.argtypes = (ctypes.POINTER(_CURSORINFO),)
            u.GetIconInfo.argtypes = (wintypes.HANDLE, ctypes.POINTER(_ICONINFO))
            u.GetDC.restype = wintypes.HDC
            u.GetDC.argtypes = (wintypes.HWND,)
            u.ReleaseDC.argtypes = (wintypes.HWND, wintypes.HDC)
            g.GetObjectW.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p)
            g.GetDIBits.argtypes = (wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT, ctypes.c_void_p,
                                    ctypes.POINTER(_BITMAPINFO), wintypes.UINT)
            g.DeleteObject.argtypes = (wintypes.HANDLE,)
            self.u, self.g = u, g
            self.cache: dict = {}

        def _bits(self, hdc, hbm, w, h, bpp):
            bi = _BITMAPINFO()
            bi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            bi.bmiHeader.biWidth, bi.bmiHeader.biHeight = w, -h  # top-down
            bi.bmiHeader.biPlanes, bi.bmiHeader.biBitCount = 1, bpp
            stride = ((w * bpp + 31) // 32) * 4
            buf = ctypes.create_string_buffer(stride * h)
            if self.g.GetDIBits(hdc, hbm, 0, h, buf, ctypes.byref(bi), 0) != h:
                raise OSError("GetDIBits failed")
            return buf.raw, stride

        def _shape(self, handle):
            ii = _ICONINFO()
            if not self.u.GetIconInfo(handle, ctypes.byref(ii)):
                return None
            hdc = self.u.GetDC(None)
            try:
                bm = _BITMAP()
                self.g.GetObjectW(ii.hbmMask, ctypes.sizeof(bm), ctypes.byref(bm))
                w, mh = bm.bmWidth, bm.bmHeight
                if not (0 < w <= 256 and 0 < mh <= 512):
                    return None
                if ii.hbmColor:
                    h = mh
                    mask, stride = self._bits(hdc, ii.hbmMask, w, h, 1)
                    color, _ = self._bits(hdc, ii.hbmColor, w, h, 32)
                else:
                    h = mh // 2
                    mask, stride = self._bits(hdc, ii.hbmMask, w, mh, 1)
                    color = None
                png = cursor_png(w, h, cursor_rgba(w, h, mask, stride, color))
                return (f"c{len(self.cache) + 1}", png, int(ii.xHotspot), int(ii.yHotspot)) if png else ("none",)
            finally:
                self.u.ReleaseDC(None, hdc)
                for hbm in (ii.hbmMask, ii.hbmColor):
                    if hbm:
                        self.g.DeleteObject(hbm)

        def current(self):
            ci = _CURSORINFO()
            ci.cbSize = ctypes.sizeof(ci)
            if not self.u.GetCursorInfo(ctypes.byref(ci)):
                return None
            if not ci.flags & 1 or not ci.hCursor:  # CURSOR_SHOWING
                return ("none",)
            h = ci.hCursor
            if h not in self.cache:
                try:
                    shape = self._shape(h)
                except Exception as e:
                    log.debug("cursor shape failed: %s", e)
                    shape = None
                if len(self.cache) > 200:
                    self.cache.clear()
                self.cache[h] = shape
            return self.cache[h]

    try:
        CURSORS = Win32Cursors()
    except Exception:  # never fatal: the client just keeps its own pointer
        CURSORS = _NoCursors()
else:
    CURSORS = _NoCursors()


# =========================================================================================
# Screen capture (mss is thread-local on Windows -> one dedicated thread owns it)
# =========================================================================================
class Capturer:
    def __init__(self):
        self.ex = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="capture")
        self._sct = None
        self._last_crc = None
        self._last_key = None

    def _s(self):
        if self._sct is None:
            self._sct = (getattr(mss, "MSS", None) or mss.mss)()  # mss>=10 renamed mss.mss -> mss.MSS
        return self._sct

    def _monitors(self):
        return [{"left": m["left"], "top": m["top"], "width": m["width"], "height": m["height"]}
                for m in self._s().monitors[1:]]

    def _grab(self, idx: int, scale: float, quality: int, target_q: int, force: bool):
        sct = self._s()
        mons = sct.monitors
        idx = max(1, min(idx, len(mons) - 1))
        mon = mons[idx]
        shot = sct.grab(mon)
        raw = shot.bgra
        crc = zlib.crc32(raw)  # ~2-5 ms at 1440p; skips the expensive JPEG encode when nothing changed
        key = (idx, scale, target_q)
        if not force and crc == self._last_crc and key == self._last_key:
            return None
        self._last_crc, self._last_key = crc, key
        img = Image.frombuffer("RGB", shot.size, raw, "raw", "BGRX", 0, 1)
        if scale < 0.999:
            if abs(scale - 0.5) < 1e-3:
                img = img.reduce(2)
            else:
                img = img.resize((max(1, int(shot.width * scale)), max(1, int(shot.height * scale))),
                                 Image.BILINEAR)
        buf = io.BytesIO()
        # 4:4:4 chroma at high quality keeps coloured code/console text readable
        img.save(buf, "JPEG", quality=int(quality), subsampling=0 if quality >= 88 else 2, optimize=False)
        return buf.getvalue()

    async def monitors(self):
        return await asyncio.get_running_loop().run_in_executor(self.ex, self._monitors)

    async def grab(self, *a):
        return await asyncio.get_running_loop().run_in_executor(self.ex, self._grab, *a)

    def close(self):
        def _c():
            if self._sct is not None:
                try:
                    self._sct.close()
                except Exception:
                    pass
                self._sct = None
        try:
            self.ex.submit(_c).result(timeout=2)
        except Exception:
            pass
        self.ex.shutdown(wait=False)


# =========================================================================================
# Streaming session (one active viewer; a new login takes over the old one)
# =========================================================================================
class LocalInputWatcher:
    """Detects someone physically using this PC (non-injected input) while a stream is open.
    Hooks are only installed during a session, so games/apps see zero overhead otherwise."""

    def __init__(self):
        self.last_local = float("-inf")
        self._hook: LowLevelHook | None = None
        self._users = 0
        self._lock = threading.Lock()

    def _cb(self, kind, msg, info):
        if info["injected"]:
            return False
        if kind == "m" and msg == 0x0200:  # WM_MOUSEMOVE: ignore echoes of our own SetCursorPos
            lx, ly, lt = getattr(INPUT, "last_move", (0, 0, 0.0))
            if abs(info["x"] - lx) <= 1 and abs(info["y"] - ly) <= 1 and time.monotonic() - lt < 0.5:
                return False
        self.last_local = time.monotonic()
        return False

    def acquire(self):
        with self._lock:
            self._users += 1
            if self._users == 1 and IS_WIN:
                self._hook = LowLevelHook(keyboard=True, mouse=True, callback=self._cb)
                if not self._hook.start():
                    log.warning("Local-input hook unavailable; local priority disabled this session")

    def release(self):
        with self._lock:
            self._users = max(0, self._users - 1)
            if self._users == 0 and self._hook:
                self._hook.stop()
                self._hook = None

    def active(self, hold_s: float) -> bool:
        return time.monotonic() - self.last_local < hold_s


WATCHER = LocalInputWatcher()


VIDEO_MAX_INFLIGHT = 12   # unacked frames before the host skips to a keyframe (~0.4 s at 30 fps)
VIDEO_KEY_WAIT = 1.0      # ...and if no keyframe arrives this long after that, restart the stream


class BitrateController:
    """Automatic H.264 bitrate. The Quality slider sets the ceiling; this finds what the link can carry.
    Signals: frames waiting for the client's ack (queueing), ack round-trip, and frames the host had to drop.
    Changing the bitrate means restarting FFmpeg (~0.5 s), so it steps down fast and climbs back slowly."""
    MIN_KBPS = 1200
    DOWN_EVERY = 3.0      # s between step-downs
    UP_AFTER = 10.0       # s of a healthy link before stepping up
    UP_EVERY = 12.0       # s between step-ups

    def __init__(self, max_kbps: int, start_kbps: int | None = None):
        self.max = int(max_kbps)
        self.kbps = min(self.max, int(start_kbps)) if start_kbps else self.max
        self.kbps = max(self.MIN_KBPS, self.kbps) if self.max >= self.MIN_KBPS else self.max
        self.last_change = float("-inf")
        self.good_since: float | None = None
        self.last_dropped = 0

    def set_max(self, max_kbps: int) -> None:
        """User moved the Quality slider: honour it straight away."""
        self.max = self.kbps = int(max_kbps)
        self.good_since = None

    def reset_clock(self, now: float) -> None:
        self.last_change = now
        self.good_since = None

    def tick(self, now: float, rtt: float, inflight: int, dropped_total: int) -> int | None:
        """New bitrate to switch to, or None to stay."""
        dropped = dropped_total - self.last_dropped
        self.last_dropped = dropped_total
        congested = dropped > 0 or inflight >= 8 or rtt > 0.35
        healthy = not dropped and inflight <= 3 and rtt < 0.15
        if congested:
            self.good_since = None
            if self.kbps > self.MIN_KBPS and now - self.last_change >= self.DOWN_EVERY:
                self.kbps = max(self.MIN_KBPS, int(self.kbps * 0.6))
                self.last_change = now
                return self.kbps
            return None
        if not healthy:
            self.good_since = None
            return None
        if self.good_since is None:
            self.good_since = now
        if (self.kbps < self.max and now - self.good_since >= self.UP_AFTER
                and now - self.last_change >= self.UP_EVERY):
            self.kbps = min(self.max, int(self.kbps * 1.35))
            self.last_change, self.good_since = now, None
            return self.kbps
        return None


class ClientPrefs:
    """Per-device settings (mode, quality, scale, monitor, video), remembered on this host, so each laptop/phone
    gets back what it last used here, plus the bitrate the link last settled on."""
    KEYS = ("mode", "quality", "scale", "monitor", "video", "kbps")

    def __init__(self, path: Path):
        self.path, self.lock = path, threading.Lock()
        try:
            self.data = json.loads(path.read_text("utf-8"))
            if not isinstance(self.data, dict):
                self.data = {}
        except (OSError, ValueError):
            self.data = {}

    def get(self, who: str) -> dict:
        with self.lock:
            return dict(self.data.get(who) or {})

    def update(self, who: str, **kv) -> None:
        with self.lock:
            cur = self.data.setdefault(who, {})
            cur.update({k: v for k, v in kv.items() if k in self.KEYS and v is not None})
            if len(self.data) > 100:  # bounded: oldest entries go first
                for k in list(self.data)[:-100]:
                    del self.data[k]
            try:
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(self.data, indent=1), "utf-8")
                os.replace(tmp, self.path)
            except OSError as e:
                log.debug("couldn't save client prefs: %s", e)


PREFS: ClientPrefs | None = None


def prefs() -> ClientPrefs:
    global PREFS
    if PREFS is None:
        PREFS = ClientPrefs(DATA_DIR / "client_prefs.json")
    return PREFS


class Session:
    def __init__(self, ws: WebSocket, cfg: dict, ip: str):
        self.ws, self.cfg, self.ip = ws, cfg, ip
        self.mode = cfg["default_mode"] if cfg["default_mode"] in ("eco", "auto", "normal") else "auto"
        self.scale = float(cfg["default_scale"])
        self.target_q = int(cfg["default_quality"])
        self.eff_q = self.target_q
        self.monitor = 1
        self.paused = False
        self.force = True
        self.wake = asyncio.Event()
        self.inflight = collections.deque()  # send timestamps awaiting ack
        self.rtt = 0.05
        self.last_input = float("-inf")
        self.keys_down: set[str] = set()
        self.buttons_down: set[int] = set()
        self.mons: list[dict] = []
        self.cap = Capturer()
        self.closed = False
        self.name = ip
        self.local_on = False
        self.send_lock = asyncio.Lock()
        self.client_h264 = False
        self.codec_pref = "jpeg" if cfg.get("video") == "jpeg" else "auto"
        self.video: VideoStream | None = None
        self.video_task: asyncio.Task | None = None
        self.v_drop = False
        self.v_drop_since = 0.0
        self.last_keyreq = 0.0
        self.v_started = 0.0
        self.v_recoveries: collections.deque = collections.deque(maxlen=4)
        self.v_dropped = 0
        self.brc = BitrateController(kbps_for_quality(self.target_q))
        self.net = {"path": None, "relay": ""}
        self.shapes_sent: set = set()
        self._net_at = float("-inf")

    def apply_prefs(self):
        """Settings this device last used on this host (per-host settings, from the client's point of view)."""
        p = prefs().get(self.name)
        if p.get("mode") in ("eco", "auto", "normal"):
            self.mode = p["mode"]
        if isinstance(p.get("quality"), int):
            self.target_q = self.eff_q = min(max(p["quality"], 20), 95)
        if isinstance(p.get("scale"), (int, float)):
            self.scale = min(max(float(p["scale"]), 0.25), 1.0)
        if isinstance(p.get("monitor"), int):
            self.monitor = max(1, p["monitor"])
        if p.get("video") in ("auto", "jpeg"):
            self.codec_pref = p["video"]
        self.brc = BitrateController(kbps_for_quality(self.target_q), p.get("kbps"))

    def save_prefs(self):
        prefs().update(self.name, mode=self.mode, quality=self.target_q, scale=self.scale, monitor=self.monitor,
                       video=self.codec_pref)

    # --- helpers ----------------------------------------------------------------------
    def fps(self) -> float:
        if self.mode == "normal":
            return self.cfg["normal_fps"]
        if self.mode == "auto" and time.monotonic() - self.last_input < self.cfg["auto_boost_seconds"]:
            return self.cfg["normal_fps"]
        return self.cfg["eco_fps"]

    def mon(self) -> dict:
        i = max(1, min(self.monitor, len(self.mons))) - 1
        return self.mons[i]

    def to_screen(self, nx: float, ny: float):
        m = self.mon()
        nx = min(max(float(nx), 0.0), 1.0)
        ny = min(max(float(ny), 0.0), 1.0)
        return (m["left"] + min(int(nx * m["width"]), m["width"] - 1),
                m["top"] + min(int(ny * m["height"]), m["height"] - 1))

    def release_all(self):
        for code in list(self.keys_down):
            try:
                INPUT.key(code, False)
            except Exception:
                pass
        for b in list(self.buttons_down):
            try:
                INPUT.button(b, False)
            except Exception:
                pass
        self.keys_down.clear()
        self.buttons_down.clear()

    async def send_json(self, obj):
        async with self.send_lock:
            await self.ws.send_text(json.dumps(obj, separators=(",", ":")))

    async def send_bytes(self, data: bytes):
        async with self.send_lock:
            await self.ws.send_bytes(data)

    # --- hardware H.264 ---------------------------------------------------------------
    def video_fps(self) -> int:
        return int(self.cfg["eco_fps"] if self.mode == "eco" else self.cfg.get("video_fps", 30))

    def video_params(self) -> tuple:
        return (self.monitor, self.video_fps(), self.brc.kbps)

    def video_reason(self) -> str | None:
        v = RUNTIME.get("video") or {}
        if self.codec_pref == "jpeg":
            return "JPEG selected"
        if not self.client_h264:
            return "this client can't decode H.264 (use RemoteClient.exe or the Edge launcher)"
        if not v.get("ok"):
            return v.get("error") or "H.264 unavailable"
        return None

    async def send_video_status(self):
        v = RUNTIME.get("video") or {}
        await self.send_json({"t": "video", "on": self.video is not None,
                              "enc": v.get("encoder") if self.video else None,
                              "pref": self.codec_pref, "why": None if self.video else self.video_reason()})

    async def video_stop(self):
        vs, self.video = self.video, None
        task, self.video_task = self.video_task, None
        if vs:
            await asyncio.to_thread(vs.stop)
        if task and task is not asyncio.current_task():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self.inflight.clear()
        self.force = True

    async def video_restart(self):
        await self.video_stop()
        if self.paused or self.closed or self.video_reason():
            return
        v = RUNTIME["video"]
        out_idx = int((self.cfg.get("ddagrab_output_map") or {}).get(str(self.monitor), self.monitor - 1))
        mon, fps, kbps = self.video_params()
        cmd = build_cmd(v["ffmpeg"], v["encoder"], out_idx, fps, kbps)
        loop = asyncio.get_running_loop()
        q: asyncio.Queue = asyncio.Queue()
        vs = VideoStream(cmd, lambda ev: loop.call_soon_threadsafe(q.put_nowait, ev))
        try:
            vs.start()
        except OSError as e:
            await self.video_failed(f"couldn't start ffmpeg: {e}")
            return
        self.video, self.v_drop = vs, False
        self.v_started = time.monotonic()
        self.inflight.clear()
        self.video_task = asyncio.create_task(self.video_pump(vs, q))
        log.info("H.264 %s monitor %s @ %s fps, %s kbps", v["encoder"], mon, fps, kbps)

    async def video_pump(self, vs: VideoStream, q: asyncio.Queue):
        while True:
            ev = await q.get()
            if vs is not self.video and ev[0] != "exit":
                continue
            if ev[0] == "init":
                await self.send_json({"t": "vcfg", "codec": ev[2], "desc": base64.b64encode(ev[1]).decode(),
                                      "w": ev[3], "h": ev[4], "enc": RUNTIME["video"]["encoder"]})
                await self.send_video_status()
            elif ev[0] == "frame":
                key = ev[1]
                now = time.monotonic()
                while self.inflight and now - self.inflight[0] > 2.0:
                    self.inflight.popleft()
                if key:
                    self.v_drop = False
                elif self.v_drop or len(self.inflight) >= VIDEO_MAX_INFLIGHT:
                    # Client is behind: skip to the next keyframe. Never wait on the encoder for one: if none
                    # comes soon (an encoder that ignores forced IDRs froze v1.3-1.4.0), restart the stream,
                    # which always begins with one.
                    if not self.v_drop:
                        self.v_drop, self.v_drop_since = True, now
                    self.v_dropped += 1
                    if now - self.v_drop_since > VIDEO_KEY_WAIT and now - self.last_keyreq > 1.0:
                        self.last_keyreq = now
                        log.info("No keyframe %.1f s after the client fell behind: restarting the stream",
                                 now - self.v_drop_since)
                        await self.video_restart()
                        return
                    continue
                self.inflight.append(now)
                await self.send_bytes(bytes([1 if key else 0]) + ev[2])
            elif ev[0] == "exit":
                if not ev[3] and vs is self.video:
                    why = f"ffmpeg stopped ({ev[1]}): {ev[2][-1] if ev[2] else 'no details'}"
                    now = time.monotonic()
                    # Capture is lost briefly on UAC prompts, lock screen, display mode changes: if the stream
                    # had been running fine, start it again instead of dropping to JPEG for the session.
                    recent = [t for t in self.v_recoveries if now - t < 60]
                    if now - self.v_started > 5 and len(recent) < 3 and not self.closed:
                        self.v_recoveries.append(now)
                        log.info("H.264 capture interrupted, restarting: %s", why)
                        await asyncio.sleep(0.5)
                        await self.video_restart()
                        await self.send_video_status()
                        return
                    self.video = None
                    self.video_task = None
                    await self.video_failed(why)
                return

    async def video_failed(self, why: str):
        log.warning("H.264 stream failed, using JPEG for this session: %s", why)
        self.client_h264 = False
        await self.send_json({"t": "vfail", "why": why})
        await self.send_video_status()
        self.kick()

    async def send_info(self):
        self.mons = await self.cap.monitors()
        self.monitor = max(1, min(self.monitor, len(self.mons) or 1))  # a remembered monitor may be gone
        await self.send_json({
            "t": "info", "monitors": self.mons, "monitor": self.monitor, "mode": self.mode,
            "scale": self.scale, "quality": self.target_q, "host": socket.gethostname(),
            "eco_fps": self.cfg["eco_fps"], "normal_fps": self.cfg["normal_fps"],
        })

    def kick(self):
        self.force = True
        self.wake.set()

    # --- inbound ----------------------------------------------------------------------
    def local_blocked(self) -> bool:
        if not self.cfg.get("local_priority") or not IS_WIN:
            return False
        on = WATCHER.active(self.cfg.get("local_priority_ms", 1500) / 1000)
        if on and not self.local_on:
            self.release_all()  # don't leave the remote's Shift/Ctrl held under the local user
        return on

    async def handle(self, msg: dict):
        t = msg.get("t")
        if t in ("mm", "md", "wh", "kd") and self.local_blocked():
            return  # the person at the PC wins; ups ("mu"/"ku") still go through so nothing sticks
        if t in ("mm", "md", "mu", "wh", "kd", "ku"):
            self.last_input = time.monotonic()
            if self.mode == "auto":
                self.wake.set()
        if t == "mm":
            INPUT.move(*self.to_screen(msg["x"], msg["y"]))
        elif t in ("md", "mu"):
            b = int(msg.get("b", 0))
            if "x" in msg:
                INPUT.move(*self.to_screen(msg["x"], msg["y"]))
            down = t == "md"
            INPUT.button(b, down)
            (self.buttons_down.add if down else self.buttons_down.discard)(b)
        elif t == "wh":
            INPUT.wheel(int(msg.get("dy", 0)), int(msg.get("dx", 0)))
        elif t in ("kd", "ku"):
            code = str(msg.get("c", ""))
            down = t == "kd"
            if INPUT.key(code, down):
                (self.keys_down.add if down else self.keys_down.discard)(code)
        elif t == "release_all":
            self.release_all()
        elif t == "ack":
            if self.inflight:
                sent = self.inflight.popleft()
                self.rtt = 0.8 * self.rtt + 0.2 * (time.monotonic() - sent)
                # adaptive JPEG: back off when the link/decoder is struggling, creep back when healthy
                if self.rtt > 0.25:
                    self.eff_q = max(30, self.eff_q - 6)
                elif self.rtt < 0.09 and self.eff_q < self.target_q:
                    self.eff_q = min(self.target_q, self.eff_q + 2)
        elif t == "caps":
            self.client_h264 = bool(msg.get("h264"))
            t0 = time.monotonic()
            while (RUNTIME.get("video") or {}).get("pending") and time.monotonic() - t0 < 10:
                await asyncio.sleep(0.2)  # host is still probing the GPU encoder
            await self.video_restart()
            await self.send_video_status()
        elif t == "action":
            await self.do_action(str(msg.get("a", "")))
        elif t == "keyreq":
            # client's decoder stalled and was flushed: restart the stream so it starts on a fresh keyframe
            if self.video and time.monotonic() - self.last_keyreq > 1.0:
                self.last_keyreq = time.monotonic()
                log.info("Keyframe requested by %s (decoder stall)", self.name)
                await self.video_restart()
        elif t == "vfail_client":
            if self.video:
                await self.video_stop()
                await self.video_failed(f"client decoder: {str(msg.get('why', ''))[:200]}")
        elif t == "set":
            before = self.video_params()
            if msg.get("video") in ("auto", "jpeg"):
                self.codec_pref = msg["video"]
                before = None  # force a restart decision
            if msg.get("mode") in ("eco", "auto", "normal"):
                self.mode = msg["mode"]
            if "scale" in msg:
                self.scale = min(max(float(msg["scale"]), 0.25), 1.0)
            if "quality" in msg:
                self.target_q = self.eff_q = min(max(int(msg["quality"]), 20), 95)
                self.brc.set_max(kbps_for_quality(self.target_q))
            if "monitor" in msg:
                self.monitor = max(1, min(int(msg["monitor"]), max(1, len(self.mons))))
                await self.send_json({"t": "mon", "monitor": self.monitor, **self.mon()})
            if before is None or (self.video and self.video_params() != before):
                await self.video_restart()
                await self.send_video_status()
            await asyncio.to_thread(self.save_prefs)
            self.kick()
        elif t == "pause":
            self.paused = bool(msg.get("v"))
            if self.paused:
                await self.video_stop()
            else:
                await self.video_restart()
                self.kick()
        elif t == "clip_get":
            try:
                text = await asyncio.to_thread(pyperclip.paste)
            except Exception as e:
                text = None
                log.warning("clipboard read failed: %s", e)
            await self.send_json({"t": "clip", "text": text, "auto": bool(msg.get("auto"))})
        elif t == "clip_set":
            text = str(msg.get("text", ""))[:1_000_000]
            ok = True
            try:
                await asyncio.to_thread(pyperclip.copy, text)
            except Exception as e:
                ok = False
                log.warning("clipboard write failed: %s", e)
            if not msg.get("quiet"):
                await self.send_json({"t": "clip_set_ok", "ok": ok, "n": len(text)})
        elif t == "ping":  # connection readout: the client times the round trip
            await self.send_json({"t": "pong", "ts": msg.get("ts")})
        elif t == "refresh":
            await self.send_info()
            self.kick()

    async def do_action(self, a: str):
        """Things that can't (or shouldn't) be sent as injected keys."""
        if not IS_WIN or self.local_blocked():
            return
        try:
            if a == "lock":
                ctypes.windll.user32.LockWorkStation()  # injected Win+L is ignored by Windows
            elif a == "taskmgr":
                os.startfile("taskmgr.exe")  # type: ignore[attr-defined]  # ShellExecute handles its auto-elevation
            else:
                return
            log.info("Action %s by %s", a, self.name)
        except OSError as e:
            log.warning("action %s failed: %s", a, e)

    async def reader(self):
        try:
            while True:
                data = await self.ws.receive_text()
                try:
                    msg = json.loads(data)
                except ValueError:
                    continue
                try:
                    await self.handle(msg)
                except (KeyError, TypeError, ValueError) as e:
                    log.debug("bad msg %r: %s", data[:200], e)
        finally:
            self.release_all()  # disconnect = never leave Ctrl/Shift/Alt or a mouse button held

    # --- outbound ---------------------------------------------------------------------
    async def send_shape(self, shape):
        if shape is None:
            await self.send_json({"t": "cshape", "id": None})  # unknown: client uses its own pointer
        elif shape[0] == "none":
            await self.send_json({"t": "cshape", "id": "none"})
        else:
            key, png, hx, hy = shape
            msg = {"t": "cshape", "id": key, "hx": hx, "hy": hy}
            if key not in self.shapes_sent:
                self.shapes_sent.add(key)
                msg["png"] = png
            await self.send_json(msg)

    async def send_stats(self):
        now = time.monotonic()
        if now - self._net_at >= 10:
            self._net_at = now
            try:
                self.net = await asyncio.to_thread(tailscale_path, self.ip)
            except Exception:
                self.net = {"path": None, "relay": ""}
        await self.send_json({"t": "hstats", "kbps": self.brc.kbps if self.video else None, "max": self.brc.max,
                              "dropped": self.v_dropped, "rtt": round(self.rtt * 1000), **self.net})

    async def sender(self):
        loop = asyncio.get_running_loop()
        last_cur = None
        last_shape = object()
        last_brc = last_stats = 0.0
        while not self.closed:
            t0 = loop.time()
            if not self.paused:
                # stale-ack guard: never deadlock if the client dropped an ack
                while self.inflight and time.monotonic() - self.inflight[0] > 2.0:
                    self.inflight.popleft()
                if self.video is None and len(self.inflight) < 2:
                    force, self.force = self.force, False
                    frame = await self.cap.grab(self.monitor, self.scale, self.eff_q, self.target_q, force)
                    if frame:
                        self.inflight.append(time.monotonic())
                        await self.send_bytes(frame)
                lb = self.local_blocked()
                if lb != self.local_on:
                    self.local_on = lb
                    await self.send_json({"t": "local", "v": lb})
                cur = INPUT.cursor()
                if cur != last_cur:
                    last_cur = cur
                    await self.send_json({"t": "cur", "x": cur[0], "y": cur[1]})
                shape = CURSORS.current()
                if shape != last_shape:
                    last_shape = shape
                    await self.send_shape(shape)
                now = time.monotonic()
                if self.video is not None and now - last_brc >= 0.5:
                    last_brc = now
                    new = self.brc.tick(now, self.rtt, len(self.inflight), self.v_dropped)
                    if new is not None and self.video is not None:
                        log.info("Bitrate -> %d kbps for %s (rtt %.0f ms, %d waiting)", new, self.name,
                                 self.rtt * 1000, len(self.inflight))
                        await self.video_restart()
                        self.brc.reset_clock(time.monotonic())
                        await asyncio.to_thread(prefs().update, self.name, kbps=new)
                if now - last_stats >= 2.0:
                    last_stats = now
                    await self.send_stats()
            interval = 1.0 / max(0.5, self.fps())
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=max(0.0, interval - (loop.time() - t0)))
            except asyncio.TimeoutError:
                pass
            self.wake.clear()

    async def run(self):
        if self.cfg.get("local_priority"):
            WATCHER.acquire()
        try:
            await self._run()
        finally:
            if self.cfg.get("local_priority"):
                WATCHER.release()

    async def _run(self):
        await asyncio.to_thread(self.apply_prefs)
        await self.send_info()
        await self.send_json({"t": "mon", "monitor": self.monitor, **self.mon()})
        rd = asyncio.create_task(self.reader())
        sd = asyncio.create_task(self.sender())
        try:
            await asyncio.wait({rd, sd}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            self.closed = True
            for task in (rd, sd):
                task.cancel()
            await asyncio.gather(rd, sd, return_exceptions=True)
            await self.video_stop()
            self.release_all()
            self.cap.close()


# =========================================================================================
# App
# =========================================================================================
def create_app(cfg: dict) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    allow = Allowlist(cfg["allowed"])
    limiter = LoginLimiter()
    state = {"active": None, "enabled": True, "loop": None, "on_event": None}

    def client_ip(conn) -> str:
        return conn.client.host if conn.client else ""

    def device_ok(ip: str) -> bool:
        """allowed_devices: only these Tailscale device names may connect (looked up live, so IP changes are fine)."""
        names = {d.lower() for d in cfg.get("allowed_devices") or []}
        if not names or ip in ("127.0.0.1", "::1"):
            return True
        node = tailscale_lookup_ip(ip) or tailscale_lookup_ip(ip, max_age=3)
        return bool(node) and node["name"].lower() in names

    def who(ip: str) -> str:
        if ip in ("127.0.0.1", "::1"):
            return "this PC"
        node = tailscale_lookup_ip(ip, max_age=60)
        return f"{node['name']} ({ip})" if node else ip

    async def permitted(ip: str) -> bool:
        return allow.ok(ip) and await asyncio.to_thread(device_ok, ip)

    @app.middleware("http")
    async def ip_guard(request: Request, call_next):
        ip = client_ip(request)
        if not await permitted(ip):
            log.warning("BLOCKED http %s %s", ip, request.url.path)
            return PlainTextResponse("Forbidden", status_code=403)
        resp = await call_next(request)
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        return resp

    @app.get("/")
    async def index(request: Request):
        if not check_token(cfg, request.cookies.get(COOKIE)):
            return RedirectResponse("/login", status_code=303)
        return HTMLResponse(CLIENT_HTML, headers={"Cache-Control": "no-store"})

    @app.get("/login")
    async def login_page():
        return HTMLResponse(LOGIN_HTML, headers={"Cache-Control": "no-store"})

    @app.post("/api/login")
    async def login(request: Request):
        ip = client_ip(request)
        wait = limiter.locked(ip)
        if wait:
            return JSONResponse({"ok": False, "error": f"Locked out. Try again in {int(wait) + 1}s."}, 429)
        try:
            pin = str((await request.json()).get("pin", ""))
        except Exception:
            pin = ""
        if not hmac.compare_digest(pin.encode(), cfg["pin"].encode()):
            limiter.fail(ip)
            log.warning("LOGIN FAIL from %s", await asyncio.to_thread(who, ip))
            return JSONResponse({"ok": False, "error": "Wrong PIN."}, 401)
        limiter.success(ip)
        log.info("LOGIN OK from %s", await asyncio.to_thread(who, ip))
        resp = JSONResponse({"ok": True})
        resp.set_cookie(COOKIE, make_token(cfg), max_age=cfg["session_days"] * 86400,
                        httponly=True, samesite="strict", path="/")
        return resp

    @app.post("/api/logout")
    async def logout():
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(COOKIE, path="/")
        return resp

    @app.get("/favicon.ico")
    async def favicon():
        return Response(status_code=204)

    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket):
        ip = client_ip(ws)
        if not await permitted(ip):
            log.warning("BLOCKED ws %s", ip)
            await ws.close(code=1008)
            return
        # cross-site WebSocket hijack guard
        origin, host = ws.headers.get("origin"), ws.headers.get("host")
        if origin and host and origin.split("://", 1)[-1] != host:
            log.warning("BLOCKED ws bad origin %s from %s", origin, ip)
            await ws.close(code=1008)
            return
        state["loop"] = asyncio.get_running_loop()
        await ws.accept()
        if not check_token(cfg, ws.cookies.get(COOKIE)):
            await ws.close(code=4401)
            return
        if not state["enabled"]:
            log.info("REFUSED (paused) %s", ip)
            await ws.close(code=4503)
            return
        prev = state["active"]
        if prev is not None:
            log.info("Session from %s taken over by %s", prev.ip, ip)
            try:
                await prev.ws.close(code=4000)
            except Exception:
                pass
        sess = Session(ws, cfg, ip)
        sess.name = await asyncio.to_thread(who, ip)
        state["active"] = sess
        log.info("STREAM open  %s", sess.name)
        fire("open", sess.name)
        try:
            await sess.run()
        except WebSocketDisconnect:
            pass
        except Exception as e:
            log.warning("stream error %s: %s", ip, e)
        finally:
            ended = state["active"] is sess
            if ended:
                state["active"] = None
            log.info("STREAM close %s", sess.name)
            fire("close", sess.name)
            if ended and cfg.get("lock_on_disconnect") and IS_WIN:
                ctypes.windll.user32.LockWorkStation()
            try:
                await ws.close()
            except Exception:
                pass

    def fire(kind, ip):
        cb = state.get("on_event")
        if cb:
            try:
                cb(kind, ip)
            except Exception as e:
                log.debug("on_event failed: %s", e)

    def kick(code: int) -> bool:
        """Close the active stream from any thread (tray). code 4401 -> client re-logs in."""
        sess, loop = state["active"], state.get("loop")
        if sess is None or loop is None:
            return False
        asyncio.run_coroutine_threadsafe(sess.ws.close(code=code), loop)
        return True

    state["kick"] = kick
    app.state.rd = state
    return app


# =========================================================================================
# Startup helpers
# =========================================================================================
def local_ipv4s() -> list[str]:
    ips = set()
    try:
        ips.update(socket.gethostbyname_ex(socket.gethostname())[2])
    except Exception:
        pass
    return sorted(ips)


def can_bind(ip: str, port: int) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind((ip, port))
        return True
    except OSError:
        return False


def resolve_paths() -> None:
    """Config/log live in %APPDATA%\\RemoteDesktopHost so the PIN survives moving/re-downloading the app.
    A config sitting next to the script/exe (older versions) is migrated once."""
    global CONFIG_PATH, LOG_PATH, DATA_DIR
    here = Path(sys.executable).parent if FROZEN else APP_DIR
    data = Path(os.environ.get("APPDATA") or str(here)) / "RemoteDesktopHost"
    data.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH, LOG_PATH, DATA_DIR = data / "remote_host_config.json", data / "remote_host.log", data
    legacy = here / "remote_host_config.json"
    if not CONFIG_PATH.exists() and legacy.exists():
        shutil.copy2(legacy, CONFIG_PATH)


def setup_logging(console: bool) -> None:
    handlers = [logging.handlers.RotatingFileHandler(LOG_PATH, maxBytes=1_000_000, backupCount=2, encoding="utf-8")]
    if console:
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(message)s", datefmt="%H:%M:%S",
                        handlers=handlers)


def message_box(text: str, error: bool = False) -> None:
    if IS_WIN:
        ctypes.windll.user32.MessageBoxW(None, text, "Remote Host", (0x10 if error else 0x40) | 0x40000)
    else:
        print(text)


_MUTEX = None


def single_instance(wait_s: float = 0) -> bool:
    """Named mutex. wait_s > 0 (after an update) waits for the old version to let go."""
    global _MUTEX
    if not IS_WIN:
        return True
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    k32.CreateMutexW.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    t0 = time.time()
    while True:
        _MUTEX = k32.CreateMutexW(None, False, "Local\\RemoteDesktopHost_singleton")
        if ctypes.get_last_error() != 183:  # ERROR_ALREADY_EXISTS
            return True
        k32.CloseHandle(_MUTEX)
        _MUTEX = None
        if time.time() - t0 >= wait_s:
            return False
        time.sleep(0.25)


def release_instance() -> None:
    global _MUTEX
    if IS_WIN and _MUTEX:
        ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(_MUTEX))
        _MUTEX = None


# --- Start with Windows (HKCU Run key, no admin needed) ----------------------------------
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "RemoteDesktopHost"


def autostart_command() -> str:
    if FROZEN:
        return f'"{sys.executable}" --host'
    pyw = Path(sys.executable).with_name("pythonw.exe")
    return f'"{pyw if pyw.exists() else sys.executable}" "{Path(__file__).resolve()}" --tray'


def autostart_get() -> str | None:
    if not IS_WIN:
        return None
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            return winreg.QueryValueEx(k, RUN_NAME)[0]
    except OSError:
        return None


def autostart_set(on: bool) -> None:
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, autostart_command())
        else:
            try:
                winreg.DeleteValue(k, RUN_NAME)
            except FileNotFoundError:
                pass


def make_server(app, bind: str, port: int):
    try:  # newer uvicorn: sans-io backend (the legacy one prints a deprecation warning)
        import uvicorn.protocols.websockets.websockets_sansio_impl  # noqa: F401
        ws_impl = "websockets-sansio"
    except Exception:
        ws_impl = "websockets"
    config = uvicorn.Config(app, host=bind, port=port, log_level="warning", access_log=False, log_config=None,
                            ws_max_size=4 * 1024 * 1024, ws=ws_impl, timeout_graceful_shutdown=2)
    return uvicorn.Server(config)


def tray_image(status: str, size: int = 64):
    """Monitor glyph drawn at runtime (no bundled assets). status: idle | live | paused."""
    from PIL import ImageDraw
    colour = {"idle": (79, 140, 255), "live": (51, 204, 102), "paused": (128, 128, 128)}[status]
    s = size / 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([4 * s, 8 * s, 60 * s, 46 * s], radius=6 * s, fill=(30, 32, 38, 255),
                        outline=(220, 220, 220, 255), width=max(1, int(3 * s)))
    d.rounded_rectangle([10 * s, 14 * s, 54 * s, 40 * s], radius=3 * s, fill=colour + (255,))
    d.rectangle([28 * s, 46 * s, 36 * s, 53 * s], fill=(220, 220, 220, 255))
    d.rounded_rectangle([18 * s, 52 * s, 46 * s, 58 * s], radius=2 * s, fill=(220, 220, 220, 255))
    return img


RUNTIME: dict = {"ts_ip": None, "ts_name": None, "video": {"ok": False, "error": "not probed"}}


def public_url(port: int) -> str:
    return f"http://{RUNTIME['ts_ip'] or '127.0.0.1'}:{port}"


def detect_tailscale(cfg) -> tuple[str | None, str | None]:
    """(ip, device name) of this PC on Tailscale. Asks the tailscale CLI, falls back to a 100.64/10 interface."""
    me = tailscale_self(max_age=0)
    if me and me["ip"]:
        return me["ip"], me["name"]
    for i in local_ipv4s():
        if ipaddress.ip_address(i) in ipaddress.ip_network("100.64.0.0/10"):
            return i, None
    v = cfg.get("tailscale_ip")
    return (v if v and v != "auto" else None), None


def start_video_probe(cfg) -> None:
    """Find a working hardware encoder in the background (first session waits for it, max 10 s)."""
    if cfg.get("video") == "jpeg":
        RUNTIME["video"] = {"ok": False, "error": "disabled in config (video: jpeg)"}
        return
    RUNTIME["video"] = {"pending": True}

    def work():
        res = probe_video(find_ffmpeg(cfg.get("ffmpeg_path", "")), cfg.get("video_encoders") or None)
        RUNTIME["video"] = res
        if res.get("ok"):
            log.info("Video: hardware H.264 via %s", res["encoder"])
        else:
            log.info("Video: JPEG (%s)%s", res.get("error"), f" {res.get('tried')}" if res.get("tried") else "")
    threading.Thread(target=work, daemon=True, name="video-probe").start()


def video_text(_=None) -> str:
    v = RUNTIME.get("video") or {}
    if v.get("pending"):
        return "Video: checking GPU encoder..."
    return f"Video: H.264 ({v['encoder']})" if v.get("ok") else f"Video: JPEG ({v.get('error', 'H.264 off')})"[:100]


def prepare(args) -> tuple[dict, str, int]:
    cfg = load_config()
    if args.pin:
        cfg["pin"] = args.pin
        save_config(cfg)
    port = args.port or int(cfg["port"])
    bind = args.bind or cfg["bind"]
    RUNTIME["ts_ip"], RUNTIME["ts_name"] = detect_tailscale(cfg)
    if bind == "tailscale":
        bind = RUNTIME["ts_ip"] or "0.0.0.0"
    if getattr(args, "post_update", False):  # old version may still be releasing the port
        t0 = time.time()
        while not can_bind(bind if bind != "0.0.0.0" else "0.0.0.0", port) and time.time() - t0 < 15:
            time.sleep(0.25)
    if bind not in ("0.0.0.0", "127.0.0.1") and not can_bind(bind, port):
        log.warning("Can't bind %s:%s (Tailscale down / IP changed?). Falling back to 0.0.0.0", bind, port)
        bind = "0.0.0.0"
    if cfg.get("low_priority"):
        set_low_priority()
    start_video_probe(cfg)
    # keep the autostart entry pointing at wherever the app lives now
    cur = autostart_get()
    if cur and cur != autostart_command():
        try:
            autostart_set(True)
        except OSError:
            pass
    return cfg, bind, port


# =========================================================================================
# Console mode
# =========================================================================================
def run_console(args) -> int:
    cfg, bind, port = prepare(args)
    ips = local_ipv4s()
    ts_ips = [i for i in ips if ipaddress.ip_address(i) in ipaddress.ip_network("100.64.0.0/10")]
    print(f"\n  Remote host v{__version__} running  (Ctrl+C to stop)")
    if RUNTIME["ts_ip"]:
        print(f"    Tailscale : {public_url(port)}   ({RUNTIME['ts_name'] or 'this PC'})")
    else:
        print(f"    [!] Tailscale not detected (not installed/running?). Tailscale IPs seen: {ts_ips or 'none'}")
    for i in ips:
        if i != RUNTIME["ts_ip"] and bind == "0.0.0.0":
            print(f"    Other     : http://{i}:{port}")
    print(f"    Bound to  : {bind}:{port}")
    print(f"    PIN       : {cfg['pin']}")
    print(f"    Allowed   : {', '.join(cfg['allowed']) or 'EVERYONE'}"
          + (f"  + devices: {', '.join(cfg['allowed_devices'])}" if cfg.get("allowed_devices") else ""))
    print(f"    Config    : {CONFIG_PATH}")
    print(f"    Log       : {LOG_PATH}\n")
    if not IS_WIN:
        print("[!] Not Windows: input injection disabled (capture only).")
    make_server(create_app(cfg), bind, port).run()
    return 0


# =========================================================================================
# Tray mode (default for RemoteHost.exe)
# =========================================================================================
class UpdateProgress:
    """Small always-on-top window that shows what the updater is doing.
    Runs its own tkinter thread (pystray owns the main thread). If tkinter isn't available it does nothing
    and the updater falls back to tray notifications."""

    def __init__(self, title: str):
        import queue
        self.q: "queue.Queue" = queue.Queue()
        self.ok = False
        self._ready = threading.Event()
        threading.Thread(target=self._run, args=(title,), daemon=True, name="update-ui").start()
        self._ready.wait(3)

    def _run(self, title: str):
        import queue
        try:
            import tkinter as tk
            from tkinter import ttk
            root = tk.Tk()
            root.title("Remote Host update")
            root.resizable(False, False)
            root.attributes("-topmost", True)
            root.protocol("WM_DELETE_WINDOW", lambda: None)  # don't let it be closed half-way
            frm = ttk.Frame(root, padding=18)
            frm.pack(fill="both", expand=True)
            ttk.Label(frm, text=title, font=("Segoe UI", 11, "bold")).pack(anchor="w")
            label = ttk.Label(frm, text="Starting...", width=52)
            label.pack(anchor="w", pady=(10, 8))
            bar = ttk.Progressbar(frm, length=380, mode="determinate", maximum=100)
            bar.pack(fill="x")
            ttk.Label(frm, text="The viewer is disconnected for a few seconds. If anything fails, the old version "
                                "comes back automatically.", wraplength=380, foreground="#666").pack(anchor="w", pady=(10, 0))
            root.update_idletasks()
            w, h = root.winfo_width(), root.winfo_height()
            root.geometry(f"+{(root.winfo_screenwidth() - w) // 2}+{(root.winfo_screenheight() - h) // 3}")
            state = {"spin": False}

            def poll():
                try:
                    while True:
                        cmd = self.q.get_nowait()
                        if cmd[0] == "close":
                            root.destroy()
                            return
                        text, pct = cmd[1], cmd[2]
                        label.config(text=text)
                        if pct is None and not state["spin"]:
                            bar.config(mode="indeterminate")
                            bar.start(12)
                            state["spin"] = True
                        elif pct is not None:
                            if state["spin"]:
                                bar.stop()
                                bar.config(mode="determinate")
                                state["spin"] = False
                            bar["value"] = pct
                except queue.Empty:
                    pass
                root.after(80, poll)

            self.ok = True
            self._ready.set()
            poll()
            root.mainloop()
        except Exception as e:  # no tkinter / no display: silently fall back to notifications
            log.debug("update window unavailable: %s", e)
            self.ok = False
            self._ready.set()

    def set(self, text: str, pct: float | None = None):
        log.info("Update: %s", text)
        if self.ok:
            self.q.put(("set", text, pct))

    def close(self, delay: float = 0):
        if self.ok:
            if delay:
                time.sleep(delay)
            self.q.put(("close",))


def ask_yes_no(text: str) -> bool:
    if not IS_WIN:
        return False
    return ctypes.windll.user32.MessageBoxW(None, text, "Remote Host", 0x04 | 0x20 | 0x40000) == 6  # IDYES


def update_settings(cfg) -> tuple[str, str | None]:
    return (cfg.get("github_repo") or GITHUB_REPO), (cfg.get("github_token") or None)


def run_tray(args) -> int:
    import webbrowser

    try:
        import pystray
    except ImportError:
        message_box("pystray is missing.\n\npip install pystray", error=True)
        return 1

    cfg, bind, port = prepare(args)
    app = create_app(cfg)
    st = app.state.rd
    srv: dict = {}

    def start_server() -> bool:
        srv["server"] = make_server(app, bind, port)
        srv["th"] = threading.Thread(target=srv["server"].run, name="uvicorn", daemon=True)
        srv["th"].start()
        t0 = time.time()
        while not srv["server"].started and srv["th"].is_alive() and time.time() - t0 < 15:
            time.sleep(0.05)
        return bool(srv["server"].started)

    def stop_server():
        st["kick"](1012)
        srv["server"].should_exit = True
        srv["th"].join(timeout=6)

    if not start_server():
        message_box(f"Remote Host couldn't start on {bind}:{port}.\n\nIs port {port} already in use "
                    f"(another copy, or StartRemoteHost.bat)?\n\nLog: {LOG_PATH}", error=True)
        return 1

    url = public_url(port)
    log.info("Tray host v%s on %s:%s (%s)", __version__, bind, port, url)
    busy = {"update": False}

    def status_key():
        return "paused" if not st["enabled"] else ("live" if st["active"] else "idle")

    def status_text(_=None):
        if busy["update"]:
            return "Updating..."
        if not st["enabled"]:
            return "Paused: not accepting connections"
        if st["active"]:
            return f"Streaming to {st['active'].name}"
        return "Idle: waiting for a connection"

    def notify(text):
        try:
            icon.notify(text, "Remote Host")
        except Exception:
            pass

    def refresh():
        icon.icon = tray_image(status_key())
        icon.title = f"Remote Host: {status_text()}"[:127]
        icon.update_menu()

    def on_event(kind, who):
        refresh()
        if kind == "open":
            notify(f"{who} connected and is viewing this PC.")

    st["on_event"] = on_event

    def copy(text):
        try:
            pyperclip.copy(text)
        except Exception:
            pass

    def toggle_cfg(key, after=None):
        def _t(_icon, _item):
            cfg[key] = not cfg.get(key)
            save_config(cfg)
            log.info("%s -> %s (tray)", key, cfg[key])
            if after:
                after()
            refresh()
        return _t

    def toggle_enabled(_icon, _item):
        st["enabled"] = not st["enabled"]
        if not st["enabled"]:
            st["kick"](4503)
        log.info("Connections %s from tray", "enabled" if st["enabled"] else "PAUSED")
        refresh()

    def new_pin(_icon, _item):
        cfg["pin"] = f"{secrets.randbelow(10**8):08d}"
        save_config(cfg)
        st["kick"](4401)  # PIN is in the cookie key -> every session is now logged out
        log.info("PIN changed from tray")
        copy(cfg["pin"])
        refresh()
        notify(f"New PIN {cfg['pin']} (copied). All clients logged out.")

    def toggle_autostart(_icon, _item):
        try:
            autostart_set(not autostart_get())
        except OSError as e:
            message_box(f"Couldn't change startup setting:\n{e}", error=True)
        refresh()

    def open_path(p):
        try:
            os.startfile(str(p))  # type: ignore[attr-defined]
        except Exception as e:
            message_box(f"Couldn't open {p}:\n{e}", error=True)

    # --- allowed Tailscale devices ------------------------------------------------------
    def set_devices(names):
        cfg["allowed_devices"] = sorted(set(names), key=str.lower)
        save_config(cfg)
        log.info("allowed_devices -> %s", cfg["allowed_devices"] or "any tailnet device")
        cur = st["active"]
        if cur and cfg["allowed_devices"] and not any(cur.name.lower().startswith(n.lower() + " ")
                                                      for n in cfg["allowed_devices"]):
            st["kick"](4001)
        refresh()

    def device_items():
        items = [Item("Any device on my Tailscale network", lambda: set_devices([]),
                      checked=lambda _: not cfg.get("allowed_devices"), radio=True), Menu.SEPARATOR]
        peers = tailscale_peers(max_age=10)
        if not peers:
            items.append(Item("(Tailscale not found or no other devices)", None, enabled=False))
        # pystray only accepts actions taking 0-2 args, so build closures instead of default-arg lambdas
        def toggler(n):
            def _toggle():
                cur = set(cfg.get("allowed_devices") or [])
                hit = next((d for d in cur if d.lower() == n.lower()), None)
                set_devices(cur - {hit} if hit else cur | {n})
            return _toggle

        def checker(n):
            return lambda _item: n.lower() in {d.lower() for d in cfg.get("allowed_devices") or []}

        for p in peers:
            label = f"{p['name']}  {'(online)' if p['online'] else '(offline)'}{'  ' + p['os'] if p['os'] else ''}"
            items.append(Item(label, toggler(p["name"]), checked=checker(p["name"])))
        seen = {p["name"].lower() for p in peers}
        for d in cfg.get("allowed_devices") or []:  # allowed but not currently in the tailnet list
            if d.lower() not in seen:
                items.append(Item(f"{d}  (not seen)", toggler(d), checked=checker(d)))
        return items

    # --- updates --------------------------------------------------------------------------
    def check_updates(manual: bool):
        def work():
            if busy["update"]:
                return
            repo, token = update_settings(cfg)
            try:
                info = check_latest(repo, token)
            except UpdateError as e:
                if manual:
                    message_box(f"Couldn't check for updates:\n\n{e}", error=True)
                else:
                    log.info("update check failed: %s", e)
                return
            if not info["newer"]:
                if manual:
                    message_box(f"You're up to date (v{__version__}).")
                return
            if not manual:
                notify(f"Update available: v{info['version']}. Right-click the tray icon > Check for updates.")
                return
            if not FROZEN:
                if ask_yes_no(f"v{info['version']} is available (you have v{__version__}).\n\n"
                              "You're running from source, so update with git pull or the release zip.\n\n"
                              "Open the release page?"):
                    webbrowser.open(info["url"])
                return
            if ask_yes_no(f"Update Remote Host v{__version__} -> v{info['version']}?\n\n"
                          "The current viewer is disconnected for a few seconds. The new version is verified "
                          "and tested first, and if it doesn't start, the update rolls back automatically."):
                install_update(info, token)
        threading.Thread(target=work, daemon=True, name="update").start()

    def install_update(info, token):
        exe = Path(sys.executable)
        new = exe.with_name(exe.stem + ".new" + exe.suffix)
        busy["update"] = True
        refresh()
        ui = UpdateProgress(f"Updating Remote Desktop  v{__version__}  \u2192  v{info['version']}")
        asset = update_asset(info, "host")
        if not ui.ok:
            notify(f"Downloading v{info['version']}...")
        last = {"pct": -1}

        def progress(frac):
            pct = int(frac * 100)
            if pct != last["pct"]:
                last["pct"] = pct
                size = info["assets"].get(asset, {}).get("size", 0)
                ui.set(f"Downloading... {pct}%  ({frac * size / 1e6:.0f} / {size / 1e6:.0f} MB)", pct * 0.6)
        try:
            ui.set("Connecting to GitHub...", 0)
            download_asset(info, asset, new, token, progress=progress)
            ui.set("Download verified (SHA-256 matches). Testing the new version...", None)
            self_test(new, info["version"])
        except (UpdateError, OSError) as e:
            new.unlink(missing_ok=True)
            busy["update"] = False
            refresh()
            log.warning("update aborted before install: %s", e)
            ui.set(f"Cancelled, nothing was changed: {e}", 0)
            ui.close(delay=2.5)
            message_box(f"Update cancelled, nothing was changed:\n\n{e}", error=True)
            return
        log.info("Installing v%s", info["version"])
        ui.set("New version passed its self-test. Stopping the server...", 70)
        stop_server()
        release_instance()
        backup = None
        try:
            ui.set("Installing (keeping a backup of the current version)...", 80)
            backup = swap_in(exe, new)
            ui.set(f"Starting v{info['version']} and waiting for it to report ready...", None)
            handshake = new_token()
            proc = launch(exe, ["--host", "--post-update", handshake])
            if wait_ready(DATA_DIR, proc, info["version"], token=handshake):
                log.info("Update to v%s succeeded; exiting old version", info["version"])
                ui.set(f"Updated to v{info['version']}. Done!", 100)
                ui.close(delay=1.2)
                busy["done"] = True
                icon.stop()
                return
            ui.set("The new version didn't start properly. Rolling back...", None)
            log.warning("New version didn't report ready (exit code %s); rolling back", proc.poll())
            try:
                proc.kill()
            except Exception:
                pass
            time.sleep(1)
            swap_back(exe, backup)
            backup = None
            err = "The new version didn't start properly."
        except Exception as e:  # swap failed
            log.exception("update install failed")
            err = str(e)
            if backup is not None:
                try:
                    swap_back(exe, backup)
                except OSError:
                    pass
        single_instance(wait_s=5)
        ok = start_server()
        busy["update"] = False
        refresh()
        ui.set(f"Rolled back to v{__version__}." + ("" if ok else " (server didn't restart)"), 0)
        ui.close(delay=2.0)
        message_box(f"Update failed and was rolled back to v{__version__}.\n\n{err}"
                    + ("" if ok else f"\n\n[!] The server couldn't restart. Quit and reopen Remote Host."), error=True)

    def recheck_video():
        """After installing FFmpeg: click the 'Video: JPEG (...)' line to probe again without restarting."""
        start_video_probe(cfg)
        refresh()

        def report():
            for _ in range(60):
                if not (RUNTIME.get("video") or {}).get("pending"):
                    break
                time.sleep(0.5)
            refresh()
            notify(video_text() + ("" if RUNTIME["video"].get("ok") else
                                   "\nInstall FFmpeg: winget install Gyan.FFmpeg, then click this line again."))
        threading.Thread(target=report, daemon=True).start()

    def open_client():
        try:
            spawn_role("client")
        except OSError as e:
            message_box(f"Couldn't open the Remote Desktop window:\n{e}", error=True)

    def watch_stop_request():
        """The client's 'Host this PC: off' switch drops a file here; quit cleanly when it appears."""
        flag = DATA_DIR / STOP_REQUEST
        while True:
            time.sleep(1.5)
            if flag.exists():
                try:
                    flag.unlink()
                except OSError:
                    pass
                log.info("Hosting switched off from the client window")
                icon.stop()
                return

    def quit_app(_icon, _item):
        icon.stop()

    Item, Menu = pystray.MenuItem, pystray.Menu
    ts_line = f"Tailscale: {RUNTIME['ts_name'] or 'this PC'} ({RUNTIME['ts_ip']})" if RUNTIME["ts_ip"] \
        else "Tailscale: not detected"
    menu = Menu(
        Item(lambda _: f"Remote Host v{__version__}", None, enabled=False),
        Item(status_text, None, enabled=False),
        Item(ts_line, None, enabled=False),
        Item(video_text, lambda: recheck_video(), enabled=lambda _: not (RUNTIME.get("video") or {}).get("ok")
             and not (RUNTIME.get("video") or {}).get("pending")),
        Menu.SEPARATOR,
        Item(lambda _: f"Copy PIN  ({cfg['pin']})", lambda: copy(cfg["pin"])),
        Item(f"Copy URL  ({url})", lambda: copy(url), default=True),
        Item("New PIN (logs everyone out)", new_pin),
        Menu.SEPARATOR,
        Item("Accept connections", toggle_enabled, checked=lambda _: st["enabled"]),
        Item("Disconnect current viewer", lambda: st["kick"](4001), enabled=lambda _: st["active"] is not None),
        Item("Allowed devices", Menu(device_items)),
        Menu.SEPARATOR,
        Item("Pause remote input while I use this PC", toggle_cfg("local_priority"),
             checked=lambda _: bool(cfg.get("local_priority"))),
        Item("Lock this PC when the viewer disconnects", toggle_cfg("lock_on_disconnect"),
             checked=lambda _: bool(cfg.get("lock_on_disconnect"))),
        Item("Start with Windows", toggle_autostart, checked=lambda _: bool(autostart_get())),
        Menu.SEPARATOR,
        Item("Connect to another PC...", lambda: open_client(), visible=can_spawn_roles()),
        Menu.SEPARATOR,
        Item("Check for updates...", lambda: check_updates(True), enabled=lambda _: not busy["update"]),
        Item("Open locally (test)", lambda: webbrowser.open(f"http://127.0.0.1:{port}")),
        Item("Open config file", lambda: open_path(CONFIG_PATH)),
        Item("Open log", lambda: open_path(LOG_PATH)),
        Menu.SEPARATOR,
        Item("Quit", quit_app),
    )
    icon = pystray.Icon("RemoteDesktopHost", tray_image("idle"), "Remote Host: idle", menu)

    def setup(_icon):
        _icon.visible = True
        (DATA_DIR / STOP_REQUEST).unlink(missing_ok=True)  # stale request from before this start
        threading.Thread(target=watch_stop_request, daemon=True, name="stop-watch").start()
        if getattr(args, "post_update", False):
            mark_ready(DATA_DIR, args.post_update if args.post_update not in (True, "1") else None)
            notify(f"Updated to v{__version__}.")
        if FROZEN:
            threading.Thread(target=cleanup_old_versions, args=(Path(sys.executable),), daemon=True).start()
        if cfg.get("update_check") and not getattr(args, "post_update", False):
            threading.Timer(20, lambda: check_updates(False)).start()

    icon.run(setup=setup)  # blocks until Quit (or a successful update)

    if not busy.get("done"):
        st["enabled"] = False
        stop_server()
    logging.shutdown()
    os._exit(0)


def run_selftest(out: str) -> int:
    """Used by the updater: prove this build starts and has every module it needs."""
    import uvicorn.protocols.websockets.websockets_sansio_impl  # noqa: F401
    if IS_WIN:
        import pystray  # noqa: F401
    with (getattr(mss, "MSS", None) or mss.mss)() as sct:
        _ = sct.monitors
    Image.new("RGB", (2, 2)).save(io.BytesIO(), "JPEG")
    Path(out).write_text(__version__, "utf-8")
    return 0


def main(argv: list[str] | None = None):
    ap = argparse.ArgumentParser(description="Lightweight remote desktop host")
    ap.add_argument("--host", action="store_true", help=argparse.SUPPRESS)  # combined-app role flag (no-op here)
    ap.add_argument("--bind", help='"0.0.0.0", "tailscale", or an IP (default from config)')
    ap.add_argument("--port", type=int)
    ap.add_argument("--pin", help="set a new PIN (saved to config)")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--tray", action="store_true", help="run as a system tray app (default for the .exe)")
    mode.add_argument("--console", action="store_true", help="run in the console (default for the script)")
    ap.add_argument("--selftest", metavar="FILE", help=argparse.SUPPRESS)
    ap.add_argument("--post-update", nargs="?", const="1", default=None, help=argparse.SUPPRESS)  # [token]
    args = ap.parse_args(argv)
    if args.selftest:
        return run_selftest(args.selftest)
    tray = args.tray or (FROZEN and not args.console)

    resolve_paths()
    setup_logging(console=not tray)
    log.info("Start v%s pid %s%s%s", __version__, os.getpid(), " (post-update)" if args.post_update else "",
             f" [inherited PyInstaller env: {sorted(k for k in os.environ if k.upper().startswith('_PYI_'))}]"
             if FROZEN and os.environ.get("PYINSTALLER_RESET_ENVIRONMENT") != "1" and args.post_update else "")
    try:  # hard crashes (access violations etc.) leave a trace instead of vanishing
        import faulthandler
        RUNTIME["crash_file"] = open(DATA_DIR / "crash.log", "a", encoding="utf-8")
        faulthandler.enable(RUNTIME["crash_file"])
    except Exception:
        pass
    if not single_instance(wait_s=20 if args.post_update else 0):
        msg = "Remote Host is already running (check the system tray)."
        message_box(msg) if tray else print(f"[!] {msg}")
        return 1
    try:
        return run_tray(args) if tray else run_console(args)
    except Exception as e:
        log.exception("fatal")
        if tray:
            message_box(f"Remote Host crashed:\n{e}\n\nLog: {LOG_PATH}", error=True)
            return 1
        raise


# =========================================================================================
# Embedded front-end
# =========================================================================================
LOGIN_HTML = r"""<!doctype html><html><head><meta charset="utf-8"><title>Remote - Login</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
html,body{height:100%;margin:0;background:#0e0f12;color:#e6e6e6;font:14px system-ui,Segoe UI,sans-serif}
body{display:flex;align-items:center;justify-content:center}
form{background:#17191e;padding:28px 30px;border-radius:10px;border:1px solid #272a31;width:260px}
h1{font-size:16px;margin:0 0 4px}p{margin:0 0 18px;color:#8b8f98;font-size:12px}
input{width:100%;box-sizing:border-box;padding:10px 12px;font-size:20px;letter-spacing:4px;text-align:center;
background:#0e0f12;color:#fff;border:1px solid #333;border-radius:6px;outline:none}
input:focus{border-color:#4f8cff}
button{margin-top:12px;width:100%;padding:10px;border:0;border-radius:6px;background:#4f8cff;color:#fff;font-weight:600;cursor:pointer}
#err{color:#ff6b6b;font-size:12px;min-height:16px;margin-top:10px}
</style></head><body>
<form id="f" autocomplete="off"><h1>Remote desktop</h1><p>Enter the PIN shown on the host console.</p>
<input id="pin" type="password" inputmode="numeric" autofocus><button>Connect</button><div id="err"></div></form>
<script>
document.getElementById('f').addEventListener('submit', async (e) => {
  e.preventDefault();
  const err = document.getElementById('err'); err.textContent = '';
  try {
    const r = await fetch('/api/login', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({pin: document.getElementById('pin').value})});
    const j = await r.json();
    if (j.ok) location.replace('/'); else err.textContent = j.error || 'Failed';
  } catch (x) { err.textContent = 'Host unreachable'; }
});
</script></body></html>"""

CLIENT_HTML = r"""<!doctype html><html><head><meta charset="utf-8"><title>Remote desktop</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bar:34px}
html,body{height:100%;margin:0;background:#000;color:#ddd;font:12px system-ui,Segoe UI,sans-serif;overflow:hidden}
#bar{height:var(--bar);display:flex;align-items:center;gap:6px;padding:0 8px;background:#15171b;border-bottom:1px solid #26292f;
  white-space:nowrap;user-select:none}
#bar.hidden{display:none}
#bar select,#bar button,#bar input{background:#22252b;color:#ddd;border:1px solid #33373f;border-radius:4px;height:24px;font:inherit}
#bar button{padding:0 8px;cursor:pointer}#bar button:hover{background:#2c3038}
#bar button.on{background:#2f5fd0;border-color:#3f6fe0;color:#fff}
#bar label{color:#8b8f98;display:flex;align-items:center;gap:4px}
#bar input[type=range]{width:80px;padding:0}
.sep{width:1px;height:18px;background:#30333a}
#stat{margin-left:auto;color:#7d828c;font-variant-numeric:tabular-nums;overflow:hidden;text-overflow:ellipsis;min-width:0;white-space:nowrap}
#net{color:#7d828c;font-variant-numeric:tabular-nums;white-space:nowrap;margin-left:10px}#net.warn{color:#e0a43a}#net.bad{color:#e06a5a}
#bar .host{max-width:180px;overflow:hidden;text-overflow:ellipsis}
#bar #keys{width:78px}
.dd{position:relative}
.ddp{display:none;position:absolute;top:30px;left:0;z-index:30;min-width:260px;flex-direction:column;gap:9px;padding:12px;
  background:#17191e;border:1px solid #30333a;border-radius:8px;box-shadow:0 8px 24px #000a}
.ddp.open{display:flex}
#bar .ddp label{justify-content:space-between;color:#aab0ba}
#bar .ddp select{min-width:120px}
.ddp .q{display:flex;align-items:center;gap:6px}#bar .ddp input[type=range]{width:110px}
.ddp .row3{display:flex;gap:6px}.ddp .row3 button{flex:1}
#ddClip button{text-align:left;height:28px}
#bar button.ddb.open{background:#2c3038;border-color:#4a4f59}
@media (max-width:1000px){.badge .bt{display:none}}
@media (max-width:820px){#stat{display:none}}@media (max-width:640px){#net{display:none}}
#dot{width:8px;height:8px;border-radius:50%;background:#c33;display:inline-block;margin-right:4px}
#wrap{position:absolute;top:var(--bar);left:0;right:0;bottom:0;display:flex;align-items:center;justify-content:center}
#wrap.full{top:0}
#wrap.scroll{overflow:auto;align-items:flex-start;justify-content:flex-start}
#stage{position:relative;line-height:0;flex:none}
#ov{position:absolute;left:0;top:0;pointer-events:none}
#bar select:disabled{opacity:.45}
#cv{outline:none;cursor:default;image-rendering:auto;background:#000}
#cv.view{cursor:not-allowed}
#show{position:fixed;top:2px;right:2px;display:none;z-index:5;opacity:.4;background:#22252b;color:#ddd;border:1px solid #333;border-radius:4px;cursor:pointer}
#show:hover{opacity:1}
#msg{position:absolute;left:50%;top:40%;transform:translate(-50%,-50%);background:#17191edd;padding:14px 18px;border-radius:8px;display:none;text-align:center}
#clipPanel{position:fixed;top:calc(var(--bar) + 6px);right:8px;width:380px;background:#17191e;border:1px solid #30333a;border-radius:8px;padding:10px;display:none;z-index:10}
#clipPanel textarea{width:100%;box-sizing:border-box;height:140px;background:#0e0f12;color:#ddd;border:1px solid #333;border-radius:4px;font:12px Consolas,monospace}
#clipPanel .row{display:flex;gap:6px;margin-top:6px;justify-content:flex-end}
#clipPanel button{background:#22252b;color:#ddd;border:1px solid #33373f;border-radius:4px;height:24px;padding:0 10px;cursor:pointer}
#msg button{margin:10px 4px 0;padding:6px 14px;background:#2f5fd0;color:#fff;border:0;border-radius:5px;cursor:pointer;font:inherit}
#msg button.alt{background:#33373f}
#bar button.danger:hover{background:#7a2626;border-color:#a33}
.badge{display:none;padding:2px 8px;border-radius:4px;font-weight:600}
#localBadge{background:#7a5a12;color:#ffe9b0}#capBadge{background:#2f5fd0;color:#fff;cursor:pointer}
#toast{position:fixed;bottom:14px;left:50%;transform:translateX(-50%);background:#2b2e35;padding:6px 12px;border-radius:6px;opacity:0;transition:opacity .2s;pointer-events:none}
</style></head><body>
<div id="bar">
  <span class="host"><span id="dot"></span><b id="hostname">-</b></span>
  <div class="sep"></div>
  <button id="ctl" title="Toggle input control (view-only when off)">Control</button>
  <button id="cap" title="Send ALL keys (Win, Alt+Tab, Ctrl+Esc...) to the remote PC. Release with Left Ctrl + Left Alt" style="display:none">Capture keys</button>
  <select id="keys" title="Send a shortcut to the remote PC">
    <option value="">Keys &#9662;</option>
    <option value="lock">Lock PC (Win+L)</option>
    <option value="taskmgr">Task Manager</option>
    <option value="start">Start menu (Win)</option>
    <option value="desktop">Show desktop (Win+D)</option>
    <option value="taskview">Task view (Win+Tab)</option>
    <option value="alttab">Alt+Tab</option>
    <option value="altf4">Close window (Alt+F4)</option>
    <option value="explorer">File Explorer (Win+E)</option>
    <option value="run">Run (Win+R)</option>
    <option value="settings">Settings (Win+I)</option>
    <option value="snip">Snipping Tool (Win+Shift+S)</option>
    <option value="ctrlesc">Ctrl+Esc</option>
    <option value="prtsc">Print Screen</option>
  </select>
  <div class="dd"><button class="ddb" data-dd="ddView">View &#9662;</button>
    <div class="ddp" id="ddView">
      <label>Video <select id="vsel" title="H.264: GPU-encoded, smooth and sharp (needs FFmpeg on the PC + the app or Edge launcher). JPEG: works everywhere">
        <option value="auto">H.264</option><option value="jpeg">JPEG</option></select></label>
      <label>Mode <select id="mode" title="Eco ~3fps / Auto: Eco until you touch input / Normal">
        <option value="eco">Eco</option><option value="auto">Auto</option><option value="normal">Normal</option></select></label>
      <label>Monitor <select id="monitor"></select></label>
      <label>Scale <select id="scale" title="JPEG only. Use 100% for the sharpest text"><option value="0.5">50%</option><option value="0.75">75%</option><option value="1">100%</option></select></label>
      <label>Quality <span class="q"><input id="quality" type="range" min="30" max="95" step="5"><span id="qv"></span></span></label>
      <div class="row3">
        <button id="one" title="Exact 1:1 pixels: sharpest possible text (scrolls if the screen is bigger than this window)">1:1 pixels</button>
        <button id="fs" title="Fullscreen (toolbar hides; hover top-right to restore)">Fullscreen</button>
        <button id="hide" title="Hide toolbar (hover top-right to bring it back)">Hide bar</button>
      </div>
    </div></div>
  <div class="dd"><button class="ddb" data-dd="ddClip">Clipboard &#9662;</button>
    <div class="ddp" id="ddClip">
      <button id="push" title="This device's clipboard -> remote PC">Send my clipboard to the PC &#8594;</button>
      <button id="pull" title="Remote PC's clipboard -> this device">&#8592; Get the PC's clipboard</button>
      <button id="autoclip" title="Auto: Ctrl+V pushes your clipboard first; Ctrl+C pulls it back">Auto clip (Ctrl+V / Ctrl+C)</button>
    </div></div>
  <span id="capBadge" class="badge" title="Keys captured. Click or press Left Ctrl + Left Alt to release">&#9000;<span class="bt"> Captured &middot; L-Ctrl+L-Alt</span></span>
  <span id="localBadge" class="badge" title="Someone is using the PC's own mouse/keyboard, so your input is paused">&#9995;<span class="bt"> Local user active</span></span>
  <span id="stat">connecting...</span><span id="net" title="Connection"></span>
  <button id="disc" class="danger" title="End the session (host stops capturing)">Disconnect</button>
</div>
<button id="show" title="Show toolbar">&#9660;</button>
<div id="wrap"><div id="stage"><canvas id="cv" tabindex="0"></canvas><canvas id="ov"></canvas></div><div id="msg"></div></div>
<div id="clipPanel"><div id="clipTitle" style="margin-bottom:6px;color:#9aa"></div><textarea id="clipText"></textarea>
  <div class="row"><button id="clipAct">Send</button><button id="clipClose">Close</button></div></div>
<div id="toast"></div>
<script>
'use strict';
const $ = (id) => document.getElementById(id);
const cv = $('cv'), ctx = cv.getContext('2d', {alpha: false});
const S = { ws: null, mon: null, frame: null, cursor: null, control: true, autoclip: true, captured: false,
  connected: false, retry: 0, noReconnect: false, frames: 0, bytes: 0, lastStat: performance.now(),
  pendingMove: null, overCanvas: false, wheelX: 0, wheelY: 0, chain: Promise.resolve(), decode: Promise.resolve(),
  dec: null, vts: 0, needKey: true, vlabel: 'JPEG', oneToOne: false, dpr: window.devicePixelRatio || 1,
  vin: 0, vout: 0, lastIn: 0, lastOut: 0, stalls: [], hwPref: 'no-preference', lastCfg: null,
  shapes: {}, shape: null, ping: null, hs: null };

// ---------- local clipboard abstraction (pywebview app > secure-context API > manual panel) ----------
const hasPyApi = () => !!(window.pywebview && window.pywebview.api && window.pywebview.api.get_clipboard);
const canAutoRead = () => hasPyApi() || !!(window.isSecureContext && navigator.clipboard && navigator.clipboard.readText);
async function readLocalClip() {
  try { if (hasPyApi()) return await window.pywebview.api.get_clipboard(); } catch (e) {}
  try { if (window.isSecureContext && navigator.clipboard) return await navigator.clipboard.readText(); } catch (e) {}
  return null;
}
async function writeLocalClip(text) {
  try { if (hasPyApi()) { await window.pywebview.api.set_clipboard(text); return true; } } catch (e) {}
  try { if (window.isSecureContext && navigator.clipboard) { await navigator.clipboard.writeText(text); return true; } } catch (e) {}
  return false;
}
function toast(t) { const el = $('toast'); el.textContent = t; el.style.opacity = 1; clearTimeout(toast._t); toast._t = setTimeout(() => el.style.opacity = 0, 1600); }

// ---------- websocket ----------
function rawSend(o) { if (S.ws && S.ws.readyState === 1) S.ws.send(JSON.stringify(o)); }
function send(o) { S.chain = S.chain.then(() => rawSend(o)); }  // ordered with async clipboard steps

function connect() {
  const ws = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/ws');
  ws.binaryType = 'blob';
  S.ws = ws;
  ws.onopen = async () => { S.connected = true; S.retry = 0; S.ping = null; S.hs = null; S.shapes = {}; S.shape = null; applyCursor(); $('dot').style.background = '#3c6'; showMsg('');
    if (document.hidden) rawSend({t: 'pause', v: true});
    rawSend({t: 'caps', h264: await h264Supported()}); };
  ws.onmessage = (ev) => {
    if (typeof ev.data !== 'string') { onFrame(ev.data); return; }
    const m = JSON.parse(ev.data);
    if (m.t === 'info') onInfo(m);
    else if (m.t === 'mon') { S.mon = m; $('monitor').value = m.monitor; fit(); }
    else if (m.t === 'cur') { S.cursor = m; if (!S.overCanvas) draw(); }
    else if (m.t === 'cshape') onShape(m);
    else if (m.t === 'pong') { if (typeof m.ts === 'number') { const r = performance.now() - m.ts; S.ping = S.ping == null ? r : S.ping * 0.7 + r * 0.3; } }
    else if (m.t === 'hstats') { S.hs = m; showNet(); }
    else if (m.t === 'clip') onClip(m);
    else if (m.t === 'vcfg') configureDecoder(m);
    else if (m.t === 'video') onVideoStatus(m);
    else if (m.t === 'vfail') { closeDecoder(); toast('H.264 stopped, switched to JPEG: ' + m.why); }
    else if (m.t === 'local') { $('localBadge').style.display = m.v ? 'inline-block' : 'none'; }
    else if (m.t === 'clip_set_ok') toast(m.ok ? `Sent ${m.n} chars to desktop clipboard` : 'Desktop clipboard busy - retry');
  };
  ws.onclose = (ev) => {
    if (ws !== S.ws) return;  // stale socket from before a manual reconnect
    S.connected = false;
    closeDecoder();
    if (S.captured) setCapture(false);
    $('localBadge').style.display = 'none'; $('dot').style.background = '#c33';
    releaseLocal();
    if (ev.code === 4401) { location.replace('/login'); return; }
    if (ev.code === 4001) { S.noReconnect = true; showMsg('Disconnected by the host.' + navBtns('Reconnect')); return; }
    if (ev.code === 4503) { S.noReconnect = true; showMsg('The host is paused (not accepting connections).' + navBtns('Retry')); return; }
    if (ev.code === 4000) { S.noReconnect = true; showMsg('Session taken over by another client.<br><button onclick="reconnect()">Reconnect here</button>'); return; }
    if (S.noReconnect) return;
    const d = Math.min(8000, 500 * 2 ** S.retry++);
    showMsg('Disconnected - retrying...'); setTimeout(connect, d);
  };
}
function disconnect() {
  S.noReconnect = true; releaseAll(); setCapture(false);
  if (S.ws) { try { S.ws.close(1000, 'user'); } catch (e) {} }
  $('stat').textContent = 'disconnected';
  showMsg('Disconnected.' + navBtns('Reconnect'));
}
function navBtns(label) {
  const hosts = (window.pywebview && window.pywebview.api && window.pywebview.api.show_launcher)
    ? '<button class="alt" onclick="pywebview.api.show_launcher()">Hosts</button>' : '';
  return `<br><button onclick="reconnect()">${label}</button><button class="alt" onclick="logout()">Log out</button>${hosts}`;
}
function reconnect() { S.noReconnect = false; S.retry = 0; showMsg('Connecting...'); connect(); cv.focus(); }
async function logout() {
  S.noReconnect = true; if (S.ws) { try { S.ws.close(1000, 'logout'); } catch (e) {} }
  try { await fetch('/api/logout', {method: 'POST'}); } catch (e) {}
  location.replace('/login');
}
function showMsg(h) { const el = $('msg'); el.innerHTML = h; el.style.display = h ? 'block' : 'none'; }

function onInfo(m) {
  $('hostname').textContent = m.host;
  document.title = 'Remote - ' + m.host;
  const sel = $('monitor'); sel.innerHTML = '';
  m.monitors.forEach((mo, i) => { const o = document.createElement('option'); o.value = i + 1;
    o.textContent = `${i + 1}: ${mo.width}x${mo.height}`; sel.appendChild(o); });
  sel.value = m.monitor; $('mode').value = m.mode; $('scale').value = String(m.scale);
  $('quality').value = m.quality; $('qv').textContent = m.quality;
}

// ---------- frames: JPEG (ImageBitmap) or H.264 (WebCodecs) on one canvas; cursor on an overlay ----------
const ov = $('ov'), octx = ov.getContext('2d');
async function h264Supported() {
  if (typeof VideoDecoder === 'undefined' || typeof EncodedVideoChunk === 'undefined') return false;  // needs a secure context
  try { return !!(await VideoDecoder.isConfigSupported({codec: 'avc1.64002A', optimizeForLatency: true})).supported; }
  catch (e) { return false; }
}
function setFrameSize(w, h) { if (cv.width !== w || cv.height !== h) { cv.width = w; cv.height = h; fit(); } }
function closeDecoder() { try { if (S.dec && S.dec.state !== 'closed') S.dec.close(); } catch (e) {} S.dec = null; }
function configureDecoder(m) {
  closeDecoder();
  S.lastCfg = m; S.vin = S.vout = 0;
  const desc = Uint8Array.from(atob(m.desc), (c) => c.charCodeAt(0));
  S.dec = new VideoDecoder({
    output: onVideoFrame,
    error: (e) => { S.needKey = true; rawSend({t: 'vfail_client', why: String(e && e.message || e)}); },
  });
  S.dec.configure({codec: m.codec, description: desc, optimizeForLatency: true, hardwareAcceleration: S.hwPref});
  S.vts = 0; S.needKey = true;
}
function onVideoFrame(frame) {
  S.vout++; S.lastOut = performance.now();
  try { setFrameSize(frame.displayWidth, frame.displayHeight); ctx.drawImage(frame, 0, 0); S.frames++; }
  finally { frame.close(); rawSend({t: 'ack'}); }
}
function onVideoStatus(m) {
  S.vlabel = m.on ? 'H.264 ' + String(m.enc || '').replace('h264_', '') : 'JPEG';
  $('vsel').value = m.pref; $('scale').disabled = !!m.on;
  $('vsel').title = m.on ? 'Hardware H.264 is active' : ('JPEG: ' + (m.why || ''));
}
function onFrame(blob) {
  S.bytes += blob.size;
  S.decode = S.decode.then(async () => {
    let buf;
    try { buf = new Uint8Array(await blob.arrayBuffer()); } catch (e) { rawSend({t: 'ack'}); return; }
    if (buf[0] === 0xFF) {  // JPEG
      try { const bmp = await createImageBitmap(blob); setFrameSize(bmp.width, bmp.height); ctx.drawImage(bmp, 0, 0); bmp.close(); S.frames++; }
      catch (e) {}
      rawSend({t: 'ack'}); return;
    }
    // H.264 access unit: [1 = keyframe | 0 = delta][AVCC sample]
    const key = buf[0] === 1;
    if (!S.dec || S.dec.state !== 'configured' || (S.needKey && !key)) { rawSend({t: 'ack'}); return; }
    S.needKey = false;
    try { S.dec.decode(new EncodedVideoChunk({type: key ? 'key' : 'delta', timestamp: (S.vts += 1000), data: buf.subarray(1)})); S.vin++; S.lastIn = performance.now(); }
    catch (e) { S.needKey = true; rawSend({t: 'ack'}); }
  });
}
// Watchdog: frames went into the decoder but nothing came out (a decoder holding frames back looks like a
// frozen screen). Flush shows the held frames now; the host then restarts on a fresh keyframe. Repeated stalls
// -> software decoder; still stalling -> JPEG.
function decoderStalled() {
  const now = performance.now();
  S.stalls = S.stalls.filter((t) => now - t < 30000); S.stalls.push(now);
  const dec = S.dec; S.needKey = true; S.vin = S.vout;
  try { if (dec && dec.state === 'configured') dec.flush().catch(() => {}); } catch (e) {}
  if (S.stalls.length >= 4) { rawSend({t: 'vfail_client', why: 'decoder keeps stalling'}); return; }
  if (S.stalls.length >= 2 && S.hwPref !== 'prefer-software') { S.hwPref = 'prefer-software'; toast('Video decoder stalled: switching to software decoding'); }
  rawSend({t: 'keyreq'});
}
setInterval(() => {
  const now = performance.now();
  if (S.dec && S.dec.state === 'configured' && S.vin > S.vout && now - S.lastIn > 700 && now - S.lastOut > 700) decoderStalled();
}, 250);
function drawCursor() {
  octx.clearRect(0, 0, ov.width, ov.height);
  // remote cursor marker (only when your own pointer isn't over the screen)
  if (!S.cursor || !S.mon || S.overCanvas) return;
  const x = (S.cursor.x - S.mon.left) / S.mon.width * ov.width, y = (S.cursor.y - S.mon.top) / S.mon.height * ov.height;
  if (x < 0 || y < 0 || x > ov.width || y > ov.height) return;
  const sh = S.shape;
  if (sh === 'none') return;  // the PC hides its pointer (games, video players)
  if (sh && sh.img.complete && sh.img.naturalWidth) {  // the real pointer, at the screen's scale
    const k = ov.width / S.mon.width;
    octx.drawImage(sh.img, x - sh.hx * k, y - sh.hy * k, sh.img.naturalWidth * k, sh.img.naturalHeight * k);
    return;
  }
  const r = 4 * S.dpr;
  octx.beginPath(); octx.arc(x, y, r + S.dpr, 0, 6.283); octx.fillStyle = '#000'; octx.fill();
  octx.beginPath(); octx.arc(x, y, r, 0, 6.283); octx.fillStyle = '#ffd400'; octx.fill();
}
// ---------- the PC's real pointer shape: your own pointer becomes it while over the screen ----------
function onShape(m) {
  if (m.id && m.png) {
    const img = new Image(); img.onload = draw; img.src = 'data:image/png;base64,' + m.png;
    S.shapes[m.id] = {url: img.src, img, hx: m.hx, hy: m.hy};
  }
  S.shape = m.id === 'none' ? 'none' : (m.id && S.shapes[m.id]) || null;
  applyCursor(); if (!S.overCanvas) draw();
}
function applyCursor() {
  const sh = S.shape;
  if (!S.control) cv.style.cursor = '';
  else if (sh === 'none') cv.style.cursor = 'none';
  else if (sh && sh.img.naturalWidth <= 128 && sh.img.naturalHeight <= 128) cv.style.cursor = `url("${sh.url}") ${sh.hx} ${sh.hy}, default`;
  else cv.style.cursor = '';
}
// ---------- connection readout: latency, direct/relayed, bitrate, dropped frames ----------
setInterval(() => { if (S.connected) rawSend({t: 'ping', ts: performance.now()}); }, 2000);
function showNet() {
  const el = $('net'), h = S.hs || {};
  if (!S.connected) { el.textContent = ''; return; }
  const ms = S.ping == null ? null : Math.round(S.ping);
  const path = h.path === 'direct' ? 'direct' : h.path === 'relayed' ? 'relayed' + (h.relay ? ' (' + h.relay + ')' : '') : '';
  el.textContent = [ms == null ? '' : ms + ' ms', path].filter(Boolean).join(' \u00b7 ');
  const drops = (h.dropped || 0) - (S.dropBase || 0);
  el.className = (h.path === 'relayed' || (ms != null && ms > 120)) ? 'warn' : (ms != null && ms > 250 ? 'bad' : '');
  if (ms != null && ms > 250) el.className = 'bad';
  el.title = [
    ms == null ? 'Latency: measuring...' : `Latency: ${ms} ms round trip`,
    h.path === 'direct' ? 'Tailscale: direct connection (fastest)'
      : h.path === 'relayed' ? `Tailscale: relayed via DERP${h.relay ? ' ' + h.relay : ''}. A direct connection is usually faster: see the README's troubleshooting`
      : 'Tailscale path: unknown',
    h.kbps ? `Video bitrate: ${(h.kbps / 1000).toFixed(1)} of ${(h.max / 1000).toFixed(1)} Mbit/s (adjusts to the connection)` : '',
    `Frames skipped to catch up: ${drops}`,
  ].filter(Boolean).join('\n');
}
const draw = drawCursor;
function fit() {
  const wrap = $('wrap'), w = wrap.clientWidth, h = wrap.clientHeight;
  if (!cv.width || !cv.height) return;
  const dpr = S.dpr = window.devicePixelRatio || 1;
  const native = !!(S.mon && cv.width >= S.mon.width);  // full-resolution frame
  let s;
  if (S.oneToOne) s = 1 / dpr;  // exact device pixels; scroll if bigger than the window
  else {
    s = Math.min(w / cv.width, h / cv.height);
    if (native) s = Math.min(s, 1 / dpr);  // never blow a full-res frame up past 1:1 -> text stays sharp
  }
  const cw = Math.max(1, Math.round(cv.width * s)), ch = Math.max(1, Math.round(cv.height * s));
  cv.style.width = cw + 'px'; cv.style.height = ch + 'px';
  ov.style.width = cw + 'px'; ov.style.height = ch + 'px';
  ov.width = Math.round(cw * dpr); ov.height = Math.round(ch * dpr);
  cv.style.imageRendering = Math.abs(s * dpr - 1) < 0.01 ? 'pixelated' : 'auto';  // exact 1:1 = no resampling blur
  wrap.classList.toggle('scroll', S.oneToOne && (cw > w || ch > h));
  drawCursor();
}
window.addEventListener('resize', fit);

setInterval(() => {
  const now = performance.now(), dt = (now - S.lastStat) / 1000;
  if (S.connected) $('stat').textContent = `${(S.frames / dt).toFixed(1)} fps  ${(S.bytes / 1024 / dt).toFixed(0)} KB/s  ${S.vlabel}`;
  if ((window.devicePixelRatio || 1) !== S.dpr) fit();  // moved to a monitor with different scaling
  S.frames = 0; S.bytes = 0; S.lastStat = now;
}, 1000);

// ---------- mouse (normalized 0..1 coords -> immune to browser zoom / window size / DPI) ----------
function norm(e) {
  const r = cv.getBoundingClientRect();
  return { x: Math.min(1, Math.max(0, (e.clientX - r.left) / r.width)), y: Math.min(1, Math.max(0, (e.clientY - r.top) / r.height)) };
}
function flushMove() { if (S.pendingMove) { send({t: 'mm', ...S.pendingMove}); S.pendingMove = null; } }
(function tick() {
  flushMove();
  if (S.wheelX || S.wheelY) {
    const dy = Math.round(-S.wheelY * 1.2), dx = Math.round(S.wheelX * 1.2);  // 100px notch -> 120 WHEEL_DELTA
    if (dy || dx) send({t: 'wh', dy, dx});
    S.wheelX = S.wheelY = 0;
  }
  requestAnimationFrame(tick);
})();
cv.addEventListener('pointermove', (e) => { if (S.control) S.pendingMove = norm(e); });
cv.addEventListener('pointerenter', () => { S.overCanvas = true; draw(); });
cv.addEventListener('pointerleave', () => { S.overCanvas = false; draw(); });
cv.addEventListener('pointerdown', (e) => {
  cv.focus(); if (!S.control) return;
  if (!S.captured && canCapture()) setCapture(true);
  e.preventDefault(); cv.setPointerCapture(e.pointerId);
  S.pendingMove = null; send({t: 'md', b: e.button, ...norm(e)});
});
cv.addEventListener('pointerup', (e) => { if (!S.control) return; e.preventDefault(); flushMove(); send({t: 'mu', b: e.button, ...norm(e)}); });
cv.addEventListener('wheel', (e) => {
  if (!S.control) return; e.preventDefault();
  const k = e.deltaMode === 1 ? 40 : e.deltaMode === 2 ? 800 : 1;
  S.wheelY += e.deltaY * k; S.wheelX += e.deltaX * k;
}, {passive: false});
cv.addEventListener('contextmenu', (e) => e.preventDefault());
window.addEventListener('mouseup', (e) => { if (e.button === 3 || e.button === 4) e.preventDefault(); });  // no browser back/forward
cv.addEventListener('auxclick', (e) => e.preventDefault());

// ---------- keyboard ----------
const down = new Set();
function isUi(t) { return t && (t.tagName === 'INPUT' || t.tagName === 'SELECT' || t.tagName === 'TEXTAREA' || t.tagName === 'BUTTON') && t !== cv; }
const ctrlHeld = () => down.has('ControlLeft') || down.has('ControlRight');
function keyDown(code, ctrl, repeat) {
  // Auto clip: Ctrl+V pushes this device's clipboard to the host BEFORE the keystroke lands
  if (S.autoclip && code === 'KeyV' && ctrl && !repeat && canAutoRead()) {
    S.chain = S.chain.then(async () => { const t = await readLocalClip(); if (t != null) rawSend({t: 'clip_set', text: t, quiet: true}); });
  }
  down.add(code); send({t: 'kd', c: code});
}
function keyUp(code, ctrl) {
  down.delete(code); send({t: 'ku', c: code});
  if (S.autoclip && (code === 'KeyC' || code === 'KeyX') && ctrl && hasLocalWrite()) setTimeout(() => send({t: 'clip_get', auto: true}), 400);
}
window.addEventListener('keydown', (e) => {
  if (e.code === 'Escape' && document.querySelector('.ddp.open')) { e.preventDefault(); closeMenus(); cv.focus(); return; }
  if (!S.control || !S.connected || isUi(e.target)) return;
  e.preventDefault(); e.stopPropagation();
  if (e.code) keyDown(e.code, e.ctrlKey, e.repeat);
}, true);
window.addEventListener('keyup', (e) => {
  if (!S.control || isUi(e.target)) return;
  e.preventDefault(); e.stopPropagation();
  if (e.code) keyUp(e.code, e.ctrlKey);
}, true);

// Key capture (desktop app only): the app's low-level hook swallows Win, Alt+Tab etc. and feeds them here.
const canCapture = () => !!(window.pywebview && window.pywebview.api && window.pywebview.api.set_capture);
function setCapture(on) {
  if (!canCapture()) return;
  if (on && (!S.control || !S.connected)) return;
  window.pywebview.api.set_capture(!!on);
}
window.rdCaptureChanged = (on) => {
  S.captured = !!on;
  $('capBadge').style.display = on ? 'inline-block' : 'none';
  $('cap').classList.toggle('on', !!on);
  if (!on) releaseAll();
};
window.rdKeys = (list) => {
  if (!S.control || !S.connected) return;
  for (const [code, isDown] of list) {
    if (isDown) keyDown(code, ctrlHeld(), down.has(code)); else keyUp(code, ctrlHeld());
  }
};
function hasLocalWrite() { return hasPyApi() || !!(window.isSecureContext && navigator.clipboard); }
function releaseLocal() { down.clear(); }
function releaseAll() { if (down.size) { down.clear(); } rawSend({t: 'release_all'}); }
window.addEventListener('blur', () => { releaseAll(); if (S.captured) setCapture(false); });
document.addEventListener('visibilitychange', () => {
  if (document.hidden) { releaseAll(); rawSend({t: 'pause', v: true}); }   // minimised = zero capture cost
  else rawSend({t: 'pause', v: false});
});

// ---------- toolbar ----------
$('mode').onchange = (e) => { send({t: 'set', mode: e.target.value}); cv.focus(); };
$('scale').onchange = (e) => { send({t: 'set', scale: parseFloat(e.target.value)}); cv.focus(); };
$('quality').oninput = (e) => { $('qv').textContent = e.target.value; };
$('quality').onchange = (e) => { send({t: 'set', quality: parseInt(e.target.value)}); cv.focus(); };
$('monitor').onchange = (e) => { send({t: 'set', monitor: parseInt(e.target.value)}); cv.focus(); };
function setControl(on) { S.control = on; $('ctl').classList.toggle('on', on); $('ctl').textContent = on ? 'Control' : 'View only'; cv.classList.toggle('view', !on); applyCursor(); if (!on) { releaseAll(); setCapture(false); } }
$('cap').onclick = () => { setCapture(!S.captured); cv.focus(); };
// ---- dropdown menus ----
function closeMenus() { document.querySelectorAll('.ddp.open').forEach((p) => p.classList.remove('open'));
  document.querySelectorAll('.ddb.open').forEach((b) => b.classList.remove('open')); }
document.querySelectorAll('.ddb').forEach((b) => {
  b.onclick = (e) => {
    e.stopPropagation();
    const p = $(b.dataset.dd), was = p.classList.contains('open');
    closeMenus();
    if (!was) { p.classList.add('open'); b.classList.add('open'); }
  };
});
document.addEventListener('pointerdown', (e) => { if (!e.target.closest('.dd')) closeMenus(); }, true);
['fs', 'hide', 'push', 'pull'].forEach((id) => $(id).addEventListener('click', () => setTimeout(closeMenus, 0)));
$('vsel').onchange = (e) => { send({t: 'set', video: e.target.value}); cv.focus(); };
$('one').onclick = () => { S.oneToOne = !S.oneToOne; $('one').classList.toggle('on', S.oneToOne); fit(); cv.focus(); };
const COMBOS = {
  start: ['MetaLeft'], desktop: ['MetaLeft', 'KeyD'], taskview: ['MetaLeft', 'Tab'], alttab: ['AltLeft', 'Tab'],
  altf4: ['AltLeft', 'F4'], explorer: ['MetaLeft', 'KeyE'], run: ['MetaLeft', 'KeyR'], settings: ['MetaLeft', 'KeyI'],
  snip: ['MetaLeft', 'ShiftLeft', 'KeyS'], ctrlesc: ['ControlLeft', 'Escape'], prtsc: ['PrintScreen'],
};
function combo(keys) { keys.forEach((k) => send({t: 'kd', c: k})); keys.slice().reverse().forEach((k) => send({t: 'ku', c: k})); }
$('keys').onchange = (e) => {
  const v = e.target.value; e.target.value = ''; cv.focus();
  if (!v) return;
  if (!S.control || !S.connected) { toast('Turn Control on first'); return; }
  if (v === 'lock' || v === 'taskmgr') send({t: 'action', a: v}); else if (COMBOS[v]) combo(COMBOS[v]);
};
$('capBadge').onclick = () => setCapture(false);
$('ctl').onclick = () => { setControl(!S.control); cv.focus(); };
function setAutoclip(on) { S.autoclip = on; $('autoclip').classList.toggle('on', on); }
$('autoclip').onclick = () => { setAutoclip(!S.autoclip); if (S.autoclip && !canAutoRead()) toast('Auto clip needs the desktop app or the Edge app launcher'); cv.focus(); };

$('push').onclick = async () => {
  const t = await readLocalClip();
  if (t != null) { send({t: 'clip_set', text: t}); cv.focus(); return; }
  openClip('Paste here (Ctrl+V), then Send -> desktop clipboard', '', 'Send', () => { send({t: 'clip_set', text: $('clipText').value}); closeClip(); });
  $('clipText').focus();
};
$('pull').onclick = () => send({t: 'clip_get'});
async function onClip(m) {
  if (m.text == null) { if (!m.auto) toast('Desktop clipboard is empty / not text'); return; }
  if (await writeLocalClip(m.text)) { if (!m.auto) toast(`Copied ${m.text.length} chars to this device`); return; }
  if (m.auto) return;
  openClip('Desktop clipboard (selected) - press Copy or Ctrl+C', m.text, 'Copy', () => {
    $('clipText').select(); document.execCommand('copy'); toast('Copied'); closeClip(); });
  $('clipText').focus(); $('clipText').select();
}
function openClip(title, text, act, fn) { $('clipTitle').textContent = title; $('clipText').value = text; $('clipAct').textContent = act; $('clipAct').onclick = fn; $('clipPanel').style.display = 'block'; }
function closeClip() { $('clipPanel').style.display = 'none'; cv.focus(); }
$('clipClose').onclick = closeClip;

function setBar(show) { $('bar').classList.toggle('hidden', !show); $('wrap').classList.toggle('full', !show); $('show').style.display = show ? 'none' : 'block'; fit(); }
$('hide').onclick = () => setBar(false);
$('disc').onclick = disconnect;
$('show').onclick = () => setBar(true);
$('fs').onclick = async () => {
  try { if (window.pywebview && window.pywebview.api && window.pywebview.api.toggle_fullscreen) await window.pywebview.api.toggle_fullscreen();
        else if (!document.fullscreenElement) await document.documentElement.requestFullscreen(); else await document.exitFullscreen(); } catch (e) {}
  setTimeout(fit, 150);
};

function appReady() { setAutoclip(true); if (canCapture()) $('cap').style.display = ''; }
window.addEventListener('pywebviewready', appReady);
if (window.pywebview && window.pywebview.api) appReady();
setControl(true); setAutoclip(canAutoRead());
connect(); cv.focus();
</script></body></html>"""


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        pass
