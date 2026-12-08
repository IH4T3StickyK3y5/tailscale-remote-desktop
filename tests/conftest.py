import os
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

_tmp = tempfile.mkdtemp(prefix="rd-tests-")
os.environ["APPDATA"] = _tmp
os.environ["LOCALAPPDATA"] = _tmp

import stubs  # noqa: E402

stubs.install()

import rd_common  # noqa: E402

_real_status = rd_common.tailscale_status
rd_common.tailscale_status = lambda max_age=15.0: stubs.FAKE_TAILNET
rd_common.tailscale_cli = lambda: "tailscale"


@pytest.fixture
def real_tailscale_status():
    return _real_status


@pytest.fixture
def inp():
    import remote_host
    rec = stubs.RecordingInput()
    old = remote_host.INPUT
    remote_host.INPUT = rec
    yield rec
    remote_host.INPUT = old
