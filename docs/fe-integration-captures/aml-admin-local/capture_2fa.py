"""Capture real responses for docs/fe-integration-guide-admin-security.md (2FA).

LOCAL app on a scratch Postgres/Redis only (ADMIN_MFA_REQUIRED left at its default,
true). Usage:
    DATABASE_URL=... PYTHONPATH=. python docs/fe-integration-captures/aml-admin-local/capture_2fa.py http://127.0.0.1:18082
Writes ./2fa/NN-name.json verbatim EXCEPT secrets: tokens, the TOTP secret, the
otpauth URI, recovery codes, passwords and CSRF values become <placeholders>.
The login limit is 5 a minute per address, so the script sleeps between groups.
"""
import json
import pathlib
import secrets
import sys
import time

import httpx
import pyotp

from app.core.security import hash_password
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.session import SessionLocal

BASE = sys.argv[1].rstrip("/") + "/api/v1/admin"
OUT = pathlib.Path(__file__).parent / "2fa"
OUT.mkdir(exist_ok=True)
for old in OUT.glob("*.json"):
    old.unlink()
n = 0
PW = secrets.token_urlsafe(18)
REDACT = {
    "enrol_token": "<enrol-token>", "challenge_token": "<challenge-token>",
    "secret": "<base32-secret>", "otpauth_uri": "<otpauth-uri>", "csrf_token": "<csrf-token>",
    "password": "<generated per run>", "code": "<6-digit-code>",
    "recovery_code": "<recovery-code>",
}


def redact(o, *, top=True):
    if isinstance(o, dict) and top and "error" in o and isinstance(o["error"], dict):
        # error.code / error.message are contract text, never redacted
        return {**{k: redact(v, top=False) for k, v in o.items() if k != "error"}, "error": o["error"]}
    if isinstance(o, dict):
        return {k: (["<recovery-code>"] * len(v) if k == "recovery_codes" and isinstance(v, list)
                    else REDACT[k] if k in REDACT and not isinstance(v, (dict, list)) and v is not None
                    else redact(v, top=False)) for k, v in o.items()}
    if isinstance(o, list):
        return [redact(v, top=False) for v in o]
    return o


def save(name, method, path, body, resp):
    global n
    n += 1
    try:
        rbody = resp.json()
    except Exception:  # noqa: BLE001
        rbody = resp.text
    (OUT / f"{n:02d}-{name}.json").write_text(json.dumps(
        {"request": {"method": method, "path": "/api/v1/admin" + path, "body": redact(body)},
         "response": {"status": resp.status_code, "body": redact(rbody)}}, indent=2) + "\n")
    print(n, name, resp.status_code, flush=True)


def seed(email, role):
    db = SessionLocal()
    db.query(AdminUser).filter(AdminUser.email == email).delete()
    db.commit()
    a = AdminUser(email=email, password_hash=hash_password(PW), full_name="Capture Admin", role=role)
    db.add(a)
    db.commit()
    aid = str(a.id)
    db.close()
    return aid


def call(c, name, method, path, body=None, **kw):
    r = c.request(method, path, json=body, **kw)
    save(name, method, path, body, r)
    return r


def fresh_step():
    """Wait for the next 30 s TOTP step so a code is never a replay."""
    time.sleep(30 - (time.time() % 30) + 1)


def rest():
    print("(waiting out the 5/min login limit)", flush=True)
    time.sleep(65)


boss_id = seed("boss@twofa.example.com", AdminRole.superadmin)
victim_id = seed("victim@twofa.example.com", AdminRole.support)

# --- group 1: first sign-in forces enrolment ---------------------------------
c = httpx.Client(base_url=BASE)
r = call(c, "login-enrol-required", "POST", "/login", {"email": "boss@twofa.example.com", "password": PW})
enrol = r.json()["data"]["enrol_token"]
r = call(c, "enrol-start", "POST", "/2fa/enrol/start", {"enrol_token": enrol})
totp = pyotp.TOTP(r.json()["data"]["secret"])
call(c, "enrol-confirm-wrong-code", "POST", "/2fa/enrol/confirm", {"enrol_token": enrol, "code": "000000"})
r = call(c, "enrol-confirm", "POST", "/2fa/enrol/confirm", {"enrol_token": enrol, "code": totp.now()})
recovery = r.json()["data"]["recovery_codes"]
csrf = r.json()["data"]["csrf_token"]
call(c, "me-after-enrol", "GET", "/me")
call(c, "enrol-token-reused", "POST", "/2fa/enrol/start", {"enrol_token": enrol})
call(c, "write-with-wrong-csrf", "POST", "/admins",
     {"email": "x@twofa.example.com", "full_name": "Xx Xx", "role": "support", "password": PW},
     headers={"X-CSRF-Token": "not-the-session-token"})

# --- group 2: password then code ---------------------------------------------
rest()
c = httpx.Client(base_url=BASE)
r = call(c, "login-mfa-required", "POST", "/login", {"email": "boss@twofa.example.com", "password": PW})
chal = r.json()["data"]["challenge_token"]
call(c, "login-2fa-wrong-code", "POST", "/login/2fa", {"challenge_token": chal, "code": "000000"})
fresh_step()
code = totp.now()
r = call(c, "login-2fa-ok", "POST", "/login/2fa", {"challenge_token": chal, "code": code})
csrf = r.json()["data"]["csrf_token"]
call(c, "me-signed-in", "GET", "/me")
call(c, "step-up-ok", "POST", "/2fa/step-up", {"code": totp.at(time.time() + 30)},
     headers={"X-CSRF-Token": csrf})
call(c, "step-up-wrong-code", "POST", "/2fa/step-up", {"code": "000000"}, headers={"X-CSRF-Token": csrf})
call(c, "login-2fa-challenge-spent", "POST", "/login/2fa", {"challenge_token": chal, "code": code})

# --- group 3: a spent code, then a recovery code ------------------------------
rest()
c2 = httpx.Client(base_url=BASE)
r = c2.post("/login", json={"email": "boss@twofa.example.com", "password": PW})
chal2 = r.json()["data"]["challenge_token"]
fresh_step()
used_code = totp.now()
c2.post("/login/2fa", json={"challenge_token": chal2, "code": used_code})  # accepted: the code is now spent
c3 = httpx.Client(base_url=BASE)
r = call(c3, "login-mfa-required-again", "POST", "/login", {"email": "boss@twofa.example.com", "password": PW})
chal3 = r.json()["data"]["challenge_token"]
call(c3, "login-2fa-replayed-code", "POST", "/login/2fa", {"challenge_token": chal3, "code": used_code})
call(c3, "login-2fa-recovery-ok", "POST", "/login/2fa", {"challenge_token": chal3, "recovery_code": recovery[0]})
c4 = httpx.Client(base_url=BASE)
r = c4.post("/login", json={"email": "boss@twofa.example.com", "password": PW})
chal4 = r.json()["data"]["challenge_token"]
call(c4, "login-2fa-recovery-reused", "POST", "/login/2fa", {"challenge_token": chal4, "recovery_code": recovery[0]})
call(c4, "login-2fa-challenge-unknown", "POST", "/login/2fa", {"challenge_token": "x" * 40, "code": "123456"})

# --- group 4: lockout --------------------------------------------------------
rest()
c5 = httpx.Client(base_url=BASE)
r = c5.post("/login", json={"email": "boss@twofa.example.com", "password": PW})
chal5 = r.json()["data"]["challenge_token"]
for i in range(5):
    r = c5.post("/login/2fa", json={"challenge_token": chal5, "code": "000000"})
    if i == 4:
        save("login-2fa-fifth-wrong-code", "POST", "/login/2fa", {"challenge_token": chal5, "code": "000000"}, r)
fresh_step()
call(c5, "login-2fa-locked", "POST", "/login/2fa", {"challenge_token": chal5, "code": totp.now()})

# --- group 5: deactivating an admin ends their sessions ----------------------
# (boss is locked now, so use a second super admin created directly.)
rest()
adm = seed("second@twofa.example.com", AdminRole.superadmin)
cs = httpx.Client(base_url=BASE)
r = cs.post("/login", json={"email": "second@twofa.example.com", "password": PW})
tok = r.json()["data"]["enrol_token"]
r = cs.post("/2fa/enrol/start", json={"enrol_token": tok})
t2 = pyotp.TOTP(r.json()["data"]["secret"])
r = cs.post("/2fa/enrol/confirm", json={"enrol_token": tok, "code": t2.now()})
csrf2 = r.json()["data"]["csrf_token"]
cv = httpx.Client(base_url=BASE)
r = cv.post("/login", json={"email": "victim@twofa.example.com", "password": PW})
vt = r.json()["data"]["enrol_token"]
r = cv.post("/2fa/enrol/start", json={"enrol_token": vt})
t3 = pyotp.TOTP(r.json()["data"]["secret"])
cv.post("/2fa/enrol/confirm", json={"enrol_token": vt, "code": t3.now()})
call(cv, "victim-me-before-deactivation", "GET", "/me")
call(cs, "deactivate-victim", "PATCH", f"/admins/{victim_id}",
     {"is_active": False, "reason": "left the company"}, headers={"X-CSRF-Token": csrf2})
call(cv, "victim-me-after-deactivation", "GET", "/me")
