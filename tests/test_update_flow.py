"""Host updater end to end (with fakes for GitHub, the exe and tkinter): progress window stages,
success hand-over, and automatic rollback."""
import sys
import threading
import time
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

import remote_host as R
import test_tray as T


class FakeTk:
    """Records what the progress window would display."""
    shown: list = []
    closed = threading.Event()

    def __init__(self):
        self._after = []

    def title(self, t):
        pass

    def resizable(self, *a):
        pass

    def attributes(self, *a):
        pass

    def protocol(self, *a):
        pass

    def update_idletasks(self):
        pass

    def winfo_width(self):
        return 400

    winfo_height = winfo_screenwidth = winfo_screenheight = winfo_width

    def geometry(self, g):
        pass

    def after(self, ms, fn):
        self._after.append(fn)

    def destroy(self):
        FakeTk.closed.set()
        self._dead = True

    def mainloop(self):
        while not getattr(self, "_dead", False):
            fns, self._after = self._after, []
            for f in fns:
                f()
            time.sleep(0.01)


class W:
    def __init__(self, *a, text="", **k):
        self.text = text

    def pack(self, **k):
        pass

    def config(self, **k):
        if "text" in k:
            FakeTk.shown.append(k["text"])

    def start(self, *a):
        FakeTk.shown.append("<spinner>")

    def stop(self):
        pass

    def __setitem__(self, k, v):
        FakeTk.shown.append(f"<{int(v)}%>")


@pytest.fixture
def fake_tk(monkeypatch):
    tk = types.ModuleType("tkinter")
    tk.Tk = FakeTk
    ttk = types.ModuleType("tkinter.ttk")
    ttk.Frame = ttk.Label = ttk.Progressbar = W
    tk.ttk = ttk
    monkeypatch.setitem(sys.modules, "tkinter", tk)
    monkeypatch.setitem(sys.modules, "tkinter.ttk", ttk)
    FakeTk.shown, FakeTk.closed = [], threading.Event()
    return FakeTk


def test_progress_window_without_tkinter(monkeypatch):
    monkeypatch.setitem(sys.modules, "tkinter", None)  # import fails
    ui = R.UpdateProgress("x")
    assert ui.ok is False
    ui.set("anything", 50)
    ui.close()


def test_progress_window_messages(fake_tk):
    ui = R.UpdateProgress("Updating")
    assert ui.ok
    ui.set("Downloading... 10%", 6)
    ui.set("Testing...", None)
    ui.set("Done", 100)
    ui.close()
    assert fake_tk.closed.wait(2)
    assert fake_tk.shown == ["Downloading... 10%", "<6%>", "Testing...", "<spinner>", "Done", "<100%>"]


def _run_update(monkeypatch, tmp_path, ready: bool):
    exe = tmp_path / "RemoteHost.exe"
    exe.write_text("OLD")
    monkeypatch.setattr(R, "FROZEN", True)
    monkeypatch.setattr(R.sys, "executable", str(exe))
    info = {"version": "9.9.9", "newer": True, "url": "u",
            "assets": {"RemoteHost.exe": {"api": "x", "size": 40_000_000, "digest": "sha256:00"}}}
    monkeypatch.setattr(R, "check_latest", lambda repo, token: info)

    def fake_download(info, name, dest, token, progress=None):
        for f in (0.25, 0.5, 1.0):
            progress(f)
        dest.write_text("NEW")
        return dest
    monkeypatch.setattr(R, "download_asset", fake_download)
    monkeypatch.setattr(R, "self_test", lambda new, v: None)
    monkeypatch.setattr(R, "ask_yes_no", lambda text: True)
    boxes = []
    monkeypatch.setattr(R, "message_box", lambda text, error=False: boxes.append(text))
    launched = []

    class Proc:
        pid = 99

        def poll(self):
            return 1

        def kill(self):
            launched.append("killed")

    monkeypatch.setattr(R, "launch", lambda e, a: launched.append((Path(e).read_text(), a)) or Proc())
    monkeypatch.setattr(R, "wait_ready", lambda d, p, v, timeout=45, token=None: ready)
    monkeypatch.setattr(R, "release_instance", lambda: None)
    monkeypatch.setattr(R, "single_instance", lambda wait_s=0: True)
    starts = []

    class FakeServer:
        should_exit = False

        def __init__(self):
            self.started = False

        def run(self):
            starts.append(1)
            self.started = True

    monkeypatch.setattr(R, "make_server", lambda app, b, p: FakeServer())
    monkeypatch.setattr(R, "autostart_get", lambda: None)
    monkeypatch.setattr(R, "start_video_probe", lambda cfg: None)
    monkeypatch.setattr(R.os, "_exit", lambda code: (_ for _ in ()).throw(SystemExit(code)))
    done = threading.Event()

    class Icon(T.Icon):
        def stop(self):
            done.set()

        def run(self, setup=None):
            item = [it for it in self.menu.items if it.render()[0] == "Check for updates..."][0]
            item.action(self, item)
            done.wait(5) if ready else time.sleep(1.0)

    ps = types.ModuleType("pystray")
    ps.MenuItem, ps.Menu, ps.Icon = T.MenuItem, T._Menu, Icon
    monkeypatch.setitem(sys.modules, "pystray", ps)
    R.resolve_paths()
    try:
        R.run_tray(SimpleNamespace(bind=None, port=None, pin=None, post_update=False))
    except SystemExit:
        pass
    return exe, launched, boxes, starts


def test_update_success(monkeypatch, tmp_path, fake_tk):
    exe, launched, boxes, starts = _run_update(monkeypatch, tmp_path, ready=True)
    assert exe.read_text() == "NEW" and len(launched) == 1 and launched[0][0] == "NEW" and not boxes
    args = launched[0][1]
    assert args[:2] == ["--host", "--post-update"] and len(args[2]) == 16  # one-time handshake token
    text = " | ".join(t for t in fake_tk.shown if not t.startswith("<"))
    for stage in ("Downloading... 25%", "Downloading... 100%", "Download verified", "self-test", "Installing",
                  "Starting v9.9.9", "Updated to v9.9.9"):
        assert stage in text, (stage, text)
    assert fake_tk.closed.wait(3)


def test_update_failure_rolls_back(monkeypatch, tmp_path, fake_tk):
    exe, launched, boxes, starts = _run_update(monkeypatch, tmp_path, ready=False)
    deadline = time.time() + 5
    while not boxes and time.time() < deadline:
        time.sleep(0.05)
    assert exe.read_text() == "OLD", "old exe restored"
    assert "killed" in launched and len(starts) == 2, "new version killed, server restarted"
    assert boxes and "rolled back" in boxes[0]
    text = " | ".join(t for t in fake_tk.shown if not t.startswith("<"))
    assert "Rolling back" in text and "Rolled back to v" in text
