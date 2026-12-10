"""Dev tool: capture real HTTP request/response pairs for scan to pay.

Runs the app (uvicorn, in a thread of THIS process so the in-memory FAKE Anchor
client can be funded) against a SCRATCH Postgres + Redis. It never talks to
Anchor. Every response is the real one; bodies go to
``docs/fe-integration-captures/scan-to-pay/`` (or ``$CAPTURE_OUT``).

    DATABASE_URL=postgresql://test_user:test_password@localhost:55491/scan_scratch \\
    REDIS_URL=redis://localhost:56491/0 RATELIMIT_STORAGE_URI=redis://localhost:56491/1 \\
    SECRET_KEY=capture-secret ENVIRONMENT=development FORCE_FAKE_PROVIDERS=true \\
    ANCHOR_ENABLED=true poetry run python scripts/capture_scan_to_pay.py

The scratch DB must already be migrated (``alembic upgrade head``).

Redaction: Authorization and PIN token values, JWTs (``recipient_ref``), ids and
seeded identity data are replaced by placeholders. Scan codes are kept: they
are sealed with the scratch SECRET_KEY and open nowhere else.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

OUT = Path(os.environ.get("CAPTURE_OUT", ROOT / "docs" / "fe-integration-captures" / "scan-to-pay"))
PORT = int(os.environ.get("SIM_PORT", "8019"))
BASE = f"http://127.0.0.1:{PORT}/api/v1"
TIMEOUT = 20
PASSWORD, PIN = "Test1234!", "1357"
MASTER = "capture-master-1"
# (key, phone, first, last, account number, deposit id): all fake
PEOPLE = {
    "payer": ("+2348000000021", "Capture", "Payer", "9000000021", "dep-cap-payer"),
    "payee": ("+2348000000022", "Ada", "Obi", "9000000022", "dep-cap-payee"),
    "suspended": ("+2348000000023", "Bayo", "Eze", "9000000023", "dep-cap-susp"),
}
_JWT = re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+")
_counter = 0
_subs: dict[str, str] = {}


def _redact(obj, key: str = ""):
    if isinstance(obj, dict):
        return {k: _redact(v, k) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(v, key) for v in obj]
    if isinstance(obj, str):
        if key == "recipient_ref":
            return "PLACEHOLDER-RECIPIENT-REF"
        if key == "Authorization":
            return "Bearer PLACEHOLDER-ACCESS-TOKEN"
        if key == "X-Pin-Token":
            return "PLACEHOLDER-PIN-TOKEN"
        if key == "Idempotency-Key":
            return "PLACEHOLDER-IDEMPOTENCY-KEY"
        s = _JWT.sub("PLACEHOLDER-JWT", obj)
        for real, fake in _subs.items():
            s = s.replace(real, fake)
        return s
    return obj


def call(client, name, method, path, *, body=None, headers=None, note=""):
    global _counter
    headers = dict(headers or {})
    resp = client.request(method, BASE + path, headers=headers, json=body, timeout=TIMEOUT)
    _counter += 1
    try:
        resp_body = resp.json()
    except ValueError:
        resp_body = resp.text
    cap = {
        "_note": (
            "Captured from the running app (local uvicorn, scratch DB, FAKE Anchor client) by "
            "scripts/capture_scan_to_pay.py. Not a staging capture. Tokens, ids, signed refs "
            "and seeded identity data are replaced by placeholders. " + note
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
    from app.db.models._enums import UserAccessState, WalletProvider
    from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
    from app.db.models.app_setting import AppSetting
    from app.db.models.user import KycLevel, User
    from app.db.models.wallet import Wallet
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        if db.get(AppSetting, "anchor_rollout") is None:
            db.add(AppSetting(key="anchor_rollout", value="public"))
        ids = {}
        for i, (key, (phone, first, last, acct, dep)) in enumerate(PEOPLE.items()):
            u = db.query(User).filter(User.phone == phone).one_or_none()
            if u is None:
                u = User(
                    phone=phone, email=f"scan{i}@example.invalid", full_name=f"{first} {last}",
                    password_hash=hash_password(PASSWORD), pin_hash=hash_pin(PIN),
                    kyc_level=KycLevel.tier_1, is_phone_verified=True, email_verified=True,
                    is_active=True,
                )
                db.add(u)
                db.flush()
                db.add(Wallet(user_id=u.id, provider=WalletProvider.anchor, balance=Decimal("100000.00")))
                db.add(AnchorAccount(
                    user_id=u.id, status=AnchorAccountStatus.active, first_name=first,
                    last_name=last, account_name=f"{first} {last}".upper(), account_number=acct,
                    deposit_account_id=dep,
                ))
            u.access_state = (
                UserAccessState.suspended if key == "suspended" else UserAccessState.active
            )
            ids[key] = u
            _subs[str(u.id)] = f"00000000-0000-0000-0000-00000000000{i}"
            _subs[phone] = f"+23400000000{i:02d}"
            _subs[acct] = f"00000000{i:02d}"
        db.commit()
        return {k: (u.id, PEOPLE[k][0]) for k, u in ids.items()}
    finally:
        db.close()


def fund_fake_anchor() -> None:
    from app.integrations.anchor.factory import get_fake_anchor

    fake = get_fake_anchor()
    fake.add_org_account(MASTER, "MASTER")
    fake.set_balance(MASTER, 100_000_000)
    for _phone, _f, _l, _a, dep in PEOPLE.values():
        fake.set_balance(dep, 10_000_000)


def start_server():
    import uvicorn

    server = uvicorn.Server(uvicorn.Config("app.main:app", host="127.0.0.1", port=PORT, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(80):
        try:
            if httpx.get(f"http://127.0.0.1:{PORT}/health", timeout=1).status_code == 200:
                return server, t
        except httpx.HTTPError:
            time.sleep(0.5)
    raise RuntimeError("API did not become healthy")


def login(c, phone) -> dict:
    r = c.post(f"{BASE}/auth/login", json={"phone": phone, "password": PASSWORD}, timeout=TIMEOUT)
    r.raise_for_status()
    return {"Authorization": f"Bearer {r.json()['data']['tokens']['access_token']}"}


def pin_token(c, h) -> str:
    r = c.post(f"{BASE}/auth/pin/verify", json={"pin": PIN}, headers=h, timeout=TIMEOUT)
    r.raise_for_status()
    return r.json()["data"]["pin_token"]


def main() -> int:
    from redis import Redis

    from app.core.config import settings
    from app.services.p2p_recipient_service import P2PRecipientService
    from app.services.scan_code import seal_request, seal_static

    ids = seed()
    server, thread = start_server()
    fund_fake_anchor()
    r = Redis.from_url(settings.REDIS_URL)
    for k in r.scan_iter("p2p:lookup:*"):
        r.delete(k)
    try:
        with httpx.Client() as c:
            payee_h = login(c, ids["payee"][1])
            payer_h = login(c, ids["payer"][1])

            call(c, "my-code-no-token", "GET", "/transfers/scan/my-code")
            mine = call(c, "my-code", "GET", "/transfers/scan/my-code", headers=payee_h,
                        note="The payee's static code. Render qr_text as the QR.")
            call(c, "my-code-again", "GET", "/transfers/scan/my-code", headers=payee_h,
                 note="Same code every time (deterministic).")
            req = call(c, "request-code", "POST", "/transfers/scan/request-code",
                       body={"amount": "5000"}, headers=payee_h, note="15 minute code with an amount.")
            call(c, "request-code-too-low", "POST", "/transfers/scan/request-code",
                 body={"amount": "10"}, headers=payee_h)
            call(c, "request-code-too-high", "POST", "/transfers/scan/request-code",
                 body={"amount": "5000000.01"}, headers=payee_h)
            call(c, "request-code-float", "POST", "/transfers/scan/request-code",
                 body={"amount": 5000.5}, headers=payee_h, note="Amounts are strings, never floats.")
            big = call(c, "request-code-above-payer-limit", "POST", "/transfers/scan/request-code",
                       body={"amount": "60000"}, headers=payee_h,
                       note="Fine to create: the payer's limit is checked when they pay.")

            s = call(c, "resolve-static-qr-text", "POST", "/transfers/scan/resolve",
                     body={"code": mine.json()["data"]["qr_text"]}, headers=payer_h,
                     note="The full QR text works; so does the bare code.")
            call(c, "resolve-request-bare-code", "POST", "/transfers/scan/resolve",
                 body={"code": req.json()["data"]["code"]}, headers=payer_h)

            pin = pin_token(c, payer_h)
            call(c, "pay-static-via-p2p-send", "POST", "/transfers/p2p",
                 body={"recipient_ref": s.json()["data"]["recipient_ref"], "amount": "1500.00"},
                 headers={**payer_h, "X-Pin-Token": pin, "Idempotency-Key": str(uuid4())},
                 note="Paying is the existing POST /transfers/p2p with the resolved recipient_ref.")
            b = call(c, "resolve-request-above-payer-limit", "POST", "/transfers/scan/resolve",
                     body={"code": big.json()["data"]["code"]}, headers=payer_h)
            call(c, "pay-above-payer-limit", "POST", "/transfers/p2p",
                 body={"recipient_ref": b.json()["data"]["recipient_ref"], "amount": "60000.00"},
                 headers={**payer_h, "X-Pin-Token": pin, "Idempotency-Key": str(uuid4())},
                 note="Payer is tier 1 (N50,000 a day): the send refuses with the existing error.")

            own = call(c, "my-code-payer", "GET", "/transfers/scan/my-code", headers=payer_h)
            call(c, "resolve-own-code", "POST", "/transfers/scan/resolve",
                 body={"code": own.json()["data"]["code"]}, headers=payer_h)
            call(c, "resolve-not-a-timpbills-code", "POST", "/transfers/scan/resolve",
                 body={"code": "https://example.com/menu"}, headers=payer_h)
            code = mine.json()["data"]["code"]
            tampered = code[:20] + ("A" if code[20] != "A" else "B") + code[21:]
            call(c, "resolve-tampered", "POST", "/transfers/scan/resolve",
                 body={"code": tampered}, headers=payer_h, note="One character changed.")
            expired = seal_request(ids["payee"][0], Decimal("5000"), datetime.now(UTC) - timedelta(minutes=1))
            call(c, "resolve-expired-request", "POST", "/transfers/scan/resolve",
                 body={"code": expired}, headers=payer_h,
                 note="A genuine request code minted with an expiry one minute ago.")
            call(c, "resolve-suspended-payee", "POST", "/transfers/scan/resolve",
                 body={"code": seal_static(ids["suspended"][0])}, headers=payer_h,
                 note="The same neutral 404 as lookup; counts as a lookup miss.")
            call(c, "resolve-no-token", "POST", "/transfers/scan/resolve", body={"code": code})
            r.set(P2PRecipientService._key("lock", ids["payer"][0]), "1", ex=60)
            call(c, "resolve-lookup-locked", "POST", "/transfers/scan/resolve",
                 body={"code": code}, headers=payer_h,
                 note="Resolve shares the lookup budget and its miss lock.")
            r.delete(P2PRecipientService._key("lock", ids["payer"][0]))
    finally:
        server.should_exit = True
        thread.join(timeout=10)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
