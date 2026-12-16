"""Dev tool: capture real HTTP request/response pairs for the statements (list, CSV and PDF download).

Runs the app locally (uvicorn) against a SCRATCH Postgres + Redis with the FAKE
Anchor client (FORCE_FAKE_PROVIDERS). It never talks to Anchor. The caller's
transactions are seeded straight into the DB (same columns the money services
write, incl. ``category``); every endpoint response is the real one. Bodies go to ``docs/captures/ui-statements/``.

    DATABASE_URL=postgresql://test_user:test_password@localhost:55481/ui_scratch3 \\
    REDIS_URL=redis://localhost:56481/0 SECRET_KEY=capture-secret \\
    ENVIRONMENT=development FORCE_FAKE_PROVIDERS=true ANCHOR_ENABLED=true \\
    poetry run python scripts/capture_ui_statements.py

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

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

OUT = ROOT / "docs" / "captures" / "ui-statements"
PORT = int(os.environ.get("SIM_PORT", "8017"))
PDF_OUT = OUT / "download-pdf.sample.pdf"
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
    ctype = resp.headers.get("content-type", "")
    if "application/json" in ctype:
        resp_body = resp.json()
    elif "text/csv" in ctype:
        resp_body = resp.text.splitlines()
    elif "application/pdf" in ctype:
        PDF_OUT.write_bytes(resp.content) if name == "download-pdf" else None
        resp_body = f"<{len(resp.content)} bytes of application/pdf, starts {resp.content[:8]!r}>"
    else:
        resp_body = resp.text
    keep = ("content-type", "content-disposition", "cache-control", "x-content-type-options", "retry-after")
    resp_headers = {k: v for k, v in resp.headers.items() if k.lower() in keep}
    cap = {
        "_note": (
            "Captured from the running app (local uvicorn, scratch DB, FAKE Anchor client) by "
            "scripts/capture_ui_statements.py. Not a staging or live capture. "
            "Tokens, ids, signed refs and seeded identity data are replaced by placeholders. " + note
        ).strip(),
        "request": {"method": method, "path": path, "headers": _redact(headers), "body": _redact(body)},
        "response": {"status": resp.status_code, "headers": resp_headers, "body": _redact(resp_body)},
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
        n = 0

        def tx(type_, amount, when, status=S.success, meta=None):
            nonlocal n
            n += 1
            t = Transaction(
                user_id=u.id, reference=f"TMPST{n:09d}", type=type_, status=status,
                amount=Decimal(amount), meta=meta or {},
            )
            t.created_at = when
            db.add(t)

        utc = lambda m, d, h, mi=0: datetime(2026, m, d, h, mi, tzinfo=UTC)  # noqa: E731
        # November 2026: a small, readable statement.
        tx(T.wallet_funding, "120000.00", utc(11, 2, 8))
        tx(T.p2p_sent, "2500.00", utc(11, 3, 9), meta={"recipient_name": "Ada Obi", "narration": "Lunch"})
        tx(T.bank_transfer, "30000.00", utc(11, 4, 10), meta={"account_name": "Rent Landlord", "bank_name": "ACCESS BANK"})
        tx(T.transfer_fee, "10.00", utc(11, 4, 10))
        tx(T.airtime, "1000.00", utc(11, 5, 7))
        tx(T.data, "2000.00", utc(11, 6, 9), status=S.failed)
        tx(T.refund, "2000.00", utc(11, 6, 9))
        tx(T.p2p_received, "4000.00", utc(11, 7, 11), meta={"sender_name": "Ben Eze"})
        tx(T.p2p_sent, "700.00", utc(11, 8, 12), meta={"recipient_name": "=HYPERLINK(1)", "narration": "+cmd|x"})
        tx(T.gift_card, "5000.00", utc(11, 9, 13), status=S.pending)
        # October 2026: hidden-meta check (a card or account number must never print).
        tx(T.p2p_sent, "1500.00", utc(10, 12, 9), meta={"recipient_name": "Chi Ade", "account_number": "0123456789", "provider_ref": "internal-xyz"})
        # January to April 2026: more rows than one statement may hold.
        for i in range(5001):
            tx(T.p2p_sent, "10.00", utc(1 + i % 4, 1 + i % 28, 6 + i % 12, i % 60))
        db.commit()
    finally:
        db.close()


def start_server() -> subprocess.Popen:
    log = open(os.environ.get("CAPTURE_API_LOG", "/tmp/ui-statements-api.log"), "ab")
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

    redis.Redis.from_url(os.environ["REDIS_URL"]).flushdb()  # scratch redis: reset rate limits
    seed()
    server = start_server()
    try:
        with httpx.Client() as c:
            r = c.post(f"{BASE}/auth/login", json={"phone": PHONE, "password": PASSWORD}, timeout=TIMEOUT)
            r.raise_for_status()
            h = {"Authorization": f"Bearer {r.json()['data']['tokens']['access_token']}"}
            D = "/statements/download"
            call(c, "list-no-token", "GET", "/statements")
            call(c, "list", "GET", "/statements", headers=h,
                 note="Months newest first; the running month is ready:false (partial).")
            call(c, "download-no-token", "GET", f"{D}?from=2026-11-01&to=2026-11-30&format=csv")
            call(c, "download-csv", "GET", f"{D}?from=2026-11-01&to=2026-11-30&format=csv", headers=h,
                 note="Body is the CSV split into lines for readability.")
            call(c, "download-pdf", "GET", f"{D}?from=2026-11-01&to=2026-11-30&format=pdf", headers=h,
                 note="The real PDF is saved next to this file as download-pdf.sample.pdf.")
            call(c, "download-csv-october", "GET", f"{D}?from=2026-10-01&to=2026-10-31&format=csv", headers=h,
                 note="The seeded row carried account_number and provider_ref in meta: neither appears.")
            call(c, "download-end-before-start", "GET", f"{D}?from=2026-11-30&to=2026-11-01&format=csv", headers=h)
            call(c, "download-too-long", "GET", f"{D}?from=2025-01-01&to=2026-11-30&format=csv", headers=h)
            call(c, "download-too-large", "GET", f"{D}?from=2026-01-01&to=2026-04-30&format=csv", headers=h)
            call(c, "download-missing-to", "GET", f"{D}?from=2026-11-01&format=csv", headers=h)
            call(c, "download-bad-format", "GET", f"{D}?from=2026-11-01&to=2026-11-30&format=xlsx", headers=h)
            # The limit is 10 per hour per user. Requests that passed auth and
            # validation above already count; keep going until the first 429.
            hit = None
            for _ in range(12):
                resp = c.get(f"{BASE}{D}?from=2026-11-01&to=2026-11-30&format=csv", headers=h, timeout=TIMEOUT)
                if resp.status_code == 429:
                    hit = resp
                    break
            if hit is None:
                raise RuntimeError("never rate limited")
            call(c, "download-rate-limited", "GET", f"{D}?from=2026-11-01&to=2026-11-30&format=csv", headers=h,
                 note="Eleventh counted download inside the hour.")
    finally:
        server.send_signal(signal.SIGINT)
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
