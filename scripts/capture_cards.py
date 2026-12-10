"""Dev tool: capture real HTTP request/response pairs for the /cards endpoints.

Runs the app locally (uvicorn, in this process tree) against a SCRATCH Postgres +
Redis with the FAKE Anchor client. It never talks to Anchor, sandbox or live.
Each phase restarts the server through ``--serve <scenario>``, which seeds the
in-process fake (Master account, deposit balances) and sets one scenario hook,
then serves the app. Bodies are written to ``docs/captures/cards/NN-name.json``.

    DATABASE_URL=postgresql://test_user:test_password@localhost:55521/cards_capture \\
    REDIS_URL=redis://localhost:56421/5 SECRET_KEY=capture-secret \\
    ENVIRONMENT=development FORCE_FAKE_PROVIDERS=true \\
    poetry run python scripts/capture_cards.py

The scratch DB must already be migrated (``alembic upgrade head``). Users are
seeded directly through the app's own models.

Redaction: Authorization and X-Pin-Token values, JWTs, PINs, the webhook
signature, seeded identity data, user ids and card ids are replaced by
placeholders. The masked card number is the fake's (BIN 506099, made up last 4).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import time
from datetime import date
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

OUT = ROOT / "docs" / "captures" / "cards"
PORT = int(os.environ.get("SIM_PORT", "8031"))
TIMEOUT = 20
BASE = f"http://127.0.0.1:{PORT}/api/v1"
PASSWORD, PIN = "Test1234!", "1357"
MASTER = "capture-master-0001"
# Made per run and handed to the server process: never a literal in the repo.
WEBHOOK_SECRET = secrets.token_hex(16)
SERVER_ENV = {
    "ANCHOR_ENABLED": "true",
    "ANCHOR_CARD_PRODUCT_NAME": "NAIRA_VIRTUAL_CAPTURE",
    "ANCHOR_WEBHOOK_SECRET": WEBHOOK_SECRET,
    "ANCHOR_WEBHOOK_ALLOWED_IPS": "127.0.0.1",
}

# name -> (phone, tier, balance)
USERS = {
    "ada": ("+2348000000101", "tier_2", "5000.00"),
    "bayo": ("+2348000000102", "tier_1", "5000.00"),
    "chi": ("+2348000000103", "tier_2", "5000.00"),
    "dami": ("+2348000000104", "tier_2", "5000.00"),
    "ese": ("+2348000000105", "tier_2", "500.00"),
}

_JWT = re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+")
_counter = 0
_ids: dict[str, str] = {}


def _placeholder(real: str, kind: str) -> str:
    if real not in _ids:
        n = sum(1 for v in _ids.values() if kind in v) + 1
        tail = f"{kind}{n:0{12 - len(kind)}d}"
        _ids[real] = f"00000000-0000-0000-0000-{tail}"
    return _ids[real]


def _redact(obj, key: str = ""):
    if isinstance(obj, dict):
        return {k: _redact(v, k) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(v, key) for v in obj]
    if isinstance(obj, str):
        if key == "pin":
            return "PLACEHOLDER-PIN-0001"
        if key == "X-Pin-Token":
            return "PLACEHOLDER-PIN-TOKEN"
        if key == "x-anchor-signature":
            return "PLACEHOLDER-BASE64-HMAC"
        if key == "Authorization":
            return "Bearer PLACEHOLDER-ACCESS-TOKEN"
        s = _JWT.sub("PLACEHOLDER-JWT", obj)
        for name, (phone, _, _) in USERS.items():
            s = s.replace(phone, "+2340000000000").replace(_email(name), "user@example.com")
        for real, fake in _ids.items():
            s = s.replace(real, fake)
        return s
    return obj


def _email(name: str) -> str:
    return f"capture-{name}@example.invalid"


def call(
    client, name, method, path, *, body=None, raw=None, headers=None, note="", prefix="/api/v1"
):
    global _counter
    headers = dict(headers or {})
    url = f"http://127.0.0.1:{PORT}{prefix}{path}"
    if raw is not None:
        headers["Content-Type"] = "application/json"
        resp = client.request(method, url, headers=headers, content=raw, timeout=TIMEOUT)
        body = json.loads(raw)
    else:
        if body is not None:
            headers["Content-Type"] = "application/json"
        resp = client.request(method, url, headers=headers, json=body, timeout=TIMEOUT)
    _counter += 1
    try:
        resp_body = resp.json()
    except ValueError:
        resp_body = resp.text
    _collect_card_ids(resp_body)
    cap = {
        "_note": (
            "Captured from the running app (local uvicorn, scratch DB, FAKE Anchor card "
            "client) by scripts/capture_cards.py. Not an Anchor sandbox or live capture. "
            "Tokens, PINs, signatures, seeded identity data, user ids and card ids are "
            "placeholders. " + note
        ).strip(),
        "request": {
            "method": method,
            "path": _redact(prefix + path if prefix != "/api/v1" else path),
            "headers": _redact(headers),
            "body": _redact(body),
        },
        "response": {"status": resp.status_code, "body": _redact(resp_body)},
    }
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{_counter:02d}-{name}.json").write_text(json.dumps(cap, indent=2) + "\n")
    print(f"{_counter:02d} {name}: {method} {path} -> {resp.status_code}")
    return resp


def _collect_card_ids(body) -> None:
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict):
        return
    card = data.get("card") if "card" in data else data
    if isinstance(card, dict) and isinstance(card.get("id"), str) and "status" in card:
        _placeholder(card["id"], "c")


# ── seeding (scratch DB) ────────────────────────────────────────────────


def seed() -> None:
    from app.core.security import hash_password, hash_pin
    from app.db.models._enums import WalletProvider
    from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
    from app.db.models.user import KycLevel, User
    from app.db.models.wallet import Wallet
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        for i, (name, (phone, tier, balance)) in enumerate(USERS.items(), start=1):
            if db.query(User).filter(User.phone == phone).one_or_none() is not None:
                continue
            user = User(
                phone=phone,
                email=_email(name),
                full_name="Capture Tester",
                password_hash=hash_password(PASSWORD),
                pin_hash=hash_pin(PIN),
                kyc_level=KycLevel(tier),
                date_of_birth=date(1990, 1, 1),
                is_phone_verified=True,
                email_verified=True,
                is_active=True,
            )
            db.add(user)
            db.flush()
            db.add(
                Wallet(
                    user_id=user.id,
                    balance=Decimal(balance),
                    balance_cap=Decimal("500000.00"),
                    provider=WalletProvider.anchor,
                )
            )
            db.add(
                AnchorAccount(
                    user_id=user.id,
                    status=AnchorAccountStatus.active,
                    customer_id=f"capture-cst-{i:04d}",
                    deposit_account_id=f"capture-dep-{i:04d}",
                    account_number=f"55000001{i:02d}",
                )
            )
        db.commit()
    finally:
        db.close()


def set_flag(on: bool) -> None:
    """The cards flag, and the Anchor rollout opened to everyone (as a staging
    pilot would have it; production defaults to staff only)."""
    from app.db.models.app_setting import AppSetting
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        keys = ("cards_enabled", "anchor_rollout")
        db.query(AppSetting).filter(AppSetting.key.in_(keys)).delete()
        db.add(AppSetting(key="anchor_rollout", value="public"))
        if on:
            db.add(AppSetting(key="cards_enabled", value="true"))
        db.commit()
    finally:
        db.close()


# ── the server (one process per scenario) ───────────────────────────────


def serve(scenario: str) -> None:
    """Seed the in-process fake, set the scenario hook, and serve the app."""
    import uvicorn

    from app.db.models.anchor_account import AnchorAccount
    from app.db.models.wallet import Wallet
    from app.db.session import SessionLocal
    from app.integrations.anchor.factory import get_fake_anchor
    from app.main import app

    fake = get_fake_anchor()
    # The fake numbers its ids from counters that restart with the process; a
    # repeat of an earlier phase's id would hit the unique columns. Real Anchor
    # ids are unique, so start each server's counters somewhere new.
    start = int(time.time()) % 100_000 * 100
    fake._seq = fake._card_seq = start
    fake.add_org_account(MASTER, "MASTER")
    fake.set_balance(MASTER, 10_000_000)
    db = SessionLocal()
    try:
        rows = db.query(AnchorAccount.deposit_account_id, Wallet.balance).join(
            Wallet, Wallet.user_id == AnchorAccount.user_id
        )
        for dep, balance in rows:
            fake.set_balance(dep, int(Decimal(balance) * 100))
    finally:
        db.close()

    if scenario == "refuse":
        fake.card_fail_next(400)  # Anchor refuses the create: the fee comes back
    elif scenario == "pending":
        # Created PENDING; Anchor reports it ACTIVE on the next read (the GET the
        # card.created webhook handler makes to confirm the event).
        fake.card_create_outcome("PENDING")
        original = fake.get_card

        async def get_card(card_id):
            if card_id in fake._cards:
                fake.activate_card(card_id)
            return await original(card_id)

        fake.get_card = get_card
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")


def start_server(scenario: str) -> subprocess.Popen:
    env = {**os.environ, **SERVER_ENV}
    log = open(os.environ.get("CAPTURE_API_LOG", "/tmp/cards-capture-api.log"), "ab")
    server = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "--serve", scenario],
        cwd=ROOT,
        env=env,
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


def stop_server(server: subprocess.Popen) -> None:
    server.send_signal(signal.SIGINT)
    try:
        server.wait(timeout=10)
    except subprocess.TimeoutExpired:
        server.kill()


_sessions: dict[str, tuple[dict, dict]] = {}


def login(client: httpx.Client, name: str) -> tuple[dict, dict]:
    """Once per user: tokens outlive a server restart (the login limit is 5 a minute)."""
    if name not in _sessions:
        _sessions[name] = _login(client, name)
    return _sessions[name]


def _login(client: httpx.Client, name: str) -> tuple[dict, dict]:
    phone = USERS[name][0]
    r = client.post(
        f"{BASE}/auth/login", json={"phone": phone, "password": PASSWORD}, timeout=TIMEOUT
    )
    r.raise_for_status()
    bearer = {"Authorization": f"Bearer {r.json()['data']['tokens']['access_token']}"}
    uid = client.get(f"{BASE}/auth/me", headers=bearer, timeout=TIMEOUT).json()["data"]["user_id"]
    _placeholder(uid, "u")
    pv = client.post(f"{BASE}/auth/pin/verify", json={"pin": PIN}, headers=bearer, timeout=TIMEOUT)
    pv.raise_for_status()
    return bearer, {"X-Pin-Token": pv.json()["data"]["pin_token"]}


def _key() -> dict:
    return {"Idempotency-Key": str(uuid4())}


def _signed(raw: bytes) -> dict:
    hex_digest = hmac.new(WEBHOOK_SECRET.encode(), raw, hashlib.sha1).hexdigest()
    return {"x-anchor-signature": base64.b64encode(hex_digest.encode()).decode()}


# ── phases ──────────────────────────────────────────────────────────────


def main() -> None:
    if OUT.exists():
        for f in OUT.glob("*.json"):
            f.unlink()
    seed()
    with httpx.Client() as c:
        # A: flag off.
        set_flag(False)
        server = start_server("ok")
        try:
            ada, ada_pin = login(c, "ada")
            call(c, "off-get", "GET", "/cards", headers=ada)
        finally:
            stop_server(server)

        # B: flag on, Anchor answers ACTIVE at once.
        set_flag(True)
        server = start_server("ok")
        try:
            ada, ada_pin = login(c, "ada")
            call(c, "eligible-no-card", "GET", "/cards", headers=ada)
            call(c, "create-missing-pin-token-401", "POST", "/cards", headers={**ada, **_key()})
            call(c, "create-missing-idempotency-key", "POST", "/cards", headers={**ada, **ada_pin})
            key = _key()
            r = call(c, "create-active-202", "POST", "/cards", headers={**ada, **ada_pin, **key})
            call(
                c,
                "create-replay-same-key-202",
                "POST",
                "/cards",
                headers={**ada, **ada_pin, **key},
                note="Same Idempotency-Key: the stored answer, no second fee.",
            )
            call(
                c, "create-second-card-409", "POST", "/cards", headers={**ada, **ada_pin, **_key()}
            )
            call(c, "get-with-card", "GET", "/cards", headers=ada)
            card_id = r.json()["data"]["id"]
            call(c, "get-card-by-id", "GET", f"/cards/{card_id}", headers=ada)
            call(c, "get-unknown-card-404", "GET", f"/cards/{uuid4()}", headers=ada)
            call(
                c,
                "transactions-after-create",
                "GET",
                "/transactions?limit=2",
                headers=ada,
                note="The fee as it appears in the history.",
            )

            bayo, bayo_pin = login(c, "bayo")
            call(c, "tier1-get-not-eligible", "GET", "/cards", headers=bayo)
            call(c, "tier1-create-403", "POST", "/cards", headers={**bayo, **bayo_pin, **_key()})
            call(c, "other-users-card-404", "GET", f"/cards/{card_id}", headers=bayo)

            ese, ese_pin = login(c, "ese")
            call(
                c,
                "create-insufficient-balance-402",
                "POST",
                "/cards",
                headers={**ese, **ese_pin, **_key()},
            )
        finally:
            stop_server(server)

        # C: Anchor refuses the create; the fee is refunded.
        server = start_server("refuse")
        try:
            chi, chi_pin = login(c, "chi")
            call(
                c,
                "create-refused-202-failed",
                "POST",
                "/cards",
                headers={**chi, **chi_pin, **_key()},
                note="Fake hook: Anchor answers 400 to the create. Fee refund staged.",
            )
            call(c, "get-after-refused", "GET", "/cards", headers=chi)
            call(
                c,
                "transactions-after-refused",
                "GET",
                "/transactions?limit=3",
                headers=chi,
                note="Fee failed and a refund row. The refund settles through the book "
                "transfer outbox (a Celery task that is not running here).",
            )
        finally:
            stop_server(server)

        # D: Anchor answers PENDING; card.created activates it.
        server = start_server("pending")
        try:
            dami, dami_pin = login(c, "dami")
            r = call(
                c,
                "create-pending-202-creating",
                "POST",
                "/cards",
                headers={**dami, **dami_pin, **_key()},
                note="Fake hook: Anchor creates the card PENDING.",
            )
            call(c, "get-while-creating", "GET", "/cards", headers=dami)
            from app.db.models.card import Card
            from app.db.session import SessionLocal

            db = SessionLocal()
            try:
                anchor_card_id = db.get(Card, r.json()["data"]["id"]).anchor_card_id
            finally:
                db.close()
            raw = json.dumps(
                {
                    "data": {
                        "id": f"capture-evt-{uuid4().hex[:8]}",
                        "type": "card.created",
                        "attributes": {"createdAt": "2026-12-10T10:00:00Z"},
                        "relationships": {"card": {"data": {"id": anchor_card_id, "type": "Card"}}},
                    }
                }
            ).encode()
            call(
                c,
                "webhook-card-created",
                "POST",
                "/webhooks/anchor",
                raw=raw,
                headers=_signed(raw),
                note="Body shaped like Anchor's documented event (JSON:API pointer). "
                "The handler confirms with a GET; the fake then reports ACTIVE.",
            )
            call(c, "get-after-card-created", "GET", "/cards", headers=dami)
        finally:
            stop_server(server)
    print(f"wrote {_counter} captures to {OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--serve":
        serve(sys.argv[2])
    else:
        main()
