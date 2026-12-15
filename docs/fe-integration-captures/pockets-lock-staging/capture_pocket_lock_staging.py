"""Capture real responses for the free lock section of docs/fe-integration-guide-pockets.md
from the STAGING deployment (Anchor sandbox, never production).

Signs in as a staging TEST user whose credentials arrive through the environment
(TB_PHONE, TB_PASSWORD, TB_PIN) and never prints or stores them. Run it through the
test-user helper so nothing is echoed:

    python3 -I .secrets/use_test_user.py 2 -- python3 \\
        docs/fe-integration-captures/pockets-lock-staging/capture_pocket_lock_staging.py

Only real HTTP calls: no database edits, no clock moves. So the two things that need
time (the 48 hour break finishing, the lock day arriving) are NOT exercised here; their
shapes come from the local run in ../pockets-lock-local. A pocket that holds money and
is locked cannot be removed before its break ends, so this run leaves ONE small locked
pocket behind (100 naira of sandbox money). Empty pockets are deleted at the end.

Writes ./captures/NN-name.json. Tokens, PIN token, the phone, email and name are
replaced by placeholders, and the run stops if any of them would still appear.
"""

import json
import os
import pathlib
import re
import sys
import uuid
from datetime import date, timedelta
from zoneinfo import ZoneInfo
from datetime import datetime

import httpx

BASE = os.environ.get("STAGING_BASE_URL", "https://staging-api.timpbills.com/api/v1").rstrip("/")
PHONE = os.environ.get("TB_PHONE", "")
PASSWORD = os.environ.get("TB_PASSWORD", "")
PIN = os.environ.get("TB_PIN", "")
EMAIL = os.environ.get("TB_EMAIL", "")
if not (PHONE and PASSWORD and PIN):
    sys.exit("Run through the test user helper (TB_PHONE, TB_PASSWORD, TB_PIN).")
if "staging" not in BASE:
    sys.exit("Refusing to run: the base URL must be a staging host.")

OUT = pathlib.Path(__file__).parent / "captures"
OUT.mkdir(exist_ok=True)
for old in OUT.glob("*.json"):
    old.unlink()

APP = {"X-App-Version": "1.3.0+20", "X-App-Platform": "ios"}
SHOWN = {"Authorization": "Bearer <access-token>", **APP}
SHOWN_KEY = {**SHOWN, "Idempotency-Key": "<new uuid>"}
SHOWN_PIN = {**SHOWN_KEY, "X-Pin-Token": "<pin-token>"}
JWT = re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+")
TODAY = datetime.now(ZoneInfo("Africa/Lagos")).date()
IN_30 = (TODAY + timedelta(days=30)).isoformat()
IN_60 = (TODAY + timedelta(days=60)).isoformat()
IN_120 = (TODAY + timedelta(days=120)).isoformat()
n = 0
_secrets: list[str] = []


def scrub(o, key=""):
    if isinstance(o, dict):
        return {k: scrub(v, k) for k, v in o.items()}
    if isinstance(o, list):
        return [scrub(v, key) for v in o]
    if isinstance(o, str):
        if key == "pin_token":
            return "<pin-token>"
        if key in ("access_token", "refresh_token"):
            return "<token>"
        return JWT.sub("<token>", o)
    return o


def save(name, method, path, resp, body=None, headers=None, note=None):
    global n
    n += 1
    try:
        payload = resp.json()
    except ValueError:
        payload = resp.text
    doc = {
        "request": {"method": method, "path": path, "headers": headers, "body": body},
        "response": {"status": resp.status_code, "body": scrub(payload)},
    }
    if note:
        doc["note"] = note
    text = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
    for s in _secrets:
        if s and s in text:
            sys.exit(f"Stopped: capture {n} would contain a secret value. Nothing more written.")
    (OUT / f"{n:02d}-{name}.json").write_text(text)
    print(n, name, resp.status_code, flush=True)
    return resp


c = httpx.Client(base_url=BASE, headers=APP, timeout=60)
login = c.post("/auth/login", json={"phone": PHONE, "password": PASSWORD})
login.raise_for_status()
tok = login.json()["data"]["tokens"]["access_token"]
c.headers["Authorization"] = f"Bearer {tok}"
me = c.get("/auth/me").json()["data"]
_secrets = [PHONE, PASSWORD, PIN, EMAIL, tok, str(me.get("user_id") or ""), str(me.get("full_name") or ""),
            str(me.get("email") or "")]
_secrets = [s for s in _secrets if len(s) >= 4]
PINTOK = c.post("/auth/pin/verify", json={"pin": PIN}).json()["data"]["pin_token"]


def call(name, method, path, body=None, *, key=False, pin=False, note=None):
    headers = {}
    if key:
        headers["Idempotency-Key"] = str(uuid.uuid4())
    if pin:
        headers["X-Pin-Token"] = PINTOK
    kwargs = {"headers": headers}
    if body is not None:
        kwargs["json"] = body
    r = c.request(method, path, **kwargs)
    shown = SHOWN_PIN if pin else SHOWN_KEY if key else SHOWN
    return save(name, method, "/api/v1" + path, r, body, shown, note)


# The deployed head must have the lock columns, or this capture is meaningless.
probe = c.get("/pockets")
body = probe.json().get("data") or {}
if probe.status_code != 200 or "lock_rules" not in body:
    sys.exit("Staging does not return lock_rules yet: the new backend is not deployed. Stopped.")
if not body.get("enabled"):
    sys.exit("POCKETS_ENABLED is off on staging. Stopped.")
existing = body.get("pockets") or []
print("pockets already on this test user:", len(existing))

call("list", "GET", "/pockets")
keeper = call("create-locked-with-target-date", "POST", "/pockets",
              {"name": "Lock check", "target_amount": "1000", "colour": "green",
               "target_date": IN_120, "lock_until": IN_60}, key=True).json()["data"]["pocket"]
kid = keeper["id"]
call("create-lock-too-soon-400", "POST", "/pockets",
     {"name": "Too soon", "target_amount": "5000", "colour": "pink",
      "lock_until": (TODAY + timedelta(days=3)).isoformat()}, key=True)
call("create-lock-too-far-400", "POST", "/pockets",
     {"name": "Too far", "target_amount": "5000", "colour": "pink",
      "lock_until": "2099-01-01"}, key=True)
call("create-lock-date-invalid-400", "POST", "/pockets",
     {"name": "Bad date", "target_amount": "5000", "colour": "pink",
      "lock_until": "next month"}, key=True)
call("create-target-date-invalid-400", "POST", "/pockets",
     {"name": "Bad target", "target_amount": "5000", "colour": "pink",
      "target_date": TODAY.isoformat()}, key=True)

call("deposit-into-locked-pocket", "POST", f"/pockets/{kid}/deposits",
     {"amount": "100"}, key=True, pin=True)
call("withdraw-locked-409", "POST", f"/pockets/{kid}/withdrawals", {"amount": "50"}, key=True)
call("withdraw-all-locked-409", "POST", f"/pockets/{kid}/withdrawals", None, key=True)
call("delete-locked-409", "DELETE", f"/pockets/{kid}")
call("detail-locked", "GET", f"/pockets/{kid}")
call("list-with-a-locked-pocket", "GET", "/pockets")

call("break-lock", "POST", f"/pockets/{kid}/lock/break")
call("break-lock-again-changes-nothing", "POST", f"/pockets/{kid}/lock/break")
call("withdraw-while-breaking-409", "POST", f"/pockets/{kid}/withdrawals", {"amount": "50"}, key=True)
call("delete-while-breaking-409", "DELETE", f"/pockets/{kid}")
call("cancel-break", "DELETE", f"/pockets/{kid}/lock/break")
call("cancel-break-again-409", "DELETE", f"/pockets/{kid}/lock/break")
call("break-lock-asked-again", "POST", f"/pockets/{kid}/lock/break")
call("cancel-break-before-it-finishes", "DELETE", f"/pockets/{kid}/lock/break")

plain = call("create-plain", "POST", "/pockets",
             {"name": "Plain", "target_amount": "50000", "colour": "violet"},
             key=True).json()["data"]["pocket"]
pid = plain["id"]
call("break-on-an-unlocked-pocket-409", "POST", f"/pockets/{pid}/lock/break")
call("lock-existing-pocket", "POST", f"/pockets/{pid}/lock", {"until": IN_30})
call("lock-same-date-again", "POST", f"/pockets/{pid}/lock", {"until": IN_30})
call("lock-another-date-409", "POST", f"/pockets/{pid}/lock", {"until": IN_60})
call("lock-date-invalid-400", "POST", f"/pockets/{pid}/lock", {"until": "soon"})
call("lock-date-missing-400", "POST", f"/pockets/{pid}/lock", {})
call("lock-too-soon-400", "POST", f"/pockets/{pid}/lock",
     {"until": (TODAY + timedelta(days=2)).isoformat()})
call("set-target-date", "PATCH", f"/pockets/{pid}", {"target_date": IN_120})
call("rename-leaves-target-date", "PATCH", f"/pockets/{pid}", {"name": "Plain renamed"})
call("clear-target-date", "PATCH", f"/pockets/{pid}", {"target_date": None})
call("target-date-invalid-400", "PATCH", f"/pockets/{pid}", {"target_date": "2020-01-01"})
call("unknown-pocket-404", "POST", f"/pockets/{uuid.uuid4()}/lock/break")
call("delete-empty-locked-pocket", "DELETE", f"/pockets/{pid}",
     note="A locked pocket that holds no money can be deleted.")
print("done", n, "- one small locked pocket is left on the test user:", kid)
