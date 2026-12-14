"""Dev tool: capture real HTTP request/response pairs for POST /transfers/bank/suggest.

Runs the app locally (uvicorn) against a SCRATCH Postgres + Redis with the FAKE
Anchor client (FORCE_FAKE_PROVIDERS). It never talks to Anchor. The fake names
ANY account at any bank, so which banks answer here says nothing about real
accounts. A few banks are added to the fake's bank list for the run. Bodies go to
``docs/captures/bank-suggest/``.

    DATABASE_URL=postgresql://USER:PASS@localhost:55491/suggest_scratch \\
    REDIS_URL=redis://localhost:56491/0 SECRET_KEY=capture-secret \\
    ENVIRONMENT=development FORCE_FAKE_PROVIDERS=true ANCHOR_ENABLED=true \\
    poetry run python scripts/capture_bank_suggest.py

The scratch DB must already be migrated (``alembic upgrade head``).

Redaction: Authorization values, JWTs, signed refs and seeded identity data are
replaced by placeholders.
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
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

OUT = ROOT / "docs" / "captures" / "bank-suggest"
PORT = int(os.environ.get("SIM_PORT", "8021"))
BASE = f"http://127.0.0.1:{PORT}/api/v1"
TIMEOUT = 20
# Throwaway sign in values for the scratch users, new on every run.
LOGIN_WORD = f"Aa1!{uuid4().hex[:10]}"
LOGIN_DIGITS = f"{uuid4().int % 9000 + 1000}"
# phone, email, name, Anchor account number (None: not ready for banking)
CALLER = ("+2348000000001", "capture-user@example.invalid", "Capture Tester", "9000000001")
OTHER = ("+2348000000002", "capture-other@example.invalid", "Second Tester", "9000000002")
NOT_READY = ("+2348000000003", "capture-new@example.invalid", "New Tester", None)
EXTRA_BANKS = (
    ("000015", "ZENITH BANK"),
    ("000016", "FIRST BANK OF NIGERIA"),
    ("100004", "OPAY"),
    ("100033", "PALMPAY"),
    ("090405", "ROLEZ MICROFINANCE BANK"),
)
_REF_KEYS = {
    "recipient_ref": "PLACEHOLDER-RECIPIENT-REF",
    "beneficiary_ref": "PLACEHOLDER-BENEFICIARY-REF",
}
_JWT = re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+")
_counter = 0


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
        for phone, email, name, _ in (CALLER, OTHER, NOT_READY):
            s = s.replace(phone, "+2340000000000").replace(email, "user@example.com")
            s = s.replace(name, "Test User")
        return s
    return obj


def call(client, name, path, *, body=None, headers=None, note=""):
    global _counter
    headers = dict(headers or {})
    resp = client.post(f"{BASE}{path}", headers=headers, json=body, timeout=TIMEOUT)
    _counter += 1
    try:
        resp_body = resp.json()
    except ValueError:
        resp_body = resp.text
    cap = {
        "_note": (
            "Captured from the running app (local uvicorn, scratch DB, FAKE Anchor client) by "
            "scripts/capture_bank_suggest.py. Not a staging or live capture: the fake names any "
            "account at any bank. Tokens, signed refs and seeded identity data are replaced by "
            "placeholders. " + note
        ).strip(),
        "request": {
            "method": "POST",
            "path": path,
            "headers": _redact(headers),
            "body": _redact(body),
        },
        "response": {"status": resp.status_code, "body": _redact(resp_body)},
    }
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{_counter:02d}-{name}.json").write_text(json.dumps(cap, indent=2) + "\n")
    print(f"{_counter:02d} {name}: POST {path} -> {resp.status_code}")
    return resp


def set_setting(key: str, value: str) -> None:
    from app.db.models.app_setting import AppSetting
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        row = db.get(AppSetting, key)
        if row is None:
            db.add(AppSetting(key=key, value=value))
        else:
            row.value = value
        db.commit()
    finally:
        db.close()


def seed() -> None:
    from app.core.security import hash_password, hash_pin
    from app.db.models._enums import WalletProvider
    from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
    from app.db.models.user import KycLevel, User
    from app.db.models.wallet import Wallet
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        for phone, email, name, number in (CALLER, OTHER, NOT_READY):
            existing = db.query(User).filter(User.phone == phone).one_or_none()
            if existing is not None:
                existing.password_hash = hash_password(LOGIN_WORD)
                continue
            u = User(
                phone=phone,
                email=email,
                full_name=name,
                password_hash=hash_password(LOGIN_WORD),
                pin_hash=hash_pin(LOGIN_DIGITS),
                kyc_level=KycLevel.tier_2,
                is_phone_verified=True,
                email_verified=True,
                is_active=True,
            )
            db.add(u)
            db.flush()
            db.add(Wallet(user_id=u.id, provider=WalletProvider.anchor, balance=Decimal("0.00")))
            if number is not None:
                db.add(
                    AnchorAccount(
                        user_id=u.id, status=AnchorAccountStatus.active, account_number=number
                    )
                )
        db.commit()
    finally:
        db.close()
    set_setting("anchor_rollout", "public")
    set_setting("anchor_bank_out_enabled", "true")
    set_setting("bank_suggest_enabled", "false")


def start_server() -> subprocess.Popen:
    """uvicorn in a child that first widens the fake's bank list."""
    boot = (
        "import app.integrations.anchor.fake as fake, uvicorn;"
        f"fake._DEFAULT_BANKS = fake._DEFAULT_BANKS + {EXTRA_BANKS!r};"
        f"uvicorn.run('app.main:app', host='127.0.0.1', port={PORT})"
    )
    log = open(os.environ.get("CAPTURE_API_LOG", os.devnull), "ab")
    server = subprocess.Popen(
        [sys.executable, "-c", boot],
        cwd=ROOT,
        env={**os.environ},
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    for _ in range(80):
        try:
            if httpx.get(f"http://127.0.0.1:{PORT}/health", timeout=1).status_code == 200:
                return server
        except httpx.HTTPError:
            time.sleep(0.5)
    server.kill()
    raise RuntimeError("API did not become healthy")


def login(client, phone: str) -> dict:
    r = client.post(
        f"{BASE}/auth/login", json={"phone": phone, "password": LOGIN_WORD}, timeout=TIMEOUT
    )
    r.raise_for_status()
    return {"Authorization": f"Bearer {r.json()['data']['tokens']['access_token']}"}


def main() -> int:
    import redis

    redis.Redis.from_url(os.environ["REDIS_URL"]).flushdb()
    seed()
    server = start_server()
    path = "/transfers/bank/suggest"
    phone_style = {"account_number": "8012345678"}
    try:
        with httpx.Client() as c:
            h = login(c, CALLER[0])
            call(c, "no-token", path, body=phone_style)
            call(
                c,
                "switch-off",
                path,
                body=phone_style,
                headers=h,
                note="App setting bank_suggest_enabled is false (the default).",
            )
            set_setting("bank_suggest_enabled", "true")
            call(
                c,
                "phone-style-number",
                path,
                body=phone_style,
                headers=h,
                note="Phone style number: the wallets are tried.",
            )
            call(
                c,
                "check-digit-number",
                path,
                body={"account_number": "0000014579"},
                headers=h,
                note="Only banks whose NUBAN check digit allows this number are tried.",
            )
            call(
                c,
                "timpbills-account",
                path,
                body={"account_number": OTHER[3]},
                headers=h,
                note="Another user's Timpbills account number: free transfer route.",
            )
            call(
                c,
                "own-account",
                path,
                body={"account_number": CALLER[3]},
                headers=h,
                note="The caller's own Timpbills account number: nothing to suggest.",
            )
            call(c, "bad-number", path, body={"account_number": "12345"}, headers=h)
            call(
                c,
                "fifth-call",
                path,
                body={"account_number": "0000014579"},
                headers=h,
                note="Fifth counted call in the minute (cached answers).",
            )
            call(
                c,
                "over-minute-limit",
                path,
                body={"account_number": "0000014579"},
                headers=h,
                note="Sixth counted call in the minute.",
            )
            call(
                c,
                "account-not-ready",
                path,
                body=phone_style,
                headers=login(c, NOT_READY[0]),
                note="A user with no active Timpbills bank account yet.",
            )
            set_setting("anchor_bank_out_enabled", "false")
            call(
                c,
                "bank-transfers-off",
                path,
                body=phone_style,
                headers=h,
                note="Bank transfers switched off: same refusal as the bank list.",
            )
    finally:
        server.send_signal(signal.SIGINT)
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
