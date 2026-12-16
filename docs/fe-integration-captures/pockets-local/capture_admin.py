"""Capture the admin read of a user's savings pockets (plan Task P5).

LOCAL app on a scratch Postgres/Redis, FORCE_FAKE_PROVIDERS=true,
POCKETS_ENABLED=true, ADMIN_COOKIE_SECURE=false (plain http). Usage:

    DATABASE_URL=... REDIS_URL=... PYTHONPATH=. python \\
        docs/fe-integration-captures/pockets-local/capture_admin.py http://127.0.0.1:18091

The customer's pockets are made LIVE through the customer API (create, add
money, move back, delete). Admins sign in with a real password and TOTP, as
in the AML captures. Writes ./captures-admin/NN-name.json; secrets become
<placeholders>; identities are example.com and obviously fake numbers.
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
OUT = pathlib.Path(__file__).parent / "captures-admin"
OUT.mkdir(exist_ok=True)
for old in OUT.glob("*.json"):
    old.unlink()
n = 0
PW = secrets.token_urlsafe(18)
PIN = "".join(str(d) for d in (4, 9, 2, 7))
RUN = uuid.uuid4().hex[:6]
FAKE = int(RUN, 16) % 10_000


def save(name, method, path, resp):
    global n
    n += 1
    (OUT / f"{n:02d}-{name}.json").write_text(
        json.dumps(
            {
                "request": {"method": method, "path": path, "headers": None, "body": None},
                "response": {"status": resp.status_code, "body": resp.json()},
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n"
    )
    print(n, name, resp.status_code, flush=True)


class Admin:
    def __init__(self, role):
        email = f"{role.value}.{RUN}@pockets.example.com"
        db = SessionLocal()
        db.add(AdminUser(email=email, password_hash=hash_password(PW),
                         full_name=f"{role.value.title()} Capture", role=role))
        db.commit()
        db.close()
        self.c = httpx.Client(base_url=BASE + "/admin", timeout=30)
        tok = self.c.post("/login", json={"email": email, "password": PW}).json()["data"][
            "enrol_token"]
        secret = self.c.post("/2fa/enrol/start", json={"enrol_token": tok}).json()["data"][
            "secret"]
        self.c.post("/2fa/enrol/confirm",
                    json={"enrol_token": tok, "code": pyotp.TOTP(secret).now()})

    def get(self, name, path):
        save(name, "GET", "/api/v1/admin" + path, self.c.get(path))


# ── a customer with pockets, made through the customer API ───────────────────
db = SessionLocal()
u = User(email=f"dayo.{RUN}@pockets.example.com", phone=f"+23480000{FAKE:04d}4",
         full_name="Dayo Demo", password_hash="x", referral_code=f"PA{RUN.upper()}",
         kyc_level=KycLevel.tier_2, email_verified=True, is_phone_verified=True,
         pin_hash=hash_pin(PIN), is_active=True)
db.add(u)
db.commit()
db.add(Wallet(user_id=u.id, balance=Decimal("30000.00"), balance_cap=Decimal("500000.00"),
              provider=WalletProvider.anchor))
db.commit()
uid = u.id
db.close()

c = httpx.Client(base_url=BASE, timeout=30, headers={
    "Authorization": f"Bearer {create_access_token(subject=str(uid))}",
    "X-App-Version": "1.3.0+20", "X-App-Platform": "ios"})
pin = c.post("/auth/pin/verify", json={"pin": PIN}).json()["data"]["pin_token"]


def key():
    return {"Idempotency-Key": str(uuid.uuid4())}


rent = c.post("/pockets", json={"name": "Rent", "target_amount": "50000", "colour": "green"},
              headers=key()).json()["data"]["pocket"]
trip = c.post("/pockets", json={"name": "Trip", "target_amount": "20000", "colour": "violet"},
              headers=key()).json()["data"]["pocket"]
c.post(f"/pockets/{rent['id']}/deposits", json={"amount": "8000"}, headers={**key(), "X-Pin-Token": pin})
c.post(f"/pockets/{rent['id']}/withdrawals", json={"amount": "1500"}, headers=key())
c.post(f"/pockets/{trip['id']}/deposits", json={"amount": "2000"}, headers={**key(), "X-Pin-Token": pin})
c.delete(f"/pockets/{trip['id']}")

# ── admin reads ──────────────────────────────────────────────────────────────
Admin(AdminRole.support).get("support-reads-pockets", f"/users/{uid}/pockets")
Admin(AdminRole.finance).get("finance-forbidden-403", f"/users/{uid}/pockets")
comp = Admin(AdminRole.compliance)
comp.get("unknown-user-404", f"/users/{uuid.uuid4()}/pockets")
comp.get("compliance-reads-pockets-entries-2", f"/users/{uid}/pockets?entries=2")
