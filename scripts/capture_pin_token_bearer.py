"""Dev tool: capture real responses for the pin_token-as-bearer rejection.

Starts uvicorn against a smoke DB seeded with scripts/seed_dev_user.py, then
writes each request/response pair to
``docs/fe-integration-captures/pin-token-bearer/NN-name.json``.

    DATABASE_URL=postgresql://test_user:test_password@localhost:55432/timpbills_smoke \\
    REDIS_URL=redis://localhost:56379/6 FORCE_FAKE_PROVIDERS=true \\
    ENVIRONMENT=development SECRET_KEY=smoke-secret \\
    poetry run python scripts/capture_pin_token_bearer.py

Captures are redacted: JWTs keep their first 12 chars + "...", the seeded
phone/email/name/user id become placeholders, the PIN is shown as "0000".
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "fe-integration-captures" / "pin-token-bearer"
PORT = int(os.environ.get("SIM_PORT", "8012"))
BASE = f"http://127.0.0.1:{PORT}/api/v1"
PHONE, PASSWORD, PIN = "+2348000000001", "Test1234!", "1357"

_JWT = re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+")
_counter = 0
_user_id = ""


def _redact(obj, key: str = ""):
    if isinstance(obj, dict):
        return {k: _redact(v, k) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(v, key) for v in obj]
    if isinstance(obj, str):
        if key == "pin":
            return "0000"
        s = _JWT.sub(lambda m: m.group(0)[:12] + "...", obj)
        for real, fake in ((PHONE, "+2340000000000"), ("dev@timpbills.test", "user@example.com"),
                           ("Dev Tester", "Test User"), (_user_id, "00000000-0000-0000-0000-000000000000")):
            if real:
                s = s.replace(real, fake)
        return s
    return obj


def call(name: str, method: str, path: str, *, body=None, headers: dict | None = None) -> httpx.Response:
    global _counter
    headers = dict(headers or {})
    if body is not None:
        headers["Content-Type"] = "application/json"
    resp = httpx.request(method, BASE + path, headers=headers, json=body, timeout=15)
    _counter += 1
    try:
        resp_body = resp.json()
    except ValueError:
        resp_body = resp.text
    cap = {
        "_note": ("Captured live by scripts/capture_pin_token_bearer.py. Tokens trimmed to 12 chars; "
                  "phone/email/name/user id and PIN replaced by placeholders."),
        "request": {"method": method, "path": path, "headers": _redact(headers), "body": _redact(body)},
        "response": {"status": resp.status_code, "body": _redact(resp_body)},
    }
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{_counter:02d}-{name}.json").write_text(json.dumps(cap, indent=2) + "\n")
    print(f"{_counter:02d} {name}: {method} {path} -> {resp.status_code}")
    return resp


def main() -> None:
    global _user_id
    env = {**os.environ}
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
        cwd=ROOT, env=env, stdout=open("/tmp/claude-501/pin-token-bearer-api.log", "ab"), stderr=subprocess.STDOUT,
    )
    try:
        for _ in range(60):
            try:
                if httpx.get(f"http://127.0.0.1:{PORT}/health", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.5)
        else:
            raise RuntimeError("API did not become healthy")

        r = httpx.post(f"{BASE}/auth/login", json={"phone": PHONE, "password": PASSWORD}, timeout=15)
        r.raise_for_status()
        tokens = r.json()["data"]["tokens"]
        access = tokens["access_token"]
        bearer = {"Authorization": f"Bearer {access}"}
        _user_id = httpx.get(f"{BASE}/auth/me", headers=bearer, timeout=15).json()["data"]["user_id"]

        pv = call("pin-verify", "POST", "/auth/pin/verify", body={"pin": PIN}, headers=bearer)
        pin_token = pv.json()["data"]["pin_token"]

        call("error-pin-token-as-bearer-me", "GET", "/auth/me",
             headers={"Authorization": f"Bearer {pin_token}"})
        call("error-pin-token-as-bearer-logout", "POST", "/auth/logout", body={},
             headers={"Authorization": f"Bearer {pin_token}"})
        call("error-pin-token-as-bearer-and-x-pin-token-fund", "POST", "/wallet/fund",
             body={"amount": "5000.00"},
             headers={"Authorization": f"Bearer {pin_token}", "X-Pin-Token": pin_token,
                      "Idempotency-Key": str(uuid4())})
        call("me-with-access-token", "GET", "/auth/me", headers=bearer)
        call("fund-with-access-bearer-and-x-pin-token", "POST", "/wallet/fund",
             body={"amount": "5000.00"},
             headers={**bearer, "X-Pin-Token": pin_token, "Idempotency-Key": str(uuid4())})
    finally:
        server.send_signal(signal.SIGINT)
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()


if __name__ == "__main__":
    main()
