"""Stand-ins for the GUI / network / Windows-only dependencies so the logic can be tested anywhere."""
from __future__ import annotations

import sys
import types
from types import SimpleNamespace

FAKE_TAILNET = {
    "BackendState": "Running",
    "Self": {"HostName": "gaming-pc", "DNSName": "gaming-pc.tail1234.ts.net.",
             "TailscaleIPs": ["100.80.1.1", "fd7a::1"], "OS": "windows", "Online": True},
    "Peer": {
        "a": {"HostName": "my-laptop", "DNSName": "my-laptop.tail1234.ts.net.", "TailscaleIPs": ["100.80.2.2"],
              "OS": "windows", "Online": True},
        "b": {"HostName": "phone", "DNSName": "phone.tail1234.ts.net.", "TailscaleIPs": ["100.80.3.3"],
              "OS": "android", "Online": False},
    },
}


class WebSocketDisconnect(Exception):
    pass


class FakeApp:
    """Records FastAPI route handlers so tests can call them directly."""

    def __init__(self, **_):
        self.routes = {}
        self.state = SimpleNamespace()

    def _d(self, key):
        def deco(f):
            self.routes[key] = f
            return f
        return deco

    def get(self, p):
        return self._d(("get", p))

    def post(self, p):
        return self._d(("post", p))

    def websocket(self, p):
        return self._d(("ws", p))

    def middleware(self, k):
        return self._d(("mw", k))


class PlainText:
    def __init__(self, body, status_code=200):
        self.body, self.status_code, self.headers = body, status_code, {}


class FakeShot:
    def __init__(self, w, h, v):
        self.size, self.width, self.height = (w, h), w, h
        self.bgra = bytes([v, v, v, 255]) * (w * h)


class FakeSct:
    val = 10
    monitors = [{"left": -1920, "top": 0, "width": 3840, "height": 1080},
                {"left": 0, "top": 0, "width": 1920, "height": 1080},
                {"left": -1920, "top": 0, "width": 1920, "height": 1080}]

    def grab(self, m):
        return FakeShot(m["width"], m["height"], FakeSct.val)

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


class Clipboard(types.ModuleType):
    def __init__(self):
        super().__init__("pyperclip")
        self.text = ""

    def copy(self, t):
        self.text = t

    def paste(self):
        return self.text


def install() -> None:
    fa = types.ModuleType("fastapi")
    fa.FastAPI, fa.WebSocketDisconnect, fa.Request, fa.WebSocket = FakeApp, WebSocketDisconnect, object, object
    fr = types.ModuleType("fastapi.responses")
    fr.PlainTextResponse = PlainText
    for n in ("HTMLResponse", "JSONResponse", "RedirectResponse", "Response"):
        setattr(fr, n, object)
    mss = types.ModuleType("mss")
    mss.mss = FakeSct
    sys.modules.update({"fastapi": fa, "fastapi.responses": fr, "mss": mss, "pyperclip": Clipboard(),
                        "uvicorn": types.ModuleType("uvicorn"), "webview": types.ModuleType("webview")})


class RecordingInput:
    """Replaces the Win32 SendInput layer; records what would have been injected."""

    def __init__(self):
        self.log = []
        self.last_move = (0, 0, 0.0)

    def key(self, c, d):
        self.log.append(("k", c, d))
        return True

    def move(self, x, y):
        self.log.append(("m", x, y))

    def button(self, b, d):
        self.log.append(("b", b, d))

    def wheel(self, dy, dx):
        self.log.append(("w", dy, dx))

    def cursor(self):
        return (0, 0)


class FakeWS:
    """Minimal Starlette-WebSocket look-alike."""

    def __init__(self, ip="100.80.2.2", cookie=None, origin="http://h:8080", host="h:8080"):
        import asyncio
        self.client = SimpleNamespace(host=ip)
        self.headers = {"origin": origin, "host": host}
        self.cookies = {"rd_session": cookie} if cookie else {}
        self.closed, self.out, self.q = None, [], asyncio.Queue()

    async def accept(self):
        pass

    async def close(self, code=1000):
        if self.closed is None:
            self.closed = code
        await self.q.put(None)

    async def send_text(self, t):
        self.out.append(t)

    async def send_bytes(self, b):
        self.out.append(b)

    async def receive_text(self):
        m = await self.q.get()
        if m is None:
            raise WebSocketDisconnect()
        return m
