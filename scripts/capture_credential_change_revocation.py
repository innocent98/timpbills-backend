"""Dev tool: capture real responses for session revocation on PIN change and
password reset.

Starts uvicorn against a smoke DB seeded with scripts/seed_dev_user.py, then
writes each request/response pair to
``docs/fe-integration-captures/credential-change-revocation/NN-name.json``.
The password-reset OTP is inserted directly (its SMS goes to a fake provider
and only the hash is stored); everything else is real HTTP.

    DATABASE_URL=postgresql://test_user:test_password@localhost:55432/timpbills_smoke \\
    REDIS_URL=redis://localhost:56379/6 FORCE_FAKE_PROVIDERS=true \\
    ENVIRONMENT=development SECRET_KEY=smoke-secret \\
    poetry run python scripts/capture_credential_change_revocation.py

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

import httpx

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "fe-integration-captures" / "credential-change-revocation"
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
        "_note": ("Captured live by scripts/capture_credential_change_revocation.py. Tokens trimmed to 12 chars; "
                  "phone/email/name/user id and PIN replaced by placeholders."),
        "request": {"method": method, "path": path, "headers": _redact(headers), "body": _redact(body)},
        "response": {"status": resp.status_code, "body": _redact(resp_body)},
    }
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{_counter:02d}-{name}.json").write_text(json.dumps(cap, indent=2) + "\n")
    print(f"{_counter:02d} {name}: {method} {path} -> {resp.status_code}")
    return resp


def reset_dev_user() -> None:
    """Known starting state: password/PIN as seeded, no revocation stamp."""
    from app.core.security import hash_password, hash_pin
    from app.db.models.user import User
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        u = db.query(User).filter(User.phone == PHONE).one()
        u.password_hash = hash_password(PASSWORD)
        u.pin_hash = hash_pin(PIN)
        u.tokens_revoked_at = None
        u.email_verified = True
        db.commit()
    finally:
        db.close()


def insert_reset_otp(code: str) -> None:
    from datetime import UTC, datetime, timedelta

    from app.core.security import hash_pin
    from app.db.models.otp import OtpCode, OtpPurpose
    from app.db.models.user import User
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        u = db.query(User).filter(User.phone == PHONE).one()
        db.add(OtpCode(user_id=u.id, phone=u.phone, code_hash=hash_pin(code),
                       purpose=OtpPurpose.password_reset,
                       expires_at=datetime.now(UTC) + timedelta(minutes=10)))
        db.commit()
    finally:
        db.close()


def login() -> dict:
    r = httpx.post(f"{BASE}/auth/login", json={"phone": PHONE, "password": PASSWORD}, timeout=15)
    r.raise_for_status()
    return r.json()["data"]["tokens"]


def bearer(tokens: dict) -> dict:
    return {"Authorization": f"Bearer {tokens['access_token']}"}


def main() -> None:
    global _user_id
    reset_dev_user()
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
        cwd=ROOT, env={**os.environ}, stdout=open("/tmp/claude-501/credential-change-api.log", "ab"),
        stderr=subprocess.STDOUT,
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

        # --- PIN change: device A changes the PIN, device B is signed out.
        a, b = login(), login()
        _user_id = httpx.get(f"{BASE}/auth/me", headers=bearer(a), timeout=15).json()["data"]["user_id"]
        _real_user_id = _user_id
        pc = "/auth/pin/change"
        call("error-pin-change-empty-refresh-token", "POST", pc,
             body={"old_pin": PIN, "new_pin": "2468", "refresh_token": ""}, headers=bearer(a))
        # Legacy transition path: no refresh_token field at all. Changes the PIN,
        # revokes nothing, returns {ok: true}. Done twice so the PIN ends as before.
        call("legacy-pin-change-no-refresh-token", "POST", pc,
             body={"old_pin": PIN, "new_pin": "2468"}, headers=bearer(a))
        call("me-device-b-after-legacy-pin-change", "GET", "/auth/me", headers=bearer(b))
        call("legacy-pin-change-restore", "POST", pc,
             body={"old_pin": "2468", "new_pin": PIN}, headers=bearer(a))
        call("error-pin-change-access-token-as-refresh-token", "POST", pc,
             body={"old_pin": PIN, "new_pin": "2468", "refresh_token": a["access_token"]},
             headers=bearer(a))
        call("error-pin-change-wrong-old-pin", "POST", pc,
             body={"old_pin": "9999", "new_pin": "2468", "refresh_token": a["refresh_token"]},
             headers=bearer(a))
        call("me-device-b-after-failed-pin-change", "GET", "/auth/me", headers=bearer(b))
        ch = call("pin-change-success", "POST", pc,
                  body={"old_pin": PIN, "new_pin": "2468", "refresh_token": a["refresh_token"]},
                  headers=bearer(a))
        new_a = ch.json()["data"]["tokens"]
        call("me-device-a-new-access-token", "GET", "/auth/me", headers=bearer(new_a))
        time.sleep(62)  # the earlier calls used up this minute's 10/min rate-limit budget
        # Brute force: five wrong old PINs lock the shared PIN counter.
        for i in range(5):
            call(f"error-pin-change-bruteforce-{i + 1}", "POST", pc,
                 body={"old_pin": "0000", "new_pin": "1357", "refresh_token": new_a["refresh_token"]},
                 headers=bearer(new_a))
        call("error-pin-change-locked", "POST", pc,
             body={"old_pin": "2468", "new_pin": "1357", "refresh_token": new_a["refresh_token"]},
             headers=bearer(new_a))
        import redis as _redis
        _redis.Redis.from_url(os.environ["REDIS_URL"]).delete(
            f"pin_attempts:{_user_id}".replace(_user_id, _real_user_id),
            f"pin_locked:{_real_user_id}")

        # Dead sessions last: refreshing a revoked jti is treated as a replay and
        # revokes every session, so it must not precede the checks above.
        call("error-me-device-a-old-access-token", "GET", "/auth/me", headers=bearer(a))
        call("error-me-device-b-access-token", "GET", "/auth/me", headers=bearer(b))
        call("error-refresh-device-b-refresh-token", "POST", "/auth/refresh",
             body={"refresh_token": b["refresh_token"]})

        # --- Password reset: every session dies.
        reset_dev_user()
        time.sleep(1.2)
        c = login()
        insert_reset_otp("123456")
        call("password-reset-success", "POST", "/auth/password/reset",
             body={"identifier": PHONE, "code": "123456", "new_password": "Newpass2!"})
        call("error-me-after-password-reset", "GET", "/auth/me", headers=bearer(c))
        call("error-refresh-after-password-reset", "POST", "/auth/refresh",
             body={"refresh_token": c["refresh_token"]})
    finally:
        server.send_signal(signal.SIGINT)
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
        reset_dev_user()


if __name__ == "__main__":
    main()
