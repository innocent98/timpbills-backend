"""Dev tool: capture real responses for POST /auth/password/forgot channel
delivery (SMS + verified email, cooldown, rate limit).

Starts uvicorn against a smoke DB seeded with scripts/seed_dev_user.py, then
writes each request/response pair to
``docs/fe-integration-captures/password-reset-delivery/NN-name.json``. Because
the endpoint always answers ``{ok: true}``, each forgot call also records the
server-side effect read back from the DB (``otp_codes`` + ``notification_logs``
rows created by that call), labelled ``server_side_effects``.

    DATABASE_URL=postgresql://test_user:test_password@localhost:55432/timpbills_smoke \\
    REDIS_URL=redis://localhost:56379/6 FORCE_FAKE_PROVIDERS=true \\
    ENVIRONMENT=development SECRET_KEY=smoke-secret \\
    poetry run python scripts/capture_password_reset_delivery.py

Captures are redacted: the seeded phone/email become placeholders.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "fe-integration-captures" / "password-reset-delivery"
PORT = int(os.environ.get("SIM_PORT", "8013"))
BASE = f"http://127.0.0.1:{PORT}/api/v1"
PHONE, LOCAL_PHONE, EMAIL = "+2348000000001", "08000000001", "dev@timpbills.test"
_counter = 0


def _redact(obj):
    if isinstance(obj, dict):
        return {k: _redact(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(v) for v in obj]
    if isinstance(obj, str):
        for real, fake in ((PHONE, "+2340000000000"), (LOCAL_PHONE, "08000000000"),
                           (EMAIL, "user@example.com")):
            obj = obj.replace(real, fake)
    return obj


def _db():
    from app.db.session import SessionLocal

    return SessionLocal()


def _user_id():
    from app.db.models.user import User

    db = _db()
    try:
        return db.query(User).filter(User.phone == PHONE).one().id
    finally:
        db.close()


def set_state(
    *, email_verified: bool, phone_verified: bool = True, deleted: bool = False,
) -> None:
    """Known state: no reset OTPs (so the cooldown is clear)."""
    from app.db.models.otp import OtpCode, OtpPurpose
    from app.db.models.user import User

    db = _db()
    try:
        u = db.query(User).filter(User.phone == PHONE).one()
        u.email_verified = email_verified
        u.is_phone_verified = phone_verified
        u.deleted_at = datetime.now(UTC) if deleted else None
        u.is_active = not deleted
        db.query(OtpCode).filter(
            OtpCode.user_id == u.id, OtpCode.purpose == OtpPurpose.password_reset,
        ).delete()
        db.commit()
    finally:
        db.close()


def effects_since(since: datetime) -> dict:
    from app.db.models.notification_log import NotificationLog
    from app.db.models.otp import OtpCode, OtpPurpose

    uid = _user_id()
    db = _db()
    try:
        otps = db.query(OtpCode).filter(
            OtpCode.user_id == uid, OtpCode.purpose == OtpPurpose.password_reset,
            OtpCode.created_at >= since,
        ).count()
        logs = (
            db.query(NotificationLog)
            .filter(NotificationLog.user_id == uid, NotificationLog.event == "otp",
                    NotificationLog.created_at >= since)
            .order_by(NotificationLog.created_at)
            .all()
        )
        return {
            "password_reset_otps_minted": otps,
            "notification_logs": [
                {"channel": r.channel.value, "provider": r.provider, "status": r.status.value}
                for r in logs
            ],
        }
    finally:
        db.close()


def call(name: str, body, *, effects: bool = True) -> httpx.Response:
    global _counter
    since = datetime.now(UTC)
    resp = httpx.post(BASE + "/auth/password/forgot", json=body, timeout=15)
    _counter += 1
    try:
        resp_body = resp.json()
    except ValueError:
        resp_body = resp.text
    cap = {
        "_note": ("Captured live by scripts/capture_password_reset_delivery.py. Phone/email "
                  "replaced by placeholders. server_side_effects is read from the DB after "
                  "the call, not part of the HTTP response."),
        "request": {"method": "POST", "path": "/auth/password/forgot", "body": _redact(body)},
        "response": {"status": resp.status_code, "headers": {
            k: v for k, v in resp.headers.items() if k.lower() in ("retry-after", "x-ratelimit-limit")
        }, "body": _redact(resp_body)},
    }
    if effects:
        time.sleep(0.3)
        cap["server_side_effects"] = effects_since(since)
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{_counter:02d}-{name}.json").write_text(json.dumps(cap, indent=2) + "\n")
    print(f"{_counter:02d} {name}: -> {resp.status_code} {cap.get('server_side_effects', '')}")
    return resp


def main() -> None:
    set_state(email_verified=True)
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
        cwd=ROOT, env={**os.environ},
        stdout=open(os.environ.get("CAPTURE_API_LOG", os.devnull), "ab"), stderr=subprocess.STDOUT,
    )
    try:
        for _ in range(60):
            try:
                if httpx.get(f"http://127.0.0.1:{PORT}/health", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.5)
        else:
            raise RuntimeError("API did not become healthy")

        # Minute 1 (3/min per-IP budget).
        call("phone-identifier-sms-and-email", {"identifier": LOCAL_PHONE})
        call("repeat-inside-cooldown-sends-nothing", {"identifier": LOCAL_PHONE})
        call("unknown-identifier-silent", {"identifier": "nobody@example.com"})
        call("error-429-rate-limited", {"identifier": LOCAL_PHONE}, effects=False)

        time.sleep(62)
        # Minute 2.
        set_state(email_verified=True)
        call("email-identifier-email-only", {"identifier": EMAIL.upper()})
        set_state(email_verified=False)
        call("unverified-email-identifier-falls-back-to-sms", {"identifier": EMAIL})
        call("error-422-missing-identifier", {}, effects=False)

        time.sleep(62)
        # Minute 3: 2026-12-09 hardening (verified phone only, grace window).
        set_state(email_verified=True, phone_verified=False)
        call("unverified-phone-gets-email-only", {"identifier": LOCAL_PHONE})
        set_state(email_verified=False, phone_verified=False)
        call("nothing-verified-gets-nothing", {"identifier": LOCAL_PHONE})
        set_state(email_verified=True, phone_verified=True, deleted=True)
        call("deletion-grace-window-gets-nothing", {"identifier": LOCAL_PHONE})
    finally:
        set_state(email_verified=True)
        server.send_signal(2)
        server.wait(timeout=10)


if __name__ == "__main__":
    main()
