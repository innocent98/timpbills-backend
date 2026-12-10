"""Capture real responses for docs/fe-integration-guide-earn.md (Earn C3 and C4).

LOCAL app on a scratch Postgres/Redis with FORCE_FAKE_PROVIDERS=true and
CASHBACK_ENABLED=true (ADMIN_COOKIE_SECURE=false over http). Usage:
    DATABASE_URL=... REDIS_URL=... PYTHONPATH=. python \
        docs/fe-integration-captures/earn-local/capture_earn.py http://127.0.0.1:18086

Writes ./captures/NN-name.json verbatim except secrets (tokens, PIN, passwords,
CSRF become <placeholders>). Identities use example.com and an obviously fake
phone number.

What is NOT a live API call, and why (each is printed in the capture's "note"):
* The fake VTPass client returns no commission, so the live airtime purchase
  earns nothing and its success hook records a zero marker. The script removes
  the marker, writes a commission onto the bill (as C1 would from a real VTPass
  answer) and runs the real Earn sweep (``reaccrue_missed``) in process.
* The refund after the move is made in process with ``credit_refund_ex``, the
  exact function the admin refund endpoint calls (that endpoint needs a TOTP
  step up this script does not drive). The clawback sweep then runs in process.
"""

import json
import pathlib
import secrets
import sys
import uuid
from decimal import Decimal

import httpx
import pyotp

from app.core.security import hash_password, hash_pin
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.earning import CashbackRule, Earning
from app.db.models.transaction import Transaction
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.db.session import SessionLocal
from app.services.earn_service import EarnService
from app.services.refund_router import credit_refund_ex

ROOT = sys.argv[1].rstrip("/") + "/api/v1"
OUT = pathlib.Path(__file__).parent / "captures"
OUT.mkdir(exist_ok=True)
for old in OUT.glob("*.json"):
    old.unlink()
n = 0
PW = secrets.token_urlsafe(18)
PIN = "".join(secrets.choice("0123456789") for _ in range(4))
REDACT = {
    "enrol_token": "<enrol-token>", "secret": "<base32-secret>", "otpauth_uri": "<otpauth-uri>",
    "csrf_token": "<csrf-token>", "password": "<generated per run>",
    "access_token": "<access-token>", "refresh_token": "<refresh-token>",
    "pin_token": "<pin-token>", "pin": "<pin>",
}


def redact(o, top=True):
    if isinstance(o, dict) and top and isinstance(o.get("error"), dict):
        return {**{k: redact(v, False) for k, v in o.items() if k != "error"}, "error": o["error"]}
    if isinstance(o, dict):
        return {
            k: (REDACT[k] if k in REDACT and not isinstance(v, (dict, list)) and v is not None
                else redact(v, False))
            for k, v in o.items()
        }
    if isinstance(o, list):
        return [redact(v, False) for v in o]
    return o


def save(name, method, path, body, resp, headers=None, note=None):
    global n
    n += 1
    try:
        rbody = resp.json()
    except Exception:  # noqa: BLE001
        rbody = resp.text
    shown = {k: v for k, v in (headers or {}).items() if k in ("Idempotency-Key",)}
    rec = {
        "request": {"method": method, "path": "/api/v1" + path, "headers": shown,
                    "body": redact(body)},
        "response": {"status": resp.status_code, "body": redact(rbody)},
    }
    if note:
        rec["note"] = note
    (OUT / f"{n:02d}-{name}.json").write_text(json.dumps(rec, indent=2) + "\n")
    print(n, name, resp.status_code, flush=True)


def note_only(name, note, data):
    global n
    n += 1
    (OUT / f"{n:02d}-{name}.json").write_text(
        json.dumps({"note": note, "data": data}, indent=2, default=str) + "\n"
    )
    print(n, name, "(in process)", flush=True)


class Admin:
    def __init__(self, email, role):
        db = SessionLocal()
        db.query(AdminUser).filter(AdminUser.email == email).delete()
        db.commit()
        db.add(AdminUser(email=email, password_hash=hash_password(PW),
                         full_name="Earn Capture", role=role))
        db.commit()
        db.close()
        self.c = httpx.Client(base_url=ROOT + "/admin")
        r = self.c.post("/login", json={"email": email, "password": PW})
        tok = r.json()["data"]["enrol_token"]
        r = self.c.post("/2fa/enrol/start", json={"enrol_token": tok})
        totp = pyotp.TOTP(r.json()["data"]["secret"])
        r = self.c.post("/2fa/enrol/confirm", json={"enrol_token": tok, "code": totp.now()})
        self.csrf = r.json()["data"]["csrf_token"]

    def req(self, name, method, path, body=None, **kw):
        h = {"X-CSRF-Token": self.csrf} if method != "GET" else {}
        r = self.c.request(method, path, json=body, headers=h, **kw)
        save(name, method, "/admin" + path, body, r)
        return r


class Customer:
    def __init__(self, email, phone, balance="5000.00"):
        db = SessionLocal()
        old = db.query(User).filter(User.email == email).first()
        if old is not None:
            db.query(Earning).filter(Earning.user_id == old.id).delete()
            db.commit()
        if old is None:
            u = User(email=email, phone=phone, full_name="Earn Customer",
                     password_hash=hash_password(PW), pin_hash=hash_pin(PIN),
                     email_verified=True, is_phone_verified=True, kyc_level=KycLevel.tier_1)
            db.add(u)
            db.commit()
            db.add(Wallet(user_id=u.id, balance=Decimal(balance), balance_cap=Decimal("50000.00")))
            db.commit()
        else:
            u = old
            u.password_hash, u.pin_hash = hash_password(PW), hash_pin(PIN)
            db.query(Wallet).filter(Wallet.user_id == u.id).update({"balance": Decimal(balance)})
            db.commit()
        self.id, self.phone = u.id, phone
        db.close()
        self.c = httpx.Client(base_url=ROOT, timeout=30)
        r = self.c.post("/auth/login", json={"phone": phone, "password": PW})
        self.tokens = r.json()["data"]["tokens"]

    def req(self, name, method, path, body=None, headers=None, note=None):
        h = {"Authorization": f"Bearer {self.tokens['access_token']}", **(headers or {})}
        r = self.c.request(method, path, json=body, headers=h)
        save(name, method, path, body, r, headers=headers, note=note)
        return r

    def pin_token(self):
        r = self.c.post("/auth/pin/verify", json={"pin": PIN},
                        headers={"Authorization": f"Bearer {self.tokens['access_token']}"})
        return r.json()["data"]["pin_token"]


def ensure_rules():
    db = SessionLocal()
    if db.get(CashbackRule, "airtime") is None:
        raise SystemExit("run alembic upgrade head first: cashback_rules is empty")
    db.close()


def seed(user_id, kind, amount, ref):
    db = SessionLocal()
    db.add(Earning(user_id=user_id, kind=kind, amount=Decimal(amount), status="accrued",
                   source_reference=ref, period_key=""))
    db.commit()
    db.close()


ensure_rules()
cust = Customer("earn.customer@earn.example.com", "+2348000000301")

# ── C3: move to balance ────────────────────────────────────────────────
cust.req("move-without-idempotency-key", "POST", "/earn/move")
cust.req("move-empty-pot", "POST", "/earn/move", headers={"Idempotency-Key": str(uuid.uuid4())})

# A live airtime purchase; the fake provider returns no commission, so add one
# as C1 would and let the real sweep accrue the cashback.
pin = cust.pin_token()
r = cust.req(
    "airtime-purchase", "POST", "/bills/airtime",
    {"network": "MTN", "phone": "08000000301", "amount": "1000.00"},
    headers={"X-Pin-Token": pin, "Idempotency-Key": str(uuid.uuid4())},
)
bill_ref = r.json()["data"]["reference"]
db = SessionLocal()
bill = db.query(Transaction).filter(Transaction.reference == bill_ref).one()
marker = db.query(Earning).filter(Earning.source_reference == bill_ref).one()
marker_state = {"status": marker.status, "amount": str(marker.amount),
                "void_reason": marker.void_reason}
db.delete(marker)  # the success hook's "checked, earned nothing" marker
bill.meta = {**bill.meta, "provider_commission": {
    "rate": "3.50", "rate_type": "percent", "computed_amount": "35.00"}}
db.commit()
accrued = EarnService(db).reaccrue_missed()
row = db.query(Earning).filter(Earning.source_reference == bill_ref).one()
note_only(
    "cashback-accrued-in-process",
    "Fake VTPass has no commission, so the live success hook recorded a zero 'no_commission' "
    "marker (shown as marker_from_success_hook). In process the script deleted that marker, wrote "
    "C1's 3.5% commission on the bill, and ran the real Earn sweep, which accrued the cashback. "
    "Shown for the amount rule only; the app never sees these rows.",
    {"marker_from_success_hook": marker_state, "accrued": accrued, "amount": str(row.amount),
     "detail": row.detail, "status": row.status},
)
db.close()

seed(cust.id, "referral", "1000.00", "capture-referral-1")
seed(cust.id, "task", "100.00", "capture-task-1")
key = str(uuid.uuid4())
r = cust.req("move-success", "POST", "/earn/move", headers={"Idempotency-Key": key},
             note="Pot: the ₦17.50 cashback above plus a referral and a task row seeded in the DB.")
move_ref = r.json()["data"]["reference"]
cust.req("move-replay-same-key", "POST", "/earn/move", headers={"Idempotency-Key": key})
cust.req("move-again-new-key", "POST", "/earn/move",
         headers={"Idempotency-Key": str(uuid.uuid4())})
cust.req("transaction-detail-earnings-move", "GET", f"/transactions/{move_ref}")

# ── C3: bill refunded after the move: clawback ─────────────────────────
db = SessionLocal()
bill = db.query(Transaction).filter(Transaction.reference == bill_ref).one()
credit_refund_ex(db, original_tx=bill, amount=bill.amount, reason="admin_manual_refund")
report = EarnService(db).process_clawbacks()
row = db.query(Earning).filter(Earning.source_reference == bill_ref).one()
claw = db.get(Transaction, row.clawback_tx_id)
note_only(
    "refund-then-clawback-in-process",
    "Refund made with credit_refund_ex (what the admin refund endpoint calls), then the hourly "
    "Earn sweep's clawback step, both in process.",
    {"clawback_report": report, "earning_status": row.status,
     "clawback_status": row.clawback_status, "clawback_reference": claw.reference},
)
db.close()
cust.req("transaction-detail-cashback-reversed", "GET", f"/transactions/{claw.reference}")
cust.req("transactions-list-latest", "GET", "/transactions?limit=4")

# ── C3: admin overview earn line ───────────────────────────────────────
boss = Admin("boss@earn.example.com", AdminRole.superadmin)
boss.req("admin-overview-earn-line", "GET", "/overview?days=7")
