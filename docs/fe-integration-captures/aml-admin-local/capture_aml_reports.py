"""Capture real responses for the reporting section (AML Task 11) of
docs/fe-integration-guide-admin-aml.md.

LOCAL app on a scratch Postgres/Redis only. Usage:
    DATABASE_URL=... REDIS_URL=... SECRET_KEY=... PYTHONPATH=. \\
        python docs/fe-integration-captures/aml-admin-local/capture_aml_reports.py http://127.0.0.1:18091
Writes ./cases/NN-name.json verbatim EXCEPT secrets: tokens, TOTP secret, recovery codes,
passwords and CSRF values become <placeholders>. Identities use example.com.

NOT HTTP calls, labelled in the guide: the AML alert, the customer BVN (a placeholder,
encrypted with the run's throwaway PII key) and the transactions are inserted straight into
the database. No money moves; there is no provider here. The HTML export is saved as status,
headers and its first characters. Everything else is a real HTTP response.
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
from app.db.models.aml_alert import AmlAlert

BASE = sys.argv[1].rstrip("/") + "/api/v1/admin"
OUT = pathlib.Path(__file__).parent / "reports"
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

    def upload(self, name, path, filename, data, mime):
        r = self.c.post(path, files={"file": (filename, data, mime)}, headers={"X-CSRF-Token": self.csrf})
        save(name, "POST", path, {"file": f"<{mime}, {len(data)} bytes, multipart field file>"}, r)
        return r

    def download(self, name, path):
        global n
        r = self.c.get(path)
        n += 1
        keep = ("content-type", "content-disposition", "cache-control", "x-content-type-options")
        (OUT / f"{n:02d}-{name}.json").write_text(
            json.dumps(
                {
                    "request": {"method": "GET", "path": "/api/v1/admin" + path, "body": None},
                    "response": {
                        "status": r.status_code,
                        "headers": {k: r.headers.get(k) for k in keep},
                        "body": f"<{len(r.content)} bytes: the uploaded file, not stored here>",
                    },
                },
                indent=2,
            )
            + "\n"
        )
        print(n, name, r.status_code, flush=True)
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



def alert_for(user: User) -> str:
    """NOT an HTTP call: the engine (Task 7) is not built, so the alert is inserted."""
    db = SessionLocal()
    a = AmlAlert(rule_code="R13", user_id=user.id, severity="high", dedupe_key=uuid4().hex,
                 context={"source": "capture placeholder"})
    db.add(a)
    db.commit()
    aid = str(a.id)
    db.close()
    return aid



from datetime import UTC, datetime, timedelta  # noqa: E402

from app.core.pii_crypto import encrypt_pii  # noqa: E402
from app.db.models._enums import TransactionStatus, TransactionType  # noqa: E402
from app.db.models.transaction import Transaction  # noqa: E402

BVN = "22200000000"  # placeholder, not a real BVN


def seed_subject(u: User) -> None:
    """NOT an HTTP call: placeholder BVN, DOB and address on the customer."""
    db = SessionLocal()
    row = db.get(User, u.id)
    row.bvn_ciphertext = encrypt_pii(BVN)
    row.address = "1 Placeholder Street, Lagos"
    db.commit()
    db.close()


def tx(u: User, amount: str, when: datetime, status=TransactionStatus.success) -> str:
    """NOT an HTTP call and no money moves: a ledger row inserted for the report."""
    db = SessionLocal()
    t = Transaction(user_id=u.id, reference=f"CAP{uuid4().hex[:10].upper()}",
                    type=TransactionType.p2p_sent, status=status, amount=Decimal(amount), meta={})
    t.created_at = when
    db.add(t)
    db.commit()
    ref = t.reference
    db.close()
    return ref


def html(name, path):
    global n
    r = comp.c.get(path)
    n += 1
    keep = ("content-type", "cache-control", "x-content-type-options", "content-security-policy")
    (OUT / f"{n:02d}-{name}.json").write_text(
        json.dumps(
            {
                "request": {"method": "GET", "path": "/api/v1/admin" + path, "body": None},
                "response": {
                    "status": r.status_code,
                    "headers": {k: r.headers.get(k) for k in keep},
                    "body_start": r.text[:400],
                    "body_note": f"<{len(r.content)} bytes of HTML in all>",
                },
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n"
    )
    print(n, name, r.status_code, flush=True)


comp = Admin("compliance@reports.example.com", AdminRole.compliance)
sup = Admin("support@reports.example.com", AdminRole.support)
ada = customer("Ada Placeholder")
seed_subject(ada)
now = datetime.now(UTC)
day = datetime(now.year, now.month, 1, 10, tzinfo=UTC)
refs = {
    "below": tx(ada, "4999999.99", day),
    "at": tx(ada, "5000000.00", day),
    "above": tx(ada, "7250000.00", day + timedelta(hours=2)),
    "failed": tx(ada, "9000000.00", day, TransactionStatus.failed),
}
aid = alert_for(ada)

r = comp.req("case-open", "POST", "/aml/cases",
             {"user_id": str(ada.id), "source": "alert", "alert_ids": [aid],
              "note": "Large amounts pass straight through to new accounts."})
cid = r.json()["data"]["id"]
comp.req("case-link-tx", "POST", f"/aml/cases/{cid}/links",
         {"link_type": "transaction", "target_id": refs["above"]})
sup.req("support-cannot-export-str", "GET", f"/aml/cases/{cid}/str-export")
comp.step_up()
comp.req("str-export-json", "GET", f"/aml/cases/{cid}/str-export")
html("str-export-html", f"/aml/cases/{cid}/str-export?format=html")
comp.req("str-filed-before-suspicion", "POST", f"/aml/cases/{cid}/str-filed",
         {"str_reference": "GOAML-PLACEHOLDER-0001"})
comp.req("case-suspicion", "POST", f"/aml/cases/{cid}/suspicion",
         {"reason": "Funds pass straight through to new accounts"})
comp.req("str-filed-bad-reference", "POST", f"/aml/cases/{cid}/str-filed",
         {"str_reference": "<script>"})
comp.req("str-filed", "POST", f"/aml/cases/{cid}/str-filed",
         {"str_reference": "GOAML-PLACEHOLDER-0001"})
comp.req("str-filed-again", "POST", f"/aml/cases/{cid}/str-filed",
         {"str_reference": "GOAML-PLACEHOLDER-0002"})
d0 = day.date().isoformat()
d1 = (day + timedelta(days=1)).date().isoformat()
comp.req("ctr", "GET", f"/aml/reports/ctr?from={d0}&to={d1}")
comp.req("ctr-inverted-range", "GET", f"/aml/reports/ctr?from={d1}&to={d0}")
comp.req("summary", "GET", f"/aml/reports/summary?month={now:%Y-%m}")
comp.req("summary-bad-month", "GET", "/aml/reports/summary?month=2026-13")
sup.req("support-cannot-see-summary", "GET", f"/aml/reports/summary?month={now:%Y-%m}")
print("done:", n, "captures")
