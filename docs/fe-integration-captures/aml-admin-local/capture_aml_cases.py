"""Capture real responses for the cases and risk rating section (AML Task 8) of
docs/fe-integration-guide-admin-aml.md.

LOCAL app on a scratch Postgres/Redis only. Usage:
    DATABASE_URL=... REDIS_URL=... SECRET_KEY=... PYTHONPATH=. \\
        python docs/fe-integration-captures/aml-admin-local/capture_aml_cases.py http://127.0.0.1:18091
Writes ./cases/NN-name.json verbatim EXCEPT secrets: tokens, TOTP secret, recovery codes,
passwords and CSRF values become <placeholders>. Identities use example.com.

Two steps are NOT HTTP calls and are labelled in the guide: the AML alert that gets linked
is inserted straight into the database (the alert engine, Task 7, is not built), and an
attachment download is saved as its status and headers only (the body is the uploaded
placeholder PDF). Everything else is a real HTTP response.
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
OUT = pathlib.Path(__file__).parent / "cases"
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


PDF = b"%PDF-1.4\n% capture placeholder, not a real document\n" + b"0" * 64

boss = Admin("boss@cases.example.com", AdminRole.superadmin)
comp = Admin("compliance@cases.example.com", AdminRole.compliance)
sup = Admin("support@cases.example.com", AdminRole.support)
ada = customer("Ada Placeholder")
ben = customer("Ben Placeholder")
cy = customer("Cy Placeholder")

# ── open and read ─────────────────────────────────────────────────────────
comp.req("cases-empty", "GET", "/aml/cases?status=active")
sup.req("support-cannot-list-cases", "GET", "/aml/cases")
alert_id = alert_for(ada)
r = comp.req(
    "case-open",
    "POST",
    "/aml/cases",
    {"user_id": str(ada.id), "source": "alert", "alert_ids": [alert_id],
     "note": "Screening match on the customer, opened for review"},
)
cid = r.json()["data"]["id"]
comp.req("case-open-unknown-user", "POST", "/aml/cases", {"user_id": str(uuid4()), "source": "manual"})
comp.req("case-open-alert-in-other-case", "POST", "/aml/cases",
         {"user_id": str(ada.id), "source": "alert", "alert_ids": [alert_id]})
comp.req("case-list", "GET", "/aml/cases?status=active&assigned_to=me")
comp.req("case-detail", "GET", f"/aml/cases/{cid}")

# ── work it ───────────────────────────────────────────────────────────────
comp.req("case-patch-investigating", "PATCH", f"/aml/cases/{cid}",
         {"status": "investigating", "reason": "Started the review"})
comp.req("case-patch-assign-to-support", "PATCH", f"/aml/cases/{cid}",
         {"assigned_to": sup.id, "reason": "Hand over"})
comp.req("case-patch-close-refused", "PATCH", f"/aml/cases/{cid}",
         {"status": "closed", "reason": "Done"})
comp.req("case-note", "POST", f"/aml/cases/{cid}/notes",
         {"body": "Called the bank: the sender account is a known mule."})
second_alert = alert_for(ada)
comp.req("case-link-alert", "POST", f"/aml/cases/{cid}/links",
         {"link_type": "alert", "target_id": second_alert})
comp.req("case-link-same-again", "POST", f"/aml/cases/{cid}/links",
         {"link_type": "alert", "target_id": second_alert})
r = comp.upload("case-attach-pdf", f"/aml/cases/{cid}/attachments", "bank letter.pdf", PDF,
                "application/pdf")
att_id = r.json()["data"]["id"]
comp.upload("case-attach-wrong-type", f"/aml/cases/{cid}/attachments", "photo.png",
            b"GIF89a placeholder", "image/png")
comp.upload("case-attach-too-large", f"/aml/cases/{cid}/attachments", "big.pdf",
            b"%PDF-1.4\n" + b"0" * (5 * 1024 * 1024), "application/pdf")
comp.download("case-attachment-download", f"/aml/cases/{cid}/attachments/{att_id}")
sup.req("support-cannot-read-case-notes", "GET", f"/notes?target_type=case&target_id={cid}")
comp.req("case-suspicion", "POST", f"/aml/cases/{cid}/suspicion",
         {"reason": "Funds pass straight through to new accounts"})
comp.req("case-suspicion-again", "POST", f"/aml/cases/{cid}/suspicion",
         {"reason": "Funds pass straight through to new accounts"})

# ── decide ────────────────────────────────────────────────────────────────
comp.req("case-decide-no-reason", "POST", f"/aml/cases/{cid}/decision",
         {"decision": "clear", "reason": ""})
comp.req("case-decide-restrict", "POST", f"/aml/cases/{cid}/decision",
         {"decision": "restrict", "reason": "Mule pattern confirmed with the bank", "notify": True})
comp.req("case-decide-closed-case", "POST", f"/aml/cases/{cid}/decision",
         {"decision": "clear", "reason": "Second thoughts on this case"})
comp.req("case-detail-closed", "GET", f"/aml/cases/{cid}")

r = comp.req("case-open-ben", "POST", "/aml/cases", {"user_id": str(ben.id), "source": "law_enforcement"})
comp.req("case-decide-close-account", "POST", f"/aml/cases/{r.json()['data']['id']}/decision",
         {"decision": "close_account", "reason": "Police letter asks us to close the account"})
r = comp.req("case-open-cy", "POST", "/aml/cases", {"user_id": str(cy.id), "source": "manual"})
comp.req("case-decide-clear", "POST", f"/aml/cases/{r.json()['data']['id']}/decision",
         {"decision": "clear", "reason": "Salary payments, employer letter on file"})

# ── customer risk rating ──────────────────────────────────────────────────
comp.req("risk-after-restrict", "GET", f"/aml/users/{ada.id}/risk")
comp.req("risk-same-value", "POST", f"/aml/users/{ada.id}/risk",
         {"rating": "high", "reason": "Still high after the case"})
r = comp.req("risk-lower-requested", "POST", f"/aml/users/{ada.id}/risk",
             {"rating": "medium", "reason": "Account reviewed, activity normal now"})
rid = r.json()["data"]["approval"]["id"]
comp.req("risk-compliance-cannot-approve", "POST", f"/approvals/{rid}/approve", {})
boss.req("risk-boss-approves", "POST", f"/approvals/{rid}/approve", {"reason": "Checked the file"})
comp.req("risk-after-approval", "GET", f"/aml/users/{ada.id}/risk")
comp.req("risk-raise-cy", "POST", f"/aml/users/{cy.id}/risk",
         {"rating": "medium", "reason": "Cash heavy business customer"})
sup.req("support-cannot-see-risk", "GET", f"/aml/users/{ada.id}/risk")
print("done:", n, "captures")
