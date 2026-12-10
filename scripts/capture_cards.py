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
    # Task C4: add money and move it back.
    "funa": ("+2348000000106", "tier_2", "30000.00"),
    "gozie": ("+2348000000107", "tier_2", "10000.00"),
    "hadiza": ("+2348000000108", "tier_2", "10000.00"),
    "ife": ("+2348000000109", "tier_2", "10000.00"),
    "jide": ("+2348000000110", "tier_2", "10000.00"),
    "kemi": ("+2348000000111", "tier_2", "10000.00"),
    "lola": ("+2348000000112", "tier_2", "20000.00"),
    # Task C6: freeze, compliance freeze, close, account deletion.
    "musa": ("+2348000000113", "tier_2", "10000.00"),
    "nneka": ("+2348000000114", "tier_2", "10000.00"),
    "oke": ("+2348000000115", "tier_2", "2000.00"),
    "pemi": ("+2348000000116", "tier_2", "1000.00"),
    # Task C7: showing the card details.
    "remi": ("+2348000000117", "tier_2", "10000.00"),
    # Task C8: report a payment; admin hold and admin unfund.
    "sade": ("+2348000000118", "tier_2", "10000.00"),
}

# Task C8: console admins (role, email). Sessions are made directly in Redis
# with a fresh second factor (the console login and 2FA are captured elsewhere).
ADMINS = {
    "support": ("support", "support@example.com"),
    "compliance": ("compliance", "compliance@example.com"),
    "compliance2": ("compliance", "compliance2@example.com"),
}

_JWT = re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+")
_counter = 0
_ids: dict[str, str] = {}


def _scripted_payment(n: int, kobo: int, status: str) -> str:
    """A fake Anchor payment id the ``payments`` scenario reads back: its
    number, amount in kobo and status, joined with dashes."""
    return "-".join(("cappay", str(n), str(kobo), status))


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
        if key == "reveal_token":
            return "PLACEHOLDER-REVEAL-TOKEN"
        if key == "x-anchor-signature":
            return "PLACEHOLDER-BASE64-HMAC"
        if key == "Authorization":
            return "Bearer PLACEHOLDER-ACCESS-TOKEN"
        if key == "Cookie":
            return "admin_session=PLACEHOLDER-ADMIN-SESSION; admin_csrf=PLACEHOLDER-CSRF"
        if key == "X-CSRF-Token":
            return "PLACEHOLDER-CSRF"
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
    if "cache-control" in resp.headers:
        cap["response"]["headers"] = {"cache-control": resp.headers["cache-control"]}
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


def large_amount_check(name: str, amount: str) -> None:
    """Turn on the user's own Large amount check (N18), as the app would."""
    from datetime import time as dtime

    from app.db.models.customer_security import UserSecuritySettings
    from app.db.models.user import User
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        uid = db.query(User.id).filter(User.phone == USERS[name][0]).scalar()
        db.query(UserSecuritySettings).filter(UserSecuritySettings.user_id == uid).delete()
        db.add(
            UserSecuritySettings(
                user_id=uid,
                night_shield_enabled=False,
                night_start=dtime(23, 0),
                night_end=dtime(5, 0),
                night_amount=Decimal("20000"),
                large_amount_enabled=True,
                large_amount=Decimal(amount),
            )
        )
        db.commit()
    finally:
        db.close()


def make_card(client: httpx.Client, bearer: dict, pin: dict) -> str:
    """A card for a C4 phase (set up, not captured)."""
    r = client.post(f"{BASE}/cards", headers={**bearer, **pin, **_key()}, timeout=TIMEOUT)
    assert r.status_code == 202, r.text
    card_id = r.json()["data"]["id"]
    _placeholder(card_id, "c")
    return card_id


def compliance_freeze(card_id: str) -> None:
    """What the converge leaves behind for a restricted user (set up directly:
    Celery does not run in this harness)."""
    from datetime import UTC, datetime

    from app.db.models._enums import UserAccessState
    from app.db.models.card import Card
    from app.db.models.user import User
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        card = db.get(Card, card_id)
        card.status = "compliance_frozen"
        card.compliance_frozen_at = datetime.now(UTC)
        db.query(User).filter(User.id == card.user_id).update(
            {"access_state": UserAccessState.restricted, "access_reason_code": "aml_alert"}
        )
        db.commit()
    finally:
        db.close()


def add_payment(card_id: str, amount: str, merchant: str) -> str:
    """A settled card payment row, inserted straight into the scratch DB (the
    cardPayment webhook path is captured in phase H)."""
    from app.db.models.card import Card, CardPayment
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        card = db.get(Card, card_id)
        p = CardPayment(
            card_id=card.id,
            user_id=card.user_id,
            anchor_payment_id=f"cappay-report-{secrets.token_hex(4)}",
            status="SETTLED",
            currency="NGN",
            amount_authorized=Decimal(amount),
            amount_settled=Decimal(amount),
            merchant_name=merchant,
            merchant_category_code="5815",
            merchant_country="NG",
        )
        db.add(p)
        db.commit()
        return str(p.id)
    finally:
        db.close()


def reset_rate_limits() -> None:
    """The limiter keeps its counters in the same Redis db across server
    processes; earlier phases use up the PIN verify budget for the run."""
    import redis

    from app.core.config import settings

    r = redis.Redis.from_url(settings.REDIS_URL)
    try:
        keys = list(r.scan_iter("LIMITS*"))
        if keys:
            r.delete(*keys)
    finally:
        r.close()


def _user_id(name: str) -> str:
    from app.db.models.user import User
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        return str(db.query(User.id).filter(User.phone == USERS[name][0]).scalar())
    finally:
        db.close()


def admin_session(name: str) -> dict:
    """Seed the console admin and a live session with a fresh second factor;
    returns the Cookie and CSRF headers."""
    import asyncio

    from redis.asyncio import Redis

    from app.api.deps import make_admin_session_store
    from app.core.config import settings
    from app.core.security import hash_password
    from app.db.models.admin_user import AdminRole, AdminUser
    from app.db.session import SessionLocal

    role, email = ADMINS[name]
    db = SessionLocal()
    try:
        admin = db.query(AdminUser).filter(AdminUser.email == email).one_or_none()
        if admin is None:
            admin = AdminUser(
                email=email,
                password_hash=hash_password(PASSWORD),
                full_name=f"Capture {name}",
                role=AdminRole(role),
            )
            db.add(admin)
            db.commit()
        admin_id, admin_role = str(admin.id), admin.role.value
    finally:
        db.close()

    async def make() -> str:
        redis = Redis.from_url(settings.REDIS_URL, decode_responses=True)
        try:
            store = make_admin_session_store(redis)
            return await store.create(
                admin_id=admin_id, role=admin_role, mfa_at=store.now(), csrf="capture-csrf"
            )
        finally:
            await redis.aclose()

    sid = asyncio.run(make())
    return {
        "Cookie": f"{settings.ADMIN_SESSION_COOKIE_NAME}={sid}; "
        f"{settings.ADMIN_CSRF_COOKIE_NAME}=capture-csrf",
        "X-CSRF-Token": "capture-csrf",
    }


def anchor_transfer_id(card_id: str) -> str:
    from app.db.models.card import CardTransfer
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        row = (
            db.query(CardTransfer)
            .filter(CardTransfer.card_id == card_id)
            .order_by(CardTransfer.created_at.desc())
            .first()
        )
        return row.anchor_transfer_id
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

    if scenario == "transfer_pending":
        # Card transfers answer PENDING; Anchor reports COMPLETED on the next
        # read (the GET the cardTransfer webhook handler makes to confirm it).
        fake.card_transfer_outcome("PENDING")
        original_transfer = fake.get_card_transfer

        async def get_card_transfer(transfer_id):
            t = fake._card_transfers_by_id.get(transfer_id)
            if t is not None and t.status == "PENDING":
                fake.settle_card_transfer(transfer_id, "COMPLETED")
            return await original_transfer(transfer_id)

        fake.get_card_transfer = get_card_transfer
    elif scenario == "payments":
        # The card's payments, scripted by id: ``cappay-<n>-<kobo>-<STATUS>``.
        # Anchor has the payment when the webhook handler reads it back.
        original_payment = fake.get_card_payment
        merchants = {"AUTHORIZED": "NETFLIX.COM", "SETTLED": "SPOTIFY", "DECLINED": "STEAM"}

        async def get_card_payment(payment_id):
            if payment_id not in fake._card_payments and payment_id.startswith("cappay-"):
                _, _n, kobo, status = payment_id.split("-")[:4]
                card, kobo = list(fake._cards)[-1], int(kobo)
                if status == "REFUNDED":
                    fake.add_card_payment(
                        card, kobo, status="SETTLED", payment_id=payment_id, merchant_name="JUMIA"
                    )
                    fake.update_card_payment(payment_id, "REFUNDED", refunded_kobo=kobo // 2)
                else:
                    fake.add_card_payment(
                        card,
                        kobo,
                        status=status,
                        payment_id=payment_id,
                        merchant_name=merchants.get(status, "SHOP"),
                        category_code="5815",
                        country="US" if status == "AUTHORIZED" else "NG",
                        decline_reason="Insufficient funds" if status == "DECLINED" else None,
                    )
            return await original_payment(payment_id)

        fake.get_card_payment = get_card_payment
    elif scenario == "close":
        # Celery does not run here: run each close step in this process, on the
        # same fake, as the terminate_card task would (move back, then cancel).
        import asyncio
        from uuid import UUID

        from redis.asyncio import Redis

        from app.core.config import settings
        from app.services import card_terminate_service as cts

        def enqueue_step(card_id):
            async def run():
                await asyncio.sleep(0.2)
                db = SessionLocal()
                redis = Redis.from_url(settings.REDIS_URL, decode_responses=True)
                try:
                    svc = cts.card_terminate_service_for(db, redis)
                    for _ in range(3):
                        if await svc.step(UUID(str(card_id))) in ("terminated", "skipped"):
                            break
                finally:
                    db.close()
                    await redis.aclose()

            asyncio.get_running_loop().create_task(run())

        cts.enqueue_step = enqueue_step
    elif scenario == "admin":
        # Celery does not run here: run the approved admin unfund in this
        # process, on the same fake, as the admin_unfund_card task would.
        import asyncio
        from uuid import UUID

        from redis.asyncio import Redis

        from app.core.config import settings
        from app.services import card_admin_service as cas
        from app.services.card_funding_service import card_funding_service_for

        def enqueue_admin_unfund(card_id):
            async def run():
                await asyncio.sleep(0.2)
                db = SessionLocal()
                redis = Redis.from_url(settings.REDIS_URL, decode_responses=True)
                try:
                    await card_funding_service_for(db, redis).unfund_for_admin(UUID(str(card_id)))
                finally:
                    db.close()
                    await redis.aclose()

            asyncio.get_running_loop().create_task(run())

        cas.enqueue_admin_unfund = enqueue_admin_unfund
    elif scenario == "transfer_failed":
        fake.card_transfer_outcome("FAILED", "SYSTEM_ERROR")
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
    for _ in range(2):
        r = client.post(
            f"{BASE}/auth/login", json={"phone": phone, "password": PASSWORD}, timeout=TIMEOUT
        )
        if r.status_code != 429:
            break
        time.sleep(62)  # the login limit is 5 a minute
    r.raise_for_status()
    bearer = {"Authorization": f"Bearer {r.json()['data']['tokens']['access_token']}"}
    uid = client.get(f"{BASE}/auth/me", headers=bearer, timeout=TIMEOUT).json()["data"]["user_id"]
    _placeholder(uid, "u")
    pv = client.post(f"{BASE}/auth/pin/verify", json={"pin": PIN}, headers=bearer, timeout=TIMEOUT)
    pv.raise_for_status()
    return bearer, {"X-Pin-Token": pv.json()["data"]["pin_token"]}


def _fresh_pin(client: httpx.Client, bearer: dict) -> dict:
    """A PIN token minted now (a reveal needs one under a minute old, used once)."""
    pv = client.post(f"{BASE}/auth/pin/verify", json={"pin": PIN}, headers=bearer, timeout=TIMEOUT)
    pv.raise_for_status()
    return {"X-Pin-Token": pv.json()["data"]["pin_token"]}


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

        # E (C4): add money and move it back. Anchor answers COMPLETED at once.
        server = start_server("ok")
        try:
            funa, funa_pin = login(c, "funa")
            card_id = make_card(c, funa, funa_pin)
            fund, unfund = f"/cards/{card_id}/fund", f"/cards/{card_id}/unfund"
            key = _key()
            call(
                c,
                "fund-completed-202",
                "POST",
                fund,
                body={"amount": "5000"},
                headers={**funa, **funa_pin, **key},
            )
            call(
                c,
                "fund-replay-same-key-202",
                "POST",
                fund,
                body={"amount": "5000"},
                headers={**funa, **funa_pin, **key},
                note="Same Idempotency-Key: the stored answer, nothing moves again.",
            )
            call(
                c,
                "fund-missing-pin-token-401",
                "POST",
                fund,
                body={"amount": "5000"},
                headers={**funa, **_key()},
            )
            call(
                c,
                "fund-below-minimum-422",
                "POST",
                fund,
                body={"amount": "50"},
                headers={**funa, **funa_pin, **_key()},
            )
            call(
                c,
                "fund-insufficient-balance-402",
                "POST",
                fund,
                body={"amount": "100000"},
                headers={**funa, **funa_pin, **_key()},
            )
            set_setting("card_monthly_funding_limit", "6000.00")
            call(
                c,
                "fund-monthly-limit-422",
                "POST",
                fund,
                body={"amount": "2000"},
                headers={**funa, **funa_pin, **_key()},
                note="card_monthly_funding_limit set to 6000.00 for this one call "
                "(default 200000.00); 5000.00 already added this month.",
            )
            set_setting("card_monthly_funding_limit", None)
            call(c, "get-card-after-fund", "GET", f"/cards/{card_id}", headers=funa)
            call(
                c,
                "unfund-completed-202",
                "POST",
                unfund,
                body={"amount": "2000"},
                headers={**funa, **_key()},
                note="No X-Pin-Token: moving money back to the balance needs no PIN.",
            )
            call(
                c,
                "unfund-more-than-card-holds-402",
                "POST",
                unfund,
                body={"amount": "10000"},
                headers={**funa, **_key()},
            )
            call(
                c,
                "transactions-after-fund-and-unfund",
                "GET",
                "/transactions?limit=3",
                headers=funa,
                note="Added to card and moved from card in the history.",
            )
            ada, ada_pin = login(c, "ada")
            call(
                c,
                "fund-other-users-card-404",
                "POST",
                fund,
                body={"amount": "1000"},
                headers={**ada, **ada_pin, **_key()},
            )
            hadiza, hadiza_pin = login(c, "hadiza")
            h_card = make_card(c, hadiza, hadiza_pin)
            large_amount_check("hadiza", "2000.00")
            call(
                c,
                "fund-step-up-428",
                "POST",
                f"/cards/{h_card}/fund",
                body={"amount": "2500"},
                headers={**hadiza, **hadiza_pin, **_key()},
                note="The user's own Large amount check (N18) is on at 2000.00. The app runs "
                "the face check with step_up_id, then resends the same request with "
                "X-Step-Up-Token and the same Idempotency-Key.",
            )
        finally:
            stop_server(server)

        # F (C4): Anchor answers PENDING; cardTransfer.completed settles it.
        server = start_server("transfer_pending")
        try:
            gozie, gozie_pin = login(c, "gozie")
            card_id = make_card(c, gozie, gozie_pin)
            call(
                c,
                "fund-pending-202",
                "POST",
                f"/cards/{card_id}/fund",
                body={"amount": "3000"},
                headers={**gozie, **gozie_pin, **_key()},
                note="Fake hook: Anchor answers PENDING. Nothing has left the balance yet; "
                "other payments already cannot use the 3000.00 (GET /wallet below does not "
                "show that part as set aside).",
            )
            call(c, "get-card-while-fund-pending", "GET", f"/cards/{card_id}", headers=gozie)
            call(c, "wallet-while-fund-pending", "GET", "/wallet", headers=gozie)
            raw = json.dumps(
                {
                    "data": {
                        "id": f"capture-evt-{uuid4().hex[:8]}",
                        "type": "cardTransfer.completed",
                        "attributes": {"createdAt": "2026-12-10T10:00:00Z"},
                        "relationships": {
                            "cardTransfer": {
                                "data": {"id": anchor_transfer_id(card_id), "type": "CardTransfer"}
                            }
                        },
                    }
                }
            ).encode()
            call(
                c,
                "webhook-card-transfer-completed",
                "POST",
                "/webhooks/anchor",
                raw=raw,
                headers=_signed(raw),
                note="Body shaped like Anchor's documented event (JSON:API pointer); the "
                "relationship name is not documented (question A6). The handler confirms "
                "with a GET; the fake then reports COMPLETED.",
            )
            call(c, "get-card-after-transfer-completed", "GET", f"/cards/{card_id}", headers=gozie)
        finally:
            stop_server(server)

        # G (C4): Anchor fails the transfer.
        server = start_server("transfer_failed")
        try:
            # The fake lives in the server process: a card from an earlier phase
            # is unknown to this one, so this phase makes its own.
            ife, ife_pin = login(c, "ife")
            f_card = make_card(c, ife, ife_pin)
            call(
                c,
                "fund-failed-422",
                "POST",
                f"/cards/{f_card}/fund",
                body={"amount": "1000"},
                headers={**ife, **ife_pin, **_key()},
                note="Fake hook: Anchor answers FAILED. Nothing left the balance.",
            )
            call(c, "transactions-after-failed-fund", "GET", "/transactions?limit=1", headers=ife)
        finally:
            stop_server(server)

        # H (C4): the flag goes off after a card exists. Reading and moving money
        # back stay open to a holder; a user with no card sees none and cannot
        # create one; adding money is refused.
        server = start_server("ok")
        try:
            jide, jide_pin = login(c, "jide")
            j_card = make_card(c, jide, jide_pin)
            r = c.post(
                f"{BASE}/cards/{j_card}/fund",
                json={"amount": "4000"},
                headers={**jide, **jide_pin, **_key()},
                timeout=TIMEOUT,
            )
            assert r.status_code == 202, r.text
            set_flag(False)
            call(c, "flag-off-get-holder", "GET", "/cards", headers=jide)
            call(c, "flag-off-get-card-by-id", "GET", f"/cards/{j_card}", headers=jide)
            call(
                c,
                "flag-off-unfund-202",
                "POST",
                f"/cards/{j_card}/unfund",
                body={"amount": "1500"},
                headers={**jide, **_key()},
                note="No PIN token, flag off: a holder can always move money back.",
            )
            call(
                c,
                "flag-off-fund-403",
                "POST",
                f"/cards/{j_card}/fund",
                body={"amount": "1000"},
                headers={**jide, **jide_pin, **_key()},
            )
            kemi, kemi_pin = login(c, "kemi")
            call(c, "flag-off-get-no-card", "GET", "/cards", headers=kemi)
            call(c, "flag-off-create-403", "POST", "/cards", headers={**kemi, **kemi_pin, **_key()})
        finally:
            stop_server(server)
            set_flag(True)

        # I (C5): card payments arrive by webhook; the list and the summary.
        server = start_server("payments")
        try:
            lola, lola_pin = login(c, "lola")
            l_card = make_card(c, lola, lola_pin)
            r = c.post(
                f"{BASE}/cards/{l_card}/fund",
                json={"amount": "10000"},
                headers={**lola, **lola_pin, **_key()},
                timeout=TIMEOUT,
            )
            assert r.status_code == 202, r.text
            payments = [
                ("cardPayment.authorized", _scripted_payment(1, 150000, "AUTHORIZED")),
                ("cardPayment.settled", _scripted_payment(2, 200000, "SETTLED")),
                ("cardPayment.declined", _scripted_payment(3, 900000, "DECLINED")),
                ("cardPayment.refunded", _scripted_payment(4, 100000, "REFUNDED")),
            ]
            for n, (event, pid) in enumerate(payments):
                raw = json.dumps(
                    {
                        "data": {
                            "id": f"capture-evt-{uuid4().hex[:8]}",
                            "type": event,
                            "attributes": {"createdAt": "2026-12-10T10:00:00Z"},
                            "relationships": {
                                "cardPayment": {"data": {"id": pid, "type": "CardPayment"}}
                            },
                        }
                    }
                ).encode()
                if n == 0:
                    call(
                        c,
                        "webhook-card-payment-authorized",
                        "POST",
                        "/webhooks/anchor",
                        raw=raw,
                        headers=_signed(raw),
                        note="Body shaped like Anchor's documented event (JSON:API pointer); "
                        "the relationship name is not documented (question A6). The handler "
                        "confirms with GET /card-payments/:id before storing anything.",
                    )
                else:
                    r = c.post(
                        f"{BASE}/webhooks/anchor",
                        content=raw,
                        headers=_signed(raw),
                        timeout=TIMEOUT,
                    )
                    assert r.status_code == 200, r.text
            r = call(
                c, "payments-first-page", "GET", f"/cards/{l_card}/payments?limit=3", headers=lola
            )
            cursor = r.json()["data"]["next_cursor"]
            call(
                c,
                "payments-next-page",
                "GET",
                f"/cards/{l_card}/payments?limit=3&cursor={cursor}",
                headers=lola,
            )
            call(
                c,
                "payments-bad-cursor-422",
                "GET",
                f"/cards/{l_card}/payments?cursor=nope",
                headers=lola,
            )
            call(c, "get-card-after-payments", "GET", f"/cards/{l_card}", headers=lola)
            kemi, _ = login(c, "kemi")
            call(
                c, "payments-other-users-card-404", "GET", f"/cards/{l_card}/payments", headers=kemi
            )
        finally:
            stop_server(server)

        # J (C6): freeze, unfreeze, close; a compliance freeze; account deletion.
        server = start_server("close")
        try:
            musa, musa_pin = login(c, "musa")
            m_card = make_card(c, musa, musa_pin)
            r = c.post(
                f"{BASE}/cards/{m_card}/fund",
                json={"amount": "3000"},
                headers={**musa, **musa_pin, **_key()},
                timeout=TIMEOUT,
            )
            assert r.status_code == 202, r.text
            call(
                c,
                "freeze-by-user",
                "POST",
                f"/cards/{m_card}/freeze",
                headers=musa,
                note="No PIN token: stopping a card is one tap.",
            )
            call(
                c,
                "fund-frozen-card-409",
                "POST",
                f"/cards/{m_card}/fund",
                body={"amount": "1000"},
                headers={**musa, **musa_pin, **_key()},
            )
            call(c, "freeze-again-idempotent", "POST", f"/cards/{m_card}/freeze", headers=musa)
            call(c, "unfreeze-without-pin-401", "POST", f"/cards/{m_card}/unfreeze", headers=musa)
            call(
                c,
                "unfreeze-by-user",
                "POST",
                f"/cards/{m_card}/unfreeze",
                headers={**musa, **musa_pin},
            )
            call(
                c,
                "close-card-202",
                "DELETE",
                f"/cards/{m_card}",
                headers={**musa, **musa_pin},
                note="The close step runs in the background (Celery on staging; in this "
                "harness the same step code runs inside the server process).",
            )
            call(c, "freeze-closing-card-409", "POST", f"/cards/{m_card}/freeze", headers=musa)
            time.sleep(2)
            call(
                c,
                "get-card-after-close",
                "GET",
                f"/cards/{m_card}",
                headers=musa,
                note="The ₦3,000 on the card came back to the balance, then the card was "
                "cancelled at the fake Anchor.",
            )
            call(c, "get-cards-after-close", "GET", "/cards", headers=musa)

            nneka, nneka_pin = login(c, "nneka")
            n_card = make_card(c, nneka, nneka_pin)
            compliance_freeze(n_card)
            note = (
                "Compliance freeze placed directly in the scratch DB (access state "
                "restricted, card compliance_frozen_at set): the converge runs in Celery, "
                "which this harness does not run; tests/services/test_card_freeze.py proves it."
            )
            call(
                c, "compliance-frozen-get-card", "GET", f"/cards/{n_card}", headers=nneka, note=note
            )
            call(
                c,
                "compliance-frozen-unfreeze-423",
                "POST",
                f"/cards/{n_card}/unfreeze",
                headers={**nneka, **nneka_pin},
                note=note,
            )
            call(
                c,
                "compliance-frozen-freeze-423",
                "POST",
                f"/cards/{n_card}/freeze",
                headers=nneka,
                note=note,
            )
            call(
                c,
                "compliance-frozen-close-423",
                "DELETE",
                f"/cards/{n_card}",
                headers={**nneka, **nneka_pin},
                note=note,
            )
            call(c, "compliance-frozen-get-cards", "GET", "/cards", headers=nneka, note=note)

            oke, oke_pin = login(c, "oke")
            o_card = make_card(c, oke, oke_pin)
            r = c.post(
                f"{BASE}/cards/{o_card}/fund",
                json={"amount": "1000"},
                headers={**oke, **oke_pin, **_key()},
                timeout=TIMEOUT,
            )
            assert r.status_code == 202, r.text
            call(
                c,
                "delete-account-card-not-empty-409",
                "DELETE",
                "/users/me",
                headers=oke,
                note="Balance ₦0 after the ₦1,000 fee and a ₦1,000 top up; the card holds ₦1,000.",
            )
            pemi, pemi_pin = login(c, "pemi")
            make_card(c, pemi, pemi_pin)
            call(
                c,
                "delete-account-empty-card-204",
                "DELETE",
                "/users/me",
                headers=pemi,
                note="Balance ₦0 after the ₦1,000 fee, card empty: the account deletion "
                "starts closing the card in the same commit.",
            )
        finally:
            stop_server(server)

        # K (C7): a reveal token for the card details.
        server = start_server("reveal")
        try:
            remi, remi_pin = login(c, "remi")
            r_card = make_card(c, remi, remi_pin)
            fresh = _fresh_pin(c, remi)
            call(
                c,
                "reveal-200",
                "POST",
                f"/cards/{r_card}/reveal",
                headers={**remi, **fresh},
                note="The reveal token is a placeholder here (the fake client mints a random "
                "string; Anchor's is a JWT).",
            )
            call(
                c,
                "reveal-same-pin-token-401",
                "POST",
                f"/cards/{r_card}/reveal",
                headers={**remi, **fresh},
            )
            call(c, "reveal-without-pin-401", "POST", f"/cards/{r_card}/reveal", headers=remi)
            c.post(f"{BASE}/cards/{r_card}/freeze", headers=remi, timeout=TIMEOUT)
            call(
                c,
                "reveal-frozen-card-409",
                "POST",
                f"/cards/{r_card}/reveal",
                headers={**remi, **_fresh_pin(c, remi)},
            )
            kemi, kemi_pin = login(c, "kemi")
            call(
                c,
                "reveal-other-users-card-404",
                "POST",
                f"/cards/{r_card}/reveal",
                headers={**kemi, **_fresh_pin(c, kemi)},
            )
        finally:
            stop_server(server)

        # L (C8): report a payment; admin hold, admin unfund and reports.
        reset_rate_limits()
        server = start_server("admin")
        try:
            sade, sade_pin = login(c, "sade")
            s_card = make_card(c, sade, sade_pin)
            fund = c.post(
                f"{BASE}/cards/{s_card}/fund",
                headers={**sade, **sade_pin, **_key()},
                json={"amount": "3000.00"},
                timeout=TIMEOUT,
            )
            assert fund.status_code == 202, fund.text
            pay1 = add_payment(s_card, "2500.00", "NETFLIX.COM")
            pay2 = add_payment(s_card, "1200.00", "SPOTIFY")
            note = "The payment row was inserted into the scratch DB (see phase H for the webhook)."
            call(
                c,
                "report-not-recognised-201",
                "POST",
                f"/cards/{s_card}/payments/{pay1}/report",
                headers=sade,
                body={"reason": "not_recognised", "note": "I did not make this payment"},
                note=note,
            )
            call(
                c,
                "report-same-payment-409",
                "POST",
                f"/cards/{s_card}/payments/{pay1}/report",
                headers=sade,
                body={"reason": "other"},
            )
            call(
                c,
                "report-wrong-amount-201",
                "POST",
                f"/cards/{s_card}/payments/{pay2}/report",
                headers=sade,
                body={"reason": "wrong_amount"},
                note=note + " The card was already frozen by the first report.",
            )
            call(
                c,
                "report-unknown-payment-404",
                "POST",
                f"/cards/{s_card}/payments/00000000-0000-0000-0000-000000000000/report",
                headers=sade,
                body={"reason": "other"},
            )
            kemi, _ = login(c, "kemi")
            call(
                c,
                "report-other-users-card-404",
                "POST",
                f"/cards/{s_card}/payments/{pay2}/report",
                headers=kemi,
                body={"reason": "other"},
            )
            # The console (admin routes; session made directly, see admin_session).
            support = admin_session("support")
            compliance = admin_session("compliance")
            checker = admin_session("compliance2")
            sade_id = _user_id("sade")
            adm = "/api/v1"
            call(
                c,
                "admin-compliance-freeze-200",
                "POST",
                f"/admin/cards/{s_card}/compliance-freeze",
                headers=compliance,
                body={"reason": "Possible mule pattern, under review"},
                prefix=adm,
            )
            call(
                c,
                "admin-compliance-freeze-again-409",
                "POST",
                f"/admin/cards/{s_card}/compliance-freeze",
                headers=compliance,
                body={"reason": "again"},
                prefix=adm,
            )
            call(
                c,
                "admin-user-cards-support-200",
                "GET",
                f"/admin/users/{sade_id}/cards",
                headers=support,
                prefix=adm,
                note="Support sees that the card is held, never why (compliance is null).",
            )
            call(
                c,
                "admin-user-cards-compliance-200",
                "GET",
                f"/admin/users/{sade_id}/cards",
                headers=compliance,
                prefix=adm,
            )
            call(
                c,
                "card-held-by-admin-get",
                "GET",
                f"/cards/{s_card}",
                headers=sade,
                note="The app's view of a card an admin holds: the same neutral unavailable.",
            )
            call(
                c,
                "admin-compliance-unfreeze-support-403",
                "POST",
                f"/admin/cards/{s_card}/compliance-unfreeze",
                headers=support,
                body={"reason": "cleared"},
                prefix=adm,
            )
            unfund = call(
                c,
                "admin-unfund-202",
                "POST",
                f"/admin/cards/{s_card}/unfund",
                headers=compliance,
                body={"reason": "Return the card money to the balance"},
                prefix=adm,
            )
            approval_id = unfund.json()["data"]["approval"]["id"]
            call(
                c,
                "admin-unfund-self-approve-403",
                "POST",
                f"/admin/approvals/{approval_id}/approve",
                headers=compliance,
                body={},
                prefix=adm,
            )
            call(
                c,
                "admin-unfund-approve-200",
                "POST",
                f"/admin/approvals/{approval_id}/approve",
                headers=checker,
                body={"reason": "Checked the case"},
                prefix=adm,
                note="The money moves right after (in this server, as the worker would).",
            )
            time.sleep(2)
            call(
                c,
                "card-after-admin-unfund-get",
                "GET",
                f"/cards/{s_card}",
                headers=sade,
                note="The ₦3,000 on the card is back in the balance.",
            )
            call(c, "transactions-after-admin-unfund", "GET", "/transactions", headers=sade)
            reports = call(
                c,
                "admin-card-payment-reports-200",
                "GET",
                "/admin/card-payment-reports?status=open",
                headers=support,
                prefix=adm,
            )
            report_id = reports.json()["data"]["items"][0]["id"]
            call(
                c,
                "admin-report-resolve-no-note-422",
                "PATCH",
                f"/admin/card-payment-reports/{report_id}",
                headers=support,
                body={"status": "resolved"},
                prefix=adm,
            )
            call(
                c,
                "admin-report-resolve-200",
                "PATCH",
                f"/admin/card-payment-reports/{report_id}",
                headers=support,
                body={"status": "resolved", "resolution_note": "Merchant refunded the payment"},
                prefix=adm,
            )
            call(
                c,
                "admin-compliance-unfreeze-200",
                "POST",
                f"/admin/cards/{s_card}/compliance-unfreeze",
                headers=compliance,
                body={"reason": "Review closed"},
                prefix=adm,
                note="The user's own freeze from the not_recognised report stays.",
            )
        finally:
            stop_server(server)
    print(f"wrote {_counter} captures to {OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--serve":
        serve(sys.argv[2])
    else:
        main()
