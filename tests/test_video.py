"""rd_video with a real ffmpeg (libx264 + test pattern stand in for the GPU encoder + desktop)."""
import shutil
import struct
import subprocess
import threading
import time

import pytest

import rd_video as V

FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="ffmpeg not installed")
SRC = ["-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30"]


def collect(cmd, timeout=30):
    evs, done = [], threading.Event()

    def on(ev):
        evs.append(ev)
        if ev[0] == "exit":
            done.set()
    V.VideoStream(cmd, on).start()
    assert done.wait(timeout)
    return evs


def to_annexb(avcc: bytes, samples) -> bytes:
    nl, p, out = (avcc[4] & 3) + 1, 5, bytearray()
    for count_mask in (0x1F, 0xFF):
        n = avcc[p] & count_mask
        p += 1
        for _ in range(n):
            ln = struct.unpack(">H", avcc[p:p + 2])[0]
            out += b"\0\0\0\1" + avcc[p + 2:p + 2 + ln]
            p += 2 + ln
    for s in samples:
        q = 0
        while q < len(s):
            ln = int.from_bytes(s[q:q + nl], "big")
            out += b"\0\0\0\1" + s[q + nl:q + nl + ln]
            q += nl + ln
    return bytes(out)


def test_kbps_and_cmd():
    assert V.kbps_for_quality(30) == 1500 and V.kbps_for_quality(95) == 20000
    cmd = " ".join(V.build_cmd("ffmpeg", "h264_nvenc", 1, 30, 8000))
    assert "ddagrab=output_idx=1:framerate=30:draw_mouse=0:dup_frames=0" in cmd, "frames only on screen changes"
    assert "-f flv" in cmd and "mp4" not in cmd, "FLV writes each frame immediately; MP4 held them (frozen picture)"
    assert "-tune ull" in cmd and "-flvflags no_duration_filesize" in cmd and cmd.endswith("pipe:1")
    assert "-forced-idr 1" in cmd, "NVENC's forced keyframes must be IDR, or a client that falls behind never recovers"
    assert "-forced_idr 1" in " ".join(V.build_cmd("ffmpeg", "h264_qsv", 0, 30, 8000))


def test_probe_without_ffmpeg():
    assert "not found" in V.probe(None)["error"]


@needs_ffmpeg
def test_stream_parses_and_decodes(tmp_path):
    evs = collect(V.build_cmd(FFMPEG, "libx264", fps=30, kbps=2000, source=SRC, frames=90))
    init = [e for e in evs if e[0] == "init"]
    frames = [e for e in evs if e[0] == "frame"]
    assert len(init) == 1 and init[0][3:] == (640, 360) and init[0][2].startswith("avc1.")
    assert len(frames) == 90 and [i for i, f in enumerate(frames) if f[1]] == [0, 60], "keyframe every 2 s"
    f = tmp_path / "re.h264"
    f.write_bytes(to_annexb(init[0][1], [s for _, _, s in frames]))
    probe = shutil.which("ffprobe")
    if probe:
        r = subprocess.run([probe, "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries",
                            "stream=nb_read_frames,width,height", "-of", "csv=p=0", str(f)], capture_output=True, text=True)
        assert r.stdout.strip() == "640,360,90"


@needs_ffmpeg
def test_parser_any_chunking():
    raw = subprocess.run(V.build_cmd(FFMPEG, "libx264", source=SRC, frames=30), capture_output=True).stdout
    for step in (1, 7, 4096, len(raw)):
        p, evs = V.FLVParser(), []
        for i in range(0, len(raw), step):
            evs += p.feed(raw[i:i + step])
        assert len([e for e in evs if e[0] == "frame"]) == 30, step


# ------------------------------------------------------------------ SPS "no reorder" fix (frozen-screen bug)
def _high_profile_stream(frames=20):
    cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30",
           "-frames:v", str(frames), "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
           "-profile:v", "high", "-bf", "0", "-pix_fmt", "yuv420p", "-f", "flv", "pipe:1"]
    raw = subprocess.run(cmd, capture_output=True).stdout
    real = V.avcc_no_reorder
    V.avcc_no_reorder = lambda a: a  # grab the encoder's ORIGINAL avcC
    try:
        avcc = [e for e in V.FLVParser().feed(raw) if e[0] == "init"][0][1]
    finally:
        V.avcc_no_reorder = real
    return raw, avcc


def _sps(avcc):
    ln = struct.unpack(">H", avcc[6:8])[0]
    return avcc[8:8 + ln]


def _with_sps(avcc, sps):
    ln = struct.unpack(">H", avcc[6:8])[0]
    return avcc[:6] + struct.pack(">H", len(sps)) + sps + avcc[8 + ln:]


def _strip(sps, at):
    info = V.sps_reorder_info(sps)
    w = V._BW()
    w.copy(info["_br"], 0, info[at])
    w.u(1, 0)
    return sps[:1] + V._escape(w.bytes())


@needs_ffmpeg
@pytest.mark.parametrize("variant", ["vui_pos", "restriction_pos"])
def test_sps_fix_adds_no_reorder(variant, tmp_path):
    """Headers like NVENC's (no VUI, or VUI without bitstream_restriction) make decoders buffer frames.
    The fix must add max_num_reorder_frames=0 and still decode bit-exactly the same video."""
    raw, avcc = _high_profile_stream()
    orig = V.sps_reorder_info(_sps(avcc))
    assert orig["profile"] == 100
    broken = _strip(_sps(avcc), variant)
    assert not V.sps_reorder_info(broken)["restriction"]
    fixed = V.sps_no_reorder(broken)
    info = V.sps_reorder_info(fixed)
    assert info["restriction"] and info["reorder"] == 0 and info["max_dec_buf"] >= info["num_ref"]
    assert info["profile"] == orig["profile"] and info["num_ref"] == orig["num_ref"]
    # decode the whole stream with the fixed header: same frame count, no B-frame delay
    P = V.FLVParser()
    frames = [e for e in P.feed(raw) if e[0] == "frame"]
    f = tmp_path / "fixed.h264"
    f.write_bytes(to_annexb(_with_sps(avcc, fixed), [s for _, _, s in frames]))
    probe = shutil.which("ffprobe")
    if probe:
        r = subprocess.run([probe, "-v", "error", "-count_frames", "-show_entries",
                            "stream=nb_read_frames,profile,has_b_frames", "-of", "csv=p=0", str(f)],
                           capture_output=True, text=True)
        assert r.stdout.strip() == "High,0,20", r.stdout + r.stderr


@needs_ffmpeg
def test_parser_emits_patched_avcc():
    raw, _ = _high_profile_stream(5)
    init = [e for e in V.FLVParser().feed(raw) if e[0] == "init"][0]
    info = V.sps_reorder_info(_sps(init[1]))
    assert info["restriction"] and info["reorder"] == 0


def test_sps_fix_is_safe_on_garbage():
    assert V.sps_no_reorder(b"\x67\xff") == b"\x67\xff"
    assert V.avcc_no_reorder(b"\x01\x02") == b"\x01\x02"


def test_escape_roundtrip():
    for data in (b"\x00\x00\x01\x00\x00\x00\x00\x00\x03", bytes(range(256)) * 3, b"\x00" * 50):
        esc = V._escape(data)
        assert b"\x00\x00\x00" not in esc and b"\x00\x00\x01" not in esc and b"\x00\x00\x02" not in esc
        assert V._unescape(esc) == data


def test_strip_parameter_sets():
    nal = lambda t, body: struct.pack(">I", len(body) + 1) + bytes([t]) + body  # noqa: E731
    sample = nal(0x67, b"sps") + nal(0x68, b"pps") + nal(0x06, b"sei") + nal(0x65, b"idr")
    assert V.strip_parameter_sets(sample, 4) == nal(0x06, b"sei") + nal(0x65, b"idr")
    assert V.strip_parameter_sets(b"\x00\x00\x09junk", 4) == b"\x00\x00\x09junk", "malformed -> unchanged"


def _arrivals(src, secs=None):
    stamps, done, t0 = [], threading.Event(), time.time()

    def on(ev):
        if ev[0] == "frame":
            stamps.append(time.time() - t0)
        if ev[0] == "exit":
            done.set()
    cmd = V.build_cmd(FFMPEG, "libx264", kbps=400, source=src)
    if secs:
        i = cmd.index("-an")
        cmd[i:i] = ["-t", str(secs)]
    V.VideoStream(cmd, on).start()
    done.wait(30)
    return stamps


@needs_ffmpeg
def test_screen_change_frames_arrive_immediately():
    """The v1.3.0-1.3.3 freeze: frames made only on screen changes (here at 0 s and 3 s) were held by the MP4
    muxer until the NEXT change. With FLV each must arrive right away: the 0 s frame long before the 3 s one."""
    s = _arrivals(["-re", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=10:d=5,select='eq(n\\,0)+eq(n\\,30)'"])
    assert len(s) == 2, s
    assert s[0] < 1.5, f"first frame held back until {s[0]:.2f}s (frozen-picture bug)"
    assert s[1] - s[0] > 1.5, f"second frame should come ~2.5-3 s later, not together: {s}"


@needs_ffmpeg
def test_steady_frames_arrive_as_made():
    s = _arrivals(["-re", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=1/2"], secs=4.5)
    assert len(s) >= 2 and s[0] < 1.5 and 1.4 < s[1] - s[0] < 2.6, s


@needs_ffmpeg
def test_dimensions_from_sps():
    for w, h in ((1920, 1080), (1366, 768), (2560, 1440)):
        raw = subprocess.run(V.build_cmd(FFMPEG, "libx264", source=["-f", "lavfi", "-i", f"testsrc2=size={w}x{h}:rate=5"],
                                         frames=2), capture_output=True).stdout
        init = [e for e in V.FLVParser().feed(raw) if e[0] == "init"][0]
        assert init[3:] == (w, h), (init[3:], w, h)


def test_flv_rejects_garbage():
    with pytest.raises(ValueError):
        V.FLVParser().feed(b"NOTFLV" + b"\0" * 20)
