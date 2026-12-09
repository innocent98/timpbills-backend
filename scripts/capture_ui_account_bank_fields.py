"""Dev tool: capture real HTTP request/response pairs for the the account bank intro fields (partner bank name, OTP resend cooldown).

Runs the app locally (uvicorn) against a SCRATCH Postgres + Redis with the FAKE
Anchor client (FORCE_FAKE_PROVIDERS). It never talks to Anchor. The caller's
transactions are seeded straight into the DB (same columns the money services
write, incl. ``category``); every endpoint response is the real one. Bodies go to ``docs/captures/ui-account-bank-fields/``.

    DATABASE_URL=postgresql://test_user:test_password@localhost:55481/ui_scratch5 \\
    REDIS_URL=redis://localhost:56481/0 SECRET_KEY=capture-secret \\
    ENVIRONMENT=development FORCE_FAKE_PROVIDERS=true ANCHOR_ENABLED=true \\
    poetry run python scripts/capture_ui_account_bank_fields.py

PII_ENCRYPTION_KEYS (k1:<base64 32 bytes>), PII_ACTIVE_KEY_ID=k1 and PII_BLIND_INDEX_KEY must be set to scratch values
(generate them at run time; never commit them).
The scratch DB must already be migrated (``alembic upgrade head``).

Redaction: Authorization values, JWTs, ids and seeded identity data are replaced
by placeholders.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
from decimal import Decimal
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

OUT = ROOT / "docs" / "captures" / "ui-account-bank-fields"
PORT = int(os.environ.get("SIM_PORT", "8019"))
BASE = f"http://127.0.0.1:{PORT}/api/v1"
TIMEOUT = 20
PHONE, PASSWORD, PIN = "+2348000000001", "Test1234!", "1357"
EMAIL, NAME = "capture-user@example.invalid", "Capture Tester"
_REF_KEYS = {"recipient_ref": "PLACEHOLDER-RECIPIENT-REF", "beneficiary_ref": "PLACEHOLDER-BENEFICIARY-REF"}
_JWT = re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+")
_counter = 0
_ids: dict[str, str] = {}


def _redact(obj, key: str = ""):
    if isinstance(obj, dict):
        return {k: _redact(v, k) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(v, key) for v in obj]
    if isinstance(obj, str):
        if key in _REF_KEYS:
            return _REF_KEYS[key]
        if key == "Authorization":
            return "Bearer PLACEHOLDER-ACCESS-TOKEN"
        s = _JWT.sub("PLACEHOLDER-JWT", obj)
        for real, fake in ((PHONE, "+2340000000000"), (EMAIL, "user@example.com"), (NAME, "Test User")):
            s = s.replace(real, fake)
        for real, fake in _ids.items():
            s = s.replace(real, fake)
        return s
    return obj


def call(client, name, method, path, *, body=None, headers=None, note=""):
    global _counter
    headers = dict(headers or {})
    url = f"http://127.0.0.1:{PORT}/api/v1{path}"
    resp = client.request(method, url, headers=headers, json=body, timeout=TIMEOUT)
    _counter += 1
    try:
        resp_body = resp.json()
    except ValueError:
        resp_body = resp.text
    cap = {
        "_note": (
            "Captured from the running app (local uvicorn, scratch DB, FAKE Anchor client) by "
            "scripts/capture_ui_account_bank_fields.py. Not a staging or live capture. "
            "Tokens, ids, signed refs and seeded identity data are replaced by placeholders. " + note
        ).strip(),
        "request": {"method": method, "path": path, "headers": _redact(headers), "body": _redact(body)},
        "response": {"status": resp.status_code, "body": _redact(resp_body)},
    }
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{_counter:02d}-{name}.json").write_text(json.dumps(cap, indent=2) + "\n")
    print(f"{_counter:02d} {name}: {method} {path} -> {resp.status_code}")
    return resp


def seed() -> None:
    from app.core.security import hash_password, hash_pin
    from app.db.models._enums import WalletProvider
    from app.db.models.anchor_account import AnchorAccount
    from app.db.models.app_setting import AppSetting
    from app.db.models.otp import OtpCode
    from app.db.models.user import KycLevel, User
    from app.db.models.wallet import Wallet
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        for key, value in (("anchor_rollout", "public"),):
            if db.get(AppSetting, key) is None:
                db.add(AppSetting(key=key, value=value))
        u = db.query(User).filter(User.phone == PHONE).one_or_none()
        if u is None:
            u = User(
                phone=PHONE, email=EMAIL, full_name=NAME, password_hash=hash_password(PASSWORD),
                pin_hash=hash_pin(PIN), kyc_level=KycLevel.tier_1, is_phone_verified=True,
                email_verified=True, is_active=True,
            )
            db.add(u)
            db.flush()
            db.add(Wallet(user_id=u.id, provider=WalletProvider.anchor, balance=Decimal("0.00")))
        db.query(AnchorAccount).filter(AnchorAccount.user_id == u.id).delete()
        db.query(OtpCode).filter(OtpCode.user_id == u.id).delete()
        db.commit()
    finally:
        db.close()


def set_account(status: str, **fields) -> None:
    from app.core.pii_crypto import encrypt_pii
    from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
    from app.db.models.user import User
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        u = db.query(User).filter(User.phone == PHONE).one()
        row = db.query(AnchorAccount).filter(AnchorAccount.user_id == u.id).one_or_none()
        if row is None:
            row = AnchorAccount(user_id=u.id, attempts=0)
            db.add(row)
        row.status = AnchorAccountStatus(status)
        if status == "phone_reverify":
            row.bvn_phone_ciphertext = encrypt_pii("08000000999")
            row.bvn_phone_masked = "\u2022" * 7 + "0999"
        for k, v in fields.items():
            setattr(row, k, v)
        db.commit()
    finally:
        db.close()


def start_server(extra_env: dict | None = None) -> subprocess.Popen:
    log = open(os.environ.get("CAPTURE_API_LOG", "/tmp/ui-bank-fields-api.log"), "ab")
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
        cwd=ROOT, env={**os.environ, **(extra_env or {})}, stdout=log, stderr=subprocess.STDOUT,
    )
    for _ in range(80):
        try:
            if httpx.get(f"http://127.0.0.1:{PORT}/health", timeout=1).status_code == 200:
                return server
        except httpx.HTTPError:
            time.sleep(0.5)
    server.kill()
    raise RuntimeError("API did not become healthy")


def _stop(server: subprocess.Popen) -> None:
    server.send_signal(signal.SIGINT)
    try:
        server.wait(timeout=10)
    except subprocess.TimeoutExpired:
        server.kill()


def _login(c) -> dict:
    r = c.post(f"{BASE}/auth/login", json={"phone": PHONE, "password": PASSWORD}, timeout=TIMEOUT)
    r.raise_for_status()
    return {"Authorization": f"Bearer {r.json()['data']['tokens']['access_token']}"}


def main() -> int:
    import redis

    os.environ.pop("ANCHOR_PARTNER_BANK_NAME", None)
    redis.Redis.from_url(os.environ["REDIS_URL"]).flushdb()
    seed()
    B = "/account/bank"
    # Phase 1: ANCHOR_PARTNER_BANK_NAME unset (the code default, and production
    # until its value is set).
    server = start_server()
    try:
        with httpx.Client() as c:
            h = _login(c)
            call(c, "bank-no-token", "GET", B)
            call(c, "bank-no-account-yet-unset", "GET", B, headers=h,
                 note="ANCHOR_PARTNER_BANK_NAME unset: bank_name is null before the account exists.")
    finally:
        _stop(server)
    # Phase 2: the setting as staging will set it.
    server = start_server({"ANCHOR_PARTNER_BANK_NAME": "Providus Bank"})
    try:
        with httpx.Client() as c:
            h = _login(c)
            call(c, "bank-no-account-yet-set", "GET", B, headers=h,
                 note="Server started with ANCHOR_PARTNER_BANK_NAME=Providus Bank (the staging value; live Anchor issues 9PSB).")
            set_account("phone_reverify")
            call(c, "bank-phone-reverify", "GET", B, headers=h,
                 note="A row exists but Anchor has not returned a bank name yet: bank_name shows the configured partner.")
            call(c, "phone-start", "POST", f"{B}/phone/start", headers=h, body={},
                 note="resend_available_in is the server cooldown in seconds; the SMS went to the fake provider.")
            call(c, "phone-start-again-cooldown", "POST", f"{B}/phone/start", headers=h, body={},
                 note="Straight away again: the server refuses, which is the cooldown the timer mirrors.")
            set_account("active", account_number="9000000001", account_name="TEST USER", bank_name="PROVIDUS BANK")
            call(c, "bank-active", "GET", B, headers=h,
                 note="Once the account exists the bank's own bank_name is returned, not the setting.")
    finally:
        _stop(server)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
