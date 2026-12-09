"""Capture the Anchor freeze journey (AML Task 5b) against the LOCAL app, a local
Celery worker and the REAL Anchor sandbox.

The customer row is local; its Anchor deposit account is the sandbox probe account B
(docs/research/anchor-sandbox-freeze-unfreeze.md), which is left unfrozen at the end.
Usage (scratch Postgres and Redis; ANCHOR_ENABLED=true with the sandbox key):
    PYTHONPATH=. python docs/fe-integration-captures/aml-admin-local/capture_anchor_freeze.py \
        http://127.0.0.1:18087
Writes ./anchor-freeze/NN-name.json verbatim EXCEPT secrets (enrol token, TOTP secret,
CSRF value, password) and Anchor account names, which become placeholders.
"""

import asyncio
import json
import pathlib
import secrets
import sys
import time
from decimal import Decimal

import httpx
import pyotp

from app.core.security import hash_password
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.db.session import SessionLocal
from app.integrations.anchor.client import AnchorClient, shutdown_http

ROOT = sys.argv[1].rstrip("/") + "/api/v1/admin"
OUT = pathlib.Path(__file__).parent / "anchor-freeze"
OUT.mkdir(exist_ok=True)
for old in OUT.glob("*.json"):
    old.unlink()
B = "17961631169632-anc_acc"
PW = secrets.token_urlsafe(18)
REDACT = {
    "enrol_token": "<enrol-token>",
    "secret": "<base32-secret>",
    "otpauth_uri": "<otpauth-uri>",
    "csrf_token": "<csrf-token>",
    "accountName": "REDACTED",
}
n = 0


def redact(o):
    if isinstance(o, dict):
        return {
            k: (REDACT[k] if k in REDACT and isinstance(v, str) else redact(v))
            for k, v in o.items()
        }
    if isinstance(o, list):
        return [redact(v) for v in o]
    return o


def save(name, method, path, body, status, rbody):
    global n
    n += 1
    (OUT / f"{n:02d}-{name}.json").write_text(
        json.dumps(
            {
                "request": {"method": method, "path": path, "body": body},
                "response": {"status": status, "body": redact(rbody)},
            },
            indent=2,
        )
        + "\n"
    )
    print(n, name, status, flush=True)


class Admin:
    def __init__(self, email, role):
        db = SessionLocal()
        db.add(
            AdminUser(
                email=email,
                password_hash=hash_password(PW),
                full_name=email.split("@")[0].title() + " Capture",
                role=role,
            )
        )
        db.commit()
        db.close()
        self.c = httpx.Client(base_url=ROOT)
        tok = self.c.post("/login", json={"email": email, "password": PW}).json()["data"][
            "enrol_token"
        ]
        totp = pyotp.TOTP(
            self.c.post("/2fa/enrol/start", json={"enrol_token": tok}).json()["data"]["secret"]
        )
        r = self.c.post("/2fa/enrol/confirm", json={"enrol_token": tok, "code": totp.now()})
        self.csrf = r.json()["data"]["csrf_token"]

    def req(self, name, method, path, body=None, record=True):
        h = {"X-CSRF-Token": self.csrf} if method != "GET" else {}
        r = self.c.request(method, path, json=body, headers=h)
        if record:
            save(name, method, "/api/v1/admin" + path, body, r.status_code, r.json())
        return r


def anchor_state(name):
    async def go():
        try:
            return await AnchorClient()._request("GET", f"/api/v1/accounts/{B}")
        finally:
            await shutdown_http()

    body = asyncio.run(go())
    a = body["data"]["attributes"]
    slim = {
        "data": {
            "id": body["data"]["id"],
            "attributes": {
                k: a.get(k)
                for k in ("frozen", "freezeReason", "freezeDescription", "frozenBy", "status")
            },
        }
    }
    save(name, "GET", f"anchor-sandbox:/api/v1/accounts/{B}", None, 200, slim)
    return a["frozen"]


def wait_for(admin, uid, pred, label):
    for _ in range(40):
        r = admin.req("", "GET", f"/users/{uid}/access", record=False)
        if pred(r.json()["data"]["anchor_freeze"]):
            return admin.req(label, "GET", f"/users/{uid}/access")
        time.sleep(1)
    raise SystemExit(f"timed out waiting for {label}")


assert anchor_state("anchor-B-before") is False, "probe account B must start unfrozen"

db = SessionLocal()
u = User(
    email="freeze.customer@access.example.com",
    phone="+2348000000301",
    full_name="Demo Customer",
    password_hash=hash_password(PW),
    kyc_level=KycLevel.tier_1,
    email_verified=True,
    is_phone_verified=True,
    referral_code="FRZDEMO1",
)
db.add(u)
db.commit()
db.add(Wallet(user_id=u.id, balance=Decimal("0.00"), balance_cap=Decimal("50000.00")))
db.add(AnchorAccount(user_id=u.id, status=AnchorAccountStatus.active, deposit_account_id=B))
db.commit()
uid = str(u.id)
db.close()

comp = Admin("compliance@freeze.example.com", AdminRole.compliance)
comp2 = Admin("second@freeze.example.com", AdminRole.compliance)
try:
    comp.req("access-before", "GET", f"/users/{uid}/access")
    comp.req(
        "suspend-mule-activity",
        "POST",
        f"/users/{uid}/suspend",
        {"reason_code": "mule_activity", "note": "Linked to two reported accounts"},
    )
    wait_for(comp, uid, lambda f: f and f["frozen_by_us_at"], "access-after-suspend-frozen")
    anchor_state("anchor-B-frozen")
    r = comp.req(
        "reactivate-needs-approval",
        "POST",
        f"/users/{uid}/reactivate",
        {"note": "Reviewed with the bank, activity explained"},
    )
    aid = r.json()["data"]["approval"]["id"]
    comp2.req(
        "reactivate-approved",
        "POST",
        f"/approvals/{aid}/approve",
        {"reason": "Agreed, evidence on file"},
    )
    wait_for(
        comp, uid, lambda f: f and f["frozen_by_us_at"] is None, "access-after-reactivate-unfrozen"
    )
    anchor_state("anchor-B-after")
finally:

    async def ensure_unfrozen():
        try:
            await AnchorClient().unfreeze_account(B)
        finally:
            await shutdown_http()

    asyncio.run(ensure_unfrozen())
    print("B unfrozen (ensured)", flush=True)
