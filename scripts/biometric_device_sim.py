"""Dev tool: act as the phone for the biometric endpoints and capture real traffic.

Generates P-256 keys with ``cryptography``, calls every /auth/biometric
endpoint over HTTP with ``httpx``, signs challenges the way the mobile app does
and writes each request/response pair to
``docs/fe-integration-captures/biometric/NN-name.json``.

It starts and restarts its own uvicorn process (the slowapi limiter is
in-memory, so a restart is the only way to reset rate buckets between groups).

Usage (smoke DB seeded with scripts/seed_dev_user.py, dev user email verified):

    DATABASE_URL=postgresql://test_user:test_password@localhost:55432/timpbills_smoke \\
    REDIS_URL=redis://localhost:56379/5 FORCE_FAKE_PROVIDERS=true \\
    ENVIRONMENT=development poetry run python scripts/biometric_device_sim.py

Captures are redacted: JWTs keep their first 12 chars + "...", the seeded
phone/email/name/user id are swapped for obvious placeholders and the PIN is
shown as "0000". Nonces, signatures, public keys and device ids are verbatim
(single-use / throwaway).
"""
from __future__ import annotations

import base64
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "fe-integration-captures" / "biometric"
PORT = int(os.environ.get("SIM_PORT", "8011"))
BASE = f"http://127.0.0.1:{PORT}/api/v1"
PHONE, PASSWORD, PIN = "+2348000000001", "Test1234!", "1357"
WRONG_PIN = "9999"
DEVICE_A = "sim_device_aaaaaaaaaaaa"
DEVICE_B = "sim_device_bbbbbbbbbbbb"
REDIS_PORT = os.environ.get("REDIS_URL", "redis://localhost:56379/5").split(":")[2].split("/")[0]
REDIS_DB = os.environ.get("REDIS_URL", "redis://localhost:56379/5").rsplit("/", 1)[1]

_JWT = re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+")
_counter = 0
_server: subprocess.Popen | None = None
_user_id = ""


# ---------------------------------------------------------------- server mgmt
def stop_server() -> None:
    global _server
    if _server is not None:
        _server.send_signal(signal.SIGINT)
        try:
            _server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            _server.kill()
        _server = None


def start_server(extra_env: dict[str, str] | None = None) -> None:
    stop_server()
    env = {**os.environ, **(extra_env or {})}
    log = open(os.environ.get("SIM_SERVER_LOG", "/tmp/claude-501/sim-api.log"), "ab")
    global _server
    _server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
         "--port", str(PORT)],
        cwd=ROOT, env=env, stdout=log, stderr=log,
    )
    for _ in range(60):
        try:
            if httpx.get(f"http://127.0.0.1:{PORT}/health", timeout=1).status_code == 200:
                return
        except httpx.HTTPError:
            time.sleep(0.5)
    raise RuntimeError("API did not become healthy")


def redis_del(*keys: str) -> None:
    subprocess.run(["redis-cli", "-p", REDIS_PORT, "-n", REDIS_DB, "del", *keys], check=True,
                   capture_output=True)


# ------------------------------------------------------------------- redaction
def _redact_str(s: str) -> str:
    s = _JWT.sub(lambda m: m.group(0)[:12] + "...", s)
    for real, fake in ((PHONE, "+2340000000000"), ("dev@timpbills.test", "user@example.com"),
                       ("Dev Tester", "Test User"), (_user_id, "00000000-0000-0000-0000-000000000000")):
        if real:
            s = s.replace(real, fake)
    return s


def _redact(obj, key: str = ""):
    if isinstance(obj, dict):
        return {k: _redact(v, k) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(v, key) for v in obj]
    if isinstance(obj, str):
        if key == "pin":
            return "0000"
        return _redact_str(obj)
    return obj


def record(name: str, method: str, path: str, headers: dict, body, resp: httpx.Response) -> httpx.Response:
    global _counter
    _counter += 1
    try:
        resp_body = resp.json()
    except ValueError:
        resp_body = resp.text
    cap = {
        "_note": ("Captured live by scripts/biometric_device_sim.py. Tokens trimmed to 12 chars, "
                  "phone/email/name/user id and PIN replaced by placeholders; nonces, "
                  "signatures, keys and device ids are verbatim (single-use, throwaway)."),
        "request": {"method": method, "path": path, "headers": _redact(headers), "body": _redact(body)},
        "response": {"status": resp.status_code, "body": _redact(resp_body)},
    }
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{_counter:02d}-{name}.json").write_text(json.dumps(cap, indent=2) + "\n")
    print(f"{_counter:02d} {name}: {method} {path} -> {resp.status_code}")
    return resp


def call(name: str, method: str, path: str, *, body=None, token: str | None = None) -> httpx.Response:
    headers = {"Content-Type": "application/json"} if body is not None else {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    resp = httpx.request(method, BASE + path, headers=headers, json=body, timeout=15)
    return record(name, method, path, headers, body, resp)


# ------------------------------------------------------------------- device sim
class Device:
    def __init__(self, device_id: str) -> None:
        self.device_id = device_id
        self.key = ec.generate_private_key(ec.SECP256R1())
        spki = self.key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        self.public_key_b64 = base64.b64encode(spki).decode()

    def sign(self, purpose: str, nonce: str) -> str:
        msg = f"timpbills-bio-v1|{purpose}|{nonce}|{_user_id}|{self.device_id}".encode()
        return base64.b64encode(self.key.sign(msg, ec.ECDSA(hashes.SHA256()))).decode()


class Session:
    access = ""
    refresh = ""

    def set(self, tokens: dict) -> None:
        self.access, self.refresh = tokens["access_token"], tokens["refresh_token"]


S = Session()


def login() -> None:
    global _user_id
    r = httpx.post(f"{BASE}/auth/login", json={"phone": PHONE, "password": PASSWORD}, timeout=15)
    r.raise_for_status()
    S.set(r.json()["data"]["tokens"])
    me = httpx.get(f"{BASE}/auth/me", headers={"Authorization": f"Bearer {S.access}"}, timeout=15)
    _user_id = me.json()["data"]["user_id"]


def challenge(name: str, dev: Device, purpose: str) -> str:
    r = call(name, "POST", "/auth/biometric/challenge",
             body={"purpose": purpose, "device_id": dev.device_id}, token=S.access)
    return r.json()["data"]["nonce"]


def unlock_challenge(name: str, dev: Device) -> str:
    r = call(name, "POST", "/auth/biometric/unlock/challenge",
             body={"device_id": dev.device_id, "refresh_token": S.refresh})
    return r.json()["data"]["nonce"]


def enroll(name: str, dev: Device, nonce: str, *, pin: str = PIN, signature: str | None = None,
           biometric_type: str = "face_id", platform: str = "ios"):
    return call(name, "POST", "/auth/biometric/enroll", token=S.access, body={
        "device_id": dev.device_id, "public_key": dev.public_key_b64, "platform": platform,
        "biometric_type": biometric_type, "pin": pin, "nonce": nonce,
        "signature": signature or dev.sign("enroll", nonce)})


def unlock(name: str, dev: Device, nonce: str, signature: str | None = None):
    r = call(name, "POST", "/auth/biometric/unlock", body={
        "refresh_token": S.refresh, "device_id": dev.device_id, "nonce": nonce,
        "signature": signature or dev.sign("unlock", nonce)})
    if r.status_code == 200:
        S.set(r.json()["data"]["tokens"])
    return r


def verify(name: str, dev: Device, nonce: str, signature: str | None = None):
    return call(name, "POST", "/auth/biometric/verify", token=S.access, body={
        "device_id": dev.device_id, "nonce": nonce, "signature": signature or dev.sign("pay", nonce)})


def me(name: str):
    return call(name, "GET", "/auth/me", token=S.access)


# ------------------------------------------------------------------------ main
def main() -> None:
    for old in OUT.glob("*.json") if OUT.exists() else []:
        old.unlink()
    a, b = Device(DEVICE_A), Device(DEVICE_B)

    # Group 1: happy path (device A)
    start_server()
    login()
    me("me-before-enroll")
    n = challenge("challenge-enroll", a, "enroll")
    enroll("enroll-success", a, n)
    me("me-after-enroll")
    n = unlock_challenge("unlock-challenge", a)
    unlock("unlock-success", a, n)
    pay_nonce = challenge("challenge-pay", a, "pay")
    verify("verify-success", a, pay_nonce)

    # Group 2: errors (fresh in-memory rate buckets)
    start_server()
    verify("error-challenge-expired-nonce-reused", a, pay_nonce)  # nonce already consumed
    n = challenge("challenge-pay-for-bad-signature", a, "pay")
    verify("error-invalid-signature", a, n, signature=b.sign("pay", n))
    unlock_challenge_nonce = unlock_challenge("unlock-challenge-for-bad-signature", a)
    unlock("error-unlock-invalid-signature", a, unlock_challenge_nonce, signature=b.sign("unlock", unlock_challenge_nonce))
    n = challenge("challenge-enroll-for-wrong-pin", b, "enroll")
    enroll("error-enroll-invalid-pin", b, n, pin=WRONG_PIN)
    call("error-unlock-challenge-invalid-token", "POST", "/auth/biometric/unlock/challenge",
         body={"device_id": a.device_id, "refresh_token": "not-a-real-token"})
    call("error-challenge-422-bad-device-id", "POST", "/auth/biometric/challenge",
         body={"purpose": "pay", "device_id": "short"}, token=S.access)
    call("error-challenge-422-purpose-unlock", "POST", "/auth/biometric/challenge",
         body={"purpose": "unlock", "device_id": a.device_id}, token=S.access)
    call("error-challenge-no-bearer", "POST", "/auth/biometric/challenge",
         body={"purpose": "pay", "device_id": a.device_id})

    # Group 3: second phone replaces the first (A becomes NOT_ENROLLED)
    start_server()
    n = challenge("challenge-enroll-second-device", b, "enroll")
    enroll("enroll-second-device-replaces-first", b, n)
    me("me-after-second-device")
    n = unlock_challenge("unlock-challenge-stale-device", a)
    unlock("error-unlock-not-enrolled-stale-device", a, n)

    # Group 4: PIN lock (active device is B)
    start_server()
    redis_del(f"pin_locked:{_user_id}", f"pin_attempts:{_user_id}")
    n = challenge("challenge-enroll-for-lockout", b, "enroll")
    last = None
    for i in range(1, 7):
        last = enroll(f"error-enroll-wrong-pin-attempt-{i}", b, n, pin=WRONG_PIN)
        if last.status_code == 423:
            break
    n = unlock_challenge("unlock-challenge-while-locked", b)
    unlock("error-unlock-pin-locked", b, n)
    n = challenge("challenge-pay-while-locked", b, "pay")
    verify("error-verify-pin-locked", b, n)
    redis_del(f"pin_locked:{_user_id}", f"pin_attempts:{_user_id}")

    # Group 5: revoke
    start_server()
    call("revoke", "DELETE", "/auth/biometric", token=S.access)
    me("me-after-revoke")
    n = unlock_challenge("unlock-challenge-after-revoke", b)
    unlock("error-unlock-not-enrolled-after-revoke", b, n)

    # Group 5b: unlock/challenge and /auth/pin-login share ONE 10/min bucket
    start_server()
    for _ in range(10):
        httpx.post(f"{BASE}/auth/biometric/unlock/challenge", timeout=15,
                   json={"device_id": b.device_id, "refresh_token": S.refresh})
    call("error-rate-limit-unlock-challenge", "POST", "/auth/biometric/unlock/challenge",
         body={"device_id": b.device_id, "refresh_token": S.refresh})
    call("error-rate-limit-pin-login-shares-bucket", "POST", "/auth/pin-login",
         body={"refresh_token": S.refresh, "pin": PIN})

    # Group 6: kill switch
    start_server({"AUTH_BIOMETRIC_ENABLED": "false"})
    me("me-kill-switch-off")
    nonce = "x" * 43
    call("error-disabled-challenge", "POST", "/auth/biometric/challenge",
         body={"purpose": "pay", "device_id": b.device_id}, token=S.access)
    call("error-disabled-unlock-challenge", "POST", "/auth/biometric/unlock/challenge",
         body={"device_id": b.device_id, "refresh_token": S.refresh})
    enroll("error-disabled-enroll", b, nonce)
    unlock("error-disabled-unlock", b, nonce)
    verify("error-disabled-verify", b, nonce)
    call("error-disabled-revoke", "DELETE", "/auth/biometric", token=S.access)
    stop_server()


if __name__ == "__main__":
    try:
        main()
    finally:
        stop_server()
