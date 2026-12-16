"""Dev tool: capture real HTTP request/response pairs for the frequent banks (GET /transfers/banks/frequent).

Runs the app locally (uvicorn) against a SCRATCH Postgres + Redis with the FAKE
Anchor client (FORCE_FAKE_PROVIDERS). It never talks to Anchor. The caller's
transactions are seeded straight into the DB (same columns the money services
write, incl. ``category``); every endpoint response is the real one. Bodies go to ``docs/captures/ui-frequent-banks/``.

    DATABASE_URL=postgresql://test_user:test_password@localhost:55481/ui_scratch6 \\
    REDIS_URL=redis://localhost:56481/0 SECRET_KEY=capture-secret \\
    ENVIRONMENT=development FORCE_FAKE_PROVIDERS=true ANCHOR_ENABLED=true \\
    poetry run python scripts/capture_ui_frequent_banks.py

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
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

OUT = ROOT / "docs" / "captures" / "ui-frequent-banks"
PORT = int(os.environ.get("SIM_PORT", "8020"))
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
            "scripts/capture_ui_frequent_banks.py. Not a staging or live capture. "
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
                pin_hash=hash_pin(PIN), kyc_level=KycLevel.tier_2, is_phone_verified=True,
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


def seed_sends() -> None:
    from app.db.models._enums import TransactionStatus as S
    from app.db.models._enums import TransactionType as T
    from app.db.models.transaction import Transaction
    from app.db.models.user import User
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        u = db.query(User).filter(User.phone == PHONE).one()
        now = datetime.now(UTC)
        n = 0

        def send(code, name, status=S.success, days=0):
            nonlocal n
            n += 1
            t = Transaction(
                user_id=u.id, reference=f"TMPFB{n:09d}", type=T.bank_transfer, status=status,
                amount=Decimal("1000.00"),
                meta={"bank_code": code, "bank_name": name, "account_number": "0123456789"},
            )
            t.created_at = now - timedelta(days=days)
            db.add(t)

        # GTBANK x3, ACCESS x2 (one still processing), UBA only failed (not counted),
        # a code the bank list no longer has (dropped).
        for d in (1, 2, 3):
            send("000013", "GTBANK PLC", days=d)
        send("000014", "ACCESS BANK", days=4)
        send("000014", "ACCESS BANK", status=S.processing, days=0)
        send("000004", "UNITED BANK FOR AFRICA", status=S.failed, days=5)
        send("999999", "Closed Bank", days=6)
        db.commit()
    finally:
        db.close()


def set_switch(value: str) -> None:
    from app.db.models.app_setting import AppSetting
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        db.get(AppSetting, "anchor_bank_out_enabled").value = value
        db.commit()
    finally:
        db.close()


def start_server() -> subprocess.Popen:
    log = open(os.environ.get("CAPTURE_API_LOG", "/tmp/ui-frequent-banks-api.log"), "ab")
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
    import redis

    redis.Redis.from_url(os.environ["REDIS_URL"]).flushdb()
    seed()
    server = start_server()
    try:
        with httpx.Client() as c:
            r = c.post(f"{BASE}/auth/login", json={"phone": PHONE, "password": PASSWORD}, timeout=TIMEOUT)
            r.raise_for_status()
            h = {"Authorization": f"Bearer {r.json()['data']['tokens']['access_token']}"}
            F = "/transfers/banks/frequent"
            call(c, "frequent-no-token", "GET", F)
            call(c, "frequent-no-history", "GET", F, headers=h, note="No bank transfers yet.")
            seed_sends()
            call(c, "frequent-with-history", "GET", F, headers=h,
                 note="Seeded: GTBANK x3, ACCESS x2 (one processing), UBA only failed (not counted), one closed bank code (dropped).")
            call(c, "frequent-limit-1", "GET", f"{F}?limit=1", headers=h)
            call(c, "frequent-limit-0", "GET", f"{F}?limit=0", headers=h)
            call(c, "bank-list-for-comparison", "GET", "/transfers/banks", headers=h,
                 note="The names and codes in frequent come from this list.")
            set_switch("false")
            call(c, "frequent-switch-off", "GET", F, headers=h, note="Bank transfers switched off: same refusal as the bank list.")
    finally:
        server.send_signal(signal.SIGINT)
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
