"""Capture real responses for the erroneous transfer recall section of
docs/fe-integration-guide-admin-recall.md (AML Task 9).

LOCAL only: a scratch Postgres (already migrated) and Redis. The app is served by
uvicorn INSIDE this process, so the in memory fake Anchor client the app uses can
be given account balances. Usage:

    DATABASE_URL=... REDIS_URL=... SECRET_KEY=... ENVIRONMENT=test \
    FORCE_FAKE_PROVIDERS=true ANCHOR_ENABLED=true ADMIN_COOKIE_SECURE=false \
    PYTHONPATH=. python docs/fe-integration-captures/aml-admin-local/capture_transfer_recall.py

LIVE through the API: every admin call (real password + TOTP sessions) and every
customer report. SEEDED straight into the scratch database: users, their Anchor
accounts and balances, the admin accounts, the original transfers (made with the
real person to person service against the fake Anchor), the bank transfer row and
the two settings. No real provider is called.

Writes ./transfer-recall/NN-name.json verbatim except secrets. Identities use
example.com and obviously fake phone numbers.
"""

import asyncio
import json
import pathlib
import secrets
import threading
import time
import uuid
from decimal import Decimal

import httpx
import pyotp
import uvicorn
from redis.asyncio import Redis

from app.core.config import settings
from app.core.security import create_access_token, hash_password
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.app_setting import AppSetting
from app.db.models.transaction import Transaction
from app.db.models.wallet import Wallet
from app.db.session import SessionLocal
from app.integrations.anchor.factory import select_anchor_client
from app.main import app
from app.services.anchor_money_service import AnchorMoneyService
from app.services.transaction_service import TransactionService
from tests.services.test_anchor_money_service_p2p import MASTER, _mk_user

PORT = 18099
BASE = f"http://127.0.0.1:{PORT}/api/v1"
ROOT = BASE + "/admin"
OUT = pathlib.Path(__file__).parent / "transfer-recall"
OUT.mkdir(exist_ok=True)
for old in OUT.glob("*.json"):
    old.unlink()
n = 0
PW = secrets.token_urlsafe(18)
REDACT = {
    "enrol_token": "<enrol-token>",
    "secret": "<base32-secret>",
    "otpauth_uri": "<otpauth-uri>",
    "csrf_token": "<csrf-token>",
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
    (OUT / f"{n:02d}-{name}.json").write_text(
        json.dumps(
            {
                "request": {"method": method, "path": path, "headers": headers, "body": body},
                "response": {"status": resp.status_code, "body": redact(resp.json())},
            },
            indent=2,
        )
        + "\n"
    )
    print(n, name, resp.status_code, flush=True)
    return resp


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
        self.c = httpx.Client(base_url=ROOT, timeout=30)
        tok = self.c.post("/login", json={"email": email, "password": PW}).json()["data"][
            "enrol_token"
        ]
        secret = self.c.post("/2fa/enrol/start", json={"enrol_token": tok}).json()["data"]["secret"]
        self.c.post(
            "/2fa/enrol/confirm", json={"enrol_token": tok, "code": pyotp.TOTP(secret).now()}
        )
        self.csrf = self.c.cookies.get("admin_csrf")

    def call(self, name, method, path, body=None, params=None):
        r = self.c.request(
            method,
            path,
            json=body,
            params=params,
            headers={"X-CSRF-Token": self.csrf} if method != "GET" else None,
        )
        q = ("?" + str(httpx.QueryParams(params))) if params else ""
        shown = {"X-CSRF-Token": "<csrf-token>"} if method != "GET" else None
        return save(name, method, "/api/v1/admin" + path + q, r, body, shown)


server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning"))
threading.Thread(target=server.run, daemon=True).start()
while not server.started:
    time.sleep(0.1)

fake = select_anchor_client()
fake.add_org_account(MASTER, "MASTER")
fake.set_balance(MASTER, 100_000_000)

db = SessionLocal()
for key, value in (("anchor_rollout", "public"),):
    db.merge(AppSetting(key=key, value=value))
db.commit()


def customer(first, last, n_, balance):
    dep = f"dep-capture-{n_}"
    u = _mk_user(db, first, last, dep, f"55000001{n_:02d}", balance)
    u.email = f"{first.lower()}@recall.example.com"
    u.email_verified = True
    u.phone = f"+23480000005{n_:02d}"  # obviously fake
    db.commit()
    fake.set_balance(dep, int(Decimal(balance) * 100))
    return u.id, dep


ada, ada_dep = customer("Ada", "Demo", 1, "200000.00")
bola, bola_dep = customer("Bola", "Demo", 2, "1000.00")


def send_from(sender, recipient, amount, key):
    async def go():
        redis = Redis.from_url(settings.REDIS_URL, decode_responses=True)
        try:
            return await AnchorMoneyService(db, fake, redis).send_p2p(
                sender_id=sender,
                recipient_id=recipient,
                amount=Decimal(amount),
                narration=None,
                idem_key=key,
            )
        finally:
            await redis.aclose()

    result = asyncio.run(go())
    assert result.outcome.value == "completed", result
    return result.tx_reference


def send(amount, key):
    return send_from(ada, bola, amount, key)


def cust(uid):
    return httpx.Client(
        base_url=BASE,
        timeout=30,
        headers={
            "Authorization": f"Bearer {create_access_token(subject=str(uid))}",
            "X-App-Version": "1.2.8+11",
            "X-App-Platform": "ios",
        },
    )


SHOWN = {
    "Authorization": "Bearer <access-token>",
    "X-App-Version": "1.2.8+11",
    "X-App-Platform": "ios",
}


def report(name, ref, reason="wrong_person", note="I picked the wrong contact"):
    body = {"reason": reason, "note": note}
    r = cust(ada).post(f"/transactions/{ref}/report", json=body)
    save(name, "POST", f"/api/v1/transactions/{ref}/report", r, body, SHOWN)
    return r.json()["data"]["id"]


comp = Admin("comp@recall.example.com", AdminRole.compliance)
boss = Admin("boss@recall.example.com", AdminRole.superadmin)
sup = Admin("support@recall.example.com", AdminRole.support)
fin = Admin("finance@recall.example.com", AdminRole.finance)

# ── 1. a transfer that is held and then reversed ────────────────────────────
ref1 = send("5000.00", "cap-1")
r1 = report("customer-report-201", ref1)
report_body = {"reason": "wrong_person", "note": "again"}
save(
    "customer-report-again-409",
    "POST",
    f"/api/v1/transactions/{ref1}/report",
    cust(ada).post(f"/transactions/{ref1}/report", json=report_body),
    report_body,
    SHOWN,
)
comp.call("list-open", "GET", "/transfer-reports", params={"status": "open"})
P = f"/transfer-reports/{r1}"
comp.call("detail-compliance", "GET", P)
sup.call("detail-support", "GET", P)
fin.call("detail-finance-403", "GET", P)
comp.call(
    "status-investigating",
    "POST",
    f"{P}/status",
    {"status": "investigating", "note": "Called the sender"},
)
comp.call(
    "status-unknown-case-404",
    "POST",
    f"{P}/status",
    {"status": "investigating", "case_id": str(uuid.uuid4())},
)
sup.call("contact-recipient", "POST", f"{P}/contact-recipient", {})
sup.call("contact-again-409", "POST", f"{P}/contact-recipient", {})
hold_body = {"note": "Wrong person, money still there", "confirmed_unintended_recipient": True}
sup.call("hold-support-403", "POST", f"{P}/hold", hold_body)
comp.call(
    "hold-not-confirmed",
    "POST",
    f"{P}/hold",
    {**hold_body, "confirmed_unintended_recipient": False},
)
comp.call("hold-too-high-409", "POST", f"{P}/hold", {**hold_body, "amount": "9999.00"})
comp.call("hold-placed", "POST", f"{P}/hold", hold_body)
comp.call("hold-again-409", "POST", f"{P}/hold", hold_body)
comp.call("resolve-with-hold-409", "POST", f"{P}/resolve", {"resolution_note": "done"})
decision = {"resolution_code": "forced_reversal", "note": "Recipient agreed on a call"}
comp.call("decision-forced-disabled-409", "POST", f"{P}/decision", decision)
db.merge(AppSetting(key="recall_forced_reversal_enabled", value="true"))
db.commit()
pending = comp.call("decision-forced-202", "POST", f"{P}/decision", decision).json()["data"]
approval = pending.get("approval", pending)["id"]
comp.call("detail-pending-approval", "GET", P)
comp.call(
    "decision-while-pending-409",
    "POST",
    f"{P}/decision",
    {"resolution_code": "no_action", "note": "change of mind"},
)
comp.call("approve-own-403", "POST", f"/approvals/{approval}/approve", {})
boss.call("approve-second-person", "POST", f"/approvals/{approval}/approve", {"reason": "Checked"})
comp.call("approve-again-409", "POST", f"/approvals/{approval}/approve", {})
comp.call("detail-reversed", "GET", P)
comp.call("decision-resolved-409", "POST", f"{P}/decision", decision)

# ── 2. the recipient already spent it ───────────────────────────────────────
ref2 = send("4000.00", "cap-2")
r2 = report("customer-report-second-201", ref2)
P = f"/transfer-reports/{r2}"
db.query(Wallet).filter(Wallet.user_id == bola).update({"balance": Decimal("300.00")})
db.commit()
comp.call("detail-funds-spent", "GET", P)
comp.call("decision-forced-funds-spent-409", "POST", f"{P}/decision", decision)
comp.call("hold-exceeds-balance-409", "POST", f"{P}/hold", hold_body)
comp.call(
    "decision-no-action",
    "POST",
    f"{P}/decision",
    {"resolution_code": "no_action", "note": "Money already spent"},
)

# ── 3. Anchor refuses the reversal ──────────────────────────────────────────
db.query(Wallet).filter(Wallet.user_id == bola).update({"balance": Decimal("20000.00")})
db.commit()
fake.set_balance(bola_dep, 2_000_000)
ref3 = send("3000.00", "cap-3")
r3 = report("customer-report-third-201", ref3)
P = f"/transfer-reports/{r3}"
pending = comp.call("decision-forced-third-202", "POST", f"{P}/decision", decision).json()["data"]
approval = pending.get("approval", pending)["id"]
fake.freeze_destination(ada_dep)
boss.call("approve-provider-refuses", "POST", f"/approvals/{approval}/approve", {})
comp.call("detail-reversal-failed", "GET", P)

# ── 3b. the recipient sent the money back by themselves ────────────────────
fake.frozen_destination.discard(ada_dep)
db.query(Wallet).filter(Wallet.user_id == bola).update({"balance": Decimal("20000.00")})
db.commit()
fake.set_balance(bola_dep, 2_000_000)
ref5 = send("1500.00", "cap-5")
r5 = report("customer-report-sent-back-201", ref5)
P = f"/transfer-reports/{r5}"
back = send_from(bola, ada, "1500.00", "cap-5-back")
comp.call("detail-already-returned", "GET", P)
comp.call("decision-forced-already-returned-409", "POST", f"{P}/decision", decision)
comp.call("hold-already-returned-409", "POST", f"{P}/hold", hold_body)
comp.call(
    "decision-returned-bad-reference",
    "POST",
    f"{P}/decision",
    {"resolution_code": "returned_by_recipient", "note": "Sent back", "return_reference": ref5},
)
comp.call(
    "decision-returned-by-recipient",
    "POST",
    f"{P}/decision",
    {"resolution_code": "returned_by_recipient", "note": "Sent back", "return_reference": back},
)

# ── 4. money left to another bank ───────────────────────────────────────────
tx = TransactionService(db=db).create(
    user_id=ada,
    type=TransactionType.bank_transfer,
    amount=Decimal("2500.00"),
    meta={"account_name": "Some Person", "bank_name": "Other Bank"},
)
tx.status = TransactionStatus.success
db.commit()
r4 = report("customer-report-bank-201", tx.reference, "wrong_person", "Wrong account")
P = f"/transfer-reports/{r4}"
comp.call("detail-external-bank", "GET", P)
comp.call("hold-external-409", "POST", f"{P}/hold", hold_body)
comp.call("contact-external-409", "POST", f"{P}/contact-recipient", {})
comp.call("decision-forced-external-409", "POST", f"{P}/decision", decision)
comp.call(
    "decision-referred",
    "POST",
    f"{P}/decision",
    {"resolution_code": "referred_to_anchor", "note": "Sent to Anchor"},
)
comp.call("list-all", "GET", "/transfer-reports")
comp.call("list-overdue", "GET", "/transfer-reports", params={"overdue": "true"})

server.should_exit = True
db.close()
db_count = SessionLocal()
print("transactions", db_count.query(Transaction).count())
db_count.close()
