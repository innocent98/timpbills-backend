"""Capture real responses for docs/fe-integration-guide-customer-step-up.md (N18).

LOCAL app on a scratch Postgres/Redis only, FORCE_FAKE_PROVIDERS=true. The
server needs placeholder Dojah widget settings (DOJAH_STEP_UP_WIDGET_ID,
DOJAH_APP_ID, DOJAH_PUBLIC_KEY) and runtime-generated PII keys. Usage:
    DATABASE_URL=... REDIS_URL=... PII_ENCRYPTION_KEYS=... PII_BLIND_INDEX_KEY=... \
        PYTHONPATH=. python docs/fe-integration-captures/customer-step-up/\
capture_customer_step_up.py http://127.0.0.1:18091

Everything below is LIVE through the API: settings, the money call answering
428, start, complete, and the resend. The money rail is wallet airtime
(Paystack-path wallet, fake VTPass), which passes through the same transaction
gate as P2P and bank transfers. Only the users, their wallet balance and their
(fake) verified BVN are seeded.

NOT LIVE: Dojah. With fake providers the backend's Dojah read is the dev fake
(``FakeStepUpProvider``), which answers by a marker in the user's email:
``stepup-face`` scores 40 (another person), ``stepup-live`` fails liveness,
``stepup-pending`` is still running, ``stepup-down`` is Dojah unavailable,
anything else passes with the user's own BVN. The real widget round trip needs
the Dojah app and the staging sandbox widget, so it was not run here.

Writes ./captures/NN-name.json verbatim EXCEPT secrets (access token, PIN
token, step-up id and token), which become <placeholders>. Identities use
example.com and obviously fake phone numbers; BVNs are random 11-digit test
values that never leave the scratch database.
"""

import json
import os
import pathlib
import secrets
import sys
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx
import redis

from app.core.pii_crypto import blind_index, encrypt_pii
from app.core.security import create_access_token, hash_pin
from app.db.models._enums import WalletProvider
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.db.session import SessionLocal

BASE = sys.argv[1].rstrip("/") + "/api/v1"
OUT = pathlib.Path(__file__).parent / "captures"
OUT.mkdir(exist_ok=True)
for old in OUT.glob("*.json"):
    old.unlink()
n = 0
PIN = "".join(str(d) for d in (4, 9, 2, 7))
SECRETS: dict[str, str] = {}
REDACT_KEYS = {"pin_token": "<pin-token>", "step_up_token": "<step-up-token>"}


def redact(o):
    if isinstance(o, dict):
        return {
            k: (REDACT_KEYS[k] if k in REDACT_KEYS and isinstance(v, str) else redact(v))
            for k, v in o.items()
        }
    if isinstance(o, list):
        return [redact(v) for v in o]
    if isinstance(o, str):
        for value, label in SECRETS.items():
            o = o.replace(value, label)
    return o


def save(name, method, path, resp, body=None, headers=None):
    global n
    n += 1
    (OUT / f"{n:02d}-{name}.json").write_text(
        json.dumps(
            {
                "request": {
                    "method": method,
                    "path": redact(path),
                    "headers": headers,
                    "body": redact(body),
                },
                "response": {"status": resp.status_code, "body": redact(resp.json())},
            },
            indent=2,
        )
        + "\n"
    )
    print(n, name, resp.status_code, flush=True)
    return resp


db = SessionLocal()


def customer(tag: str, *, bvn: bool = True):
    digits = str(10**10 + secrets.randbelow(9 * 10**9))
    u = User(
        email=f"{tag}@stepup.example.com",
        phone=f"+23480000{secrets.randbelow(10**5):05d}",
        full_name=f"{tag.title()} Demo",
        password_hash="x",
        referral_code=f"SU{uuid.uuid4().hex[:6].upper()}",
        kyc_level=KycLevel.tier_2,
        email_verified=True,
        is_phone_verified=True,
        pin_hash=hash_pin(PIN),
        is_active=True,
        bvn_bidx=blind_index(digits) if bvn else None,
        bvn_ciphertext=encrypt_pii(digits) if bvn else None,
    )
    db.add(u)
    db.commit()
    db.add(
        Wallet(
            user_id=u.id,
            balance=Decimal("50000.00"),
            balance_cap=Decimal("500000.00"),
            provider=WalletProvider.paystack,
        )
    )
    db.commit()
    return Customer(u.id)


SHOWN = {"Authorization": "Bearer <access-token>", "X-App-Version": "1.2.8+11"}


class Customer:
    def __init__(self, user_id):
        token = create_access_token(subject=str(user_id))
        self.c = httpx.Client(
            base_url=BASE,
            headers={"Authorization": f"Bearer {token}", "X-App-Version": "1.2.8+11"},
        )
        # The scratch rate limiter allows a few PIN checks a minute per IP;
        # this harness makes one per user, so clear that scratch Redis first.
        redis.Redis.from_url(os.environ["RATELIMIT_STORAGE_URI"]).flushdb()
        self.pin = self.c.post("/auth/pin/verify", json={"pin": PIN}).json()["data"]["pin_token"]

    def call(self, name, method, path, body=None, extra=None, shown_extra=None):
        r = self.c.request(method, path, json=body, headers=extra)
        return save(name, method, "/api/v1" + path, r, body, {**SHOWN, **(shown_extra or {})})

    def settings(self, name, body=None, pin=False):
        if body is None:
            return self.call(name, "GET", "/account/security-settings")
        extra = {"X-Pin-Token": self.pin} if pin else None
        shown = {"X-Pin-Token": "<pin-token>"} if pin else None
        return self.call(name, "PATCH", "/account/security-settings", body, extra, shown)

    def airtime(self, name, amount, key=None, step_up=None):
        body = {"network": "mtn", "phone": "08000000501", "amount": amount}
        extra = {"X-Pin-Token": self.pin, "Idempotency-Key": key or str(uuid.uuid4())}
        shown = {"X-Pin-Token": "<pin-token>", "Idempotency-Key": "<uuid>"}
        if step_up:
            extra["X-Step-Up-Token"] = step_up
            shown["X-Step-Up-Token"] = "<step-up-token from complete>"
        return self.call(name, "POST", "/bills/airtime", body, extra, shown)

    def challenge(self, resp, label="<step-up-id from the 428>"):
        sid = resp.json()["error"]["details"]["step_up_id"]
        SECRETS[sid] = label
        return sid

    def start(self, name, sid):
        return self.call(name, "POST", f"/step-up/{sid}/start")

    def complete(self, name, sid, ref):
        return self.call(name, "POST", f"/step-up/{sid}/complete", {"reference_id": ref})


# ── 1. Large amount check: the full round trip ───────────────────────────────
ada = customer("ada")
ada.settings("settings-get-defaults")
ada.settings("settings-turn-on-large-amount-no-pin", {"large_amount_enabled": True,
                                                      "large_amount": 1000})
key = str(uuid.uuid4())
first = ada.airtime("airtime-428-step-up-required", "2000", key=key)
sid = ada.challenge(first)
cfg = ada.start("step-up-start", sid).json()["data"]
done = ada.complete("step-up-complete-pass", sid, cfg["reference_id"]).json()["data"]
tok = done["step_up_token"]
ada.airtime("airtime-resend-same-key-with-token-200", "2000", key=key, step_up=tok)
again = ada.airtime("airtime-token-already-used-428", "2000", step_up=tok)
sid2 = ada.challenge(again, "<second step-up-id>")
ada.start("step-up-start-second", sid2)
ada.complete("step-up-complete-reused-result-422", sid2, cfg["reference_id"])
ada.complete("step-up-complete-first-id-again-404", sid, cfg["reference_id"])
ada.airtime("airtime-under-amount-200", "500")
ada.call("step-up-start-unknown-id-404", "POST", "/step-up/not-a-real-id/start")

# ── 2. weakening waits 12 hours, strengthening is instant ────────────────────
ada.settings("settings-turn-off-without-pin-401", {"large_amount_enabled": False})
ada.settings("settings-turn-off-with-pin-pending", {"large_amount_enabled": False}, pin=True)
ada.settings("settings-get-with-pending")
ada.settings("settings-turn-back-on-cancels-pending", {"large_amount_enabled": True})
ada.settings("settings-raise-amount-with-pin-pending", {"large_amount": 5000}, pin=True)
ada.settings("settings-invalid-amount-422", {"large_amount": 0})
ada.settings("settings-unknown-field-422", {"surprise": True})
ada.settings("settings-same-start-and-end-422", {"night_start": "22:00", "night_end": "22:00"})

# ── 3. Night Shield: a window around the current Lagos hour ───────────────────
bola = customer("bola")
hour = datetime.now(UTC).astimezone(ZoneInfo("Africa/Lagos")).hour
bola.settings(
    "settings-night-shield-on",
    {
        "night_shield_enabled": True,
        "night_start": f"{hour:02d}:00",
        "night_end": f"{(hour + 2) % 24:02d}:00",
        "night_amount": 1500,
    },
)
bola.challenge(bola.airtime("airtime-428-night-shield", "2000"), "<night step-up-id>")

# ── 4. failures, lockout, and the other fail-closed answers ──────────────────
face = customer("stepup-face")
face.settings("settings-on-face-user", {"large_amount_enabled": True, "large_amount": 1000})
for i in range(5):
    r = face.airtime(f"airtime-428-face-user-{i + 1}", "2000")
    s = face.challenge(r, f"<face-user step-up-id {i + 1}>")
    c = face.start(f"step-up-start-face-user-{i + 1}", s).json()["data"]
    label = "lockout-423" if i == 4 else "face-mismatch-422"
    face.complete(f"step-up-complete-{label}", s, c["reference_id"])
face.airtime("airtime-while-locked-423", "2000")

live = customer("stepup-live")
live.settings("settings-on-live-user", {"large_amount_enabled": True, "large_amount": 1000})
s = live.challenge(live.airtime("airtime-428-live-user", "2000"), "<live-user step-up-id>")
c = live.start("step-up-start-live-user", s).json()["data"]
live.complete("step-up-complete-liveness-failed-422", s, c["reference_id"])
live.complete("step-up-complete-other-reference-422", s, "STEPUP-not-this-challenge")

pend = customer("stepup-pending")
pend.settings("settings-on-pending-user", {"large_amount_enabled": True, "large_amount": 1000})
s = pend.challenge(pend.airtime("airtime-428-pending-user", "2000"), "<pending step-up-id>")
c = pend.start("step-up-start-pending-user", s).json()["data"]
pend.complete("step-up-complete-pending-409", s, c["reference_id"])

down = customer("stepup-down")
down.settings("settings-on-down-user", {"large_amount_enabled": True, "large_amount": 1000})
s = down.challenge(down.airtime("airtime-428-down-user", "2000"), "<down step-up-id>")
c = down.start("step-up-start-down-user", s).json()["data"]
down.complete("step-up-complete-dojah-down-503", s, c["reference_id"])

nobvn = customer("nobvn", bvn=False)
nobvn.settings("settings-turn-on-without-bvn-409", {"night_shield_enabled": True})

# A 428 is saved before its id is known: redact every file once more.
for f in sorted(OUT.glob("*.json")):
    text = f.read_text()
    for value, label in SECRETS.items():
        text = text.replace(value, label)
    f.write_text(text)
print("done", n, "captures")
