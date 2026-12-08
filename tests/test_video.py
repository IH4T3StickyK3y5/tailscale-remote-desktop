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
    assert "ddagrab=output_idx=1:framerate=30:draw_mouse=0:dup_frames=0" in cmd
    assert "-tune ull" in cmd and "frag_every_frame" in cmd and cmd.endswith("pipe:1")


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
        p, evs = V.FMP4Parser(), []
        for i in range(0, len(raw), step):
            evs += p.feed(raw[i:i + step])
        assert len([e for e in evs if e[0] == "frame"]) == 30, step


@needs_ffmpeg
def test_frames_arrive_live_not_batched():
    stamps, done, t0 = [], threading.Event(), time.time()

    def on(ev):
        if ev[0] == "frame":
            stamps.append(time.time() - t0)
        if ev[0] == "exit":
            done.set()
    cmd = V.build_cmd(FFMPEG, "libx264", fps=2, kbps=500,
                      source=["-re", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=2"], frames=4)
    V.VideoStream(cmd, on).start()
    done.wait(20)
    assert len(stamps) == 4 and stamps[1] - stamps[0] > 0.3
