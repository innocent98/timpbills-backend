"""Capture History and statement responses for pocket moves (plan Task P4).

Same rules as ``capture_pockets.py``: LOCAL app on a scratch Postgres/Redis,
FORCE_FAKE_PROVIDERS=true, POCKETS_ENABLED=true. Usage:

    DATABASE_URL=... REDIS_URL=... PYTHONPATH=. python \\
        docs/fe-integration-captures/pockets-local/capture_history.py http://127.0.0.1:18091

Writes ./captures-history/NN-name.json. Kept apart from ./captures so the P3
guide's quoted ids stay true. One funding row is seeded (as a credit already in
the account) so the statement has a real row beside the pocket moves.
"""

import json
import pathlib
import sys
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx

from app.core.security import create_access_token, hash_pin
from app.db.models._enums import TransactionStatus, TransactionType, WalletProvider
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.db.session import SessionLocal
from app.services.transaction_service import TransactionService

BASE = sys.argv[1].rstrip("/") + "/api/v1"
OUT = pathlib.Path(__file__).parent / "captures-history"
OUT.mkdir(exist_ok=True)
for old in OUT.glob("*.json"):
    old.unlink()
n = 0
PIN = "".join(str(d) for d in (4, 9, 2, 7))
RUN = uuid.uuid4().hex[:6]
FAKE = int(RUN, 16) % 10_000
SHOWN = {"Authorization": "Bearer <access-token>", "X-App-Version": "1.3.0+20",
         "X-App-Platform": "ios"}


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
                "request": {"method": method, "path": path, "headers": headers or SHOWN,
                            "body": body},
                "response": {"status": resp.status_code, "body": payload},
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n"
    )
    print(n, name, resp.status_code, flush=True)
    return resp


db = SessionLocal()
u = User(email=f"chi.{RUN}@pockets.example.com", phone=f"+23480000{FAKE:04d}3",
         full_name="Chi Demo", password_hash="x", referral_code=f"PH{RUN.upper()}",
         kyc_level=KycLevel.tier_2, email_verified=True, is_phone_verified=True,
         pin_hash=hash_pin(PIN), is_active=True)
db.add(u)
db.commit()
db.add(Wallet(user_id=u.id, balance=Decimal("10000.00"), balance_cap=Decimal("500000.00"),
              provider=WalletProvider.anchor))
db.commit()
txs = TransactionService(db=db)
fund = txs.create(user_id=u.id, type=TransactionType.wallet_funding,
                  amount=Decimal("10000.00"), meta={}, commit=False)
txs.transition(fund, to_status=TransactionStatus.success, reason="capture_seed", commit=True)
uid = u.id
db.close()

c = httpx.Client(base_url=BASE, timeout=30, headers={
    "Authorization": f"Bearer {create_access_token(subject=str(uid))}",
    "X-App-Version": "1.3.0+20", "X-App-Platform": "ios"})
pin = c.post("/auth/pin/verify", json={"pin": PIN}).json()["data"]["pin_token"]
key = {"Idempotency-Key": "<new uuid>"}

p = c.post("/pockets", json={"name": "School fees", "target_amount": "20000", "colour": "amber"},
           headers={"Idempotency-Key": str(uuid.uuid4())}).json()["data"]["pocket"]
dep = c.post(f"/pockets/{p['id']}/deposits", json={"amount": "3000"},
             headers={"Idempotency-Key": str(uuid.uuid4()), "X-Pin-Token": pin}).json()["data"]
c.patch(f"/pockets/{p['id']}", json={"name": "Fees"})
c.post(f"/pockets/{p['id']}/withdrawals", json={"amount": "1000"},
       headers={"Idempotency-Key": str(uuid.uuid4())})
gone = c.delete(f"/pockets/{p['id']}").json()["data"]

save("history-list", "GET", "/api/v1/transactions?limit=10",
     c.get("/transactions", params={"limit": 10}))
ref = dep["transaction"]["reference"]
save("history-detail-deposit", "GET", f"/api/v1/transactions/{ref}", c.get(f"/transactions/{ref}"))
ref = gone["transaction"]["reference"]
save("history-detail-delete", "GET", f"/api/v1/transactions/{ref}", c.get(f"/transactions/{ref}"))
save("history-filter-pocket-types", "GET",
     "/api/v1/transactions?type=pocket_deposit&type=pocket_withdrawal",
     c.get("/transactions", params=[("type", "pocket_deposit"), ("type", "pocket_withdrawal")]))
today = datetime.now(UTC).astimezone(ZoneInfo("Africa/Lagos")).date().isoformat()
save("statement-csv-today", "GET", f"/api/v1/statements/download?from={today}&to={today}&format=csv",
     c.get("/statements/download", params={"from": today, "to": today, "format": "csv"}))
