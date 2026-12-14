"""Capture real responses for docs/fe-integration-guide-rewards.md.

Boots the app on a local port against a SCRATCH Postgres and Redis (run
``alembic upgrade head`` first), drives it over HTTP, writes
``./captures/NN-name.json`` and exits. Usage:

    DATABASE_URL=... REDIS_URL=... SECRET_KEY=... FORCE_FAKE_PROVIDERS=true \\
    CASHBACK_ENABLED=true TASKS_ENABLED=true ADMIN_COOKIE_SECURE=false \\
    PYTHONPATH=. python docs/fe-integration-captures/rewards-local/capture_rewards.py

Identities use example.com and obviously fake phone numbers. Passwords, TOTP
secrets and tokens are never written. Not live calls: the three qualified
friends are referral rows written straight to the database (a real one needs a
second signup, BVN and a paid bill each).
"""

import json
import pathlib
import secrets
import threading
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pyotp
import uvicorn

from app.core.security import hash_password, hash_pin
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.referral import Referral, ReferralStatus
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.db.session import SessionLocal
from app.main import app

PORT = 18097
ROOT = f"http://127.0.0.1:{PORT}/api/v1"
OUT = pathlib.Path(__file__).parent / "captures"
OUT.mkdir(exist_ok=True)
for old in OUT.glob("*.json"):
    old.unlink()
PW = secrets.token_urlsafe(18)
n = 0


def save(name, method, path, body, resp):
    global n
    n += 1
    record = {
        "request": {"method": method, "path": "/api/v1" + path, "body": body},
        "response": {"status": resp.status_code, "body": resp.json()},
    }
    text = json.dumps(record, indent=2, ensure_ascii=False) + "\n"
    (OUT / f"{n:02d}-{name}.json").write_text(text)
    print(n, name, resp.status_code, flush=True)


class Admin:
    def __init__(self, email, role):
        db = SessionLocal()
        db.add(
            AdminUser(
                email=email, password_hash=hash_password(PW), full_name="Rewards Capture", role=role
            )
        )
        db.commit()
        db.close()
        self.c = httpx.Client(base_url=ROOT + "/admin", timeout=30)
        token = self.c.post("/login", json={"email": email, "password": PW}).json()["data"][
            "enrol_token"
        ]
        secret = self.c.post("/2fa/enrol/start", json={"enrol_token": token}).json()["data"][
            "secret"
        ]
        done = self.c.post(
            "/2fa/enrol/confirm",
            json={"enrol_token": token, "code": pyotp.TOTP(secret).now()},
        )
        self.csrf = done.json()["data"]["csrf_token"]

    def req(self, name, method, path, body=None):
        headers = {"X-CSRF-Token": self.csrf} if method != "GET" else {}
        r = self.c.request(method, path, json=body, headers=headers)
        if name:
            save(name, method, "/admin" + path, body, r)
        return r

    def approve(self, name, asked):
        approval_id = asked.json()["data"]["approval"]["id"]
        return self.req(name, "POST", f"/approvals/{approval_id}/approve", {"reason": "agreed"})


def make_user(db, email, phone, full_name, **extra):
    user = User(
        email=email,
        phone=phone,
        full_name=full_name,
        password_hash=hash_password(PW),
        pin_hash=hash_pin("2580"),
        email_verified=True,
        is_phone_verified=True,
        kyc_level=KycLevel.tier_1,
        **extra,
    )
    db.add(user)
    db.commit()
    db.add(Wallet(user_id=user.id, balance=Decimal("0"), balance_cap=Decimal("500000")))
    db.commit()
    return user


def customer():
    db = SessionLocal()
    me = make_user(
        db,
        "rewards.customer@rewards.example.com",
        "+2348000000401",
        "Rewards Customer",
        bvn_bidx="capture-bvn-401",
    )
    me.created_at = datetime.now(UTC) - timedelta(days=3)
    for i in range(3):
        friend = make_user(
            db, f"friend{i}@rewards.example.com", f"+23480000004{i + 10}", f"Friend {i}"
        )
        db.add(
            Referral(
                referrer_user_id=me.id,
                referee_user_id=friend.id,
                code_used=me.referral_code,
                status=ReferralStatus.credited,
                credited_at=datetime.now(UTC),
                referrer_reward_amount=Decimal("100"),
                referee_reward_amount=Decimal("50"),
            )
        )
    db.commit()
    phone = me.phone
    db.close()
    client = httpx.Client(base_url=ROOT, timeout=30)
    tokens = client.post("/auth/login", json={"phone": phone, "password": PW}).json()["data"][
        "tokens"
    ]
    client.headers["Authorization"] = f"Bearer {tokens['access_token']}"
    return client


def main():
    server = uvicorn.Server(uvicorn.Config(app, port=PORT, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.1)

    maker = Admin("maker@rewards.example.com", AdminRole.finance)
    checker = Admin("checker@rewards.example.com", AdminRole.superadmin)
    support = Admin("support@rewards.example.com", AdminRole.support)
    me = customer()

    def get(name, path):
        save(name, "GET", path, None, me.get(path))

    maker.req("rewards-defaults", "GET", "/rewards")
    get("earn-default-no-bonus", "/earn")
    get("users-me-referral", "/users/me/referral")

    support.req("rewards-support-forbidden", "GET", "/rewards")
    reason = "capture"
    maker.req(
        "setting-out-of-bounds",
        "PUT",
        "/settings/REFERRAL_REWARD_REFERRER_NAIRA",
        {"value": "0", "reason": reason},
    )
    maker.req(
        "milestones-invalid",
        "PUT",
        "/settings/EARN_REFERRAL_MILESTONES",
        {"value": "1:500", "reason": reason},
    )
    asked = maker.req(
        "milestones-request",
        "PUT",
        "/settings/EARN_REFERRAL_MILESTONES",
        {"value": "5:500", "reason": reason},
    )
    checker.approve("milestones-approve", asked)

    maker.req(
        "cashback-card-cannot-be-on",
        "PUT",
        "/rewards/cashback/card",
        {"enabled": True, "reason": reason},
    )
    maker.req(
        "cashback-unchanged",
        "PUT",
        "/rewards/cashback/airtime",
        {"rate": "2", "reason": reason},
    )
    asked = maker.req(
        "cashback-request",
        "PUT",
        "/rewards/cashback/airtime",
        {"rate": "1.5", "daily_cap": "150", "reason": reason},
    )
    maker.req("rewards-with-pending-change", "GET", "/rewards")
    checker.approve("cashback-approve", asked)

    maker.req("rewards-after-changes", "GET", "/rewards")
    get("earn-with-bonus-and-new-rate", "/earn")

    asked = maker.req(
        "task-off-request",
        "PUT",
        "/settings/EARN_TASK_FIRST_TRANSFER_ENABLED",
        {"value": False, "reason": reason},
    )
    checker.approve(None, asked)
    get("earn-task-off", "/earn")
    save("claim-switched-off-task", "POST", "/earn/tasks/first_transfer/claim", None,
         me.post("/earn/tasks/first_transfer/claim"))

    server.should_exit = True
    thread.join(timeout=10)


if __name__ == "__main__":
    main()
