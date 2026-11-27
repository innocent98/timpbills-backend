# FE Integration Guide: Sign in with Face ID or fingerprint, no phone number or password (2026-11-27)

How the mobile app lets a user who turned on biometrics sign in with Face ID or a
fingerprint alone, even after the session expired or after they signed out.

> Every request body, response body, status code and error string below was
> CAPTURED LIVE against the running API (uvicorn, real Postgres 15 and Redis 7,
> `AUTH_BIOMETRIC_ENABLED=true`, `AUTH_BIOMETRIC_LOGIN_ENABLED=true`,
> `FORCE_FAKE_PROVIDERS=true`) on 2026-11-27 by
> `scripts/capture_biometric_login.py`. The script plays the phone: it holds a real
> P-256 key and signs exactly as the app does. The raw captures are committed under
> `docs/fe-integration-captures/biometric-login/` and cited as `[NN]` (the file
> number). Placeholders in the captures: tokens are trimmed to 12 chars plus `...`;
> the phone is `+2340000000000`, the email `user@example.com`, the name
> `Test User`, the user id all zeros, the PIN `0000`. Device ids
> (`bio_capture_device_a_0001`) are fake. Nonces, signatures, public keys, key ids
> and request ids are real but single use or throwaway.
>
> What was NOT captured live is labelled inline and in the verification table at
> the end. Some error rows were reached by setting state directly in Postgres or
> Redis (the capture file has a `_how` field saying so, and the text below repeats it).

Spec: `docs/specs/2026-11-27-biometric-passwordless-login.md` in the `timp` workspace.
Builds on `docs/fe-integration-guide-biometric.md` (enroll, unlock, pay), which still applies.

## What the feature is (FE terms)

A user who turned on Face ID or fingerprint can open the app, tap
**Sign in with Face ID**, and land on home. No phone number, no password.

- It works when the session has expired (30 day refresh token gone) and after a
  deliberate **Sign out**. The key stays on the phone and on the server.
- It needs the phone to know two server-issued things: the `key_id` (returned by
  enroll, unlock and the status call) and its own `device_id`. The app never sends
  a phone number or user id.
- It is **not** the warm path. `POST /auth/biometric/unlock` (live refresh token,
  PIN lock screen) is unchanged. The new pair is `login/challenge` + `login`.
- It issues a brand-new session, the same `LoginResponse` that `/auth/login` returns,
  with one extra field, `key_id`.
- It does **not** mint a `pin_token`. The first payment after a biometric sign in
  needs the PIN once (see "First payment needs the PIN").
- A new phone always needs phone number + password first; the user then turns
  biometrics on again on that phone.
- Everything is behind a kill switch (`AUTH_BIOMETRIC_LOGIN_ENABLED`, default off).
  The app learns whether it is on from `GET /auth/me` field `biometric_login_available`.

## Signing requirements (what the phone signs)

| Step | Signed bytes (UTF-8, ECDSA P-256 over SHA-256, DER, base64) |
|---|---|
| Enroll (unchanged, v1) | `timpbills-bio-v1|enroll|{nonce}|{user_id}|{device_id}` |
| Pay (unchanged, v1) | `timpbills-bio-v1|pay|{nonce}|{user_id}|{device_id}` |
| Unlock (unchanged, v1) | `timpbills-bio-v1|unlock|{nonce}|{user_id}|{device_id}` |
| **Login (new, v2)** | `timpbills-bio-v2|login|{nonce}|{key_id}|{device_id}` |

**Trap: sign `key_id` exactly as the server returned it.** It is a lowercase,
hyphenated UUID string. The server rebuilds the message from its own stored copy,
so a signature made over an uppercase or reformatted `key_id` is simply a bad
signature (401 `BIOMETRIC_INVALID_SIGNATURE`, capture [39]). Do not call
`toUpperCase()`, do not strip hyphens, do not re-serialise a `UUID` object.

The v2 login message contains no user id: the phone does not need to know it. A v1
signature (even a perfectly valid unlock signature) is rejected on login ([37]), and a
login signature cannot satisfy `/unlock` or `/verify`.

## Endpoint 1: learn the key_id

`key_id` is a new random value on every enroll, so the app stores whatever the server
last returned. Three places return it:

### POST /auth/biometric/enroll (bearer, existing endpoint, response now has `key_id`)

Request (`pin` shown as the placeholder `0000`, public key and signature are real throwaways):

```json
{"device_id": "bio_capture_device_a_0001", "public_key": "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEQpt0bcxi5Js3m6M3s0Rph/BhJowIBRQKwLi06dTHFyLK3KB8F/LWEHRo3lbUc2Xf54FRjnMJEJzRYYebiQnyog==", "platform": "ios", "biometric_type": "face_id", "pin": "0000", "nonce": "DTC7wy-cO5a7WCKelGoA1RIJOWNRqItEj7vAOvS7lXY", "signature": "MEUCIQCb521vAPkyvibfK8Oao2OskuUlBTocPk9TVSqQrRim2QIgEH83yeNbjz9Nv/Ey6gGZcLjVlq0IsGZB6b1zh6FTrrU="}
```

200, capture [04]:

```json
{"success": true, "data": {"enabled": true, "key_id": "f2edf23e-37f7-4001-8022-e4cf06034cd6"}, "error": null, "request_id": "4200a0a08eb148a796d6adba445768a4"}
```

Enrolling again (same phone or another phone) returns a NEW `key_id`; the old one
stops working immediately (404 `BIOMETRIC_NOT_ENROLLED` on challenge, captures [71] and [74]).

### POST /auth/biometric/unlock (existing endpoint, response now has `key_id`)

200, capture [09]:

```json
{"success": true, "data": {"tokens": {"access_token": "eyJhbGciOiJI...", "refresh_token": "eyJhbGciOiJI...", "expires_in": 604800}, "pin_set": true, "key_id": "f2edf23e-37f7-4001-8022-e4cf06034cd6"}, "error": null, "request_id": "84b9f4e22c9b4d8eac0f95df1496a578"}
```

Phones enrolled before this feature learn their `key_id` here or from the status call below.

### GET /auth/biometric?device_id={device_id} (bearer, new)

Use after an app upgrade and after every password sign in: if this device holds the
user's key it returns `key_id`; otherwise `key_id` is `null` and the app must wipe its
local key.

Capture [05], this phone holds the key:

```json
{"success": true, "data": {"enabled": true, "key_id": "f2edf23e-37f7-4001-8022-e4cf06034cd6"}, "error": null, "request_id": "d80f4828b9404386b9786d31aa02bf6d"}
```

Capture [06], a different device id (the account has a key, but it belongs to another phone):

```json
{"success": true, "data": {"enabled": true, "key_id": null}, "error": null, "request_id": "2b90c51c11f44f33a757666a5a2da933"}
```

**Nesting trap:** `enabled` means "the account has a key somewhere", not "this phone
holds it". Only `key_id !== null` means this phone can sign in. After a password sign in,
`enabled: true` with `key_id: null` means wipe the local key.

### GET /auth/me (bearer, new field)

Capture [02] (before enroll) and [07] (after enroll). The new field is
`biometric_login_available`, true only when both server flags are on:

```json
{"success": true, "data": {"user_id": "00000000-0000-0000-0000-000000000000", "email": "user@example.com", "phone": "+2340000000000", "full_name": "Test User", "email_verified": true, "phone_verified": true, "pin_set": true, "kyc_level": 1, "date_of_birth": null, "gender": null, "address": null, "avatar_url": null, "biometric_available": true, "biometric_enabled": true, "biometric_device_id": "bio_capture_device_a_0001", "biometric_login_available": true}, "error": null, "request_id": "914787c3c801452eab17299b29b9c248"}
```

Cache `biometric_login_available` at the last live session. The login button is shown only
when it was true, the phone has a key and a `key_id`, and the local key is still valid.

## Endpoint 2: POST /auth/biometric/login/challenge (public, no bearer)

Rate limit: 10 per minute shared with `/login`, per verified user, plus 30 per minute per IP.

Request, capture [11]:

```json
{"key_id": "f2edf23e-37f7-4001-8022-e4cf06034cd6", "device_id": "bio_capture_device_a_0001"}
```

200:

```json
{"success": true, "data": {"nonce": "6JUD41UieI8RjUGUM4nyvNiOKJKht35DNOXFJH1lX7I", "expires_in": 60}, "error": null, "request_id": "22186a6517ea4bfe8c4922b6ee35199a"}
```

`nonce` lives 60 seconds and works once. Sign the v2 message with it, behind a biometric prompt.

## Endpoint 3: POST /auth/biometric/login (public, no bearer)

Request, capture [12] (`biometric_type` is `face_id`, `touch_id`, `fingerprint` or `face`;
it only feeds the alert wording):

```json
{"key_id": "f2edf23e-37f7-4001-8022-e4cf06034cd6", "device_id": "bio_capture_device_a_0001", "nonce": "6JUD41UieI8RjUGUM4nyvNiOKJKht35DNOXFJH1lX7I", "signature": "MEYCIQCuV+Ogb9zHaasP5xklmRst+mV+KUcX8r2lQ/kvyLsqfAIhAOyRLGiv9xzp4f38vKnxpJng3eSEbbhdg6NV4u0rNsO2", "biometric_type": "face_id"}
```

200, capture [12]. This is the whole `LoginResponse` plus `key_id`:

```json
{"success": true, "data": {"next_action": "tokens_issued", "pin_set": true, "email": "user@example.com", "tokens": {"access_token": "eyJhbGciOiJI...", "refresh_token": "eyJhbGciOiJI...", "expires_in": 604800}, "pin_setup_token": null, "phone_otp_sent": null, "email_otp_sent": null, "key_id": "f2edf23e-37f7-4001-8022-e4cf06034cd6"}, "error": null, "request_id": "c525a453c8364d04a6f605c24a46ea08"}
```

What the app does on `next_action: "tokens_issued"`: persist tokens exactly like password login
(`LoginController` path, `unlock: true`), clear the session-ended reason, go home. No PIN prompt at sign in.

### Nesting traps: login vs unlock vs password login

| Endpoint | `next_action` | `tokens` | `key_id` | `pin_set` |
|---|---|---|---|---|
| `POST /auth/biometric/login` | yes | `data.tokens.*` (or `null`) | `data.key_id` (or `null`) | yes |
| `POST /auth/login` (capture [01]) | yes | `data.tokens.*` (or `null`) | absent | yes |
| `POST /auth/biometric/unlock` (capture [09]) | **absent** | `data.tokens.*` | `data.key_id` | yes |

Do not parse the login response with the `/unlock` model (`PinLoginResponse`: `tokens`, `pin_set`, `key_id`
and nothing else) or the other way round. Login has `next_action`; unlock does not.

### Gate routing: `tokens` is null and `key_id` is null

Biometric login applies the same gates as password login (email verified, phone verified, PIN set), in
that order. If a gate is not met, **no session is issued**: the response is 200 with `tokens: null`,
`key_id: null` and a different `next_action`, and the app routes exactly as it does after a password sign in.

Captured with the email gate (the user's `email_verified` was set to false in Postgres for the capture,
the email OTP goes to a fake provider). Capture [62], biometric login:

```json
{"success": true, "data": {"next_action": "email_verification_required", "pin_set": true, "email": "user@example.com", "tokens": null, "pin_setup_token": null, "phone_otp_sent": null, "email_otp_sent": true, "key_id": null}, "error": null, "request_id": "7f6e707bdde8419da7f580dcac52c5fe"}
```

Capture [63], the same account through `/auth/login`, for comparison (identical routing, no `key_id` field):

```json
{"success": true, "data": {"next_action": "email_verification_required", "pin_set": true, "email": "user@example.com", "tokens": null, "pin_setup_token": null, "phone_otp_sent": null, "email_otp_sent": false}, "error": null, "request_id": "1509d871bdc8473893c03afc4117e42b"}
```

The other two gate values, `phone_verification_required` and `pin_setup_required`, were NOT captured live
(shape comes from the `LoginResponse` schema, `app/schemas/auth.py`, and the shared `login_gates` code path).
They carry `phone_otp_sent` / `pin_setup_token` respectively, as on password login.

Do not treat a 200 as "signed in". Check `next_action === "tokens_issued"` and `tokens != null`.

## Sign out keeps the key

With the login flag on, `POST /auth/logout` no longer deletes the biometric key (it returns 204 with no body):

Capture [10], logout:

```
HTTP 204, empty body
```

Then challenge [21] and login [22] succeed again with the same `key_id`. The dead access token returns
401 `TOKEN_REVOKED` (capture [20]):

```json
{"success": false, "data": null, "error": {"code": "TOKEN_REVOKED", "message": "Token has been revoked", "details": null}, "request_id": "3617cc62c7424d88a39294682379a971"}
```

With the login flag **off**, logout still deletes the key (unchanged behaviour). Capture [97], the status
call after a flag-off logout:

```json
{"success": true, "data": {"enabled": false, "key_id": null}, "error": null, "request_id": "a62b116b512845c1a92a2169d8a66bd5"}
```

So the app must only keep its local key across sign out when the cached `/me` said
`biometric_login_available: true`. Capture [93] shows `/me` with the login flag off:
`biometric_available: true`, `biometric_login_available: false`.

## First payment needs the PIN

The device key cannot tell the owner from someone else whose face or finger is saved on the phone, so
the first money operation after a biometric sign in must use the PIN. After one correct PIN, biometric
pay works as before.

1. Biometric pay challenge (bearer = the new access token, `POST /auth/biometric/challenge`, purpose `pay`), then `POST /auth/biometric/verify`.
   Capture [15]: 403.

```json
{"success": false, "data": null, "error": {"code": "PIN_REQUIRED", "message": "Enter your PIN to approve your first payment after signing in", "details": null}, "request_id": "de67ba54bd494c3598fcbf93bd220037"}
```

2. The app shows the PIN sheet and calls `POST /auth/pin/verify`. Capture [16]:

```json
{"success": true, "data": {"pin_token": "eyJhbGciOiJI...", "expires_in": 300}, "error": null, "request_id": "44853b8e2e994d5b95088be17bd2f882"}
```

3. A new pay challenge and `POST /auth/biometric/verify` now succeed. Capture [18]:

```json
{"success": true, "data": {"pin_token": "eyJhbGciOiJI...", "expires_in": 300}, "error": null, "request_id": "e646f8dfdd684e9b85c313c7737c1048"}
```

The block lasts up to 30 days or until the first successful `/auth/pin/verify` or `/auth/pin-login`.
Only `/auth/biometric/verify` returns `PIN_REQUIRED`; PIN and `X-Pin-Token` flows are unaffected.
Only a PIN check clears it: a second biometric sign in sets it again. Bad login signatures never count
against the PIN (capture [40]: PIN still verifies after three bad signatures).

## Errors the app must handle

All errors use the envelope `{"success": false, "data": null, "error": {"code","message","details"}, "request_id"}`.

### Challenge (`POST /auth/biometric/login/challenge`)

| Status | `error.code` | Capture | `message` (verbatim) | App does |
|---|---|---|---|---|
| 404 | `BIOMETRIC_NOT_ENROLLED` | [23] unknown `key_id`; [24] right `key_id`, wrong `device_id`; [71] old `key_id` after re-enrol; [74] first phone after another phone enrolled; [88] after "This was not me"; [64] 30 day inactivity | `Biometrics are not enrolled for this account` | Wipe local key and `key_id`. Show "Biometric sign in is off on this phone. Sign in with your password to turn it on again." and the password form. |
| 403 | `ACCOUNT_DISABLED` | [60] | `Account is disabled` | Show the account-disabled message; wipe local key. |
| 423 | `PIN_LOCKED` | [59] | `PIN is locked due to too many attempts` | "Too many attempts. Try again in 30 minutes or sign in with your password." Keep the key. |
| 423 | `BIOMETRIC_PAUSED` | [51] | `Biometric sign in is paused for a short while` | "Biometric sign in is paused for a short while. Sign in with your password or try again later." Keep the key. |
| 429 | `RATE_LIMITED` | [68] | `Too many requests. Please wait a moment and try again.` | Show retry text using `details.retry_after_seconds`. Keep the key. |
| 422 | `VALIDATION_ERROR` | [25] `key_id` not a UUID; [26] `device_id` too short | `Validation failed` | Treat as an app bug; show the password form. |
| 503 | `BIOMETRIC_LOGIN_DISABLED` | [94] | `Biometric sign in is temporarily disabled` | Hide the button for this launch, show the password form. Keep the local key. |
| 503 | `BIOMETRIC_DISABLED` | [99] | `Biometric authentication is temporarily disabled` | Same as above. |

Verbatim 404, capture [23]:

```json
{"success": false, "data": null, "error": {"code": "BIOMETRIC_NOT_ENROLLED", "message": "Biometrics are not enrolled for this account", "details": null}, "request_id": "346c3cddb7424243bbdda8a5d67bb72a"}
```

Verbatim 423 `BIOMETRIC_PAUSED`, capture [51]:

```json
{"success": false, "data": null, "error": {"code": "BIOMETRIC_PAUSED", "message": "Biometric sign in is paused for a short while", "details": null}, "request_id": "3f07784399b64890acc0c16879d78727"}
```

Verbatim 423 `PIN_LOCKED`, capture [59]:

```json
{"success": false, "data": null, "error": {"code": "PIN_LOCKED", "message": "PIN is locked due to too many attempts", "details": null}, "request_id": "2198a278055441ca91d079caa113c595"}
```

Verbatim 403, capture [60]:

```json
{"success": false, "data": null, "error": {"code": "ACCOUNT_DISABLED", "message": "Account is disabled", "details": null}, "request_id": "5da6ddc23d1149d3b61cca5d7052cd95"}
```

Verbatim 429, capture [68] (the response also carries the header `Retry-After: 60`):

```json
{"success": false, "data": null, "error": {"code": "RATE_LIMITED", "message": "Too many requests. Please wait a moment and try again.", "details": {"retry_after_seconds": 60}}, "request_id": "34def37bd3be4a9486b861cfccae0932"}
```

Verbatim 422, capture [25]:

```json
{"success": false, "data": null, "error": {"code": "VALIDATION_ERROR", "message": "Validation failed", "details": [{"type": "uuid_parsing", "loc": ["body", "BiometricLoginChallengeRequest", "key_id"], "msg": "Input should be a valid UUID, invalid character: found `n` at 0", "input": "not-a-uuid", "ctx": {"error": "invalid character: found `n` at 0"}}, {"type": "uuid_parsing", "loc": ["body", "BiometricLoginRequest", "key_id"], "msg": "Input should be a valid UUID, invalid character: found `n` at 0", "input": "not-a-uuid", "ctx": {"error": "invalid character: found `n` at 0"}}, {"type": "missing", "loc": ["body", "BiometricLoginRequest", "nonce"], "msg": "Field required", "input": {"key_id": "not-a-uuid", "device_id": "bio_capture_device_a_0001"}}, {"type": "missing", "loc": ["body", "BiometricLoginRequest", "signature"], "msg": "Field required", "input": {"key_id": "not-a-uuid", "device_id": "bio_capture_device_a_0001"}}, {"type": "missing", "loc": ["body", "BiometricLoginRequest", "biometric_type"], "msg": "Field required", "input": {"key_id": "not-a-uuid", "device_id": "bio_capture_device_a_0001"}}, {"type": "uuid_parsing", "loc": ["body", "key_id"], "msg": "Input should be a valid UUID, invalid character: found `n` at 0", "input": "not-a-uuid", "ctx": {"error": "invalid character: found `n` at 0"}}]}, "request_id": "53cc3dbbc1c34c829ec6b76885ddd189"}
```

**Validation trap:** the 422 `details` array is noisy. Because the rate-limit dependency on both routes accepts either request model, `details` lists errors for both models (`BiometricLoginChallengeRequest`
and `BiometricLoginRequest`), including `missing` entries for fields (`nonce`, `signature`, `biometric_type`)
that the challenge call does not take. Do not parse `details`; branch on `error.code === "VALIDATION_ERROR"`
and treat it as a bug. The `/login` route's own 422 is cleaner, capture [27]:

```json
{"success": false, "data": null, "error": {"code": "VALIDATION_ERROR", "message": "Validation failed", "details": [{"type": "missing", "loc": ["body", "signature"], "msg": "Field required", "input": {"key_id": "f2edf23e-37f7-4001-8022-e4cf06034cd6", "device_id": "bio_capture_device_a_0001", "nonce": "x", "biometric_type": "face_id"}}]}, "request_id": "df75e10fa1f542759f6fd084704ab332"}
```

Verbatim 503, captures [94] and [99]:

```json
{"success": false, "data": null, "error": {"code": "BIOMETRIC_LOGIN_DISABLED", "message": "Biometric sign in is temporarily disabled", "details": null}, "request_id": "c2486705214d4ad39a27f7fba5ce3649"}
```

```json
{"success": false, "data": null, "error": {"code": "BIOMETRIC_DISABLED", "message": "Biometric authentication is temporarily disabled", "details": null}, "request_id": "c3720725008443788143d987d4b11a86"}
```

How the state was reached for these rows: [23], [24], [25], [26], [51], [59 (five real wrong PINs on `/auth/pin/verify`)],
[68 (ten real challenge calls, the eleventh is the capture)], [71], [74] are plain live calls. [60] sets
`users.is_active = false` in Postgres. [64] sets `biometric_keys.enrolled_at` to 31 days ago in Postgres (the 30 day timer was not
waited out). [94] and [99] restart the server with the flag off.

### Login (`POST /auth/biometric/login`)

| Status | `error.code` | Capture | `message` (verbatim) | App does |
|---|---|---|---|---|
| 410 | `CHALLENGE_EXPIRED` | [30] nonce used twice; [31] nonce nobody issued; [33] a `pay` nonce used for login | `Biometric challenge expired or already used` | Get a new challenge and prompt once more **on the user's next tap**. Never loop automatically. |
| 401 | `BIOMETRIC_INVALID_SIGNATURE` | [35] other key; [37] v1 message; [39] uppercase `key_id` | `Biometric verification failed` | "We could not confirm it is you. Try again or sign in with your password." Keep the key. This is a public path, so the interceptor must not try a token refresh. |
| 423 | `BIOMETRIC_PAUSED` | [53] | `Biometric sign in is paused for a short while` | As above. |
| 404 | `BIOMETRIC_NOT_ENROLLED` | same causes as challenge | `Biometrics are not enrolled for this account` | As above. |
| 403 / 423 `PIN_LOCKED` / 429 / 422 / 503 | as for the challenge | [95], [100] for the 503s | as above | as above |

Verbatim 410, capture [30]:

```json
{"success": false, "data": null, "error": {"code": "CHALLENGE_EXPIRED", "message": "Biometric challenge expired or already used", "details": null}, "request_id": "5a2c43034b4b4c2ea68c78ff4fd7aac8"}
```

Verbatim 401, capture [35]:

```json
{"success": false, "data": null, "error": {"code": "BIOMETRIC_INVALID_SIGNATURE", "message": "Biometric verification failed", "details": null}, "request_id": "6dd519c85b174805836bef65898c57d8"}
```

Verbatim 423 on login with a nonce that was minted before the pause, capture [53] (reached by setting the
pause key `bio_login_paused:{key_id}` directly in Redis after the challenge call):

```json
{"success": false, "data": null, "error": {"code": "BIOMETRIC_PAUSED", "message": "Biometric sign in is paused for a short while", "details": null}, "request_id": "348888d175ae430f80be818d9e63c844"}
```

Verbatim 503s on login, captures [95] (login flag off) and [100] (biometric off entirely):

```json
{"success": false, "data": null, "error": {"code": "BIOMETRIC_LOGIN_DISABLED", "message": "Biometric sign in is temporarily disabled", "details": null}, "request_id": "a9ef74d7f97741fc842036873262125d"}
```

```json
{"success": false, "data": null, "error": {"code": "BIOMETRIC_DISABLED", "message": "Biometric authentication is temporarily disabled", "details": null}, "request_id": "b897047acf004135acdd538ed3997756"}
```

### The pause (5 bad signatures)

Five bad signatures on one key within 30 minutes pause that key for 30 minutes. Captures [41] to [50]: the
fifth bad signature itself still returns **401** `BIOMETRIC_INVALID_SIGNATURE` ([50]); the next call, challenge or
login, returns 423 `BIOMETRIC_PAUSED` ([51]). The pause is never a revoke: the key is kept, and after 30
minutes biometric sign in works again (the 30 minute expiry was NOT waited out live). Real users' failed Face
ID attempts never reach the server, so server side failures mean an attacker or a client bug; there is no user
alert for it. The shared 10 per minute bucket means five challenge plus five login calls in one minute would
429 first; the capture script cleared the limiter buckets halfway (noted in the `_how` field of [41]).

## "This was not me" (alert email link)

Every successful biometric sign in queues a `security` alert: a push to the phone that signed in, and an
email if the address is verified. The email carries a button **This was not me** that opens a marketing site
page (`{MARKETING_BASE_URL}/not-me#t=<token>`, the token travels in the URL fragment). The page calls this
endpoint on a button press, never on page load. The mobile app does not call it.

### POST /auth/biometric/not-me (public, no bearer, 5 per minute per IP, not behind the biometric flags)

Request `{"token": "<jwt from the link>"}`. 200, capture [84]:

```json
{"success": true, "data": {"message": "Done. We signed you out everywhere and turned off biometric sign in. Reset your password from the app to get back in."}, "error": null, "request_id": "c33375a8932a472589203c35555ec240"}
```

Effects, all verified live in the captures after it: the biometric key is deleted ([88] the challenge now returns 404),
every session is signed out (the old access token returns 401 `TOKEN_REVOKED` [86], the old refresh token returns 401
`INVALID_TOKEN` [87]), the password still works ([89]) and `/auth/me` then shows `biometric_enabled: false` ([90]).

Capture [86]:

```json
{"success": false, "data": null, "error": {"code": "TOKEN_REVOKED", "message": "Token has been revoked", "details": null}, "request_id": "2d0772c9339c49769d41d89a42929e26"}
```

Capture [87]:

```json
{"success": false, "data": null, "error": {"code": "INVALID_TOKEN", "message": "Invalid or expired token", "details": null}, "request_id": "fbd120b1dcb6450da81a0c2a2c131103"}
```

Errors, all 410 with the same body (the endpoint reveals nothing beyond "expired"): [85] reuse of the same token,
[80] garbage, [81] an expired token, [82] a token with the wrong scope. Capture [85]:

```json
{"success": false, "data": null, "error": {"code": "NOT_ME_LINK_INVALID", "message": "This link has expired or was already used", "details": null}, "request_id": "6020f641391d493a81f498920a03de00"}
```

An empty `token` is a 422 (capture [83]). The endpoint stays reachable with biometrics switched off (capture [101] returns the same 410 for a garbage token).

Not captured live: the real link inside a delivered email. The token for [84] was minted in the capture script with
`create_bio_not_me_token` (the email goes to a fake provider); the endpoint call itself is real HTTP. The expired
token ([81]) was crafted with the same secret and an expiry in the past, not a real 7 day wait. The link format
`{MARKETING_BASE_URL}/not-me#t=<token>` comes from `app/api/v1/endpoints/biometric.py` (`_send_sign_in_alert`), not from a capture.
No token is minted for a user whose email is not verified (code, not captured).

## State machine: what the app does

| State | How the app knows | Login button | What the app does |
|---|---|---|---|
| **Not enrolled** | `/me.biometric_enabled false`, no local key | hidden | Offer enrol after PIN as today. Show the shared phone warning (below). |
| **Enrolled, signed in** | local key + `key_id`, live session | n/a | `/unlock` for warm cold starts; pay via `/verify`. |
| **Signed out, key kept** | local key + `key_id`, no session, cached `biometric_login_available` true, `hasValidKey()` true | shown: "Sign in with Face ID" (no name, nothing personal) | One tap: challenge, OS prompt, login. No auto prompt after a deliberate sign out. Auto prompt only from the dead session card button. |
| **Paused** | 423 `BIOMETRIC_PAUSED` | stays, tap shows the paused message | Password works. Try again later. Keep key. |
| **PIN locked** | 423 `PIN_LOCKED` | stays | Message, password works. Keep key. |
| **Invalidated on device** | OS says the biometric set changed (plugin `keyInvalidated`) | hidden | Quiet note: "Your fingerprints or face changed on this phone, so biometric sign in is off. Sign in with your password and you can turn it on again." After the password sign in, offer enrol again. |
| **Revoked on server** | 404 `BIOMETRIC_NOT_ENROLLED` (or status call returns `key_id: null` after password sign in) | hidden | Wipe local key and `key_id`. Show the "turned off" copy and the password form. |
| **Feature off** | 503 either code, or cached `biometric_login_available false` | hidden | No message. Password only. Keep the local key (it still works when the server flag returns). |

What revokes the key on the server (so the phone gets 404 next time; from the spec revocation matrix and backend tests, only not-me, flag-off logout, re-enrol and inactivity are captured above): password change or reset, PIN set or change,
phone change, an admin changing the user's email, logout while the login flag is off, refresh token replay,
account deletion, "This was not me", enrolling on another phone, 30 days without any biometric use, and the user's own
"Sign out and turn off Face ID sign in" or Settings toggle (`DELETE /auth/biometric`).

## UX consequences the app must surface

1. **First payment needs the PIN.** After a biometric sign in, the first `/auth/biometric/verify` returns 403
   `PIN_REQUIRED` ([15]). Open the PIN sheet, call `/auth/pin/verify`, then biometric pay works. Do not show this as an error.
2. **Alert email.** Every biometric sign in sends the user a security alert (push, plus email if verified) with a
   "This was not me" link. Tell users in the enrol offer that they will get this.
3. **30 day inactivity.** A key with no biometric unlock, login or pay for 30 days stops working: the next challenge
   returns 404 `BIOMETRIC_NOT_ENROLLED` and the server deletes the key ([64], reached by backdating the row). The user then signs
   in with phone and password once and is offered biometrics again.
4. **Pause.** Five bad signatures pause sign in for 30 minutes. Show the paused copy; the password still works.
5. **A reinstall needs the password.** The private key and the ids are wiped locally on a true fresh install, so the
   user signs in with phone + password and enrols again. The server key then replaces the old one.
6. **Shared phone warning (enrol offer and Settings toggle):** "Anyone whose face or fingerprint is saved on this phone can sign in to Timpbills. Payments still need your PIN the first time."
7. **Sign out sheet:** two choices, "Sign out" (keeps Face ID sign in) and "Sign out and turn off Face ID sign in" (call `DELETE /auth/biometric` first, then wipe locally).
8. **Never loop prompts.** Retry after a 410 only when the user taps again.
9. **"This was not me" page:** the user lands on the marketing site; there is nothing for the app to do, but the next launch will get 404 and the password form.

## Verification table

| Behaviour | Verified | Evidence |
|---|---|---|
| Enroll returns `key_id`; new value on every enroll | Live | [04], [71] |
| Status GET: this device vs another device | Live | [05], [06] |
| `/me.biometric_login_available` true with both flags | Live | [02], [07], [13] |
| `/me` with login flag off, and with biometric off | Live | [93], [98] |
| Unlock response has `key_id`, no `next_action` | Live | [09] |
| Login challenge 200, login 200 (`tokens_issued`) | Live | [11], [12] |
| Logout (flag on) keeps key; login works again | Live | [10], [21], [22] |
| Logout (flag off) deletes key | Live | [96], [97] |
| `PIN_REQUIRED`, then `/pin/verify`, then biometric pay 200 | Live | [15], [16], [18] |
| Bad signatures do not touch PIN counter | Live | [40] |
| Gate routing (email unverified): `tokens` null, `key_id` null | Live (email gate, state set in Postgres) | [62], [63] |
| Gate routing: phone verification, PIN setup | **Not captured**; shape from `LoginResponse` schema | |
| 404 unknown key, device mismatch, replaced, other phone enrolled | Live | [23], [24], [71], [74] |
| 404 after 30 day inactivity | Live via backdated DB row; the 30 day timer was **not** waited | [64], [65] |
| 403 `ACCOUNT_DISABLED` | Live via `is_active=false` in Postgres | [60] |
| 423 `PIN_LOCKED` | Live (five real wrong PINs) | [54] to [59] |
| 423 `BIOMETRIC_PAUSED` via five real bad signatures | Live | [41] to [51] |
| 423 on login with a pre-pause nonce | Live, pause key set in Redis | [53] |
| Pause expiring after 30 minutes | **Not captured** (timer) | |
| 429 with `Retry-After` | Live | [68] |
| 422 shapes | Live | [25], [26], [27], [83] |
| 410 nonce reuse, unknown, wrong purpose | Live | [30], [31], [33] |
| 401 other key, v1 message, uppercase `key_id` | Live | [35], [37], [39] |
| 503 login flag off, 503 biometric off | Live (server restarted with flag off) | [94], [95], [99], [100] |
| Not-me 200, reuse 410, garbage 410, wrong scope 410, 422 | Live (token minted in script) | [80] to [85] |
| Not-me expired token 410 | Live with a crafted past-expiry token, **not** a real 7 day wait | [81] |
| Not-me effects: old tokens dead, key gone, password still works | Live | [86], [87], [88], [89], [90] |
| Not-me with the real token from a delivered email | **Not captured** (email to fake provider; link format from code) | |
| Push and email delivery of the sign-in alert | **Not captured** (fake providers; worker not run) | |
| Real Secure Enclave or Keystore signing, biometric prompt, key invalidation on a new fingerprint | **Not captured**; needs a real device (the script uses a software P-256 key) | |
| 30 day `bio_pay_block` expiry; `/auth/pin-login` clearing the block | **Not captured** (the `/auth/pin/verify` clear is captured) | |
| Concurrency races (re-enrol or revoke during login) | **Not captured**, backend tests only | |
