"""
rd_video.py - hardware H.264 screen streaming for remote_host.py.

Pipeline (all on the GPU, the CPU barely touches pixels):
    ffmpeg ddagrab (Desktop Duplication, D3D11 frames)
      -> h264_nvenc / h264_amf / h264_qsv (GPU encoder)
      -> fragmented MP4, one fragment per frame, on stdout
      -> FMP4Parser here -> ("init", avcC, codec, w, h) + ("frame", key, sample) events
      -> WebSocket -> WebCodecs VideoDecoder in the client.

Fragmented MP4 is used instead of a raw H.264 stream because every box is size-prefixed, so a frame
is known to be complete the moment its bytes arrive (a raw stream only ends a frame when the NEXT one
starts, which would stall Eco mode, where the next frame might be seconds away).

Needs ffmpeg 6.1+ (ddagrab). `winget install Gyan.FFmpeg` is the easy way.
"""
from __future__ import annotations

import glob
import os
import shutil
import struct
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

IS_WIN = sys.platform == "win32"
_NO_WINDOW = 0x08000000 if IS_WIN else 0
DEFAULT_ENCODERS = ["h264_nvenc", "h264_amf", "h264_qsv"]


# =========================================================================================
# Fragmented-MP4 parser
# =========================================================================================
class FMP4Parser:
    """Feed it bytes from ffmpeg's stdout; it returns complete events, never partial frames."""

    def __init__(self):
        self.buf = bytearray()
        self.nal_len = 4
        self.inited = False

    def feed(self, data: bytes) -> list:
        self.buf += data
        out = []
        while len(self.buf) >= 8:
            size, typ = struct.unpack(">I4s", self.buf[:8])
            hdr = 8
            if size == 1:  # 64-bit size
                if len(self.buf) < 16:
                    break
                size = struct.unpack(">Q", self.buf[8:16])[0]
                hdr = 16
            elif size == 0:  # "to end of file": never happens for fragments, wait for more
                break
            if size < hdr or len(self.buf) < size:
                break
            box = bytes(self.buf[:size])
            del self.buf[:size]
            if typ == b"moov":
                ev = self._init(box)
                if ev:
                    out.append(ev)
            elif typ == b"mdat" and self.inited:
                sample = strip_parameter_sets(box[hdr:], self.nal_len)
                if sample:
                    out.append(("frame", self._is_key(sample), sample))
        return out

    def _init(self, moov: bytes):
        i = moov.find(b"avc1")
        j = moov.find(b"avcC")
        if i < 4 or j < 4:
            return None
        width, height = struct.unpack(">HH", moov[i - 4 + 32:i - 4 + 36])
        csize = struct.unpack(">I", moov[j - 4:j])[0]
        avcc = moov[j + 4:j - 4 + csize]
        if len(avcc) < 7:
            return None
        self.nal_len = (avcc[4] & 0x03) + 1
        self.inited = True
        codec = "avc1.%02X%02X%02X" % (avcc[1], avcc[2], avcc[3])
        return ("init", avcc_no_reorder(avcc), codec, width, height)

    def _is_key(self, sample: bytes) -> bool:
        p, n = 0, self.nal_len
        while p + n <= len(sample):
            ln = int.from_bytes(sample[p:p + n], "big")
            if ln <= 0 or p + n + ln > len(sample):
                break
            if sample[p + n] & 0x1F == 5:  # IDR slice
                return True
            p += n + ln
        return False


# =========================================================================================
# SPS fix-up: tell decoders frames are never reordered (no B-frames), so they show each frame at once
# =========================================================================================
# Without VUI bitstream_restriction, the H.264 spec makes decoders assume max_num_reorder_frames = MaxDpbFrames
# (up to 16) and hold frames back. With a still screen no new frames arrive to push them out -> a "frozen"
# picture. x264 always writes the flag; NVENC/AMF/QSV often don't. We add/patch it.
_HIGH_PROFILES = {100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135}


def _unescape(b: bytes) -> bytes:
    return b.replace(b"\x00\x00\x03", b"\x00\x00")


def _escape(b: bytes) -> bytes:
    out, zeros = bytearray(), 0
    for x in b:
        if zeros >= 2 and x <= 3:
            out.append(3)
            zeros = 0
        out.append(x)
        zeros = zeros + 1 if x == 0 else 0
    return bytes(out)


class _BR:
    def __init__(self, data: bytes):
        self.d, self.p = data, 0

    def u(self, n: int) -> int:
        v = 0
        for _ in range(n):
            byte = self.d[self.p >> 3]
            v = (v << 1) | ((byte >> (7 - (self.p & 7))) & 1)
            self.p += 1
        return v

    def ue(self) -> int:
        z = 0
        while self.u(1) == 0:
            z += 1
            if z > 31:
                raise ValueError("bad exp-golomb")
        return (1 << z) - 1 + (self.u(z) if z else 0)

    def se(self) -> int:
        k = self.ue()
        return (k + 1) // 2 if k & 1 else -(k // 2)


class _BW:
    def __init__(self):
        self.bits: list[int] = []

    def u(self, n: int, v: int):
        self.bits += [(v >> (n - 1 - i)) & 1 for i in range(n)]

    def ue(self, v: int):
        v += 1
        n = v.bit_length()
        self.u(n - 1, 0)
        self.u(n, v)

    def copy(self, br: _BR, start: int, end: int):
        save = br.p
        br.p = start
        self.bits += [br.u(1) for _ in range(end - start)]
        br.p = save

    def bytes(self) -> bytes:
        bits = self.bits + [1]  # rbsp_stop_one_bit
        bits += [0] * (-len(bits) % 8)
        return bytes(int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8))


def _skip_hrd(br: _BR):
    cnt = br.ue() + 1
    br.u(4)
    br.u(4)
    for _ in range(cnt):
        br.ue()
        br.ue()
        br.u(1)
    br.u(20)


def sps_reorder_info(sps_nal: bytes) -> dict:
    """Parse an SPS NAL (with header byte) -> {profile, num_ref, vui, restriction, reorder}."""
    br = _BR(_unescape(sps_nal[1:]))
    info = {"profile": br.u(8)}
    br.u(16)
    br.ue()
    if info["profile"] in _HIGH_PROFILES:
        cf = br.ue()
        if cf == 3:
            br.u(1)
        br.ue()
        br.ue()
        br.u(1)
        if br.u(1):
            for i in range(12 if cf == 3 else 8):
                if br.u(1):
                    last = nxt = 8
                    for _ in range(16 if i < 6 else 64):
                        if nxt:
                            nxt = (last + br.se() + 256) % 256
                        last = nxt or last
    br.ue()
    poc = br.ue()
    if poc == 0:
        br.ue()
    elif poc == 1:
        br.u(1)
        br.se()
        br.se()
        for _ in range(br.ue()):
            br.se()
    info["num_ref"] = br.ue()
    br.u(1)
    br.ue()
    br.ue()
    if not br.u(1):
        br.u(1)
    br.u(1)
    if br.u(1):
        for _ in range(4):
            br.ue()
    info["vui_pos"] = br.p
    info["vui"] = bool(br.u(1))
    info["restriction"], info["reorder"] = False, None
    if info["vui"]:
        if br.u(1) and br.u(8) == 255:
            br.u(32)
        if br.u(1):
            br.u(1)
        if br.u(1):
            br.u(4)
            if br.u(1):
                br.u(24)
        if br.u(1):
            br.ue()
            br.ue()
        if br.u(1):
            br.u(32)
            br.u(32)
            br.u(1)
        nal_hrd = br.u(1)
        if nal_hrd:
            _skip_hrd(br)
        vcl_hrd = br.u(1)
        if vcl_hrd:
            _skip_hrd(br)
        if nal_hrd or vcl_hrd:
            br.u(1)
        br.u(1)
        info["restriction_pos"] = br.p
        if br.u(1):
            info["restriction"] = True
            br.u(1)
            br.ue()
            br.ue()
            br.ue()
            br.ue()
            info["reorder"] = br.ue()
            info["max_dec_buf"] = br.ue()
    info["_br"] = br
    return info


def sps_no_reorder(sps_nal: bytes) -> bytes:
    """Return the SPS with VUI bitstream_restriction saying max_num_reorder_frames = 0.
    Unchanged if it already says so; unchanged (safe) if anything can't be parsed."""
    try:
        info = sps_reorder_info(sps_nal)
    except (IndexError, ValueError):
        return sps_nal
    if info["restriction"] and info["reorder"] == 0:
        return sps_nal
    br, w = info["_br"], _BW()
    dec_buf = max(1, info["num_ref"])
    if not info["vui"]:
        w.copy(br, 0, info["vui_pos"])
        w.u(1, 1)          # vui_parameters_present_flag
        w.u(8, 0)          # aspect, overscan, video_signal, chroma_loc, timing, nal_hrd, vcl_hrd, pic_struct = 0
    else:
        w.copy(br, 0, info["restriction_pos"])
    w.u(1, 1)              # bitstream_restriction_flag
    w.u(1, 1)              # motion_vectors_over_pic_boundaries_flag
    w.ue(2)                # max_bytes_per_pic_denom
    w.ue(1)                # max_bits_per_mb_denom
    w.ue(16)               # log2_max_mv_length_horizontal
    w.ue(16)               # log2_max_mv_length_vertical
    w.ue(0)                # max_num_reorder_frames  <- the point of all this
    w.ue(dec_buf)          # max_dec_frame_buffering (>= max_num_ref_frames)
    return sps_nal[:1] + _escape(w.bytes())


def avcc_no_reorder(avcc: bytes) -> bytes:
    """Patch every SPS inside an avcC (AVCDecoderConfigurationRecord)."""
    try:
        out = bytearray(avcc[:5])
        p = 5
        n = avcc[p] & 0x1F
        out.append(avcc[p])
        p += 1
        for _ in range(n):
            ln = struct.unpack(">H", avcc[p:p + 2])[0]
            sps = sps_no_reorder(avcc[p + 2:p + 2 + ln])
            out += struct.pack(">H", len(sps)) + sps
            p += 2 + ln
        out += avcc[p:]  # PPS and any extension bytes unchanged
        return bytes(out)
    except (IndexError, struct.error):
        return avcc


def strip_parameter_sets(sample: bytes, nal_len: int) -> bytes:
    """Remove in-band SPS/PPS (types 7/8): the decoder already has the patched ones from avcC."""
    out, p = bytearray(), 0
    while p + nal_len <= len(sample):
        ln = int.from_bytes(sample[p:p + nal_len], "big")
        if ln <= 0 or p + nal_len + ln > len(sample):
            return sample
        t = sample[p + nal_len] & 0x1F
        if t not in (7, 8):
            out += sample[p:p + nal_len + ln]
        p += nal_len + ln
    return bytes(out)


# =========================================================================================
# ffmpeg discovery + command line
# =========================================================================================
def find_ffmpeg(configured: str = "") -> str | None:
    cands = [configured] if configured else []
    w = shutil.which("ffmpeg")
    if w:
        cands.append(w)
    here = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
    cands.append(str(here / "ffmpeg.exe"))
    la = os.environ.get("LOCALAPPDATA", "")
    if la:
        cands.append(os.path.join(la, "Microsoft", "WinGet", "Links", "ffmpeg.exe"))
        cands += glob.glob(os.path.join(la, "Microsoft", "WinGet", "Packages", "Gyan.FFmpeg*", "*", "bin", "ffmpeg.exe"))
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return None


def kbps_for_quality(q: int) -> int:
    """Toolbar quality 30..95 -> 1.5..20 Mbit/s peak. Static screens cost ~0 regardless."""
    q = max(30, min(95, int(q)))
    return int(1500 + (q - 30) / 65 * 18500)


def build_cmd(ffmpeg: str, encoder: str, output_idx: int = 0, fps: int = 30, kbps: int = 8000,
              source: list | None = None, frames: int | None = None, to_null: bool = False) -> list:
    """source overrides the ddagrab input (tests use lavfi testsrc + libx264)."""
    # Constant frame rate on purpose (ddagrab's default dup_frames=1). With dup_frames=0 frames only come when the
    # screen changes, and the fragmented-MP4 muxer holds each frame until the NEXT one arrives (it needs the
    # duration), so a quiet screen showed an old picture or nothing at all (v1.3.0-1.3.2 "frozen" bug).
    # Unchanged frames cost the GPU encoder almost nothing and are a few hundred bytes each.
    src = source or ["-f", "lavfi", "-i",
                     f"ddagrab=output_idx={int(output_idx)}:framerate={int(fps)}:draw_mouse=0"]
    rate = [f"-b:v", f"{kbps}k", "-maxrate", f"{int(kbps * 1.5)}k", "-bufsize", f"{kbps}k"]
    enc = {
        "h264_nvenc": ["-c:v", "h264_nvenc", "-preset", "p1", "-tune", "ull", "-zerolatency", "1", "-delay", "0",
                       "-rc", "vbr", *rate, "-profile:v", "high"],
        "h264_amf": ["-c:v", "h264_amf", "-usage", "ultralowlatency", "-quality", "speed", "-rc", "vbr_peak", *rate],
        "h264_qsv": ["-vf", "hwmap=derive_device=qsv,format=qsv", "-c:v", "h264_qsv", "-preset", "veryfast",
                     "-look_ahead", "0", "-async_depth", "1", *rate],
        "libx264": ([] if source else ["-vf", "hwdownload,format=bgra"])
                   + ["-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-pix_fmt", "yuv420p", *rate],
    }[encoder]
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", *src, *enc,
           "-bf", "0", "-g", "100000", "-force_key_frames", "expr:gte(t,n_forced*2)", "-an"]
    if frames:
        cmd += ["-frames:v", str(frames)]
    if to_null:
        return cmd + ["-f", "null", "-"]
    return cmd + ["-fps_mode", "passthrough", "-f", "mp4",
                  "-movflags", "empty_moov+default_base_moof+frag_every_frame", "-flush_packets", "1", "pipe:1"]


def probe(ffmpeg: str | None, encoders: list[str] | None = None, timeout: float = 20) -> dict:
    """Find the first encoder that really works on this PC (driver + GPU + ddagrab). ~1-3 s."""
    if not ffmpeg:
        return {"ok": False, "encoder": None, "error": "FFmpeg not found (winget install Gyan.FFmpeg)"}
    try:
        filters = subprocess.run([ffmpeg, "-hide_banner", "-filters"], capture_output=True, timeout=10,
                                 creationflags=_NO_WINDOW).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError) as e:
        return {"ok": False, "encoder": None, "error": f"FFmpeg won't run: {e}"}
    if "ddagrab" not in filters:
        return {"ok": False, "encoder": None, "error": "FFmpeg is too old or lacks ddagrab (needs 6.1+)"}
    errors = []
    for enc in encoders or DEFAULT_ENCODERS:
        cmd = build_cmd(ffmpeg, enc, 0, 10, 4000, frames=3, to_null=True)
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=timeout, creationflags=_NO_WINDOW)
            if r.returncode == 0:
                return {"ok": True, "encoder": enc, "ffmpeg": ffmpeg, "error": None, "tried": errors}
            errors.append(f"{enc}: {r.stderr.decode('utf-8', 'replace').strip().splitlines()[-1:] or ['failed']}")
        except subprocess.TimeoutExpired:
            errors.append(f"{enc}: timed out")
        except OSError as e:
            errors.append(f"{enc}: {e}")
    return {"ok": False, "encoder": None, "ffmpeg": ffmpeg, "error": "No hardware H.264 encoder worked",
            "tried": errors}


# =========================================================================================
# Running stream
# =========================================================================================
class VideoStream:
    """One ffmpeg process. on_event(ev) is called from a reader thread with parser events,
    then ("exit", returncode, last_stderr_lines) when ffmpeg stops."""

    def __init__(self, cmd: list, on_event):
        self.cmd, self.on_event = cmd, on_event
        self.proc: subprocess.Popen | None = None
        self.stopping = False
        self.err = deque(maxlen=12)

    def start(self):
        self.proc = subprocess.Popen(self.cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, bufsize=0, creationflags=_NO_WINDOW)
        threading.Thread(target=self._read, daemon=True, name="ffmpeg-out").start()
        threading.Thread(target=self._read_err, daemon=True, name="ffmpeg-err").start()
        return self

    def _read(self):
        parser = FMP4Parser()
        out = self.proc.stdout
        try:
            while True:
                chunk = out.read(1 << 16)
                if not chunk:
                    break
                for ev in parser.feed(chunk):
                    self.on_event(ev)
        except (OSError, ValueError):
            pass
        rc = self.proc.wait()
        time.sleep(0.05)  # let stderr drain
        self.on_event(("exit", rc, list(self.err), self.stopping))

    def _read_err(self):
        try:
            for line in self.proc.stderr:
                s = line.decode("utf-8", "replace").strip()
                if s:
                    self.err.append(s)
        except (OSError, ValueError):
            pass

    def stop(self):
        self.stopping = True
        p = self.proc
        if p and p.poll() is None:
            try:
                p.terminate()
                p.wait(2)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
