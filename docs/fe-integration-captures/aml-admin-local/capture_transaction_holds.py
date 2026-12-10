"""Capture real responses for "Holds, flags, notes and the timeline" (AML Task 6b)
in docs/fe-integration-guide-admin-security.md.

LOCAL app on a scratch Postgres/Redis only (ADMIN_COOKIE_SECURE=false over http,
FORCE_FAKE_PROVIDERS=true). Usage:
    DATABASE_URL=... REDIS_URL=... PYTHONPATH=. python \
        docs/fe-integration-captures/aml-admin-local/capture_transaction_holds.py http://127.0.0.1:18090

Everything below is LIVE through the API: the admin calls (compliance, support, finance
sessions after real password + TOTP login) and the customer's airtime purchases on the
wallet (Paystack-path wallet, fake VTPass), which pass through the same transaction gate
as P2P and bank transfers. Only the users, their wallet balance and the admin accounts are
seeded. The bank-transfer 423 body is captured by tests/api/test_bank_send.py
(HELD_423_JSON) because a local bank send needs the Anchor sandbox.

Writes ./transaction-holds/NN-name.json verbatim EXCEPT secrets (enrol token, TOTP
secret, CSRF, PIN token, access token) which become <placeholders>. Identities use
example.com and obviously fake phone numbers.
"""

import json
import pathlib
import secrets
import sys
import uuid
from decimal import Decimal

import httpx
import pyotp

from app.core.security import create_access_token, hash_password, hash_pin
from app.db.models._enums import WalletProvider
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.db.session import SessionLocal

BASE = sys.argv[1].rstrip("/") + "/api/v1"
ROOT = BASE + "/admin"
OUT = pathlib.Path(__file__).parent / "transaction-holds"
OUT.mkdir(exist_ok=True)
for old in OUT.glob("*.json"):
    old.unlink()
n = 0
PW = secrets.token_urlsafe(18)
PIN = "".join(str(d) for d in (4, 9, 2, 7))
REDACT = {
    "enrol_token": "<enrol-token>",
    "secret": "<base32-secret>",
    "otpauth_uri": "<otpauth-uri>",
    "csrf_token": "<csrf-token>",
    "pin_token": "<pin-token>",
}


def redact(o):
    if isinstance(o, dict):
        return {k: (REDACT[k] if k in REDACT and isinstance(v, str) else redact(v))
                for k, v in o.items()}
    if isinstance(o, list):
        return [redact(v) for v in o]
    return o


def save(name, method, path, resp, body=None, headers=None):
    global n
    n += 1
    (OUT / f"{n:02d}-{name}.json").write_text(json.dumps({
        "request": {"method": method, "path": path, "headers": headers, "body": body},
        "response": {"status": resp.status_code, "body": redact(resp.json())},
    }, indent=2) + "\n")
    print(n, name, resp.status_code, flush=True)
    return resp


class Admin:
    def __init__(self, email, role):
        db = SessionLocal()
        db.add(AdminUser(email=email, password_hash=hash_password(PW),
                         full_name=email.split("@")[0].title() + " Capture", role=role))
        db.commit()
        db.close()
        self.c = httpx.Client(base_url=ROOT)
        tok = self.c.post("/login", json={"email": email, "password": PW}).json()["data"][
            "enrol_token"]
        secret = self.c.post("/2fa/enrol/start", json={"enrol_token": tok}).json()["data"]["secret"]
        self.c.post("/2fa/enrol/confirm", json={"enrol_token": tok,
                                                "code": pyotp.TOTP(secret).now()})
        self.csrf = self.c.cookies.get("admin_csrf")

    def call(self, name, method, path, body=None, params=None):
        r = self.c.request(method, path, json=body, params=params,
                           headers={"X-CSRF-Token": self.csrf} if method != "GET" else None)
        q = ("?" + str(httpx.QueryParams(params))) if params else ""
        shown = {"X-CSRF-Token": "<csrf-token>"} if method != "GET" else None
        return save(name, method, "/api/v1/admin" + path + q, r, body, shown)


db = SessionLocal()


def customer(name, email, phone, balance):
    u = User(email=email, phone=phone, full_name=name, password_hash="x",
             referral_code=f"TH{uuid.uuid4().hex[:6].upper()}", kyc_level=KycLevel.tier_2,
             email_verified=True, is_phone_verified=True, pin_hash=hash_pin(PIN),
             is_active=True)
    db.add(u)
    db.commit()
    db.add(Wallet(user_id=u.id, balance=Decimal(balance), balance_cap=Decimal("500000.00"),
                  provider=WalletProvider.paystack))
    db.commit()
    return u.id


ada = customer("Ada Demo", "ada@holds.example.com", "+2348000000401", "20000.00")
db.close()

comp = Admin("comp@holds.example.com", AdminRole.compliance)
sup = Admin("support@holds.example.com", AdminRole.support)
fin = Admin("finance@holds.example.com", AdminRole.finance)

token = create_access_token(subject=str(ada))
cust = httpx.Client(base_url=BASE, headers={"Authorization": f"Bearer {token}",
                                            "X-App-Version": "1.2.8+11",
                                            "X-App-Platform": "ios"})
pin_token = cust.post("/auth/pin/verify", json={"pin": PIN}).json()["data"]["pin_token"]
SHOWN = {"Authorization": "Bearer <access-token>", "X-App-Version": "1.2.8+11",
         "X-App-Platform": "ios", "X-Pin-Token": "<pin-token>", "Idempotency-Key": "<new uuid>"}


def airtime(name, amount):
    body = {"network": "mtn", "phone": "08000000401", "amount": amount}
    r = cust.post("/bills/airtime", json=body,
                  headers={"X-Pin-Token": pin_token, "Idempotency-Key": str(uuid.uuid4())})
    return save(name, "POST", "/api/v1/bills/airtime", r, body, SHOWN)


def wallet(name):
    r = cust.get("/wallet")
    return save(name, "GET", "/api/v1/wallet", r, None, {"Authorization": "Bearer <access-token>"})


# ── payment review -> held purchase -> queue -> release -> one pass ──────────
review = comp.call("review-place", "POST", "/holds", {
    "user_id": str(ada), "min_amount": "1000.00", "reason_code": "fraud_suspected",
    "note": "Many new recipients this week"}).json()["data"]
held = airtime("customer-airtime-held-423", "2000").json()["error"]["details"]["reference"]
airtime("customer-airtime-resend-new-key-same-hold-423", "2000")
airtime("customer-airtime-under-floor-200", "500")
comp.call("holds-queue-pending", "GET", "/holds", params={"kind": "payment", "status": "pending"})
comp.call("hold-detail", "GET", f"/holds/{held}")
comp.call("hold-release", "POST", f"/holds/{held}/release",
          {"reason": "Customer confirmed on a call", "notify": True})
airtime("customer-airtime-after-release-200", "2000")
held2 = airtime("customer-airtime-release-used-held-again-423", "2000").json()["error"][
    "details"]["reference"]
comp.call("hold-block", "POST", f"/holds/{held2}/block",
          {"reason": "Pattern matches a known mule", "notify": True})
airtime("customer-airtime-blocked-422", "2000")
comp.call("hold-decide-again-409", "POST", f"/holds/{held2}/release", {"reason": "late"})
comp.call("review-place-again-409", "POST", "/holds",
          {"user_id": str(ada), "reason_code": "fraud_suspected"})
comp.call("review-end", "POST", f"/payment-reviews/{review['id']}/end",
          {"reason": "Cleared after the call"})
comp.call("payment-reviews-list", "GET", "/payment-reviews", params={"user_id": str(ada)})

# ── wallet holds ─────────────────────────────────────────────────────────────
wallet("customer-wallet-before-hold")
comp.call("wallet-hold-too-big-409", "POST", "/wallet-holds", {
    "user_id": str(ada), "amount": "99999.00", "reason_code": "transfer_recall",
    "note": "Disputed incoming transfer"})
wh = comp.call("wallet-hold-place", "POST", "/wallet-holds", {
    "user_id": str(ada), "amount": "5000.00", "reason_code": "transfer_recall",
    "note": "Disputed incoming transfer", "notify": True}).json()["data"]
comp.call("wallet-hold-silent-needs-reason-422", "POST", "/wallet-holds", {
    "user_id": str(ada), "amount": "100.00", "reason_code": "law_enforcement_request",
    "notify": False})
wallet("customer-wallet-with-hold")
airtime("customer-airtime-over-available-402", "13000")
comp.call("wallet-holds-list", "GET", "/wallet-holds", params={"user_id": str(ada)})
comp.call("holds-queue-all", "GET", "/holds")
comp.call("wallet-hold-release", "DELETE", f"/wallet-holds/{wh['id']}",
          {"reason": "Recall settled"})

# ── flags, notes, timeline ───────────────────────────────────────────────────
txs = comp.c.get("/transactions", params={"user_id": str(ada)}).json()["data"]["items"]
ref = txs[0]["reference"]
comp.call("flag-set", "POST", f"/transactions/{ref}/flag",
          {"flag_type": "suspicious", "reason": "Bought right after the review ended"})
comp.call("flag-set-again-409", "POST", f"/transactions/{ref}/flag",
          {"flag_type": "suspicious", "reason": "again"})
comp.call("transactions-flagged", "GET", "/transactions", params={"flagged": "true"})
comp.call("transaction-detail-flags", "GET", f"/transactions/{ref}")
comp.call("flag-clear", "POST", f"/transactions/{ref}/flag",
          {"flag_type": "suspicious", "reason": "Explained by the customer", "clear": True})
sup.call("note-add-transaction-support", "POST", "/notes",
         {"target_type": "transaction", "target_id": ref, "body": "Customer called about this"})
comp.call("note-add-user", "POST", "/notes",
          {"target_type": "user", "target_id": str(ada), "body": "Called the customer"})
fin.call("note-add-user-finance-403", "POST", "/notes",
         {"target_type": "user", "target_id": str(ada), "body": "x"})
comp.call("notes-list", "GET", "/notes", params={"target_type": "transaction", "target_id": ref})
comp.call("timeline-compliance", "GET", f"/users/{ada}/timeline", params={"limit": 30})
sup.call("timeline-support-no-holds", "GET", f"/users/{ada}/timeline", params={"limit": 5})
sup.call("holds-support-403", "GET", "/holds")
