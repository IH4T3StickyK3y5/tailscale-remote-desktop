"""remote_host: config, allowlists, sessions, local-user priority, actions, H.264 session plumbing."""
import asyncio
import base64
import time
from types import SimpleNamespace

import pytest

import remote_host as R
from stubs import FakeWS, PlainText

R.WebSocketDisconnect = __import__("stubs").WebSocketDisconnect


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def cfg():
    R.resolve_paths()
    return dict(R.load_config())


def test_defaults_have_no_personal_data(cfg):
    assert len(cfg["pin"]) == 8 and cfg["tailscale_ip"] == "auto" and cfg["allowed_devices"] == []
    assert cfg["video"] == "auto"


def test_allowlist():
    a = R.Allowlist(["127.0.0.1", "::1", "100.64.0.0/10"])
    assert a.ok("100.90.1.2") and a.ok("::1") and a.ok("::ffff:100.80.2.2")
    assert not a.ok("192.168.1.5") and not a.ok("") and not a.ok("garbage")
    assert R.Allowlist([]).ok("8.8.8.8")


def test_tokens(cfg):
    t = R.make_token(cfg)
    assert R.check_token(cfg, t)
    assert not R.check_token(dict(cfg, pin="00000000"), t), "PIN change invalidates sessions"
    assert not R.check_token(cfg, None) and not R.check_token(cfg, "x.y")


def test_login_lockout():
    lim = R.LoginLimiter()
    for _ in range(5):
        lim.fail("1.1.1.1")
    assert lim.locked("1.1.1.1") > 50 and not lim.locked("2.2.2.2")


def test_detect_tailscale(cfg):
    assert R.detect_tailscale(cfg) == ("100.80.1.1", "gaming-pc")


def test_session_input_mapping(cfg, inp):
    async def go():
        s = R.Session(FakeWS(), dict(cfg, local_priority=False), "x")
        await s.send_info()
        s.monitor = 2
        assert s.to_screen(0, 0) == (-1920, 0) and s.to_screen(1, 1) == (-1, 1079)
        await s.handle({"t": "kd", "c": "ControlLeft"})
        await s.handle({"t": "md", "b": 0, "x": 0.5, "y": 0.5})
        assert s.keys_down == {"ControlLeft"} and s.buttons_down == {0}
        inp.log.clear()
        await s.handle({"t": "release_all"})
        assert ("k", "ControlLeft", False) in inp.log and ("b", 0, False) in inp.log
        s.cap.close()
    run(go())


def test_local_priority(cfg, inp, monkeypatch):
    monkeypatch.setattr(R, "IS_WIN", True)

    async def go():
        s = R.Session(FakeWS(), dict(cfg, local_priority=True, local_priority_ms=1500), "x")
        await s.send_info()
        await s.handle({"t": "kd", "c": "ShiftLeft"})
        R.WATCHER.last_local = time.monotonic()
        inp.log.clear()
        await s.handle({"t": "mm", "x": .5, "y": .5})
        await s.handle({"t": "kd", "c": "KeyA"})
        assert not any(r[0] == "m" for r in inp.log) and ("k", "KeyA", True) not in inp.log
        assert ("k", "ShiftLeft", False) in inp.log, "remote's held keys are released"
        await s.handle({"t": "ku", "c": "KeyA"})
        assert ("k", "KeyA", False) in inp.log, "key-ups always pass"
        R.WATCHER.last_local = time.monotonic() - 5
        inp.log.clear()
        await s.handle({"t": "mm", "x": .5, "y": .5})
        assert inp.log and inp.log[0][0] == "m"
        s.cap.close()
    run(go())


def test_watcher_ignores_injected_and_own_moves(inp):
    w = R.LocalInputWatcher()
    w.last_local = 0
    w._cb("k", 0x100, {"injected": True})
    assert not w.active(10)
    inp.last_move = (100, 200, time.monotonic())
    w._cb("m", 0x200, {"injected": False, "x": 100, "y": 201})
    assert not w.active(10)
    w._cb("m", 0x200, {"injected": False, "x": 500, "y": 500})
    assert w.active(10)


def test_jpeg_capture_and_skip(cfg):
    from PIL import Image
    import io
    cap = R.Capturer()

    async def go():
        f = await cap.grab(1, 0.75, 70, 70, False)
        assert Image.open(io.BytesIO(f)).size == (1440, 810)
        assert await cap.grab(1, 0.75, 70, 70, False) is None, "unchanged screen is skipped"
        assert await cap.grab(1, 0.75, 70, 70, True)
    run(go())
    cap.close()


def test_device_allowlist_and_headers(cfg):
    app = R.create_app(dict(cfg, allowed_devices=["My-Laptop"]))
    mw = app.routes[("mw", "http")]

    async def nxt(req):
        return PlainText("ok")

    def req(ip):
        return SimpleNamespace(client=SimpleNamespace(host=ip), url=SimpleNamespace(path="/"))

    async def go():
        r = await mw(req("100.80.2.2"), nxt)
        assert r.body == "ok" and r.headers["X-Frame-Options"] == "DENY"
        assert (await mw(req("100.80.3.3"), nxt)).status_code == 403, "phone not allowed"
        assert (await mw(req("127.0.0.1"), nxt)).body == "ok"
        assert (await mw(req("192.168.0.5"), nxt)).status_code == 403, "LAN blocked"
        any_app = R.create_app(dict(cfg))
        assert (await any_app.routes[("mw", "http")](req("100.80.3.3"), nxt)).body == "ok"
    run(go())


def test_ws_paused_bad_token_stream_and_kick(cfg, inp):
    app = R.create_app(cfg)
    st, handler = app.state.rd, app.routes[("ws", "/ws")]
    events = []
    st["on_event"] = lambda k, who: events.append(k)

    async def go():
        tok = R.make_token(cfg)
        st["enabled"] = False
        w = FakeWS(cookie=tok)
        await handler(w)
        assert w.closed == 4503
        st["enabled"] = True
        w = FakeWS(cookie="bad")
        await handler(w)
        assert w.closed == 4401
        w = FakeWS(cookie=tok, origin="http://evil.example", host="h:8080")
        await handler(w)
        assert w.closed == 1008, "cross-site origin refused"
        w = FakeWS(cookie=tok)
        task = asyncio.create_task(handler(w))
        await asyncio.sleep(0.3)
        assert st["active"] is not None and events == ["open"]
        assert st["active"].name == "my-laptop (100.80.2.2)"
        assert any(isinstance(x, bytes) for x in w.out), "a JPEG frame was sent"
        __import__("threading").Thread(target=lambda: st["kick"](4001)).start()
        await asyncio.wait_for(task, 3)
        assert w.closed == 4001 and st["active"] is None and events[-1] == "close"
    run(go())


def test_actions(cfg, monkeypatch):
    calls = []
    monkeypatch.setattr(R, "IS_WIN", True)
    monkeypatch.setattr(R.ctypes, "windll", SimpleNamespace(user32=SimpleNamespace(LockWorkStation=lambda: calls.append("lock"))), raising=False)
    monkeypatch.setattr(R.os, "startfile", lambda p: calls.append(p), raising=False)

    async def go():
        s = R.Session(FakeWS(), dict(cfg, local_priority=False), "x")
        await s.handle({"t": "action", "a": "lock"})
        await s.handle({"t": "action", "a": "taskmgr"})
        await s.handle({"t": "action", "a": "format-c"})
        s.cap.close()
    run(go())
    assert calls == ["lock", "taskmgr.exe"]


def test_video_status_reasons(cfg):
    async def go():
        s = R.Session(FakeWS(), cfg, "x")
        R.RUNTIME["video"] = {"ok": False, "error": "FFmpeg not found"}
        assert "can't decode" in s.video_reason()
        s.client_h264 = True
        assert s.video_reason() == "FFmpeg not found"
        R.RUNTIME["video"] = {"ok": True, "encoder": "h264_nvenc", "ffmpeg": "ffmpeg"}
        assert s.video_reason() is None
        s.codec_pref = "jpeg"
        assert s.video_reason() == "JPEG selected"
        s.cap.close()
    run(go())


def test_video_session_pipeline(cfg, monkeypatch):
    """Session + VideoStream plumbing with a fake ffmpeg: init -> vcfg, frames -> binary, drop-to-keyframe,
    unexpected exit -> JPEG fallback."""
    started = []

    class FakeVS:
        def __init__(self, cmd, on_event):
            self.cmd, self.on_event, self.stopped = cmd, on_event, False
            started.append(self)

        def start(self):
            return self

        def stop(self):
            self.stopped = True

    monkeypatch.setattr(R, "VideoStream", FakeVS)
    R.RUNTIME["video"] = {"ok": True, "encoder": "h264_nvenc", "ffmpeg": "ffmpeg"}

    async def go():
        ws = FakeWS()
        s = R.Session(ws, dict(cfg, local_priority=False), "x")
        await s.send_info()
        await s.handle({"t": "caps", "h264": True})
        assert s.video is started[0] and "ddagrab=output_idx=0:framerate=30" in " ".join(started[0].cmd)
        vs = started[0]
        vs.on_event(("init", b"\x01\x64\x00\x2a\xff\xe1", "avc1.64002A", 1920, 1080))
        vs.on_event(("frame", True, b"KEY"))
        for i in range(14):
            vs.on_event(("frame", False, b"D%d" % i))
        vs.on_event(("frame", True, b"KEY2"))
        await asyncio.sleep(0.1)
        txt = [m for m in ws.out if isinstance(m, str)]
        assert any('"t":"vcfg"' in m and '"codec":"avc1.64002A"' in m for m in txt)
        assert any('"t":"video"' in m and '"on":true' in m for m in txt)
        bins = [m for m in ws.out if isinstance(m, bytes)]
        assert bins[0] == b"\x01KEY"
        assert b"\x01KEY2" in bins and len(bins) == 1 + R.VIDEO_MAX_INFLIGHT - 1 + 1, \
            "no acks -> once the limit is in flight, deltas are dropped until the next keyframe"
        # quality change restarts ffmpeg with a new bitrate; mode eco lowers fps
        await s.handle({"t": "set", "mode": "eco"})
        assert vs.stopped and "framerate=3" in " ".join(started[-1].cmd)
        # switching to JPEG stops video
        await s.handle({"t": "set", "video": "jpeg"})
        assert s.video is None and started[-1].stopped
        await s.handle({"t": "set", "video": "auto"})
        vs2 = started[-1]
        # ffmpeg dies unexpectedly -> client told, session falls back to JPEG
        vs2.on_event(("exit", 1, ["ddagrab: access lost"], False))
        await asyncio.sleep(0.1)
        assert s.video is None and not s.client_h264
        assert any('"t":"vfail"' in m and "access lost" in m for m in ws.out if isinstance(m, str))
        # pause stops, unpause doesn't restart (client is now on JPEG)
        n = len(started)
        await s.handle({"t": "pause", "v": True})
        await s.handle({"t": "pause", "v": False})
        assert len(started) == n
        s.closed = True
        await s.video_stop()
        s.cap.close()
    run(go())


def test_video_recovers_without_encoder_keyframes(cfg, monkeypatch):
    """v1.3-1.4.0 froze: NVENC's forced keyframes weren't IDR, so after the client fell behind the host waited
    for a keyframe forever. Now it restarts the stream (which starts on an IDR), and a capture interruption
    mid-session restarts instead of dropping to JPEG."""
    started = []

    class FakeVS:
        def __init__(self, cmd, on_event):
            self.cmd, self.on_event, self.stopped = cmd, on_event, False
            started.append(self)

        def start(self):
            return self

        def stop(self):
            self.stopped = True

    monkeypatch.setattr(R, "VideoStream", FakeVS)
    monkeypatch.setattr(R, "VIDEO_KEY_WAIT", 0.2)
    R.RUNTIME["video"] = {"ok": True, "encoder": "h264_nvenc", "ffmpeg": "ffmpeg"}

    async def go():
        ws = FakeWS()
        s = R.Session(ws, dict(cfg, local_priority=False), "x")
        await s.send_info()
        await s.handle({"t": "caps", "h264": True})
        vs = started[-1]
        vs.on_event(("frame", True, b"KEY"))
        for i in range(R.VIDEO_MAX_INFLIGHT + 3):  # client never acks -> falls behind
            vs.on_event(("frame", False, b"D"))
        await asyncio.sleep(0.05)
        assert s.v_drop and len(started) == 1
        await asyncio.sleep(0.3)  # encoder never sends a keyframe...
        vs.on_event(("frame", False, b"D"))
        await asyncio.sleep(0.05)
        assert vs.stopped and len(started) == 2 and s.video is started[1], "...so the stream restarts"
        assert not s.v_drop and not s.inflight
        # capture lost after the stream had been running a while -> restart, not JPEG
        vs2 = started[1]
        s.v_started -= 10
        vs2.on_event(("exit", 0, ["Error during demuxing: Generic error in an external library"], False))
        await asyncio.sleep(0.7)
        assert len(started) == 3 and s.video is started[2] and s.client_h264
        assert not any('"t":"vfail"' in m for m in ws.out if isinstance(m, str))
        s.closed = True
        await s.video_stop()
    run(go())
