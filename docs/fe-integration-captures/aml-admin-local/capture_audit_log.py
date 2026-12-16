"""Capture real responses for docs/fe-integration-guide-admin-security.md (audit log).

Runs against a LOCAL app (uvicorn) on a scratch Postgres, as a throwaway test
admin. Not for staging or production. Usage:

    DATABASE_URL=... python docs/fe-integration-captures/aml-admin-local/capture_audit_log.py http://127.0.0.1:18080

Every response body is written verbatim to ./audit-log/NN-name.json. The only
edits are the session cookie (never stored) and the CSRF token value, replaced
by "<csrf-token>". Test identities are placeholders (example.com).
"""
import json
import os
import pathlib
import secrets
import sys

import httpx

from app.core.security import hash_password
from app.db.models.admin_user import AdminUser
from app.db.models.user import User
from app.db.session import SessionLocal

BASE = sys.argv[1].rstrip("/") + "/api/v1/admin"
OUT = pathlib.Path(__file__).parent / "audit-log"
OUT.mkdir(exist_ok=True)
EMAIL = "capture.admin@example.com"
PASSWORD = os.environ.get("CAPTURE_ADMIN_PASSWORD") or secrets.token_urlsafe(16)  # throwaway, per run
n = 0
csrf_value = None


def save(name, method, path, body, resp):
    global n
    n += 1
    try:
        rbody = resp.json()
    except Exception:  # noqa: BLE001
        rbody = resp.text
    if isinstance(rbody, dict) and isinstance(rbody.get("data"), dict) and "csrf_token" in rbody["data"]:
        rbody["data"]["csrf_token"] = "<csrf-token>"
    (OUT / f"{n:02d}-{name}.json").write_text(json.dumps(
        {"request": {"method": method, "path": "/api/v1/admin" + path, "body": body},
         "response": {"status": resp.status_code, "body": rbody}}, indent=2) + "\n")
    print(n, name, resp.status_code)


db = SessionLocal()
if not db.query(AdminUser).filter_by(email=EMAIL).first():
    db.add(AdminUser(email=EMAIL, password_hash=hash_password(PASSWORD), full_name="Capture Admin"))
user = db.query(User).filter_by(email="capture.user@example.com").first()
if not user:
    user = User(email="capture.user@example.com", phone="+2348000000001",
                full_name="Capture User", password_hash="x")
    db.add(user)
db.commit()
db.refresh(user)
uid = str(user.id)

c = httpx.Client(base_url=BASE)


def req(name, method, path, body=None, **kw):
    headers = {"X-CSRF-Token": csrf_value} if csrf_value else {}
    r = c.request(method, path, json=body, headers=headers, **kw)
    save(name, method, path, body, r)
    return r


req("login-unknown-email", "POST", "/login", {"email": "nobody@example.com", "password": "wrong"})
req("login-wrong-password", "POST", "/login", {"email": EMAIL, "password": "wrong"})
r = req("login-ok", "POST", "/login", {"email": EMAIL, "password": PASSWORD})
csrf_value = r.json()["data"]["csrf_token"]
req("user-detail-view", "GET", f"/users/{uid}")
req("user-update-with-reason", "PATCH", f"/users/{uid}",
    {"full_name": "Capture Renamed", "reason": "customer asked via support ticket"})
req("audit-log-list", "GET", "/audit-log", params={"limit": 3})
req("audit-log-filter-action", "GET", "/audit-log", params={"action": "user.update"})
req("audit-log-filter-target", "GET", "/audit-log", params={"target_type": "user", "target_id": uid})
req("audit-log-bad-actor", "GET", "/audit-log", params={"actor": "not-a-uuid"})
req("audit-log-verify", "GET", "/audit-log/verify")
req("audit-log-failed-logins", "GET", "/audit-log", params={"action": "admin.login_failed", "limit": 2})

# Break the chain on purpose (scratch DB, table owner): disable the guard trigger,
# edit one row, call /verify, then put the row back and re-enable the trigger.
from sqlalchemy import text  # noqa: E402

victim = db.execute(text("SELECT id, reason FROM admin_audit_log WHERE action = 'user.update' "
                         "ORDER BY id DESC LIMIT 1")).one()
db.execute(text("ALTER TABLE admin_audit_log DISABLE TRIGGER admin_audit_log_no_update_delete"))
db.execute(text("UPDATE admin_audit_log SET reason = 'edited after the fact' WHERE id = :i"), {"i": victim.id})
db.commit()
req("audit-log-verify-after-tamper", "GET", "/audit-log/verify")
db.execute(text("UPDATE admin_audit_log SET reason = :r WHERE id = :i"), {"r": victim.reason, "i": victim.id})
db.execute(text("ALTER TABLE admin_audit_log ENABLE TRIGGER admin_audit_log_no_update_delete"))
db.commit()
req("audit-log-verify-after-restore", "GET", "/audit-log/verify")

req("logout", "POST", "/logout")
c.cookies.clear()
req("audit-log-without-session", "GET", "/audit-log")
db.close()
