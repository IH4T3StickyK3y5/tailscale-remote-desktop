"""remote_client: host list + Tailscale linking, IP migration, key capture, localhost proxy."""
import hashlib
import http.server
import json
import os
import socket
import threading
import urllib.request
from types import SimpleNamespace

import pytest

import remote_client as CL


class Win:
    def __init__(self):
        self.log = []

    def set_title(self, t):
        self.log.append(("title", t))

    def load_url(self, u):
        self.log.append(("url", u))

    def load_html(self, h):
        self.log.append(("html", len(h)))

    def evaluate_js(self, js):
        self.log.append(("js", js))


@pytest.fixture
def client(monkeypatch):
    CL.DATA.mkdir(parents=True, exist_ok=True)
    CL.CFG_PATH.write_text(json.dumps({
        "hosts": [{"name": "desk", "url": "http://100.80.1.1:8080"}, {"name": "nas", "url": "http://192.168.0.9:8080"}],
        "last": "http://100.80.1.1:8080"}))
    CL.cfg = CL.load_cfg()
    CL.window = Win()
    monkeypatch.setattr(CL, "PROXY", None)
    return CL.Api()


def test_ip_hosts_migrate_to_tailscale_names(client):
    h0 = CL.cfg["hosts"][0]
    assert h0.get("ts") == "gaming-pc" and "url" not in h0 and h0["port"] == 8080
    assert CL.cfg["last"] == "ts:gaming-pc"
    assert CL.cfg["hosts"][1]["url"] == "http://192.168.0.9:8080", "non-tailnet hosts untouched"
    assert "100.80.1.1" not in CL.CFG_PATH.read_text()


def test_discovery_and_adding(client):
    assert [d["name"] for d in client.ts_devices()] == ["my-laptop", "phone"]
    assert client.add_host("", "100.80.2.2")["ok"]
    assert any(h.get("ts") == "my-laptop" for h in CL.cfg["hosts"]), "typed Tailscale IP stored as a name"
    assert "100.80.2.2" not in CL.CFG_PATH.read_text()
    assert client.add_host("", "ftp://bad")["ok"] is False
    assert CL.resolve_host({"ts": "my-laptop", "port": 8080}) == "http://100.80.2.2:8080"
    assert CL.resolve_host({"ts": "unknown-box", "port": 8080}) == "http://unknown-box:8080", "MagicDNS fallback"


def test_connect(client):
    assert client.connect("ts:gaming-pc")["ok"] is False  # nothing listening
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    port = srv.getsockname()[1]
    client.add_host("local", f"127.0.0.1:{port}")
    key = f"http://127.0.0.1:{port}"
    assert client.connect(key)["ok"] and ("url", key) in CL.window.log and CL.cfg["last"] == key
    srv.close()


def test_key_capture(monkeypatch):
    monkeypatch.setattr(CL, "own_window_is_foreground", lambda: True)
    kc = CL.KeyCapture.__new__(CL.KeyCapture)
    kc.captured, kc.phys, kc.ok = True, set(), True
    fwd = []
    kc.fwd = SimpleNamespace(put=fwd.append)

    def k(msg, vk, scan, ext=False, inj=False):
        return kc._cb("k", msg, {"vk": vk, "scan": scan, "extended": ext, "injected": inj})

    assert k(0x100, 0x5B, 0x5B, True) is True and fwd[-1] == ("key", "MetaLeft", True), "Win swallowed + forwarded"
    assert k(0x101, 0x5B, 0x5B, True) is True and fwd[-1] == ("key", "MetaLeft", False)
    assert k(0x100, 0x41, 0x1E, inj=True) is False, "injected keys pass"
    k(0x100, 0xA2, 0x1D)
    k(0x104, 0xA5, 0x38, True)  # AltGr = fake LCtrl + RAlt
    assert kc.captured, "AltGr must not release capture"
    k(0x101, 0xA5, 0x38, True)
    k(0x101, 0xA2, 0x1D)
    k(0x100, 0xA2, 0x1D)
    assert k(0x104, 0xA4, 0x38) is True and not kc.captured, "Left Ctrl + Left Alt releases"
    assert k(0x100, 0x41, 0x1E) is False, "released -> laptop gets keys again"
    kc.captured = True
    monkeypatch.setattr(CL, "own_window_is_foreground", lambda: False)
    assert k(0x100, 0x41, 0x1E) is False and not kc.captured, "clicking away drops capture"


def test_capture_delivery_batches(monkeypatch):
    w = Win()
    monkeypatch.setattr(CL, "window", w)
    kc = CL.KeyCapture.__new__(CL.KeyCapture)
    kc._deliver([("key", "KeyA", True), ("key", "KeyA", False)])
    assert w.log[0] == ("js", 'window.rdKeys && rdKeys([["KeyA", true], ["KeyA", false]])')


def test_localhost_proxy():
    big = os.urandom(8 * 1024 * 1024)

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(big)))
            self.end_headers()
            self.wfile.write(big)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    p = CL.LocalProxy()
    local = p.url_for(f"http://127.0.0.1:{srv.server_address[1]}")
    assert local == f"http://127.0.0.1:{p.port}/"
    assert hashlib.sha256(urllib.request.urlopen(local).read()).digest() == hashlib.sha256(big).digest()
    srv.shutdown()

    echo = socket.socket()
    echo.bind(("127.0.0.1", 0))
    echo.listen()

    def serve():
        c, _ = echo.accept()
        while True:
            d = c.recv(4096)
            if not d:
                break
            c.sendall(d.upper())
        c.sendall(b"|BYE")
        c.close()
    threading.Thread(target=serve, daemon=True).start()
    p.url_for(f"http://127.0.0.1:{echo.getsockname()[1]}")
    s = socket.create_connection(("127.0.0.1", p.port))
    out = b""
    for i in range(30):
        s.sendall(b"m%02d;" % i)
        out += s.recv(4096)
    s.shutdown(socket.SHUT_WR)
    while True:
        d = s.recv(4096)
        if not d:
            break
        out += d
    assert out == b"".join(b"M%02d;" % i for i in range(30)) + b"|BYE"

    p.url_for("http://127.0.0.1:1")
    s = socket.create_connection(("127.0.0.1", p.port))
    s.settimeout(8)
    assert s.recv(10) == b"", "unreachable target -> closed cleanly"


def _client_update(monkeypatch, tmp_path, ready):
    exe = tmp_path / "RemoteClient.exe"
    exe.write_text("OLD")
    monkeypatch.setattr(CL, "FROZEN", True)
    monkeypatch.setattr(CL.sys, "executable", str(exe))
    w = Win()
    monkeypatch.setattr(CL, "window", w)
    info = {"version": "9.9.9", "url": "u", "assets": {"RemoteClient.exe": {"api": "x", "size": 10, "digest": "sha256:0"}}}

    def dl(info, name, dest, token, progress=None):
        for f in (0.1, 0.5, 1.0):
            progress(f)
        dest.write_text("NEW")
    monkeypatch.setattr(CL, "download_asset", dl)
    monkeypatch.setattr(CL, "self_test", lambda n, v: None)
    killed = []
    monkeypatch.setattr(CL, "launch", lambda e, a: SimpleNamespace(pid=1, poll=lambda: 1, kill=lambda: killed.append(1)))
    monkeypatch.setattr(CL, "wait_ready", lambda d, p, v, token=None: ready)
    monkeypatch.setattr(CL.threading, "Timer", lambda t, f: SimpleNamespace(start=lambda: None))
    res = CL.install_update(info, None)
    shown = [js for kind, js in w.log if kind == "js"]
    return exe, res, shown, killed


def test_client_update_progress_and_success(monkeypatch, tmp_path):
    exe, res, shown, _ = _client_update(monkeypatch, tmp_path, ready=True)
    assert res == {"ok": True} and exe.read_text() == "NEW"
    joined = " ".join(shown)
    for stage in ("Downloading v9.9.9... 10%", "100%", "Download verified", "Installing", "Starting v9.9.9"):
        assert stage in joined, stage


def test_client_update_rolls_back(monkeypatch, tmp_path):
    exe, res, shown, killed = _client_update(monkeypatch, tmp_path, ready=False)
    assert not res["ok"] and "rolled back" in res["error"] and exe.read_text() == "OLD" and killed
    assert any("Rolling back" in s for s in shown)
