# Biometric unlock and payment approval (Phase 2 auth) — design

Date: 2026-10-13 · Status: approved in brainstorm (Adebayo, 2026-10-13) · Repos: `timpbills-backend`, `timpbills`

## 1. Intent

Returning users unlock the app and approve payments with the device biometric (Face ID / Touch ID
on iOS, fingerprint or face on Android) instead of typing the 4-digit PIN. The PIN stays as the
fallback everywhere. The backend must **verify** that a biometric happened on the enrolled device;
it never trusts a client claim. SMS-code login is out of scope (dropped 2026-10-13).

Success looks like: a user who enabled biometrics opens the app, sees the OS prompt automatically,
looks at the phone, and lands on home; at payment time one prompt approves the payment and covers
the following 5 minutes, exactly like the PIN window does today.

## 2. Decisions (all agreed in brainstorm)

| # | Decision |
|---|---|
| D1 | Biometric covers **cold-start unlock and payment approval**. Payment approval mints the same 5-minute reusable money-ops `pin_token` as `POST /auth/pin/verify`. |
| D2 | A change to the device's enrolled biometrics **invalidates the key** (iOS `biometryCurrentSet`, Android `setInvalidatedByBiometricEnrollment(true)`); the PIN re-confirms and the user is re-offered. |
| D3 | **No amount cap.** A biometric-minted `pin_token` is accepted for any amount. |
| D4 | Enable via a **one-time offer** right after a successful PIN unlock, plus a Settings → Security toggle. |
| D5 | **One biometric device per account.** Enrolling another phone replaces the old key. |
| D6 | Approach: **device-bound EC P-256 key** in Secure Enclave / Android Keystore, server **challenge-response**. Rejected: biometric-gated bearer secret (replayable), `local_auth` + `/auth/refresh` (server cannot verify, unsafe for money). |
| D7 | The PIN **30-minute lockout also blocks biometric** unlock and verify. Bad signatures do **not** count toward the PIN lockout. |
| D8 | The OS prompt **auto-opens** when the PIN screen appears. |
| D9 | **Security alert** (push, plus email when verified) when biometrics are turned on. |
| D10 | Revoke the key on: PIN change, PIN set (first time / re-set), password reset, password change, phone change, logout, every `revoke_all`, admin revoke, account deletion / anonymisation. |
| D11 | Kill switch `AUTH_BIOMETRIC_ENABLED`; `/auth/me` exposes `biometric_available` and `biometric_enabled`. |

## 3. Backend

### 3.1 Data model

New table `biometric_keys` (model `app/db/models/biometric_key.py`, `TimestampMixin, Base`):

| Column | Type | Notes |
|---|---|---|
| `id` | UUID pk | `default=uuid.uuid4` |
| `user_id` | UUID FK `users.id` `ondelete=CASCADE` | **unique** (enforces D5) |
| `device_id` | `String(64)` | random id the app creates at install, kept in secure storage |
| `public_key` | `Text` | P-256 public key, SubjectPublicKeyInfo DER, base64 |
| `platform` | `String(16)` | `ios` / `android` |
| `last_used_at` | timestamptz, nullable | updated on unlock / verify |
| `created_at`, `updated_at` | from mixin | |

Migration `alembic/versions/2026101300xx_add_biometric_keys.py`, down-revision = current head.
Register the module in `app/db/base.py`. Add `cryptography` as a direct dependency in `pyproject.toml`.

### 3.2 Challenges

Redis key `bio_chal:{nonce}` → JSON `{user_id, device_id, purpose}`, TTL **60 s**, created with
`set(..., nx=True, ex=60)`, consumed with **`GETDEL`** (single use). `nonce` = 32 random bytes,
base64url. `purpose ∈ {enroll, unlock, pay}`.

The device signs (ECDSA P-256, SHA-256, DER signature, base64) the UTF-8 bytes of:

```
timpbills-bio-v1|{purpose}|{nonce}|{user_id}|{device_id}
```

Server verification rebuilds this string from the **stored challenge** (never from client fields),
so a signature cannot be moved across purpose, user or device.

### 3.3 Service: `BiometricService` (`app/services/biometric_service.py`)

- `create_challenge(*, user_id, device_id, purpose) -> (nonce, 60)`
- `consume_challenge(*, nonce, purpose) -> ChallengeData` — raises `ChallengeExpired` if missing, `ChallengeMismatch` if purpose differs.
- `verify_signature(*, public_key_b64, message, signature_b64) -> None` — raises `InvalidBiometricSignature`; uses `cryptography` `load_der_public_key`, asserts curve `SECP256R1`, `verify(sig, msg, ECDSA(SHA256()))`.
- `enroll(*, user, device_id, public_key_b64, platform, pin, nonce, signature)` — PIN checked via `PinService` (wrong PIN counts toward lockout; locked → `PinLocked`), challenge consumed with purpose `enroll` and matching user/device, signature verified with the **submitted** key (proof of possession), then **upsert** by `user_id`. Queues the `biometric_enabled` notification (D9).
- `unlock(*, refresh_token, device_id, nonce, signature, token_store) -> (access, refresh)` — shares PIN-login's refresh verification (see 3.4), then: lockout check (D7) → key row exists and `device_id` matches (else `BiometricNotEnrolled`) → challenge (`unlock`, same user/device) → signature → rotation via the shared helper → `last_used_at`.
- `verify_for_payment(*, user_id, device_id, nonce, signature) -> pin_token` — lockout check → key row + device match → challenge (`pay`) → signature → `mint_pin_token(user_id)` → `last_used_at`.
- `revoke(*, user_id) -> None` — delete the row (idempotent).

### 3.4 Refactor in `PinService` (no behaviour change)

Extract from `pin_login` (pin_service.py:122-250) so both paths share one implementation:
- `_verify_refresh(refresh_token, token_store)` — decode, `typ`, `jti` validity, grace pair, replay → `revoke_all` + `InvalidPinLoginToken`.
- `_load_active_user(user_id)`, `_check_not_revoked(user, payload)`.
- `_rotate(token_store, user_id, old_jti, grace_pair)` — the grace shortcut + `commit_rotation`.
- `is_locked(user_id)` made public (biometric needs it).
- `mint_pin_token(user_id)` extracted from `verify_async`.

Existing pin-login and pin-verify tests must pass unchanged.

### 3.5 Endpoints (`app/api/v1/endpoints/biometric.py`, router prefix `/auth/biometric`)

All responses use the standard `success(...)` envelope. Error codes are added to the auth error map.

| Endpoint | Auth | Body | Response `data` |
|---|---|---|---|
| `POST /challenge` | bearer | `{purpose: "enroll" or "pay", device_id}` (`unlock` is a 422) | `{nonce, expires_in: 60}` |
| `POST /unlock/challenge` | none (refresh token in body, decoded only) | `{device_id, refresh_token}` | `{nonce, expires_in: 60}` |
| `POST /enroll` | bearer | `{device_id, public_key, platform, biometric_type, pin, nonce, signature}` | `{enabled: true}` |
| `POST /unlock` | none | `{refresh_token, device_id, nonce, signature}` | same as `/auth/pin-login` (`tokens{access_token, refresh_token, expires_in}`, `pin_set`) |
| `POST /verify` | bearer | `{device_id, nonce, signature}` | `{pin_token, expires_in: 300}` (same as `/auth/pin/verify`) |
| `DELETE ""` (`DELETE /auth/biometric`) | bearer | none | `{enabled: false}` |

The challenge route is split in two (shipped; supersedes the single `/challenge` originally drawn here):
FastAPI cannot cleanly make the bearer optional per body value, so unlock has its own pre-auth route.
The public key is stored canonicalised (uncompressed SPKI DER, base64). Signed message:
`timpbills-bio-v1|{purpose}|{nonce}|{user_id}|{device_id}`, ECDSA P-256 SHA-256, DER signature, base64.

Rate limits: `/unlock`, `/unlock/challenge` and `/auth/pin-login` share ONE `10/minute` bucket
(slowapi `shared_limit`, scope `pin-login`) keyed by the verified refresh-token `sub`;
`/verify`, `/enroll` and bearer `/challenge` use `per_user_or_ip` at `10/minute`.

Kill switch: when `AUTH_BIOMETRIC_ENABLED` is false every endpoint returns `BIOMETRIC_DISABLED` (503).

New error codes:

| Code | HTTP | Meaning / app action |
|---|---|---|
| `BIOMETRIC_DISABLED` | 503 | feature off server-side; app hides biometric UI |
| `BIOMETRIC_NOT_ENROLLED` | 404 | no key, or a different device is enrolled; app deletes local key, shows PIN |
| `BIOMETRIC_INVALID_SIGNATURE` | 401 | signature fails; app deletes local key, shows PIN |
| `CHALLENGE_EXPIRED` | 410 | nonce missing/used/expired or wrong purpose; app refetches once |
| existing `PIN_LOCKED`, `INVALID_PIN`, `INVALID_TOKEN`, `TOKEN_REVOKED`, `ACCOUNT_DISABLED`, `USER_NOT_FOUND`, `PIN_NOT_SET` | as today | unchanged meaning |

`/auth/me` (`UserResponse`, `_build_me_response`) gains `biometric_available: bool`
(= kill switch on) and `biometric_enabled: bool` (= row exists), plus `biometric_device_id: str | null`
so the app can tell whether **this** device is the enrolled one.

### 3.6 Revocation hooks (D10)

Call `BiometricService.revoke(user_id=...)` (or delete the row in the same DB session) at:
`AuthService.change_pin` (auth_service.py:1247), `set_pin` (:1026), `set_pin_first_time` (:1033),
`reset_password` (:1307), password change (auth.py:571-579), `confirm_phone_change` (:1174),
logout (auth.py ~410-440), the replay paths that call `revoke_all` (`AuthService.refresh` :983,
`PinService` replay), admin revoke (admin_service.py:633-643), `AccountDeletionService`
(account_deletion_service.py:85-89). Anonymisation is covered by `ondelete=CASCADE` plus an
explicit delete next to the PushToken delete in `account_tasks.py`.

### 3.7 Notification

New `NotificationEvent.BIOMETRIC_ENABLED` (category: security; push + email template). Copy (no dashes):
push title "Biometric sign in turned on", body "{method} was turned on for your Timpbills account
on {device}. If this wasn't you, change your PIN now." Queued via `dispatch_delay` after a
successful enroll. `{method}` = "Face ID" / "Touch ID" / "Fingerprint" sent by the app; `{device}`
= "an iPhone" / "an Android phone".

### 3.8 Audit

Log (loguru, structured) on enroll, unlock, verify, revoke and every failure class:
`user_id`, `device_id`, `platform`, outcome. Never log keys, signatures, nonces or tokens.

## 4. Mobile

### 4.1 Platform and packages
- Key plugin chosen by a **spike (plan task 1)**: `biometric_signature` vs a thin platform channel.
  Criteria: Secure Enclave (iOS) / Keystore with StrongBox or TEE (Android); key usable only after a
  biometric match bound to the **current** enrolment set; ECDSA P-256 SHA-256 signature the backend
  verifies; public key exportable as SPKI DER (or convertible). `local_auth` is used only for
  availability/type if the chosen plugin does not report it.
- iOS: `NSFaceIDUsageDescription` ("Use Face ID to unlock Timpbills and approve payments.").
- Android: `USE_BIOMETRIC` permission; `MainActivity` → `FlutterFragmentActivity`.

### 4.2 Units
- `BiometricKeyService` (only file aware of the plugin): `availability()` → `{none, faceId, touchId, fingerprint, face}`, `createKey()` → public key b64, `sign(message)` (shows OS prompt) → signature b64 or a typed failure (`cancelled`, `lockedOut`, `keyInvalidated`, `notAvailable`, `other`), `deleteKey()`, `hasKey()`.
- `BiometricRepository`: the five endpoints, mapping error codes to typed failures.
- `BiometricPrefs` in secure storage (not biometric-gated): `device_id` (created once), `biometric_enabled`, `biometric_offer_shown`.
- `BiometricController` (Riverpod): enable / disable / unlock / approvePayment orchestration.

### 4.3 Flows
- **Cold start**: when `biometric_enabled` and `hasKey()`, the PIN page auto-prompts (D8). Order:
  fetch `unlock` challenge (needs network) → `sign` → `/unlock`. Success runs the exact PIN-unlock
  success path (`session.save(unlock: true)`, `/me`, `postAuthRouteFor`, parked deep link). The keypad's
  empty bottom-left cell becomes a biometric button for retry.
- **Payment**: if a valid cached `pin_token` exists, no prompt (unchanged). Otherwise, when enabled,
  the PIN sheet opens in biometric mode: challenge `pay` → `sign` → `/verify` → cache `pin_token`.
  "Use PIN instead" is always visible; any failure falls to the PIN keypad.
- **Enable (offer)**: after a successful PIN cold unlock, if available, not enabled and
  `biometric_offer_shown` is false → one-time sheet. "Turn on" → `createKey` → challenge `enroll` →
  `sign` → `/enroll` with the PIN just typed (held in memory only until the sheet closes; never stored).
  Either choice sets `biometric_offer_shown`.
- **Enable (Settings)**: Security section toggle; turning on asks for the PIN, then the same enroll steps.
  Turning off → `/biometric` DELETE (best effort) + `deleteKey` + flag off.
- **Invalidation**: `keyInvalidated` from the OS → delete key, flag off, keypad; after the PIN unlock
  show the re-offer copy "Your {method} changed on this phone. Turn it back on?" regardless of
  `biometric_offer_shown`.
- **Session end** (Sign out, "Not you? Switch", dead-session card): `deleteKey` + flag off (+ best-effort DELETE when a session still exists).

### 4.4 Failure handling (UX contract)

| Cause | Behaviour |
|---|---|
| Prompt cancelled | keypad; nothing sent |
| OS biometric lockout | keypad; biometric button hidden until next launch; note "{method} is locked on this phone. Use your PIN." |
| Key invalidated | delete key, keypad, re-offer after PIN |
| Network / timeout / 5xx / 429 | stay, inline retry, keypad usable (Phase 1 transient class) |
| `CHALLENGE_EXPIRED` | refetch and re-prompt once |
| `BIOMETRIC_INVALID_SIGNATURE`, `BIOMETRIC_NOT_ENROLLED` | delete local key quietly, keypad |
| `BIOMETRIC_DISABLED` | hide biometric UI, keypad |
| `PIN_LOCKED` | existing locked state + countdown |
| Dead codes | existing dead-session card; delete local key |
| Payment: any biometric failure | PIN sheet keypad; transient errors get inline retry |

Copy has no em/en dashes. UI uses design-system components (AppText, AppButton, `context.semantic`);
sheets are full width.

## 5. Testing

Backend (pytest, real P-256 keys from `cryptography`):
signature valid / wrong key / wrong purpose / wrong user / wrong device / tampered nonce; challenge
single use and 60 s expiry; enroll requires correct PIN, wrong PIN increments attempts, proof of
possession required, second device replaces first; unlock parity with pin-login (rotation, grace
pair, `tokens_revoked_at`, dead codes) and blocked by lockout; bad signatures do not increment PIN
attempts; verify mints a `pin_token` accepted by a real bills endpoint; every revocation hook deletes
the row; kill switch; `/me` fields; notification queued on enroll; migration on a fresh DB.

Mobile: controller tests with a fake `BiometricKeyService` / repository, one per failure row;
offer-once and re-offer; payment fallback; key deletion on session end. `flutter analyze` at baseline.

Device: iOS Simulator has no Secure Enclave, so key behaviour needs a **physical iPhone**; the
simulator covers UI via Features → Face ID (Enrolled / Matching / Non-matching). Android emulator
with `adb emu finger touch`, then a real phone.

FE integration guide `timpbills-backend/docs/fe-integration-guide-biometric.md` built from captured
live responses (global rule), with every error shape.

## 6. Rollout
Backend first (develop → staging → prod) with `AUTH_BIOMETRIC_ENABLED=true` on staging, decided per
environment for prod. App release after backend prod. Rollback: set the kill switch false (app hides
the feature on next `/me`); the table can stay.

## 7. Out of scope
SMS login; multiple biometric devices and a device list; amount caps; biometric for PIN change or
password change; web/admin.
