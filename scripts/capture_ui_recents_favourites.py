"""Dev tool: capture real HTTP request/response pairs for recents and favourites.

Runs the app locally (uvicorn) against a SCRATCH Postgres + Redis with the FAKE
Anchor client (FORCE_FAKE_PROVIDERS). It never talks to Anchor. The caller's
history (p2p_sent rows + their book transfers) is seeded straight into the DB
with the columns ``AnchorMoneyService.send_p2p`` writes; every endpoint
response is the real one. Bodies go to ``docs/captures/ui-recents-favourites/``.

    DATABASE_URL=postgresql://test_user:test_password@localhost:55481/ui_scratch \\
    REDIS_URL=redis://localhost:56481/0 SECRET_KEY=capture-secret \\
    ENVIRONMENT=development FORCE_FAKE_PROVIDERS=true ANCHOR_ENABLED=true \\
    poetry run python scripts/capture_ui_recents_favourites.py

The scratch DB must already be migrated (``alembic upgrade head``).

Redaction: Authorization values, JWTs, ids and seeded identity data are replaced
by placeholders. ``recipient_ref`` / ``beneficiary_ref`` are signed tokens and
are replaced by ``PLACEHOLDER-*-REF``.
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
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

OUT = ROOT / "docs" / "captures" / "ui-recents-favourites"
PORT = int(os.environ.get("SIM_PORT", "8016"))
BASE = f"http://127.0.0.1:{PORT}/api/v1"
TIMEOUT = 20
PHONE, PASSWORD, PIN = "+2348000000001", "Test1234!", "1357"
EMAIL, NAME = "capture-user@example.invalid", "Capture Tester"
PEOPLE = [  # (phone, first, middle, last, account number): all fake
    ("+2348000000011", "Ada", "Chinwe", "Obi", "9000000011"),
    ("+2348000000012", "Bayo", None, "Eze", "9000000012"),
    ("+2348000000013", "Kemi", None, "Bakare", "9000000013"),
]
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
            "scripts/capture_ui_recents_favourites.py. Not a staging or live capture. "
            "Tokens, ids, signed refs and seeded identity data are replaced by placeholders. " + note
        ).strip(),
        "request": {"method": method, "path": path, "headers": _redact(headers), "body": _redact(body)},
        "response": {"status": resp.status_code, "body": _redact(resp_body)},
    }
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{_counter:02d}-{name}.json").write_text(json.dumps(cap, indent=2) + "\n")
    print(f"{_counter:02d} {name}: {method} {path} -> {resp.status_code}")
    return resp


def seed() -> dict:
    from app.core.security import hash_password, hash_pin
    from app.db.models._enums import (
        BookDirection,
        BookPurpose,
        BookStatus,
        TransactionStatus,
        TransactionType,
        WalletProvider,
    )
    from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
    from app.db.models.anchor_book_transfer import AnchorBookTransfer
    from app.db.models.app_setting import AppSetting
    from app.db.models.favourite import Favourite
    from app.db.models.transaction import Transaction
    from app.db.models.user import KycLevel, User
    from app.db.models.wallet import Wallet
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        db.query(Favourite).delete()
        for key, value in (("anchor_rollout", "public"), ("anchor_bank_out_enabled", "true")):
            if db.get(AppSetting, key) is None:
                db.add(AppSetting(key=key, value=value))

        def make(phone, email, first, last, middle=None, acct=None, kyc=KycLevel.tier_2, pin=None):
            u = db.query(User).filter(User.phone == phone).one_or_none()
            if u is None:
                u = User(
                    phone=phone, email=email, full_name=f"{first} {last}",
                    password_hash=hash_password(PASSWORD), pin_hash=hash_pin(pin) if pin else None,
                    kyc_level=kyc, is_phone_verified=True, email_verified=True, is_active=True,
                )
                db.add(u)
                db.flush()
                db.add(Wallet(user_id=u.id, provider=WalletProvider.anchor, balance=Decimal("50000.00")))
                db.add(AnchorAccount(
                    user_id=u.id, status=AnchorAccountStatus.active, first_name=first,
                    middle_name=middle, last_name=last, account_name=f"{first} {last}".upper(),
                    account_number=acct,
                ))
            u.deleted_at = None
            u.is_active = True
            return u

        me = make(PHONE, EMAIL, "Capture", "Tester", acct="9000000001", pin=PIN)
        others = [
            make(p, f"person{i}@example.invalid", f, l, middle=m, acct=a)
            for i, (p, f, m, l, a) in enumerate(PEOPLE)
        ]
        db.commit()
        db.query(AnchorBookTransfer).filter(AnchorBookTransfer.user_id == me.id).delete()
        db.query(Transaction).filter(Transaction.user_id == me.id).delete()
        db.commit()
        now = datetime.now(UTC)
        # Ada twice (most recent last), Bayo once, Kemi once: Ada, Kemi, Bayo by recency.
        history = [(0, 4), (1, 3), (2, 2), (0, 1)]
        for idx, days in history:
            tx = Transaction(
                user_id=me.id, reference=f"TMPT{uuid4().hex[:12].upper()}",
                type=TransactionType.p2p_sent, status=TransactionStatus.success,
                amount=Decimal("1500.00"), meta={"recipient_name": "x", "paid_from": "anchor"},
            )
            tx.created_at = now - timedelta(days=days)
            db.add(tx)
            db.flush()
            db.add(AnchorBookTransfer(
                id=uuid4(), user_id=me.id, transaction_id=tx.id, direction=BookDirection.transfer,
                purpose=BookPurpose.p2p, status=BookStatus.completed, amount_kobo=150000,
                base_reference=f"bt-{uuid4().hex[:20]}", counterparty_user_id=others[idx].id,
            ))
        db.commit()
        _ids[str(me.id)] = "00000000-0000-0000-0000-00000000000a"
        for i, o in enumerate(others):
            _ids[str(o.id)] = f"00000000-0000-0000-0000-0000000000b{i}"
        return {"me": str(me.id), "others": [str(o.id) for o in others]}
    finally:
        db.close()


def fill_to(n_extra: int, me_id: str) -> None:
    from app.db.models.favourite import Favourite
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        have = db.query(Favourite).filter(Favourite.user_id == me_id).count()
        for i in range(n_extra - have):
            db.add(Favourite(user_id=me_id, kind="bank", name=f"FILLER {i}", account_number=f"{2000000000 + i}",
                             bank_code="000013", bank_name="GTBANK PLC"))
        db.commit()
    finally:
        db.close()


def set_deleted(user_id: str, on: bool) -> None:
    from app.db.models.user import User
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        u = db.get(User, user_id)
        u.deleted_at = datetime.now(UTC) if on else None
        db.commit()
    finally:
        db.close()


def start_server() -> subprocess.Popen:
    log = open(os.environ.get("CAPTURE_API_LOG", "/tmp/ui-recents-api.log"), "ab")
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
    ids = seed()
    server = start_server()
    try:
        with httpx.Client() as c:
            r = c.post(f"{BASE}/auth/login", json={"phone": PHONE, "password": PASSWORD}, timeout=TIMEOUT)
            r.raise_for_status()
            h = {"Authorization": f"Bearer {r.json()['data']['tokens']['access_token']}"}

            call(c, "recents-no-token", "GET", "/transfers/p2p/recents")
            rec = call(c, "recents", "GET", "/transfers/p2p/recents", headers=h,
                       note="Ada was sent to twice: one row, newest first.")
            rows = rec.json()["data"]["recipients"]
            call(c, "recents-limit-1", "GET", "/transfers/p2p/recents?limit=1", headers=h)
            call(c, "recents-limit-0", "GET", "/transfers/p2p/recents?limit=0", headers=h)
            call(c, "recents-limit-51", "GET", "/transfers/p2p/recents?limit=51", headers=h)

            call(c, "fav-list-empty", "GET", "/favourites", headers=h)
            call(c, "fav-no-token", "GET", "/favourites")
            ada = rows[0]["recipient_ref"]
            call(c, "fav-add-timpbills", "POST", "/favourites",
                 body={"kind": "timpbills", "recipient_ref": ada}, headers=h)
            call(c, "fav-add-timpbills-again", "POST", "/favourites",
                 body={"kind": "timpbills", "recipient_ref": ada}, headers=h,
                 note="Same person again: 200 with the same row, nothing added.")
            call(c, "fav-add-timpbills-bad-ref", "POST", "/favourites",
                 body={"kind": "timpbills", "recipient_ref": "not-a-ref"}, headers=h)
            bank = call(c, "fav-add-bank", "POST", "/favourites",
                        body={"kind": "bank", "account_number": "3003386977", "bank_code": "000013",
                              "name": "KEMI BAKARE STORES"}, headers=h,
                        note="bank_name comes from the server's bank list, not the client.")
            call(c, "fav-add-bank-again", "POST", "/favourites",
                 body={"kind": "bank", "account_number": "3003386977", "bank_code": "000013",
                       "name": "A different label"}, headers=h,
                 note="First save wins: 200, original name kept.")
            call(c, "fav-add-bank-unknown-bank", "POST", "/favourites",
                 body={"kind": "bank", "account_number": "3003386977", "bank_code": "9X9",
                       "name": "X"}, headers=h)
            call(c, "fav-add-bank-bad-body", "POST", "/favourites",
                 body={"kind": "bank", "account_number": "123", "bank_code": "000013", "name": "X"}, headers=h)
            res = call(c, "bank-resolve", "POST", "/transfers/bank/resolve",
                       body={"bank_code": "000014", "account_number": "0123456789"}, headers=h,
                       note="The existing resolve call; its beneficiary_ref feeds the next request.")
            ben = res.json()["data"]["beneficiary_ref"]
            call(c, "fav-add-bank-from-beneficiary-ref", "POST", "/favourites",
                 body={"kind": "bank", "beneficiary_ref": ben}, headers=h)
            lst = call(c, "fav-list", "GET", "/favourites", headers=h)
            favs = lst.json()["data"]["favourites"]

            set_deleted(ids["others"][0], True)
            call(c, "recents-after-person-deleted", "GET", "/transfers/p2p/recents", headers=h,
                 note="Ada can no longer receive: she is left out of recents.")
            call(c, "fav-list-person-unreachable", "GET", "/favourites", headers=h,
                 note="Her favourite stays, neutral: name 'Timpbills user', no account number, no ref.")
            call(c, "fav-add-timpbills-person-unreachable", "POST", "/favourites",
                 body={"kind": "timpbills", "recipient_ref": ada}, headers=h,
                 note="A ref taken while Ada could receive, used after she cannot: neutral not-found.")
            set_deleted(ids["others"][0], False)
            call(c, "fav-add-bank-bad-beneficiary-ref", "POST", "/favourites",
                 body={"kind": "bank", "beneficiary_ref": "not-a-ref"}, headers=h)

            call(c, "fav-delete", "DELETE", f"/favourites/{favs[-1]['id']}", headers=h)
            call(c, "fav-delete-again", "DELETE", f"/favourites/{favs[-1]['id']}", headers=h)
            call(c, "fav-delete-garbage-id", "DELETE", "/favourites/not-a-uuid", headers=h)

            fill_to(50, ids["me"])
            call(c, "fav-add-at-limit", "POST", "/favourites",
                 body={"kind": "bank", "account_number": "5000000001", "bank_code": "000013",
                       "name": "ONE TOO MANY"}, headers=h)
            _ = bank
    finally:
        server.send_signal(signal.SIGINT)
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
