"""Dev tool: capture real responses for the register OTP send failure fix.

Starts uvicorn (fake providers) against a migrated scratch DB and writes each
request/response pair to
``docs/fe-integration-captures/register-otp-send/NN-name.json``.

Provider failures are simulated by a launcher that wraps the FAKE email and
SMS clients before the app starts (no production code is involved):

- email to an address starting ``sendfail`` fails on its 1st send only
- email to an address starting ``resendfail`` fails on its 2nd send only
- SMS to a phone ending ``777`` always fails

The register rate limit (3/minute per IP) stays ON, so the script waits a
minute between batches and also records the 429 a 4th call gets.

    DATABASE_URL=postgresql://test_user:test_password@localhost:55561/regotp \\
    REDIS_URL=redis://localhost:56461/0 FORCE_FAKE_PROVIDERS=true \\
    ENVIRONMENT=development SECRET_KEY=smoke-secret \\
    poetry run python scripts/capture_register_otp_send.py

Phones and emails are fixed placeholders; the password is redacted in the
saved request bodies.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "fe-integration-captures" / "register-otp-send"
PORT = int(os.environ.get("SIM_PORT", "8017"))
BASE = f"http://127.0.0.1:{PORT}/api/v1"
PW = "Aa1" + "b" * 6  # built at runtime: not a credential
OTHER_PW = "Zz9" + "y" * 6

A = {"phone": "08000000777", "email": "sendfail.user@example.com", "full_name": "Placeholder Alpha"}
B = {"phone": "08000000778", "email": "resendfail.user@example.com", "full_name": "Placeholder Bravo"}

_LAUNCHER = r"""
import json, os, sys
from app.integrations.email.fake import FakeEmailClient
from app.integrations.termii.fake import FakeTermiiClient

_codes_path = os.environ["CAPTURE_CODES"]
_orig_email = FakeEmailClient.send_otp
_orig_sms = FakeTermiiClient.send_otp
_attempts = {}

def _record(key, code):
    try:
        with open(_codes_path) as fh:
            data = json.load(fh)
    except Exception:
        data = {}
    data[key] = code
    with open(_codes_path, "w") as fh:
        json.dump(data, fh)

async def _email(self, *, to, code):
    n = _attempts[to] = _attempts.get(to, 0) + 1
    if (to.startswith("sendfail") and n == 1) or (to.startswith("resendfail") and n == 2):
        raise RuntimeError("capture: simulated email provider failure")
    _record(to, code)
    return await _orig_email(self, to=to, code=code)

async def _sms(self, *, phone, code):
    if phone.endswith("777"):
        raise RuntimeError("capture: simulated sms provider failure")
    return await _orig_sms(self, phone=phone, code=code)

FakeEmailClient.send_otp = _email
FakeTermiiClient.send_otp = _sms

import uvicorn
uvicorn.run("app.main:app", host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
"""

_n = 0


def _save(name: str, method: str, path: str, body: dict | None, r: httpx.Response, note: str) -> None:
    global _n
    _n += 1
    req = dict(body) if body else None
    if req and "password" in req:
        req["password"] = "<redacted placeholder password>"
    try:
        resp_body = r.json()
    except ValueError:
        resp_body = r.text
    doc = {
        "note": note,
        "request": {"method": method, "path": f"/api/v1{path}", "body": req},
        "response": {"status": r.status_code, "body": resp_body},
    }
    (OUT / f"{_n:02d}-{name}.json").write_text(json.dumps(doc, indent=2) + "\n")
    print(f"{_n:02d} {name}: {r.status_code}")


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    codes_file = Path(tempfile.mkdtemp()) / "codes.json"
    env = {**os.environ, "CAPTURE_CODES": str(codes_file)}
    server = subprocess.Popen(
        [sys.executable, "-c", _LAUNCHER, str(PORT)],
        cwd=ROOT,
        env=env,
        stdout=open(os.environ.get("CAPTURE_API_LOG", os.devnull), "ab"),
        stderr=subprocess.STDOUT,
    )
    try:
        with httpx.Client(base_url=BASE, timeout=30) as c:
            for _ in range(60):
                try:
                    if c.get(f"http://127.0.0.1:{PORT}/health").status_code == 200:
                        break
                except httpx.HTTPError:
                    time.sleep(0.5)
            else:
                raise SystemExit("server did not start")

            a = {**A, "password": PW}
            b = {**B, "password": PW}

            # Batch 1 (3 register calls: the per-IP limit).
            r = c.post("/auth/register", json=a)
            _save("register-send-fails", "POST", "/auth/register", a, r,
                  "Fresh signup; the email provider fails on this first send.")
            r = c.post("/auth/register", json=a)
            _save("register-retry-resumes", "POST", "/auth/register", a, r,
                  "Same email, phone and password retried: the half registered account resumes, a code is sent.")
            r = c.post("/auth/register", json=a)
            _save("register-retry-inside-cooldown", "POST", "/auth/register", a, r,
                  "Retried again within the 60 s resend cooldown: 201, no new code (email_otp_sent=false).")

            print("waiting 61 s for the register rate limit window")
            time.sleep(61)

            # Batch 2.
            r = c.post("/auth/register", json=b)
            _save("register-other-user-ok", "POST", "/auth/register", b, r,
                  "A second placeholder user signs up normally (email send succeeds).")
            r = c.post("/auth/register", json={**a, "password": OTHER_PW})
            _save("register-retry-wrong-password", "POST", "/auth/register", {**a, "password": OTHER_PW}, r,
                  "Same email and phone, different password: unchanged 409, no resume.")
            other_email = {**a, "email": "someone.else@example.com"}
            r = c.post("/auth/register", json=other_email)
            _save("register-same-phone-other-email", "POST", "/auth/register", other_email, r,
                  "Same phone, different email: unchanged 409.")
            r = c.post("/auth/register", json=a)
            _save("register-rate-limited", "POST", "/auth/register", a, r,
                  "4th register call inside one minute from one IP: the rate limit still applies.")

            # Email resend failure (B's 2nd email send fails).
            r = c.post("/auth/email/resend", json={"email": B["email"]})
            _save("email-resend-send-fails", "POST", "/auth/email/resend", {"email": B["email"]}, r,
                  "Resend while the email provider fails.")

            # Verify A's email; A's phone SMS always fails.
            code_a = json.loads(codes_file.read_text())[A["email"]]
            body = {"email": A["email"], "code": code_a}
            r = c.post("/auth/email/verify", json=body)
            _save("email-verify-sms-fails", "POST", "/auth/email/verify",
                  {"email": A["email"], "code": "<placeholder 6 digit code>"}, r,
                  "Email code from the resumed signup verifies; the inline phone SMS fails, reported as phone_otp_sent=false.")
            time.sleep(1)
            r = c.post("/auth/phone/resend", json={"phone": A["phone"]})
            _save("phone-resend-sms-fails", "POST", "/auth/phone/resend", {"phone": A["phone"]}, r,
                  "Explicit phone resend while the SMS provider fails.")

            print("waiting 61 s for the register rate limit window")
            time.sleep(61)
            reserved = {**a, "email": "placeholder@example.test"}
            r = c.post("/auth/register", json=reserved)
            _save("register-reserved-test-domain", "POST", "/auth/register", reserved, r,
                  "Special-use .test domain: rejected by schema validation (email-validator), before the service runs.")
    finally:
        server.terminate()
        server.wait(timeout=10)


if __name__ == "__main__":
    main()
