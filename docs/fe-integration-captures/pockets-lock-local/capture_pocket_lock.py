"""Capture real responses for the free lock section of docs/fe-integration-guide-pockets.md.

LOCAL app on a scratch Postgres/Redis only, FORCE_FAKE_PROVIDERS=true. Two servers from
the same code: one with POCKETS_ENABLED=true, one with it false. Usage:

    DATABASE_URL=... REDIS_URL=... PYTHONPATH=. python \\
        docs/fe-integration-captures/pockets-lock-local/capture_pocket_lock.py \\
        http://127.0.0.1:18091 http://127.0.0.1:18092

Everything is LIVE through the API except the seed (two users and their Anchor wallet
balance) and TWO clock moves that cannot be waited for: the 48 hour break and the lock
day. Those are done by editing the stored timestamps of the pocket row in the scratch
database (``_age_break``, ``_end_lock_day``), then calling the API as usual. The
responses after those two steps are still real server answers; only the passing of time
is simulated. Writes ./captures/NN-name.json with the access token and PIN token as
placeholders. Identities are example.com addresses and obviously fake phone numbers.
"""

import json
import pathlib
import sys
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx

from app.core.security import create_access_token, hash_pin
from app.db.models._enums import WalletProvider
from app.db.models.app_setting import AppSetting
from app.db.models.savings_pocket import SavingsPocket
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.db.session import SessionLocal
from app.services import pocket_lock

ON = sys.argv[1].rstrip("/") + "/api/v1"
OFF = sys.argv[2].rstrip("/") + "/api/v1"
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
    (OUT / f"{n:02d}-{name}.json").write_text(
        json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
    )
    print(n, name, resp.status_code, flush=True)
    return resp


db = SessionLocal()
db.merge(AppSetting(key="min_app_build_ios", value="10"))
db.commit()


def customer(name, email, phone, balance):
    u = User(
        email=email, phone=phone, full_name=name, password_hash="x",
        referral_code=f"PK{uuid.uuid4().hex[:6].upper()}", kyc_level=KycLevel.tier_2,
        email_verified=True, is_phone_verified=True, pin_hash=hash_pin(PIN), is_active=True,
    )
    db.add(u)
    db.commit()
    db.add(Wallet(user_id=u.id, balance=Decimal(balance), balance_cap=Decimal("500000.00"),
                  provider=WalletProvider.anchor))
    db.commit()
    return u.id


FAKE = int(RUN, 16) % 10_000
ada = customer("Ada Demo", f"ada.{RUN}@lock.example.com", f"+23480000{FAKE:04d}1", "50000.00")
bola = customer("Bola Demo", f"bola.{RUN}@lock.example.com", f"+23480000{FAKE:04d}2", "20000.00")

APP = {"X-App-Version": "1.3.0+20", "X-App-Platform": "ios"}
SHOWN = {"Authorization": "Bearer <access-token>", **APP}
SHOWN_KEY = {**SHOWN, "Idempotency-Key": "<new uuid>"}
SHOWN_PIN = {**SHOWN_KEY, "X-Pin-Token": "<pin-token>"}


class Customer:
    def __init__(self, uid, base=ON):
        token = create_access_token(subject=str(uid))
        self.c = httpx.Client(base_url=base,
                              headers={"Authorization": f"Bearer {token}", **APP}, timeout=30)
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


SIM = "The clock was moved by editing the stored times of this pocket (see the script header)."
a = Customer(ada)
b = Customer(bola)

# ── create with a lock and a target date, and the refusals ───────────────────
a.call("list-empty", "GET", "/pockets")
rent = a.call("create-locked-with-target-date", "POST", "/pockets",
              {"name": "Rent", "target_amount": "100000", "colour": "green",
               "target_date": IN_120, "lock_until": IN_60}, key=True).json()["data"]["pocket"]
rid = rent["id"]
a.call("create-lock-too-soon-400", "POST", "/pockets",
       {"name": "Phone", "target_amount": "5000", "colour": "pink",
        "lock_until": (TODAY + timedelta(days=3)).isoformat()}, key=True)
a.call("create-lock-too-far-400", "POST", "/pockets",
       {"name": "Phone", "target_amount": "5000", "colour": "pink",
        "lock_until": "2099-01-01"}, key=True)
a.call("create-lock-date-invalid-400", "POST", "/pockets",
       {"name": "Phone", "target_amount": "5000", "colour": "pink",
        "lock_until": "next month"}, key=True)
a.call("create-target-date-invalid-400", "POST", "/pockets",
       {"name": "Phone", "target_amount": "5000", "colour": "pink",
        "target_date": TODAY.isoformat()}, key=True)

# ── money while locked ───────────────────────────────────────────────────────
a.call("deposit-into-locked-pocket", "POST", f"/pockets/{rid}/deposits",
       {"amount": "30000"}, key=True, pin=True)
a.call("withdraw-locked-409", "POST", f"/pockets/{rid}/withdrawals",
       {"amount": "5000"}, key=True)
a.call("withdraw-all-locked-409", "POST", f"/pockets/{rid}/withdrawals", None, key=True)
a.call("delete-locked-409", "DELETE", f"/pockets/{rid}")
a.call("detail-locked", "GET", f"/pockets/{rid}")
a.call("list-with-a-locked-pocket", "GET", "/pockets")

# ── breaking the lock ────────────────────────────────────────────────────────
a.call("break-lock", "POST", f"/pockets/{rid}/lock/break")
a.call("break-lock-again-changes-nothing", "POST", f"/pockets/{rid}/lock/break")
a.call("withdraw-while-breaking-409", "POST", f"/pockets/{rid}/withdrawals",
       {"amount": "5000"}, key=True)
a.call("delete-while-breaking-409", "DELETE", f"/pockets/{rid}")
a.call("cancel-break", "DELETE", f"/pockets/{rid}/lock/break")
a.call("cancel-break-again-409", "DELETE", f"/pockets/{rid}/lock/break")
a.call("break-lock-asked-again", "POST", f"/pockets/{rid}/lock/break")
_age_break(rid)
a.call("cancel-break-after-it-finished-409", "DELETE", f"/pockets/{rid}/lock/break", note=SIM)
a.call("detail-after-the-break-finished", "GET", f"/pockets/{rid}", note=SIM)
a.call("withdraw-after-the-break", "POST", f"/pockets/{rid}/withdrawals",
       {"amount": "10000"}, key=True, note=SIM)
a.call("break-on-an-unlocked-pocket-409", "POST", f"/pockets/{rid}/lock/break")

# ── lock an existing pocket ──────────────────────────────────────────────────
phone = a.call("create-plain", "POST", "/pockets",
               {"name": "Phone", "target_amount": "50000", "colour": "violet"},
               key=True).json()["data"]["pocket"]
pid = phone["id"]
a.call("lock-existing-pocket", "POST", f"/pockets/{pid}/lock", {"until": IN_30})
a.call("lock-same-date-again", "POST", f"/pockets/{pid}/lock", {"until": IN_30})
a.call("lock-another-date-409", "POST", f"/pockets/{pid}/lock", {"until": IN_60})
a.call("lock-date-invalid-400", "POST", f"/pockets/{pid}/lock", {"until": "soon"})
a.call("lock-date-missing-400", "POST", f"/pockets/{pid}/lock", {})
a.call("lock-too-soon-400", "POST", f"/pockets/{pid}/lock",
       {"until": (TODAY + timedelta(days=2)).isoformat()})
# a re-lock after the first lock's day has passed
a.call("deposit-before-relock", "POST", f"/pockets/{pid}/deposits",
       {"amount": "8000"}, key=True, pin=True)
_end_lock_day(pid)
a.call("detail-after-the-lock-day", "GET", f"/pockets/{pid}", note=SIM)
a.call("lock-again-after-the-day", "POST", f"/pockets/{pid}/lock", {"until": IN_60}, note=SIM)

# ── the target date ──────────────────────────────────────────────────────────
a.call("set-target-date", "PATCH", f"/pockets/{pid}", {"target_date": IN_120})
a.call("rename-leaves-target-date", "PATCH", f"/pockets/{pid}", {"name": "New phone"})
a.call("clear-target-date", "PATCH", f"/pockets/{pid}", {"target_date": None})
a.call("target-date-invalid-400", "PATCH", f"/pockets/{pid}", {"target_date": "2020-01-01"})

# ── other users, unknown pockets ─────────────────────────────────────────────
b.call("someone-elses-pocket-404", "POST", f"/pockets/{pid}/lock/break")
b.call("lock-someone-elses-pocket-404", "POST", f"/pockets/{pid}/lock", {"until": IN_30})

# ── the flag off (same database, second server) ──────────────────────────────
c = Customer(ada, base=OFF)
c.call("flag-off-list", "GET", "/pockets")
c.call("flag-off-lock-403", "POST", f"/pockets/{pid}/lock", {"until": IN_60})
c.call("flag-off-withdraw-from-a-locked-pocket", "POST", f"/pockets/{pid}/withdrawals",
       {"amount": "1000"}, key=True,
       note="The pocket is locked; with the flag off the lock is not enforced.")
print("done", n)
