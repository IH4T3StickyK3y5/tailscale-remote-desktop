#!/usr/bin/env python3
"""
remote_host.py - lightweight single-file remote desktop host for Windows 11 over Tailscale.

  Host:    gaming-pc  (PC-TAILSCALE-IP)
  Client:  laptop    (LAPTOP-TAILSCALE-IP)  -> http://PC-TAILSCALE-IP:8080  (or remote_client.py)

pip install fastapi uvicorn websockets mss pillow pyperclip

Usage:
  python remote_host.py                     # bind 0.0.0.0:8080 (allowlist still applies)
  python remote_host.py --bind tailscale    # bind only the Tailscale IP (falls back to 0.0.0.0 if absent)
  python remote_host.py --bind 192.168.1.20 --port 9000
  python remote_host.py --pin 482913        # override + save PIN

Config (auto-created next to this file): remote_host_config.json
  pin, allowed (IPs/CIDRs), fps presets, tailscale_ip, low_priority ...
"""
from __future__ import annotations

import argparse
import asyncio
import collections
import concurrent.futures
import ctypes
import hashlib
import hmac
import io
import ipaddress
import json
import logging
import os
import secrets
import socket
import sys
import time
import zlib
from pathlib import Path

IS_WIN = sys.platform == "win32"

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

APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "remote_host_config.json"
LOG_PATH = APP_DIR / "remote_host.log"
COOKIE = "rd_session"

DEFAULT_CONFIG = {
    "pin": None,                       # generated on first run (6 digits). Longer passphrases are fine.
    "bind": "0.0.0.0",                 # "0.0.0.0", "tailscale", or an explicit IP
    "port": 8080,
    "tailscale_ip": "PC-TAILSCALE-IP",
    "allowed": ["127.0.0.1", "::1", "100.64.0.0/10"],  # [] = allow everyone. Tighten to "LAPTOP-TAILSCALE-IP".
    "session_days": 30,
    "eco_fps": 3,
    "normal_fps": 25,
    "auto_boost_seconds": 8,           # Auto mode: Normal fps for N s after any input, then Eco
    "default_mode": "auto",            # eco | auto | normal
    "default_scale": 0.75,
    "default_quality": 70,
    "low_priority": True,              # BELOW_NORMAL priority so Studio/Blender win CPU contention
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
        cfg["pin"] = f"{secrets.randbelow(10**6):06d}"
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
# JS KeyboardEvent.code -> (set-1 scancode, extended?)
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
    # extended (E0 prefix)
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

# Keys with no sane scancode path -> virtual-key fallback
VK_FALLBACK = {
    "Pause": 0x13, "AudioVolumeMute": 0xAD, "AudioVolumeDown": 0xAE, "AudioVolumeUp": 0xAF,
    "MediaTrackNext": 0xB0, "MediaTrackPrevious": 0xB1, "MediaStop": 0xB2, "MediaPlayPause": 0xB3,
}
for _i in range(13, 25):
    VK_FALLBACK[f"F{_i}"] = 0x70 + _i - 1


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

        def move(self, x: int, y: int):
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
        await self.ws.send_text(json.dumps(obj, separators=(",", ":")))

    async def send_info(self):
        self.mons = await self.cap.monitors()
        await self.send_json({
            "t": "info", "monitors": self.mons, "monitor": self.monitor, "mode": self.mode,
            "scale": self.scale, "quality": self.target_q, "host": socket.gethostname(),
            "eco_fps": self.cfg["eco_fps"], "normal_fps": self.cfg["normal_fps"],
        })

    def kick(self):
        self.force = True
        self.wake.set()

    # --- inbound ----------------------------------------------------------------------
    async def handle(self, msg: dict):
        t = msg.get("t")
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
        elif t == "set":
            if msg.get("mode") in ("eco", "auto", "normal"):
                self.mode = msg["mode"]
            if "scale" in msg:
                self.scale = min(max(float(msg["scale"]), 0.25), 1.0)
            if "quality" in msg:
                self.target_q = self.eff_q = min(max(int(msg["quality"]), 20), 95)
            if "monitor" in msg:
                self.monitor = max(1, min(int(msg["monitor"]), max(1, len(self.mons))))
                await self.send_json({"t": "mon", "monitor": self.monitor, **self.mon()})
            self.kick()
        elif t == "pause":
            self.paused = bool(msg.get("v"))
            if not self.paused:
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
        elif t == "refresh":
            await self.send_info()
            self.kick()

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
    async def sender(self):
        loop = asyncio.get_running_loop()
        last_cur = None
        while not self.closed:
            t0 = loop.time()
            if not self.paused:
                # stale-ack guard: never deadlock if the client dropped an ack
                while self.inflight and time.monotonic() - self.inflight[0] > 2.0:
                    self.inflight.popleft()
                if len(self.inflight) < 2:
                    force, self.force = self.force, False
                    frame = await self.cap.grab(self.monitor, self.scale, self.eff_q, self.target_q, force)
                    if frame:
                        self.inflight.append(time.monotonic())
                        await self.ws.send_bytes(frame)
                cur = INPUT.cursor()
                if cur != last_cur:
                    last_cur = cur
                    await self.send_json({"t": "cur", "x": cur[0], "y": cur[1]})
            interval = 1.0 / max(0.5, self.fps())
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=max(0.0, interval - (loop.time() - t0)))
            except asyncio.TimeoutError:
                pass
            self.wake.clear()

    async def run(self):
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
            self.release_all()
            self.cap.close()


# =========================================================================================
# App
# =========================================================================================
def create_app(cfg: dict) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    allow = Allowlist(cfg["allowed"])
    limiter = LoginLimiter()
    state = {"active": None}

    def client_ip(conn) -> str:
        return conn.client.host if conn.client else ""

    @app.middleware("http")
    async def ip_guard(request: Request, call_next):
        ip = client_ip(request)
        if not allow.ok(ip):
            log.warning("BLOCKED http %s %s", ip, request.url.path)
            return PlainTextResponse("Forbidden", status_code=403)
        return await call_next(request)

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
            log.warning("LOGIN FAIL from %s", ip)
            return JSONResponse({"ok": False, "error": "Wrong PIN."}, 401)
        limiter.success(ip)
        log.info("LOGIN OK from %s", ip)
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
        if not allow.ok(ip):
            log.warning("BLOCKED ws %s", ip)
            await ws.close(code=1008)
            return
        # cross-site WebSocket hijack guard
        origin, host = ws.headers.get("origin"), ws.headers.get("host")
        if origin and host and origin.split("://", 1)[-1] != host:
            log.warning("BLOCKED ws bad origin %s from %s", origin, ip)
            await ws.close(code=1008)
            return
        await ws.accept()
        if not check_token(cfg, ws.cookies.get(COOKIE)):
            await ws.close(code=4401)
            return
        prev = state["active"]
        if prev is not None:
            log.info("Session from %s taken over by %s", prev.ip, ip)
            try:
                await prev.ws.close(code=4000)
            except Exception:
                pass
        sess = Session(ws, cfg, ip)
        state["active"] = sess
        log.info("STREAM open  %s", ip)
        try:
            await sess.run()
        except WebSocketDisconnect:
            pass
        except Exception as e:
            log.warning("stream error %s: %s", ip, e)
        finally:
            if state["active"] is sess:
                state["active"] = None
            log.info("STREAM close %s", ip)
            try:
                await ws.close()
            except Exception:
                pass

    return app


# =========================================================================================
# Startup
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


def main():
    ap = argparse.ArgumentParser(description="Lightweight remote desktop host")
    ap.add_argument("--bind", help='"0.0.0.0", "tailscale", or an IP (default from config)')
    ap.add_argument("--port", type=int)
    ap.add_argument("--pin", help="set a new PIN (saved to config)")
    args = ap.parse_args()

    cfg = load_config()
    if args.pin:
        cfg["pin"] = args.pin
        save_config(cfg)
    port = args.port or int(cfg["port"])
    bind = args.bind or cfg["bind"]

    logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(message)s", datefmt="%H:%M:%S",
                        handlers=[logging.StreamHandler(sys.stdout),
                                  logging.FileHandler(LOG_PATH, encoding="utf-8")])

    ips = local_ipv4s()
    ts_ips = [i for i in ips if ipaddress.ip_address(i) in ipaddress.ip_network("100.64.0.0/10")]
    if bind == "tailscale":
        bind = cfg["tailscale_ip"]
    if bind not in ("0.0.0.0", "127.0.0.1") and not can_bind(bind, port):
        print(f"[!] Can't bind {bind}:{port} (Tailscale down / IP changed?). Falling back to 0.0.0.0 - "
              f"allowlist still applies.")
        bind = "0.0.0.0"

    if cfg.get("low_priority"):
        set_low_priority()

    url_ts = f"http://{cfg['tailscale_ip']}:{port}"
    print("\n  Remote host running  (Ctrl+C to stop)")
    print(f"    Tailscale : {url_ts}")
    if cfg["tailscale_ip"] not in ips and ips:
        print(f"    [!] {cfg['tailscale_ip']} not found on this machine. Tailscale IPs seen: {ts_ips or 'none'}")
    for i in ips:
        if i != cfg["tailscale_ip"] and bind == "0.0.0.0":
            print(f"    Other     : http://{i}:{port}")
    print(f"    Bound to  : {bind}:{port}")
    print(f"    PIN       : {cfg['pin']}   (change in {CONFIG_PATH.name}, or --pin)")
    print(f"    Allowed   : {', '.join(cfg['allowed']) or 'EVERYONE'}")
    print(f"    Log       : {LOG_PATH.name}\n")
    if not IS_WIN:
        print("[!] Not Windows: input injection disabled (capture only).")

    try:  # newer uvicorn: sans-io backend (the legacy one prints a deprecation warning)
        import uvicorn.protocols.websockets.websockets_sansio_impl  # noqa: F401
        ws_impl = "websockets-sansio"
    except Exception:
        ws_impl = "websockets"
    uvicorn.run(create_app(cfg), host=bind, port=port, log_level="warning", access_log=False,
                ws_max_size=4 * 1024 * 1024, ws=ws_impl)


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
#stat{margin-left:auto;color:#7d828c;font-variant-numeric:tabular-nums}
#dot{width:8px;height:8px;border-radius:50%;background:#c33;display:inline-block;margin-right:4px}
#wrap{position:absolute;top:var(--bar);left:0;right:0;bottom:0;display:flex;align-items:center;justify-content:center}
#wrap.full{top:0}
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
#toast{position:fixed;bottom:14px;left:50%;transform:translateX(-50%);background:#2b2e35;padding:6px 12px;border-radius:6px;opacity:0;transition:opacity .2s;pointer-events:none}
</style></head><body>
<div id="bar">
  <span><span id="dot"></span><b id="hostname">-</b></span>
  <div class="sep"></div>
  <label>Mode <select id="mode" title="Eco ~3fps / Auto: Eco until you touch input / Normal ~25fps">
    <option value="eco">Eco</option><option value="auto">Auto</option><option value="normal">Normal</option></select></label>
  <label>Scale <select id="scale"><option value="0.5">50%</option><option value="0.75">75%</option><option value="1">100%</option></select></label>
  <label>Q <input id="quality" type="range" min="30" max="95" step="5"><span id="qv"></span></label>
  <label>Monitor <select id="monitor"></select></label>
  <div class="sep"></div>
  <button id="ctl" title="Toggle input control (view-only when off)">Control</button>
  <div class="sep"></div>
  <button id="push" title="Laptop clipboard -> desktop">Clip &#8594;</button>
  <button id="pull" title="Desktop clipboard -> laptop">&#8592; Clip</button>
  <button id="autoclip" title="Auto: Ctrl+V pushes your clipboard first; Ctrl+C pulls it back">Auto clip</button>
  <div class="sep"></div>
  <button id="fs" title="Fullscreen (toolbar hides; hover top-right to restore)">Fullscreen</button>
  <button id="hide" title="Hide toolbar">&#9650;</button>
  <div class="sep"></div>
  <button id="disc" class="danger" title="End the session (host stops capturing)">Disconnect</button>
  <span id="stat">connecting...</span>
</div>
<button id="show" title="Show toolbar">&#9660;</button>
<div id="wrap"><canvas id="cv" tabindex="0"></canvas><div id="msg"></div></div>
<div id="clipPanel"><div id="clipTitle" style="margin-bottom:6px;color:#9aa"></div><textarea id="clipText"></textarea>
  <div class="row"><button id="clipAct">Send</button><button id="clipClose">Close</button></div></div>
<div id="toast"></div>
<script>
'use strict';
const $ = (id) => document.getElementById(id);
const cv = $('cv'), ctx = cv.getContext('2d', {alpha: false});
const S = { ws: null, mon: null, frame: null, cursor: null, control: true, autoclip: true,
  connected: false, retry: 0, noReconnect: false, frames: 0, bytes: 0, lastStat: performance.now(),
  pendingMove: null, overCanvas: false, wheelX: 0, wheelY: 0, chain: Promise.resolve(), decode: Promise.resolve() };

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
  ws.onopen = () => { S.connected = true; S.retry = 0; $('dot').style.background = '#3c6'; showMsg('');
    if (document.hidden) rawSend({t: 'pause', v: true}); };
  ws.onmessage = (ev) => {
    if (typeof ev.data !== 'string') { onFrame(ev.data); return; }
    const m = JSON.parse(ev.data);
    if (m.t === 'info') onInfo(m);
    else if (m.t === 'mon') { S.mon = m; $('monitor').value = m.monitor; }
    else if (m.t === 'cur') { S.cursor = m; if (!S.overCanvas) draw(); }
    else if (m.t === 'clip') onClip(m);
    else if (m.t === 'clip_set_ok') toast(m.ok ? `Sent ${m.n} chars to desktop clipboard` : 'Desktop clipboard busy - retry');
  };
  ws.onclose = (ev) => {
    if (ws !== S.ws) return;  // stale socket from before a manual reconnect
    S.connected = false; $('dot').style.background = '#c33';
    releaseLocal();
    if (ev.code === 4401) { location.replace('/login'); return; }
    if (ev.code === 4000) { S.noReconnect = true; showMsg('Session taken over by another client.<br><button onclick="reconnect()">Reconnect here</button>'); return; }
    if (S.noReconnect) return;
    const d = Math.min(8000, 500 * 2 ** S.retry++);
    showMsg('Disconnected - retrying...'); setTimeout(connect, d);
  };
}
function disconnect() {
  S.noReconnect = true; releaseAll();
  if (S.ws) { try { S.ws.close(1000, 'user'); } catch (e) {} }
  $('stat').textContent = 'disconnected';
  showMsg('Disconnected.<br><button onclick="reconnect()">Reconnect</button><button class="alt" onclick="logout()">Log out</button>');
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

// ---------- frames ----------
function onFrame(blob) {
  S.bytes += blob.size;
  S.decode = S.decode.then(async () => {
    try {
      const bmp = await createImageBitmap(blob);
      if (S.frame) S.frame.close();
      S.frame = bmp;
      if (cv.width !== bmp.width || cv.height !== bmp.height) { cv.width = bmp.width; cv.height = bmp.height; fit(); }
      draw(); S.frames++;
    } catch (e) {}
    rawSend({t: 'ack'});
  });
}
function draw() {
  if (!S.frame) return;
  ctx.drawImage(S.frame, 0, 0);
  // remote cursor marker (only when your own pointer isn't over the canvas)
  if (S.cursor && S.mon && !S.overCanvas) {
    const x = (S.cursor.x - S.mon.left) / S.mon.width * cv.width, y = (S.cursor.y - S.mon.top) / S.mon.height * cv.height;
    if (x >= 0 && y >= 0 && x <= cv.width && y <= cv.height) {
      ctx.beginPath(); ctx.arc(x, y, 5, 0, 6.283); ctx.lineWidth = 2; ctx.strokeStyle = '#000'; ctx.stroke();
      ctx.beginPath(); ctx.arc(x, y, 4, 0, 6.283); ctx.fillStyle = '#ffd400'; ctx.fill();
    }
  }
}
function fit() {
  const w = $('wrap').clientWidth, h = $('wrap').clientHeight;
  if (!cv.width || !cv.height) return;
  const s = Math.min(w / cv.width, h / cv.height);
  cv.style.width = Math.floor(cv.width * s) + 'px'; cv.style.height = Math.floor(cv.height * s) + 'px';
}
window.addEventListener('resize', fit);

setInterval(() => {
  const now = performance.now(), dt = (now - S.lastStat) / 1000;
  if (S.connected) $('stat').textContent = `${(S.frames / dt).toFixed(1)} fps  ${(S.bytes / 1024 / dt).toFixed(0)} KB/s`;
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
window.addEventListener('keydown', (e) => {
  if (!S.control || !S.connected || isUi(e.target)) return;
  e.preventDefault(); e.stopPropagation();
  const code = e.code; if (!code) return;
  // Auto clip: Ctrl+V pushes laptop clipboard to desktop BEFORE the keystroke lands
  if (S.autoclip && code === 'KeyV' && e.ctrlKey && !e.repeat && canAutoRead()) {
    S.chain = S.chain.then(async () => { const t = await readLocalClip(); if (t != null) rawSend({t: 'clip_set', text: t, quiet: true}); });
  }
  down.add(code); send({t: 'kd', c: code});
}, true);
window.addEventListener('keyup', (e) => {
  if (!S.control || isUi(e.target)) return;
  e.preventDefault(); e.stopPropagation();
  const code = e.code; if (!code) return;
  down.delete(code); send({t: 'ku', c: code});
  if (S.autoclip && (code === 'KeyC' || code === 'KeyX') && e.ctrlKey && hasLocalWrite()) setTimeout(() => send({t: 'clip_get', auto: true}), 400);
}, true);
function hasLocalWrite() { return hasPyApi() || !!(window.isSecureContext && navigator.clipboard); }
function releaseLocal() { down.clear(); }
function releaseAll() { if (down.size) { down.clear(); } rawSend({t: 'release_all'}); }
window.addEventListener('blur', releaseAll);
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
function setControl(on) { S.control = on; $('ctl').classList.toggle('on', on); $('ctl').textContent = on ? 'Control' : 'View only'; cv.classList.toggle('view', !on); if (!on) releaseAll(); }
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

window.addEventListener('pywebviewready', () => { setAutoclip(true); });
setControl(true); setAutoclip(canAutoRead());
connect(); cv.focus();
</script></body></html>"""


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
