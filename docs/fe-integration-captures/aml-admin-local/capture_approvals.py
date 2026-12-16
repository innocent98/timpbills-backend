"""Capture real responses for docs/fe-integration-guide-admin-security.md (approvals, settings).

LOCAL app on a scratch Postgres/Redis only. Usage:
    DATABASE_URL=... REDIS_URL=... PYTHONPATH=. python docs/fe-integration-captures/aml-admin-local/capture_approvals.py http://127.0.0.1:18083
Writes ./approvals/NN-name.json verbatim EXCEPT secrets: tokens, TOTP secret, recovery codes,
passwords and CSRF values become <placeholders>. Identities use example.com. Two captures are
prepared by editing the scratch stores directly (marked in the guide): an approval whose
expires_at is moved into the past, and a session whose mfa_at is aged past the step-up window.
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
from redis.asyncio import Redis

from app.core.config import settings
from app.core.security import hash_password
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.admin_approval import AdminApproval
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.app_setting import AppSetting
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.db.session import SessionLocal

BASE = sys.argv[1].rstrip("/") + "/api/v1/admin"
OUT = pathlib.Path(__file__).parent / "approvals"
OUT.mkdir(exist_ok=True)
for old in OUT.glob("*.json"):
    old.unlink()
n = 0
PW = secrets.token_urlsafe(18)
REDACT = {"enrol_token": "<enrol-token>", "secret": "<base32-secret>", "otpauth_uri": "<otpauth-uri>",
          "csrf_token": "<csrf-token>", "password": "<generated per run>", "code": "<6-digit-code>"}


def redact(o, top=True):
    if isinstance(o, dict) and top and isinstance(o.get("error"), dict):
        return {**{k: redact(v, False) for k, v in o.items() if k != "error"}, "error": o["error"]}
    if isinstance(o, dict):
        return {k: (["<recovery-code>"] * len(v) if k == "recovery_codes" and isinstance(v, list)
                    else REDACT[k] if k in REDACT and not isinstance(v, (dict, list)) and v is not None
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
        {"request": {"method": method, "path": "/api/v1/admin" + path, "body": redact(body)},
         "response": {"status": resp.status_code, "body": redact(rbody)}}, indent=2) + "\n")
    print(n, name, resp.status_code, flush=True)


class Admin:
    step = 2  # each TOTP use takes a fresh 30 s step ahead of the clock, so no code is a replay

    def __init__(self, email, role):
        db = SessionLocal()
        db.query(AdminUser).filter(AdminUser.email == email).delete()
        db.commit()
        a = AdminUser(email=email, password_hash=hash_password(PW), full_name=email.split("@")[0].title() + " Capture",
                      role=role)
        db.add(a)
        db.commit()
        self.id, self.email = str(a.id), email
        db.close()
        self.c = httpx.Client(base_url=BASE)
        r = self.c.post("/login", json={"email": email, "password": PW})
        tok = r.json()["data"]["enrol_token"]
        r = self.c.post("/2fa/enrol/start", json={"enrol_token": tok})
        self.totp = pyotp.TOTP(r.json()["data"]["secret"])
        r = self.c.post("/2fa/enrol/confirm", json={"enrol_token": tok, "code": self.totp.now()})
        self.csrf = r.json()["data"]["csrf_token"]
        self.sid = self.c.cookies.get(settings.ADMIN_SESSION_COOKIE_NAME)

    def req(self, name, method, path, body=None, **kw):
        h = {"X-CSRF-Token": self.csrf} if method != "GET" else {}
        r = self.c.request(method, path, json=body, headers=h, **kw)
        save(name, method, path, body, r)
        return r

    def quiet(self, method, path, body=None):
        h = {"X-CSRF-Token": self.csrf} if method != "GET" else {}
        return self.c.request(method, path, json=body, headers=h)

    def step_up(self):
        Admin.step += 1
        r = self.c.post("/2fa/step-up", json={"code": self.totp.at(time.time() + 30 * Admin.step)},
                        headers={"X-CSRF-Token": self.csrf})
        assert r.status_code == 200, r.text


db = SessionLocal()
db.query(AppSetting).filter(AppSetting.key.in_([
    "refund_approval_threshold", "maker_checker_break_glass_enabled",
    "outbound_limit_per_tx_tier0_2", "outbound_limit_per_day_tier0_2"])).delete(synchronize_session=False)
db.commit()
db.close()

boss = Admin("boss@approvals.example.com", AdminRole.superadmin)
boss2 = Admin("second@approvals.example.com", AdminRole.superadmin)
fin = Admin("finance@approvals.example.com", AdminRole.finance)
sup = Admin("support@approvals.example.com", AdminRole.support)
victim_id = None
db = SessionLocal()
db.query(AdminUser).filter(AdminUser.email == "victim@approvals.example.com").delete()
v = AdminUser(email="victim@approvals.example.com", password_hash=hash_password(PW), full_name="Victim Capture",
              role=AdminRole.support)
db.add(v)
db.commit()
victim_id = str(v.id)
db.close()

# ---------------------------------------------------------------- settings
fin.req("finance-settings-list", "GET", "/settings")
fin.req("finance-sets-threshold", "PUT", "/settings/refund_approval_threshold",
        {"value": "60000.00", "reason": "Volume grew, raise the review line"})
fin.req("finance-sets-bad-value", "PUT", "/settings/refund_approval_threshold",
        {"value": "lots", "reason": "typo check"})
fin.req("finance-sets-below-minimum", "PUT", "/settings/refund_approval_threshold",
        {"value": "10.00", "reason": "too low check"})
fin.req("finance-sets-per-tx-above-per-day", "PUT", "/settings/outbound_limit_per_tx_tier0_2",
        {"value": "900000.00", "reason": "ordering check"})
fin.req("finance-sets-unknown-key", "PUT", "/settings/not_a_setting", {"value": "1", "reason": "unknown key check"})
sup.req("support-sets-forbidden", "PUT", "/settings/refund_approval_threshold",
        {"value": "70000.00", "reason": "should not be allowed"})

# ---------------------------------------------------------------- approvals inbox
r = fin.req("finance-approvals-mine", "GET", "/approvals/mine")
aid = r.json()["data"]["items"][0]["id"]
boss.req("boss-approvals-pending", "GET", "/approvals", params={"status": "pending"})
fin.req("finance-cannot-approve", "POST", f"/approvals/{aid}/approve", {})
sup.req("support-approvals-forbidden", "GET", "/approvals")
r = fin.req("finance-requests-again-same-change", "PUT", "/settings/refund_approval_threshold",
            {"value": "60000.00", "reason": "asking twice"})
boss.req("boss-approves", "POST", f"/approvals/{aid}/approve", {"reason": "agreed"})
boss.req("boss-approve-again", "POST", f"/approvals/{aid}/approve", {})
fin.req("settings-list-after-approval", "GET", "/settings")

# a rejected request
r = fin.quiet("PUT", "/settings/outbound_limit_per_day_tier0_2", {"value": "300000.00", "reason": "bigger day limit"})
rid = r.json()["data"]["approval"]["id"]
boss.req("boss-rejects-reason-too-short", "POST", f"/approvals/{rid}/reject", {"reason": "no"})
boss.req("boss-rejects", "POST", f"/approvals/{rid}/reject", {"reason": "Not before the audit review"})
boss.req("approve-after-reject", "POST", f"/approvals/{rid}/approve", {})

# ---------------------------------------------------------------- manual refund over the threshold
db = SessionLocal()
db.query(Transaction).filter(Transaction.reference.like("APR-DEMO-%")).delete(synchronize_session=False)
db.query(Wallet).filter(Wallet.user_id.in_(db.query(User.id).filter(User.email == "customer@approvals.example.com"))
                        ).delete(synchronize_session=False)
db.query(User).filter(User.email == "customer@approvals.example.com").delete()
cust = User(email="customer@approvals.example.com", phone="+2348000000002", full_name="Demo Customer",
            password_hash="x")
db.add(cust)
db.commit()
db.add(Wallet(user_id=cust.id, balance=Decimal("0.00")))
for ref, amt in (("APR-DEMO-SMALL", "1000.00"), ("APR-DEMO-BIG", "75000.00")):
    db.add(Transaction(user_id=cust.id, reference=ref, type=TransactionType.airtime,
                       status=TransactionStatus.failed, amount=Decimal(amt), fee=Decimal("0.00"), meta={}))
db.commit()
db.close()
fin.req("refund-small-direct", "POST", "/refunds/APR-DEMO-SMALL/trigger", {"reason": "Provider failed, customer charged"})
r = fin.req("refund-large-needs-approval", "POST", "/refunds/APR-DEMO-BIG/trigger",
            {"reason": "Provider failed, customer charged"})
refund_aid = r.json()["data"]["approval"]["id"] if "approval" in r.json().get("data", {}) else None
fin.req("refund-large-again-already-pending", "POST", "/refunds/APR-DEMO-BIG/trigger",
        {"reason": "Provider failed, customer charged"})
sup.req("support-large-refund-forbidden", "POST", "/refunds/APR-DEMO-BIG/trigger", {"reason": "Provider failed, charged"})
if refund_aid:
    boss.req("boss-approves-refund", "POST", f"/approvals/{refund_aid}/approve", {})
fin.req("refund-large-after-executed", "POST", "/refunds/APR-DEMO-BIG/trigger", {"reason": "Provider failed, charged"})

# ---------------------------------------------------------------- admin changes under approval
r = boss.req("role-change-needs-approval", "PATCH", f"/admins/{victim_id}",
             {"role": "compliance", "reason": "Moved to the compliance desk"})
role_aid = r.json()["data"]["approval"]["id"]
boss.req("support-create-direct", "POST", "/admins",
         {"email": "desk@approvals.example.com", "full_name": "Desk Agent", "role": "support", "password": PW})
boss.req("privileged-create-needs-approval", "POST", "/admins",
         {"email": "third@approvals.example.com", "full_name": "Third Admin", "role": "finance", "password": PW})
boss.req("role-change-approve-by-requester-refused", "POST", f"/approvals/{role_aid}/approve", {})
boss2.req("role-change-approved", "POST", f"/approvals/{role_aid}/approve", {"reason": "Confirmed with the team lead"})
r = boss.req("reset-2fa-request", "POST", "/approvals",
             {"action_type": "admin.reset_2fa", "payload": {"admin_id": victim_id}, "reason": "Lost their phone"})
reset_aid = r.json()["data"]["id"]
boss2.req("reset-2fa-approved", "POST", f"/approvals/{reset_aid}/approve", {})
boss.req("approvals-bad-action-type", "POST", "/approvals",
         {"action_type": "refund.manual", "payload": {}, "reason": "should be refused"})

# ---------------------------------------------------------------- break-glass
r = boss.quiet("POST", "/approvals", {"action_type": "setting.change",
                                      "payload": {"key": "refund_approval_threshold", "value": "65000.00"},
                                      "reason": "Urgent, second approver unavailable"})
bg = r.json()["data"]["id"]
fin.req("finance-break-glass-refused", "POST", f"/approvals/{bg}/approve", {"break_glass": True})
boss.req("self-approve-without-break-glass", "POST", f"/approvals/{bg}/approve", {})
boss.req("break-glass-without-reason", "POST", f"/approvals/{bg}/approve", {"break_glass": True})
boss.req("break-glass-ok", "POST", f"/approvals/{bg}/approve",
         {"break_glass": True, "reason": "Out of hours: second approver unreachable, ticket 1042"})
boss.req("approvals-self-approved-filter", "GET", "/approvals", params={"self_approved": "true"})

# break-glass switched off, by a second person
r = boss.quiet("PUT", "/settings/maker_checker_break_glass_enabled", {"value": False, "reason": "Staff now complete"})
off = r.json()["data"]["approval"]["id"]
boss2.quiet("POST", f"/approvals/{off}/approve", {})
r = boss.quiet("POST", "/approvals", {"action_type": "setting.change",
                                      "payload": {"key": "refund_approval_threshold", "value": "55000.00"},
                                      "reason": "Another self approval try"})
bg2 = r.json()["data"]["id"]
boss.req("break-glass-disabled", "POST", f"/approvals/{bg2}/approve",
         {"break_glass": True, "reason": "Should be refused, the switch is off"})

# ---------------------------------------------------------------- expiry (prepared by editing expires_at)
from datetime import UTC, datetime, timedelta  # noqa: E402

db = SessionLocal()
a = db.get(AdminApproval, bg2)
a.expires_at = datetime.now(UTC) - timedelta(minutes=1)
db.commit()
db.close()
boss2.req("approve-expired-request", "POST", f"/approvals/{bg2}/approve", {})
boss2.req("expired-request-in-list", "GET", "/approvals", params={"status": "pending"})

# ---------------------------------------------------------------- step-up window (prepared by ageing mfa_at)


async def age(sid):
    rd = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    key = f"admin_session:{sid}"
    data = json.loads(await rd.get(key))
    data["mfa_at"] = time.time() - 4000
    ttl = await rd.ttl(key)
    await rd.set(key, json.dumps(data), ex=max(ttl, 60))
    await rd.aclose()


asyncio.run(age(fin.sid))
fin.req("step-up-required-on-settings", "PUT", "/settings/refund_approval_threshold",
        {"value": "52000.00", "reason": "after the window"})
fin.req("settings-view-needs-no-step-up", "GET", "/settings")
