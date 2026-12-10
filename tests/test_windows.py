"""Real Win32 calls (cursor bitmaps). Runs on GitHub's Windows build machine; skipped elsewhere."""
import base64
import ctypes
import io
import sys

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")


@pytest.mark.parametrize("name,idc", [("arrow", 32512), ("ibeam", 32513), ("hand", 32649), ("sizeall", 32646)])
def test_system_cursor_shapes(name, idc):
    from PIL import Image
    import remote_host as R
    assert isinstance(R.CURSORS, R.Win32Cursors), "cursor capture set up"
    u = ctypes.WinDLL("user32")
    u.LoadCursorW.restype = ctypes.c_void_p
    u.LoadCursorW.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
    h = u.LoadCursorW(None, idc)
    assert h
    shape = R.CURSORS._shape(h)
    assert shape and len(shape) == 4, f"{name}: {shape}"
    _, png, hx, hy = shape
    img = Image.open(io.BytesIO(base64.b64decode(png)))
    assert img.mode == "RGBA" and 8 <= img.width <= 256
    assert 0 <= hx < img.width and 0 <= hy < img.height
    alpha = img.getchannel("A")
    assert alpha.getbbox(), f"{name} has visible pixels"
    print(name, img.size, (hx, hy))


def test_current_cursor_does_not_raise():
    import remote_host as R
    R.CURSORS.current()  # None on a headless session is fine; it just mustn't raise
