"""rd_common: key map, Tailscale parsing, versions, updater download/verify/self-test/swap/rollback."""
import hashlib
import http.server
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import rd_common as C


def test_key_map():
    assert C.code_from_hook(0x41, 0x1E, False) == "KeyA"
    assert C.code_from_hook(0x26, 0x48, True) == "ArrowUp"
    assert C.code_from_hook(0x5B, 0x5B, True) == "MetaLeft"
    assert C.code_from_hook(0x0D, 0x1C, True) == "NumpadEnter"
    assert C.code_from_hook(0x13, 0x45, False) == "Pause"
    assert C.code_from_hook(0x7C, 0x64, False) == "F13"
    assert C.code_from_hook(0xFF, 0x99, False) is None


def test_tailscale_helpers():
    me = C.tailscale_self(0)
    assert (me["name"], me["ip"], me["self"]) == ("gaming-pc", "100.80.1.1", True)
    assert [p["name"] for p in C.tailscale_peers(0)] == ["my-laptop", "phone"]
    assert C.tailscale_resolve("MY-LAPTOP") == "100.80.2.2"
    assert C.tailscale_resolve("my-laptop.tail1234.ts.net") == "100.80.2.2"
    assert C.tailscale_lookup_ip("100.80.3.3")["name"] == "phone"
    assert C.tailscale_lookup_ip("1.2.3.4") is None


@pytest.mark.skipif(sys.platform == "win32", reason="uses a shebang script as a fake tailscale CLI")
def test_tailscale_cli_parsing(tmp_path, monkeypatch, real_tailscale_status):
    from stubs import FAKE_TAILNET
    cli = tmp_path / "tailscale"
    cli.write_text(f"#!{sys.executable}\nprint({json.dumps(json.dumps(FAKE_TAILNET))})\n")
    cli.chmod(0o755)
    monkeypatch.setattr(C, "tailscale_cli", lambda: str(cli))
    C._TS_CACHE.update(t=0.0, data=None)
    assert real_tailscale_status(0)["Self"]["HostName"] == "gaming-pc"


@pytest.mark.parametrize("tag,expect", [("v1.2.0", (1, 2, 0)), ("v.1.2.0", (1, 2, 0)), ("1.2", (1, 2, 0)),
                                        ("V1.3.0-beta", (1, 3, 0)), ("junk", (0,)), ("", (0,))])
def test_parse_version(tag, expect):
    assert C.parse_version(tag) == expect


def test_version_order():
    assert C.parse_version("v1.10.0") > C.parse_version("1.9.9") > C.parse_version("v1.2.0")


# ---------------------------------------------------------------- fake GitHub
PAYLOAD = b"MZ" + os.urandom(5000)
GOOD = hashlib.sha256(PAYLOAD).hexdigest()


@pytest.fixture(scope="module")
def github():
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            port = self.server.server_address[1]
            if self.path == "/api/asset":
                assert self.headers.get("Authorization") == "Bearer tok"
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{port}/cdn/file")
                self.end_headers()
            elif self.path == "/cdn/file":  # signed CDN URLs reject requests that carry the token
                self.send_response(400 if self.headers.get("Authorization") else 200)
                self.end_headers()
                if not self.headers.get("Authorization"):
                    self.wfile.write(PAYLOAD)
            elif self.path == "/api/sums":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(f"{GOOD}  RemoteHost.exe\n".encode())
            elif self.path == "/api/notexe":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"hello")
            else:
                self.send_response(404)
                self.end_headers()

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def _info(base, digest):
    return {"version": "9.9.9", "assets": {"RemoteHost.exe": {"api": base + "/api/asset", "size": len(PAYLOAD),
                                                             "digest": digest}}}


def test_download_verified_and_auth_not_leaked(github, tmp_path):
    dest = C.download_asset(_info(github, "sha256:" + GOOD), "RemoteHost.exe", tmp_path / "new.exe", "tok")
    assert dest.read_bytes() == PAYLOAD


def test_download_bad_digest_changes_nothing(github, tmp_path):
    with pytest.raises(C.UpdateError, match="SHA-256"):
        C.download_asset(_info(github, "sha256:" + "0" * 64), "RemoteHost.exe", tmp_path / "x.exe", "tok")
    assert not list(tmp_path.iterdir())


def test_download_needs_some_checksum(github, tmp_path):
    info = _info(github, None)
    with pytest.raises(C.UpdateError, match="checksum"):
        C.download_asset(info, "RemoteHost.exe", tmp_path / "y.exe", "tok")
    info["assets"]["SHA256SUMS.txt"] = {"api": github + "/api/sums", "size": 0, "digest": None}
    assert C.download_asset(info, "RemoteHost.exe", tmp_path / "y.exe", "tok").read_bytes() == PAYLOAD


def test_download_rejects_non_exe(github, tmp_path):
    info = {"assets": {"a.exe": {"api": github + "/api/notexe", "size": 5,
                                 "digest": "sha256:" + hashlib.sha256(b"hello").hexdigest()}}}
    with pytest.raises(C.UpdateError, match="executable"):
        C.download_asset(info, "a.exe", tmp_path / "a.exe")


def test_404_explains_private_repo(github):
    with pytest.raises(C.UpdateError, match="private"):
        C._get(github + "/nope")


def test_check_latest(monkeypatch):
    class R:
        def __init__(self, d):
            self.d = d

        def read(self):
            return json.dumps(self.d).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    rel = {"tag_name": "v.9.0.0", "html_url": "u", "body": "n",
           "assets": [{"name": "RemoteHost.exe", "url": "x", "size": 3, "digest": "sha256:ab"}]}
    monkeypatch.setattr(C, "_get", lambda *a, **k: R(rel))
    info = C.check_latest()
    assert info["newer"] and info["version"] == "9.0.0" and info["assets"]["RemoteHost.exe"]["digest"] == "sha256:ab"
    rel["tag_name"] = "v" + C.__version__
    assert not C.check_latest()["newer"]


def test_self_test(tmp_path):
    script = tmp_path / "fake.py"
    script.write_text("import sys, pathlib\npathlib.Path(sys.argv[2]).write_text('9.9.9')\n")
    if sys.platform == "win32":
        exe = tmp_path / "fake.bat"
        exe.write_text(f'@"{sys.executable}" "{script}" %*\n')
    else:
        exe = tmp_path / "fake.sh"
        exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        exe.chmod(0o755)
    C.self_test(exe, "9.9.9")
    with pytest.raises(C.UpdateError, match="self-test"):
        C.self_test(exe, "1.0.0")


def test_swap_back_and_cleanup(tmp_path):
    cur, new = tmp_path / "RemoteHost.exe", tmp_path / "RemoteHost.new.exe"
    cur.write_text("old")
    new.write_text("new")
    backup = C.swap_in(cur, new)
    assert cur.read_text() == "new" and backup.read_text() == "old" and not new.exists()
    C.swap_back(cur, backup)
    assert cur.read_text() == "old"
    (tmp_path / "RemoteHost.old.exe").write_text("x")
    C.cleanup_old_versions(cur)
    assert sorted(p.name for p in tmp_path.glob("RemoteHost*")) == ["RemoteHost.exe"]


def test_ready_handshake(tmp_path):
    class P:
        pid = 4242

        def poll(self):
            return None

    class Dead(P):
        def poll(self):
            return 1

    threading.Timer(0.3, lambda: C.ready_flag(tmp_path).write_text("4242 2.0.0")).start()
    assert C.wait_ready(tmp_path, P(), "2.0.0", timeout=3) and not C.ready_flag(tmp_path).exists()
    assert not C.wait_ready(tmp_path, Dead(), "2.0.0", timeout=1)
    C.ready_flag(tmp_path).write_text("4242 1.0.0")
    assert not C.wait_ready(tmp_path, P(), "2.0.0", timeout=0.6)


def test_background_queue_batches():
    got = []
    q = C.BackgroundQueue(lambda b: got.append(list(b)))
    for i in range(5):
        q.put(i)
    time.sleep(0.3)
    assert sum(got, []) == [0, 1, 2, 3, 4]


# ---------------------------------------------------------------- PyInstaller hand-over environment (v1.3.1 bug)
POISON = {"_PYI_ARCHIVE_FILE": r"C:\old\RemoteHost.exe", "_PYI_APPLICATION_HOME_DIR": r"C:\Temp\_MEI1234",
          "_PYI_PARENT_PROCESS_LEVEL": "1", "_MEIPASS2": r"C:\Temp\_MEI1234", "TCL_LIBRARY": r"C:\Temp\_MEI1234\tcl",
          "TK_LIBRARY": r"C:\Temp\_MEI1234\tk"}


def test_clean_env_drops_pyinstaller_state(monkeypatch):
    for k, v in POISON.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("KEEP_ME", "yes")
    env = C.clean_env()
    assert not set(POISON) & set(env), "old unpack-folder state must not reach the new version"
    assert env["PYINSTALLER_RESET_ENVIRONMENT"] == "1" and env["KEEP_ME"] == "yes" and "PATH" in env


@pytest.mark.skipif(sys.platform == "win32", reason="uses a shell script as the fake exe")
def test_launch_and_self_test_pass_clean_env(monkeypatch, tmp_path):
    for k, v in POISON.items():
        monkeypatch.setenv(k, v)
    dump = tmp_path / "env.json"
    exe = tmp_path / "fake.sh"
    exe.write_text(f'#!/bin/sh\n"{sys.executable}" -c "import json,os,sys; json.dump(dict(os.environ), open(r\'{dump}\',\'w\'));'
                   f' (len(sys.argv) > 1) and open(sys.argv[-1],\'w\').write(\'9.9.9\')" "$@"\n')
    exe.chmod(0o755)
    C.launch(exe, ["--post-update"]).wait(10)
    got = json.loads(dump.read_text())
    assert not set(POISON) & set(got) and got["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
    dump.unlink()
    C.self_test(exe, "9.9.9")
    got = json.loads(dump.read_text())
    assert not set(POISON) & set(got), "self-test must see the same clean environment as the real launch"


# ---- v1.4: token handshake + compat with v1.3.2/1.3.3 updaters ----------------------------
def test_ready_token_and_legacy_pid(tmp_path, monkeypatch):
    import rd_common as C

    class P:
        pid = 4242

        def poll(self):
            return None

    # v1.4 updater: token
    C.mark_ready(tmp_path, "abc123")
    assert C.wait_ready(tmp_path, P(), C.__version__, timeout=2, token="abc123")
    # wrong token is ignored
    C.mark_ready(tmp_path, "nope")
    assert not C.wait_ready(tmp_path, P(), C.__version__, timeout=0.6, token="abc123")
    # old updater (no token): we answer with the pid it launched = onefile parent when frozen
    monkeypatch.setattr(C, "_parent_image_is_own_exe", lambda: True)
    monkeypatch.setattr(C.os, "getppid", lambda: 4242)
    C.mark_ready(tmp_path)
    rid, ver = C.ready_flag(tmp_path).read_text().split()
    assert rid == "4242" and ver == C.__version__  # still the 2-field format old readers parse
    assert C.wait_ready(tmp_path, P(), C.__version__, timeout=2)
    monkeypatch.setattr(C, "_parent_image_is_own_exe", lambda: False)
    assert C.ready_id() == C.os.getpid()


def test_update_asset_prefers_combined():
    import rd_common as C
    assert C.update_asset({"assets": {"RemoteDesktop.exe": {}, "RemoteHost.exe": {}}}, "host") == "RemoteDesktop.exe"
    assert C.update_asset({"assets": {"RemoteHost.exe": {}}}, "host") == "RemoteHost.exe"
    assert C.update_asset({"assets": {"RemoteClient.exe": {}}}, "client") == "RemoteClient.exe"


def test_role_choice(tmp_path, monkeypatch):
    import rd_common as C
    import remote_desktop as D
    monkeypatch.setattr(C, "APP_CFG", tmp_path / "app.json")
    monkeypatch.setattr(C, "APP_DIR_DATA", tmp_path)
    monkeypatch.setattr(D, "own_exe", lambda: Path("C:/x/RemoteDesktop.exe"))
    monkeypatch.setattr(D, "host_already_running", lambda: False)
    assert D.choose_role(["--host"]) == "host" and D.choose_role(["--client"]) == "client"
    asked = []
    monkeypatch.setattr(D, "ask_first_run", lambda: asked.append(1) or True)
    assert D.choose_role([]) == "host" and asked == [1]
    assert D.choose_role([]) == "host" and asked == [1]          # remembered, not asked again
    monkeypatch.setattr(D, "host_already_running", lambda: True)
    assert D.choose_role([]) == "client"                          # tray up -> double-click opens window
    C.save_app({"host_enabled": False})
    monkeypatch.setattr(D, "host_already_running", lambda: False)
    assert D.choose_role([]) == "client"
    monkeypatch.setattr(D, "own_exe", lambda: Path("C:/x/RemoteHost.exe"))   # installed by a v1.3 updater
    assert D.choose_role([]) == "host"
    monkeypatch.setattr(D, "own_exe", lambda: Path("C:/x/RemoteClient.exe"))
    assert D.choose_role([]) == "client"
