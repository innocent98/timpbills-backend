"""Capture real responses for "Transaction search, facts and CSV export" (AML Task 6a)
in docs/fe-integration-guide-admin-security.md.

LOCAL app on a scratch Postgres/Redis only (ADMIN_COOKIE_SECURE=false over http,
FORCE_FAKE_PROVIDERS=true). Usage:
    DATABASE_URL=... REDIS_URL=... PYTHONPATH=. python \
        docs/fe-integration-captures/aml-admin-local/capture_transaction_facts.py http://127.0.0.1:18090

What is live and what is seeded:
- LIVE through the API: the customer's card top up (POST /wallet/fund with X-Device-Id,
  X-App-Version, X-App-Platform), which creates a transaction whose facts row carries the
  device, ip and build; every admin call (list, filters, detail, export, errors).
- SEEDED server side through TransactionService (the same method the P2P, bank transfer
  and inbound services call, with the same counterparty arguments): one bank transfer, one
  P2P pair and one inbound credit. Real P2P and NIP need the Anchor sandbox; the facts
  code path is the same, and the unit tests cover the money services end to end.

Writes ./transaction-facts/NN-name.json (and .csv for the export) verbatim EXCEPT secrets
(enrol token, TOTP secret, CSRF, PIN token) which become <placeholders>. Identities use
example.com, obviously fake phone and account numbers.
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
from app.db.models._enums import TransactionType
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.user import KycLevel, User
from app.db.session import SessionLocal
from app.services import transaction_facts_service as facts
from app.services.transaction_service import TransactionService

BASE = sys.argv[1].rstrip("/") + "/api/v1"
ROOT = BASE + "/admin"
OUT = pathlib.Path(__file__).parent / "transaction-facts"
OUT.mkdir(exist_ok=True)
for old in list(OUT.glob("*.json")) + list(OUT.glob("*.csv")):
    old.unlink()
n = 0
PW = secrets.token_urlsafe(18)
PIN = "".join(str(d) for d in (4, 9, 2, 7))
# Placeholder account numbers, built at runtime, obviously fake.
BEN_ACCT = "".join(str(d) for d in (0, 1, 2, 3, 4, 5, 6, 7, 8, 9))
SENDER_ACCT = "".join(str(d) for d in (9, 8, 7, 6, 5, 4, 3, 2, 1, 0))
DEVICE = "0f8fad5b-d9cb-469f-a165-70867728950e"
REDACT = {
    "enrol_token": "<enrol-token>",
    "secret": "<base32-secret>",
    "otpauth_uri": "<otpauth-uri>",
    "csrf_token": "<csrf-token>",
    "pin_token": "<pin-token>",
    "authorization_url": "<paystack-checkout-url>",
    "access_code": "<paystack-access-code>",
}


def redact(o):
    if isinstance(o, dict):
        return {
            k: (REDACT[k] if k in REDACT and isinstance(v, str) else redact(v))
            for k, v in o.items()
        }
    if isinstance(o, list):
        return [redact(v) for v in o]
    return o


def save(name, method, path, resp, body=None, headers=None):
    global n
    n += 1
    if resp.headers.get("content-type", "").startswith("text/csv"):
        (OUT / f"{n:02d}-{name}.csv").write_text(resp.text)
        payload = {"status": resp.status_code, "headers": {
            "content-type": resp.headers.get("content-type"),
            "content-disposition": resp.headers.get("content-disposition"),
            "cache-control": resp.headers.get("cache-control"),
        }, "body": f"see {n:02d}-{name}.csv"}
    else:
        payload = {"status": resp.status_code, "body": redact(resp.json())}
    (OUT / f"{n:02d}-{name}.json").write_text(
        json.dumps({"request": {"method": method, "path": path, "headers": headers,
                                "body": body}, "response": payload}, indent=2) + "\n"
    )
    print(n, name, resp.status_code, flush=True)


class Admin:
    def __init__(self, email, role):
        db = SessionLocal()
        db.add(AdminUser(email=email, password_hash=hash_password(PW),
                         full_name=email.split("@")[0].title() + " Capture", role=role))
        db.commit()
        db.close()
        self.c = httpx.Client(base_url=ROOT)
        tok = self.c.post("/login", json={"email": email, "password": PW}).json()["data"][
            "enrol_token"
        ]
        secret = self.c.post("/2fa/enrol/start", json={"enrol_token": tok}).json()["data"]["secret"]
        self.c.post("/2fa/enrol/confirm", json={"enrol_token": tok,
                                                "code": pyotp.TOTP(secret).now()})

    def get(self, name, path, params=None):
        r = self.c.get(path, params=params)
        q = ("?" + str(httpx.QueryParams(params))) if params else ""
        save(name, "GET", "/api/v1/admin" + path + q, r)
        return r


# ── customers ────────────────────────────────────────────────────────────────
db = SessionLocal()


def customer(name, email, phone):
    u = User(email=email, phone=phone, full_name=name, password_hash="x",
             referral_code=f"TF{uuid.uuid4().hex[:6].upper()}", kyc_level=KycLevel.tier_1,
             email_verified=True, is_phone_verified=True, pin_hash=hash_pin(PIN),
             is_active=True)
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


ada = customer("Ada Demo", "ada@facts.example.com", "+2348000000301")
bola = customer("Bola Demo", "bola@facts.example.com", "+2348000000302")

# Seeded (see the docstring): the same calls the money services make.
svc = TransactionService(db=db)
bank = svc.create(
    user_id=ada.id, type=TransactionType.bank_transfer, amount=Decimal("25000.00"),
    meta={"bank_name": "DEMO BANK", "bank_code": "999999", "account_name": "CHI DEMO",
          "account_number": BEN_ACCT, "paid_from": "anchor"},
    reference_prefix="TMPB",
)
sent = svc.create(
    user_id=ada.id, type=TransactionType.p2p_sent, amount=Decimal("1500.00"),
    meta={"recipient_name": "Bola Demo", "paid_from": "anchor"}, reference_prefix="TMPT",
    counterparty=facts.user_counterparty(bola.id, name="Bola Demo"),
)
got = svc.create_p2p_received(
    user_id=bola.id, amount=Decimal("1500.00"),
    meta={"sender_name": "Ada Demo", "counterparty_reference": sent.reference},
    counterparty=facts.user_counterparty(ada.id, name="Ada Demo"),
)
inbound = svc.create(
    user_id=ada.id, type=TransactionType.wallet_funding, amount=Decimal("40000.00"),
    meta={"funding_channel": "anchor_nip", "sender_name": "DAYO DEMO",
          "sender_account_masked": "****" + SENDER_ACCT[-4:]},
    counterparty=facts.bank_counterparty(SENDER_ACCT, name="DAYO DEMO"),
)
db.commit()
refs = {k: v.reference for k, v in
        dict(bank=bank, sent=sent, got=got, inbound=inbound).items()}
ada_id, bola_id = ada.id, bola.id
db.close()

# ── LIVE customer request: a card top up from a known install ───────────────
token = create_access_token(subject=str(ada_id))
app_headers = {"Authorization": f"Bearer {token}", "X-Device-Id": DEVICE,
               "X-App-Version": "1.2.8+11", "X-App-Platform": "ios"}
with httpx.Client(base_url=BASE, headers=app_headers) as cust:
    pin_token = cust.post("/auth/pin/verify", json={"pin": PIN}).json()["data"]["pin_token"]
    fund_body = {"amount": "5000.00"}
    r = cust.post("/wallet/fund", json=fund_body,
                  headers={"X-Pin-Token": pin_token, "Idempotency-Key": str(uuid.uuid4())})
    shown = {"Authorization": "Bearer <access-token>", "X-Device-Id": DEVICE,
             "X-App-Version": "1.2.8+11", "X-App-Platform": "ios",
             "X-Pin-Token": "<pin-token>", "Idempotency-Key": "<uuid>"}
    save("customer-card-topup-with-device-header", "POST", "/api/v1/wallet/fund", r,
         body=fund_body, headers=shown)
    refs["topup"] = r.json()["data"]["reference"]

# ── admin ────────────────────────────────────────────────────────────────────
sup = Admin("compliance@facts.example.com", AdminRole.superadmin)
sup.get("list-with-facts-columns", "/transactions", {"limit": 10})
sup.get("filter-counterparty-typed-account-number", "/transactions",
        {"counterparty": BEN_ACCT})
sup.get("filter-counterparty-user-id", "/transactions", {"counterparty": str(bola_id)})
sup.get("filter-direction-in-and-amount-range", "/transactions",
        {"direction": "in", "amount_min": "1000", "amount_max": "45000"})
sup.get("filter-device", "/transactions", {"device_id": DEVICE})
sup.get("filter-reference-list", "/transactions",
        {"references": f"{refs['bank']},{refs['got']}"})
sup.get("detail-bank-transfer-facts", f"/transactions/{refs['bank']}")
sup.get("detail-topup-facts-with-device", f"/transactions/{refs['topup']}")
d = sup.get("detail-inbound-facts", f"/transactions/{refs['inbound']}").json()
sup.get("filter-by-counterparty-key-from-detail", "/transactions",
        {"counterparty": d["data"]["facts"]["counterparty_key"]})
sup.get("error-bad-amount", "/transactions", {"amount_min": "NaN"})
sup.get("error-bad-direction", "/transactions", {"direction": "sideways"})
sup.get("error-bad-counterparty", "/transactions", {"counterparty": "not-a-key"})
sup.get("error-bad-ip", "/transactions", {"ip": "999.1.1.1"})
sup.get("export-csv-superadmin", "/transactions/export", {"direction": "out"})

fin = Admin("finance@facts.example.com", AdminRole.finance)
fin.get("export-csv-finance-no-contacts", "/transactions/export", {"limit": 5})
fin.get("detail-finance-device-and-ip-hidden", f"/transactions/{refs['topup']}")
fin.get("error-finance-device-filter-refused", "/transactions", {"device_id": DEVICE})
spt = Admin("support@facts.example.com", AdminRole.support)
spt.get("export-forbidden-support", "/transactions/export")
