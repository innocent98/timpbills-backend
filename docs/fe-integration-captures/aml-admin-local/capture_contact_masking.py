"""Capture real responses for the "Contact details hidden" section of
docs/fe-integration-guide-admin-security.md (central masking, fix/admin-contact-masking-central).

LOCAL app on a scratch Postgres/Redis only (ADMIN_COOKIE_SECURE=false over http). Usage:
    DATABASE_URL=... REDIS_URL=... PYTHONPATH=. python \
        docs/fe-integration-captures/aml-admin-local/capture_contact_masking.py http://127.0.0.1:18086
Writes ./contact-masking/NN-name.json verbatim EXCEPT secrets (enrol token, TOTP secret,
CSRF value, password) which become <placeholders>. Identities use example.com and an
obviously fake phone number.
"""
import json
import pathlib
import secrets
import sys
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pyotp

from app.core.security import hash_password
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_balance_drift import AnchorBalanceDrift, DriftStatus
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.session import SessionLocal

ROOT = sys.argv[1].rstrip("/") + "/api/v1/admin"
OUT = pathlib.Path(__file__).parent / "contact-masking"
OUT.mkdir(exist_ok=True)
for old in OUT.glob("*.json"):
    old.unlink()
n = 0
PW = secrets.token_urlsafe(18)
REDACT = {"enrol_token": "<enrol-token>", "secret": "<base32-secret>",
          "otpauth_uri": "<otpauth-uri>", "csrf_token": "<csrf-token>"}


def redact(o):
    if isinstance(o, dict):
        return {k: (REDACT[k] if k in REDACT and isinstance(v, str) else redact(v))
                for k, v in o.items()}
    if isinstance(o, list):
        return [redact(v) for v in o]
    return o


def save(name, path, resp):
    global n
    n += 1
    (OUT / f"{n:02d}-{name}.json").write_text(json.dumps(
        {"request": {"method": "GET", "path": "/api/v1/admin" + path, "body": None},
         "response": {"status": resp.status_code, "body": redact(resp.json())}}, indent=2) + "\n")
    print(n, name, resp.status_code, flush=True)


class Admin:
    def __init__(self, email, role):
        db = SessionLocal()
        db.add(AdminUser(email=email, password_hash=hash_password(PW),
                         full_name=email.split("@")[0].title() + " Capture", role=role))
        db.commit()
        db.close()
        self.c = httpx.Client(base_url=ROOT)
        tok = self.c.post("/login", json={"email": email, "password": PW}).json()["data"]["enrol_token"]
        totp = pyotp.TOTP(self.c.post("/2fa/enrol/start", json={"enrol_token": tok}).json()["data"]["secret"])
        self.c.post("/2fa/enrol/confirm", json={"enrol_token": tok, "code": totp.now()})

    def get(self, name, path, **kw):
        r = self.c.get(path, **kw)
        save(name, path, r)
        return r


db = SessionLocal()
cust = User(email="customer@masking.example.com", phone="+2348000000201",
            full_name="Demo Customer", password_hash="x", referral_code="MASKDEMO")
db.add(cust)
db.commit()
db.add(Transaction(user_id=cust.id, reference="MASK-DEMO-1", type=TransactionType.airtime,
                   status=TransactionStatus.success, amount=Decimal("100.00"),
                   fee=Decimal("0.00"), meta={}))
acct = AnchorAccount(user_id=cust.id, status=AnchorAccountStatus.active)
db.add(acct)
db.commit()
now = datetime.now(UTC)
db.add(AnchorBalanceDrift(user_id=cust.id, anchor_account_id=acct.id, status=DriftStatus.open,
                          anchor_available_kobo=150_000, mirror_kobo=100_000, diff_kobo=50_000,
                          first_seen_at=now, last_seen_at=now, passes=3))
db.commit()
db.close()

fin = Admin("finance@masking.example.com", AdminRole.finance)
fin.get("finance-tx-detail-contact-hidden", "/transactions/MASK-DEMO-1")
fin.get("finance-drifts-contact-hidden", "/anchor/drifts")
fin.get("finance-me-own-email-shown", "/me")
sup = Admin("support@masking.example.com", AdminRole.support)
sup.get("support-tx-detail-contact-shown", "/transactions/MASK-DEMO-1")
