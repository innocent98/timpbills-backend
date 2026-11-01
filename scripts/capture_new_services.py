"""Dev tool: capture real HTTP request/response pairs for the new VTPass services.

Runs the app locally (uvicorn) against a SCRATCH Postgres + Redis with the fake
provider (FORCE_FAKE_PROVIDERS). It never talks to VTPass, sandbox or live.
Phase A boots with every service flag off, phase B with all four on. Bodies are
written to ``docs/captures/new-services/NN-name.json``.

    DATABASE_URL=postgresql://test_user:test_password@localhost:55432/timpbills_newsvc_capture \\
    REDIS_URL=redis://localhost:56379/7 SECRET_KEY=capture-secret \\
    ENVIRONMENT=development FORCE_FAKE_PROVIDERS=true ADMIN_COOKIE_SECURE=false \\
    poetry run python scripts/capture_new_services.py

The scratch DB must already be migrated (``alembic upgrade head``). The script
seeds a fake verified user and an admin directly through the app's own models.

Redaction: Authorization and X-Pin-Token values, JWTs, PINs, delivered item
values and serials, and seeded identity data are replaced by placeholders.
"""

from __future__ import annotations

import asyncio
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

OUT = ROOT / "docs" / "captures" / "new-services"
PORT = int(os.environ.get("SIM_PORT", "8013"))
TIMEOUT = 20
BASE = f"http://127.0.0.1:{PORT}/api/v1"
PHONE, PASSWORD, PIN = "+2348000000001", "Test1234!", "1357"
EMAIL, NAME = "capture-user@example.invalid", "Capture Tester"
ADMIN_EMAIL, ADMIN_PASSWORD = "capture-admin@example.com", "capture-admin-pass-1"
FLAGS = (
    "BILL_SHOWMAX_ENABLED",
    "BILL_WAEC_ENABLED",
    "BILL_JAMB_ENABLED",
    "BILL_INTL_AIRTIME_ENABLED",
)

_JWT = re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+")
_counter = 0
_user_id = ""
_ids: dict[str, str] = {}


def _redact(obj, key: str = ""):
    if isinstance(obj, dict):
        # delivered_items entries: {"kind", "value", "serial"}
        if "kind" in obj and "value" in obj:
            kind = str(obj["kind"]).upper()
            red = {k: _redact(v, k) for k, v in obj.items()}
            if isinstance(obj.get("value"), str) and not obj["value"].startswith("****"):
                red["value"] = f"PLACEHOLDER-{kind}-0001"
            if isinstance(obj.get("serial"), str):
                red["serial"] = "PLACEHOLDER-SERIAL-0001"
            return red
        return {k: _redact(v, k) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(v, key) for v in obj]
    if isinstance(obj, str):
        if key == "pin":
            return "PLACEHOLDER-PIN-0001"
        if key == "X-Pin-Token":
            return "PLACEHOLDER-PIN-TOKEN"
        if key == "Authorization":
            return "Bearer PLACEHOLDER-ACCESS-TOKEN"
        s = _JWT.sub("PLACEHOLDER-JWT", obj)
        for real, fake in (
            (PHONE, "+2340000000000"),
            (EMAIL, "user@example.com"),
            (NAME, "Test User"),
            (ADMIN_EMAIL, "admin@example.com"),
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
    headers: dict | None = None,
    note: str = "",
) -> httpx.Response:
    global _counter
    headers = dict(headers or {})
    if body is not None:
        headers["Content-Type"] = "application/json"
    resp = client.request(method, BASE + path, headers=headers, json=body, timeout=TIMEOUT)
    _counter += 1
    try:
        resp_body = resp.json()
    except ValueError:
        resp_body = resp.text
    cap = {
        "_note": (
            "Captured from the running app (local uvicorn, scratch DB, FAKE VTPass provider) by "
            "scripts/capture_new_services.py. Not a sandbox or live capture. "
            "Tokens, PINs, vouchers and seeded identity data are replaced by placeholders. " + note
        ).strip(),
        "request": {
            "method": method,
            "path": path,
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
    """Create the fake verified, PIN-set, funded user and an admin in the scratch DB."""
    from app.core.security import hash_password, hash_pin
    from app.db.models.user import KycLevel, User
    from app.db.session import SessionLocal
    from app.services.wallet_service import WalletService
    from scripts.create_admin import create_admin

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
        if w.balance(user_id=user.id) < Decimal("50000"):
            w.credit(user_id=user.id, amount=Decimal("100000.00"))
            db.commit()
        create_admin(db, email=ADMIN_EMAIL, password=ADMIN_PASSWORD, full_name="Capture Admin")
    finally:
        db.close()


def start_server(flags_on: bool) -> subprocess.Popen:
    env = {**os.environ, **{f: ("true" if flags_on else "false") for f in FLAGS}}
    log = open(os.environ.get("CAPTURE_API_LOG", "/tmp/new-services-api.log"), "ab")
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


def seed_sentinel(
    path_body_cls: str, endpoint: str, body: dict, key: str, reference: str | None
) -> None:
    """Pre-seed the in-flight sentinel exactly as a request that crashed after the
    wallet debit would have left it (the HTTP response that follows is real)."""
    from redis.asyncio import Redis

    from app.schemas import bills as schemas
    from app.services.idempotency_service import IN_FLIGHT_TTL_SECONDS, IdempotencyService

    model = getattr(schemas, path_body_cls)(**body).model_dump(mode="json")
    req_hash = IdempotencyService.hash_body(user_id=_user_id, endpoint=endpoint, body=model)

    async def run() -> None:
        redis = Redis.from_url(os.environ["REDIS_URL"], decode_responses=True)
        try:
            svc = IdempotencyService(redis=redis)
            payload = {"request_hash": req_hash, "in_flight": True}
            if reference:
                payload["reference"] = reference
            await redis.set(svc._key(_user_id, key), json.dumps(payload), ex=IN_FLIGHT_TTL_SECONDS)
        finally:
            await redis.aclose()

    asyncio.run(run())


def phase_off() -> None:
    server = start_server(flags_on=False)
    try:
        with httpx.Client() as c:
            bearer, pin = login(c)
            call(c, "off-services", "GET", "/bills/services", headers=bearer)
            call(c, "off-showmax-plans-503", "GET", "/bills/showmax/plans", headers=bearer)
            call(
                c,
                "off-education-products-waec-503",
                "GET",
                "/bills/education/products?exam=waec",
                headers=bearer,
            )
            call(
                c,
                "off-intl-countries-503",
                "GET",
                "/bills/airtime/international/countries",
                headers=bearer,
            )
            call(
                c,
                "off-showmax-purchase-503",
                "POST",
                "/bills/showmax",
                body={
                    "phone": "08011111111",
                    "variation_code": "full_3",
                    "expected_amount": "8400.00",
                },
                headers={**bearer, **pin, "Idempotency-Key": "capture-off-showmax-0001"},
            )
            call(
                c,
                "off-education-purchase-waec-503",
                "POST",
                "/bills/education",
                body={
                    "service_id": "waec",
                    "variation_code": "waecdirect",
                    "quantity": 1,
                    "expected_amount": "900.00",
                },
                headers={**bearer, **pin, "Idempotency-Key": "capture-off-waec-0001"},
            )
    finally:
        stop_server(server)


def phase_on() -> None:
    server = start_server(flags_on=True)
    try:
        with httpx.Client() as c:
            bearer, pin = login(c)
            hdr = lambda key: {**bearer, **pin, "Idempotency-Key": key}  # noqa: E731

            call(c, "on-services", "GET", "/bills/services", headers=bearer)

            # Showmax
            call(c, "showmax-plans", "GET", "/bills/showmax/plans", headers=bearer)
            sbody = {
                "phone": "08011111111",
                "variation_code": "full_3",
                "expected_amount": "8400.00",
            }
            r = call(
                c,
                "showmax-purchase",
                "POST",
                "/bills/showmax",
                body=sbody,
                headers=hdr("capture-showmax-0001"),
            )
            sref = r.json()["data"]["reference"]
            _ids["showmax"] = sref
            call(c, "showmax-transaction-detail", "GET", f"/transactions/{sref}", headers=bearer)
            call(
                c,
                "showmax-purchase-replay",
                "POST",
                "/bills/showmax",
                body=sbody,
                headers=hdr("capture-showmax-0001"),
                note="Same Idempotency-Key and body as the purchase above.",
            )
            call(
                c,
                "showmax-purchase-idempotency-conflict",
                "POST",
                "/bills/showmax",
                body={**sbody, "variation_code": "sports-only-1", "expected_amount": "3200.00"},
                headers=hdr("capture-showmax-0001"),
                note="Same key, different body.",
            )
            call(
                c,
                "showmax-price-changed",
                "POST",
                "/bills/showmax",
                body={**sbody, "expected_amount": "7000.00"},
                headers=hdr("capture-showmax-0002"),
            )
            call(
                c,
                "showmax-phone-plus234",
                "POST",
                "/bills/showmax",
                body={
                    **sbody,
                    "phone": "+2348011111111",
                    "variation_code": "sports-only-1",
                    "expected_amount": "3200.00",
                },
                headers=hdr("capture-showmax-0003"),
            )
            call(
                c,
                "showmax-bad-phone-422",
                "POST",
                "/bills/showmax",
                body={**sbody, "phone": "12345678901"},
                headers=hdr("capture-showmax-0004"),
            )

            # Education
            call(
                c,
                "education-products-waec",
                "GET",
                "/bills/education/products?exam=waec",
                headers=bearer,
            )
            call(
                c,
                "education-products-jamb",
                "GET",
                "/bills/education/products?exam=jamb",
                headers=bearer,
            )
            call(
                c,
                "education-products-bad-exam-422",
                "GET",
                "/bills/education/products?exam=neco",
                headers=bearer,
            )
            ebody = {
                "service_id": "waec",
                "variation_code": "waecdirect",
                "quantity": 2,
                "expected_amount": "1800.00",
            }
            r = call(
                c,
                "education-waec-quantity-2-purchase",
                "POST",
                "/bills/education",
                body=ebody,
                headers=hdr("capture-waec-0001"),
            )
            eref = r.json()["data"]["reference"]
            call(
                c,
                "education-waec-quantity-2-transaction-detail",
                "GET",
                f"/transactions/{eref}",
                headers=bearer,
            )
            call(
                c,
                "education-waec-quantity-2-replay",
                "POST",
                "/bills/education",
                body=ebody,
                headers=hdr("capture-waec-0001"),
            )
            call(
                c,
                "education-waec-quantity-above-max-422",
                "POST",
                "/bills/education",
                body={**ebody, "quantity": 6, "expected_amount": "5400.00"},
                headers=hdr("capture-waec-0002"),
            )
            call(
                c,
                "education-waec-price-changed",
                "POST",
                "/bills/education",
                body={**ebody, "expected_amount": "900.00"},
                headers=hdr("capture-waec-0003"),
            )
            call(
                c,
                "education-waec-registration-quantity-2-422",
                "POST",
                "/bills/education",
                body={
                    "service_id": "waec-registration",
                    "variation_code": "waec-registraion",
                    "quantity": 2,
                    "expected_amount": "28900.00",
                },
                headers=hdr("capture-waecreg-0001"),
            )
            rbody = {
                "service_id": "waec-registration",
                "variation_code": "waec-registraion",
                "quantity": 1,
                "expected_amount": "14450.00",
            }
            r = call(
                c,
                "education-waec-registration-purchase",
                "POST",
                "/bills/education",
                body=rbody,
                headers=hdr("capture-waecreg-0002"),
            )
            call(
                c,
                "education-waec-registration-transaction-detail",
                "GET",
                f"/transactions/{r.json()['data']['reference']}",
                headers=bearer,
            )

            # JAMB
            jbody = {
                "service_id": "jamb",
                "variation_code": "utme-mock",
                "quantity": 1,
                "profile_id": "0123456789",
                "expected_amount": "7700.00",
            }
            call(
                c,
                "jamb-purchase-without-validation-409",
                "POST",
                "/bills/education",
                body=jbody,
                headers=hdr("capture-jamb-0001"),
            )
            call(
                c,
                "jamb-validate",
                "POST",
                "/bills/education/validate-jamb",
                body={"profile_id": "0123456789", "variation_code": "utme-mock"},
                headers=bearer,
            )
            call(
                c,
                "jamb-validate-bad-profile-422",
                "POST",
                "/bills/education/validate-jamb",
                body={"profile_id": "123", "variation_code": "utme-mock"},
                headers=bearer,
            )
            r = call(
                c,
                "jamb-purchase",
                "POST",
                "/bills/education",
                body=jbody,
                headers=hdr("capture-jamb-0002"),
            )
            call(
                c,
                "jamb-transaction-detail",
                "GET",
                f"/transactions/{r.json()['data']['reference']}",
                headers=bearer,
            )

            # TX_IN_FLIGHT: sentinel left by a request that crashed after the debit
            fbody = {
                "phone": "08011111111",
                "variation_code": "full_3",
                "expected_amount": "8400.00",
            }
            seed_sentinel(
                "ShowmaxPurchaseRequest", "/bills/showmax", fbody, "capture-inflight-0001", sref
            )
            call(
                c,
                "tx-in-flight-with-reference",
                "POST",
                "/bills/showmax",
                body=fbody,
                headers=hdr("capture-inflight-0001"),
                note="Sentinel pre-seeded in Redis with a transaction reference, as a crash after the debit leaves it. The response is real.",
            )
            seed_sentinel(
                "ShowmaxPurchaseRequest", "/bills/showmax", fbody, "capture-inflight-0002", None
            )
            call(
                c,
                "tx-in-flight-no-reference",
                "POST",
                "/bills/showmax",
                body=fbody,
                headers=hdr("capture-inflight-0002"),
                note="Sentinel pre-seeded in Redis without a reference (request still before the transaction row).",
            )

            # International catalog
            call(
                c, "intl-countries", "GET", "/bills/airtime/international/countries", headers=bearer
            )
            call(
                c,
                "intl-operators-gh",
                "GET",
                "/bills/airtime/international/operators?code=GH",
                headers=bearer,
            )
            call(
                c,
                "intl-operators-gb-empty",
                "GET",
                "/bills/airtime/international/operators?code=GB",
                headers=bearer,
            )
            call(
                c,
                "intl-operators-bad-code-422",
                "GET",
                "/bills/airtime/international/operators?code=gh",
                headers=bearer,
            )

            # Admin detail (masked)
            with httpx.Client() as ac:
                lr = ac.post(
                    f"{BASE}/admin/login",
                    json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD},
                    timeout=20,
                )
                lr.raise_for_status()
                for ref, nm in ((sref, "showmax"), (eref, "education-waec")):
                    call(
                        ac,
                        f"admin-detail-{nm}",
                        "GET",
                        f"/admin/transactions/{ref}",
                        note="Admin session cookie (not shown) was sent; value stripped.",
                    )
    finally:
        stop_server(server)


if __name__ == "__main__":
    seed()
    phase_off()
    phase_on()
