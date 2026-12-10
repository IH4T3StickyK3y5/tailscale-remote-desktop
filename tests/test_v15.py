"""v1.5: real cursor shapes, automatic H.264 bitrate, per-device settings, connection readout."""
import asyncio
import base64
import io
import json

import pytest

import rd_common as C
import remote_host as R
from stubs import FakeWS


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def cfg():
    R.resolve_paths()
    return dict(R.load_config())


@pytest.fixture
def prefs_file(tmp_path, monkeypatch):
    monkeypatch.setattr(R, "PREFS", R.ClientPrefs(tmp_path / "client_prefs.json"))
    return tmp_path / "client_prefs.json"


# ---- cursor shapes ------------------------------------------------------------------------
def _mono(and_rows, xor_rows, w):
    """1 bpp rows (lists of 0/1) -> bytes padded to 4-byte rows, AND on top of XOR."""
    stride = ((w + 31) // 32) * 4
    out = bytearray()
    for row in and_rows + xor_rows:
        b = bytearray(stride)
        for x, v in enumerate(row):
            if v:
                b[x >> 3] |= 0x80 >> (x & 7)
        out += b
    return bytes(out), stride


def test_monochrome_cursor_including_invert_pixels():
    w = h = 4
    AND = [[1, 1, 1, 1], [1, 0, 0, 1], [1, 1, 1, 1], [1, 1, 1, 1]]
    XOR = [[0, 0, 0, 0], [0, 0, 1, 0], [0, 0, 0, 0], [0, 1, 0, 0]]  # (1,1) black, (2,1) white, (1,3) invert
    mask, stride = _mono(AND, XOR, w)
    px = R.cursor_rgba(w, h, mask, stride, None)
    at = lambda x, y: tuple(px[(y * w + x) * 4:(y * w + x) * 4 + 4])  # noqa: E731
    assert at(1, 1) == (0, 0, 0, 255) and at(2, 1) == (255, 255, 255, 255)
    assert at(0, 0) == (0, 0, 0, 0), "AND=1, XOR=0 is transparent"
    assert at(1, 3) == (0, 0, 0, 255), "invert pixels (I-beam) become black..."
    assert at(0, 3) == (255, 255, 255, 255) and at(2, 3) == (255, 255, 255, 255) and at(1, 2) == (255, 255, 255, 255), \
        "...with a white outline so they show on dark backgrounds"


def test_colour_cursor_alpha_and_mask_fallback():
    w, h = 2, 1
    mask, stride = _mono([[0, 1]], [], w)
    # 32 bpp with alpha: premultiplied half-transparent red -> straight
    color = bytes([0, 0, 128, 128, 0, 0, 0, 0])  # BGRA
    px = R.cursor_rgba(w, h, mask, stride, color)
    assert tuple(px[:4]) == (255, 0, 0, 128) and px[7] == 0
    # no alpha at all (old-style colour cursor): the AND mask decides
    color = bytes([255, 0, 0, 0, 0, 255, 0, 0])
    px = R.cursor_rgba(w, h, mask, stride, color)
    assert tuple(px[:4]) == (0, 0, 255, 255) and px[7] == 0


def test_cursor_png_roundtrip_and_empty():
    from PIL import Image
    rgba = bytes([255, 0, 0, 255] * 4)
    png = R.cursor_png(2, 2, rgba)
    img = Image.open(io.BytesIO(base64.b64decode(png)))
    assert img.size == (2, 2) and img.mode == "RGBA"
    assert R.cursor_png(2, 2, bytes(16)) == "", "fully transparent = hidden cursor"


def test_session_sends_each_shape_once(cfg):
    async def go():
        ws = FakeWS()
        s = R.Session(ws, cfg, "x")
        await s.send_shape(("c1", "PNGDATA", 3, 4))
        await s.send_shape(("c2", "OTHER", 0, 0))
        await s.send_shape(("c1", "PNGDATA", 3, 4))
        await s.send_shape(("none",))
        await s.send_shape(None)
        msgs = [json.loads(m) for m in ws.out if isinstance(m, str)]
        assert msgs[0] == {"t": "cshape", "id": "c1", "hx": 3, "hy": 4, "png": "PNGDATA"}
        assert "png" in msgs[1] and "png" not in msgs[2], "the image goes once per session, then just its id"
        assert msgs[3]["id"] == "none" and msgs[4]["id"] is None
    run(go())


# ---- automatic bitrate --------------------------------------------------------------------
def test_bitrate_steps_down_fast_and_up_slowly():
    b = R.BitrateController(12000)
    assert b.kbps == 12000
    t = 100.0
    assert b.tick(t, 0.05, 2, 0) is None, "healthy at the ceiling: stay"
    assert b.tick(t + 0.5, 0.05, 2, 3) == 7200, "frames dropped -> step down"
    assert b.tick(t + 1.0, 0.05, 2, 6) is None, "at most one step down every few seconds"
    assert b.tick(t + 3.6, 0.5, 2, 6) == 4320, "slow acks -> down again"
    assert b.tick(t + 7.0, 0.05, 10, 6) == 2592, "a queue of unacked frames -> down again"
    for i in range(10):
        b.tick(t + 10.5 + i * 3, 0.5, 2, 6)
    assert b.kbps == R.BitrateController.MIN_KBPS, "never below the floor"
    t2 = t + 50
    ups = [b.tick(t2 + i * 0.5, 0.05, 1, 6) for i in range(int(40 / 0.5))]
    ups = [u for u in ups if u]
    assert ups and ups[0] == int(R.BitrateController.MIN_KBPS * 1.35), "climbs back once the link is healthy"
    assert len(ups) <= 4, "...but slowly (each step costs a stream restart)"
    b.set_max(5000)
    assert b.kbps == 5000 and b.max == 5000, "the Quality slider resets it straight away"


def test_bitrate_starts_from_remembered_value():
    assert R.BitrateController(12000, 3000).kbps == 3000
    assert R.BitrateController(12000, 50000).kbps == 12000
    assert R.BitrateController(12000, 10).kbps == R.BitrateController.MIN_KBPS


def test_bitrate_change_restarts_stream(cfg, prefs_file, monkeypatch):
    started = []

    class FakeVS:
        def __init__(self, cmd, on_event):
            self.cmd, self.on_event = cmd, on_event
            started.append(self)

        def start(self):
            return self

        def stop(self):
            pass

    monkeypatch.setattr(R, "VideoStream", FakeVS)
    R.RUNTIME["video"] = {"ok": True, "encoder": "h264_nvenc", "ffmpeg": "ffmpeg"}

    async def go():
        ws = FakeWS()
        s = R.Session(ws, dict(cfg, local_priority=False), "x")
        s.name = "laptop"
        await s.send_info()
        await s.handle({"t": "caps", "h264": True})
        kb = s.brc.kbps
        assert f"{kb}k" in " ".join(started[-1].cmd)
        s.v_dropped = 5
        task = asyncio.create_task(s.sender())
        await asyncio.sleep(0.8)
        s.closed = True
        s.wake.set()
        await asyncio.wait_for(task, 3)
        assert len(started) == 2 and f"{s.brc.kbps}k" in " ".join(started[-1].cmd) and s.brc.kbps < kb
        assert json.loads(prefs_file.read_text())["laptop"]["kbps"] == s.brc.kbps, "remembered for next time"
        stats = [json.loads(m) for m in ws.out if isinstance(m, str) and '"hstats"' in m]
        assert stats and stats[-1]["dropped"] == 5
        await s.video_stop()
    run(go())


# ---- per-device settings ------------------------------------------------------------------
def test_settings_remembered_per_device(cfg, prefs_file):
    async def go():
        ws = FakeWS()
        s = R.Session(ws, cfg, "100.80.2.2")
        s.name = "my-laptop (100.80.2.2)"
        s.apply_prefs()
        await s.send_info()
        await s.handle({"t": "set", "mode": "normal", "quality": 60, "monitor": 1, "video": "jpeg"})
        saved = json.loads(prefs_file.read_text())["my-laptop (100.80.2.2)"]
        assert saved["mode"] == "normal" and saved["quality"] == 60 and saved["video"] == "jpeg"

        s2 = R.Session(FakeWS(), cfg, "100.80.2.2")
        s2.name = "my-laptop (100.80.2.2)"
        s2.apply_prefs()
        assert (s2.mode, s2.target_q, s2.codec_pref) == ("normal", 60, "jpeg")
        assert s2.brc.max == R.kbps_for_quality(60)
        other = R.Session(FakeWS(), cfg, "100.80.3.3")
        other.name = "phone (100.80.3.3)"
        other.apply_prefs()
        assert other.mode == cfg["default_mode"], "another device keeps its own settings"
    run(go())


def test_remembered_monitor_that_no_longer_exists(cfg, prefs_file):
    R.prefs().update("laptop", monitor=4)

    async def go():
        s = R.Session(FakeWS(), cfg, "x")
        s.name = "laptop"
        s.apply_prefs()
        await s.send_info()
        assert 1 <= s.monitor <= len(s.mons)
    run(go())


def test_prefs_file_corrupt_or_missing(tmp_path):
    p = tmp_path / "client_prefs.json"
    p.write_text("not json")
    cp = R.ClientPrefs(p)
    assert cp.get("x") == {}
    cp.update("x", mode="eco", bogus=1)
    assert json.loads(p.read_text()) == {"x": {"mode": "eco"}}


# ---- connection readout -------------------------------------------------------------------
def test_tailscale_path(monkeypatch):
    st = json.loads(json.dumps(__import__("stubs").FAKE_TAILNET))
    st["Peer"]["a"]["CurAddr"] = "203.0.113.5:41641"
    st["Peer"]["b"]["Relay"] = "lhr"
    monkeypatch.setattr(C, "tailscale_status", lambda max_age=10.0: st)
    assert C.tailscale_path("100.80.2.2") == {"path": "direct", "relay": ""}
    assert C.tailscale_path("100.80.3.3") == {"path": "relayed", "relay": "lhr"}
    assert C.tailscale_path("100.99.9.9") == {"path": None, "relay": ""}
    monkeypatch.setattr(C, "tailscale_status", lambda max_age=10.0: None)
    assert C.tailscale_path("100.80.2.2")["path"] is None


def test_ping_pong_and_stats(cfg, monkeypatch):
    monkeypatch.setattr(R, "tailscale_path", lambda ip: {"path": "relayed", "relay": "lhr"})

    async def go():
        ws = FakeWS()
        s = R.Session(ws, cfg, "100.80.2.2")
        await s.handle({"t": "ping", "ts": 123.5})
        await s.send_stats()
        msgs = [json.loads(m) for m in ws.out if isinstance(m, str)]
        assert {"t": "pong", "ts": 123.5} in msgs
        st = [m for m in msgs if m["t"] == "hstats"][0]
        assert st["path"] == "relayed" and st["relay"] == "lhr" and st["kbps"] is None, "no bitrate in JPEG mode"
    run(go())
