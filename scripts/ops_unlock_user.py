"""Ops tool: clear one user's lockouts / rate limits, optionally set a password.

Run INSIDE the api container so it uses the app's own DB, Redis and hashing:

    read -rp "Phone: " PHONE; read -rsp "New password (blank = don't change): " NEW_PASSWORD; echo
    docker compose -f docker-compose.prod.yml exec -T -e PHONE="$PHONE" -e NEW_PASSWORD="$NEW_PASSWORD" \\
        api python scripts/ops_unlock_user.py
    unset NEW_PASSWORD

What it clears for that user:
- PIN lockout (``pin_locked:`` / ``pin_attempts:``; 5 wrong PINs = 30 min lock)
- per-user rate-limit windows (``user:<id>`` and ``pin-login:<id>`` buckets)
- today's OTP rows (resets the 60 s resend cooldown, the 10/day OTP cap and
  any exhausted 3-attempt code; pending codes stop working)

If NEW_PASSWORD is set it also does what an in-app password reset does: sets
the hash, revokes every session (``tokens_revoked_at`` + refresh tokens) and
removes the biometric key. Per-IP limits (login, forgot-password) are keyed
by IP, not user, and expire within a minute on their own.
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
from datetime import UTC, datetime

from redis.asyncio import Redis

from app.core.config import settings
from app.core.security import hash_password
from app.db.models.otp import OtpCode
from app.db.models.user import User
from app.db.session import SessionLocal
from app.services.biometric_revocation import delete_biometric_key
from app.services.token_store import RedisTokenStore
from app.utils.phone import InvalidPhoneFormat, normalize_to_e164


def _password_problem(pw: str) -> str | None:
    # Same rules as RegisterRequest.validate_password.
    if not 8 <= len(pw) <= 128:
        return "must be 8 to 128 characters"
    if not re.search(r"[A-Z]", pw):
        return "needs an uppercase letter"
    if not re.search(r"[a-z]", pw):
        return "needs a lowercase letter"
    if not re.search(r"\d", pw):
        return "needs a digit"
    return None


async def _clear_redis(redis: Redis, uid: str) -> int:
    keys = [f"pin_locked:{uid}", f"pin_attempts:{uid}"]
    for pattern in (f"*user:{uid}*", f"*pin-login:{uid}*"):
        keys += [k async for k in redis.scan_iter(match=pattern, count=500)]
    return await redis.delete(*keys) if keys else 0


async def main() -> int:
    raw_phone = os.environ.get("PHONE", "").strip()
    new_password = os.environ.get("NEW_PASSWORD", "")
    try:
        phone = normalize_to_e164(raw_phone)
    except InvalidPhoneFormat:
        print(f"error: not a Nigerian phone number: {raw_phone!r}")
        return 2
    if new_password and (problem := _password_problem(new_password)):
        print(f"error: password {problem}; nothing was changed")
        return 2

    db = SessionLocal()
    redis = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    try:
        user = db.query(User).filter(User.phone == phone).first()
        if user is None:
            print(f"error: no user with phone {phone}")
            return 1
        uid = str(user.id)

        cleared = await _clear_redis(redis, uid)
        midnight = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        otps = (
            db.query(OtpCode)
            .filter(OtpCode.user_id == user.id, OtpCode.created_at >= midnight)
            .delete(synchronize_session=False)
        )

        if new_password:
            user.password_hash = hash_password(new_password)
            user.tokens_revoked_at = datetime.now(UTC)
            delete_biometric_key(db, user.id)
        db.commit()
        if new_password:
            await RedisTokenStore(redis=redis).revoke_all(user_id=uid)

        print(f"user {uid}: cleared {cleared} redis lock/limit keys, {otps} OTP rows from today")
        if new_password:
            print("password set; all sessions signed out; biometric key removed")
        return 0
    finally:
        db.close()
        await redis.aclose()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
