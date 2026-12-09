"""Dev tool: capture REAL request/response pairs for betting funding from a staging
deployment that talks to the Sogo SANDBOX (never production, never live Sogo).

It signs in with a staging TEST account you provide through the environment, and
never prints or stores the credentials. Bodies are written to
``docs/captures/betting-staging/NN-name.json`` with tokens, PINs, the phone, the
email, the user id, names and the account id replaced by placeholders.

    STAGING_BASE_URL=https://staging-api.timpbills.com/api/v1 \\
    STAGING_PHONE=... STAGING_PASSWORD=... STAGING_PIN=... \\
    poetry run python scripts/capture_betting_staging.py

Set STAGING_SET_DOB=YYYY-MM-DD to give the test user an adult date of birth first
(through PATCH /auth/me, the normal profile API).

Requires on staging: BILL_BETTING_ENABLED=true, Sogo sandbox keys, a funded test
user with a date of birth (18 plus) and an account older than
BETTING_MIN_ACCOUNT_AGE_HOURS. Sandbox ids (Sogo docs): ``12341234`` verifies,
an id ending ``0000`` is rejected at verify, ``9999`` stays processing. The
refunded sandbox outcome cannot be reached through our verify gate (verify
refuses ``0000``), so it is not captured here.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "captures" / "betting-staging"
BASE = os.environ.get("STAGING_BASE_URL", "").rstrip("/")
PHONE = os.environ.get("STAGING_PHONE", "")
PASSWORD = os.environ.get("STAGING_PASSWORD", "")
PIN = os.environ.get("STAGING_PIN", "")
PROVIDER = os.environ.get("STAGING_BET_PROVIDER", "bet9ja")
OK_ACCOUNT = os.environ.get("STAGING_BET_ACCOUNT", "12341234")
STUCK_ACCOUNT = "12349999"
POLL_SECONDS = int(os.environ.get("STAGING_POLL_SECONDS", "300"))

_JWT = re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+")
_counter = 0
_secrets: dict[str, str] = {}


def _redact(obj, key: str = ""):
    if isinstance(obj, dict):
        return {k: _redact(v, k) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(v, key) for v in obj]
    if isinstance(obj, str):
        if key == "pin":
            return "PLACEHOLDER-PIN-0001"
        if key == "X-Pin-Token":
            return "PLACEHOLDER-PIN-TOKEN"
        if key == "Authorization":
            return "Bearer PLACEHOLDER-ACCESS-TOKEN"
        s = _JWT.sub("PLACEHOLDER-JWT", obj)
        for real, fake in _secrets.items():
            if real:
                s = s.replace(real, fake)
        return s
    return obj


def record(name, method, path, headers, body, r, note=""):
    global _counter
    _counter += 1
    try:
        rb = r.json()
    except ValueError:
        rb = r.text
    cap = {
        "_note": (
            "Captured from the staging deployment against the Sogo SANDBOX by "
            "scripts/capture_betting_staging.py. Tokens, PINs, identity data, the "
            "betting account id and the order reference are replaced by placeholders. " + note
        ).strip(),
        "request": {
            "method": method,
            "path": _redact(path),
            "headers": _redact(dict(headers or {})),
            "body": _redact(body),
        },
        "response": {"status": r.status_code, "body": _redact(rb)},
    }
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{_counter:02d}-{name}.json").write_text(json.dumps(cap, indent=2) + "\n")
    print(f"{_counter:02d} {name}: {method} -> {r.status_code}")
    return r


def call(client, name, method, path, *, body=None, headers=None, note=""):
    r = client.request(method, f"{BASE}{path}", headers=dict(headers or {}), json=body, timeout=30)
    return record(name, method, path, headers, body, r, note)


def main() -> None:
    if not (BASE and PHONE and PASSWORD and PIN):
        sys.exit("Set STAGING_BASE_URL, STAGING_PHONE, STAGING_PASSWORD and STAGING_PIN.")
    if "staging" not in BASE:
        sys.exit("Refusing to run: STAGING_BASE_URL must be a staging host.")
    _secrets.update(
        {
            PHONE: "+2340000000000",
            OK_ACCOUNT: "ACCT-PLACEHOLDER-8",
            STUCK_ACCOUNT: "ACCT-PLACEHOLDER-9",
        }
    )
    with httpx.Client() as c:
        r = c.post(f"{BASE}/auth/login", json={"phone": PHONE, "password": PASSWORD}, timeout=30)
        r.raise_for_status()
        bearer = {"Authorization": f"Bearer {r.json()['data']['tokens']['access_token']}"}
        me = c.get(f"{BASE}/auth/me", headers=bearer, timeout=30).json()["data"]
        _secrets.update({str(me.get("user_id")): "00000000-0000-0000-0000-000000000000"})
        for k in ("email", "full_name"):
            if me.get(k):
                _secrets[str(me[k])] = "user@example.com" if k == "email" else "Test User"
        pv = c.post(f"{BASE}/auth/pin/verify", json={"pin": PIN}, headers=bearer, timeout=30)
        pv.raise_for_status()
        pin = {"X-Pin-Token": pv.json()["data"]["pin_token"]}
        bt = "/bills/betting"

        dob = os.environ.get("STAGING_SET_DOB")
        if dob:
            call(
                c,
                "profile-set-dob",
                "PATCH",
                "/auth/me",
                body={"date_of_birth": dob},
                headers=bearer,
                note="Gives the test user an adult date of birth (18+ rule).",
            )
        call(c, "services", "GET", "/bills/services", headers=bearer)
        call(c, "providers", "GET", f"{bt}/providers", headers=bearer)
        call(c, "config", "GET", f"{bt}/config", headers=bearer)
        call(
            c,
            "verify-ok",
            "POST",
            f"{bt}/verify",
            body={"provider": PROVIDER, "account_id": OK_ACCOUNT},
            headers=bearer,
        )
        call(
            c,
            "verify-account-not-found",
            "POST",
            f"{bt}/verify",
            body={"provider": PROVIDER, "account_id": "12340000"},
            headers=bearer,
            note="Sandbox: an id ending 0000 is rejected.",
        )
        body = {
            "provider": PROVIDER,
            "account_id": OK_ACCOUNT,
            "amount": "100",
            "expected_amount": "100",
        }
        key = f"capture-stg-bet-{int(time.time())}"
        hdr = {**bearer, **pin, "Idempotency-Key": key}
        r = c.post(f"{BASE}{bt}", headers=hdr, json=body, timeout=30)
        if r.status_code == 200:
            _secrets[r.json()["data"]["reference"]] = "REFERENCE-PLACEHOLDER-1"
        record("fund-processing", "POST", bt, hdr, body, r)
        if r.status_code == 200:
            ref = r.json()["data"]["reference"]
            call(
                c,
                "fund-replay",
                "POST",
                bt,
                body=body,
                headers=hdr,
                note="Same Idempotency-Key and body.",
            )
            deadline = time.time() + POLL_SECONDS
            last = None
            while time.time() < deadline:
                # One fetch per poll, recorded only when the status changes.
                r = c.get(f"{BASE}/transactions/{ref}", headers=bearer, timeout=30)
                status = r.json()["data"]["status"]
                if status != last:
                    last = status
                    record(
                        f"transaction-{status}",
                        "GET",
                        f"/transactions/{ref}",
                        bearer,
                        None,
                        r,
                        "Status as the sandbox and the real webhook or sweep moved it.",
                    )
                if status in ("success", "failed"):
                    break
                time.sleep(10)
        call(c, "recent", "GET", f"{bt}/recent", headers=bearer)
        call(c, "wallet-after", "GET", "/wallet", headers=bearer)


if __name__ == "__main__":
    main()
