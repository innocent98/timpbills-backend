"""Dev tool: capture real HTTP request/response pairs for the betting endpoints.

Runs the app locally (uvicorn) against a SCRATCH Postgres + Redis with the FAKE
Sogo client (FORCE_FAKE_PROVIDERS). It never talks to Sogo, sandbox or live (no
Sogo keys exist). Phases: A flag off, B flag on (verify, fund, webhook completed, failed and
refunded, limits). Bodies are written to ``docs/captures/betting/NN-name.json``.

    DATABASE_URL=postgresql://test_user:test_password@localhost:55433/timpbills_betting_capture \\
    REDIS_URL=redis://localhost:56380/7 SECRET_KEY=capture-secret \\
    ENVIRONMENT=development FORCE_FAKE_PROVIDERS=true \\
    poetry run python scripts/capture_betting.py

The scratch DB must already be migrated (``alembic upgrade head``). The script
seeds a fake verified user directly through the app's own models.

Redaction: Authorization and X-Pin-Token values, JWTs, PINs, the webhook
signature, the betting account id (placeholder) and seeded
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

OUT = ROOT / "docs" / "captures" / "betting"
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
            ("12345678", "ACCT-PLACEHOLDER-8"),
            ("87654321", "ACCT-PLACEHOLDER-9"),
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
            "scripts/capture_betting.py. Not a Sogo sandbox or live capture. "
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
        "BILL_BETTING_ENABLED": "true" if flag_on else "false",
        "SOGO_WEBHOOK_SECRET": WEBHOOK_SECRET,
        **extra_env,
    }
    log = open(os.environ.get("CAPTURE_API_LOG", "/tmp/betting-api.log"), "ab")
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


ACCT = "12345678"
ACCT_PLACEHOLDER = "ACCT-PLACEHOLDER-8"


def phase_off() -> None:
    server = start_server(flag_on=False)
    try:
        with httpx.Client() as c:
            bearer, _ = login(c)
            call(c, "off-services", "GET", "/bills/services", headers=bearer)
            call(c, "off-providers", "GET", "/bills/betting/providers", headers=bearer)
    finally:
        stop_server(server)


def phase_on() -> None:
    server = start_server(flag_on=True, BETTING_MIN_ACCOUNT_AGE_HOURS="0")
    try:
        with httpx.Client() as c:
            bearer, pin = login(c)
            hdr = lambda key: {**bearer, **pin, "Idempotency-Key": key}  # noqa: E731
            bt = "/bills/betting"
            call(c, "on-services", "GET", "/bills/services", headers=bearer)
            call(c, "providers", "GET", f"{bt}/providers", headers=bearer)
            call(c, "config", "GET", f"{bt}/config", headers=bearer)
            call(c, "recent-empty", "GET", f"{bt}/recent", headers=bearer)
            call(
                c,
                "profile-dob-locked-409",
                "PATCH",
                "/auth/me",
                body={"date_of_birth": "2001-02-03"},
                headers=bearer,
                note="The seeded user is KYC verified, so the date of birth cannot change.",
            )
            call(
                c,
                "verify-unknown-provider-400",
                "POST",
                f"{bt}/verify",
                body={"provider": "msport", "account_id": ACCT},
                headers=bearer,
            )
            call(
                c,
                "verify-bad-shape-422",
                "POST",
                f"{bt}/verify",
                body={"provider": "bet9ja", "account_id": "12 34"},
                headers=bearer,
            )
            call(
                c,
                "verify-account-not-found-422",
                "POST",
                f"{bt}/verify",
                body={"provider": "bet9ja", "account_id": "55550000"},
                headers=bearer,
                note="The fake Sogo client answers 422 for an id ending 0000, as Sogo's sandbox does.",
            )
            body = {
                "provider": "bet9ja",
                "account_id": ACCT,
                "amount": "1000",
                "expected_amount": "1000",
            }
            call(
                c,
                "purchase-not-verified-409",
                "POST",
                bt,
                body=body,
                headers=hdr("capture-bet-0000"),
            )
            call(
                c,
                "verify-ok",
                "POST",
                f"{bt}/verify",
                body={"provider": "bet9ja", "account_id": ACCT},
                headers=bearer,
            )
            r = call(
                c, "purchase-processing", "POST", bt, body=body, headers=hdr("capture-bet-0001")
            )
            ref1 = r.json()["data"]["reference"]
            call(
                c,
                "purchase-replay",
                "POST",
                bt,
                body=body,
                headers=hdr("capture-bet-0001"),
                note="Same Idempotency-Key and body as the purchase above.",
            )
            call(
                c,
                "purchase-idempotency-conflict-409",
                "POST",
                bt,
                body={**body, "amount": "2000", "expected_amount": "2000"},
                headers=hdr("capture-bet-0001"),
                note="Same key, different body.",
            )
            call(
                c,
                "purchase-total-changed-409",
                "POST",
                bt,
                body={**body, "expected_amount": "900"},
                headers=hdr("capture-bet-0002"),
            )
            call(
                c,
                "purchase-missing-pin-token-401",
                "POST",
                bt,
                body=body,
                headers={**bearer, "Idempotency-Key": "capture-bet-0003"},
            )
            call(
                c,
                "purchase-below-min-422",
                "POST",
                bt,
                body={**body, "amount": "50", "expected_amount": "50"},
                headers=hdr("capture-bet-0004"),
            )
            call(
                c,
                "purchase-above-max-422",
                "POST",
                bt,
                body={**body, "amount": "50001", "expected_amount": "50001"},
                headers=hdr("capture-bet-0005"),
            )
            call(
                c,
                "purchase-fractional-422",
                "POST",
                bt,
                body={**body, "amount": "1000.50", "expected_amount": "1000.50"},
                headers=hdr("capture-bet-0006"),
            )
            call(c, "recent", "GET", f"{bt}/recent", headers=bearer)
            r = call(c, "transaction-processing", "GET", f"/transactions/{ref1}", headers=bearer)
            meta1 = r.json()["data"]["meta"]

            wh = "/webhooks/sogo"
            raw = _event("evt_bet_0001", "transaction.completed", meta1, "completed")
            call(
                c,
                "webhook-bad-signature-401",
                "POST",
                wh,
                raw=raw,
                headers=_sign(raw, secret="wrong"),
            )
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
            call(c, "webhook-completed-duplicate", "POST", wh, raw=raw, headers=_sign(raw))
            call(c, "transaction-success", "GET", f"/transactions/{ref1}", headers=bearer)

            # A second funding that Sogo then fails: money comes back.
            call(
                c,
                "verify-second",
                "POST",
                f"{bt}/verify",
                body={"provider": "betway", "account_id": "87654321"},
                headers=bearer,
            )
            r = call(
                c,
                "purchase-second-processing",
                "POST",
                bt,
                body={
                    "provider": "betway",
                    "account_id": "87654321",
                    "amount": "500",
                    "expected_amount": "500",
                },
                headers=hdr("capture-bet-0007"),
            )
            ref2 = r.json()["data"]["reference"]
            meta2 = c.get(f"{BASE}/transactions/{ref2}", headers=bearer, timeout=20).json()["data"][
                "meta"
            ]
            raw2 = _event("evt_bet_0002", "transaction.failed", meta2, "failed")
            call(c, "webhook-failed-refunds", "POST", wh, raw=raw2, headers=_sign(raw2))
            call(c, "transaction-failed", "GET", f"/transactions/{ref2}", headers=bearer)
            call(c, "wallet-after", "GET", "/wallet", headers=bearer)
    finally:
        stop_server(server)


def main() -> None:
    seed()
    phase_off()
    phase_on()


if __name__ == "__main__":
    main()
