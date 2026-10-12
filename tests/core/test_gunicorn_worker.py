"""Boot real gunicorn with the prod worker class and trusted-proxy env.

Regression for the 2026-10-12 staging crash loop: gunicorn 23 validates
FORWARDED_ALLOW_IPS itself and rejects CIDR entries, so the compose value
``127.0.0.1,::1,172.16.0.0/12`` killed the master at boot. Unit tests never
started gunicorn, so only a real boot catches this class of bug.
"""

import os
import socket
import subprocess
import sys
import time
import urllib.request

import pytest

WORKER = "app.core.gunicorn_worker.TrustedProxyUvicornWorker"
ECHO_APP = "tests.core._client_ip_app:app"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _get(port: int, xff: str | None) -> str:
    req = urllib.request.Request(f"http://127.0.0.1:{port}/")
    if xff:
        req.add_header("X-Forwarded-For", xff)
    with urllib.request.urlopen(req, timeout=2) as resp:
        return resp.read().decode()


@pytest.fixture
def boot_gunicorn():
    procs: list[subprocess.Popen] = []

    def _boot(env_overrides: dict[str, str]) -> int:
        port = _free_port()
        env = {k: v for k, v in os.environ.items() if k != "FORWARDED_ALLOW_IPS"}
        env.pop("TRUSTED_PROXY_IPS", None)
        env.update(env_overrides)
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "gunicorn",
                ECHO_APP,
                "-k",
                WORKER,
                "-w",
                "1",
                "-b",
                f"127.0.0.1:{port}",
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        procs.append(proc)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                out = proc.stdout.read().decode() if proc.stdout else ""
                pytest.fail(f"gunicorn exited at boot ({proc.returncode}):\n{out}")
            try:
                _get(port, None)
                return port
            except OSError:
                time.sleep(0.2)
        pytest.fail("gunicorn did not become ready")

    yield _boot
    for p in procs:
        p.terminate()
        p.wait(timeout=10)


def test_boots_with_cidr_trust_list_and_honours_xff_from_trusted_peer(boot_gunicorn):
    port = boot_gunicorn({"TRUSTED_PROXY_IPS": "127.0.0.1,::1,172.16.0.0/12"})
    # Peer is 127.0.0.1 (trusted): the rightmost untrusted XFF hop wins,
    # so a forged leftmost entry is ignored.
    assert _get(port, "6.6.6.6, 41.58.1.2") == "41.58.1.2"


def test_ignores_xff_when_peer_is_not_trusted(boot_gunicorn):
    port = boot_gunicorn({"TRUSTED_PROXY_IPS": "172.16.0.0/12"})
    assert _get(port, "41.58.1.2") == "127.0.0.1"


def test_defaults_to_loopback_when_unset(boot_gunicorn):
    port = boot_gunicorn({})
    assert _get(port, "41.58.1.2") == "41.58.1.2"
