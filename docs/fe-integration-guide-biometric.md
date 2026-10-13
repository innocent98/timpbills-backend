# FE Integration Guide: Biometric unlock and payment approval

How the mobile app turns on Face ID / Touch ID / Fingerprint, uses it to unlock
the app after the PIN lock screen, and uses it instead of the PIN to approve a
payment.

> Every request/response body, status code, and error string below was
> CAPTURED LIVE against the running API (uvicorn on the dev stack, real
> Postgres + Redis, `FORCE_FAKE_PROVIDERS=true`) on 2026-10-13 by
> `scripts/biometric_device_sim.py`, which plays the phone: it generates real
> P-256 keys, signs the real challenges and calls every endpoint over HTTP. The
> raw captures are committed under `docs/fe-integration-captures/biometric/`
> (file numbers are cited as `[NN]`). Placeholders in the captures: tokens are
> trimmed to 12 chars + `...`; the phone is `+2340000000000`, the email
> `user@example.com`, the name `Test User`, the user id all zeros, the PIN
> `0000`. Nonces, signatures, public keys and request ids are real but
> single-use or throwaway. Anything NOT exercised live is labelled inline and in
> the verification table at the end.

## What the feature is (FE terms)

One phone per account can be "enrolled". Enrolling stores a public key on the
server; the matching private key lives in the phone's Secure Enclave (iOS) or
Keystore (Android) and can only be used after a successful biometric prompt.

- **Unlock:** on the PIN lock screen the app auto-prompts biometrics. A
  successful prompt signs a server challenge and `/unlock` returns a fresh token
  pair, exactly like entering the PIN on `/auth/pin-login`.
- **Pay:** when a money operation needs a PIN token, the app can prompt
  biometrics instead of showing the keypad. `/verify` returns the same
  `pin_token` that `/auth/pin/verify` returns, valid for 300 seconds.
- The PIN keypad must ALWAYS stay available as a fallback. Every failure below
  ends at the keypad.

## Key and signature requirements

| Requirement | Value |
|---|---|
| Key type | ECDSA, curve P-256 (secp256r1), private key non-exportable, in Secure Enclave / Android Keystore |
| Biometry binding | key must be bound to the current biometric set (iOS `.biometryCurrentSet`, Android `setInvalidatedByBiometricEnrollment(true)`), so adding a face/finger invalidates it |
| `public_key` sent at enroll | base64 of the DER `SubjectPublicKeyInfo` (uncompressed point). Example [03]: `MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE0RYl...` |
| Hash / signature | ECDSA with SHA-256, signature in ASN.1 DER, then base64. Example [06]: `MEUCIQCix3r9...` |
| `device_id` | 16 to 64 chars, `[A-Za-z0-9_-]` only. Generate once per install and keep it. Anything else is a 422 [17] |
| Nonce | opaque string from a challenge call, valid 60 seconds, usable ONCE |

**The signed message** (UTF-8 bytes, fields joined with `|`):

```
timpbills-bio-v1|{purpose}|{nonce}|{user_id}|{device_id}
```

- `purpose` is `enroll`, `unlock` or `pay`, and must match the endpoint you are
  calling. A nonce minted for one purpose is rejected on another.
- `user_id` is `data.user_id` from `GET /auth/me` (cache it locally; the unlock
  flow happens while logged out, so store it when you enroll).
- The server rebuilds this exact string from what it stored when it issued the
  nonce, so any difference in your string yields `BIOMETRIC_INVALID_SIGNATURE`.

## Endpoints

All paths are under `/api/v1`. All responses use the standard envelope
(`success`, `data`, `error`, `request_id`).

| Endpoint | Auth | Purpose |
|---|---|---|
| `POST /auth/biometric/challenge` | bearer | nonce for `purpose` = `enroll` or `pay` |
| `POST /auth/biometric/unlock/challenge` | none (refresh token in body) | nonce for unlock |
| `POST /auth/biometric/enroll` | bearer | store the public key (needs PIN + signed nonce) |
| `POST /auth/biometric/unlock` | none (refresh token in body) | exchange signed nonce + refresh token for new tokens |
| `POST /auth/biometric/verify` | bearer | exchange signed nonce for a `pin_token` |
| `DELETE /auth/biometric` | bearer | turn biometrics off server-side |

**Route split trap:** unlock has its OWN challenge route. `POST /challenge`
only accepts `enroll` or `pay` and requires a bearer token; `purpose: "unlock"`
is a 422 [18]. Before the user is logged in, call `/unlock/challenge`.

### GET /auth/me (new fields)

Before enrolling [01]:

```json
{"success": true, "data": {"user_id": "00000000-0000-0000-0000-000000000000", "email": "user@example.com", "phone": "+2340000000000", "full_name": "Test User", "email_verified": true, "phone_verified": true, "pin_set": true, "kyc_level": 1, "date_of_birth": null, "gender": null, "address": null, "avatar_url": null, "biometric_available": true, "biometric_enabled": false, "biometric_device_id": null}, "error": null, "request_id": "e56b95e2c1174ae493d0dd36916b9256"}
```

After enrolling device A [04]: `"biometric_available": true, "biometric_enabled": true, "biometric_device_id": "sim_device_aaaaaaaaaaaa"`.

| Field | Meaning |
|---|---|
| `biometric_available` | server kill switch is ON. `false` means hide all biometric UI [42] |
| `biometric_enabled` | an enrolled key exists for this account (any phone) |
| `biometric_device_id` | the enrolled phone. Compare with this phone's `device_id`: `biometric_enabled: true` with a different id means ANOTHER phone owns biometrics and this one is not enrolled [22] |

### 1. Enroll

Challenge [02]:

```
POST /api/v1/auth/biometric/challenge   (Authorization: Bearer eyJhbGciOiJI...)
{"purpose": "enroll", "device_id": "sim_device_aaaaaaaaaaaa"}
```
```json
200 {"success": true, "data": {"nonce": "P0pPxkYnjm8vndSwI2-5C5aeYEBR6v20NMUhQljlKjE", "expires_in": 60}, "error": null, "request_id": "c5b539a3c6b747458aa7f6de00ee7618"}
```

Enroll [03] (the user must type their PIN first, then the biometric prompt signs the nonce):

```
POST /api/v1/auth/biometric/enroll   (Authorization: Bearer eyJhbGciOiJI...)
```
```json
{
  "device_id": "sim_device_aaaaaaaaaaaa",
  "public_key": "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE0RYlAop/7by+Fy8VOOwD5jvuRZjLrOHTqDoLqJlm8fZ1Vr0ZwqyRj4rup8Y9ySlEkciuFv9t77LsjIJ6fIn2Ew==",
  "platform": "ios",
  "biometric_type": "face_id",
  "pin": "0000",
  "nonce": "P0pPxkYnjm8vndSwI2-5C5aeYEBR6v20NMUhQljlKjE",
  "signature": "MEQCIA3lVBjzmcev8mYLHC7eaRFI8o7U2YzDmBueZ4vagl3nAiB4wzFznmpv4DfGN8SdLCiHJRfLI8Oj3wz8S2yeLGFHTQ=="
}
```
```json
200 {"success": true, "data": {"enabled": true}, "error": null, "request_id": "f34e266d42fe4dc28dfbdad7bfc153b5"}
```

`platform` is `ios` or `android`. `biometric_type` is one of `face_id`,
`touch_id`, `fingerprint`, `face` (it only feeds the security alert wording).
`pin` is the user's 4-digit PIN (placeholder `0000` above).

### 2. Unlock (user is logged out, PIN lock screen)

Challenge [05]:

```
POST /api/v1/auth/biometric/unlock/challenge   (no Authorization header)
{"device_id": "sim_device_aaaaaaaaaaaa", "refresh_token": "eyJhbGciOiJI..."}
```
```json
200 {"success": true, "data": {"nonce": "ABESgO_K8xiFzyEIhbLwwSXblGCuwUkJHwILBkJDAFc", "expires_in": 60}, "error": null, "request_id": "662d3ecf94cc4f4db6910a23b0f400b0"}
```

Unlock [06]:

```
POST /api/v1/auth/biometric/unlock   (no Authorization header)
{"refresh_token": "eyJhbGciOiJI...", "device_id": "sim_device_aaaaaaaaaaaa", "nonce": "ABESgO_K8xiFzyEIhbLwwSXblGCuwUkJHwILBkJDAFc", "signature": "MEUCIQCix3r9HTmTbWQ9Bj4xUcwiL0YKKSH1nogZamCA2nPMdQIgZg3Wcxlhip/CmhtnqMTGIQB7TJBHqMg9jiA/7mMxiN0="}
```
```json
200 {"success": true, "data": {"tokens": {"access_token": "eyJhbGciOiJI...", "refresh_token": "eyJhbGciOiJI...", "expires_in": 3600}, "pin_set": true}, "error": null, "request_id": "cfdd66e799ec4c2d88dc1ccb9eeb1402"}
```

**Nesting trap:** this mirrors `/auth/pin-login`. Tokens are at
`data.tokens.access_token` / `data.tokens.refresh_token` (NOT `data.access_token`),
and `data.pin_set` is a sibling of `tokens`. Reuse the pin-login response
handler. The refresh token is ROTATED: persist the new one and discard the old
(sending an already-rotated refresh token is treated as replay and revokes the
session and the biometric key; see UX consequences).

### 3. Approve a payment

Challenge [07]:

```
POST /api/v1/auth/biometric/challenge   (Authorization: Bearer eyJhbGciOiJI...)
{"purpose": "pay", "device_id": "sim_device_aaaaaaaaaaaa"}
```
```json
200 {"success": true, "data": {"nonce": "M40jEEFHr4Zkt6t2kwXc0d7Gjhi1kMBL4x4lQ_vMXEg", "expires_in": 60}, "error": null, "request_id": "25f84d925170443e8ebbaf777c07da80"}
```

Verify [08]:

```
POST /api/v1/auth/biometric/verify   (Authorization: Bearer eyJhbGciOiJI...)
{"device_id": "sim_device_aaaaaaaaaaaa", "nonce": "M40jEEFHr4Zkt6t2kwXc0d7Gjhi1kMBL4x4lQ_vMXEg", "signature": "MEUCIBvgZJmnY6wBhKD/B18WtTf6GqNc71EqKTdkcVeYVDMVAiEA64b+N3R9kwloOG7S23RzvYv7uqWaTVzqQRz5q+BqWK4="}
```
```json
200 {"success": true, "data": {"pin_token": "eyJhbGciOiJI...", "expires_in": 300}, "error": null, "request_id": "01a126be76684b47a709b5ea866026e0"}
```

**Nesting trap:** mirrors `POST /auth/pin/verify`: `data.pin_token` and
`data.expires_in` (300). Cache it and send it as `X-Pin-Token` on money
operations exactly as you do after a PIN entry. The one-PIN-token-per-5-minutes
window still applies; do not prompt biometrics again while a valid token is
cached. (The PIN token being accepted by `/wallet/fund` etc. was not re-run
here; it is the same minter as `/auth/pin/verify`, see verification table.)

### 4. Turn off

```
DELETE /api/v1/auth/biometric   (Authorization: Bearer eyJhbGciOiJI...)
```
```json
200 {"success": true, "data": {"enabled": false}, "error": null, "request_id": "0754660991954ce49a1a96542966fc31"}
```

[37]: afterwards `/auth/me` shows `"biometric_enabled": false, "biometric_device_id": null`.
There is no body and no PIN requirement. Delete the local key too.

## Error shapes

Error envelope (always): `{"success": false, "data": null, "error": {"code", "message", "details"}, "request_id"}`.
Strings below are exact.

| HTTP | `code` | `message` | Captured at | Seen on | App action |
|---|---|---|---|---|---|
| 410 | `CHALLENGE_EXPIRED` | `Biometric challenge expired or already used` | [09] (nonce reused) | verify, unlock, enroll | refetch a challenge and re-prompt ONCE; second failure goes to keypad |
| 401 | `BIOMETRIC_INVALID_SIGNATURE` | `Biometric verification failed` | [11] verify, [13] unlock | enroll, unlock, verify | delete local key quietly, show keypad |
| 404 | `BIOMETRIC_NOT_ENROLLED` | `Biometrics are not enrolled for this account` | [24] other phone enrolled, [39] after revoke | unlock, verify | delete local key quietly, show keypad |
| 503 | `BIOMETRIC_DISABLED` | `Biometric authentication is temporarily disabled` | [43] to [48], every endpoint | all six | hide biometric UI, keypad only |
| 401 | `INVALID_PIN` | `Invalid PIN` | [15], [26] to [30] | enroll | show wrong-PIN state in the enroll sheet |
| 423 | `PIN_LOCKED` | `PIN is locked due to too many attempts` | [31] enroll, [33] unlock, [35] verify | enroll, unlock, verify | existing locked state with countdown; biometrics cannot bypass the PIN lock |
| 401 | `INVALID_TOKEN` | `Invalid or expired token` | [16] | unlock/challenge (and unlock) | existing dead-session handling |
| 401 | `UNAUTHORIZED` | `Missing credentials` | [19] | bearer routes with no header | existing logged-out handling |
| 422 | `VALIDATION_ERROR` | `Validation failed` | [17], [18] | any route | client bug; keypad |
| 429 | `RATE_LIMITED` | `Too many requests. Please wait a moment and try again.` | [40], [41] | all | inline retry after `details.retry_after_seconds` (60); keypad usable |

Captured bodies:

`CHALLENGE_EXPIRED` [09], status 410:
```json
{"success": false, "data": null, "error": {"code": "CHALLENGE_EXPIRED", "message": "Biometric challenge expired or already used", "details": null}, "request_id": "692b30b0d6044356ab6fdc1d46439d0d"}
```

`BIOMETRIC_INVALID_SIGNATURE` [11], status 401 (signature made with a different key):
```json
{"success": false, "data": null, "error": {"code": "BIOMETRIC_INVALID_SIGNATURE", "message": "Biometric verification failed", "details": null}, "request_id": "16ed70bcb7b44347b23234a2782f5e02"}
```

`BIOMETRIC_NOT_ENROLLED` [24], status 404 (unlock from the old phone after a second phone enrolled):
```json
{"success": false, "data": null, "error": {"code": "BIOMETRIC_NOT_ENROLLED", "message": "Biometrics are not enrolled for this account", "details": null}, "request_id": "37d1153f05eb47f584bca7663a040ed8"}
```

`BIOMETRIC_DISABLED` [44], status 503 (kill switch off, valid body):
```json
{"success": false, "data": null, "error": {"code": "BIOMETRIC_DISABLED", "message": "Biometric authentication is temporarily disabled", "details": null}, "request_id": "28eee5c961084191bb270146bb312d45"}
```

`INVALID_PIN` [15], status 401:
```json
{"success": false, "data": null, "error": {"code": "INVALID_PIN", "message": "Invalid PIN", "details": null}, "request_id": "d9d8934285b34c518bbbb4d2853304e3"}
```

`PIN_LOCKED` [33], status 423:
```json
{"success": false, "data": null, "error": {"code": "PIN_LOCKED", "message": "PIN is locked due to too many attempts", "details": null}, "request_id": "4c341d8bfcec4fb389b0ef61e4db11fa"}
```

`INVALID_TOKEN` [16], status 401:
```json
{"success": false, "data": null, "error": {"code": "INVALID_TOKEN", "message": "Invalid or expired token", "details": null}, "request_id": "6b414e3d9ad242fba86f673a9928d3cb"}
```

`VALIDATION_ERROR` [17], status 422 (note `details` is a LIST here, `null` on the others):
```json
{"success": false, "data": null, "error": {"code": "VALIDATION_ERROR", "message": "Validation failed", "details": [{"type": "string_too_short", "loc": ["body", "device_id"], "msg": "String should have at least 16 characters", "input": "short", "ctx": {"min_length": 16}}]}, "request_id": "725ac57761d64eecb81adc409f7596e5"}
```

`RATE_LIMITED` [40], status 429 (`details` is an object here):
```json
{"success": false, "data": null, "error": {"code": "RATE_LIMITED", "message": "Too many requests. Please wait a moment and try again.", "details": {"retry_after_seconds": 60}}, "request_id": "2fd9393a899a48a29930ea8bc3ba3a54"}
```

Other auth codes (`TOKEN_REVOKED`, `ACCOUNT_DISABLED`, `USER_NOT_FOUND`,
`PIN_NOT_SET`) can also come back from `/unlock` and `/enroll` with their
existing meaning. They were NOT exercised in this run; shapes come from the
shared auth error map, not from a capture.

### Order of checks (matters for what you see)

Verified live: locked PIN beats a valid signature [33], [35]; wrong-PIN counting and the lock on attempt 6 [26] to [31]; kill switch on valid bodies [43] to [48]. The rest of this section (nonce untouched on wrong PIN, no token rotation on early failures, 422 before 503) is read from the service code, not captured.

- `/verify` and `/unlock` check `PIN_LOCKED` first, then enrollment
  (`BIOMETRIC_NOT_ENROLLED`), then the nonce (`CHALLENGE_EXPIRED`), then the
  signature. So a locked PIN returns 423 even with a perfect signature [33], [35].
- `/enroll` checks the PIN first [15], so a wrong PIN returns `INVALID_PIN`
  before the nonce is touched (the nonce is still usable on a retry).
- Five wrong PINs on `/enroll` lock the PIN: attempts 1 to 5 each return 401
  `INVALID_PIN` [26] to [30]; attempt 6 returns 423 `PIN_LOCKED` [31]. The
  fifth wrong attempt itself still says `INVALID_PIN`; do not wait for a
  `PIN_LOCKED` on the fifth.
- Failed early checks (locked, not enrolled) do not rotate tokens, so keep your
  current refresh token after those errors.
- `PIN_LOCKED` blocks biometrics because the PIN lock is one account-wide
  state shared with `/auth/pin-login` and `/auth/pin/verify`.
- Kill-switch order: validation runs before the switch check, so a malformed
  body still gets 422 even when biometrics are disabled. Every well-formed
  call gets 503 `BIOMETRIC_DISABLED` [43] to [48].

## Field-nesting traps (summary)

| Trap | Detail |
|---|---|
| `/unlock` tokens | `data.tokens.{access_token,refresh_token,expires_in}` plus `data.pin_set`, same as `/auth/pin-login` |
| `/verify` token | `data.pin_token`, `data.expires_in` (300), same as `/auth/pin/verify` |
| `/enroll` and `DELETE` | `data.enabled` boolean only (`true` / `false`) |
| Challenge | `data.nonce`, `data.expires_in` (60) |
| `/auth/me` | biometric fields are top-level inside `data`, not nested; `biometric_device_id` is `null` (present, not absent) when not enrolled |
| `error.details` | `null` for biometric errors, a list for 422, an object for 429 |
| Two challenge routes | bearer `/challenge` (enroll, pay) vs public `/unlock/challenge` (unlock) |
| Unlock auth | `/unlock` and `/unlock/challenge` take NO bearer; the identity is the refresh token in the body |

## State machine (what the app does)

Per spec section 4.4. "Keypad" is the always-present PIN fallback.

| State / cause | App behaviour |
|---|---|
| Not enrolled, `biometric_available` true | offer to turn on after a successful PIN login or in Settings |
| Enrolled on this phone (`biometric_device_id` equals local id) | on the lock screen auto-prompt biometrics, keypad visible at all times |
| `biometric_enabled` true but a different `biometric_device_id` | treat as not enrolled; delete any local key; offer enroll (this REPLACES the other phone) |
| User cancels the prompt | keypad; send nothing |
| OS biometric lockout | keypad; hide the biometric button until next launch; note "{method} is locked on this phone. Use your PIN." |
| Key invalidated by the OS (new face/finger added) | delete key, keypad, re-offer enroll after PIN |
| Network error / timeout / 5xx / 429 | stay put, inline retry, keypad usable |
| `CHALLENGE_EXPIRED` | refetch challenge, re-prompt once |
| `BIOMETRIC_INVALID_SIGNATURE`, `BIOMETRIC_NOT_ENROLLED` | delete local key quietly, keypad |
| `BIOMETRIC_DISABLED` (or `biometric_available: false`) | hide biometric UI, keypad |
| `PIN_LOCKED` | existing locked state and countdown |
| Dead-session codes (`INVALID_TOKEN`, etc.) | existing dead-session card; delete local key |
| Payment: any biometric failure | PIN sheet keypad; transient errors get inline retry |

Polling: none. Every call is request/response; nonces last 60 seconds, so do
not fetch a challenge until the biometric prompt is about to show.

## UX consequences the FE must surface

1. **Auto-prompt with keypad always visible.** Never hide the PIN keypad behind
   biometrics. Biometric failure of any kind falls back to the keypad.
2. **One phone per account.** Enrolling a second phone silently REPLACES the
   first [21], [22]. The first phone's next unlock gets 404
   `BIOMETRIC_NOT_ENROLLED` [24]. The app on the old phone must quietly drop its
   key and show the keypad, with no scary error. In the enroll sheet say that
   turning this on will turn it off on any other phone.
3. **Security alert.** A successful enroll triggers a push (always) and an
   email (only if the user's email is verified): "Biometric sign in turned on"
   / "{method} was turned on for your Timpbills account on {device}. If this
   wasn't you, change your PIN now." It cannot be muted in notification
   preferences. Mention in the enroll success state that an alert is sent.
   (NOT verified live: delivery of the push/email; copy is from
   `app/services/notification_service.py`.)
4. **Key revoked automatically.** The server deletes the biometric key on: PIN
   set or change, password reset or change, phone number change (including an
   admin edit), logout, refresh or pin-login replay, and account deletion. After
   any of these, `/auth/me` shows `biometric_enabled: false` and the phone's next
   unlock returns 404 `BIOMETRIC_NOT_ENROLLED`. After logout or a PIN/password
   change, re-offer enrollment (the user must enroll again with their PIN).
   Tell the user in the PIN/password change success state that biometrics must
   be turned on again. (Live-verified: enroll, replace, DELETE. The other
   revocation triggers are covered by backend tests, not by this live run.)
5. **PIN lock beats biometrics.** A locked PIN blocks unlock and pay even with a
   valid signature [33], [35]. Show the existing locked countdown.
6. **Shared rate bucket.** `/auth/pin-login`, `/auth/biometric/unlock` and
   `/auth/biometric/unlock/challenge` share ONE bucket of 10 requests per
   minute per user. Verified live: after 10 unlock-challenge calls the next
   unlock-challenge [40] AND a `/auth/pin-login` call [41] both returned 429.
   Do not auto-retry in a loop: one auto-prompt = one challenge + one unlock.
7. **Kill switch.** When `biometric_available` is false (or any call returns
   503), hide the toggle, the button and the auto-prompt.
8. **Never auto-logout on a biometric error.** Biometric codes only affect the
   local key and the keypad; they never end the session.

## Verification table

| Behaviour | Status | Source |
|---|---|---|
| `/auth/me` biometric fields before and after enroll, after second device, after revoke, kill switch off | verified-live | [01], [04], [22], [37], [42] |
| Challenge (enroll, pay, unlock) shape | verified-live | [02], [07], [05] |
| Enroll success, signature verified against canonicalised key | verified-live | [03] |
| Unlock success, `data.tokens` + `data.pin_set` shape, token rotation | verified-live | [06] |
| Verify success, `pin_token` + `expires_in` 300 | verified-live | [08] |
| Using that `pin_token` as `X-Pin-Token` on a money endpoint | not exercised live; same minter as `/auth/pin/verify` (code + backend test) | n/a |
| DELETE `{enabled: false}` | verified-live | [36] |
| `CHALLENGE_EXPIRED` via nonce reuse | verified-live | [09] |
| `CHALLENGE_EXPIRED` via the 60 s TTL elapsing | not exercised live (needs a 60 s wait); same code path as reuse (key missing) | backend test |
| `BIOMETRIC_INVALID_SIGNATURE` on verify and unlock | verified-live | [11], [13] |
| `BIOMETRIC_NOT_ENROLLED` (other phone, after revoke) | verified-live | [24], [39] |
| `INVALID_PIN`, `PIN_LOCKED` at enroll, unlock, verify | verified-live | [15], [26] to [35] |
| `INVALID_TOKEN` on unlock/challenge | verified-live | [16] |
| 422 bad `device_id`, 422 `purpose: unlock` on bearer route, 401 no bearer | verified-live | [17], [18], [19] |
| 429 shape and shared pin-login bucket | verified-live | [40], [41] |
| `BIOMETRIC_DISABLED` on all six endpoints | verified-live (server restarted with `AUTH_BIOMETRIC_ENABLED=false`) | [43] to [48] |
| `/unlock/challenge` and `/unlock` error shapes for `TOKEN_REVOKED`, `ACCOUNT_DISABLED`, `PIN_NOT_SET`, `USER_NOT_FOUND` | not exercised live; shapes from shared auth error map | `app/api/v1/endpoints/auth.py` |
| Key revocation on PIN/password change, phone change, logout, replay, account deletion | not exercised live; backend tests only | `tests/services/test_biometric_revocation.py` |
| Security alert push and email actually delivered, and the copy | not exercised live (needs Celery worker + FCM/Resend); copy from code | `app/services/notification_service.py` |
| Real device behaviour (Secure Enclave / Keystore key creation, DER signature format from native APIs) | not exercised; the sim uses `cryptography`. Native signatures must be ECDSA-SHA256 DER | n/a |
