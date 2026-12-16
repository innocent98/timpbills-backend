"""Dev tool: capture real HTTP request/response pairs for the ePIN endpoints.

Runs the app locally (uvicorn) against a SCRATCH Postgres + Redis with the FAKE
Sogo client (FORCE_FAKE_PROVIDERS). It never talks to Sogo, sandbox or live (no
Sogo keys exist). Phases: A flag off, B flag on (catalogue, buy, webhook completed and failed,
limits, pack image endpoint). Bodies are written to ``docs/captures/epin/NN-name.json``.

    DATABASE_URL=postgresql://test_user:test_password@localhost:55434/timpbills_epin_capture \\
    REDIS_URL=redis://localhost:56381/7 SECRET_KEY=capture-secret \\
    ENVIRONMENT=development FORCE_FAKE_PROVIDERS=true \\
    poetry run python scripts/capture_epin.py

The scratch DB must already be migrated (``alembic upgrade head``). The script
seeds a fake verified user directly through the app's own models.

Redaction: Authorization and X-Pin-Token values, JWTs, PINs, the webhook
signature, and seeded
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
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

OUT = ROOT / "docs" / "captures" / "epin"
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
    if resp.headers.get("content-type", "").startswith("image/"):
        import hashlib as _h

        resp_body = {
            "_binary": True,
            "content_type": resp.headers.get("content-type"),
            "bytes": len(resp.content),
            "sha256": _h.sha256(resp.content).hexdigest(),
            "cache_control": resp.headers.get("cache-control"),
            "x_content_type_options": resp.headers.get("x-content-type-options"),
            "content_disposition": resp.headers.get("content-disposition"),
        }
    else:
        try:
            resp_body = resp.json()
        except ValueError:
            resp_body = resp.text
    cap = {
        "_note": (
            "Captured from the running app (local uvicorn, scratch DB, FAKE Sogo client) by "
            "scripts/capture_epin.py. Not a Sogo sandbox or live capture. "
            "Tokens, PINs, signatures, pack images and seeded identity data are "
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
                date_of_birth=date(1990, 1, 1),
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
        "BILL_EPIN_ENABLED": "true" if flag_on else "false",
        "SOGO_WEBHOOK_SECRET": WEBHOOK_SECRET,
        **extra_env,
    }
    log = open(os.environ.get("CAPTURE_API_LOG", "/tmp/epin-api.log"), "ab")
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
            "type": "bill_payment",
            "status": status,
        },
    }
    return json.dumps(payload, separators=(",", ":")).encode()


PHASE_NOTE = (
    "The fake Sogo client returns a 1x1 placeholder WebP and sells packs from a fixed "
    "stock table (9mobile 1000 is out of stock)."
)


def phase_off() -> None:
    server = start_server(flag_on=False, BILL_WAEC_ENABLED="false")
    try:
        with httpx.Client() as c:
            bearer, _ = login(c)
            call(c, "off-services", "GET", "/bills/services", headers=bearer)
            call(c, "off-catalog", "GET", "/bills/epin/catalog", headers=bearer)
    finally:
        stop_server(server)


def phase_on() -> None:
    import base64

    keys = f"k1:{base64.b64encode(os.urandom(32)).decode()}"
    server = start_server(
        flag_on=True,
        BILL_WAEC_ENABLED="true",
        EPIN_MIN_ACCOUNT_AGE_HOURS="0",
        ITEM_ENCRYPTION_KEYS=keys,
        ITEM_ACTIVE_KEY_ID="k1",
    )
    try:
        with httpx.Client() as c:
            bearer, pin = login(c)
            hdr = lambda key: {**bearer, **pin, "Idempotency-Key": key}  # noqa: E731
            ep = "/bills/epin"
            call(c, "on-services", "GET", "/bills/services", headers=bearer)
            call(c, "catalog", "GET", f"{ep}/catalog", headers=bearer, note=PHASE_NOTE)
            body = {
                "tab": "airtime",
                "network": "mtn",
                "value": 500,
                "quantity": 2,
                "expected_amount": "10000",
            }
            call(
                c,
                "buy-missing-pin-token-401",
                "POST",
                ep,
                body=body,
                headers={**bearer, "Idempotency-Key": "capture-ep-0000"},
            )
            call(
                c,
                "buy-invalid-value-422",
                "POST",
                ep,
                body={**body, "value": 300},
                headers=hdr("capture-ep-0001"),
            )
            call(
                c,
                "buy-invalid-quantity-422",
                "POST",
                ep,
                body={**body, "quantity": 6, "expected_amount": "30000"},
                headers=hdr("capture-ep-0002"),
            )
            call(
                c,
                "buy-total-changed-409",
                "POST",
                ep,
                body={**body, "expected_amount": "9000"},
                headers=hdr("capture-ep-0003"),
            )
            call(
                c,
                "buy-out-of-stock-409",
                "POST",
                ep,
                body={
                    "tab": "airtime",
                    "network": "9mobile",
                    "value": 1000,
                    "quantity": 1,
                    "expected_amount": "10000",
                },
                headers=hdr("capture-ep-0004"),
            )
            call(
                c,
                "buy-over-order-limit-422",
                "POST",
                ep,
                body={
                    "tab": "airtime",
                    "network": "mtn",
                    "value": 1000,
                    "quantity": 3,
                    "expected_amount": "30000",
                },
                headers=hdr("capture-ep-0005"),
            )
            r = call(
                c,
                "buy-processing",
                "POST",
                ep,
                body=body,
                headers=hdr("capture-ep-0006"),
                note="Sogo returned the cards with the order: they are sealed already, "
                "but the response never carries card data.",
            )
            ref1 = r.json()["data"]["reference"]
            call(
                c,
                "buy-replay",
                "POST",
                ep,
                body=body,
                headers=hdr("capture-ep-0006"),
                note="Same Idempotency-Key and body as the buy above.",
            )
            call(
                c,
                "buy-idempotency-conflict-409",
                "POST",
                ep,
                body={**body, "quantity": 1, "expected_amount": "5000"},
                headers=hdr("capture-ep-0006"),
                note="Same key, different body.",
            )
            r = call(c, "transaction-processing", "GET", f"/transactions/{ref1}", headers=bearer)
            meta1 = r.json()["data"]["meta"]
            call(
                c,
                "image-before-success-404",
                "GET",
                f"{ep}/{ref1}/packs/0/image",
                headers=bearer,
                note="Cards exist but the order has not succeeded yet.",
            )

            wh = "/webhooks/sogo"
            raw = _event("evt_ep_0001", "transaction.completed", meta1, "completed")
            call(
                c,
                "webhook-completed",
                "POST",
                wh,
                raw=raw,
                headers=_sign(raw),
                note="Signed with a scratch SOGO_WEBHOOK_SECRET. Body shape taken from Sogo's "
                "OpenAPI, NOT a captured Sogo bills webhook.",
            )
            call(c, "transaction-success", "GET", f"/transactions/{ref1}", headers=bearer)
            call(c, "image-pack-0", "GET", f"{ep}/{ref1}/packs/0/image", headers=bearer)
            call(c, "image-pack-1", "GET", f"{ep}/{ref1}/packs/1/image", headers=bearer)
            call(c, "image-unknown-index-404", "GET", f"{ep}/{ref1}/packs/2/image", headers=bearer)
            call(
                c,
                "image-unknown-reference-404",
                "GET",
                f"{ep}/TMP-NOPE/packs/0/image",
                headers=bearer,
            )
            call(c, "image-no-auth-401", "GET", f"{ep}/{ref1}/packs/0/image")

            # A second order that Sogo then fails: money comes back.
            r = call(
                c,
                "buy-second-processing",
                "POST",
                ep,
                body={
                    "tab": "airtime",
                    "network": "glo",
                    "value": 100,
                    "quantity": 1,
                    "expected_amount": "1000",
                },
                headers=hdr("capture-ep-0007"),
            )
            ref2 = r.json()["data"]["reference"]
            meta2 = c.get(f"{BASE}/transactions/{ref2}", headers=bearer, timeout=20).json()["data"][
                "meta"
            ]
            raw2 = _event("evt_ep_0002", "transaction.failed", meta2, "failed")
            call(c, "webhook-failed-refunds", "POST", wh, raw=raw2, headers=_sign(raw2))
            call(c, "transaction-failed", "GET", f"/transactions/{ref2}", headers=bearer)

            # Exam tab: the existing WAEC purchase behind the same screen.
            call(
                c,
                "exam-buy",
                "POST",
                ep,
                body={
                    "tab": "exam",
                    "item_id": "waec:waecdirect",
                    "quantity": 2,
                    "expected_amount": "1800",
                },
                headers=hdr("capture-ep-0008"),
            )
            call(
                c,
                "exam-buy-jamb-400",
                "POST",
                ep,
                body={
                    "tab": "exam",
                    "item_id": "jamb:utme-mock",
                    "quantity": 1,
                    "expected_amount": "7700",
                },
                headers=hdr("capture-ep-0009"),
            )
            call(c, "wallet-after", "GET", "/wallet", headers=bearer)
    finally:
        stop_server(server)


def main() -> None:
    seed()
    phase_off()
    phase_on()


if __name__ == "__main__":
    main()
