"""Integration tests start a real relay-print-server on a free port with a throwaway data folder.

Point RELAYPRINT_SERVER_BIN at the server program (built from the relayprint-server repo):
    RELAYPRINT_SERVER_BIN=../relayprint-server/target/release/relay-print-server pytest
Without it the integration tests are skipped and only the offline unit tests run.
"""

import os
import shutil
import socket
import subprocess
import time
from pathlib import Path

import httpx
import pytest

ADMIN_EMAIL = "admin@test.invalid"
ADMIN_PASSWORD = "admin-password-123"


def _server_bin():
    candidates = [os.environ.get("RELAYPRINT_SERVER_BIN"), str(Path(__file__).resolve().parents[2] / "relayprint-server/target/release/relay-print-server"), shutil.which("relay-print-server")]
    for c in candidates:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


@pytest.fixture(scope="session")
def server(tmp_path_factory):
    binary = _server_bin()
    if not binary:
        pytest.skip("relay-print-server not found; set RELAYPRINT_SERVER_BIN to run integration tests")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    data = tmp_path_factory.mktemp("relayprint-data")
    env = dict(os.environ, RELAY_ADMIN_EMAIL=ADMIN_EMAIL, RELAY_ADMIN_PASSWORD=ADMIN_PASSWORD, RELAY_PUBLIC_URL="")
    proc = subprocess.Popen([binary, "--bind", f"127.0.0.1:{port}", "--data-dir", str(data)], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            if httpx.get(url + "/ping", timeout=0.5).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.1)
    else:
        proc.kill()
        pytest.fail("relay-print-server didn't start")
    yield url
    proc.terminate()
    proc.wait(timeout=10)
