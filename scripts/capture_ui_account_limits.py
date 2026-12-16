"""Dev tool: capture real HTTP request/response pairs for the account limits (GET /account/limits).

Runs the app locally (uvicorn) against a SCRATCH Postgres + Redis with the FAKE
Anchor client (FORCE_FAKE_PROVIDERS). It never talks to Anchor. The caller's
transactions are seeded straight into the DB (same columns the money services
write, incl. ``category``); every endpoint response is the real one. Bodies go to ``docs/captures/ui-account-limits/``.

    DATABASE_URL=postgresql://test_user:test_password@localhost:55481/ui_scratch4 \\
    REDIS_URL=redis://localhost:56481/0 SECRET_KEY=capture-secret \\
    ENVIRONMENT=development FORCE_FAKE_PROVIDERS=true ANCHOR_ENABLED=true \\
    poetry run python scripts/capture_ui_account_limits.py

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
import uuid
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

OUT = ROOT / "docs" / "captures" / "ui-account-limits"
PORT = int(os.environ.get("SIM_PORT", "8018"))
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
        if key == "X-Pin-Token":
            return "PLACEHOLDER-PIN-TOKEN"
        if key == "Idempotency-Key":
            return "PLACEHOLDER-IDEMPOTENCY-KEY"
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
            "scripts/capture_ui_account_limits.py. Not a staging or live capture. "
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
    from app.db.models._enums import TransactionStatus as S
    from app.db.models._enums import TransactionType as T
    from app.db.models._enums import WalletProvider
    from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
    from app.db.models.app_setting import AppSetting
    from app.db.models.transaction import Transaction
    from app.db.models.user import KycLevel, User
    from app.db.models.wallet import Wallet
    from app.db.session import SessionLocal
    from app.services.outbound_limit_service import OutboundLimitService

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
            db.add(Wallet(user_id=u.id, provider=WalletProvider.anchor, balance=Decimal("50000.00")))
            db.add(AnchorAccount(user_id=u.id, status=AnchorAccountStatus.active, account_number="9000000001"))
        u.kyc_level = KycLevel.tier_1
        db.query(Transaction).filter(Transaction.user_id == u.id).delete()
        db.commit()
        n = 0
        start = OutboundLimitService(db).day_start()  # today's Lagos midnight, in UTC

        def tx(type_, amount, when, status=S.success):
            nonlocal n
            n += 1
            t = Transaction(
                user_id=u.id, reference=f"TMPLM{n:09d}", type=type_, status=status,
                amount=Decimal(amount), meta={},
            )
            t.created_at = when
            db.add(t)

        # Counted today: p2p 12500 + bank transfer (processing) 2500 = 15000.
        tx(T.p2p_sent, "12500.00", start + timedelta(minutes=5))
        tx(T.bank_transfer, "2500.00", start + timedelta(minutes=6), status=S.processing)
        # Not counted: failed, bills, money in, and yesterday (Lagos).
        tx(T.bank_transfer, "9999.00", start + timedelta(minutes=7), status=S.failed)
        tx(T.airtime, "700.00", start + timedelta(minutes=8))
        tx(T.wallet_funding, "50000.00", start + timedelta(minutes=9))
        tx(T.p2p_sent, "40000.00", start - timedelta(minutes=1))
        db.commit()
    finally:
        db.close()


def set_tier(level: str) -> None:
    from app.db.models.user import KycLevel, User
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        db.query(User).filter(User.phone == PHONE).one().kyc_level = KycLevel(level)
        db.commit()
    finally:
        db.close()


def set_setting(key: str, value: str | None) -> None:
    from app.db.models.app_setting import AppSetting
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        db.query(AppSetting).filter(AppSetting.key == key).delete()
        if value is not None:
            db.add(AppSetting(key=key, value=value))
        db.commit()
    finally:
        db.close()


def set_balance(value: str) -> None:
    from app.db.models.user import User
    from app.db.models.wallet import Wallet
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        u = db.query(User).filter(User.phone == PHONE).one()
        w = db.query(Wallet).filter(Wallet.user_id == u.id).one()
        w.balance, w.spend_locked, w.spend_locked_reason = Decimal(value), False, None
        db.commit()
    finally:
        db.close()


def land_over_cap_credit(amount: str) -> None:
    """The credit a bank transfer in makes: never refused, locks when over the cap."""
    from app.db.models.user import User
    from app.db.session import SessionLocal
    from app.services.wallet_service import OverCapPolicy, WalletService

    db = SessionLocal()
    try:
        u = db.query(User).filter(User.phone == PHONE).one()
        WalletService(db=db).credit(user_id=u.id, amount=Decimal(amount), over_cap=OverCapPolicy.LOCK)
    finally:
        db.close()


def set_stored_cap(value: str) -> None:
    from app.db.models.user import User
    from app.db.models.wallet import Wallet
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        u = db.query(User).filter(User.phone == PHONE).one()
        db.query(Wallet).filter(Wallet.user_id == u.id).one().balance_cap = Decimal(value)
        db.commit()
    finally:
        db.close()


def start_server() -> subprocess.Popen:
    log = open(os.environ.get("CAPTURE_API_LOG", "/tmp/ui-limits-api.log"), "ab")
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


def main() -> int:
    seed()
    server = start_server()
    try:
        with httpx.Client() as c:
            r = c.post(f"{BASE}/auth/login", json={"phone": PHONE, "password": PASSWORD}, timeout=TIMEOUT)
            r.raise_for_status()
            h = {"Authorization": f"Bearer {r.json()['data']['tokens']['access_token']}"}
            call(c, "limits-no-token", "GET", "/account/limits")
            call(c, "limits-tier-1", "GET", "/account/limits", headers=h,
                 note="Seeded: 12500 p2p + 2500 bank transfer (processing) today = 15000 used. Failed, bill, money in and yesterday rows are not counted.")
            for level, name in (("tier_0", "tier-0"), ("tier_2", "tier-2"), ("tier_3", "tier-3")):
                set_tier(level)
                call(c, f"limits-{name}", "GET", "/account/limits", headers=h,
                     note=f"Same user, kyc_level set to {level} in the scratch DB between calls.")
            # Tier limits 2026-12: the screen follows an approved setting change.
            set_tier("tier_1")
            set_setting("outbound_limit_per_day_tier0_1", "80000.00")
            call(c, "limits-tier-1-after-setting-change", "GET", "/account/limits", headers=h,
                 note="An app_settings row outbound_limit_per_day_tier0_1 = 80000.00 was written in the "
                      "scratch DB, as an approved admin change leaves it.")
            set_setting("outbound_limit_per_day_tier0_1", None)
            # A wallet whose stored cap is the old tier 1 figure (300k): the API shows the live one.
            set_stored_cap("300000.00")
            call(c, "wallet-tier-1-stale-stored-cap", "GET", "/wallet", headers=h,
                 note="Tier 1; the wallet row's stored balance_cap was set to the old 300000.00 in the scratch DB.")
            # Decision (a), 2026-12-09: over the cap means spend-locked until tier 2.
            set_balance("190000.00")
            land_over_cap_credit("20000.00")
            call(c, "wallet-tier-1-over-cap-locked", "GET", "/wallet", headers=h,
                 note="Tier 1 at 190000.00; a 20000.00 credit then landed through WalletService.credit with "
                      "OverCapPolicy.LOCK, the call the Anchor inbound, DVA, P2P-received and refund paths make.")
            pin = c.post(f"{BASE}/auth/pin/verify", json={"pin": PIN}, headers=h, timeout=TIMEOUT)
            pin.raise_for_status()
            hp = {**h, "X-Pin-Token": pin.json()["data"]["pin_token"], "Idempotency-Key": str(uuid.uuid4())}
            call(c, "airtime-while-over-cap-locked", "POST", "/bills/airtime", headers=hp,
                 body={"network": "mtn", "phone": "08030000000", "amount": "100"},
                 note="Any outbound money move answers the same while locked (bills, P2P, bank transfer).")
            call(c, "limits-tier-1-while-locked", "GET", "/account/limits", headers=h,
                 note="Same locked user: the limits screen shows the tier 2 numbers that unlock the wallet.")
    finally:
        server.send_signal(signal.SIGINT)
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
