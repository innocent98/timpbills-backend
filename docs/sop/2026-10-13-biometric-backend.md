# SOP: Biometric unlock and payment approval, backend (2026-10-13)

## What shipped
Device-bound biometric auth for the mobile app: one enrolled phone per account
holds a P-256 key; the server verifies signed single-use challenges to (a)
unlock the app after the PIN lock screen (returns a token pair) and (b) approve a
payment (returns a `pin_token`). Branch `feat/biometric`, commits
`62f7d24..HEAD` (spec `dad6169`, plan `9b4edf7`, then tasks 1 to 8). Phase 2 of
auth after session resilience (PR #28/#29). Spec:
`docs/superpowers/specs/2026-10-13-biometric-unlock-and-payments-design.md`.
FE contract: `docs/fe-integration-guide-biometric.md`.

## Why
Phase 1 left the PIN as the only way back into the app and the only way to mint
a money-operation `pin_token`. Biometrics remove that friction without moving
trust to the client: the server never learns a biometric, it only verifies a
signature from a hardware-bound key the biometric prompt unlocks.

## How
- **Protocol.** `challenge` mints a 256-bit nonce in Redis (`bio_chal:{nonce}`,
  60 s, bound to purpose + user + device). The phone signs
  `timpbills-bio-v1|{purpose}|{nonce}|{user_id}|{device_id}` (ECDSA P-256,
  SHA-256, DER, base64). The server consumes the nonce atomically (`GETDEL`)
  BEFORE verifying, on every path, so a nonce is single-use.
- **Enroll** requires bearer + the user's PIN + a signed `enroll` nonce (proof
  of possession). The public key is canonicalised (uncompressed SPKI DER, base64)
  and stored in `biometric_keys` (unique per user, so enrolling again replaces
  the other phone).
- **Unlock** reuses the pin-login pipeline: shared helpers extracted from
  `PinService` (refresh-token verification, active-user load, revocation check,
  rotation, lock check) so `/unlock` and `/auth/pin-login` cannot drift.
- **Verify** returns the same `pin_token` as `/auth/pin/verify` through the
  extracted `PinService.mint_pin_token`.
- **PIN lock wins.** `/unlock` and `/verify` check `PIN_LOCKED` first.
- **Revocation (D10).** Key deleted on PIN set/change, password reset/change,
  phone change (including admin `update_user`), logout, refresh and pin-login
  replay, account deletion and anonymisation (`biometric_revocation.delete_biometric_key`).
- **Alert.** Successful enroll queues `NotificationEvent.BIOMETRIC_ENABLED` in the
  new `NotificationCategory.security`: not user-suppressible, push always, email
  only when the email is verified. A queue failure never fails the enroll.
- **Kill switch** `AUTH_BIOMETRIC_ENABLED` (default true): off means every
  biometric endpoint returns `BIOMETRIC_DISABLED` (503) and `/auth/me` reports
  `biometric_available: false`.
- **Decisions and rejected alternatives.**
  - Challenge route split into bearer `/challenge` (enroll, pay) and public
    `/unlock/challenge` (unlock). Rejected: one route with an optional bearer
    chosen by body value (FastAPI cannot do that cleanly).
  - Replay protection is nonce consumption only; high-s twin signatures verify by
    design. Rejected: signature caching.
  - Security alerts bypass notification preferences (new `security` category).
    Rejected: reuse `transaction_alerts` (users could mute the one message that
    tells them a stranger enrolled).
  - `CHALLENGE_EXPIRED` is 410 (not 401) so the app can tell "refetch" from "dead".
  - Public key canonicalised on enroll; `|` rejected in message fields and
    `device_id` constrained to `^[A-Za-z0-9_-]{16,64}$`, so field injection into
    the signed message is impossible.

## What's involved
| Area | Path |
|---|---|
| Migration | `alembic/versions/202610130100_add_biometric_keys.py` |
| Model | `app/db/models/biometric_key.py`, registered in `app/db/base.py` |
| Crypto | `app/services/biometric_crypto.py` (message, key load, verify) |
| Service | `app/services/biometric_service.py`, `app/services/biometric_revocation.py` |
| Shared pin helpers | `app/services/pin_service.py` (extracted, behaviour unchanged) |
| Endpoints / schemas | `app/api/v1/endpoints/biometric.py`, `app/schemas/biometric.py`, router in `app/api/v1/api.py`, DI in `app/api/deps.py` |
| `/auth/me` + error map | `app/api/v1/endpoints/auth.py` (`biometric_available`, `biometric_enabled`, `biometric_device_id`; 4 new codes) |
| Rate limit | `app/core/limiter.py` (`set_refresh_sub`, `pin_login_key`), shared scope `pin-login` |
| Revocation hooks | `auth_service.py`, `auth.py` (logout, password change), `admin_service.py`, `account_deletion_service.py`, `workers/tasks/account_tasks.py`, `schemas/user_update.py` |
| Notification | `app/services/notification_service.py`, `app/integrations/email/templates/files/biometric_enabled.{html,txt}` |
| Config | `AUTH_BIOMETRIC_ENABLED` in `app/core/config.py`, `.env.example` |
| Dependency | `cryptography >= 44` in `pyproject.toml` |
| Tests | `tests/services/test_biometric_*.py`, `tests/api/test_biometric_api.py`, `tests/db/test_biometric_key_model.py`, `tests/services/test_notification_biometric.py`, additions to `test_pin_service.py` and `test_rate_limit_envelope.py` |
| Dev tool + captures | `scripts/biometric_device_sim.py`, `docs/fe-integration-captures/biometric/` |

API surface (all under `/api/v1/auth/biometric`): `POST /challenge`,
`POST /unlock/challenge`, `POST /enroll`, `POST /unlock`, `POST /verify`,
`DELETE ""`.

## Verification
- Full suite with the CI env: 1180 passed, 1 skipped, 1 xfailed.
- `ruff check app tests`: clean. `ruff format --check` and `mypy app` are
  continue-on-error in CI with a pre-existing backlog; this branch adds new
  files to it (see Follow-ups).
- `alembic upgrade head` on a fresh DB: clean through `202610130100`.
- Live capture: `scripts/biometric_device_sim.py` ran the whole protocol over HTTP
  against a real server (48 captures): enroll, unlock, pay, revoke, second-phone
  replacement, `CHALLENGE_EXPIRED`, `BIOMETRIC_INVALID_SIGNATURE`,
  `BIOMETRIC_NOT_ENROLLED`, `INVALID_PIN`, `PIN_LOCKED` (6th wrong PIN),
  `INVALID_TOKEN`, 422, 429 (shared bucket with `/auth/pin-login`), and
  `BIOMETRIC_DISABLED` on all six endpoints with the kill switch off. Not run
  live: push/email delivery, native device keys, TTL-based expiry, the non-enroll
  revocation triggers (backend tests only). The guide's verification table lists each.
- Semgrep (`scripts/security-scan.sh`): 0 blocking, 3 warnings (pre-existing), 1
  scan error on a Jinja template (pre-existing).

## Operate / roll back
- **Kill switch:** set `AUTH_BIOMETRIC_ENABLED=false` and restart the API. Mobile
  hides the UI via `biometric_available: false`. Keys stay in the table, so turning
  it back on restores them. No migration rollback is needed for an incident.
- **Migration:** `alembic downgrade -1` drops `biometric_keys` (loses all
  enrolments; users simply re-enroll).
- **Behaviour change to `/auth/pin-login`:** it now uses a slowapi
  `shared_limit` with scope `pin-login`, shared with `/biometric/unlock` and
  `/biometric/unlock/challenge`: one 10/minute budget per user across all three
  (previously pin-login alone had 10/minute). Verified live ([40], [41] in the
  captures). A client that retries unlock aggressively can now 429 its own PIN
  fallback for up to a minute. Rolling back the branch restores the old bucket.
- Rate-limit counters are in-process memory (no `storage_uri`), so they are
  per worker and reset on restart (see Follow-ups).

## Follow-ups
Deferred minors from the SDD ledger (`.superpowers/sdd/2026-10-13-biometric-backend/progress.md`):
- T1: no CASCADE-on-user-delete test. T2: test name `matches_verify_shape` does not
  compare with `verify_async`; stale step numbers in helper comments.
- T3: `TypeError` on a non-bytes message maps to `InvalidBiometricSignature`; no
  off-curve or point-at-infinity regression tests.
- T4: concurrent first enroll can IntegrityError to a 500 (fails closed); log omits
  platform; no tampered-nonce service test; `deps.py` import at the bottom (E402);
  redundant monkeypatch in the replay test.
- T5: kill switch runs after body validation (422 not 503 when off; a router-level
  dependency would fix); `config.py` docstring attaches to the wrong flag;
  `_raise_for` not `NoReturn`; local settings import in `_build_me_response`;
  `/unlock/challenge` skips the revocation check (bounded: `/unlock` runs the full
  gate); `biometric_type` is not stored; auth-required test accepts 401 or 403.
- T6: logout `try/except` wraps `db.commit`; replay-branch commit failure gives 500
  not 401; no malformed-`sub` tests; cascade unexercised on SQLite.
- T7: enum member upper-case vs siblings; unreachable fallback labels.
- Pre-existing (not this branch): `reset_password` does not stamp
  `tokens_revoked_at`; `change_pin` revokes no tokens. Raise separately.
- Rate limiter storage: the slowapi `Limiter` has no `storage_uri`, so every limit (including the shared `pin-login` bucket) is in-process memory and effectively per gunicorn worker, resetting on restart. Fix: `storage_uri=REDIS_URL`, as a separate PR.
- Format/typing debt: 12 new files fail `ruff format --check` and `mypy app` gained
  36 errors, all the repo's existing classes (untyped defs, `Column[...]` ORM
  typing). Clean in a repo-wide format pass.
- Mobile app work (Face ID/Fingerprint UX, key storage, enroll/unlock/pay flows)
  is pending in the mobile repo.
- Not live-verified: security alert delivery on a real device/inbox.
