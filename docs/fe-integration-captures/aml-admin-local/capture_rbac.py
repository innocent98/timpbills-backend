"""Capture real responses for docs/fe-integration-guide-admin-security.md (RBAC).

LOCAL app on a scratch Postgres only. Usage:
    DATABASE_URL=... python docs/fe-integration-captures/aml-admin-local/capture_rbac.py http://127.0.0.1:18081
Bodies are written verbatim to ./rbac/NN-name.json. Edits: passwords (generated per
run) and CSRF token values are replaced by placeholders. Identities use example.com.
"""
import json
import pathlib
import secrets
import sys

import httpx

from app.core.security import hash_password
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.session import SessionLocal

BASE = sys.argv[1].rstrip("/") + "/api/v1/admin"
OUT = pathlib.Path(__file__).parent / "rbac"
OUT.mkdir(exist_ok=True)
n = 0
PW = {r: secrets.token_urlsafe(18) for r in ("boss", "support", "compliance", "finance")}


def save(name, method, path, body, resp):
    global n
    n += 1
    try:
        rbody = resp.json()
    except Exception:  # noqa: BLE001
        rbody = resp.text
    if isinstance(rbody, dict) and isinstance(rbody.get("data"), dict) and "csrf_token" in rbody["data"]:
        rbody["data"]["csrf_token"] = "<csrf-token>"
    if isinstance(body, dict) and "password" in body:
        body = {**body, "password": "<generated per run>"}
    (OUT / f"{n:02d}-{name}.json").write_text(json.dumps(
        {"request": {"method": method, "path": "/api/v1/admin" + path, "body": body},
         "response": {"status": resp.status_code, "body": rbody}}, indent=2) + "\n")
    print(n, name, resp.status_code)


db = SessionLocal()
db.query(AdminUser).filter(AdminUser.email.like("%@rbac.example.com")).delete(synchronize_session=False)
db.add(AdminUser(email="boss@rbac.example.com", password_hash=hash_password(PW["boss"]),
                 full_name="Boss Admin", role=AdminRole.superadmin))
db.commit()
db.close()


class Session:
    def __init__(self):
        self.c = httpx.Client(base_url=BASE)
        self.csrf = None

    def login(self, email, pw):
        r = self.c.post("/login", json={"email": email, "password": pw})
        if r.status_code == 200:
            self.csrf = r.json()["data"]["csrf_token"]
        return r

    def req(self, name, method, path, body=None, **kw):
        h = {"X-CSRF-Token": self.csrf} if self.csrf else {}
        r = self.c.request(method, path, json=body, headers=h, **kw)
        save(name, method, path, body, r)
        return r


boss = Session()
boss.login("boss@rbac.example.com", PW["boss"])
ids = {}
for role in ("support", "compliance", "finance"):
    r = boss.req(f"create-{role}-admin", "POST", "/admins",
                 {"email": f"{role}@rbac.example.com", "full_name": f"{role.title()} Person",
                  "role": role, "password": PW[role]})
    ids[role] = r.json()["data"]["id"]
boss.req("create-admin-duplicate-email", "POST", "/admins",
         {"email": "support@rbac.example.com", "full_name": "Dup Person", "role": "support",
          "password": PW["support"]})
boss.req("create-admin-short-password", "POST", "/admins",
         {"email": "x@rbac.example.com", "full_name": "Short Pass", "role": "support", "password": "short"})
boss.req("create-admin-bad-role", "POST", "/admins",
         {"email": "y@rbac.example.com", "full_name": "Bad Role", "role": "root", "password": PW["boss"]})
boss.req("create-superadmin-refused", "POST", "/admins",
         {"email": "z@rbac.example.com", "full_name": "Zed Admin", "role": "superadmin", "password": PW["boss"]})
boss.req("me-superadmin", "GET", "/me")
boss.req("admins-list", "GET", "/admins")

sup = Session()
sup.login("support@rbac.example.com", PW["support"])
sup.req("me-support", "GET", "/me")
sup.req("support-refund-forbidden", "POST", "/refunds/ANY-REF/trigger", {"reason": "customer complained"})
sup.req("support-admins-forbidden", "GET", "/admins")

fin = Session()
fin.login("finance@rbac.example.com", PW["finance"])
fin.req("me-finance", "GET", "/me")
fin.req("finance-users-forbidden", "GET", "/users")
# A customer and one transaction, so the contact-details rule can be shown.
from decimal import Decimal  # noqa: E402

from app.db.models._enums import TransactionStatus, TransactionType  # noqa: E402
from app.db.models.transaction import Transaction  # noqa: E402
from app.db.models.user import User  # noqa: E402

db = SessionLocal()
db.query(Transaction).filter(Transaction.reference == "RBAC-DEMO-1").delete()
db.query(User).filter(User.email == "customer@rbac.example.com").delete()
cust = User(email="customer@rbac.example.com", phone="+2348000000001", full_name="Demo Customer",
            password_hash="x")
db.add(cust)
db.commit()
db.add(Transaction(user_id=cust.id, reference="RBAC-DEMO-1", type=TransactionType.airtime,
                   status=TransactionStatus.success, amount=Decimal("100.00"), fee=Decimal("0.00"),
                   meta={}))
db.commit()
db.close()
fin.req("finance-tx-detail-contact-hidden", "GET", "/transactions/RBAC-DEMO-1")

# Support captures come BEFORE the role change below: that call moves this admin to finance.
sup.req("support-tx-detail-contact-shown", "GET", "/transactions/RBAC-DEMO-1")
sup.req("support-sees-only-own-audit-rows", "GET", "/audit-log", params={"limit": 3})

comp = Session()
comp.login("compliance@rbac.example.com", PW["compliance"])
comp.req("me-compliance", "GET", "/me")
comp.req("compliance-audit-verify-ok", "GET", "/audit-log/verify")

# Rate limit on /login is 5 a minute per address; the 4 sign-ins above stay under it.
boss.req("role-change", "PATCH", f"/admins/{ids['support']}",
         {"role": "finance", "reason": "moved to the payments team"})
boss.req("role-change-unknown-admin", "PATCH", "/admins/00000000-0000-0000-0000-000000000000",
         {"role": "finance", "reason": "does not exist"})
me = boss.c.get("/me", headers={"X-CSRF-Token": boss.csrf}).json()["data"]["admin"]["id"]
boss.req("role-change-self-refused", "PATCH", f"/admins/{me}", {"role": "support", "reason": "try myself"})
boss.req("role-change-no-reason", "PATCH", f"/admins/{ids['support']}", {"role": "finance"})
boss.req("audit-log-denials", "GET", "/audit-log", params={"action": "admin.permission_denied", "limit": 2})
boss.req("deactivate-admin", "PATCH", f"/admins/{ids['finance']}",
         {"is_active": False, "reason": "left the company"})
