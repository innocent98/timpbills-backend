# Biometric passwordless sign-in Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A user who turned on Face ID / fingerprint can sign in with it after the session expired or after sign out, with no phone number or password.

**Architecture:** New pre-auth challenge + login pair identified by a server-issued `key_id` + `device_id`; the phone signs a v2 message with the existing Secure Enclave / Keystore key; the server verifies with the stored public key and issues a brand-new session through the same gates as password login. Pause counter, inactivity expiry, first-payment PIN block, a signed "This was not me" email link, and a feature flag (default off) wrap it.

**Tech Stack:** FastAPI + sync SQLAlchemy + Alembic + Redis (fakeredis in tests) + slowapi; Flutter + Riverpod + Dio + freezed + `biometric_signature` 13.2.0; Next.js (marketing).

**Spec:** `/Users/adebayovictor/Documents/mobile/timp/docs/specs/2026-11-27-biometric-passwordless-login.md` (sections cited as "spec 6.3" etc.; decisions L1..L10, A1..A5). Read it before your task.

## Worktrees and branches

| Repo | Worktree | Branch | PR to |
|---|---|---|---|
| backend | `/Users/adebayovictor/Documents/mobile/timp/timpbills-backend-biologin` | `feature/biometric-passwordless-login` | `develop` |
| mobile | `/Users/adebayovictor/Documents/mobile/timp/timpbills-biologin` | `feature/biometric-passwordless-login` | `main` |
| marketing | `/Users/adebayovictor/Documents/mobile/timp/timpbills-marketing-notme` | `feature/biometric-not-me-page` | `main` |

Never touch the main checkouts (`timpbills-backend`, `timpbills`, `timpbills-marketing`) or `timpbills-backend-sogo`.

## Global Constraints

- Commits: clean messages, **no** `Co-Authored-By`, no "Generated with", no AI mention. Never merge, never push to `main`/`develop`.
- Flag `AUTH_BIOMETRIC_LOGIN_ENABLED: bool = False`. Login needs it **and** `AUTH_BIOMETRIC_ENABLED`.
- Signed message: `timpbills-bio-v2|login|{nonce}|{key_id}|{device_id}` built from the **stored** challenge only. `key_id` is `str(uuid)` (lowercase, hyphenated).
- Challenge: Redis `bio_chal:{nonce}`, 60 s, `set nx ex`, payload `{"v": 2, "purpose": "login", "key_id", "device_id", "user_id"}`, `GETDEL` before any check.
- Pause: `bio_login_fail:{key_id}` (TTL 1800 s from first failure); at 5 set `bio_login_paused:{key_id}` (ex 1800) -> `423 BIOMETRIC_PAUSED`. Bad signatures never touch PIN counters.
- Inactivity: 30 days since `max(enrolled_at, last_used_at, last_login_at)` -> delete row, `404 BIOMETRIC_NOT_ENROLLED`.
- First-pay PIN: `bio_pay_block:{user_id}` TTL 30 days set on biometric login; `/auth/biometric/verify` -> `403 PIN_REQUIRED` while set; cleared by successful `/pin/verify` and `/pin-login`.
- Rate limits: `login/challenge` + `login` share 10/min keyed `bio-login:{user_id}` only for a DB-confirmed `key_id`+`device_id` pair, else IP; plus 30/min per IP always. `not-me` 5/min per IP.
- Not-me token: JWT `scope: "bio-not-me"`, `sub`, `jti`, 7-day exp; single use.
- All user-facing copy: **no em or en dashes**, plain English, exact strings from spec 7.5 / 6.6 / 6.7.
- Envelope: `{"success","data","error":{"code","message","details"},"request_id"}` via existing `success()` / `_raise()`.
- Local checks only: backend `poetry run ruff check app tests`, `poetry run ruff format --check <touched files>`, `poetry run mypy app` (CI has it non-blocking; do not add new errors), plus `poetry run pytest <touched test files>`. Mobile `flutter analyze` + `flutter test <touched test files>`. Marketing `npm run lint` + `npx tsc --noEmit`. **Never** the full suite, e2e, or coverage.
- Backend tests run from the worktree with the poetry venv `timpbills-backend-X2DnoDEm-py3.14` and the test env vars from `.github/workflows/ci.yml` (`ENVIRONMENT=test`, `SECRET_KEY=ci-test-secret-key-do-not-use-in-prod`, etc.).
- Mobile: design-system components only (`AppText`, `AppButton`, `BrandTextField`, `context.semantic`), full-width bottom sheets.

## Review Focus

1. **Client signs a differently formatted `key_id`** (uppercase or unhyphenated UUID): server builds from the stored canonical string, so login fails with 401. Mobile must store and sign `key_id` exactly as returned; backend test pins that an uppercase `key_id` in the request still finds the row (UUID parse) and the message uses the canonical form. (Task B3, M2)
2. **Login for an account whose email became unverified** (admin email change): must route via `next_action` with no tokens, set no `bio_pay_block`, send no alert. Admin email change now deletes the key, but the gate path is still tested. (Task B3)
3. **Flag flipped off between challenge and login**: login must 503 even with a valid nonce. (Task B4)
4. **Two logins racing on one nonce**: exactly one gets a session (GETDEL). (Task B3)
5. **Not-me link opened by a mail scanner**: page load must not call the API; only the button press does. Reused link returns the same "expired" copy as a forged one. (Task B6, K1)

---

## Backend

### Task B1: Data model, flag, `key_id` on enroll/unlock/status, `/me` flag

**Files:**
- Create: `alembic/versions/202611270001_biometric_login_key_id.py` (`down_revision` = output of `alembic heads` on this branch)
- Modify: `app/db/models/biometric_key.py`, `app/core/config.py` (next to `AUTH_BIOMETRIC_ENABLED` ~line 287), `app/schemas/biometric.py`, `app/schemas/auth.py` (`UserResponse`), `app/api/v1/endpoints/auth.py` (`_build_me_response`), `app/api/v1/endpoints/biometric.py`, `app/services/biometric_service.py` (`enroll`, `unlock`)
- Test: `tests/services/test_biometric_service.py`, `tests/api/test_biometric_api.py`, new `tests/migrations/` not needed (round trip is a manual step)

**Interfaces — Produces:**
- `BiometricKey.key_id: UUID` (unique, indexed, not null, default `uuid.uuid4`), `enrolled_at: datetime` (tz, not null), `last_login_at: datetime | None`.
- `settings.AUTH_BIOMETRIC_LOGIN_ENABLED: bool = False`, `settings.BIOMETRIC_LOGIN_INACTIVITY_DAYS: int = 30`, `settings.MARKETING_BASE_URL: str = "https://timpbills.com"`.
- `BiometricService.enroll(...)` returns the row with a **new** `key_id` and `enrolled_at=now` on every call (insert or replace).
- `BiometricService.unlock(...) -> tuple[str, str, UUID]` (access, refresh, key_id).
- `BiometricService.status_for_device(*, user_id: UUID, device_id: str) -> UUID | None` (key_id when this device holds the user's row).
- Schemas: `BiometricStatusResponse(enabled: bool, key_id: str | None = None)`; `BiometricUnlockResponse(PinLoginResponse)` + `key_id: str`.
- `UserResponse.biometric_login_available: bool` = both flags on.
- `GET /auth/biometric?device_id=` (bearer, `DeviceId` query validation, 10/min `per_user_or_ip`, `_enabled()` gate) -> `{"enabled": bool, "key_id": str|null}`; `enabled` = user has any row; `key_id` only when `row.device_id == device_id`.

Migration: add columns nullable, backfill `key_id` per row with Python `uuid.uuid4()` and `enrolled_at = updated_at` (fallback `created_at`, then now), then set not null, create unique index `ix_biometric_keys_key_id`. Downgrade drops index and the three columns.

- [ ] Step 1: Write failing tests: `test_enroll_sets_new_key_id_each_time` (enroll twice -> two different `key_id`s, `enrolled_at` moves), `test_unlock_returns_key_id`, API `test_enroll_response_has_key_id`, `test_unlock_response_has_key_id`, `test_status_returns_key_id_for_this_device`, `test_status_hides_key_id_for_other_device` (`enabled: true, key_id: null`), `test_me_biometric_login_available_needs_both_flags` (parametrize the 4 flag combos).
- [ ] Step 2: Run `poetry run pytest tests/services/test_biometric_service.py tests/api/test_biometric_api.py -q` -> new tests FAIL.
- [ ] Step 3: Implement model, migration, config, schemas, service and endpoint changes above.
- [ ] Step 4: Re-run the two files -> PASS. Migration round trip: start a scratch Postgres (`docker run -d --name bio-mig-scratch -e POSTGRES_USER=t -e POSTGRES_PASSWORD=t -e POSTGRES_DB=t -p 55432:5432 postgres:16-alpine`), `DATABASE_URL=postgresql://t:t@localhost:55432/t alembic upgrade head`, insert nothing needed; `alembic downgrade -1`, `alembic upgrade head`; `alembic heads` shows one head; `docker rm -f bio-mig-scratch`.
- [ ] Step 5: Commit `feat(biometric): key_id, enrolled_at and login flag`.

### Task B2: Biometric login service (security critical, Opus review)

**Files:**
- Modify: `app/services/biometric_crypto.py`, `app/services/biometric_service.py`, `app/services/auth_service.py` (extract gates from `login`, ~lines 878-972), `app/services/pin_service.py` (`verify_async`, `pin_login` clear `bio_pay_block`)
- Test: `tests/services/test_biometric_crypto.py`, new `tests/services/test_biometric_login.py`

**Interfaces — Consumes:** B1 columns and settings.
**Produces:**
- `build_message_v2(*, nonce: str, key_id: str, device_id: str) -> bytes` (purpose fixed `login`, raises `ValueError` on `|`), `MESSAGE_VERSION_V2 = "timpbills-bio-v2"`.
- New exceptions in `biometric_service.py`: `BiometricPaused`, `BiometricLoginDisabled` (and reuse `BiometricNotEnrolled`, `ChallengeExpired`, `InvalidBiometricSignature`, `PinLocked`, `AccountDisabled`), `PinRequired`.
- `AuthService.login_gates(user: User) -> tuple[LoginResponse, str | None]`: the existing email -> phone -> pin gate block and token issue, returning the refresh `jti` when tokens were issued (else `None`). `AuthService.login` calls it after password + `is_active` + rehash; behaviour of `/auth/login` must not change.
- `BiometricService.resolve_login_key(*, key_id: UUID, device_id: str) -> BiometricKey | None` (row where `key_id` and `device_id` both match; used by the rate-limit dependency too).
- `BiometricService.create_login_challenge(*, key_id: UUID, device_id: str) -> str` checks in order (spec 6.3): row exists and device matches else `BiometricNotEnrolled`; inactivity (delete row + commit, `BiometricNotEnrolled`); user loaded, `is_active` and `deleted_at is None` else `AccountDisabled`; `pin.is_locked` -> `PinLocked`; paused -> `BiometricPaused`. Stores the v2 payload.
- `BiometricService.login(*, key_id: UUID, device_id: str, nonce: str, signature_b64: str, auth_service: AuthService, token_store: TokenStore) -> tuple[LoginResponse, BiometricKey | None]` following spec 6.3 steps 2-7 exactly: GETDEL first (missing / `v != 2` / `purpose != "login"` / key_id or device_id mismatch -> `ChallengeExpired`); reload row (`BiometricNotEnrolled`); inactivity / paused; user gates `AccountDisabled`, `PinLocked`; L10 pre-check `enrolled_at <= tokens_revoked_at` -> delete row, `BiometricNotEnrolled`; verify signature over `build_message_v2(nonce, stored["key_id"], stored["device_id"])` -> on failure run the pause counter and raise `InvalidBiometricSignature`; call `auth_service.login_gates(user)`; if no jti (gate routed elsewhere) return `(response, None)` with no further side effects; else conditional `UPDATE biometric_keys SET last_login_at=now, last_used_at=now WHERE id=:id AND key_id=:key_id AND public_key=:pk` (0 rows -> `token_store.revoke(user_id, jti)`, `BiometricNotEnrolled`), then `db.refresh(user)` and if `tokens_revoked_at` differs from the step-5 value -> revoke jti, `BiometricNotEnrolled`; then set `bio_pay_block:{user_id}` ex 30 days, delete `bio_login_fail:{key_id}`; return `(response, row)`.
- `BiometricService.verify_for_payment` raises `PinRequired` when `bio_pay_block:{user_id}` exists (check before consuming the nonce, after the PIN-lock check).
- `PinService.verify_async` and `PinService.pin_login` delete `bio_pay_block:{user_id}` on success.
- `_log` must log `key_id` and `device_id` only as `sha256(...)[:8]` hashes, never raw together.

- [ ] Step 1: Write failing tests in `tests/services/test_biometric_login.py` (use `FakeDeviceKey`, `FakeRedis`, `RedisTokenStore` as in `test_biometric_service.py`; build an `AuthService` the way existing auth service tests do):
  - `test_login_happy_path_issues_saved_pair` (`next_action == "tokens_issued"`, refresh jti `is_valid` in store, `last_login_at` set, `bio_pay_block` key exists with TTL > 29 days)
  - `test_challenge_single_use` (second login with same nonce -> `ChallengeExpired`), `test_challenge_expired`, `test_concurrent_logins_one_nonce_one_session` (`asyncio.gather` two logins, exactly one success)
  - `test_v1_signature_rejected_on_login`, `test_login_signature_rejected_on_unlock_and_pay`
  - `test_key_id_device_mismatch_not_enrolled` (challenge), `test_old_key_id_after_reenrol_not_enrolled`
  - `test_uppercase_key_id_finds_row_and_canonical_message_verifies`
  - `test_concurrent_reenrol_after_verify_revokes_new_jti` (monkeypatch `login_gates` to re-enrol mid-flow, assert jti not valid, `BiometricNotEnrolled`)
  - `test_tokens_revoked_at_moved_after_save_revokes_new_jti`
  - `test_five_bad_signatures_pause_four_do_not` (4 -> next challenge OK; 5th -> `BiometricPaused` on challenge and login), `test_pause_expires` (delete/expire the key in fakeredis), `test_bad_signatures_do_not_touch_pin_counter` (`pin_attempts:{uid}` absent)
  - `test_pin_lock_blocks_challenge_and_login`, `test_inactive_user_account_disabled`, `test_deleted_user_account_disabled`
  - `test_unverified_email_routes_next_action_no_tokens_no_block` (`next_action == "email_verification_required"`, no `bio_pay_block`)
  - `test_inactive_30_days_deletes_key` (set all three timestamps 31 days back), `test_29_days_still_works`
  - `test_l10_stale_key_enrolled_before_revocation_deleted`
  - `test_pay_blocked_until_pin` (login -> `verify_for_payment` raises `PinRequired` -> `pin.verify_async` -> `verify_for_payment` returns a pin_token), `test_pin_login_clears_pay_block`
  - crypto: `test_build_message_v2_format` (`b"timpbills-bio-v2|login|n|k|d"`), `test_build_message_v2_rejects_pipe`
- [ ] Step 2: Run `poetry run pytest tests/services/test_biometric_login.py tests/services/test_biometric_crypto.py -q` -> FAIL.
- [ ] Step 3: Implement the interfaces above.
- [ ] Step 4: Run those two files plus `tests/services/test_biometric_service.py` and the existing auth-service login tests (`ls tests/services | grep -i login`) -> PASS.
- [ ] Step 5: Commit `feat(biometric): passwordless login service`.

### Task B3: Login endpoints, verified-pair rate limits, error codes (security critical, Opus review)

**Files:**
- Modify: `app/core/limiter.py`, `app/api/v1/endpoints/biometric.py`, `app/api/v1/endpoints/auth.py` (`_ERROR_MAP`), `app/schemas/biometric.py`, `app/api/deps.py` (if `BiometricService` needs `AuthService` wiring)
- Test: new `tests/api/test_biometric_login_endpoints.py`

**Interfaces — Consumes:** B2 service methods. **Produces:**
- Schemas: `BiometricLoginChallengeRequest(key_id: UUID, device_id: DeviceId)`, `BiometricLoginRequest(key_id: UUID, device_id: DeviceId, nonce: Nonce, signature: Signature, biometric_type: Literal["face_id","touch_id","fingerprint","face"])`, `BiometricLoginResponse(LoginResponse)` + `key_id: str | None`.
- `limiter.bio_login_key(request) -> str` (`bio-login:{sub}` when `request.state.bio_login_sub` set, else IP) and dependency `bio_login_bucket` that calls `BiometricService.resolve_login_key` and stashes `str(row.user_id)`.
- Routes (no bearer): `POST /auth/biometric/login/challenge`, `POST /auth/biometric/login`, each decorated `@limiter.shared_limit("10/minute", scope="bio-login", key_func=bio_login_key)` and `@limiter.shared_limit("30/minute", scope="bio-login-ip", key_func=get_remote_address)`.
- Gate helper `_login_enabled()`: `BIOMETRIC_DISABLED` when `AUTH_BIOMETRIC_ENABLED` off, else `BIOMETRIC_LOGIN_DISABLED` when login flag off. Called first in both routes.
- New `_ERROR_MAP` rows: `"BIOMETRIC_LOGIN_DISABLED": (503, "Biometric sign in is temporarily disabled")`, `"BIOMETRIC_PAUSED": (423, "Biometric sign in is paused for a short while")`, `"PIN_REQUIRED": (403, "Enter your PIN to approve your first payment after signing in")`. `_raise_for` maps `BiometricPaused`, `PinRequired`, `BiometricLoginDisabled`.
- `/verify` now surfaces `403 PIN_REQUIRED`.
- Login success response data: `BiometricLoginResponse(**login_response.model_dump(), key_id=str(row.key_id) if tokens issued else None)`; then the alert enqueue (Task B4 adds it; leave a single call site `_send_sign_in_alert(user, row, biometric_type)` stubbed to a no-op here).

- [ ] Step 1: Failing API tests (client fixture as in `tests/api/test_biometric_api.py`, reset limiter storage between tests the way that file does): `test_login_flow_200_shape` (envelope, `data.tokens.access_token`, `data.key_id`, `data.next_action == "tokens_issued"`), one test per spec 6.3 status row (`503 BIOMETRIC_DISABLED`, `503 BIOMETRIC_LOGIN_DISABLED`, `404`, `403 ACCOUNT_DISABLED`, `423 PIN_LOCKED`, `423 BIOMETRIC_PAUSED`, `422` bad uuid, `422` device id with `|`, `410`, `401`), `test_flag_off_between_challenge_and_login_503`, `test_no_bearer_needed`, `test_rate_limit_per_verified_user_10` (11th -> 429 `RATE_LIMITED` with `details.retry_after_seconds`), `test_key_id_without_device_burns_only_ip_bucket` (attacker sends victim `key_id` + wrong device 10 times; victim's correct pair still gets a challenge), `test_ip_limit_30`, `test_verify_pin_required_403`.
- [ ] Step 2: Run `poetry run pytest tests/api/test_biometric_login_endpoints.py -q` -> FAIL.
- [ ] Step 3: Implement.
- [ ] Step 4: Run it plus `tests/api/test_biometric_api.py` -> PASS.
- [ ] Step 5: Commit `feat(biometric): login endpoints and verified-pair rate limits`.

### Task B4: `BIOMETRIC_SIGN_IN` alert + "This was not me" token and endpoint (security critical, Opus review)

**Files:**
- Modify: `app/core/security.py`, `app/services/notification_service.py`, `app/api/v1/endpoints/biometric.py`, `app/services/biometric_service.py`, `app/api/v1/endpoints/auth.py` (`_ERROR_MAP`)
- Create: `app/integrations/email/templates/files/biometric_sign_in.txt`, `.html` (copy the structure of `biometric_enabled.*`)
- Test: `tests/services/test_notification_biometric.py`, new `tests/api/test_biometric_not_me.py`, `tests/api/test_biometric_login_endpoints.py`

**Produces:**
- `create_bio_not_me_token(*, user_id: str) -> str` (scope `bio-not-me`, `jti`, 7 days) and `verify_bio_not_me_token(token: str) -> dict` raising `InvalidBioNotMeToken`. `get_current_user` already rejects any `scope` as bearer; add a test that proves it for this scope.
- `NotificationEvent.BIOMETRIC_SIGN_IN = "biometric_sign_in"` in category `security`, template `biometric_sign_in`, push title `"New sign in"`, body `"You signed in with {method} on {device} at {time}. If this was not you, use the link in our email to lock your account."`, email subject `"New sign in to your Timpbills account"`, email button text `"This was not me"`.
- `build_biometric_sign_in_context(*, biometric_type: str, platform: str, signed_in_at: datetime, not_me_url: str) -> dict` with `method` ("Face ID" / "Touch ID" / "fingerprint" / "face unlock"), `device` ("an iPhone" / "an Android phone"), `time` in WAT like `"27 Nov 2026, 5:30 PM WAT"`.
- `not_me_url = f"{settings.MARKETING_BASE_URL}/not-me#t={token}"` (fragment, so the token never reaches any server log or Referer).
- `_send_sign_in_alert` dispatches with `user_email=user.email if user.email_verified else ""`; on exception `logger.error("biometric sign-in alert enqueue failed", user_id=..., metric="biometric_sign_in_alert_enqueue_failed")`; never fails the login; only called when tokens were issued.
- `BiometricService.not_me(*, token: str, token_store: TokenStore) -> None`: verify token; atomic single use via `redis.set(f"bio_not_me_used:{jti}", "1", nx=True, ex=7*86400)` (False -> `InvalidBioNotMeToken`); delete key, `user.tokens_revoked_at = now`, commit, `token_store.revoke_all(user_id)`.
- `POST /auth/biometric/not-me` public, body `BiometricNotMeRequest(token: str max 4096)`, `@limiter.limit("5/minute")` (IP), works even when `AUTH_BIOMETRIC_ENABLED` is off (it is a kill path). 200 data `{"message": "Done. We signed you out everywhere and turned off biometric sign in. Reset your password from the app to get back in."}`. Any token failure: `410 NOT_ME_LINK_INVALID` "This link has expired or was already used".

- [ ] Step 1: Failing tests: `test_sign_in_alert_enqueued_once_on_success`, `test_no_alert_on_failure` (401, 404, 410), `test_alert_email_only_when_verified`, `test_alert_enqueue_failure_does_not_fail_login` (patch `dispatch_delay` to raise; 200 and error logged), `test_sign_in_push_copy_has_no_dashes` (assert no `–`/`—` in push, txt, html), `test_sign_in_context_formats_wat`, `test_not_me_revokes_key_and_sessions` (old refresh no longer `is_valid`, `tokens_revoked_at` set, key gone), `test_not_me_reuse_410`, `test_not_me_expired_410`, `test_not_me_wrong_scope_410` (pin_setup token), `test_not_me_token_rejected_as_bearer` (401 on `/auth/me`), `test_not_me_rate_limit_5`.
- [ ] Step 2: Run the three test files -> FAIL.
- [ ] Step 3: Implement.
- [ ] Step 4: Run them -> PASS.
- [ ] Step 5: Commit `feat(biometric): sign-in alert and not-me link`.

### Task B5: Revocation changes (logout flag gating, admin email change)

**Files:**
- Modify: `app/api/v1/endpoints/auth.py` logout (~lines 462-480), `app/services/admin_service.py` (~603-614 email branch: `delete_biometric_key(self._db, user.id)`)
- Test: `tests/services/test_biometric_revocation.py` (and whichever logout test file exists; grep `def test_logout`)

**Produces:** logout deletes the key only when `not (AUTH_BIOMETRIC_ENABLED and AUTH_BIOMETRIC_LOGIN_ENABLED)`.

- [ ] Step 1: Failing tests: `test_logout_keeps_key_when_login_flag_on`, `test_logout_deletes_key_when_login_flag_off`, `test_admin_email_change_deletes_key`.
- [ ] Step 2: Run -> FAIL. Step 3: implement. Step 4: run the touched test files -> PASS.
- [ ] Step 5: Commit `feat(biometric): keep key on sign out when login flag is on; admin email change revokes`.

### Task B6: Live captures, FE guide, SOP, checklist

**Files:**
- Create: `scripts/capture_biometric_login.py` (drives the running local API with a real P-256 key via `cryptography`, writes each request/response to `docs/captures/biometric-login/NN-<name>.json`), `docs/fe-integration-guide-biometric-login.md`, `docs/sop/2026-11-27-biometric-passwordless-login.md`
- Modify: `docs/checklist/master-build-checklist.md`

Run the API locally with both flags on and fake providers (as earlier capture scripts like `scripts/capture_password_reset_delivery.py` do), capture: enroll (with `key_id`), status GET, login challenge, login 200, verify `PIN_REQUIRED`, pin verify then verify 200, logout keeps key then login again, every error row of spec 6.3, not-me 200 and reuse 410, flag-off 503, 429. The guide pastes bodies verbatim and marks anything not captured live (push/email delivery, Secure Enclave signing) inline with its source. Placeholders obviously fake.

- [ ] Step 1: Write and run the capture script; commit captures.
- [ ] Step 2: Write guide (sections required by the global FE-guide rule, including the `key_id` signing trap, `next_action` routing, `PIN_REQUIRED`, verification table), SOP, checklist.
- [ ] Step 3: Commit `docs(biometric): FE guide with live captures, SOP, checklist`.

## Mobile (worktree `timpbills-biologin`)

### Task M1: Local state, install marker, repository + DTOs, public paths

**Files:** `lib/core/services/biometric/biometric_prefs.dart`, `lib/core/services/session_service.dart`, `lib/core/network/auth_interceptor.dart`, `lib/features/auth/data/biometric_repository.dart`, new DTOs in `lib/features/auth/data/dto/` (freezed + json, then `dart run build_runner build --delete-conflicting-outputs`), bootstrap (`lib/main.dart` or the app bootstrap that runs before the router), tests `test/core/services/biometric/biometric_prefs_test.dart`, `test/core/services/session_service_test.dart` (create if absent), `test/features/auth/data/biometric_repository_test.dart`, new `test/core/bootstrap/install_marker_test.dart`.

**Produces:**
- `BiometricPrefs.keyId() -> Future<String?>`, `setKeyId(String?)`, `loginAvailable() / setLoginAvailable(bool)` (cached `/me.biometric_login_available`), `wipeForLoginOff()` (enabled, key_id, offer flags; not device id).
- `resetForSessionEnd()` keeps `enabled` and `key_id` when `loginAvailable()` is true; otherwise today's behaviour.
- `SessionService.clear({bool keepBiometric = true})`: deletes tokens; deletes the device key and resets prefs only when `!loginAvailable` or `keepBiometric == false`.
- `InstallMarker.runOnce()` (shared_preferences): no entries at all -> wipe plugin key (`deleteKeys`), `device_id`, `key_id`, enabled flag and session tokens, then write `installed_marker`; any entry -> write marker only.
- `BiometricRepository.loginChallenge({keyId, deviceId}) -> Future<String>`, `login({keyId, deviceId, nonce, signature, biometricType}) -> Future<BiometricLoginResult>` (LoginResponse fields + `keyId`), `status({deviceId}) -> Future<BiometricStatus>` (`enabled`, `keyId`), `notMe` not needed. `enroll` and `unlock` now return/stash `key_id`.
- `_publicPaths` adds `/auth/biometric/login/challenge` and `/auth/biometric/login`.
- `/me` reconciler writes `setLoginAvailable` and stores `key_id` from status when local key exists.

- [ ] Steps: failing tests (`clear keeps key, key_id, enabled when login available`, `clear wipes when login unavailable`, `fresh install wipes tokens and key`, `upgrade wipes nothing`, repository request/response mapping incl. 423/403 codes), run `flutter test <files>` FAIL, implement, PASS, `flutter analyze`, commit `feat(biometric): local state and API for biometric sign in`.

### Task M2: `BiometricController.signIn()`

**Files:** `lib/features/auth/presentation/controllers/biometric_controller.dart`, `login_controller.dart`, test `test/features/auth/controllers/biometric_controller_test.dart`.

**Produces:** `Future<BiometricSignInOutcome> signIn()` sealed outcomes: `success`, `routed(LoginResponse)` (next_action not tokens), `notEnrolled` (wiped), `invalidated` (A4: wiped + `reofferPending`), `badSignature`, `paused`, `pinLocked`, `rateLimited(seconds)`, `disabled`, `challengeExpired`, `network`, `osLockout`, `cancelled`. Message built `timpbills-bio-v2|login|$nonce|$keyId|$deviceId` with the stored key_id string. Success goes through `LoginController`'s existing persist path (`unlock: true`, clear `sessionEndReasonProvider`), stores returned `key_id`, and sets a local `biometricSignInPinPending` flag so the first money op goes straight to the PIN sheet. Copy from spec 7.5 exactly.

- [ ] Steps: tests per spec 12 mobile list (success, 404 wipes, 410 does not loop, 401 keeps key, keyInvalidated wipes + reoffer, 503 keeps key), FAIL, implement, PASS, commit.

### Task M3: Login page, cold-start dead-session card

**Files:** `login_page.dart`, `cold_start_pin_page.dart`, tests `test/features/auth/pages/login_page_biometric_test.dart` (new), `test/features/auth/pages/cold_start_biometric_test.dart`.

Behaviour (spec 7.2, 7.3): button "Sign in with Face ID" / "Sign in with fingerprint" when enabled + key_id + `hasValidKey()` + `loginAvailable`; **no auto-prompt** on the login page unless opened with `autoPrompt: true` from the dead-session card; "Or sign in with your phone number" form below; "Use another account" wipes; invalidation note copy from 7.2; after a password sign-in call `status(deviceId)` and wipe when no `key_id`, set `reofferPending` after invalidation. Dead-session card adds "Sign in with Face ID" above "Sign in"; nothing navigates on its own.

- [ ] Steps: tests (shown/hidden by state, no auto-prompt after sign out, use another account wipes, different-user password login wipes, card button present and no auto navigation), FAIL, implement, PASS, commit.

### Task M4: Sign-out choice, enrol warning, `PIN_REQUIRED`, re-offer copy

**Files:** sign-out entry points (`settings_page.dart` / `profile_page.dart`), `biometric_offer_sheet.dart`, `biometric_settings_row.dart`, payment + fund-wallet biometric paths (`payment_sheet`, `fund_wallet_page`), tests in `test/features/biometric/` and `test/core/widgets/payment/payment_sheet_biometric_test.dart`.

Behaviour: full-width sheet with "Sign out" and "Sign out and turn off Face ID sign in" (calls `DELETE /auth/biometric` then `clear(keepBiometric: false)`); warning line "Anyone whose face or fingerprint is saved on this phone can sign in to Timpbills. Payments still need your PIN the first time." on offer sheet and settings row; `PIN_REQUIRED` (or the local pending flag) opens the PIN sheet, PIN success clears the flag; re-offer copy from 7.4.

- [ ] Steps: tests, FAIL, implement, PASS, `flutter analyze`, commit. Then SOP `docs/sop/2026-11-27-biometric-passwordless-login-mobile.md` + mobile checklist update.

## Marketing (worktree `timpbills-marketing-notme`)

### Task K1: `/not-me` page

Read token from `location.hash` (`#t=`), never call the API on load. One `Button` "Turn off biometric sign in and sign me out everywhere" -> `POST {API}/auth/biometric/not-me` `{token}`; show the 200 `data.message`, or on 410 "This link has expired or was already used. If you are worried, reset your password from the app." No token: same expired copy, button hidden. `noindex`, no analytics on this route, uses the site's existing components and API base env var. `npm run lint`, `npx tsc --noEmit`. Commit `feat: not-me page for biometric sign-in alerts`.
