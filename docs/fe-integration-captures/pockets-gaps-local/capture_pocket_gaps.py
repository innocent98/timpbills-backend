"""Capture real responses for the pocket gaps (2026-12-15) in docs/fe-integration-guide-pockets.md.

LOCAL app on a scratch Postgres/Redis only, FORCE_FAKE_PROVIDERS=true, POCKETS_ENABLED=true.
Usage:

    DATABASE_URL=... REDIS_URL=... PYTHONPATH=. python \\
        docs/fe-integration-captures/pockets-gaps-local/capture_pocket_gaps.py http://127.0.0.1:18093

LIVE through the API: the break, cancel, break loop limit and its error; the pocket
detail with ``lock.break_available_at``; the refused account deletion; the push inbox
rows; the History labels. SIMULATED (each capture says so in its ``note``): the passing
of time (stored times of the pocket row are edited, ``_move_clock``), the sweep (run
here as a function call, eager Celery and the fake push client, exactly what the worker
job does every 15 minutes) and the forced debit (a call to ``WalletService.debit`` with
``forced=anchor_mirror``, as the Anchor mirror path does; the app cannot trigger one).
Writes ./captures/NN-name.json with the access token and PIN token as placeholders.
Identities are example.com addresses and obviously fake phone numbers.
"""

import json
import pathlib
import sys
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx

from app.core.config import settings
from app.core.security import create_access_token, hash_pin
from app.db.models._enums import WalletProvider
from app.db.models.app_setting import AppSetting
from app.db.models.savings_pocket import SavingsPocket
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.db.session import SessionLocal
from app.services import pocket_lock, pocket_lock_sweep
from app.services.wallet_service import ForcedDebit, WalletService
from app.workers.celery_app import celery_app

ON = sys.argv[1].rstrip("/") + "/api/v1"
OUT = pathlib.Path(__file__).parent / "captures"
OUT.mkdir(exist_ok=True)
for old in OUT.glob("*.json"):
    old.unlink()
n = 0
PIN = "".join(str(d) for d in (4, 9, 2, 7))
REDACT = {"pin_token": "<pin-token>"}
RUN = uuid.uuid4().hex[:6]
TODAY = pocket_lock.today_lagos(datetime.now(UTC))
IN_30 = (TODAY + timedelta(days=30)).isoformat()
IN_60 = (TODAY + timedelta(days=60)).isoformat()
IN_120 = (TODAY + timedelta(days=120)).isoformat()


def redact(o):
    if isinstance(o, dict):
        return {
            k: (REDACT[k] if k in REDACT and isinstance(v, str) else redact(v))
            for k, v in o.items()
        }
    if isinstance(o, list):
        return [redact(v) for v in o]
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
        "response": {"status": resp.status_code, "body": redact(payload)},
    }
    if note:
        doc["note"] = note
    (OUT / f"{n:02d}-{name}.json").write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
    print(n, name, resp.status_code, flush=True)
    return resp


db = SessionLocal()
db.merge(AppSetting(key="min_app_build_ios", value="10"))
db.commit()


def customer(name, email, phone, balance):
    u = User(
        email=email,
        phone=phone,
        full_name=name,
        password_hash="x",
        referral_code=f"PK{uuid.uuid4().hex[:6].upper()}",
        kyc_level=KycLevel.tier_2,
        email_verified=True,
        is_phone_verified=True,
        pin_hash=hash_pin(PIN),
        is_active=True,
    )
    db.add(u)
    db.commit()
    db.add(
        Wallet(
            user_id=u.id,
            balance=Decimal(balance),
            balance_cap=Decimal("500000.00"),
            provider=WalletProvider.anchor,
        )
    )
    db.commit()
    return u.id


APP = {"X-App-Version": "1.3.0+20", "X-App-Platform": "ios"}
SHOWN = {"Authorization": "Bearer <access-token>", **APP}
SHOWN_KEY = {**SHOWN, "Idempotency-Key": "<new uuid>"}
SHOWN_PIN = {**SHOWN_KEY, "X-Pin-Token": "<pin-token>"}


class Customer:
    def __init__(self, uid, base=ON):
        token = create_access_token(subject=str(uid))
        self.c = httpx.Client(
            base_url=base, headers={"Authorization": f"Bearer {token}", **APP}, timeout=30
        )
        self.pin = self.c.post("/auth/pin/verify", json={"pin": PIN}).json()["data"]["pin_token"]

    def call(self, name, method, path, body=None, *, key=False, pin=False, note=None):
        headers = {}
        if key:
            headers["Idempotency-Key"] = str(uuid.uuid4())
        if pin:
            headers["X-Pin-Token"] = self.pin
        kwargs = {"headers": headers}
        if body is not None:
            kwargs["json"] = body
        r = self.c.request(method, path, **kwargs)
        shown = SHOWN_PIN if pin else SHOWN_KEY if key else SHOWN
        return save(name, method, "/api/v1" + path, r, body, shown, note)


def _row(pid):
    db.expire_all()
    return db.get(SavingsPocket, uuid.UUID(pid))


def _age_break(pid):
    """Pretend 49 hours have passed since the break was asked."""
    row = _row(pid)
    row.lock_break_requested_at = datetime.now(UTC) - timedelta(hours=49)
    row.lock_break_effective_at = datetime.now(UTC) - timedelta(hours=1)
    db.commit()


def _end_lock_day(pid):
    """Pretend the lock day has arrived (it moves to yesterday, Lagos)."""
    row = _row(pid)
    row.lock_until = TODAY - timedelta(days=1)
    db.commit()


FAKE = int(RUN, 16) % 10_000
ada = customer("Ada Demo", f"ada.{RUN}@gaps.example.com", f"+23480001{FAKE:04d}1", "50000.00")

# Run every job the way the worker would, in this process: the push goes through the
# real dispatch (preferences, inbox, notification_logs) with the fake push client.
celery_app.conf.task_always_eager = True
assert settings.POCKETS_ENABLED, "start this script with POCKETS_ENABLED=true"


def _move_clock(pid, **fields):
    row = _row(pid)
    for k, v in fields.items():
        setattr(row, k, v)
    db.commit()


SIM = "The clock was moved by editing the stored times of this pocket (see the script header)."
a = Customer(ada)

# ── 1. break, cancel, break again: the loop is held back 24 hours ────────────
rent = a.call(
    "create-locked-pocket",
    "POST",
    "/pockets",
    {"name": "Rent", "target_amount": "100000", "colour": "green", "lock_until": IN_60},
    key=True,
).json()["data"]["pocket"]
rid = rent["id"]
a.call("deposit", "POST", f"/pockets/{rid}/deposits", {"amount": "30000"}, key=True, pin=True)
a.call("break-lock", "POST", f"/pockets/{rid}/lock/break")
a.call("cancel-break", "DELETE", f"/pockets/{rid}/lock/break")
a.call("detail-after-cancel-shows-break-available-at", "GET", f"/pockets/{rid}")
a.call("break-again-too-soon-409", "POST", f"/pockets/{rid}/lock/break")
_move_clock(rid, lock_break_next_at=datetime.now(UTC) - timedelta(minutes=1))
a.call("break-again-after-the-hold", "POST", f"/pockets/{rid}/lock/break", note=SIM)
a.call("cancel-break-again", "DELETE", f"/pockets/{rid}/lock/break")
_move_clock(rid, lock_break_next_at=None)  # leave the pocket tidy for the next part

# ── 2. the "ready" push: a finished break, then a lock day ───────────────────
trip = a.call(
    "create-second-locked-pocket",
    "POST",
    "/pockets",
    {"name": "Trip", "target_amount": "50000", "colour": "violet", "lock_until": IN_30},
    key=True,
).json()["data"]["pocket"]
tid = trip["id"]
a.call("deposit-trip", "POST", f"/pockets/{tid}/deposits", {"amount": "5000"}, key=True, pin=True)
a.call("break-trip", "POST", f"/pockets/{tid}/lock/break")
_age_break(tid)  # the 48 hours have passed
swept = pocket_lock_sweep.sweep_lock_ready(db)
a.call(
    "inbox-after-the-break-finished",
    "GET",
    "/notifications",
    note=SIM + f" The sweep ran in this process and returned {swept}.",
)
rerun = pocket_lock_sweep.sweep_lock_ready(db)
a.call(
    "inbox-after-a-second-sweep-nothing-new",
    "GET",
    "/notifications",
    note=f"A second sweep returned {rerun}: no second push.",
)
_move_clock(rid, lock_until=TODAY)  # Rent: the lock day is today (00:00 Lagos has passed)
swept = pocket_lock_sweep.sweep_lock_ready(db)
a.call(
    "inbox-after-the-lock-day", "GET", "/notifications", note=SIM + f" The sweep returned {swept}."
)
# Lock Rent again for the shortfall part (a finished lock can be set again).
a.call("lock-rent-again", "POST", f"/pockets/{rid}/lock", {"until": IN_120})

# ── 3. a forced debit reaches a locked pocket only as a last resort ──────────
free = a.call(
    "create-free-pocket",
    "POST",
    "/pockets",
    {"name": "Phone", "target_amount": "20000", "colour": "pink"},
    key=True,
).json()["data"]["pocket"]
a.call(
    "deposit-phone",
    "POST",
    f"/pockets/{free['id']}/deposits",
    {"amount": "4000"},
    key=True,
    pin=True,
)
db.expire_all()
w = db.query(Wallet).filter_by(user_id=ada).one()
SHORT = (
    "Simulated: a forced debit (money Anchor already moved), run as a call to "
    "WalletService.debit(forced=anchor_mirror); the app cannot trigger one."
)
# balance 50000, pockets 39000 (Rent 30000, Trip 5000, Phone 4000). Debit 20000: the
# balance falls to 30000, the gap 9000 comes from the unlocked pockets only.
WalletService(db=db).debit(
    user_id=ada, amount=Decimal("20000.00"), forced=ForcedDebit.anchor_mirror
)
a.call("list-after-shortfall-from-unlocked-pockets", "GET", "/pockets", note=SHORT)
# Debit 25000 more: balance 5000, pockets 30000 (all locked Rent): the lock gives way.
WalletService(db=db).debit(
    user_id=ada, amount=Decimal("25000.00"), forced=ForcedDebit.anchor_mirror
)
a.call("list-after-shortfall-reaches-the-locked-pocket", "GET", "/pockets", note=SHORT)
a.call("detail-locked-pocket-keeps-its-lock", "GET", f"/pockets/{rid}", note=SHORT)
a.call("history-shows-lock-lifted", "GET", "/transactions?limit=5", note=SHORT)
a.call("inbox-after-shortfall", "GET", "/notifications", note=SHORT)

# ── 4. deleting the account with money in a locked pocket ────────────────────
a.call("delete-account-with-a-locked-pocket-409", "DELETE", "/users/me")

# The notification_logs rows the pushes wrote (no names of customers beyond the demo).
from app.db.models.notification_log import NotificationLog  # noqa: E402

rows = (
    db.query(NotificationLog)
    .filter(NotificationLog.user_id == ada)
    .order_by(NotificationLog.created_at.asc())
    .all()
)
(OUT / "notification-logs.json").write_text(
    json.dumps(
        [
            {
                "event": getattr(r, "event", None),
                "channel": str(getattr(r, "channel", "")),
                "status": str(getattr(r, "status", "")),
            }
            for r in rows
        ],
        indent=2,
    )
    + "\n"
)
print("notification_logs rows:", len(rows))
