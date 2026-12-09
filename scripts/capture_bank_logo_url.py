"""Dev tool: capture real HTTP request/response pairs for bank logo_url (banks list, resolve, transactions, logo files).

Runs the app locally (uvicorn) against a SCRATCH Postgres + Redis with the FAKE
Anchor client (FORCE_FAKE_PROVIDERS). It never talks to Anchor. The caller's
transactions are seeded straight into the DB (same columns the money services
write); every endpoint response is the real one. Bodies go to ``docs/captures/bank-logo-url/``.

The shipped logo folder is empty. For the run only, a generated plain grey
square (no real bank artwork) is written as ``app/static/bank_logos/000023.png``
and deleted afterwards, so both the URL and the null shape are captured.

    DATABASE_URL=postgresql://test_user:test_password@localhost:55481/ui_scratch6 \\
    REDIS_URL=redis://localhost:56481/0 SECRET_KEY=capture-secret \\
    ENVIRONMENT=development FORCE_FAKE_PROVIDERS=true ANCHOR_ENABLED=true \\
    PII_ENCRYPTION_KEYS=k1:<scratch> PII_ACTIVE_KEY_ID=k1 PII_BLIND_INDEX_KEY=<scratch> \\
    poetry run python scripts/capture_bank_logo_url.py

The scratch DB must already be migrated (``alembic upgrade head``).

Redaction: Authorization values, JWTs, ids and seeded identity data are replaced
by placeholders.
"""

from __future__ import annotations

import json
import os
import re
import signal
import struct
import subprocess
import sys
import time
import zlib
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

OUT = ROOT / "docs" / "captures" / "bank-logo-url"
PORT = int(os.environ.get("SIM_PORT", "8021"))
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
            "scripts/capture_bank_logo_url.py. Not a staging or live capture. "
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


def start_server() -> subprocess.Popen:
    log = open(os.environ.get("CAPTURE_API_LOG", "/tmp/bank-logo-url-api.log"), "ab")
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


def placeholder_png(size: int = 96) -> bytes:
    """A plain grey square PNG built in code: a stand-in, not a bank logo."""
    row = b"\x00" + b"\xc8\xc8\xc8" * size
    raw = zlib.compress(row * size)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", raw) + chunk(b"IEND", b"")


def seed_transactions() -> str:
    from app.db.models._enums import TransactionStatus as S
    from app.db.models._enums import TransactionType as T
    from app.db.models.transaction import Transaction
    from app.db.models.user import User
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        u = db.query(User).filter(User.phone == PHONE).one()
        now = datetime.now(UTC)
        rows = [
            ("TMPLG000000001", T.bank_transfer, {"bank_code": "000023", "bank_name": "PROVIDUS BANK", "account_name": "TEST ACCOUNT NAME", "account_number": "0123456789", "fee": "10.00", "stamp_duty": "0.00", "paid_from": "anchor"}),
            ("TMPLG000000002", T.bank_transfer, {"bank_code": "000014", "bank_name": "ACCESS BANK", "account_name": "TEST ACCOUNT NAME", "account_number": "0123456789", "fee": "10.00", "stamp_duty": "0.00", "paid_from": "anchor"}),
            ("TMPLG000000003", T.airtime, {"network": "mtn", "phone": "08000000000"}),
        ]
        for i, (ref, kind, meta) in enumerate(rows):
            t = Transaction(user_id=u.id, reference=ref, type=kind, status=S.success, amount=Decimal("1000.00"), meta=meta)
            t.created_at = now - timedelta(minutes=10 * i)
            db.add(t)
        db.commit()
        return rows[0][0]
    finally:
        db.close()


def call_file(client, name, path, note=""):
    global _counter
    resp = client.get(f"http://127.0.0.1:{PORT}{path}", timeout=TIMEOUT)
    _counter += 1
    keep = ("content-type", "content-length", "cache-control", "x-content-type-options", "content-security-policy")
    body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else f"<binary, {len(resp.content)} bytes>"
    cap = {
        "_note": ("Captured from the running app (local uvicorn) by scripts/capture_bank_logo_url.py. " + note).strip(),
        "request": {"method": "GET", "path": path, "headers": {}, "body": None},
        "response": {"status": resp.status_code, "headers": {k: resp.headers[k] for k in keep if k in resp.headers}, "body": body},
    }
    (OUT / f"{_counter:02d}-{name}.json").write_text(json.dumps(cap, indent=2) + "\n")
    print(f"{_counter:02d} {name}: GET {path} -> {resp.status_code}")
    return resp


def main() -> int:
    import redis

    redis.Redis.from_url(os.environ["REDIS_URL"]).flushdb()
    seed()
    logo = ROOT / "app" / "static" / "bank_logos" / "000023.png"
    if logo.exists():
        raise RuntimeError("refusing to overwrite a real logo file")
    logo.write_bytes(placeholder_png())
    server = None
    try:
        server = start_server()
        with httpx.Client() as c:
            r = c.post(f"{BASE}/auth/login", json={"phone": PHONE, "password": PASSWORD}, timeout=TIMEOUT)
            r.raise_for_status()
            h = {"Authorization": f"Bearer {r.json()['data']['tokens']['access_token']}"}
            call(c, "banks-list", "GET", "/transfers/banks", headers=h,
                 note="Placeholder logo present for 000023 only; every other bank has no file, so logo_url is null.")
            call(c, "resolve-bank-route-with-logo", "POST", "/transfers/bank/resolve", headers=h,
                 body={"bank_code": "000023", "account_number": "0123456789"})
            call(c, "resolve-bank-route-no-logo", "POST", "/transfers/bank/resolve", headers=h,
                 body={"bank_code": "000014", "account_number": "0123456789"})
            ref = seed_transactions()
            call(c, "transactions-list", "GET", "/transactions?limit=3", headers=h,
                 note="Seeded: bank transfer to 000023 (logo), to 000014 (no logo), and an airtime purchase (no bank, no field).")
            call(c, "transaction-detail", "GET", f"/transactions/{ref}", headers=h)
            url = next(b["logo_url"] for b in c.get(f"{BASE}/transfers/banks", headers=h).json()["data"] if b["code"] == "000023")
            call_file(c, "logo-file", url.replace(f"http://127.0.0.1:{PORT}", ""),
                      note="The placeholder file; no auth needed.")
            call_file(c, "logo-file-unknown", "/static/bank-logos/999999.png")
    finally:
        if server is not None:
            server.send_signal(signal.SIGINT)
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
        logo.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
