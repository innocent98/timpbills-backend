"""Capture real responses for the watch list and screening section (AML Task 10) of
docs/fe-integration-guide-admin-aml.md.

LOCAL app on a scratch Postgres/Redis only. Usage:
    DATABASE_URL=... REDIS_URL=... SECRET_KEY=... PYTHONPATH=. \\
        python docs/fe-integration-captures/aml-admin-local/capture_aml_screening.py http://127.0.0.1:18091
Writes ./screening/NN-name.json verbatim EXCEPT secrets: tokens, TOTP secret, recovery codes,
passwords and CSRF values become <placeholders>. Identities use example.com.

One step is NOT an HTTP call and is labelled in the guide: the customer's payment that the
watch list stops is made by calling ``TransactionGate.check`` in this process against the same
database (the customer side 423 ``TRANSFER_UNDER_REVIEW`` is the Task 6b shape, already captured
in ``transaction-holds/``). Everything the console sees afterwards is a real HTTP response.
"""

import json
import pathlib
import secrets
import sys
import time
from decimal import Decimal
from uuid import uuid4

import httpx
import pyotp

from app.core.config import settings
from app.core.security import hash_password
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.user import KycLevel, User
from app.db.session import SessionLocal
from app.services.transaction_facts_service import bank_key
from app.services.transaction_gate import TransactionGate

BASE = sys.argv[1].rstrip("/") + "/api/v1/admin"
OUT = pathlib.Path(__file__).parent / "screening"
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
    "password": "<generated per run>",
    "code": "<6-digit-code>",
}
# Made-up account number used only on this scratch database (placeholder, not a real account).
LISTED_ACCOUNT = "0000012345"


def redact(o, top=True):
    if isinstance(o, dict) and top and isinstance(o.get("error"), dict):
        return {**{k: redact(v, False) for k, v in o.items() if k != "error"}, "error": o["error"]}
    if isinstance(o, dict):
        return {
            k: (
                ["<recovery-code>"] * len(v)
                if k == "recovery_codes" and isinstance(v, list)
                else REDACT[k]
                if k in REDACT and not isinstance(v, (dict, list)) and v is not None
                else redact(v, False)
            )
            for k, v in o.items()
        }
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
    (OUT / f"{n:02d}-{name}.json").write_text(
        json.dumps(
            {
                "request": {"method": method, "path": "/api/v1/admin" + path, "body": redact(body)},
                "response": {"status": resp.status_code, "body": redact(rbody)},
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n"
    )
    print(n, name, resp.status_code, flush=True)


class Admin:
    # Each TOTP use must be a step not used before (no replay) and within one step of the
    # clock, so a step-up takes the next 30 s step, waiting for the clock when it must.

    def __init__(self, email, role):
        db = SessionLocal()
        db.query(AdminUser).filter(AdminUser.email == email).delete()
        db.commit()
        a = AdminUser(
            email=email,
            password_hash=hash_password(PW),
            full_name=email.split("@")[0].title() + " Capture",
            role=role,
        )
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
        self.last = int(time.time() // 30)
        self.sid = self.c.cookies.get(settings.ADMIN_SESSION_COOKIE_NAME)

    def req(self, name, method, path, body=None):
        h = {"X-CSRF-Token": self.csrf} if method != "GET" else {}
        r = self.c.request(method, path, json=body, headers=h)
        save(name, method, path, body, r)
        return r

    def step_up(self):
        while self.last >= int(time.time() // 30) + 1:
            time.sleep(2)
        self.last = int(time.time() // 30) + 1
        r = self.c.post(
            "/2fa/step-up",
            json={"code": self.totp.at(self.last * 30)},
            headers={"X-CSRF-Token": self.csrf},
        )
        assert r.status_code == 200, r.text


def customer(name: str) -> User:
    db = SessionLocal()
    u = User(
        email=f"{uuid4().hex[:8]}@capture.example.com",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name=name,
        password_hash=hash_password(PW),
        kyc_level=KycLevel.tier_2,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    db.expunge(u)
    db.close()
    return u


boss = Admin("boss@screening.example.com", AdminRole.superadmin)
comp = Admin("compliance@screening.example.com", AdminRole.compliance)
sup = Admin("support@screening.example.com", AdminRole.support)

# ── watch list: request, approve ──────────────────────────────────────────
comp.req("watchlist-empty", "GET", "/aml/watchlist")
add_body = {
    "kind": "account",
    "value": LISTED_ACCOUNT,
    "list_type": "law_enforcement",
    "note": "Account named in a police letter",
    "subject": "Police letter ref 0001 (placeholder)",
    "reason": "Police letter received today",
}
r = comp.req("watchlist-add-requested", "POST", "/aml/watchlist", add_body)
add_aid = r.json()["data"]["approval"]["id"]
comp.req("watchlist-add-same-again", "POST", "/aml/watchlist", add_body)
comp.req(
    "watchlist-add-bad-value",
    "POST",
    "/aml/watchlist",
    {**add_body, "value": "12"},
)
sup.req("support-cannot-see-watchlist", "GET", "/aml/watchlist")
comp.req("compliance-cannot-approve", "POST", f"/approvals/{add_aid}/approve", {})
boss.req("boss-approves-add", "POST", f"/approvals/{add_aid}/approve", {"reason": "Letter checked"})
r = comp.req("watchlist-after-add", "GET", "/aml/watchlist?status=active")
entry_id = r.json()["data"]["items"][0]["id"]
comp.req("watchlist-add-already-listed", "POST", "/aml/watchlist", {**add_body, "note": "again"})

# ── a customer pays the listed account (in process, see the docstring) ─────
payer = customer("Capture Payer")
db = SessionLocal()
decision = TransactionGate(db).check(
    user_id=payer.id,
    rail="bank",
    amount=Decimal("25000.00"),
    counterparty_key=bank_key(LISTED_ACCOUNT),
    counterparty_name="Listed Account Holder",
)
db.close()
print("gate outcome:", decision.outcome)
assert decision.outcome == "hold", decision

# ── what the console sees ──────────────────────────────────────────────────
r = comp.req("screening-open-queue", "GET", "/aml/screening?resolution=open")
result_id = r.json()["data"]["items"][0]["id"]
comp.req("screening-one", "GET", f"/aml/screening/{result_id}")
comp.req("holds-queue-shows-watchlist-hold", "GET", "/holds?kind=payment&status=pending")
comp.req("screening-bad-filter", "GET", "/aml/screening?outcome=bogus")
sup.req("support-cannot-see-screening", "GET", "/aml/screening")

# ── resolve ───────────────────────────────────────────────────────────────
# Sign-in counts as a fresh second factor for 5 minutes, so no extra step-up is needed here.
comp.req(
    "resolve-confirmed",
    "POST",
    f"/aml/screening/{result_id}/resolve",
    {"resolution": "confirmed", "note": "Same account as the letter"},
)
comp.req(
    "resolve-again",
    "POST",
    f"/aml/screening/{result_id}/resolve",
    {"resolution": "false_positive", "note": "Changed my mind"},
)
comp.req(
    "resolve-bad-value",
    "POST",
    f"/aml/screening/{result_id}/resolve",
    {"resolution": "maybe", "note": "abc"},
)

# ── remove ────────────────────────────────────────────────────────────────
r = comp.req(
    "watchlist-remove-requested",
    "POST",
    f"/aml/watchlist/{entry_id}/remove",
    {"reason": "Police letter withdrawn"},
)
rm_aid = r.json()["data"]["approval"]["id"]
boss.req("boss-approves-remove", "POST", f"/approvals/{rm_aid}/approve", {})
comp.req("watchlist-removed", "GET", "/aml/watchlist?status=removed")
comp.req(
    "watchlist-remove-unknown",
    "POST",
    f"/aml/watchlist/{uuid4()}/remove",
    {"reason": "No such entry"},
)
print("done:", n, "captures")
