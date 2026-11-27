"""Dev tool: capture real HTTP request/response pairs for the gift card endpoints.

Runs the app locally (uvicorn) against a SCRATCH Postgres + Redis with the FAKE
Sogo client (FORCE_FAKE_PROVIDERS). It never talks to Sogo, sandbox or live (no
Sogo keys exist). Phases: A flag off, B flag on (main journey, Sogo webhook
signed with a scratch secret), C/D/E velocity limits (daily count, account age,
per-tx). Bodies are written to ``docs/captures/gift-cards/NN-name.json``.

    DATABASE_URL=postgresql://test_user:test_password@localhost:55433/timpbills_giftcards_capture \\
    REDIS_URL=redis://localhost:56380/7 SECRET_KEY=capture-secret \\
    ENVIRONMENT=development FORCE_FAKE_PROVIDERS=true \\
    poetry run python scripts/capture_gift_cards.py

The scratch DB must already be migrated (``alembic upgrade head``). The script
seeds a fake verified user directly through the app's own models.

Redaction: Authorization and X-Pin-Token values, JWTs, PINs, the webhook
signature, every gift card item field (value, serial, pin, url) and seeded
identity data are replaced by placeholders.
"""

from __future__ import annotations

import hashlib
import hmac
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

OUT = ROOT / "docs" / "captures" / "gift-cards"
PORT = int(os.environ.get("SIM_PORT", "8014"))
TIMEOUT = 20
BASE = f"http://127.0.0.1:{PORT}/api/v1"
PHONE, PASSWORD, PIN = "+2348000000001", "Test1234!", "1357"
EMAIL, NAME = "capture-user@example.invalid", "Capture Tester"
WEBHOOK_SECRET = "capture-scratch-sogo-webhook-secret"

_JWT = re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+")
_counter = 0
_user_id = ""
_GC_ITEM_PLACEHOLDERS = {
    "value": "PLACEHOLDER-GIFTCARD-CODE-0001",
    "serial": "PLACEHOLDER-GIFTCARD-SERIAL-0001",
    "pin": "PLACEHOLDER-GIFTCARD-PIN-0001",
    "url": "PLACEHOLDER-GIFTCARD-URL-0001",
}


def _redact(obj, key: str = ""):
    if isinstance(obj, dict):
        # gift card delivered_items entries: {"kind", "value", "serial", "pin", "url", ...}
        if obj.get("kind") == "gift_card":
            red = {k: _redact(v, k) for k, v in obj.items()}
            for field, ph in _GC_ITEM_PLACEHOLDERS.items():
                if isinstance(obj.get(field), str):
                    red[field] = ph
            return red
        return {k: _redact(v, k) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(v, key) for v in obj]
    if isinstance(obj, str):
        if key == "pin":
            return "PLACEHOLDER-PIN-0001"
        if key == "X-Pin-Token":
            return "PLACEHOLDER-PIN-TOKEN"
        if key == "X-Sogo-Signature-256":
            return "sha256=PLACEHOLDER-HMAC-HEX"
        if key == "Authorization":
            return "Bearer PLACEHOLDER-ACCESS-TOKEN"
        s = _JWT.sub("PLACEHOLDER-JWT", obj)
        for real, fake in (
            (PHONE, "+2340000000000"),
            (EMAIL, "user@example.com"),
            (NAME, "Test User"),
            (_user_id, "00000000-0000-0000-0000-000000000000"),
        ):
            if real:
                s = s.replace(real, fake)
        return s
    return obj


def call(
    client: httpx.Client,
    name: str,
    method: str,
    path: str,
    *,
    body=None,
    raw: bytes | None = None,
    headers: dict | None = None,
    note: str = "",
    prefix: str = "/api/v1",
) -> httpx.Response:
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
    cap = {
        "_note": (
            "Captured from the running app (local uvicorn, scratch DB, FAKE Sogo client) by "
            "scripts/capture_gift_cards.py. Not a Sogo sandbox or live capture. "
            "Tokens, PINs, signatures, gift card codes and seeded identity data are "
            "replaced by placeholders. " + note
        ).strip(),
        "request": {
            "method": method,
            "path": (prefix + path) if prefix != "/api/v1" else path,
            "headers": _redact(headers),
            "body": _redact(body),
        },
        "response": {"status": resp.status_code, "body": _redact(resp_body)},
    }
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{_counter:02d}-{name}.json").write_text(json.dumps(cap, indent=2) + "\n")
    print(f"{_counter:02d} {name}: {method} {path} -> {resp.status_code}")
    return resp


def seed() -> None:
    """Create the fake verified, PIN-set, funded user in the scratch DB."""
    from app.core.security import hash_password, hash_pin
    from app.db.models.user import KycLevel, User
    from app.db.session import SessionLocal
    from app.services.wallet_service import WalletService

    db = SessionLocal()
    try:
        user = db.query(User).filter(User.phone == PHONE).one_or_none()
        if user is None:
            user = User(
                phone=PHONE,
                email=EMAIL,
                full_name=NAME,
                password_hash=hash_password(PASSWORD),
                pin_hash=hash_pin(PIN),
                kyc_level=KycLevel.tier_3,
                is_phone_verified=True,
                email_verified=True,
                is_active=True,
            )
            db.add(user)
            db.commit()
            db.refresh(user)
        w = WalletService(db=db)
        if w.balance(user_id=user.id) < Decimal("200000"):
            w.credit(user_id=user.id, amount=Decimal("300000.00"))
            db.commit()
    finally:
        db.close()


def start_server(flag_on: bool, **extra_env: str) -> subprocess.Popen:
    env = {
        **os.environ,
        "BILL_GIFT_CARDS_ENABLED": "true" if flag_on else "false",
        "SOGO_WEBHOOK_SECRET": WEBHOOK_SECRET,
        **extra_env,
    }
    log = open(os.environ.get("CAPTURE_API_LOG", "/tmp/gift-cards-api.log"), "ab")
    server = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(PORT),
        ],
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


def login(client: httpx.Client) -> tuple[dict, dict]:
    global _user_id
    r = client.post(f"{BASE}/auth/login", json={"phone": PHONE, "password": PASSWORD}, timeout=20)
    r.raise_for_status()
    bearer = {"Authorization": f"Bearer {r.json()['data']['tokens']['access_token']}"}
    _user_id = client.get(f"{BASE}/auth/me", headers=bearer, timeout=20).json()["data"]["user_id"]
    pv = client.post(f"{BASE}/auth/pin/verify", json={"pin": PIN}, headers=bearer, timeout=20)
    pv.raise_for_status()
    return bearer, {"X-Pin-Token": pv.json()["data"]["pin_token"]}


def _sign(raw: bytes, secret: str = WEBHOOK_SECRET) -> dict:
    digest = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return {"X-Sogo-Signature-256": f"sha256={digest}"}


def _event(event_id: str, event: str, tx_meta: dict, status: str) -> bytes:
    """A body shaped like Sogo's documented transaction event."""
    payload = {
        "id": event_id,
        "event": event,
        "created_at": "2026-11-27T10:00:00Z",
        "data": {
            "object": "transaction",
            "id": 9001,
            "reference": tx_meta["sogo_reference"],
            "idempotency_key": tx_meta["sogo_idempotency_key"],
            "type": "gift_card_buy",
            "status": status,
        },
    }
    return json.dumps(payload, separators=(",", ":")).encode()


def phase_off() -> None:
    server = start_server(flag_on=False)
    try:
        with httpx.Client() as c:
            bearer, _ = login(c)
            call(c, "off-services", "GET", "/bills/services", headers=bearer)
            call(
                c, "off-countries-503", "GET", "/bills/gift-cards/countries", headers=bearer
            )
    finally:
        stop_server(server)


def phase_on() -> None:
    server = start_server(flag_on=True, GIFT_CARD_MIN_ACCOUNT_AGE_HOURS="0")
    try:
        with httpx.Client() as c:
            bearer, pin = login(c)
            hdr = lambda key: {**bearer, **pin, "Idempotency-Key": key}  # noqa: E731
            gc = "/bills/gift-cards"

            call(c, "on-services", "GET", "/bills/services", headers=bearer)
            call(c, "countries", "GET", f"{gc}/countries", headers=bearer)
            call(c, "products-us", "GET", f"{gc}/products?country_code=US", headers=bearer)
            call(
                c,
                "products-us-search-ama",
                "GET",
                f"{gc}/products?country_code=US&search=ama",
                headers=bearer,
            )

            q_fixed = {"product_id": 18270, "country_code": "US", "amount": "25", "quantity": 1}
            r = call(c, "quote-fixed", "POST", f"{gc}/quote", body=q_fixed, headers=bearer)
            total_25 = r.json()["data"]["total"]
            call(
                c,
                "quote-range",
                "POST",
                f"{gc}/quote",
                body={"product_id": 18271, "country_code": "US", "amount": "50", "quantity": 2},
                headers=bearer,
            )
            call(
                c,
                "quote-invalid-amount-422",
                "POST",
                f"{gc}/quote",
                body={**q_fixed, "amount": "30"},
                headers=bearer,
                note="30 is not one of the fixed denominations 10, 25, 50, 100.",
            )
            call(
                c,
                "quote-unknown-product-400",
                "POST",
                f"{gc}/quote",
                body={**q_fixed, "product_id": 999999},
                headers=bearer,
            )
            call(
                c,
                "quote-quantity-6-422",
                "POST",
                f"{gc}/quote",
                body={**q_fixed, "quantity": 6},
                headers=bearer,
                note="GIFT_CARD_MAX_QUANTITY is 5.",
            )

            # Purchase
            pbody = {**q_fixed, "expected_amount": total_25}
            r = call(
                c,
                "purchase-processing",
                "POST",
                gc,
                body=pbody,
                headers=hdr("capture-gc-0001"),
            )
            ref1 = r.json()["data"]["reference"]
            call(
                c,
                "purchase-replay",
                "POST",
                gc,
                body=pbody,
                headers=hdr("capture-gc-0001"),
                note="Same Idempotency-Key and body as the purchase above.",
            )
            call(
                c,
                "purchase-idempotency-conflict-409",
                "POST",
                gc,
                body={**pbody, "quantity": 2},
                headers=hdr("capture-gc-0001"),
                note="Same key, different body.",
            )
            call(
                c,
                "purchase-price-changed-409",
                "POST",
                gc,
                body={**pbody, "expected_amount": "1000.00"},
                headers=hdr("capture-gc-0002"),
            )
            call(
                c,
                "purchase-missing-pin-token-401",
                "POST",
                gc,
                body=pbody,
                headers={**bearer, "Idempotency-Key": "capture-gc-0003"},
            )
            call(
                c,
                "purchase-unknown-product-400",
                "POST",
                gc,
                body={**pbody, "product_id": 999999},
                headers=hdr("capture-gc-0004"),
            )
            call(
                c,
                "purchase-invalid-amount-422",
                "POST",
                gc,
                body={**pbody, "amount": "30"},
                headers=hdr("capture-gc-0005"),
            )
            r = call(
                c, "transaction-processing", "GET", f"/transactions/{ref1}", headers=bearer
            )
            meta1 = r.json()["data"]["meta"]

            # Sogo webhook (signed with the scratch secret)
            wh = "/webhooks/sogo"
            raw = _event("evt_capture_0001", "transaction.completed", meta1, "completed")
            call(
                c,
                "webhook-bad-signature-401",
                "POST",
                wh,
                raw=raw,
                headers=_sign(raw, secret="wrong-secret"),
            )
            call(c, "webhook-missing-signature-401", "POST", wh, raw=raw)
            ping = json.dumps({"id": "evt_ping_0001", "event": "ping"}).encode()
            call(c, "webhook-ping", "POST", wh, raw=ping, headers=_sign(ping))
            call(
                c,
                "webhook-completed",
                "POST",
                wh,
                raw=raw,
                headers=_sign(raw),
                note="Signed with a scratch SOGO_WEBHOOK_SECRET. The code fetch is enqueued to a "
                "Celery worker that is not running here, so codes_status stays pending.",
            )
            call(
                c,
                "webhook-completed-duplicate",
                "POST",
                wh,
                raw=raw,
                headers=_sign(raw),
                note="Same event id redelivered.",
            )
            r = call(
                c, "transaction-after-completed", "GET", f"/transactions/{ref1}", headers=bearer
            )
            unknown = _event(
                "evt_capture_0002",
                "transaction.completed",
                {"sogo_reference": "SBXGCUNKNOWN0", "sogo_idempotency_key": "gc-unknown"},
                "completed",
            )
            call(
                c,
                "webhook-unknown-reference",
                "POST",
                wh,
                raw=unknown,
                headers=_sign(unknown),
            )

            # Second purchase, then a failure webhook -> refund
            q10 = {"product_id": 18270, "country_code": "US", "amount": "10", "quantity": 1}
            total_10 = call(
                c, "quote-fixed-10", "POST", f"{gc}/quote", body=q10, headers=bearer
            ).json()["data"]["total"]
            r = call(
                c,
                "purchase-second-processing",
                "POST",
                gc,
                body={**q10, "expected_amount": total_10},
                headers=hdr("capture-gc-0006"),
            )
            ref2 = r.json()["data"]["reference"]
            meta2 = c.get(f"{BASE}/transactions/{ref2}", headers=bearer, timeout=20).json()[
                "data"
            ]["meta"]
            fail = _event("evt_capture_0003", "transaction.failed", meta2, "failed")
            call(c, "webhook-failed", "POST", wh, raw=fail, headers=_sign(fail))
            r = call(
                c, "transaction-after-failed", "GET", f"/transactions/{ref2}", headers=bearer
            )
            refund_ref = r.json()["data"]["meta"].get("refund_reference")
            if refund_ref:
                call(
                    c,
                    "transaction-refund-row",
                    "GET",
                    f"/transactions/{refund_ref}",
                    headers=bearer,
                )
            call(c, "transactions-list", "GET", "/transactions?limit=5", headers=bearer)
    finally:
        stop_server(server)


def phase_limit(name: str, label: str, note: str, **env: str) -> None:
    server = start_server(flag_on=True, **env)
    try:
        with httpx.Client() as c:
            bearer, pin = login(c)
            q = {"product_id": 18270, "country_code": "US", "amount": "10", "quantity": 1}
            total = c.post(
                f"{BASE}/bills/gift-cards/quote", json=q, headers=bearer, timeout=20
            ).json()["data"]["total"]
            call(
                c,
                name,
                "POST",
                "/bills/gift-cards",
                body={**q, "expected_amount": total},
                headers={**bearer, **pin, "Idempotency-Key": f"capture-gc-{label}"},
                note=note,
            )
    finally:
        stop_server(server)


if __name__ == "__main__":
    seed()
    phase_off()
    phase_on()
    phase_limit(
        "limit-daily-count-422",
        "limit-count",
        "Server started with GIFT_CARD_DAILY_MAX_COUNT=1; the user already has gift card "
        "purchases from the main journey.",
        GIFT_CARD_MIN_ACCOUNT_AGE_HOURS="0",
        GIFT_CARD_DAILY_MAX_COUNT="1",
    )
    phase_limit(
        "limit-account-age-422",
        "limit-age",
        "Default GIFT_CARD_MIN_ACCOUNT_AGE_HOURS (24); the scratch user was created minutes ago.",
    )
    phase_limit(
        "limit-per-tx-422",
        "limit-pertx",
        "Server started with GIFT_CARD_MAX_PER_TX_NGN=1000.",
        GIFT_CARD_MIN_ACCOUNT_AGE_HOURS="0",
        GIFT_CARD_MAX_PER_TX_NGN="1000",
    )
