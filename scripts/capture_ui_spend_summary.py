"""Dev tool: capture real HTTP request/response pairs for the spend summary and transaction category.

Runs the app locally (uvicorn) against a SCRATCH Postgres + Redis with the FAKE
Anchor client (FORCE_FAKE_PROVIDERS). It never talks to Anchor. The caller's
transactions are seeded straight into the DB (same columns the money services
write, incl. ``category``); every endpoint response is the real one. Bodies go to ``docs/captures/ui-spend-summary/``.

    DATABASE_URL=postgresql://test_user:test_password@localhost:55481/ui_scratch2 \\
    REDIS_URL=redis://localhost:56481/0 SECRET_KEY=capture-secret \\
    ENVIRONMENT=development FORCE_FAKE_PROVIDERS=true ANCHOR_ENABLED=true \\
    poetry run python scripts/capture_ui_spend_summary.py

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
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

OUT = ROOT / "docs" / "captures" / "ui-spend-summary"
PORT = int(os.environ.get("SIM_PORT", "8016"))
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
            "scripts/capture_ui_spend_summary.py. Not a staging or live capture. "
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

    db = SessionLocal()
    try:
        for key, value in (("anchor_rollout", "public"),):
            if db.get(AppSetting, key) is None:
                db.add(AppSetting(key=key, value=value))
        u = db.query(User).filter(User.phone == PHONE).one_or_none()
        if u is None:
            u = User(
                phone=PHONE, email=EMAIL, full_name=NAME, password_hash=hash_password(PASSWORD),
                pin_hash=hash_pin(PIN), kyc_level=KycLevel.tier_2, is_phone_verified=True,
                email_verified=True, is_active=True,
            )
            db.add(u)
            db.flush()
            db.add(Wallet(user_id=u.id, provider=WalletProvider.anchor, balance=Decimal("50000.00")))
            db.add(AnchorAccount(user_id=u.id, status=AnchorAccountStatus.active, account_number="9000000001"))
        db.query(Transaction).filter(Transaction.user_id == u.id).delete()
        db.commit()

        def tx(type_, amount, when, status=S.success, category=None):
            t = Transaction(
                user_id=u.id, reference=f"TMP{uuid4().hex[:14].upper()}", type=type_, status=status,
                amount=Decimal(amount), category=category, meta={},
            )
            t.created_at = when
            db.add(t)

        utc = lambda d, h, m=0: datetime(2026, 12, d, h, m, tzinfo=UTC)  # noqa: E731
        # Week Mon 7 to Sun 13 December (Lagos days).
        tx(T.wallet_funding, "120000.00", utc(7, 8))
        tx(T.p2p_sent, "2500.00", utc(7, 9), category="food")
        tx(T.p2p_sent, "1000.00", utc(7, 22, 30), category="transport")   # 23:30 Lagos, Mon 7
        tx(T.p2p_sent, "1500.00", utc(7, 23, 30), category="food")        # 00:30 Lagos, Tue 8
        tx(T.bank_transfer, "30000.00", utc(8, 10), category="rent")
        tx(T.transfer_fee, "10.00", utc(8, 10))
        tx(T.levy, "50.00", utc(8, 10))
        tx(T.airtime, "1000.00", utc(9, 7))
        tx(T.electricity, "8000.00", utc(9, 8))
        tx(T.data, "2000.00", utc(9, 9), status=S.failed)              # failed: excluded
        tx(T.refund, "2000.00", utc(9, 9))                              # refund row: not income
        tx(T.p2p_received, "4000.00", utc(9, 11))
        tx(T.p2p_sent, "700.00", utc(9, 12))                            # no category: other
        tx(T.gift_card, "5000.00", utc(9, 13))
        tx(T.p2p_sent, "900.00", utc(9, 14), status=S.pending, category="family")  # held: counted
        # Earlier in the month: many small sends, so the month is far more than one page.
        for i in range(120):
            tx(T.p2p_sent, "100.00", utc(1 + i % 5, 6 + i % 10, i % 60), category="food")
        db.commit()
    finally:
        db.close()


def start_server() -> subprocess.Popen:
    log = open(os.environ.get("CAPTURE_API_LOG", "/tmp/ui-summary-api.log"), "ab")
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
            S = "/transactions/summary"
            call(c, "summary-no-token", "GET", f"{S}?from=2026-12-07&to=2026-12-13")
            call(c, "summary-week", "GET", f"{S}?from=2026-12-07&to=2026-12-13", headers=h,
                 note="Monday to Sunday, Lagos days. The 22:30 UTC and 23:30 UTC sends land on different days.")
            call(c, "summary-month", "GET", f"{S}?from=2026-12-01&to=2026-12-31", headers=h,
                 note="Whole month including 120 small sends: far more than one page of the list.")
            call(c, "list-total-for-comparison", "GET", "/transactions?limit=1", headers=h,
                 note="total shows how many rows the month has; the list pages at 100 at most.")
            call(c, "summary-group-none", "GET", f"{S}?from=2026-12-07&to=2026-12-13&group=none", headers=h)
            call(c, "summary-end-before-start", "GET", f"{S}?from=2026-12-13&to=2026-12-07", headers=h)
            call(c, "summary-too-long", "GET", f"{S}?from=2026-01-01&to=2026-12-31", headers=h)
            call(c, "summary-missing-to", "GET", f"{S}?from=2026-12-07", headers=h)
            call(c, "summary-bad-date", "GET", f"{S}?from=2026-02-30&to=2026-03-01", headers=h)
            call(c, "summary-bad-group", "GET", f"{S}?from=2026-12-07&to=2026-12-13&group=week", headers=h)
            lst = call(c, "transactions-with-category", "GET", "/transactions?limit=8&type=p2p_sent&type=airtime&type=gift_card&type=wallet_funding", headers=h,
                       note="category: the sender's pick on a transfer, bills by type, null otherwise.")
            ref = next(i["reference"] for i in lst.json()["data"]["items"] if i["category"] == "food")
            call(c, "transaction-detail-category", "GET", f"/transactions/{ref}", headers=h)
    finally:
        server.send_signal(signal.SIGINT)
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
