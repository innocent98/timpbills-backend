"""Dev tool: capture real HTTP request/response pairs for the notifications inbox (UI gap 16).

Runs the app locally (uvicorn) against a SCRATCH Postgres + Redis with the FAKE
Anchor client (FORCE_FAKE_PROVIDERS). It never talks to Anchor. Inbox rows are
produced by the real dispatch path (``NotificationService.dispatch`` with the
scratch DB and the fake push / email clients), exactly as a money event would;
every endpoint response is the real one. Bodies go to
``docs/captures/notifications-inbox/``.

    DATABASE_URL=postgresql://test_user:test_password@localhost:55481/ui_scratch7 \\
    REDIS_URL=redis://localhost:56481/0 SECRET_KEY=capture-secret \\
    ENVIRONMENT=development FORCE_FAKE_PROVIDERS=true ANCHOR_ENABLED=true \\
    PII_ENCRYPTION_KEYS=k1:<scratch> PII_ACTIVE_KEY_ID=k1 PII_BLIND_INDEX_KEY=<scratch> \\
    poetry run python scripts/capture_notifications_inbox.py

The scratch DB must already be migrated (``alembic upgrade head``).

Redaction: Authorization values, JWTs, ids and seeded identity data are replaced
by placeholders.
"""

from __future__ import annotations

import asyncio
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

OUT = ROOT / "docs" / "captures" / "notifications-inbox"
PORT = int(os.environ.get("SIM_PORT", "8022"))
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
            "scripts/capture_notifications_inbox.py. Not a staging or live capture. "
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
        from app.db.models.inbox_notification import InboxNotification

        db.query(InboxNotification).filter(InboxNotification.user_id == u.id).delete()
        db.commit()
    finally:
        db.close()


def start_server() -> subprocess.Popen:
    log = open(os.environ.get("CAPTURE_API_LOG", "/tmp/notifications-inbox-api.log"), "ab")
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


def dispatch_events() -> None:
    """Four real events through the real dispatcher: each writes one inbox row."""
    from app.db.models.user import User
    from app.db.session import SessionLocal
    from app.integrations.email.fake import FakeEmailClient
    from app.integrations.push.fake import FakePushClient
    from app.services import notification_service as ns

    db = SessionLocal()
    try:
        u = db.query(User).filter(User.phone == PHONE).one()
        svc = ns.NotificationService(email_client=FakeEmailClient(), push_client=FakePushClient(), db=db)
        events = [
            (ns.NotificationEvent.wallet_funded, ns.build_wallet_funded_context(
                amount=Decimal("5000.00"), balance=Decimal("5000.00"), reference="TMPNI000000001", channel="bank_transfer")),
            (ns.NotificationEvent.bill_success, ns.build_bill_context(
                tx_type="airtime", amount=Decimal("500"), destination="08000000000",
                reference="TMPNI000000002", when="now", partial=False)),
            (ns.NotificationEvent.bank_transfer_successful, ns.build_bank_transfer_context(
                amount=Decimal("1000.00"), reference="TMPNI000000003",
                account_name="TEST ACCOUNT NAME", bank_name="ACCESS BANK")),
            (ns.NotificationEvent.p2p_received, ns.build_p2p_received_context(
                amount=Decimal("2500.00"), balance=Decimal("6000.00"), reference="TMPNI000000004",
                sender_name="Test Sender")),
        ]
        for event, ctx in events:
            asyncio.run(svc.dispatch(user_id=str(u.id), user_email="", event=event, context=ctx))
            time.sleep(0.05)  # distinct created_at, so the order is visible
    finally:
        db.close()


def main() -> int:
    import redis

    redis.Redis.from_url(os.environ["REDIS_URL"]).flushdb()
    seed()
    server = None
    try:
        server = start_server()
        with httpx.Client() as c:
            call(c, "list-no-token", "GET", "/notifications")
            r = c.post(f"{BASE}/auth/login", json={"phone": PHONE, "password": PASSWORD}, timeout=TIMEOUT)
            r.raise_for_status()
            h = {"Authorization": f"Bearer {r.json()['data']['tokens']['access_token']}"}
            call(c, "list-empty", "GET", "/notifications", headers=h)
            dispatch_events()
            note = ("Rows written by NotificationService.dispatch for four events: wallet_funded, "
                    "bill_success, bank_transfer_successful, p2p_received (oldest first).")
            listed = call(c, "list", "GET", "/notifications", headers=h, note=note)
            page1 = call(c, "list-limit-2", "GET", "/notifications?limit=2", headers=h)
            cursor = page1.json()["data"]["next_cursor"]
            call(c, "list-next-page", "GET", f"/notifications?limit=2&cursor={cursor}", headers=h,
                 note="cursor = next_cursor from the previous page (opaque; do not parse).")
            call(c, "list-bad-cursor", "GET", "/notifications?cursor=not-a-cursor", headers=h)
            call(c, "list-limit-0", "GET", "/notifications?limit=0", headers=h)
            call(c, "unread-count", "GET", "/notifications/unread-count", headers=h)
            first = listed.json()["data"]["notifications"][0]["id"]
            call(c, "mark-read", "POST", f"/notifications/{first}/read", headers=h)
            call(c, "mark-read-again", "POST", f"/notifications/{first}/read", headers=h,
                 note="Idempotent: same read_at as the first call.")
            call(c, "mark-read-unknown", "POST", "/notifications/00000000-0000-4000-8000-000000000000/read",
                 headers=h, note="Placeholder id that does not exist; a foreign id answers the same.")
            call(c, "mark-read-garbage", "POST", "/notifications/not-a-uuid/read", headers=h)
            call(c, "read-all", "POST", "/notifications/read-all", headers=h)
            call(c, "read-all-again", "POST", "/notifications/read-all", headers=h)
            call(c, "list-after-read-all", "GET", "/notifications?limit=2", headers=h)
            call(c, "unread-count-after", "GET", "/notifications/unread-count", headers=h)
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
