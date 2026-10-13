# Biometric unlock and payments (backend) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Backend for device-bound biometric unlock and payment approval: key storage, Redis challenges, ECDSA P-256 verification, five `/auth/biometric` endpoints, revocation hooks, security alert.

**Architecture:** A `biometric_keys` table (one row per user) stores the device's P-256 public key. `BiometricService` issues single-use purpose-bound challenges in Redis and verifies signatures with `cryptography`. Unlock reuses PIN-login's refresh verification and rotation (extracted from `PinService` into shared methods); payment approval reuses the money-ops `pin_token` minter.

**Tech Stack:** FastAPI, sync SQLAlchemy 2, Alembic, redis-py 5 asyncio (fakeredis in tests), `cryptography` (ECDSA P-256 / SHA-256), python-jose, slowapi, pytest + pytest-asyncio, SQLite in tests.

**Spec:** `docs/superpowers/specs/2026-10-13-biometric-unlock-and-payments-design.md` (read it first; decisions D1 to D11).

## Global Constraints

- Branch `feat/biometric` (off `origin/develop`). Commits: **no AI attribution of any kind** (no `Co-Authored-By`, no "Generated with"). Verify with `git log --format=%B origin/develop..HEAD | grep -iE "co-authored|claude|generated"` → no output.
- Signed message, exact bytes (UTF-8): `timpbills-bio-v1|{purpose}|{nonce}|{user_id}|{device_id}`; `purpose ∈ {enroll, unlock, pay}`; `user_id` is the canonical UUID string (`str(uuid)`).
- Signature: ECDSA over SHA-256, DER-encoded, base64 (standard alphabet). Public key: SubjectPublicKeyInfo DER, base64, curve SECP256R1 only.
- Challenge: Redis key `bio_chal:{nonce}`, value JSON `{"user_id","device_id","purpose"}`, TTL 60 s, created with `nx=True`, consumed with `GETDEL`. Nonce = `secrets.token_urlsafe(32)`.
- `device_id`: 16 to 64 chars matching `^[A-Za-z0-9_-]+$`. `platform ∈ {ios, android}`. `biometric_type ∈ {face_id, touch_id, fingerprint, face}`.
- New error codes (added to `_ERROR_MAP` in `app/api/v1/endpoints/auth.py`): `BIOMETRIC_DISABLED` 503, `BIOMETRIC_NOT_ENROLLED` 404, `BIOMETRIC_INVALID_SIGNATURE` 401, `CHALLENGE_EXPIRED` 410.
- Kill switch `AUTH_BIOMETRIC_ENABLED: bool = True` in `app/core/config.py`.
- PIN lockout (`pin_locked:{uid}`) blocks biometric unlock and verify. Bad signatures never touch `pin_attempts:{uid}`.
- Never log keys, signatures, nonces or tokens.
- User-facing copy: no em or en dashes.
- Pytest rewrites `tests/api/_kyc_contract/*.json`: revert with `git checkout -- tests/api/_kyc_contract/` before committing; never commit them.
- Local CI (`.github/workflows/ci.yml`): `poetry run ruff check app tests`; `ruff format --check` and `mypy app` are continue-on-error (add no new errors in touched files); `alembic upgrade head` on a fresh Postgres; full `poetry run pytest`. Local services: Postgres 15 on **55432** (`sr-ci-pg`, user/pass `test_user`/`test_password`) and Redis 7 on **56379** (`sr-ci-redis`). **Ports 5432/6379 belong to another project; never use them.** Move `.env` aside while running pytest (restore after).

## Review Focus

1. **Cross-purpose replay**: a signature made for an `unlock` challenge submitted to `/verify` (or vice versa) must fail with `CHALLENGE_EXPIRED` and must not mint anything. Test in Task 4.
2. **Challenge issued to user A, used by user B** (B holds a valid refresh/bearer): rejected, because the message is rebuilt from the stored challenge's `user_id`. Test in Task 4.
3. **Replaced device**: phone 1 enrolled, phone 2 enrolls, phone 1 tries unlock with its still-valid key → `BIOMETRIC_NOT_ENROLLED`. Test in Task 4.
4. **Locked account**: 5 wrong PINs, then a perfect biometric unlock and verify → `PIN_LOCKED`; and 10 bad signatures leave `pin_attempts` unset. Test in Task 4.
5. **Malformed inputs**: non-base64 signature, a P-384 or RSA public key, truncated DER, empty strings → clean 4xx codes, never 500. Tests in Task 3 (service) and Task 5 (API, 422 or coded error).

---

## File structure

| File | Responsibility |
|---|---|
| `app/db/models/biometric_key.py` (create) | ORM model |
| `alembic/versions/202610130100_add_biometric_keys.py` (create) | migration |
| `app/services/biometric_crypto.py` (create) | pure functions: message builder, public-key load/validate, signature verify. No I/O |
| `app/services/biometric_service.py` (create) | challenges (Redis), enroll / unlock / verify / revoke orchestration |
| `app/services/pin_service.py` (modify) | extract shared login helpers + `mint_pin_token`, public `is_locked` |
| `app/schemas/biometric.py` (create) | request/response models |
| `app/api/v1/endpoints/biometric.py` (create) | router `/auth/biometric` |
| `app/core/limiter.py` (modify) | generalise `pin_login_bucket` |
| `app/api/v1/endpoints/auth.py` (modify) | error codes, `/me` fields, revocation in logout + password change |
| `app/services/auth_service.py`, `admin_service.py`, `account_deletion_service.py`, `workers/tasks/account_tasks.py` (modify) | revocation hooks |
| `app/services/notification_service.py` (modify) | `BIOMETRIC_ENABLED` event |

---

### Task 1: Dependency, model and migration

**Files:**
- Modify: `pyproject.toml` (add `cryptography = ">=44"` under `[tool.poetry.dependencies]`), `poetry.lock` (via `poetry lock --no-update`)
- Create: `app/db/models/biometric_key.py`, `alembic/versions/202610130100_add_biometric_keys.py`
- Modify: `app/db/base.py` (add `biometric_key` to the model import tuple)
- Test: `tests/db/test_biometric_key_model.py`

**Interfaces:**
- Produces: `BiometricKey` with columns `id, user_id (unique, FK users.id ondelete CASCADE), device_id: str, public_key: str, platform: str, last_used_at: datetime | None, created_at, updated_at`.

- [ ] **Step 1: Write the failing test**

```python
# tests/db/test_biometric_key_model.py
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from app.core.security import hash_pin
from app.db.models.biometric_key import BiometricKey
from app.db.models.user import User


def _user(db):
    s = uuid4().hex[:8]
    u = User(email=f"bio_{s}@example.com", phone=f"+234801{s[:7]}", full_name="Bio",
             password_hash="x", pin_hash=hash_pin("1357"))
    db.add(u); db.commit(); db.refresh(u)
    return u


def test_one_key_per_user(db_session):
    u = _user(db_session)
    db_session.add(BiometricKey(user_id=u.id, device_id="dev_aaaaaaaaaaaaaaaa", public_key="AAA", platform="ios"))
    db_session.commit()
    db_session.add(BiometricKey(user_id=u.id, device_id="dev_bbbbbbbbbbbbbbbb", public_key="BBB", platform="android"))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_roundtrip(db_session):
    u = _user(db_session)
    row = BiometricKey(user_id=u.id, device_id="dev_cccccccccccccccc", public_key="CCC", platform="ios")
    db_session.add(row); db_session.commit(); db_session.refresh(row)
    assert row.id is not None and row.last_used_at is None and row.created_at is not None
```

(If `tests/db/` does not exist, create it with an empty `__init__.py`.)

- [ ] **Step 2: Run, expect FAIL** (`ModuleNotFoundError: app.db.models.biometric_key`)

Run: `poetry run pytest tests/db/test_biometric_key_model.py -q`

- [ ] **Step 3: Implement model** (mirror `app/db/models/push_token.py` style)

```python
# app/db/models/biometric_key.py
"""Device-bound biometric public key (Phase 2 auth). One row per user:
enrolling a new device replaces the row (spec D5)."""
import uuid

from sqlalchemy import Column, DateTime, ForeignKey, String, Text
from sqlalchemy.dialects.postgresql import UUID

from app.db.base_class import Base  # use the same Base import push_token.py uses
from app.db.mixins import TimestampMixin


class BiometricKey(TimestampMixin, Base):
    __tablename__ = "biometric_keys"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False, unique=True, index=True,
    )
    device_id = Column(String(64), nullable=False)
    public_key = Column(Text, nullable=False)
    platform = Column(String(16), nullable=False)
    last_used_at = Column(DateTime(timezone=True), nullable=True)
```

Copy the exact `Base` import line from `app/db/models/push_token.py` (the line above is illustrative of its location). Add `biometric_key` to the import tuple in `app/db/base.py`.

- [ ] **Step 4: Migration.** Find the head: `poetry run alembic heads` (expect `202608291200`). Create `alembic/versions/202610130100_add_biometric_keys.py` with `revision = "202610130100"`, `down_revision = "<head>"`, creating the table with the columns above (`created_at`/`updated_at` exactly as the mixin defines them; copy from the migration that created `push_tokens`), unique index `ix_biometric_keys_user_id` on `user_id`, FK `ondelete="CASCADE"`. `downgrade()` drops index and table.

- [ ] **Step 5: Add dependency**: `poetry add "cryptography>=44"` (keeps lock consistent). Confirm `poetry run python -c "import cryptography"`.

- [ ] **Step 6: Run tests, expect PASS**; then verify migration on a fresh Postgres:

```bash
PGPASSWORD=test_password psql -h localhost -p 55432 -U test_user -d test_db -qc "DROP DATABASE IF EXISTS bio_mig; CREATE DATABASE bio_mig"
DATABASE_URL=postgresql://test_user:test_password@localhost:55432/bio_mig SECRET_KEY=x ENVIRONMENT=test poetry run alembic upgrade head
DATABASE_URL=postgresql://test_user:test_password@localhost:55432/bio_mig SECRET_KEY=x ENVIRONMENT=test poetry run alembic downgrade -1
DATABASE_URL=postgresql://test_user:test_password@localhost:55432/bio_mig SECRET_KEY=x ENVIRONMENT=test poetry run alembic upgrade head
```
Expected: all three succeed.

- [ ] **Step 7: Commit** `feat(biometric): biometric_keys table and cryptography dependency`

---

### Task 2: Extract shared login helpers from PinService (no behaviour change)

**Files:**
- Modify: `app/services/pin_service.py`
- Test: `tests/services/test_pin_service.py` (add), existing `tests/services/test_pin_service.py`, `tests/api/test_pin_login.py`, `tests/services/test_auth_service_refresh_replay.py` must pass unchanged

**Interfaces:**
- Produces (all on `PinService`):
  - `async def is_locked(self, user_id: UUID) -> bool` (rename of `_is_locked`; keep `_is_locked = is_locked` alias only if other modules reference it: `grep -rn "_is_locked" app tests`)
  - `def mint_pin_token(self, user_id: UUID) -> str`
  - `async def verify_refresh_for_login(self, *, refresh_token: str, token_store: TokenStore) -> tuple[dict, str, str, dict | None]` → `(payload, user_id_str, jti, grace_pair)`; raises `InvalidPinLoginToken` (and calls `revoke_all` on replay) exactly as steps 1-2 today
  - `def load_active_user(self, user_id_str: str) -> User`; raises `InvalidPinLoginToken` (bad UUID), `UserNotFound`, `AccountDisabled`
  - `@staticmethod def check_not_revoked(user: User, payload: dict) -> None`; raises `InvalidPinLoginToken`
  - `async def rotate_after_login(self, *, token_store: TokenStore, user_id_str: str, old_jti: str, grace_pair: dict | None) -> tuple[str, str]`

- [ ] **Step 1: Write the failing test** (append to `tests/services/test_pin_service.py`)

```python
@pytest.mark.asyncio
async def test_mint_pin_token_matches_verify_shape(db_session):
    fake_redis = FakeRedis(decode_responses=True)
    svc = PinService(db=db_session, redis=fake_redis)
    user = _make_user(db_session)
    payload = jwt.decode(svc.mint_pin_token(user.id), settings.SECRET_KEY, algorithms=["HS256"])
    assert payload["sub"] == str(user.id) and payload["scope"] == "money-ops"
    assert payload["exp"] - payload["iat"] == 300
    assert await svc.is_locked(user.id) is False
    await fake_redis.aclose()
```

- [ ] **Step 2: Run, expect FAIL** (`AttributeError: mint_pin_token`)

- [ ] **Step 3: Refactor.** Move code verbatim from `pin_login` into the helpers (steps 1-2 → `verify_refresh_for_login`, 3 → `load_active_user`, 4 → `check_not_revoked`, 9 → `rotate_after_login`); `verify_async` ends with `return self.mint_pin_token(user_id)`. `pin_login` becomes:

```python
payload, user_id, jti, grace_pair = await self.verify_refresh_for_login(
    refresh_token=refresh_token, token_store=token_store)
user = self.load_active_user(user_id)
self.check_not_revoked(user, payload)
if await self.is_locked(user.id):
    raise PinLocked()
if user.pin_hash is None:
    raise PinNotSet()
if not await verify_pin_async(pin, user.pin_hash):
    await self._register_failed_pin(user.id)
    raise InvalidPin()
await self._redis.delete(self._attempts_key(user.id))
if pin_needs_rehash(user.pin_hash):
    user.pin_hash = await hash_pin_async(pin)
    self._db.commit()
return await self.rotate_after_login(
    token_store=token_store, user_id_str=user_id, old_jti=jti, grace_pair=grace_pair)
```
Keep the existing comments with the code they describe.

- [ ] **Step 4: Run** `poetry run pytest tests/services/test_pin_service.py tests/api/test_pin_login.py tests/services/test_auth_service_refresh_replay.py tests/api/test_pin_change.py -q` → all PASS.

- [ ] **Step 5: Commit** `refactor(pin): extract shared login helpers and pin token minter`

---

### Task 3: Crypto core (pure functions)

**Files:**
- Create: `app/services/biometric_crypto.py`
- Test: `tests/services/test_biometric_crypto.py`

**Interfaces:**
- Produces:
  - `MESSAGE_VERSION = "timpbills-bio-v1"`
  - `def build_message(*, purpose: str, nonce: str, user_id: str, device_id: str) -> bytes`
  - `class InvalidPublicKey(Exception)`, `class InvalidBiometricSignature(Exception)`
  - `def load_public_key(public_key_b64: str) -> ec.EllipticCurvePublicKey` (raises `InvalidPublicKey` for bad base64, bad DER, non-EC, non-P-256)
  - `def verify_signature(*, public_key_b64: str, message: bytes, signature_b64: str) -> None` (raises `InvalidPublicKey` / `InvalidBiometricSignature`; never anything else)
- Test helper (also used by Tasks 4-6, put in `tests/biometric_helpers.py`):

```python
# tests/biometric_helpers.py
import base64

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec


class FakeDeviceKey:
    """Stands in for the Secure Enclave / Keystore key in tests."""

    def __init__(self, curve: ec.EllipticCurve | None = None) -> None:
        self._priv = ec.generate_private_key(curve or ec.SECP256R1())

    @property
    def public_b64(self) -> str:
        der = self._priv.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        return base64.b64encode(der).decode()

    def sign(self, message: bytes) -> str:
        return base64.b64encode(self._priv.sign(message, ec.ECDSA(hashes.SHA256()))).decode()
```

- [ ] **Step 1: Write the failing tests**

```python
# tests/services/test_biometric_crypto.py
import base64

import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives import serialization

from app.services.biometric_crypto import (
    InvalidBiometricSignature, InvalidPublicKey, build_message, load_public_key, verify_signature,
)
from tests.biometric_helpers import FakeDeviceKey

UID = "5b1f7c2e-0000-4000-8000-000000000001"


def _msg(**kw):
    base = dict(purpose="unlock", nonce="n1", user_id=UID, device_id="dev_aaaaaaaaaaaaaaaa")
    base.update(kw)
    return build_message(**base)


def test_message_format_is_exact():
    assert _msg() == f"timpbills-bio-v1|unlock|n1|{UID}|dev_aaaaaaaaaaaaaaaa".encode()


def test_valid_signature_passes():
    k = FakeDeviceKey()
    verify_signature(public_key_b64=k.public_b64, message=_msg(), signature_b64=k.sign(_msg()))


@pytest.mark.parametrize("field,value", [
    ("purpose", "pay"), ("nonce", "n2"), ("user_id", "5b1f7c2e-0000-4000-8000-000000000002"),
    ("device_id", "dev_bbbbbbbbbbbbbbbb"),
])
def test_signature_bound_to_every_field(field, value):
    k = FakeDeviceKey()
    sig = k.sign(_msg())
    with pytest.raises(InvalidBiometricSignature):
        verify_signature(public_key_b64=k.public_b64, message=_msg(**{field: value}), signature_b64=sig)


def test_wrong_key_fails():
    a, b = FakeDeviceKey(), FakeDeviceKey()
    with pytest.raises(InvalidBiometricSignature):
        verify_signature(public_key_b64=b.public_b64, message=_msg(), signature_b64=a.sign(_msg()))


@pytest.mark.parametrize("sig", ["", "!!!notbase64", base64.b64encode(b"\x30\x02\x00").decode()])
def test_malformed_signature_is_clean_error(sig):
    k = FakeDeviceKey()
    with pytest.raises(InvalidBiometricSignature):
        verify_signature(public_key_b64=k.public_b64, message=_msg(), signature_b64=sig)


def test_p384_key_rejected():
    with pytest.raises(InvalidPublicKey):
        load_public_key(FakeDeviceKey(ec.SECP384R1()).public_b64)


def test_rsa_key_rejected():
    der = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    with pytest.raises(InvalidPublicKey):
        load_public_key(base64.b64encode(der).decode())


@pytest.mark.parametrize("pk", ["", "@@@", base64.b64encode(b"truncated").decode()])
def test_garbage_key_rejected(pk):
    with pytest.raises(InvalidPublicKey):
        load_public_key(pk)
```

- [ ] **Step 2: Run, expect FAIL** (module missing)

- [ ] **Step 3: Implement**

```python
# app/services/biometric_crypto.py
"""Pure crypto helpers for biometric auth (spec §3.2). No I/O.

The device signs ``timpbills-bio-v1|{purpose}|{nonce}|{user_id}|{device_id}``
with a P-256 key that only the Secure Enclave / Keystore can use after a
biometric match. Every field is inside the signed bytes, so a signature
cannot be moved to another purpose, challenge, user or device.
"""
import base64
import binascii

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

MESSAGE_VERSION = "timpbills-bio-v1"


class InvalidPublicKey(Exception):
    pass


class InvalidBiometricSignature(Exception):
    pass


def build_message(*, purpose: str, nonce: str, user_id: str, device_id: str) -> bytes:
    return f"{MESSAGE_VERSION}|{purpose}|{nonce}|{user_id}|{device_id}".encode()


def _b64decode(value: str) -> bytes:
    return base64.b64decode(value, validate=True)


def load_public_key(public_key_b64: str) -> ec.EllipticCurvePublicKey:
    try:
        key = serialization.load_der_public_key(_b64decode(public_key_b64))
    except (binascii.Error, ValueError, TypeError) as exc:
        raise InvalidPublicKey() from exc
    if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
        raise InvalidPublicKey()
    return key


def verify_signature(*, public_key_b64: str, message: bytes, signature_b64: str) -> None:
    key = load_public_key(public_key_b64)
    try:
        signature = _b64decode(signature_b64)
        if not signature:
            raise InvalidBiometricSignature()
        key.verify(signature, message, ec.ECDSA(hashes.SHA256()))
    except (InvalidSignature, binascii.Error, ValueError, TypeError) as exc:
        raise InvalidBiometricSignature() from exc
```

- [ ] **Step 4: Run, expect PASS.** `poetry run ruff check app/services/biometric_crypto.py tests/services/test_biometric_crypto.py tests/biometric_helpers.py`

- [ ] **Step 5: Commit** `feat(biometric): P-256 signature verification core`

---

### Task 4: BiometricService (challenges, enroll, unlock, verify, revoke)

**Files:**
- Create: `app/services/biometric_service.py`
- Modify: `app/api/deps.py` (add `get_biometric_service`, mirror `get_pin_service` at ~:334)
- Test: `tests/services/test_biometric_service.py`

**Interfaces:**
- Consumes: Task 2 `PinService` helpers, Task 3 crypto, `TokenStore`, `BiometricKey`.
- Produces:

```python
Purpose = Literal["enroll", "unlock", "pay"]
CHALLENGE_TTL_SECONDS = 60
class ChallengeExpired(Exception): ...
class BiometricNotEnrolled(Exception): ...
# re-exported: InvalidBiometricSignature, InvalidPublicKey (from biometric_crypto)

class BiometricService:
    def __init__(self, *, db: Session, redis: Redis, pin_service: PinService) -> None
    async def create_challenge(self, *, user_id: UUID, device_id: str, purpose: Purpose) -> str  # nonce
    async def user_id_for_unlock_challenge(self, *, refresh_token: str) -> UUID  # decode + typ only; raises InvalidPinLoginToken
    async def enroll(self, *, user: User, device_id: str, public_key_b64: str, platform: str,
                     pin: str, nonce: str, signature_b64: str) -> BiometricKey
    async def unlock(self, *, refresh_token: str, device_id: str, nonce: str, signature_b64: str,
                     token_store: TokenStore) -> tuple[str, str]
    async def verify_for_payment(self, *, user: User, device_id: str, nonce: str, signature_b64: str) -> str
    def revoke(self, *, user_id: UUID) -> None
    def get_key(self, *, user_id: UUID) -> BiometricKey | None
```

Behaviour (order matters; it is the security contract):
- `create_challenge`: `nonce = secrets.token_urlsafe(32)`; `await redis.set(f"bio_chal:{nonce}", json.dumps({...,"user_id": str(user_id)}), ex=60, nx=True)`.
- `_consume(nonce, purpose, user_id, device_id)`: `raw = await redis.getdel(key)`; missing → `ChallengeExpired`; stored purpose/user_id/device_id differ from expected → `ChallengeExpired`. Returns the **stored** values used to build the message.
- `enroll`: `PinService.verify_async(user_id, pin)` (raises `PinLocked`/`InvalidPin`/`PinNotSet`; wrong PIN counts) → `load_public_key` → `_consume(purpose="enroll", user, device)` → `verify_signature` with the **submitted** key → upsert row by `user_id` (update device_id/public_key/platform, reset `last_used_at`) → commit. (Notification is queued by the endpoint, Task 7.)
- `unlock`: `payload, uid, jti, grace = pin.verify_refresh_for_login(...)` → `user = pin.load_active_user(uid)` → `pin.check_not_revoked(user, payload)` → `if await pin.is_locked(user.id): raise PinLocked()` → row = key for user; `row is None or row.device_id != device_id` → `BiometricNotEnrolled` → `_consume("unlock", user.id, device_id)` → `verify_signature(row.public_key, ...)` → `last_used_at = now(UTC)`, commit → `return await pin.rotate_after_login(...)`.
- `verify_for_payment`: lockout → row/device → `_consume("pay", ...)` → verify → `last_used_at` → `pin.mint_pin_token(user.id)`.
- Bad signature raises `InvalidBiometricSignature` and never touches `pin_attempts`.
- `revoke`: `db.query(BiometricKey).filter_by(user_id=...).delete(); db.commit()` (idempotent).
- Structured log line (loguru `logger.info("biometric", event=..., user_id=..., device_id=..., outcome=...)`) for each outcome; no secrets.

- [ ] **Step 1: Write the failing tests** (`tests/services/test_biometric_service.py`). Fixtures: `db_session`, `FakeRedis(decode_responses=True)`, `RedisTokenStore(redis=fake_redis)`, `_make_user` like `test_pin_service.py`, refresh tokens minted the way `tests/api/test_pin_login.py` does (`create_refresh_token(subject=str(user.id), jti=..., expires_in=...)` + `await token_store.add(...)`; copy the exact seeding helper from that file). Tests (each a separate function):

```python
async def test_enroll_then_unlock_happy_path(...)          # returns (access, refresh); old jti no longer valid; last_used_at set
async def test_enroll_wrong_pin_counts_toward_lockout(...) # InvalidPin; pin_attempts == 1; no row
async def test_enroll_requires_proof_of_possession(...)    # signature by a different key → InvalidBiometricSignature; no row
async def test_second_device_replaces_first(...)           # enroll A then B; unlock with A → BiometricNotEnrolled; B works
async def test_challenge_single_use(...)                   # reuse nonce → ChallengeExpired
async def test_challenge_expires(...)                      # await fake_redis.delete(f"bio_chal:{nonce}") → ChallengeExpired
async def test_cross_purpose_rejected(...)                 # unlock nonce used in verify_for_payment → ChallengeExpired, no token
async def test_challenge_for_other_user_rejected(...)      # nonce created for user A, consumed in user B's verify → ChallengeExpired
async def test_lockout_blocks_unlock_and_verify(...)       # set pin_locked:{uid}; perfect signatures → PinLocked both
async def test_bad_signatures_do_not_count(...)            # 10 bad verify attempts (fresh nonce each) → pin_attempts key absent
async def test_unlock_honours_tokens_revoked_at(...)       # user.tokens_revoked_at = now → InvalidPinLoginToken
async def test_unlock_replayed_refresh_revokes_all(...)    # rotated-away refresh outside grace → InvalidPinLoginToken + all jtis gone
async def test_verify_mints_money_ops_token(...)           # decode → scope == "money-ops", ttl 300
async def test_revoke_is_idempotent(...)                   # revoke twice, no error, row gone
```

Write full bodies. Pattern for signing in tests:

```python
key = FakeDeviceKey()
nonce = await svc.create_challenge(user_id=user.id, device_id=DEV, purpose="enroll")
sig = key.sign(build_message(purpose="enroll", nonce=nonce, user_id=str(user.id), device_id=DEV))
await svc.enroll(user=user, device_id=DEV, public_key_b64=key.public_b64, platform="ios",
                 pin="1357", nonce=nonce, signature_b64=sig)
```

- [ ] **Step 2: Run, expect FAIL** (module missing)
- [ ] **Step 3: Implement** `app/services/biometric_service.py` per the behaviour above, and `get_biometric_service` in `deps.py` (`BiometricService(db=db, redis=redis, pin_service=PinService(db=db, redis=redis))`).
- [ ] **Step 4: Run, expect PASS**; also re-run Task 2's test list.
- [ ] **Step 5: Commit** `feat(biometric): challenge, enroll, unlock and payment verification service`

---

### Task 5: Endpoints, error codes, kill switch, rate limits, `/me`

**Files:**
- Create: `app/schemas/biometric.py`, `app/api/v1/endpoints/biometric.py`
- Modify: `app/api/v1/router.py` (`include_router(biometric.router)`), `app/core/config.py` (`AUTH_BIOMETRIC_ENABLED: bool = True` next to `AUTH_PIN_LOGIN_ENABLED`), `app/api/v1/endpoints/auth.py` (`_ERROR_MAP` entries; `_build_me_response` fields), `app/schemas/user_update.py` (`UserResponse` fields), `app/core/limiter.py` (bucket)
- Test: `tests/api/test_biometric_api.py`

**Interfaces:**
- Consumes: Task 4 service.
- Schemas:

```python
DeviceId = Annotated[str, StringConstraints(min_length=16, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")]
class BiometricChallengeRequest(BaseModel): purpose: Literal["enroll","unlock","pay"]; device_id: DeviceId; refresh_token: str | None = None
class BiometricChallengeResponse(BaseModel): nonce: str; expires_in: int = 60
class BiometricEnrollRequest(BaseModel): device_id: DeviceId; public_key: str = Field(min_length=1, max_length=512); platform: Literal["ios","android"]; biometric_type: Literal["face_id","touch_id","fingerprint","face"]; pin: str = Field(pattern=r"^\d{4}$"); nonce: str = Field(min_length=1, max_length=128); signature: str = Field(min_length=1, max_length=256)
class BiometricUnlockRequest(BaseModel): refresh_token: str; device_id: DeviceId; nonce: str = Field(min_length=1, max_length=128); signature: str = Field(min_length=1, max_length=256)
class BiometricVerifyRequest(BaseModel): device_id: DeviceId; nonce: str = Field(min_length=1, max_length=128); signature: str = Field(min_length=1, max_length=256)
class BiometricStatusResponse(BaseModel): enabled: bool
```
`/unlock` returns `PinLoginResponse` (import from `app.schemas.auth`); `/verify` returns `VerifyPinResponse(pin_token, expires_in=300)`.

- Router `APIRouter(prefix="/auth/biometric", tags=["auth"])`. Every handler first: `if not settings.AUTH_BIOMETRIC_ENABLED: _raise("BIOMETRIC_DISABLED")` (import `_raise` from `auth.py`).
- `/challenge`: `purpose == "unlock"` → requires `refresh_token`, `user_id = await svc.user_id_for_unlock_challenge(...)` (decode failure → `INVALID_TOKEN`), rate limit via `pin_login_key`. Otherwise bearer: use `get_current_user` through `Depends` in a separate optional path. Simplest correct approach: two routes sharing a helper, `POST /challenge` (bearer, purposes enroll/pay; unlock → 422) and `POST /unlock/challenge` (no bearer, refresh token required). Update the spec table in Task 8 to match.
- Exception → code mapping: `ChallengeExpired→CHALLENGE_EXPIRED`, `InvalidBiometricSignature|InvalidPublicKey→BIOMETRIC_INVALID_SIGNATURE`, `BiometricNotEnrolled→BIOMETRIC_NOT_ENROLLED`, plus the pin-login mapping (`InvalidPinLoginToken→INVALID_TOKEN`, `UserNotFound`, `AccountDisabled`, `PinNotSet`, `PinLocked`, `InvalidPin`).
- Rate limits: `/unlock` and `/unlock/challenge`: `@limiter.limit("10/minute", key_func=pin_login_key)` + `Depends(refresh_token_bucket)`. Generalise in `limiter.py`: rename body of `pin_login_bucket` into `refresh_token_bucket(request, req: _HasRefreshToken)` where `_HasRefreshToken` is a `Protocol` or just annotate `req: BaseModel` and read `getattr(req, "refresh_token", None)`; keep `pin_login_bucket = refresh_token_bucket` for existing callers. FastAPI needs a concrete body model per route, so give each route its own tiny dependency: `async def _bucket(request: Request, req: BiometricUnlockRequest) -> None: set_refresh_sub(request, req.refresh_token)` with `set_refresh_sub` extracted from the existing bucket. Bearer routes: `@limiter.limit("10/minute", key_func=per_user_or_ip)`.
- `/me`: `biometric_available=settings.AUTH_BIOMETRIC_ENABLED`, `biometric_enabled=row is not None`, `biometric_device_id=row.device_id if row else None` (query `BiometricKey` by user id inside `_build_me_response`; it receives the DB session or the row; follow how the endpoint calls it).

- [ ] **Step 1: Write failing API tests** (`tests/api/test_biometric_api.py`; copy the `client` fixture from `tests/api/test_pin_login.py`, including `limiter.enabled = False`). Cover, asserting exact envelope `error.code` and HTTP status:
  - enroll happy path → 200 `{enabled: true}`; `/auth/me` then shows `biometric_enabled: true`, `biometric_device_id == DEV`
  - unlock happy path → 200, response `data.tokens.access_token` and `refresh_token` present, same shape as `/auth/pin-login`
  - verify happy path → 200 `data.pin_token`; then call one real money endpoint guard: `GET` or `POST` that uses `require_pin_token` (pick the cheapest, e.g. the wallet one at `wallet.py:62`) with `X-Pin-Token` and assert it is not rejected for the token (status != 401/403 `PIN_TOKEN_*`)
  - kill switch: `monkeypatch.setattr(settings, "AUTH_BIOMETRIC_ENABLED", False)` → each route 503 `BIOMETRIC_DISABLED`; `/me` shows `biometric_available: false`
  - malformed: `signature="!!"` → 401 `BIOMETRIC_INVALID_SIGNATURE`; `device_id="short"` → 422; P-384 key at enroll → 401 `BIOMETRIC_INVALID_SIGNATURE`; unknown purpose → 422
  - `/unlock/challenge` with garbage refresh → 401 `INVALID_TOKEN`
  - locked user → 423 `PIN_LOCKED` on unlock and verify
  - DELETE → 200 `{enabled: false}`, `/me` `biometric_enabled: false`
- [ ] **Step 2: Run, expect FAIL**
- [ ] **Step 3: Implement** schemas, router, config, error map, `/me`, limiter refactor.
- [ ] **Step 4: Run** new tests + `tests/api/test_pin_login.py tests/api/test_rate_limit_envelope.py tests/api/test_auth_flow.py` → PASS.
- [ ] **Step 5: Commit** `feat(biometric): /auth/biometric endpoints, kill switch and /me fields`

---

### Task 6: Revocation hooks (D10)

**Files:**
- Modify: `app/services/auth_service.py` (`set_pin` ~:1026, `set_pin_first_time` ~:1033, `change_pin` ~:1247, `confirm_phone_change` ~:1174, `reset_password` ~:1307, `refresh` replay branch ~:983), `app/api/v1/endpoints/auth.py` (password change ~:571-579, logout ~:410-440), `app/services/pin_service.py` (replay branch inside `verify_refresh_for_login`), `app/services/admin_service.py` (~:633-643), `app/services/account_deletion_service.py` (~:85-89), `app/workers/tasks/account_tasks.py` (next to the PushToken delete ~:66-95)
- Test: `tests/services/test_biometric_revocation.py`

**Interfaces:**
- Consumes: `BiometricKey`. Use one helper to avoid import cycles: `app/services/biometric_revocation.py` with `def delete_biometric_key(db: Session, user_id: UUID) -> None` (query delete, **no commit**; callers commit in their existing transaction). `BiometricService.revoke` calls it then commits.

- [ ] **Step 1: Failing tests**: for each hook, seed a user + `BiometricKey` row, invoke the real service method or endpoint the same way its existing test does (find it: `grep -rn "def test_.*change_pin\|reset_password\|confirm_phone_change\|logout\|admin.*revoke\|AccountDeletion" tests`), assert the row is gone. One test per hook (11 hooks: set_pin, set_pin_first_time, change_pin, confirm_phone_change, reset_password, password change endpoint, logout endpoint, refresh replay, pin-login replay, admin revoke, account deletion + anonymisation task).
- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Add `delete_biometric_key(db, user_id)` at each site** inside the same transaction, before the existing `commit()`. For the replay branches (which run in Redis before DB work), call it then `db.commit()`.
- [ ] **Step 4: Run** new tests + the existing tests of every touched module → PASS.
- [ ] **Step 5: Commit** `feat(biometric): revoke the device key on every credential or session reset`

---

### Task 7: Security alert on enroll (D9)

**Files:**
- Modify: `app/services/notification_service.py` (enum ~:59, `EVENT_CATEGORY` ~:117, template map ~:213, `_push_copy` ~:233/258, `_email_subject` ~:600), email template directory used by the template map (add `biometric_enabled` template following an existing simple one), `app/api/v1/endpoints/biometric.py` (queue after successful enroll)
- Test: `tests/services/test_notification_biometric.py`, extend `tests/api/test_biometric_api.py`

**Interfaces:** `NotificationEvent.BIOMETRIC_ENABLED = "biometric_enabled"`; context `{"method": str, "device": str}`.

Copy (exact, no dashes):
- push title `Biometric sign in turned on`
- push body `{method} was turned on for your Timpbills account on {device}. If this wasn't you, change your PIN now.`
- email subject `Biometric sign in was turned on`
- `method`: face_id→"Face ID", touch_id→"Touch ID", fingerprint→"Fingerprint", face→"Face unlock"; `device`: ios→"an iPhone", android→"an Android phone".

- [ ] **Step 1: Failing tests**: category exists (the existing all-events-have-category test must still pass), push copy renders exactly, enroll endpoint queues `dispatch_delay` once with `event="biometric_enabled"` (monkeypatch the task's `.delay`, as `webhooks.py:50` callers are tested; find an existing test that patches `dispatch_delay`). Email goes only when `user.email_verified` (follow how other events gate email).
- [ ] **Step 2: FAIL. Step 3: implement. Step 4: PASS** (plus `tests/services/test_notification_*.py`).
- [ ] **Step 5: Commit** `feat(biometric): security alert when biometric sign in is turned on`

---

### Task 8: Docs, live integration guide, local CI, PR

**Files:**
- Create: `docs/sop/2026-10-13-biometric-backend.md`, `docs/fe-integration-guide-biometric.md`, `scripts/biometric_device_sim.py` (dev tool that acts as a device: generates a P-256 key, calls challenge/enroll/unlock/verify against a running API, writes request/response captures), `docs/fe-integration-captures/biometric/*.json`
- Modify: `docs/checklist/master-build-checklist.md` (Phase 2 section), spec §3.5 table (route split `/challenge` + `/unlock/challenge` from Task 5)

- [ ] **Step 1**: run the API locally against the smoke DB (`DATABASE_URL=postgresql://test_user:test_password@localhost:55432/timpbills_smoke REDIS_URL=redis://localhost:56379/5 FORCE_FAKE_PROVIDERS=true ENVIRONMENT=development poetry run uvicorn app.main:app --port 8011`), `alembic upgrade head` first. Log in the seeded dev user (`scripts/seed_dev_user.py` values) to get tokens, then run `scripts/biometric_device_sim.py` to capture every endpoint's success and each error code (`CHALLENGE_EXPIRED`, `BIOMETRIC_INVALID_SIGNATURE`, `BIOMETRIC_NOT_ENROLLED`, `PIN_LOCKED`, `INVALID_PIN`, `BIOMETRIC_DISABLED` via restarting with `AUTH_BIOMETRIC_ENABLED=false`, 422 shapes). Save captures as JSON.
- [ ] **Step 2**: write the guide from captures only (paste verbatim, trim long tokens to `eyJ...` with a note). Include the signed-message format, the state machine per spec §4.4, field-nesting traps (`/unlock` mirrors `/pin-login` `data.tokens`; `/verify` mirrors `/pin/verify`), UX consequences, verification table.
- [ ] **Step 3**: SOP + checklist.
- [ ] **Step 4**: local CI exactly as Global Constraints; all green. `git checkout -- tests/api/_kyc_contract/`.
- [ ] **Step 5**: commit, `git push -u origin feat/biometric`, `gh pr create --base develop` (body without any attribution). **Do not merge.**
