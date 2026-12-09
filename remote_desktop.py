#!/usr/bin/env python3
"""
remote_desktop.py - RemoteDesktop.exe: ONE app with two roles.

  host    this PC can be viewed/controlled (tray icon, remote_host.py)
  client  connect to another PC (window with your hosts list, remote_client.py)

A PC can be either or both. Each role runs as its own process, so the tray keeps hosting while the
window is closed, and closing the tray never closes a session you're viewing.

  RemoteDesktop.exe              first run asks; then: host enabled -> tray (open the window from its menu),
                                 otherwise -> window. Already hosting -> opens the window.
  RemoteDesktop.exe --host       tray host (what "Start with Windows" runs)
  RemoteDesktop.exe --client     the window (optionally followed by a URL to connect straight to)

Exes still named RemoteHost.exe / RemoteClient.exe (installed by a v1.3 updater) keep their old role.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

if sys.stdout is None or sys.stderr is None:  # PyInstaller --windowed
    _devnull = open(os.devnull, "w", encoding="utf-8")
    sys.stdout = sys.stdout or _devnull
    sys.stderr = sys.stderr or _devnull

from rd_common import FROZEN, IS_WIN, __version__, host_already_running, load_app, save_app  # noqa: E402

FIRST_RUN_TEXT = (
    "Welcome to Remote Desktop v{v}.\n\n"
    "Should other devices be able to connect to THIS PC?\n\n"
    "Yes  -  this PC is a host (e.g. your gaming PC). It runs quietly in the tray;\n"
    "           you can still connect to other PCs from its menu.\n"
    "No   -  only use this PC to connect to others (e.g. a laptop).\n\n"
    "You can change this any time (Hosts screen > This PC)."
)


def own_exe() -> Path:
    return Path(sys.executable if FROZEN else __file__).resolve()


def ask_first_run() -> bool:
    if not IS_WIN:
        return False
    import ctypes
    # MB_YESNO | MB_ICONQUESTION | MB_TOPMOST  ->  IDYES = 6
    return ctypes.windll.user32.MessageBoxW(None, FIRST_RUN_TEXT.format(v=__version__), "Remote Desktop",
                                            0x04 | 0x20 | 0x40000) == 6


def choose_role(argv: list[str]) -> str:
    if "--host" in argv:
        return "host"
    if "--client" in argv:
        return "client"
    stem = own_exe().stem.lower()
    if stem.startswith("remotehost") or stem == "remote_host":
        return "host"
    if stem.startswith("remoteclient") or stem == "remote_client":
        return "client"
    app = load_app()
    if "host_enabled" not in app:
        app["host_enabled"] = ask_first_run()
        save_app(app)
    if app["host_enabled"] and not host_already_running():
        return "host"
    return "client"  # not a host, or the tray is already up: double-click = open the window


def selftest(out: str) -> int:
    """Used by the updater: this build must start and have BOTH roles' modules."""
    import pyperclip  # noqa: F401
    import webview  # noqa: F401
    import remote_host
    return remote_host.run_selftest(out)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) >= 2 and argv[0] == "--selftest":
        return selftest(argv[1])
    role = choose_role(argv)
    rest = [a for a in argv if a not in ("--host", "--client")]
    if role == "host":
        if "--console" not in rest and "--tray" not in rest:
            rest.append("--tray")  # the combined app always hosts from the tray unless asked otherwise
        import remote_host
        return remote_host.main(rest) or 0
    import remote_client
    return remote_client.main(rest) or 0


if __name__ == "__main__":
    sys.exit(main())
