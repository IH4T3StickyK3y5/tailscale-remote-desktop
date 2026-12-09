"""Drive the whole tray menu with a fake pystray that enforces pystray's real action-arity rules."""
import sys
import types
from types import SimpleNamespace

import remote_host as R


def _assert_action(a):
    if a is None:
        return lambda *_: None
    n = a.__code__.co_argcount
    if n == 0:
        return lambda *_: a()
    if n == 1:
        return lambda icon, *_: a(icon)
    if n == 2:
        return a
    raise ValueError(f"pystray rejects actions taking {n} args")


class Menu:
    pass


class MenuItem:
    def __init__(self, text, action, checked=None, radio=False, default=False, enabled=True, visible=True):
        self.text, self.visible = text, visible
        self.submenu = action if isinstance(action, Menu) else None
        self.action = None if self.submenu else _assert_action(action)
        self.checked, self.enabled = checked, enabled

    def render(self):
        val = lambda v: v(self) if callable(v) else v  # noqa: E731
        return val(self.text), val(self.checked), val(self.enabled)


class _Menu(Menu):
    def __init__(self, *items):
        self._items = items[0] if len(items) == 1 and callable(items[0]) else items

    @property
    def items(self):
        return tuple(self._items()) if callable(self._items) else self._items


_Menu.SEPARATOR = MenuItem("-", None)
RESULT = {}


class Icon:
    def __init__(self, name, img, title, menu):
        self.menu, self.icon, self.title, self.notes = menu, img, title, []

    def notify(self, t, title=None):
        self.notes.append(t)

    def update_menu(self):
        pass

    def stop(self):
        pass

    def run(self, setup=None):
        if setup:
            setup(self)
        rendered = []

        def walk(m):
            for it in m.items:
                rendered.append(it.render()[0])
                if it.submenu:
                    walk(it.submenu)
        walk(self.menu)
        RESULT["rendered"] = rendered
        top = {it.render()[0]: it for it in self.menu.items}
        sub = top["Allowed devices"].submenu
        dev = [it for it in sub.items if it.render()[0].startswith("my-laptop")][0]
        dev.action(self, dev)
        RESULT["after_add"] = list(RESULT["cfg"]["allowed_devices"])
        assert dev.render()[1] is True
        dev.action(self, dev)
        RESULT["after_remove"] = list(RESULT["cfg"]["allowed_devices"])
        lp = [it for it in self.menu.items if it.render()[0].startswith("Pause remote input")][0]
        lp.action(self, lp)
        RESULT["lp"] = RESULT["cfg"]["local_priority"]
        acc = top["Accept connections"]
        acc.action(self, acc)
        acc.action(self, acc)
        RESULT["status"] = self.menu.items[1].render()[0]
        RESULT["ts_line"] = self.menu.items[2].render()[0]


def test_tray_menu(monkeypatch):
    ps = types.ModuleType("pystray")
    ps.MenuItem, ps.Menu, ps.Icon = MenuItem, _Menu, Icon
    monkeypatch.setitem(sys.modules, "pystray", ps)

    class FakeServer:
        started, should_exit = False, False

        def run(self):
            self.started = True

    monkeypatch.setattr(R, "make_server", lambda app, b, p: FakeServer())
    monkeypatch.setattr(R, "autostart_get", lambda: None)
    monkeypatch.setattr(R, "start_video_probe", lambda cfg: R.RUNTIME.update(video={"ok": True, "encoder": "h264_nvenc"}))
    monkeypatch.setattr(R.os, "_exit", lambda code: (_ for _ in ()).throw(SystemExit(code)))
    R.resolve_paths()
    real_load = R.load_config

    def load():
        RESULT["cfg"] = real_load()
        return RESULT["cfg"]
    monkeypatch.setattr(R, "load_config", load)
    try:
        R.run_tray(SimpleNamespace(bind=None, port=None, pin=None, post_update=False))
    except SystemExit:
        pass
    r = RESULT["rendered"]
    for item in ("Allowed devices", "Check for updates...", "Start with Windows", "Video: H.264 (h264_nvenc)",
                 "Lock this PC when the viewer disconnects", "Quit"):
        assert item in r, item
    assert any(t.startswith("my-laptop") for t in r)
    assert RESULT["after_add"] == ["my-laptop"] and RESULT["after_remove"] == []
    assert RESULT["lp"] is False and RESULT["status"].startswith("Idle")
    assert RESULT["ts_line"] == "Tailscale: gaming-pc (100.80.1.1)"
