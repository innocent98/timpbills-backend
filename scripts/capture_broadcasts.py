"""Dev tool: capture real HTTP request/response pairs for broadcast notifications.

Runs the app locally (uvicorn) plus a real Celery worker on the ``broadcasts``
queue against a SCRATCH Postgres + Redis with the FAKE push client. Nothing is
sent to any device. Admins sign in with real two-factor; every response body is
the real one. Bodies go to ``docs/captures/broadcasts/``.

    DATABASE_URL=<scratch postgres url> REDIS_URL=redis://localhost:56491/0 \\
    SECRET_KEY=<scratch> ENVIRONMENT=development FORCE_FAKE_PROVIDERS=true \\
    ADMIN_MFA_REQUIRED=true ADMIN_COOKIE_SECURE=false \\
    poetry run python scripts/capture_broadcasts.py

The scratch DB must already be migrated (``alembic upgrade head``). Ids, tokens
and cookies are replaced by placeholders; sign-in calls are not recorded.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import signal
import string
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pyotp

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

OUT = ROOT / "docs" / "captures" / "broadcasts"
PORT = int(os.environ.get("SIM_PORT", "8031"))
BASE = f"http://127.0.0.1:{PORT}/api/v1"
LOG_DIR = Path(os.environ.get("CAPTURE_LOG_DIR", "/tmp"))
# Generated per run; the accounts live only in the scratch database.
# One of each character class for the password rules, then random characters.
_CLASSES = "".join(
    (string.ascii_uppercase[0], string.ascii_lowercase[0], string.digits[1], string.punctuation[0])
)
PASSWORD = _CLASSES + secrets.token_urlsafe(12)
APP_PHONE = "+2348000000011"
COMPOSER = "composer@example.com"
APPROVER = "approver@example.com"
OUTSIDER = "compliance@example.com"
MISSING = "00000000-0000-4000-8000-000000000000"
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_ids: dict[str, str] = {}
_counter = 0


def _redact(obj):
    if isinstance(obj, dict):
        return {
            k: ("PLACEHOLDER" if k == "request_id" and v else _redact(v)) for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_redact(v) for v in obj]
    if isinstance(obj, str):
        return _UUID.sub(
            lambda m: _ids.setdefault(m.group(0), f"PLACEHOLDER-ID-{len(_ids) + 1}"), obj
        )
    return obj


def call(client, name, method, path, *, body=None, headers=None, note="", admin=False):
    global _counter
    _counter += 1
    resp = client.request(method, BASE + path, json=body, headers=headers or {}, timeout=20)
    try:
        resp_body = resp.json()
    except ValueError:
        resp_body = resp.text
    shown = {}
    if admin and method != "GET":
        shown["X-CSRF-Token"] = "PLACEHOLDER-CSRF"
    if not admin and headers:
        shown["Authorization"] = "Bearer PLACEHOLDER"
    cap = {
        "_note": (
            "Captured from the running app (local uvicorn and Celery worker, scratch DB, FAKE push) "
            "by scripts/capture_broadcasts.py. Not a staging or live capture. " + note
        ).strip(),
        "request": {
            "method": method,
            "path": _redact(path),
            "headers": shown,
            "body": _redact(body),
        },
        "response": {"status": resp.status_code, "body": _redact(resp_body)},
    }
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{_counter:02d}-{name}.json").write_text(json.dumps(cap, indent=2) + "\n")
    print(f"{_counter:02d} {name}: {method} {_redact(path)} -> {resp.status_code}")
    return resp


def seed() -> None:
    from app.core.security import hash_password, hash_pin
    from app.db.models.admin_user import AdminRole, AdminUser
    from app.db.models.notification_preference import NotificationPreference
    from app.db.models.push_token import PushToken
    from app.db.models.user import KycLevel, User
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        for email, role in (
            (COMPOSER, AdminRole.superadmin),
            (APPROVER, AdminRole.superadmin),
            (OUTSIDER, AdminRole.compliance),
        ):
            db.add(
                AdminUser(
                    email=email,
                    password_hash=hash_password(PASSWORD),
                    full_name=email.split("@")[0].title(),
                    role=role,
                )
            )
        people = [
            (APP_PHONE, COMPOSER, 1, None),
            ("+2348000000012", "opted-in@example.com", 1, {"promotions": True}),
            ("+2348000000013", "muted@example.com", 1, {"announcements": False}),
            ("+2348000000014", "no-device@example.com", 0, None),
        ]
        for phone, email, tokens, prefs in people:
            user = User(
                phone=phone,
                email=email,
                full_name="Capture Tester",
                password_hash=hash_password(PASSWORD),
                pin_hash=hash_pin("1357"),
                kyc_level=KycLevel.tier_2,
                is_phone_verified=True,
                email_verified=True,
                is_active=True,
            )
            db.add(user)
            db.flush()
            if prefs:
                db.add(NotificationPreference(user_id=user.id, **prefs))
            for i in range(tokens):
                db.add(PushToken(user_id=user.id, fcm_token=f"capture-{phone}-{i}", platform="ios"))
        db.commit()
    finally:
        db.close()


def admin_client(email: str) -> tuple[httpx.Client, dict]:
    """Sign in through the real flow, enrolling two-factor on first use."""
    client = httpx.Client()
    r = client.post(f"{BASE}/admin/login", json={"email": email, "password": PASSWORD}, timeout=20)
    r.raise_for_status()
    token = r.json()["data"]["enrol_token"]
    r = client.post(f"{BASE}/admin/2fa/enrol/start", json={"enrol_token": token}, timeout=20)
    r.raise_for_status()
    code = pyotp.TOTP(r.json()["data"]["secret"]).now()
    r = client.post(
        f"{BASE}/admin/2fa/enrol/confirm", json={"enrol_token": token, "code": code}, timeout=20
    )
    r.raise_for_status()
    return client, {"X-CSRF-Token": client.cookies["admin_csrf"]}


def age_step_up(client: httpx.Client) -> None:
    """Make the last code older than 5 minutes, to capture STEP_UP_REQUIRED."""
    from redis.asyncio import Redis

    from app.api.deps import make_admin_session_store

    async def _age():
        redis = Redis.from_url(os.environ["REDIS_URL"], decode_responses=True)
        store = make_admin_session_store(redis)
        await store.set_mfa_at(client.cookies["admin_session"], store.now() - 600)
        await redis.aclose()

    asyncio.run(_age())


def start(name: str, *args: str) -> subprocess.Popen:
    log = open(LOG_DIR / f"broadcast-{name}.log", "ab")
    return subprocess.Popen(
        [sys.executable, "-m", *args],
        cwd=ROOT,
        env={**os.environ},
        stdout=log,
        stderr=subprocess.STDOUT,
    )


def wait_healthy() -> None:
    for _ in range(80):
        try:
            if httpx.get(f"http://127.0.0.1:{PORT}/api/v1/health", timeout=1).status_code == 200:
                return
        except httpx.HTTPError:
            time.sleep(0.5)
    raise RuntimeError("API did not become healthy")


def wait_sent(client: httpx.Client, ident: str) -> None:
    for _ in range(60):
        data = client.get(f"{BASE}/admin/broadcasts/{ident}", timeout=20).json()["data"]
        if data["status"] == "sent":
            return
        time.sleep(1)
    raise RuntimeError(f"the worker did not finish the broadcast: {data['status']}")


def run() -> None:
    a, ah = admin_client(COMPOSER)
    b, bh = admin_client(APPROVER)
    c, _ = admin_client(OUTSIDER)
    path = "/admin/broadcasts"
    news = {
        "type": "announcement",
        "title": "Virtual cards are here",
        "body": "Create a naira card in the app.",
        "destination": "cards",
    }
    offer = {"type": "promotion", "title": "Weekend offer", "body": "Buy airtime this weekend."}

    call(a, "meta", "GET", f"{path}/meta", admin=True)
    call(a, "reach-announcement", "GET", f"{path}/reach?type=announcement", admin=True)
    call(a, "reach-promotion", "GET", f"{path}/reach?type=promotion", admin=True)
    call(a, "list-empty", "GET", path, admin=True)
    call(c, "forbidden-role", "GET", path, admin=True, note="Signed in as a compliance admin.")
    call(
        a,
        "create-long-dash",
        "POST",
        path,
        admin=True,
        headers=ah,
        body={**news, "title": "Cards — now"},
    )
    call(
        a,
        "create-personal-data",
        "POST",
        path,
        admin=True,
        headers=ah,
        body={**news, "body": "Call 0803 123 4567."},
    )
    call(
        a,
        "create-bad-destination",
        "POST",
        path,
        admin=True,
        headers=ah,
        body={**news, "destination": "somewhere"},
    )
    night = (datetime.now(UTC) + timedelta(days=1)).replace(
        hour=22, minute=0, second=0, microsecond=0
    )
    call(
        a,
        "create-promotion-at-night",
        "POST",
        path,
        admin=True,
        headers=ah,
        body={**offer, "scheduled_at": night.isoformat()},
    )
    call(
        a,
        "create-past-time",
        "POST",
        path,
        admin=True,
        headers=ah,
        body={**news, "scheduled_at": (datetime.now(UTC) - timedelta(days=1)).isoformat()},
    )

    first = call(a, "create", "POST", path, admin=True, headers=ah, body=news).json()["data"]["id"]
    one = f"{path}/{first}"
    call(a, "get-draft", "GET", one, admin=True)
    call(
        a,
        "patch",
        "PATCH",
        one,
        admin=True,
        headers=ah,
        body={"body": "Make a naira card in the app."},
    )
    call(
        b,
        "test-no-account",
        "POST",
        f"{one}/test",
        admin=True,
        headers=bh,
        note="This admin's email has no app account.",
    )
    call(a, "test", "POST", f"{one}/test", admin=True, headers=ah)
    age_step_up(a)
    call(
        a,
        "submit-needs-step-up",
        "POST",
        f"{one}/submit",
        admin=True,
        headers=ah,
        body={"reason": "launch day"},
        note="Last authenticator code older than 5 minutes.",
    )
    a2, ah2 = relogin(a)
    pending = call(
        a2,
        "submit",
        "POST",
        f"{one}/submit",
        admin=True,
        headers=ah2,
        body={"reason": "launch day"},
    ).json()["data"]
    approval = pending["approval"]["id"]
    call(a2, "patch-while-pending", "PATCH", one, admin=True, headers=ah2, body={"title": "Other"})
    call(a2, "approval-get", "GET", f"/admin/approvals/{approval}", admin=True)
    call(
        a2,
        "approve-own-without-break-glass",
        "POST",
        f"/admin/approvals/{approval}/approve",
        admin=True,
        headers=ah2,
        body={},
    )
    call(
        a2,
        "approve-own-short-reason",
        "POST",
        f"/admin/approvals/{approval}/approve",
        admin=True,
        headers=ah2,
        body={"break_glass": True, "reason": "ok"},
    )
    call(
        b,
        "approve-second-admin",
        "POST",
        f"/admin/approvals/{approval}/approve",
        admin=True,
        headers=bh,
        body={"reason": "Checked the text."},
    )
    wait_sent(a2, first)
    call(a2, "get-sent", "GET", one, admin=True, note="After the worker delivered it.")
    call(
        a2,
        "cancel-sent",
        "POST",
        f"{one}/cancel",
        admin=True,
        headers=ah2,
        body={"reason": "too late"},
    )

    promo = call(a2, "create-promotion", "POST", path, admin=True, headers=ah2, body=offer).json()[
        "data"
    ]["id"]
    two = f"{path}/{promo}"
    waiting = call(
        a2,
        "submit-promotion",
        "POST",
        f"{two}/submit",
        admin=True,
        headers=ah2,
        body={"reason": "weekend"},
    ).json()["data"]
    call(
        a2,
        "reject",
        "POST",
        f"/admin/approvals/{waiting['approval']['id']}/reject",
        admin=True,
        headers=ah2,
        body={"reason": "change the wording"},
        note="The requester withdrawing their own request.",
    )
    call(a2, "get-after-reject", "GET", two, admin=True)
    waiting = call(
        a2,
        "resubmit-promotion",
        "POST",
        f"{two}/submit",
        admin=True,
        headers=ah2,
        body={"reason": "weekend"},
    ).json()["data"]
    call(
        a2,
        "approve-own-break-glass",
        "POST",
        f"/admin/approvals/{waiting['approval']['id']}/approve",
        admin=True,
        headers=ah2,
        body={"break_glass": True, "reason": "No second admin yet, I checked the text twice."},
    )

    later = (datetime.now(UTC) + timedelta(days=3)).replace(
        hour=9, minute=0, second=0, microsecond=0
    )
    third = call(
        a2,
        "create-scheduled",
        "POST",
        path,
        admin=True,
        headers=ah2,
        body={**news, "scheduled_at": later.isoformat()},
    ).json()["data"]["id"]
    call(
        a2,
        "cancel",
        "POST",
        f"{path}/{third}/cancel",
        admin=True,
        headers=ah2,
        body={"reason": "plans changed"},
    )
    call(
        a2,
        "cancel-again",
        "POST",
        f"{path}/{third}/cancel",
        admin=True,
        headers=ah2,
        body={"reason": "plans changed"},
    )
    call(a2, "get-missing", "GET", f"{path}/{MISSING}", admin=True)
    call(a2, "list", "GET", f"{path}?limit=2", admin=True)

    with httpx.Client() as app:
        r = app.post(
            f"{BASE}/auth/login", json={"phone": APP_PHONE, "password": PASSWORD}, timeout=20
        )
        r.raise_for_status()
        h = {"Authorization": f"Bearer {r.json()['data']['tokens']['access_token']}"}
        prefs = "/users/me/notification-preferences"
        call(app, "app-prefs", "GET", prefs, headers=h)
        call(app, "app-prefs-opt-in", "PATCH", prefs, headers=h, body={"promotions": True})
        call(
            app,
            "app-prefs-announcements-off",
            "PATCH",
            prefs,
            headers=h,
            body={"announcements": False},
        )
        call(
            app,
            "app-inbox",
            "GET",
            "/notifications",
            headers=h,
            note="Test send and both delivered broadcasts.",
        )


def relogin(old: httpx.Client) -> tuple[httpx.Client, dict]:
    """A fresh step-up for the composer without waiting for the next TOTP step:
    put the session's proof time back to now."""
    from redis.asyncio import Redis

    from app.api.deps import make_admin_session_store

    async def _fresh():
        redis = Redis.from_url(os.environ["REDIS_URL"], decode_responses=True)
        store = make_admin_session_store(redis)
        await store.set_mfa_at(old.cookies["admin_session"], store.now())
        await redis.aclose()

    asyncio.run(_fresh())
    return old, {"X-CSRF-Token": old.cookies["admin_csrf"]}


def main() -> int:
    import redis

    redis.Redis.from_url(os.environ["REDIS_URL"]).flushdb()
    seed()
    processes: list[subprocess.Popen] = []
    try:
        processes.append(
            start("api", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT))
        )
        processes.append(
            start(
                "worker",
                "celery",
                "-A",
                "app.workers.celery_app",
                "worker",
                "-l",
                "info",
                "-Q",
                "broadcasts",
                "--pool=threads",
                "--concurrency=1",
            )
        )
        wait_healthy()
        run()
    finally:
        for process in processes:
            process.send_signal(signal.SIGINT)
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
