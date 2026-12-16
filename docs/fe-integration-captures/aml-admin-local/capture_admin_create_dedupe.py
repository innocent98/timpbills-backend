"""Capture: asking twice to create the same privileged admin (fix/admin-create-approval-dedupe).

LOCAL app on a scratch Postgres/Redis only. Usage:
    DATABASE_URL=... REDIS_URL=... PYTHONPATH=. python docs/fe-integration-captures/aml-admin-local/capture_admin_create_dedupe.py http://127.0.0.1:18089
Writes ./admin-create-dedupe/NN-name.json verbatim EXCEPT secrets (password, CSRF, enrol token, TOTP
secret) which become <placeholders>. Identities use example.com.
"""

import json
import pathlib
import secrets
import sys
import time

import httpx
import pyotp

from app.core.config import settings
from app.core.security import hash_password
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.session import SessionLocal

BASE = sys.argv[1].rstrip("/") + "/api/v1/admin"
OUT = pathlib.Path(__file__).parent / "admin-create-dedupe"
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
        )
        + "\n"
    )
    print(n, name, resp.status_code, flush=True)


class Admin:
    step = 2  # each TOTP use takes a fresh 30 s step ahead of the clock, so no code is a replay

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
        self.sid = self.c.cookies.get(settings.ADMIN_SESSION_COOKIE_NAME)

    def req(self, name, method, path, body=None, **kw):
        h = {"X-CSRF-Token": self.csrf} if method != "GET" else {}
        r = self.c.request(method, path, json=body, headers=h, **kw)
        save(name, method, path, body, r)
        return r

    def quiet(self, method, path, body=None):
        h = {"X-CSRF-Token": self.csrf} if method != "GET" else {}
        return self.c.request(method, path, json=body, headers=h)

    def step_up(self):
        Admin.step += 1
        r = self.c.post(
            "/2fa/step-up",
            json={"code": self.totp.at(time.time() + 30 * Admin.step)},
            headers={"X-CSRF-Token": self.csrf},
        )
        assert r.status_code == 200, r.text


boss = Admin("boss@dedupe.example.com", AdminRole.superadmin)
body = {
    "email": "new.finance@dedupe.example.com",
    "full_name": "New Finance",
    "role": "finance",
    "password": secrets.token_urlsafe(18),
}
first = boss.req("create-finance-admin-202", "POST", "/admins", body)
boss.req("same-request-again-409", "POST", "/admins", body)
boss.req(
    "different-case-email-409",
    "POST",
    "/admins",
    {**body, "email": "New.Finance@Dedupe.Example.com"},
)
boss.req(
    "same-email-other-role-409",
    "POST",
    "/admins",
    {**body, "role": "compliance", "full_name": "Other Name"},
)
aid = first.json()["data"]["approval"]["id"]
boss.req(
    "withdraw-request",
    "POST",
    f"/approvals/{aid}/reject",
    {"reason": "withdrawn, asked twice by mistake"},
)
boss.req("new-request-after-withdraw-202", "POST", "/admins", body)
