"""Run the real web client in headless Chrome: H.264 via WebCodecs, JPEG fallback, Keys menu, sharp scaling.
Needs ffmpeg, node, the playwright npm package and Google Chrome; skipped otherwise."""
import base64
import io
import json
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

import rd_video as V

ROOT = Path(__file__).resolve().parents[1]
CHROME = next((p for p in ("/usr/bin/google-chrome", "/usr/bin/google-chrome-stable") if os.path.exists(p)), None)


def _playwright():
    for base in (str(ROOT), "/opt/npm-tools"):
        try:
            r = subprocess.run(["node", "-e", "console.log(require.resolve('playwright'))"], cwd=base,
                               capture_output=True, text=True, timeout=20)
            if r.returncode == 0:
                return r.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    return None


PW = _playwright() if shutil.which("node") else None


@pytest.mark.skipif(not (shutil.which("ffmpeg") and PW and CHROME), reason="needs ffmpeg + node playwright + Chrome")
def test_client_in_chrome(tmp_path):
    from PIL import Image
    evs, done = [], threading.Event()

    def on(e):
        evs.append(e)
        if e[0] == "exit":
            done.set()
    V.VideoStream(V.build_cmd("ffmpeg", "libx264", kbps=3000, source=["-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30"],
                              frames=30), on).start()
    assert done.wait(30)
    init = [e for e in evs if e[0] == "init"][0]
    buf = io.BytesIO()
    Image.new("RGB", (640, 360), (200, 30, 30)).save(buf, "JPEG", quality=80)
    (tmp_path / "fixture.json").write_text(json.dumps({
        "codec": init[2], "desc": base64.b64encode(init[1]).decode(), "w": init[3], "h": init[4],
        "frames": [[1 if k else 0, base64.b64encode(s).decode()] for _, k, s in [e for e in evs if e[0] == "frame"]],
        "jpeg": base64.b64encode(buf.getvalue()).decode()}))
    src = (ROOT / "remote_host.py").read_text(encoding="utf-8")
    (tmp_path / "client.html").write_text(re.search(r'CLIENT_HTML = r"""(.*?)"""', src, re.S).group(1), encoding="utf-8")
    script = (Path(__file__).parent / "browser_e2e.js").read_text().replace("__PLAYWRIGHT__", PW.replace("\\", "/")) \
        .replace("__CHROME__", CHROME)
    (tmp_path / "e2e.js").write_text(script)
    r = subprocess.run(["node", "e2e.js"], cwd=tmp_path, capture_output=True, text=True, timeout=180)
    print(r.stdout)
    assert "E2E PASSED" in r.stdout, r.stdout + r.stderr
