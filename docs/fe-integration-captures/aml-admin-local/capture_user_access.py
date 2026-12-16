"""Capture real responses for the user access section of
docs/fe-integration-guide-admin-security.md (AML Task 5a) and the customer side in
docs/fe-integration-guide-account-access.md.

LOCAL app on a scratch Postgres/Redis only (ADMIN_COOKIE_SECURE=false over http). Usage:
    DATABASE_URL=... REDIS_URL=... PYTHONPATH=. python \
        docs/fe-integration-captures/aml-admin-local/capture_user_access.py http://127.0.0.1:18085
Writes ./user-access/NN-name.json verbatim EXCEPT secrets: tokens, TOTP secret, passwords,
PIN tokens and CSRF values become <placeholders>. Identities use example.com and an obviously
fake phone number.
"""
import asyncio
import json
import pathlib
import secrets
import sys
import time
import uuid
from decimal import Decimal

import httpx
import pyotp
from redis.asyncio import Redis

from app.core.config import settings
from app.core.security import hash_password, hash_pin
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.db.session import SessionLocal

ROOT = sys.argv[1].rstrip("/") + "/api/v1"
OUT = pathlib.Path(__file__).parent / "user-access"
OUT.mkdir(exist_ok=True)
for old in OUT.glob("*.json"):
    old.unlink()
n = 0
PW = secrets.token_urlsafe(18)
PIN = "".join(secrets.choice("0123456789") for _ in range(4))
REDACT = {"enrol_token": "<enrol-token>", "secret": "<base32-secret>", "otpauth_uri": "<otpauth-uri>",
          "csrf_token": "<csrf-token>", "password": "<generated per run>",
          "access_token": "<access-token>", "refresh_token": "<refresh-token>",
          "pin_token": "<pin-token>", "pin": "<pin>", "pin_setup_token": "<pin-setup-token>"}


def redact(o, top=True):
    if isinstance(o, dict) and top and isinstance(o.get("error"), dict):
        return {**{k: redact(v, False) for k, v in o.items() if k != "error"}, "error": o["error"]}
    if isinstance(o, dict):
        return {k: (REDACT[k] if k in REDACT and not isinstance(v, (dict, list)) and v is not None
                    else redact(v, False)) for k, v in o.items()}
    if isinstance(o, list):
        return [redact(v, False) for v in o]
    return o


def save(name, method, path, body, resp):
    global n
    n += 1
    try:
        rbody = resp.json()
    except Exception:  # noqa: BLE001
        rbody = resp.text
    (OUT / f"{n:02d}-{name}.json").write_text(json.dumps(
        {"request": {"method": method, "path": "/api/v1" + path, "body": redact(body)},
         "response": {"status": resp.status_code, "body": redact(rbody)}}, indent=2) + "\n")
    print(n, name, resp.status_code, flush=True)


class Admin:
    step = 2

    def __init__(self, email, role):
        db = SessionLocal()
        db.query(AdminUser).filter(AdminUser.email == email).delete()
        db.commit()
        a = AdminUser(email=email, password_hash=hash_password(PW),
                      full_name=email.split("@")[0].title() + " Capture", role=role)
        db.add(a)
        db.commit()
        db.close()
        self.c = httpx.Client(base_url=ROOT + "/admin")
        r = self.c.post("/login", json={"email": email, "password": PW})
        tok = r.json()["data"]["enrol_token"]
        r = self.c.post("/2fa/enrol/start", json={"enrol_token": tok})
        self.totp = pyotp.TOTP(r.json()["data"]["secret"])
        r = self.c.post("/2fa/enrol/confirm", json={"enrol_token": tok, "code": self.totp.now()})
        self.csrf = r.json()["data"]["csrf_token"]

    def req(self, name, method, path, body=None, **kw):
        h = {"X-CSRF-Token": self.csrf} if method != "GET" else {}
        r = self.c.request(method, path, json=body, headers=h, **kw)
        save(name, method, "/admin" + path, body, r)
        return r


class Customer:
    def __init__(self, email, phone):
        db = SessionLocal()
        old = db.query(User).filter(User.email == email).first()
        if old is not None:
            db.query(Wallet).filter(Wallet.user_id == old.id).delete()
            db.delete(old)
            db.commit()
        u = User(email=email, phone=phone, full_name="Demo Customer", password_hash=hash_password(PW),
                 pin_hash=hash_pin(PIN), email_verified=True, is_phone_verified=True,
                 kyc_level=KycLevel.tier_1)
        db.add(u)
        db.commit()
        db.add(Wallet(user_id=u.id, balance=Decimal("5000.00"), balance_cap=Decimal("50000.00")))
        db.commit()
        self.id, self.phone = str(u.id), phone
        db.close()
        self.c = httpx.Client(base_url=ROOT)
        self.tokens = None

    def req(self, name, method, path, body=None, headers=None):
        h = dict(headers or {})
        if self.tokens:
            h.setdefault("Authorization", f"Bearer {self.tokens['access_token']}")
        r = self.c.request(method, path, json=body, headers=h)
        save(name, method, path, body, r)
        return r

    def login(self, name):
        self.tokens = None
        r = self.req(name, "POST", "/auth/login", {"phone": self.phone, "password": PW})
        if r.status_code == 200:
            self.tokens = r.json()["data"]["tokens"]
        return r


boss = Admin("boss@access.example.com", AdminRole.superadmin)
comp = Admin("compliance@access.example.com", AdminRole.compliance)
comp2 = Admin("second@access.example.com", AdminRole.compliance)
sup = Admin("support@access.example.com", AdminRole.support)
fin = Admin("finance@access.example.com", AdminRole.finance)
cust = Customer("customer@access.example.com", "+2348000000101")
other = Customer("second.customer@access.example.com", "+2348000000102")

# ---------------------------------------------------------------- restrict
cust.login("customer-login-active")
comp.req("restrict-reason-invalid", "POST", f"/users/{cust.id}/restrict", {"reason_code": "because"})
comp.req("restrict-other-without-note", "POST", f"/users/{cust.id}/restrict", {"reason_code": "other"})
comp.req("restrict-notify-off-without-reason", "POST", f"/users/{cust.id}/restrict",
         {"reason_code": "aml_alert", "notify": False})
sup.req("support-restrict-forbidden", "POST", f"/users/{cust.id}/restrict", {"reason_code": "aml_alert"})
comp.req("restrict-ok", "POST", f"/users/{cust.id}/restrict",
         {"reason_code": "aml_alert", "note": "Many small inbound transfers from new senders"})
comp.req("restrict-again-refused", "POST", f"/users/{cust.id}/restrict", {"reason_code": "aml_alert"})
cust.req("customer-me-restricted", "GET", "/auth/me")
r = cust.c.post("/auth/pin/verify", json={"pin": PIN},
                headers={"Authorization": f"Bearer {cust.tokens['access_token']}"})
pin_token = r.json()["data"]["pin_token"]
cust.req("customer-airtime-restricted", "POST", "/bills/airtime",
         {"network": "mtn", "phone": "08000000000", "amount": "100.00"},
         headers={"X-Pin-Token": pin_token, "Idempotency-Key": str(uuid.uuid4())})
sup.req("support-user-detail-state-only", "GET", f"/users/{cust.id}")
sup.req("support-access-history-forbidden", "GET", f"/users/{cust.id}/access")

# ---------------------------------------------------------------- suspend
comp.req("suspend-ok", "POST", f"/users/{cust.id}/suspend",
         {"reason_code": "mule_activity", "note": "Linked to two reported accounts"})
cust.req("customer-me-after-suspend", "GET", "/auth/me")
cust.req("customer-refresh-after-suspend", "POST", "/auth/refresh",
         {"refresh_token": cust.tokens["refresh_token"]})
cust.login("customer-login-suspended")
comp.req("access-history", "GET", f"/users/{cust.id}/access")
comp.req("users-list-filter-suspended", "GET", "/users", params={"access_state": "suspended"})
comp.req("users-list-filter-invalid", "GET", "/users", params={"access_state": "banned"})

# ---------------------------------------------------------------- reactivate under approval
r = comp.req("reactivate-aml-needs-approval", "POST", f"/users/{cust.id}/reactivate",
             {"note": "Reviewed with the bank, activity explained"})
aid = r.json()["data"]["approval"]["id"]
fin.req("finance-sees-user-approval-redacted", "GET", "/approvals", params={"status": "pending"})
comp.req("reactivate-approve-own-refused", "POST", f"/approvals/{aid}/approve", {})
boss.req("approvals-pending-as-superadmin", "GET", "/approvals", params={"status": "pending"})
comp2.req("reactivate-approved", "POST", f"/approvals/{aid}/approve", {"reason": "Agreed, evidence on file"})
cust.login("customer-login-after-reactivation")

# ---------------------------------------------------------------- non AML lift, close, revoke
comp.req("restrict-customer-request", "POST", f"/users/{other.id}/restrict",
         {"reason_code": "customer_request", "note": "Customer asked to pause payments"})
comp.req("reactivate-direct", "POST", f"/users/{other.id}/reactivate", {"note": "Customer asked to resume"})
comp.req("reactivate-active-refused", "POST", f"/users/{other.id}/reactivate", {"note": "Nothing to lift"})
comp.req("revoke-sessions", "POST", f"/users/{other.id}/revoke-sessions", {"reason": "Customer reported a lost phone"})
comp.req("close-reason-missing", "POST", f"/users/{other.id}/close",
         {"note": "Customer asked to close the account"})
r = boss.req("close-needs-approval", "POST", f"/users/{other.id}/close",
             {"note": "Customer asked to close the account", "reason_code": "customer_request"})
close_id = r.json()["data"]["approval"]["id"]
boss.req("close-break-glass-refused", "POST", f"/approvals/{close_id}/approve",
         {"reason": "Closing it myself, customer is waiting", "break_glass": True})
comp2.req("close-approved", "POST", f"/approvals/{close_id}/approve", {"reason": "Balance is zero, confirmed"})
other.login("customer-login-closed")
comp.req("reactivate-closed-refused", "POST", f"/users/{other.id}/reactivate", {"note": "Closed is final"})

# ---------------------------------------------------------------- step-up (prepared by ageing mfa_at)
time.sleep(61)  # admin sign-in is limited to 5 a minute per IP; this is the sixth admin
stale = Admin("stale@access.example.com", AdminRole.compliance)


async def _age(sid):
    rd = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    key = f"admin_session:{sid}"
    data = json.loads(await rd.get(key))
    data["mfa_at"] = time.time() - 4000
    ttl = await rd.ttl(key)
    await rd.set(key, json.dumps(data), ex=max(ttl, 60))
    await rd.aclose()


asyncio.run(_age(stale.c.cookies.get(settings.ADMIN_SESSION_COOKIE_NAME)))
stale.req("suspend-stale-step-up", "POST", f"/users/{other.id}/suspend", {"reason_code": "aml_alert"})
