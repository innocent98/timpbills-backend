"""Capture real STAGING responses for docs/fe-integration-guide-admin-security.md.

Staging only (https://staging-api.timpbills.com), never production. Adebayo
allowed staging test admins and staging sign-in on 2026-12-09 22:04 WAT.

Credentials come from a private file outside the repo
(~/.config/timpbills/staging-test-admins.json, mode 600). The script writes
each new admin's 2FA secret and recovery codes back into that file and never
prints them. The super admin row is created beforehand with
scripts/create_admin.py inside the staging api container; the other three
roles are created here through POST /admins (that call is itself a capture).

Redactions in the saved bodies: CSRF, enrol and challenge tokens, 2FA secret,
otpauth URI, recovery codes, IP addresses, and any email that is not a
placeholder @example.com address. Session cookies are never stored. Nothing
else is edited.

Usage: python capture_staging.py   (needs httpx and pyotp)
"""
import json
import pathlib
import re
import sys
import time

import httpx
import pyotp

SECRETS = pathlib.Path.home() / ".config/timpbills/staging-test-admins.json"
CFG = json.loads(SECRETS.read_text())
if "staging-api." not in CFG["base"]:
    sys.exit("refusing: base is not the staging API")
BASE = CFG["base"].rstrip("/") + "/api/v1/admin"
OUT = pathlib.Path(__file__).parent
ADM = CFG["admins"]
n = 0

REDACT = {
    "csrf_token": "<csrf-token>", "enrol_token": "<enrol-token>",
    "challenge_token": "<challenge-token>", "secret": "<base32-secret>",
    "otpauth_uri": "<otpauth-uri>", "ip_address": "<ip>", "ip": "<ip>",
    "password": "<password>", "code": "<6-digit-code>", "recovery_code": "<recovery-code>",
}
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def _email(s):
    return EMAIL.sub(lambda m: m.group(0) if m.group(0).endswith("@example.com") else "<real-admin-email>", s)


def redact(o, *, key=None):
    if isinstance(o, dict):
        out = {}
        for k, v in o.items():
            if k == "error" and isinstance(v, dict):
                out[k] = v  # contract text, never redacted
            elif k == "recovery_codes" and isinstance(v, list):
                out[k] = ["<recovery-code>"] * len(v)
            elif k in REDACT and v is not None and not isinstance(v, (dict, list)):
                out[k] = REDACT[k]
            else:
                out[k] = redact(v, key=k)
        # A real admin's row (not one of ours): hide the name with the email.
        if isinstance(o.get("email"), str) and not o["email"].endswith("@example.com"):
            for nk in ("full_name", "name"):
                if isinstance(out.get(nk), str):
                    out[nk] = "<real-admin-name>"
        return out
    if isinstance(o, list):
        return [redact(v) for v in o]
    if isinstance(o, str):
        return _email(o)
    return o


def save(name, method, path, body, resp):
    global n
    n += 1
    try:
        rbody = resp.json()
    except Exception:  # noqa: BLE001
        rbody = resp.text
    (OUT / f"{n:02d}-{name}.json").write_text(json.dumps(
        {"captured_on": "staging", "request": {"method": method, "path": "/api/v1/admin" + path,
                                                "body": redact(body)},
         "response": {"status": resp.status_code, "body": redact(rbody)}}, indent=2) + "\n")
    print(n, name, resp.status_code, flush=True)


def call(c, name, method, path, body=None, **kw):
    r = c.request(method, path, json=body, **kw)
    save(name, method, path, body, r)
    return r


def persist():
    SECRETS.write_text(json.dumps(CFG, indent=2))
    SECRETS.chmod(0o600)


def fresh_step():
    time.sleep(30 - (time.time() % 30) + 1)


def rest():
    print("(waiting out the 5/min login limit)", flush=True)
    time.sleep(65)


def enrol(role, *, capture):
    """First sign-in of a new admin: password, then enrol 2FA. Returns (client, csrf, totp)."""
    a = ADM[role]
    c = httpx.Client(base_url=BASE, timeout=30)
    p = f"{role}-" if capture else None
    r = c.post("/login", json={"email": a["email"], "password": a["password"]})
    if capture:
        save(p + "login-enrol-required", "POST", "/login", {"email": a["email"], "password": "x"}, r)
    tok = r.json()["data"]["enrol_token"]
    r = c.post("/2fa/enrol/start", json={"enrol_token": tok})
    if capture:
        save(p + "enrol-start", "POST", "/2fa/enrol/start", {"enrol_token": tok}, r)
    a["totp_secret"] = r.json()["data"]["secret"]
    persist()
    totp = pyotp.TOTP(a["totp_secret"])
    r = c.post("/2fa/enrol/confirm", json={"enrol_token": tok, "code": totp.now()})
    if capture:
        save(p + "enrol-confirm", "POST", "/2fa/enrol/confirm", {"enrol_token": tok, "code": "x"}, r)
    d = r.json()["data"]
    a["recovery_codes"] = d["recovery_codes"]
    persist()
    return c, d["csrf_token"], totp


# --- 1. super admin: first sign-in forces enrolment -------------------------
sup, sup_csrf, sup_totp = enrol("superadmin", capture=True)
call(sup, "superadmin-me", "GET", "/me")

# --- 2. super admin creates the other three roles ---------------------------
for role, name in (("compliance", "AML Capture Compliance"), ("support", "AML Capture Support"),
                   ("finance", "AML Capture Finance")):
    a = ADM[role]
    r = sup.post("/admins", json={"email": a["email"], "full_name": name, "role": role,
                                  "password": a["password"]},
                 headers={"X-CSRF-Token": sup_csrf})
    save(f"create-{role}-admin", "POST", "/admins",
         {"email": a["email"], "full_name": name, "role": role, "password": "x"}, r)
call(sup, "create-superadmin-refused", "POST", "/admins",
     {"email": "aml.capture.extra@example.com", "full_name": "Extra Super", "role": "superadmin",
      "password": "placeholder-password-123"}, headers={"X-CSRF-Token": sup_csrf})
call(sup, "write-without-csrf", "POST", "/admins",
     {"email": "aml.capture.extra@example.com", "full_name": "Extra", "role": "support",
      "password": "placeholder-password-123"})

# --- 3. each new admin enrols and sees its own permissions ------------------
rest()
comp, comp_csrf, _ = enrol("compliance", capture=True)
call(comp, "compliance-me", "GET", "/me")
call(comp, "compliance-audit-verify", "GET", "/audit-log/verify")
supp, supp_csrf, _ = enrol("support", capture=True)
call(supp, "support-me", "GET", "/me")
call(supp, "support-refund-forbidden", "POST", "/refunds/NOT-A-REAL-REF/trigger",
     {"reason": "permission check only"}, headers={"X-CSRF-Token": supp_csrf})
call(supp, "support-admins-forbidden", "GET", "/admins")
rest()
fin, fin_csrf, _ = enrol("finance", capture=True)
call(fin, "finance-me", "GET", "/me")
call(fin, "finance-users-forbidden", "GET", "/users")

# --- 4. super admin: second sign-in with a code, step-up, audit, logout ----
rest()
c = httpx.Client(base_url=BASE, timeout=30)
a = ADM["superadmin"]
r = c.post("/login", json={"email": a["email"], "password": "definitely-wrong-password"})
save("login-wrong-password", "POST", "/login", {"email": a["email"], "password": "x"}, r)
r = c.post("/login", json={"email": a["email"], "password": a["password"]})
save("login-mfa-required", "POST", "/login", {"email": a["email"], "password": "x"}, r)
chal = r.json()["data"]["challenge_token"]
call(c, "login-2fa-wrong-code", "POST", "/login/2fa", {"challenge_token": chal, "code": "000000"})
fresh_step()
r = call(c, "login-2fa-ok", "POST", "/login/2fa", {"challenge_token": chal, "code": sup_totp.now()})
csrf = r.json()["data"]["csrf_token"]
fresh_step()
call(c, "step-up-ok", "POST", "/2fa/step-up", {"code": sup_totp.now()}, headers={"X-CSRF-Token": csrf})
me = c.get("/me").json()["data"]["admin"]
call(c, "audit-log-own-rows", "GET", f"/audit-log?actor={me['id']}&limit=5")
call(c, "audit-log-verify", "GET", "/audit-log/verify")
call(c, "admins-list", "GET", "/admins")
call(c, "logout", "POST", "/logout", headers={"X-CSRF-Token": csrf})
call(c, "me-after-logout", "GET", "/me")
print("done", flush=True)
