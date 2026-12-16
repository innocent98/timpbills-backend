"""Re-capture privileged admin creation on STAGING after the approvals PR (#111).

Staging only (https://staging-api.timpbills.com), never production. Adebayo
allowed staging test admins and staging sign-in on 2026-12-09 22:04 WAT.

Since #111, `POST /admins` for a role that can approve requests (super admin,
finance, compliance) returns 202 with an approval request instead of creating
the admin. This script makes those requests with the existing staging test
admins (created and enrolled by capture_staging.py), shows how they look to the
requester and to compliance, checks the refusals, and then WITHDRAWS every
request it made. Nothing is approved, so no new admin account is created.

Credentials come from ~/.config/timpbills/staging-test-admins.json (mode 600);
nothing secret is printed or saved. Redactions match capture_staging.py.

Run of 2026-12-09 22:35 WAT: the version that ran did not track the second 202
(capture 02), so that request was withdrawn by hand afterwards
(12-superadmin-withdraws-duplicate.json, same reject call). The script now
tracks it, so a re-run withdraws it itself and numbers the later captures one
higher.

Usage: python capture_staging_approvals.py   (needs httpx and pyotp)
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
OUT = pathlib.Path(__file__).parent / "approvals"
OUT.mkdir(exist_ok=True)
ADM = CFG["admins"]
n = 0

REDACT = {
    "csrf_token": "<csrf-token>", "challenge_token": "<challenge-token>",
    "ip_address": "<ip>", "ip": "<ip>", "password": "<password>", "code": "<6-digit-code>",
}
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def redact(o):
    if isinstance(o, dict):
        out = {}
        for k, v in o.items():
            if k == "error" and isinstance(v, dict):
                out[k] = v  # contract text, never redacted
            elif k in REDACT and v is not None and not isinstance(v, (dict, list)):
                out[k] = REDACT[k]
            else:
                out[k] = redact(v)
        if isinstance(o.get("email"), str) and not o["email"].endswith("@example.com"):
            for nk in ("full_name", "name"):
                if isinstance(out.get(nk), str):
                    out[nk] = "<real-admin-name>"
        return out
    if isinstance(o, list):
        return [redact(v) for v in o]
    if isinstance(o, str):
        return EMAIL.sub(lambda m: m.group(0) if m.group(0).endswith("@example.com")
                         else "<real-admin-email>", o)
    return o


def call(c, name, method, path, body=None, csrf=None):
    global n
    r = c.request(method, path, json=body, headers={"X-CSRF-Token": csrf} if csrf else None)
    n += 1
    try:
        rbody = r.json()
    except Exception:  # noqa: BLE001
        rbody = r.text
    (OUT / f"{n:02d}-{name}.json").write_text(json.dumps(
        {"captured_on": "staging", "request": {"method": method, "path": "/api/v1/admin" + path,
                                                "body": redact(body)},
         "response": {"status": r.status_code, "body": redact(rbody)}}, indent=2) + "\n")
    print(n, name, r.status_code, flush=True)
    return r


def fresh_step():
    """Wait for the next 30 s TOTP window (a code is accepted only once)."""
    time.sleep(30 - (time.time() % 30) + 1)


def sign_in(role):
    """Password then code. A fresh sign-in also counts as a recent step-up."""
    a = ADM[role]
    totp = pyotp.TOTP(a["totp_secret"])
    c = httpx.Client(base_url=BASE, timeout=30)
    r = c.post("/login", json={"email": a["email"], "password": a["password"]})
    chal = r.json()["data"]["challenge_token"]
    fresh_step()
    r = c.post("/login/2fa", json={"challenge_token": chal, "code": totp.now()})
    r.raise_for_status()
    return c, r.json()["data"]["csrf_token"]


NEW_COMPLIANCE = {"email": "aml.capture.pending.compliance@example.com",
                  "full_name": "Pending Compliance", "role": "compliance",
                  "password": "placeholder-password-123"}
NEW_SUPER = {"email": "aml.capture.pending.superadmin@example.com",
             "full_name": "Pending Super", "role": "superadmin",
             "password": "placeholder-password-123"}

sup, sup_csrf = sign_in("superadmin")
made = []
try:
    # --- requester side ---------------------------------------------------------
    r = call(sup, "create-compliance-needs-approval", "POST", "/admins", NEW_COMPLIANCE, sup_csrf)
    if r.status_code == 202:
        made.append(r.json()["data"]["approval"]["id"])
    # Expected 409 APPROVAL_ALREADY_PENDING; staging returned a SECOND 202 (the duplicate check
    # hashes the payload, which holds a freshly salted password hash). Track it so it is withdrawn.
    r = call(sup, "create-compliance-again-not-deduplicated", "POST", "/admins", NEW_COMPLIANCE, sup_csrf)
    if r.status_code == 202:
        made.append(r.json()["data"]["approval"]["id"])
    r = call(sup, "create-superadmin-needs-approval", "POST", "/admins", NEW_SUPER, sup_csrf)
    if r.status_code == 202:
        made.append(r.json()["data"]["approval"]["id"])
    call(sup, "superadmin-approvals-mine", "GET", "/approvals/mine")
    if made:
        call(sup, "superadmin-self-approve-refused", "POST", f"/approvals/{made[0]}/approve",
             {"reason": "capture: own request"}, sup_csrf)

    # --- a non-super-admin approver role looks at it -----------------------------
    comp, comp_csrf = sign_in("compliance")
    call(comp, "compliance-approvals-pending", "GET",
         "/approvals?status=pending&action_type=admin.create_privileged")
    if made:
        call(comp, "compliance-approve-forbidden", "POST", f"/approvals/{made[0]}/approve",
             {"reason": "capture: compliance cannot approve this"}, comp_csrf)
finally:
    # --- withdraw everything this script asked for (no admin is created) ---------
    for i, aid in enumerate(made):
        call(sup, f"superadmin-withdraws-{i + 1}", "POST", f"/approvals/{aid}/reject",
             {"reason": "capture only, withdrawn"}, sup_csrf)
call(sup, "admin-create-requests-after-withdraw", "GET",
     "/approvals?action_type=admin.create_privileged&limit=5")
call(sup, "logout", "POST", "/logout", csrf=sup_csrf)
print("done", flush=True)
