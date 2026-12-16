"""Capture real responses for the monitoring rules and alerts section (AML Task 7)
of docs/fe-integration-guide-admin-aml.md.

LOCAL app on a scratch Postgres/Redis only, run against a freshly migrated database:
    DATABASE_URL=... REDIS_URL=... SECRET_KEY=... PYTHONPATH=. \\
        python docs/fe-integration-captures/aml-admin-local/capture_aml_alerts.py http://127.0.0.1:18091
Writes ./alerts/NN-name.json verbatim EXCEPT secrets: tokens, TOTP secret, recovery
codes, passwords and CSRF values become <placeholders>. Identities use example.com.

Two steps are NOT HTTP calls and are labelled in the guide: the customer's
transactions are inserted straight into the scratch database, and the engine is run
in this process (``Engine.run``) instead of waiting for the Celery beat.
"""

import json
import pathlib
import re
import secrets
import sys
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import httpx
import pyotp

from app.core.config import settings
from app.core.security import hash_password
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.transaction import Transaction
from app.db.models.transaction_fact import TransactionFact
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.db.session import SessionLocal
from app.services.aml.engine import Engine
from app.services.transaction_facts_service import DIRECTION_BY_TYPE, bank_key

BASE = sys.argv[1].rstrip("/") + "/api/v1/admin"
OUT = pathlib.Path(__file__).parent / "alerts"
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


def redact(o, top=True):
    if isinstance(o, dict) and top and isinstance(o.get("error"), dict):
        return {**{k: redact(v, False) for k, v in o.items() if k != "error"}, "error": o["error"]}
    if isinstance(o, dict):
        return {
            k: (
                ["<recovery-code>"] * len(v)
                if k == "recovery_codes" and isinstance(v, list)
                else REDACT[k]
                if k in REDACT
                and not isinstance(v, (dict, list))
                and v is not None
                # ``code`` is also the rule code; mask it only when it is a one time code.
                and (k != "code" or re.fullmatch(r"\d{6}", str(v)))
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


def customer(name: str, age_days: int) -> str:
    db = SessionLocal()
    u = User(
        email=f"{uuid4().hex[:8]}@capture.example.com",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name=name,
        password_hash=hash_password(PW),
        kyc_level=KycLevel.tier_3,
        created_at=datetime.now(UTC) - timedelta(days=age_days),
    )
    db.add(u)
    db.commit()
    db.add(Wallet(user_id=u.id, balance=Decimal("250000.00"), balance_cap=Decimal("500000.00")))
    db.commit()
    uid = u.id
    db.close()
    return uid


def money(uid, amount, minutes_ago, tx_type, account: str, name: str) -> None:
    db = SessionLocal()
    at = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    row = Transaction(
        user_id=uid,
        reference="TPCAP" + uuid4().hex[:12],
        type=tx_type,
        status=TransactionStatus.success,
        amount=Decimal(amount),
        created_at=at,
    )
    db.add(row)
    db.flush()
    db.add(
        TransactionFact(
            transaction_id=row.id,
            user_id=uid,
            created_at=at,
            direction=DIRECTION_BY_TYPE[tx_type],
            counterparty_key=bank_key(account),
            counterparty_name=name,
        )
    )
    db.commit()
    db.close()


boss = Admin("boss@alerts.example.com", AdminRole.superadmin)
comp = Admin("compliance@alerts.example.com", AdminRole.compliance)
sup = Admin("support@alerts.example.com", AdminRole.support)

# ── rules, and switching the engine to shadow then live ───────────────────
comp.req("rules-engine-off", "GET", "/aml/rules")
sup.req("support-cannot-see-rules", "GET", "/aml/rules")
comp.req("alerts-empty", "GET", "/aml/alerts")
r = comp.req(
    "engine-mode-shadow-requested",
    "PUT",
    "/settings/aml_engine_mode",
    {"value": "shadow", "reason": "Start the seven day shadow run"},
)
if r.status_code == 403:  # only settings roles may ask; compliance asks here
    raise SystemExit(r.text)
aid = r.json()["data"]["approval"]["id"]
boss.req("boss-approves-shadow", "POST", f"/approvals/{aid}/approve", {"reason": "Agreed"})

# ── a customer who receives large sums and sends them straight on ─────────
# Made-up account numbers used only on this scratch database (placeholders).
mule = customer("Capture Passthrough", age_days=6)
for days in (4, 2, 0):
    start = days * 24 * 60 + 90
    money(mule, "600000.00", start, TransactionType.wallet_funding, "0000000001", "Sender One")
    money(mule, "550000.00", start - 20, TransactionType.bank_transfer, "0000000002", "Payee Two")
busy = customer("Capture Busy", age_days=60)
for i in range(10):
    money(busy, "1500.00", 2 + i * 4, TransactionType.p2p_sent, "0000000003", "Friend")
db = SessionLocal()
report = Engine.run(db)
print("engine:", report.mode, len(report.raised), report.failed_rules)
db.close()

# ── the queue ─────────────────────────────────────────────────────────────
r = comp.req("alerts-queue", "GET", "/aml/alerts")
items = r.json()["data"]["items"]
high = next(i for i in items if i["severity"] == "high" and i["rule_code"] == "R04")
other = next(i for i in items if i["id"] != high["id"])
comp.req("alerts-filtered", "GET", "/aml/alerts?severity=high&status=open&shadow=true")
comp.req("alerts-bad-filter", "GET", "/aml/alerts?status=bogus")
sup.req("support-cannot-see-alerts", "GET", "/aml/alerts")
comp.req("alert-detail", "GET", f"/aml/alerts/{high['id']}")
comp.req("alert-unknown", "GET", f"/aml/alerts/{uuid4()}")

# ── work an alert ─────────────────────────────────────────────────────────
url = f"/aml/alerts/{high['id']}"
comp.req("alert-assign-and-review", "PATCH", url, {"status": "in_review", "assigned_to": comp.id})
comp.req("alert-close-without-note", "PATCH", url, {"status": "closed_no_action"})
comp.req("alert-note-without-close", "PATCH", url, {"closing_note": "Looks fine"})
comp.req("alert-nothing-to-change", "PATCH", url, {"status": "in_review"})
comp.req("alert-bad-assignee", "PATCH", url, {"assigned_to": sup.id})
comp.req("alert-escalate-not-allowed", "PATCH", url, {"status": "escalated"})
comp.req(
    "alert-closed",
    "PATCH",
    f"/aml/alerts/{other['id']}",
    {"status": "closed_false_positive", "closing_note": "Checked with the customer"},
)
comp.req("alert-closed-again", "PATCH", f"/aml/alerts/{other['id']}", {"status": "in_review"})
comp.req("user-timeline-with-alerts", "GET", f"/users/{mule}/timeline?limit=6")

# ── change a threshold ────────────────────────────────────────────────────
change = {"params": {"per_hour": 8}, "reason": "Catch bursts earlier"}
r = comp.req("rule-change-requested", "PUT", "/aml/rules/R01", change)
rule_aid = r.json()["data"]["approval"]["id"]
comp.req("rule-change-same-again", "PUT", "/aml/rules/R01", change)
comp.req("compliance-cannot-approve-rule", "POST", f"/approvals/{rule_aid}/approve", {})
comp.req(
    "rule-invalid",
    "PUT",
    "/aml/rules/R01",
    {"params": {"per_hour": 1}, "reason": "abc"},
)
comp.req("rule-cannot-hold", "PUT", "/aml/rules/R01", {"action": "hold", "reason": "abc"})
comp.req("rule-unchanged", "PUT", "/aml/rules/R02", {"enabled": True, "reason": "abc"})
comp.req("rule-unknown", "PUT", "/aml/rules/R99", {"enabled": False, "reason": "abc"})
boss.req("boss-approves-rule", "POST", f"/approvals/{rule_aid}/approve", {})
comp.req("rules-after-change", "GET", "/aml/rules")
print("done:", n, "captures")
