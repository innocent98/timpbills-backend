"""Dev tool: capture real HTTP request/response pairs for the identity lock on /auth/me (UI gap 19).

Runs the app locally (uvicorn) against a SCRATCH Postgres + Redis with the FAKE
Anchor client (FORCE_FAKE_PROVIDERS). It never talks to Anchor or Dojah. The
user's tier and the BVN identity on the Anchor row (PLACEHOLDER names) are set
straight in the scratch DB with the columns a BVN pass writes; every endpoint
response is the real one. Bodies go to ``docs/captures/identity-lock/``.

    DATABASE_URL=postgresql://test_user:test_password@localhost:55481/ui_scratch7 \\
    REDIS_URL=redis://localhost:56481/0 SECRET_KEY=capture-secret \\
    ENVIRONMENT=development FORCE_FAKE_PROVIDERS=true ANCHOR_ENABLED=true \\
    PII_ENCRYPTION_KEYS=k1:<scratch> PII_ACTIVE_KEY_ID=k1 PII_BLIND_INDEX_KEY=<scratch> \\
    poetry run python scripts/capture_identity_lock.py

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

OUT = ROOT / "docs" / "captures" / "identity-lock"
PORT = int(os.environ.get("SIM_PORT", "8024"))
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
            "scripts/capture_identity_lock.py. Not a staging or live capture. "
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
    from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
    from app.db.models.app_setting import AppSetting
    from app.db.models.transaction import Transaction
    from app.db.models.user import KycLevel, User
    from app.db.models.wallet import Wallet
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        for key, value in (("anchor_rollout", "public"), ("anchor_bank_out_enabled", "true")):
            row = db.get(AppSetting, key)
            if row is None:
                db.add(AppSetting(key=key, value=value))
            else:
                row.value = value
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
            db.add(AnchorAccount(user_id=u.id, status=AnchorAccountStatus.active, account_number="9000000001"))
        db.query(Transaction).filter(Transaction.user_id == u.id).delete()
        db.commit()
    finally:
        db.close()


def start_server() -> subprocess.Popen:
    log = open(os.environ.get("CAPTURE_API_LOG", "/tmp/identity-lock-api.log"), "ab")
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
        cwd=ROOT, env={**os.environ}, stdout=log, stderr=subprocess.STDOUT,
    )
    for _ in range(80):
        try:
            if httpx.get(f"http://127.0.0.1:{PORT}/health", timeout=1).status_code == 200:
                return server
        except httpx.HTTPError:
            time.sleep(0.5)
    server.kill()
    raise RuntimeError("API did not become healthy")


def set_state(*, tier: str, bvn: tuple | None, gender: str | None, dob: str | None) -> None:
    """Move the user to a tier and set the BVN identity a pass would store."""
    from datetime import date

    from app.db.models.anchor_account import AnchorAccount
    from app.db.models.user import KycLevel, User
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        u = db.query(User).filter(User.phone == PHONE).one()
        u.kyc_level = KycLevel(tier)
        u.date_of_birth = date.fromisoformat(dob) if dob else None
        row = db.query(AnchorAccount).filter(AnchorAccount.user_id == u.id).one()
        first, middle, last = bvn or (None, None, None)
        row.first_name, row.middle_name, row.last_name, row.gender = first, middle, last, gender
        if bvn:
            u.full_name = " ".join(p.title() for p in bvn if p)
            u.gender = (gender or "").lower() or u.gender
        db.commit()
    finally:
        db.close()


def main() -> int:
    import redis

    redis.Redis.from_url(os.environ["REDIS_URL"]).flushdb()
    seed()
    set_state(tier="tier_1", bvn=None, gender=None, dob=None)
    server = None
    try:
        server = start_server()
        with httpx.Client() as c:
            r = c.post(f"{BASE}/auth/login", json={"phone": PHONE, "password": PASSWORD}, timeout=TIMEOUT)
            r.raise_for_status()
            h = {"Authorization": f"Bearer {r.json()['data']['tokens']['access_token']}"}
            call(c, "me-before-bvn", "GET", "/auth/me", headers=h, note="Tier 1, no date of birth: nothing locked.")
            call(c, "patch-name-before-bvn", "PATCH", "/auth/me", headers=h, body={"full_name": "Typed Placeholder Name"},
                 note="Before BVN the name is editable.")
            set_state(tier="tier_2", bvn=("TEST", "SAMPLE", "USER"), gender="Female", dob="1990-01-01")
            note = ("State set as a BVN pass leaves it: tier 2, PLACEHOLDER BVN names TEST SAMPLE USER and gender "
                    "Female on the Anchor row, profile name and gender copied from them, date of birth set.")
            call(c, "me-verified", "GET", "/auth/me", headers=h, note=note)
            call(c, "patch-name-locked", "PATCH", "/auth/me", headers=h, body={"full_name": "Someone Else"})
            call(c, "patch-gender-locked", "PATCH", "/auth/me", headers=h, body={"gender": "male"})
            call(c, "patch-dob-locked", "PATCH", "/auth/me", headers=h, body={"date_of_birth": "1991-02-03"})
            call(c, "patch-mixed-refused", "PATCH", "/auth/me", headers=h,
                 body={"address": "99 Placeholder Road, Lagos", "full_name": "Someone Else"},
                 note="Whole request refused: the address is not saved either.")
            call(c, "patch-same-name-ok", "PATCH", "/auth/me", headers=h, body={"full_name": "Test Sample User"},
                 note="Sending a locked field with its current value is allowed (a full-form save).")
            call(c, "patch-address-ok", "PATCH", "/auth/me", headers=h, body={"address": "12 Placeholder Street, Lagos"},
                 note="Address stays editable.")
            set_state(tier="tier_2", bvn=None, gender=None, dob=None)
            call(c, "me-verified-no-bvn-name", "GET", "/auth/me", headers=h,
                 note="Tier 2 with no BVN identity stored (BVN passed outside the Anchor rollout gate): name locked, legal_name null.")
    finally:
        if server is not None:
            server.send_signal(signal.SIGINT)
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
