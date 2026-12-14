"""PIN service — verifies user's 4-digit PIN and issues a short-lived
"money-ops" JWT used as X-Pin-Token on every money-moving endpoint.

Lockout: 5 consecutive wrong attempts locks the user for 30 minutes.
Counters live in Redis with TTL so they auto-expire.

B13 (Sprint 5d): adds ``pin_login`` for cold-start authentication —
mobile boots without a fresh access token, asks for the PIN, and trades
the persisted refresh + PIN for a fresh token pair. Reuses the same
lockout machinery as ``verify_async`` so brute-force attempts against
either entry point share the counter and 30-minute freeze.
"""
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from jwt import PyJWTError
from redis.asyncio import Redis
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logger import log
from app.core.redis_keys import (
    bio_pay_block_unbound_key,
    bio_pay_ok_key,
    bsid_from_claims,
)
from app.core.security import (
    create_access_token,
    create_refresh_token,
    decode_token,
    hash_pin_async,
    pin_needs_rehash,
    token_issued_at_or_before,
    verify_pin_async,
)
from app.db.models.customer_security import SecurityEvent
from app.db.models.user import User
from app.services.biometric_revocation import delete_biometric_key
from app.services.token_store import (
    TokenStore,
    commit_rotation,
    load_grace_pair,
    revoked_since_rotation,
    stamp_tokens_revoked,
)
from app.services.user_access_errors import ensure_can_sign_in

PIN_TOKEN_TTL = timedelta(minutes=5)
MAX_ATTEMPTS = 5
LOCKOUT_TTL_SECONDS = 30 * 60
REFRESH_TOKEN_TTL_DAYS = 30


class InvalidPin(Exception):
    pass


class PinLocked(Exception):
    pass


class PinNotSet(Exception):
    pass


class InvalidPinLoginToken(Exception):
    """Refresh token decode, type, or replay check failed."""


class UserNotFound(Exception):
    """User row for the refresh_token's sub doesn't exist."""


class AccountDisabled(Exception):
    """User row exists but is_active is False."""


class PinService:
    def __init__(self, *, db: Session, redis: Redis) -> None:
        self._db = db
        self._redis = redis

    def _attempts_key(self, user_id: UUID) -> str:
        return f"pin_attempts:{user_id}"

    def _lock_key(self, user_id: UUID) -> str:
        return f"pin_locked:{user_id}"

    async def is_locked(self, user_id: UUID) -> bool:
        return bool(await self._redis.exists(self._lock_key(user_id)))

    async def _register_failed_pin(self, user_id: UUID) -> None:
        """Increment the wrong-PIN counter and freeze on threshold. Shared
        between ``verify_async`` (warm-session money-ops) and ``pin_login``
        (cold-start) so brute force against either path trips the same lock."""
        attempts = await self._redis.incr(self._attempts_key(user_id))
        if attempts == 1:
            await self._redis.expire(
                self._attempts_key(user_id), LOCKOUT_TTL_SECONDS,
            )
        if attempts >= MAX_ATTEMPTS:
            await self._redis.set(
                self._lock_key(user_id), "1", ex=LOCKOUT_TTL_SECONDS,
            )
            if attempts == MAX_ATTEMPTS:
                self._record_lockout(user_id)

    def _record_lockout(self, user_id: UUID) -> None:
        """A durable row for monitoring (AML rule R08): the Redis counters
        expire. It never changes what the caller sees. Committed here because
        the request ends in InvalidPin; every caller has only read by now."""
        try:
            self._db.add(SecurityEvent(user_id=user_id, kind="pin_locked"))
            self._db.commit()
        except Exception as exc:  # noqa: BLE001 - the lock itself already holds
            self._db.rollback()
            log.error("pin_lockout_event_failed err=%s", type(exc).__name__)

    def mint_pin_token(self, user_id: UUID) -> str:
        """Mint the short-lived money-ops JWT (X-Pin-Token). Shared by PIN
        verification and biometric login."""
        return create_access_token(
            subject=str(user_id),
            extra={"scope": "money-ops"},
            expires_in=PIN_TOKEN_TTL,
        )

    async def verify_refresh_for_login(
        self, *, refresh_token: str, token_store: TokenStore,
    ) -> tuple[dict, str, str, dict | None]:
        """Decode + replay-check a refresh token for cold-start login.

        Returns (payload, user_id_str, jti, grace_pair). Raises
        InvalidPinLoginToken (revoking all sessions on replay)."""
        # 1. Decode refresh_token.
        try:
            payload = decode_token(refresh_token)
        except PyJWTError:
            raise InvalidPinLoginToken()
        if payload.get("typ") != "refresh":
            raise InvalidPinLoginToken()
        user_id = payload.get("sub")
        jti = payload.get("jti")
        if not user_id or not jti:
            raise InvalidPinLoginToken()

        # 2. Replay defense — the token_store must say this jti is still
        # active. If not, this is either a stolen-and-already-rotated
        # token or a logout artefact. Either way, nuke every session.
        # Reuse interval: a jti rotated out within the grace window is not a
        # replay; the cached pair is returned once the PIN (and every other
        # gate below) passes. revoke_all clears grace entries.
        grace_pair: dict | None = None
        if not await token_store.is_valid(user_id=user_id, jti=jti):
            grace_pair = await load_grace_pair(
                token_store, user_id=user_id, old_jti=jti, decode=decode_token,
            )
            if grace_pair is None:
                try:
                    user_uuid: UUID | None = UUID(user_id)
                except (TypeError, ValueError):
                    user_uuid = None  # malformed sub: no user row to clear
                if user_uuid is not None:
                    # A token minted before the user's last log-out-everywhere
                    # is dead, not a theft signal: refuse it without stamping
                    # again (it would kill the session opened after the reset).
                    owner = self._db.query(User).filter(User.id == user_uuid).first()
                    if owner is not None and token_issued_at_or_before(
                        payload, owner.tokens_revoked_at
                    ):
                        raise InvalidPinLoginToken()
                try:
                    if user_uuid is not None:
                        # Access tokens die with the refresh tokens, not at expiry.
                        stamp_tokens_revoked(self._db, user_uuid)
                        delete_biometric_key(self._db, user_uuid)
                        self._db.commit()
                finally:
                    # Clear the refresh keyspace even if the DB step failed.
                    await token_store.revoke_all(user_id=user_id)
                raise InvalidPinLoginToken()
        return payload, user_id, jti, grace_pair

    def load_active_user(self, user_id_str: str) -> User:
        """Load the user for a refresh token's sub. Raises
        InvalidPinLoginToken (bad UUID), UserNotFound, AccountDisabled."""
        # 3. Load user.
        try:
            user_uuid = UUID(user_id_str)
        except (TypeError, ValueError):
            raise InvalidPinLoginToken()
        user = self._db.query(User).filter(User.id == user_uuid).first()
        if user is None:
            raise UserNotFound()
        if user.is_active is False:
            raise AccountDisabled()
        ensure_can_sign_in(user)  # AML Task 5a: 403 ACCOUNT_SUSPENDED
        return user

    @staticmethod
    def check_not_revoked(user: User, payload: dict) -> None:
        # 4. tokens_revoked_at check — same gate get_current_user enforces
        # on the access-token side. A refresh token whose iat predates the
        # "log me out everywhere" stamp must not be honoured.
        if token_issued_at_or_before(payload, user.tokens_revoked_at):
            raise InvalidPinLoginToken()

    async def rotate_after_login(
        self,
        *,
        token_store: TokenStore,
        user_id_str: str,
        old_jti: str,
        grace_pair: dict | None,
        user: User,
        revoked_before: datetime | None,
        bsid: str | None = None,
    ) -> tuple[str, str]:
        """``revoked_before`` is ``user.tokens_revoked_at`` as read when the old
        refresh token was checked against it (see ``revoked_since_rotation``)."""
        # 9. Rotate refresh — mint + persist the new pair, THEN retire the
        # consumed jti (a failure mid-way must not burn the token). Same
        # shape as /auth/refresh so mobile can reuse the token-storage path.
        if grace_pair is not None:
            return grace_pair["access_token"], grace_pair["refresh_token"]

        new_jti = uuid4().hex
        new_access = create_access_token(
            subject=user_id_str, extra={"bsid": bsid} if bsid else None
        )
        new_refresh = create_refresh_token(
            subject=user_id_str,
            jti=new_jti,
            expires_in=timedelta(days=REFRESH_TOKEN_TTL_DAYS),
            bsid=bsid,
        )
        pair = await commit_rotation(
            token_store,
            user_id=user_id_str,
            old_jti=old_jti,
            new_jti=new_jti,
            pair={"access_token": new_access, "refresh_token": new_refresh},
            refresh_ttl_seconds=REFRESH_TOKEN_TTL_DAYS * 86400,
            grace_seconds=settings.REFRESH_REUSE_GRACE_SECONDS,
        )
        if await revoked_since_rotation(
            self._db, user, revoked_before, token_store, new_jti=new_jti
        ):
            raise InvalidPinLoginToken()
        return pair["access_token"], pair["refresh_token"]

    async def _mark_bio_pay_ok(self, user_id: UUID, bsid: str | None) -> None:
        """A PIN was typed in this biometric session: lift its first-payment block."""
        if bsid:
            await self._redis.set(
                bio_pay_ok_key(user_id, bsid), "1", ex=REFRESH_TOKEN_TTL_DAYS * 86400
            )

    async def verify_async(self, *, user_id: UUID, pin: str, bsid: str | None = None) -> str:
        """Verify the PIN and return the pin_token JWT.

        ``bsid`` is the caller's own biometric session id (bearer claim); only
        that session gets its PIN-entered marker. Any successful PIN also
        clears the unbound per-user block (gate-routed biometric sign in).

        Raises InvalidPin, PinLocked, or PinNotSet.
        """
        if await self.is_locked(user_id):
            raise PinLocked()

        user = self._db.query(User).filter(User.id == user_id).first()
        if user is None or user.pin_hash is None:
            raise PinNotSet()

        if not await verify_pin_async(pin, user.pin_hash):
            await self._register_failed_pin(user_id)
            raise InvalidPin()

        await self._redis.delete(self._attempts_key(user_id))
        await self._mark_bio_pay_ok(user_id, bsid)
        await self._redis.delete(bio_pay_block_unbound_key(user_id))

        # Transparent rehash: legacy bcrypt PIN → argon2id on next successful
        # verify. Same pattern as the login password rehash. New users set PINs
        # directly with argon2id; this branch only fires for existing users.
        if pin_needs_rehash(user.pin_hash):
            user.pin_hash = await hash_pin_async(pin)
            self._db.commit()

        return self.mint_pin_token(user_id)

    async def pin_login(
        self,
        *,
        refresh_token: str,
        pin: str,
        token_store: TokenStore,
    ) -> tuple[str, str]:
        """Cold-start PIN login: validate refresh_token + PIN → issue a
        fresh access + refresh token pair (rotates the refresh).

        Replay defense: a refresh_token whose jti is not in the
        RedisTokenStore is treated as a replay attempt and revokes ALL
        of the user's sessions before raising InvalidPinLoginToken.

        Raises:
            InvalidPinLoginToken — decode failure, wrong typ, missing
                claims, replay, or stale-iat (tokens_revoked_at).
            UserNotFound — sub does not resolve to a row.
            AccountDisabled — user.is_active is False.
            PinNotSet — defensive: should never trip with a valid refresh,
                but if pin_hash is null we refuse cold-start auth.
            PinLocked — too many recent wrong attempts.
            InvalidPin — PIN does not match.

        Returns: (access_token, refresh_token) on success.
        """
        payload, user_id, jti, grace_pair = await self.verify_refresh_for_login(
            refresh_token=refresh_token, token_store=token_store,
        )
        user = self.load_active_user(user_id)
        self.check_not_revoked(user, payload)
        revoked_before = user.tokens_revoked_at

        # 5. Lockout — checked AFTER the refresh validation so a stolen
        # refresh on a locked account doesn't leak lockout state (the
        # caller already failed at the token layer).
        if await self.is_locked(user.id):
            raise PinLocked()

        # 6. PIN must be set. Defensive: a user without a pin_hash
        # shouldn't have been issued a refresh token in the first place
        # (the post-verify flow requires PIN setup), but if somehow they
        # do, /pin-login refuses rather than minting tokens.
        if user.pin_hash is None:
            raise PinNotSet()

        # 7. Verify PIN with attempts counter / lockout.
        if not await verify_pin_async(pin, user.pin_hash):
            await self._register_failed_pin(user.id)
            raise InvalidPin()

        await self._redis.delete(self._attempts_key(user.id))
        bsid = bsid_from_claims(payload)
        await self._mark_bio_pay_ok(user.id, bsid)
        await self._redis.delete(bio_pay_block_unbound_key(user.id))

        # 8. Transparent argon2 rehash on legacy bcrypt PINs.
        if pin_needs_rehash(user.pin_hash):
            user.pin_hash = await hash_pin_async(pin)
            self._db.commit()

        return await self.rotate_after_login(
            token_store=token_store,
            user_id_str=user_id,
            old_jti=jti,
            grace_pair=grace_pair,
            user=user,
            revoked_before=revoked_before,
            bsid=bsid,
        )

    async def change_pin(
        self,
        *,
        user: User,
        refresh_token: str | None,
        old_pin: str,
        new_pin: str,
        token_store: TokenStore,
    ) -> tuple[str, str] | None:
        """Rotate the PIN, revoke every session, return a fresh pair for the
        caller's device.

        A bearer access token alone must not be enough to rotate a PIN and
        evict the owner, so the caller's own live refresh token is required
        and verified (signature, typ, sub == user, still live in the store,
        not predating a revocation stamp) BEFORE the PIN is looked at. A bad
        token revokes nothing. The old PIN then goes through the same
        Redis attempt counter / 30-minute lockout as pin-login and money ops.

        Returns None on the legacy path (``refresh_token`` absent, see below).

        Raises: InvalidPinLoginToken, PinLocked, PinNotSet, InvalidPin.
        """
        if refresh_token is None:
            # TODO(remove once app >= 1.2.5+8 is the minimum supported
            # version): transition fallback for app builds that predate the
            # required ``refresh_token``. Lockout and old-PIN verification
            # still apply; the PIN changes but no session is revoked and no
            # tokens are returned. Only an ABSENT field lands here: an empty
            # or invalid value is rejected below, never downgraded.
            log.warning(
                "pin_change_legacy_no_refresh_token user_id=%s", user.id
            )
            await self._verify_old_pin(user, old_pin)
            user.pin_hash = await hash_pin_async(new_pin)  # type: ignore[assignment]
            delete_biometric_key(self._db, user.id)
            self._db.commit()
            return None
        if not refresh_token:
            raise InvalidPinLoginToken()
        try:
            payload = decode_token(refresh_token)
        except PyJWTError:
            raise InvalidPinLoginToken()
        jti = payload.get("jti")
        if (
            payload.get("typ") != "refresh"
            or not jti
            or payload.get("sub") != str(user.id)
            or not await token_store.is_valid(user_id=str(user.id), jti=jti)
        ):
            raise InvalidPinLoginToken()
        if token_issued_at_or_before(payload, user.tokens_revoked_at):
            raise InvalidPinLoginToken()

        await self._verify_old_pin(user, old_pin)
        user.pin_hash = await hash_pin_async(new_pin)  # type: ignore[assignment]
        # Stamp at full precision (the revocation compare is millisecond-exact,
        # so truncating the stamp would leave tokens minted earlier in the same
        # second alive) and date the caller's NEW pair one millisecond after it:
        # newer than the stamp (not born revoked), every earlier token revoked,
        # no waiting in the request.
        stamp = datetime.now(UTC)
        user.tokens_revoked_at = stamp  # type: ignore[assignment]
        delete_biometric_key(self._db, user.id)
        self._db.commit()
        await token_store.revoke_all(user_id=str(user.id))

        # The new pair deliberately carries no bsid: the PIN was just typed and the
        # biometric key is deleted above, so this session is an ordinary one.
        issued_at = stamp + timedelta(milliseconds=1)
        new_jti = uuid4().hex
        access = create_access_token(
            subject=str(user.id), extra={"iat": issued_at}
        )
        refresh = create_refresh_token(
            subject=str(user.id),
            jti=new_jti,
            expires_in=timedelta(days=REFRESH_TOKEN_TTL_DAYS),
            issued_at=issued_at,
        )
        await token_store.save(
            user_id=str(user.id),
            jti=new_jti,
            ttl_seconds=REFRESH_TOKEN_TTL_DAYS * 86400,
        )
        return access, refresh

    async def _verify_old_pin(self, user: User, old_pin: str) -> None:
        """Shared lockout + counter + hash check for both change_pin paths."""
        uid: UUID = user.id  # type: ignore[assignment]
        pin_hash: str | None = user.pin_hash  # type: ignore[assignment]
        if await self.is_locked(uid):
            raise PinLocked()
        if pin_hash is None:
            raise PinNotSet()
        if not await verify_pin_async(old_pin, pin_hash):
            await self._register_failed_pin(uid)
            raise InvalidPin()
        await self._redis.delete(self._attempts_key(uid))
