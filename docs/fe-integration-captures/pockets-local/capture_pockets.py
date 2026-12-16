"""Capture real responses for docs/fe-integration-guide-pockets.md (savings pockets).

LOCAL app on a scratch Postgres/Redis only, FORCE_FAKE_PROVIDERS=true. Two servers
from the same code: one with POCKETS_ENABLED=true, one with it false (the flag is
an env setting, read at start). Usage:

    DATABASE_URL=... REDIS_URL=... PYTHONPATH=. python \\
        docs/fe-integration-captures/pockets-local/capture_pockets.py \\
        http://127.0.0.1:18091 http://127.0.0.1:18092

Everything is LIVE through the API except the seed: the users, their wallet
balance (Anchor wallet, no Anchor call is made by any pocket route), one wallet
hold (placed through ``WalletHoldService``, the same call the admin route makes)
and the access state change for the restricted user. Writes ./captures/NN-name.json
with secrets (access token, PIN token) as <placeholders>. Identities are
example.com addresses and obviously fake phone numbers.
"""

import json
import pathlib
import sys
import uuid
from decimal import Decimal

import httpx

from app.core.security import create_access_token, hash_password, hash_pin
from app.db.models._enums import UserAccessState, WalletProvider
from app.db.models.app_setting import AppSetting
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.db.session import SessionLocal
from app.services.wallet_hold_service import WalletHoldService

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


def redact(o):
    if isinstance(o, dict):
        return {
            k: (REDACT[k] if k in REDACT and isinstance(v, str) else redact(v))
            for k, v in o.items()
        }
    if isinstance(o, list):
        return [redact(v) for v in o]
    return o


def save(name, method, path, resp, body=None, headers=None):
    global n
    n += 1
    try:
        payload = resp.json()
    except ValueError:
        payload = resp.text
    (OUT / f"{n:02d}-{name}.json").write_text(
        json.dumps(
            {
                "request": {"method": method, "path": path, "headers": headers, "body": body},
                "response": {"status": resp.status_code, "body": redact(payload)},
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n"
    )
    print(n, name, resp.status_code, flush=True)
    return resp


db = SessionLocal()
# Old builds are refused on money routes; set a minimum before the first call
# (the gate caches it for 60 s). The capture client sends build 20.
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


# Obviously fake numbers in the +234 800 000 range, unique per run.
FAKE = int(RUN, 16) % 10_000
ada = customer("Ada Demo", f"ada.{RUN}@pockets.example.com", f"+23480000{FAKE:04d}1", "50000.00")
bola = customer("Bola Demo", f"bola.{RUN}@pockets.example.com", f"+23480000{FAKE:04d}2", "20000.00")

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

    def call(self, name, method, path, body=None, *, key=None, pin=False, shown=None,
             idem=None):
        headers = {}
        if key:
            headers["Idempotency-Key"] = idem or str(uuid.uuid4())
        if pin:
            headers["X-Pin-Token"] = self.pin
        kwargs = {"headers": headers}
        if body is not None:
            kwargs["json"] = body
        r = self.c.request(method, path, **kwargs)
        shown = shown or (SHOWN_PIN if pin else SHOWN_KEY if key else SHOWN)
        return save(name, method, "/api/v1" + path, r, body, shown)


a = Customer(ada)

# ── empty state, create, validation ──────────────────────────────────────────
a.call("wallet-before", "GET", "/wallet")
a.call("list-empty", "GET", "/pockets")
rent = a.call("create", "POST", "/pockets",
              {"name": "Rent", "target_amount": "100000", "colour": "green"}, key=True
              ).json()["data"]["pocket"]
a.call("create-name-invalid-400", "POST", "/pockets",
       {"name": "R", "target_amount": "5000", "colour": "green"}, key=True)
a.call("create-target-too-low-400", "POST", "/pockets",
       {"name": "Phone", "target_amount": "500", "colour": "pink"}, key=True)
a.call("create-colour-invalid-400", "POST", "/pockets",
       {"name": "Phone", "target_amount": "5000", "colour": "blue"}, key=True)
a.call("create-no-idempotency-key-400", "POST", "/pockets",
       {"name": "Phone", "target_amount": "5000", "colour": "pink"})

# ── add money ────────────────────────────────────────────────────────────────
rid = rent["id"]
a.call("deposit-no-pin-401", "POST", f"/pockets/{rid}/deposits", {"amount": "5000"}, key=True,
       shown=SHOWN_KEY)
same = str(uuid.uuid4())
a.call("deposit", "POST", f"/pockets/{rid}/deposits", {"amount": "5000"}, key=True, pin=True,
       idem=same)
a.call("deposit-replay-same-key", "POST", f"/pockets/{rid}/deposits", {"amount": "5000"},
       key=True, pin=True, idem=same)
a.call("deposit-same-key-other-amount-409", "POST", f"/pockets/{rid}/deposits",
       {"amount": "6000"}, key=True, pin=True, idem=same)
a.call("deposit-too-low-400", "POST", f"/pockets/{rid}/deposits", {"amount": "50"}, key=True,
       pin=True)
a.call("deposit-above-available-402", "POST", f"/pockets/{rid}/deposits",
       {"amount": "45000.01"}, key=True, pin=True)
a.call("wallet-after-deposit", "GET", "/wallet")

# ── edit, detail, list ───────────────────────────────────────────────────────
a.call("patch", "PATCH", f"/pockets/{rid}", {"name": "House rent", "colour": "violet"})
a.call("patch-target-too-low-400", "PATCH", f"/pockets/{rid}", {"target_amount": "10"})
phone = a.call("create-second", "POST", "/pockets",
               {"name": "New phone", "target_amount": 3000, "colour": "pink"}, key=True
               ).json()["data"]["pocket"]
a.call("deposit-reaches-goal", "POST", f"/pockets/{phone['id']}/deposits", {"amount": 3500},
       key=True, pin=True)
a.call("list-two", "GET", "/pockets")

# ── move back ────────────────────────────────────────────────────────────────
a.call("withdraw-part", "POST", f"/pockets/{rid}/withdrawals", {"amount": "1500.50"}, key=True)
a.call("withdraw-above-pocket-422", "POST", f"/pockets/{rid}/withdrawals", {"amount": "999999"},
       key=True)
a.call("withdraw-all", "POST", f"/pockets/{rid}/withdrawals", None, key=True)
a.call("withdraw-empty-422", "POST", f"/pockets/{rid}/withdrawals", {}, key=True)
a.call("detail", "GET", f"/pockets/{rid}")

# ── a compliance hold: holds come before pockets ─────────────────────────────
comp = AdminUser(email=f"comp.{RUN}@pockets.example.com", password_hash=hash_password(RUN * 3),
                 full_name="Comp Capture", role=AdminRole.compliance)
db.add(comp)
db.commit()
WalletHoldService.place(db, actor=comp, user_id=ada, amount="44000.00",
                        reason_code="transfer_recall", note="capture")
db.commit()
a.call("wallet-with-hold", "GET", "/wallet")
a.call("deposit-over-hold-402", "POST", f"/pockets/{rid}/deposits", {"amount": "3000"},
       key=True, pin=True)
a.call("deposit-within-hold", "POST", f"/pockets/{rid}/deposits", {"amount": "2500"},
       key=True, pin=True)
a.call("withdraw-under-hold", "POST", f"/pockets/{phone['id']}/withdrawals", {"amount": "500"},
       key=True)

# ── delete with money in it ──────────────────────────────────────────────────
a.call("delete-with-money", "DELETE", f"/pockets/{rid}")
a.call("detail-deleted-409", "GET", f"/pockets/{rid}")

# ── another user's pocket ────────────────────────────────────────────────────
b = Customer(bola)
b.call("other-users-pocket-404", "GET", f"/pockets/{phone['id']}")

# ── the limit: tenth and eleventh pocket ─────────────────────────────────────
have = len(a.c.get("/pockets").json()["data"]["pockets"])
for i in range(have, 9):
    a.c.post("/pockets", json={"name": f"Goal {i + 1}", "target_amount": "2000",
                               "colour": "ink"},
             headers={"Idempotency-Key": str(uuid.uuid4())})
a.call("create-tenth", "POST", "/pockets",
       {"name": "Goal 10", "target_amount": "2000", "colour": "amber"}, key=True)
a.call("create-eleventh-409", "POST", "/pockets",
       {"name": "Goal 11", "target_amount": "2000", "colour": "amber"}, key=True)
a.call("list-at-limit", "GET", "/pockets")

# ── restricted user moves both ways ──────────────────────────────────────────
bp = b.call("restricted-before-create", "POST", "/pockets",
            {"name": "School fees", "target_amount": "10000", "colour": "green"}, key=True
            ).json()["data"]["pocket"]
db.query(User).filter(User.id == bola).update({"access_state": UserAccessState.restricted})
db.commit()
b.call("restricted-deposit", "POST", f"/pockets/{bp['id']}/deposits", {"amount": "2000"},
       key=True, pin=True)
b.call("restricted-withdraw", "POST", f"/pockets/{bp['id']}/withdrawals", None, key=True)

# ── a silent hold (notify off): never shown, never measurable by a deposit ───
WalletHoldService.place(db, actor=comp, user_id=bola, amount="15000.00",
                        reason_code="transfer_recall", note="capture", notify=False,
                        notify_off_reason="capture of the silent hold rule")
db.commit()
b.call("silent-hold-wallet", "GET", "/wallet")
b.call("silent-hold-deposit", "POST", f"/pockets/{bp['id']}/deposits", {"amount": "18000"},
       key=True, pin=True)
b.call("silent-hold-wallet-after", "GET", "/wallet")

# ── flag off (second server): no new money, money still comes out ────────────
off = Customer(ada, base=OFF)
off.call("flag-off-list", "GET", "/pockets")
off.call("flag-off-create-403", "POST", "/pockets",
         {"name": "Holiday", "target_amount": "5000", "colour": "green"}, key=True)
off.call("flag-off-deposit-403", "POST", f"/pockets/{phone['id']}/deposits", {"amount": "500"},
         key=True, pin=True)
off.call("flag-off-withdraw", "POST", f"/pockets/{phone['id']}/withdrawals", None, key=True)
off.call("flag-off-wallet", "GET", "/wallet")

# ── an old build ─────────────────────────────────────────────────────────────
# The minimum build (10) was set before the first call; the gate caches it.
old = httpx.Client(base_url=ON, timeout=30, headers={
    "Authorization": a.c.headers["Authorization"], "X-App-Version": "1.0.0+5",
    "X-App-Platform": "ios", "Idempotency-Key": str(uuid.uuid4()), "X-Pin-Token": a.pin})
save("old-build-426", "POST", f"/api/v1/pockets/{phone['id']}/deposits",
     old.post(f"/pockets/{phone['id']}/deposits", json={"amount": "500"}),
     {"amount": "500"}, {**SHOWN_PIN, "X-App-Version": "1.0.0+5"})
db.query(AppSetting).filter(AppSetting.key == "min_app_build_ios").delete()
db.commit()
db.close()
