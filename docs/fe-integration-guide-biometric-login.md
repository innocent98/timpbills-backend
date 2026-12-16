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
> `Test User`, the user id all zeros, the PIN `0000`. Ids and
> crypto values are **redacted at capture time**: `key_id` is a labelled placeholder
> UUID (`00000000-0000-4000-8000-00000000000a`, `...0b` and so on; the same real key
> always maps to the same placeholder), `device_id` is `PLACEHOLDER_device_id_<n>`,
> `nonce` is `PLACEHOLDER_nonce_<n>`, `signature` is `PLACEHOLDER_signature` and
> `public_key` is `PLACEHOLDER_public_key`. The placeholders will not verify against
> anything, so do not replay them; real values have the shapes described in the
> tables (a `key_id` is a lowercase hyphenated UUID, a nonce is a 43 character
> URL-safe string). Request ids are real throwaways.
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
signature (401 `BIOMETRIC_INVALID_SIGNATURE`, capture [42]). Do not call
`toUpperCase()`, do not strip hyphens, do not re-serialise a `UUID` object.

The v2 login message contains no user id: the phone does not need to know it. A v1
signature (even a perfectly valid unlock signature) is rejected on login ([40]), and a
login signature cannot satisfy `/unlock` or `/verify`.

## Endpoint 1: learn the key_id

`key_id` is a new random value on every enroll, so the app stores whatever the server
last returned. Three places return it:

### POST /auth/biometric/enroll (bearer, existing endpoint, response now has `key_id`)

Request (`pin` shown as the placeholder `0000`, public key, nonce and signature are placeholders):

```json
{"device_id": "PLACEHOLDER_device_id_1", "public_key": "PLACEHOLDER_public_key", "platform": "ios", "biometric_type": "face_id", "pin": "0000", "nonce": "PLACEHOLDER_nonce_1", "signature": "PLACEHOLDER_signature"}
```

200, capture [04]:

```json
{"success": true, "data": {"enabled": true, "key_id": "00000000-0000-4000-8000-00000000000a"}, "error": null, "request_id": "79f8293c6f634f8e8a39c8e293ccad5b"}
```

Enrolling again (same phone or another phone) returns a NEW `key_id`; the old one
stops working immediately (404 `BIOMETRIC_NOT_ENROLLED` on challenge, captures [74] and [77]).

### POST /auth/biometric/unlock (existing endpoint, response now has `key_id`)

200, capture [10]:

```json
{"success": true, "data": {"tokens": {"access_token": "eyJhbGciOiJI...", "refresh_token": "eyJhbGciOiJI...", "expires_in": 604800}, "pin_set": true, "key_id": "00000000-0000-4000-8000-00000000000a"}, "error": null, "request_id": "e636975934e1451785033ca375d42b72"}
```

Phones enrolled before this feature learn their `key_id` here or from the status call below.

### GET /auth/biometric?device_id={device_id} (bearer, new)

Use after an app upgrade and after every password sign in: if this device holds the
user's key it returns `key_id`; otherwise `key_id` is `null` and the app must wipe its
local key.

Capture [05], this phone holds the key:

```json
{"success": true, "data": {"enabled": true, "key_id": "00000000-0000-4000-8000-00000000000a"}, "error": null, "request_id": "bb357a606e994a6fbd5e872f5cba5798"}
```

Capture [06], a different device id (the account has a key, but it belongs to another phone):

```json
{"success": true, "data": {"enabled": true, "key_id": null}, "error": null, "request_id": "14f064d2234840d29511e4412f7f39fc"}
```

**Nesting trap:** `enabled` means "the account has a key somewhere", not "this phone
holds it". Only `key_id !== null` means this phone can sign in. After a password sign in,
`enabled: true` with `key_id: null` means wipe the local key.

### GET /auth/me (bearer, new field)

Capture [02] (before enroll) and [07] (after enroll). The new field is
`biometric_login_available`, true only when both server flags are on:

```json
{"success": true, "data": {"user_id": "00000000-0000-0000-0000-000000000000", "email": "user@example.com", "phone": "+2340000000000", "full_name": "Test User", "email_verified": true, "phone_verified": true, "pin_set": true, "kyc_level": 1, "date_of_birth": null, "gender": null, "address": null, "avatar_url": null, "biometric_available": true, "biometric_enabled": true, "biometric_device_id": "PLACEHOLDER_device_id_1", "biometric_login_available": true}, "error": null, "request_id": "032db18b09094fca8281dec51be2170f"}
```

Cache `biometric_login_available` at the last live session. The login button is shown only
when it was true, the phone has a key and a `key_id`, and the local key is still valid.

## Endpoint 2: POST /auth/biometric/login/challenge (public, no bearer)

Rate limit: 10 per minute shared with `/login`, per verified user, plus 30 per minute per IP.

Request, capture [12]:

```json
{"key_id": "00000000-0000-4000-8000-00000000000a", "device_id": "PLACEHOLDER_device_id_1"}
```

200:

```json
{"success": true, "data": {"nonce": "PLACEHOLDER_nonce_3", "expires_in": 60}, "error": null, "request_id": "7cc2afb7efe147b184721b85fbd95053"}
```

`nonce` lives 60 seconds and works once. Sign the v2 message with it, behind a biometric prompt.

## Endpoint 3: POST /auth/biometric/login (public, no bearer)

Request, capture [13] (`biometric_type` is `face_id`, `touch_id`, `fingerprint` or `face`;
it only feeds the alert wording):

```json
{"key_id": "00000000-0000-4000-8000-00000000000a", "device_id": "PLACEHOLDER_device_id_1", "nonce": "PLACEHOLDER_nonce_3", "signature": "PLACEHOLDER_signature", "biometric_type": "face_id"}
```

200, capture [13]. This is the whole `LoginResponse` plus `key_id`:

```json
{"success": true, "data": {"next_action": "tokens_issued", "pin_set": true, "email": "user@example.com", "tokens": {"access_token": "eyJhbGciOiJI...", "refresh_token": "eyJhbGciOiJI...", "expires_in": 604800}, "pin_setup_token": null, "phone_otp_sent": null, "email_otp_sent": null, "key_id": "00000000-0000-4000-8000-00000000000a"}, "error": null, "request_id": "7ea153e974094393802c2138fdab64d2"}
```

What the app does on `next_action: "tokens_issued"`: persist tokens exactly like password login
(`LoginController` path, `unlock: true`), clear the session-ended reason, go home. No PIN prompt at sign in.

### Nesting traps: login vs unlock vs password login

| Endpoint | `next_action` | `tokens` | `key_id` | `pin_set` |
|---|---|---|---|---|
| `POST /auth/biometric/login` | yes | `data.tokens.*` (or `null`) | `data.key_id` (or `null`) | yes |
| `POST /auth/login` (capture [01]) | yes | `data.tokens.*` (or `null`) | absent | yes |
| `POST /auth/biometric/unlock` (capture [10]) | **absent** | `data.tokens.*` | `data.key_id` | yes |

Do not parse the login response with the `/unlock` model (`PinLoginResponse`: `tokens`, `pin_set`, `key_id`
and nothing else) or the other way round. Login has `next_action`; unlock does not.

### Gate routing: `tokens` is null and `key_id` is null

Biometric login applies the same gates as password login (email verified, phone verified, PIN set), in
that order. If a gate is not met, **no session is issued**: the response is 200 with `tokens: null`,
`key_id: null` and a different `next_action`, and the app routes exactly as it does after a password sign in.

Captured with the email gate (the user's `email_verified` was set to false in Postgres for the capture,
the email OTP goes to a fake provider). Capture [65], biometric login:

```json
{"success": true, "data": {"next_action": "email_verification_required", "pin_set": true, "email": "user@example.com", "tokens": null, "pin_setup_token": null, "phone_otp_sent": null, "email_otp_sent": true, "key_id": null}, "error": null, "request_id": "ad765c7552254eb49abdf2c61c401a51"}
```

Capture [66], the same account through `/auth/login`, for comparison (identical routing, no `key_id` field):

```json
{"success": true, "data": {"next_action": "email_verification_required", "pin_set": true, "email": "user@example.com", "tokens": null, "pin_setup_token": null, "phone_otp_sent": null, "email_otp_sent": false}, "error": null, "request_id": "329d23fa70ee4f2a932ee59468323fb7"}
```

The other two gate values, `phone_verification_required` and `pin_setup_required`, were NOT captured live
(shape comes from the `LoginResponse` schema, `app/schemas/auth.py`, and the shared `login_gates` code path).
They carry `phone_otp_sent` / `pin_setup_token` respectively, as on password login.

Do not treat a 200 as "signed in". Check `next_action === "tokens_issued"` and `tokens != null`.

## Sign out keeps the key

With the login flag on, `POST /auth/logout` no longer deletes the biometric key (it returns 204 with no body):

Capture [11], logout:

```
HTTP 204, empty body
```

Then challenge [24] and login [25] succeed again with the same `key_id`. The dead access token returns
401 `TOKEN_REVOKED` (capture [23]):

```json
{"success": false, "data": null, "error": {"code": "TOKEN_REVOKED", "message": "Token has been revoked", "details": null}, "request_id": "60fc275ca36a4544b353f2d72d380342"}
```

With the login flag **off**, logout still deletes the key (unchanged behaviour). Capture [100], the status
call after a flag-off logout:

```json
{"success": true, "data": {"enabled": false, "key_id": null}, "error": null, "request_id": "91569c74d0e145cda0e684adae7a15dd"}
```

So the app must only keep its local key across sign out when the cached `/me` said
`biometric_login_available: true`. Capture [96] shows `/me` with the login flag off:
`biometric_available: true`, `biometric_login_available: false`.

## First payment needs the PIN

The device key cannot tell the owner from someone else whose face or finger is saved on the phone, so
the first money operation after a biometric sign in must use the PIN. After one correct PIN, biometric
pay works as before.

1. Biometric pay challenge (bearer = the new access token, `POST /auth/biometric/challenge`, purpose `pay`), then `POST /auth/biometric/verify`.
   Capture [16]: 403.

```json
{"success": false, "data": null, "error": {"code": "PIN_REQUIRED", "message": "Enter your PIN to approve your first payment after signing in", "details": null}, "request_id": "4a3d1a5be1d449cc91991b28e27dc978"}
```

2. The app shows the PIN sheet and calls `POST /auth/pin/verify`. Capture [18]:

```json
{"success": true, "data": {"pin_token": "eyJhbGciOiJI...", "expires_in": 300}, "error": null, "request_id": "923d70df94404e2aa523578ba3e4aa6a"}
```

3. A new pay challenge and `POST /auth/biometric/verify` now succeed. Capture [21]:

```json
{"success": true, "data": {"pin_token": "eyJhbGciOiJI...", "expires_in": 300}, "error": null, "request_id": "c7e1a249cc844a99bd9a42e57c4673a3"}
```

4. Server enforcement on money routes. Before the sign in the app held a `pin_token` (capture [08], from
   `/auth/pin/verify`). After the biometric sign in, `POST /wallet/fund` with that OLD token and the new access token
   returns 403 `PIN_REQUIRED`. Capture [17], request headers `Authorization: Bearer <new access token>`,
   `X-Pin-Token: <old token>`, `Idempotency-Key: <uuid>`, body `{"amount": "5000.00"}`:

```json
{"success": false, "data": null, "error": {"code": "PIN_REQUIRED", "message": "Enter your PIN to approve your first payment after signing in", "details": null}, "request_id": "cc8f3f32d6ce48628e5142bbafaad5ea"}
```

   Then `POST /auth/pin/verify` (capture [18], step 2) clears the block and returns a fresh `pin_token`; the same
   `/wallet/fund` call with that token succeeds. Capture [19] (fake payment provider, so the `authorization_url` is not a real checkout):

```json
{"success": true, "data": {"reference": "202611271851TMPeebe4eCNDQDV5KYY", "authorization_url": "https://checkout.paystack.com/fake/202611271851TMPeebe4eCNDQDV5KYY", "amount": "5000.00", "fee": "0.00"}, "error": null, "request_id": "108adbe24ee0433dad95950803e87ce2"}
```

   **App rule:** after a biometric sign in, drop any cached `pin_token` and treat a 403 `PIN_REQUIRED` from any money
   route as "open the PIN sheet", then retry the same call with the fresh token. A user who never signed in with
   biometrics never sees this code.

**The PIN must be typed in the same signed-in session.** The block belongs to the biometric sign-in session, not to
the user. The access and refresh tokens issued by `POST /auth/biometric/login` carry an extra claim `bsid`; refresh
(`/auth/refresh`), `/auth/pin-login` and `/auth/biometric/unlock` copy it onto the new pair, so the session keeps
its identity for as long as the app keeps rotating its refresh token. `/auth/biometric/verify` and every `X-Pin-Token`
route check the block of the bearer token's own `bsid`; `/auth/pin/verify` clears only that session's block and
`/auth/pin-login` clears only the block of the refresh token it is given. A PIN typed in ANY other session of the same
user (another phone, a password sign in) does not clear this session's block, and a `pin_token` minted in another session does not unblock
this one. Sessions that were not started by a biometric sign in (password, OTP, PIN setup) have no `bsid` and are
blocked only by the per-user block described below (gate-routed attempts, or keys left from before this change). Captures [112], [113] (PIN typed in session B, session A still gets 403 `PIN_REQUIRED`), [116]
(still blocked after `/auth/refresh`), [117] and [119] (PIN in session A, then biometric pay 200), [120] (fund 200).
The FE needs no new field: keep storing the rotated tokens, and on 403 `PIN_REQUIRED` open the PIN sheet and call
`/auth/pin/verify` with the same session's access token.

The block lasts for the whole life of the session, however often the app refreshes its tokens, until the first successful
`/auth/pin/verify`, `/auth/pin-login` or `/auth/biometric/enroll` (enrol takes the PIN too) **in that session** (changed 2026-12-02:
it used to lapse after 30 days). Live: [126] a fresh biometric session gets 403 `PIN_REQUIRED`; [128] re-enrol with the PIN in the same
session; [130] biometric pay 200 straight after, no second PIN. The PIN confirmation itself lasts 30 days: a session that has not typed
the PIN for 30 days gets one more 403 `PIN_REQUIRED`. **FE action:** nothing new. Keep handling 403 `PIN_REQUIRED` everywhere by
opening the PIN sheet; never treat it as a dead session, and do not skip the PIN sheet because the user "already typed it" earlier.
`PIN_REQUIRED` (403) comes from `/auth/biometric/verify` **and from every route that needs an `X-Pin-Token`**
(wallet funding, bill payments, and the rest). The server enforces the block on `X-Pin-Token` routes too: a
`pin_token` minted BEFORE the biometric sign in is refused with 403 `PIN_REQUIRED` until the PIN is entered again.
A garbage or expired token is still 401 `INVALID_PIN_TOKEN`, checked first.

A biometric attempt that comes back gate-routed (for example email verification required) issues no tokens, so it
sets a per-user block instead of a session one: the follow-on OTP or PIN-setup session (no `bsid`) gets 403
`PIN_REQUIRED` on its first biometric pay or `X-Pin-Token` money call until any PIN check succeeds. (Backend tests only,
not captured live.)
Only a PIN check in the same session clears it: a second biometric sign in starts a new session with a new block. Bad login signatures never count
against the PIN (capture [43]: PIN still verifies after three bad signatures).

## Errors the app must handle

All errors use the envelope `{"success": false, "data": null, "error": {"code","message","details"}, "request_id"}`.

### Challenge (`POST /auth/biometric/login/challenge`)

| Status | `error.code` | Capture | `message` (verbatim) | App does |
|---|---|---|---|---|
| 404 | `BIOMETRIC_NOT_ENROLLED` | [26] unknown `key_id`; [27] right `key_id`, wrong `device_id`; [74] old `key_id` after re-enrol; [77] first phone after another phone enrolled; [91] after "This was not me"; [67] 30 day inactivity | `Biometrics are not enrolled for this account` | Wipe local key and `key_id`. Show "Biometric sign in is off on this phone. Sign in with your password to turn it on again." and the password form. |
| 403 | `ACCOUNT_DISABLED` | [63] | `Account is disabled` | Show the account-disabled message; wipe local key. |
| 423 | `PIN_LOCKED` | [62] | `PIN is locked due to too many attempts` | "Too many attempts. Try again in 30 minutes or sign in with your password." Keep the key. |
| 423 | `BIOMETRIC_PAUSED` | [54] | `Biometric sign in is paused for a short while` | "Biometric sign in is paused for a short while. Sign in with your password or try again later." Keep the key. |
| 429 | `RATE_LIMITED` | [71] | `Too many requests. Please wait a moment and try again.` | Show retry text using `details.retry_after_seconds`. Keep the key. |
| 422 | `VALIDATION_ERROR` | [28] `key_id` not a UUID; [29] `device_id` too short | `Validation failed` | Treat as an app bug; show the password form. |
| 503 | `BIOMETRIC_LOGIN_DISABLED` | [97] | `Biometric sign in is temporarily disabled` | Hide the button for this launch, show the password form. Keep the local key. |
| 503 | `BIOMETRIC_DISABLED` | [102] | `Biometric authentication is temporarily disabled` | Same as above. |

Verbatim 404, capture [26]:

```json
{"success": false, "data": null, "error": {"code": "BIOMETRIC_NOT_ENROLLED", "message": "Biometrics are not enrolled for this account", "details": null}, "request_id": "dbd0e684b2674de9ba1008a38b0e6e43"}
```

Verbatim 423 `BIOMETRIC_PAUSED`, capture [54]:

```json
{"success": false, "data": null, "error": {"code": "BIOMETRIC_PAUSED", "message": "Biometric sign in is paused for a short while", "details": null}, "request_id": "9fbcfab369634cd8bee17df2e40bcc09"}
```

Verbatim 423 `PIN_LOCKED`, capture [62]:

```json
{"success": false, "data": null, "error": {"code": "PIN_LOCKED", "message": "PIN is locked due to too many attempts", "details": null}, "request_id": "05031b2d607344ffa04c20158239e5d8"}
```

Verbatim 403, capture [63]:

```json
{"success": false, "data": null, "error": {"code": "ACCOUNT_DISABLED", "message": "Account is disabled", "details": null}, "request_id": "3ce89fab396341149513b5f45358e759"}
```

Verbatim 429, capture [71] (the response also carries the header `Retry-After: 60`):

```json
{"success": false, "data": null, "error": {"code": "RATE_LIMITED", "message": "Too many requests. Please wait a moment and try again.", "details": {"retry_after_seconds": 60}}, "request_id": "3b6978087a5848dba8b4a1663fec4137"}
```

Verbatim 422, capture [28]:

```json
{"success": false, "data": null, "error": {"code": "VALIDATION_ERROR", "message": "Validation failed", "details": [{"type": "uuid_parsing", "loc": ["body", "key_id"], "msg": "Input should be a valid UUID, invalid character: found `n` at 0", "input": "not-a-uuid", "ctx": {"error": "invalid character: found `n` at 0"}}]}, "request_id": "fc017efdf8534962af9e16c638f926cf"}
```

**Validation note:** `details` is the standard FastAPI error list, one entry per problem and only for fields of the
route you called (the challenge call never mentions `nonce` or `signature`). Do not parse `details`; branch on
`error.code === "VALIDATION_ERROR"` and treat it as a bug. The `/login` 422 has the same shape, capture [30]:

```json
{"success": false, "data": null, "error": {"code": "VALIDATION_ERROR", "message": "Validation failed", "details": [{"type": "missing", "loc": ["body", "signature"], "msg": "Field required", "input": {"key_id": "00000000-0000-4000-8000-00000000000a", "device_id": "PLACEHOLDER_device_id_1", "nonce": "x", "biometric_type": "face_id"}}]}, "request_id": "5d42b964d7634058b0ce61436ea1b253"}
```

Verbatim 503, captures [97] and [102]:

```json
{"success": false, "data": null, "error": {"code": "BIOMETRIC_LOGIN_DISABLED", "message": "Biometric sign in is temporarily disabled", "details": null}, "request_id": "372762ef19b04f21b3356031b4b41a00"}
```

```json
{"success": false, "data": null, "error": {"code": "BIOMETRIC_DISABLED", "message": "Biometric authentication is temporarily disabled", "details": null}, "request_id": "abfed4a73c5f455e8d9f4f001e4c3a5b"}
```

How the state was reached for these rows: [26], [27], [28], [29], [54], [59 (five real wrong PINs on `/auth/pin/verify`)],
[68 (ten real challenge calls, the eleventh is the capture)], [74], [77] are plain live calls. [63] sets
`users.is_active = false` in Postgres. [67] sets `biometric_keys.enrolled_at` to 31 days ago in Postgres (the 30 day timer was not
waited out). [97] and [102] restart the server with the flag off.

### Login (`POST /auth/biometric/login`)

| Status | `error.code` | Capture | `message` (verbatim) | App does |
|---|---|---|---|---|
| 410 | `CHALLENGE_EXPIRED` | [33] nonce used twice; [34] nonce nobody issued; [36] a `pay` nonce used for login | `Biometric challenge expired or already used` | Get a new challenge and prompt once more **on the user's next tap**. Never loop automatically. |
| 401 | `BIOMETRIC_INVALID_SIGNATURE` | [38] other key; [40] v1 message; [42] uppercase `key_id` | `Biometric verification failed` | "We could not confirm it is you. Try again or sign in with your password." Keep the key. This is a public path, so the interceptor must not try a token refresh. |
| 423 | `BIOMETRIC_PAUSED` | [56] | `Biometric sign in is paused for a short while` | As above. |
| 404 | `BIOMETRIC_NOT_ENROLLED` | same causes as challenge | `Biometrics are not enrolled for this account` | As above. |
| 403 / 423 `PIN_LOCKED` / 429 / 422 / 503 | as for the challenge | [98], [103] for the 503s | as above | as above |

Verbatim 410, capture [33]:

```json
{"success": false, "data": null, "error": {"code": "CHALLENGE_EXPIRED", "message": "Biometric challenge expired or already used", "details": null}, "request_id": "f7c9390e5f2049779a6aadaecccd5c21"}
```

Verbatim 401, capture [38]:

```json
{"success": false, "data": null, "error": {"code": "BIOMETRIC_INVALID_SIGNATURE", "message": "Biometric verification failed", "details": null}, "request_id": "be026b8e4ea14905bd25c43ace70538b"}
```

Verbatim 423 on login with a nonce that was minted before the pause, capture [56] (reached by setting the
pause key `bio_login_paused:{key_id}` directly in Redis after the challenge call):

```json
{"success": false, "data": null, "error": {"code": "BIOMETRIC_PAUSED", "message": "Biometric sign in is paused for a short while", "details": null}, "request_id": "17e355613f8946298c6516560ec78aa4"}
```

Verbatim 503s on login, captures [98] (login flag off) and [103] (biometric off entirely):

```json
{"success": false, "data": null, "error": {"code": "BIOMETRIC_LOGIN_DISABLED", "message": "Biometric sign in is temporarily disabled", "details": null}, "request_id": "bcfcc400c1294e4699cb6002c83cbd96"}
```

```json
{"success": false, "data": null, "error": {"code": "BIOMETRIC_DISABLED", "message": "Biometric authentication is temporarily disabled", "details": null}, "request_id": "2bb9d3b0a76c4e0f82804b81f970d010"}
```

### The pause (5 bad signatures)

Five bad signatures on one key within 30 minutes pause that key for 30 minutes. Captures [44] to [53]: the
fifth bad signature itself still returns **401** `BIOMETRIC_INVALID_SIGNATURE` ([53]); the next call, challenge or
login, returns 423 `BIOMETRIC_PAUSED` ([54]). The pause is never a revoke: the key is kept, and after 30
minutes biometric sign in works again (the 30 minute expiry was NOT waited out live). Real users' failed Face
ID attempts never reach the server, so server side failures mean an attacker or a client bug; there is no user
alert for it. The shared 10 per minute bucket means five challenge plus five login calls in one minute would
429 first; the capture script cleared the limiter buckets halfway (noted in the `_how` field of [44]).

## "This was not me" (alert email link)

Every successful biometric sign in queues a `security` alert: a push to the phone that signed in, and an
email if the address is verified. The email carries a button **This was not me** that opens a marketing site
page (`{MARKETING_BASE_URL}/not-me#t=<token>`, the token travels in the URL fragment). The page calls this
endpoint on a button press, never on page load. The mobile app does not call it.

### POST /auth/biometric/not-me (public, no bearer, 5 per minute per IP, not behind the biometric flags)

Request `{"token": "<jwt from the link>"}`. 200, capture [87]:

```json
{"success": true, "data": {"message": "Done. We signed you out everywhere and turned off biometric sign in. We recommend resetting your password from the app."}, "error": null, "request_id": "0b94b1323d4246c99dedebf597261464"}
```

Effects, all verified live in the captures after it: the biometric key is deleted ([91] the challenge now returns 404),
every session is signed out (the old access token returns 401 `TOKEN_REVOKED` [89], the old refresh token returns 401
`INVALID_TOKEN` [90]), the password still works ([92]) and `/auth/me` then shows `biometric_enabled: false` ([93]).
A sign in straight after any "sign out everywhere" (not-me, password change or reset, PIN change) is valid at once: before
2026-12-02 a sign in in the same wall-clock second got a token that was already dead (401 `TOKEN_REVOKED` on the next call).
Live: [131] not-me 200, then [132] password sign in sent with no wait 200, and [133] `/auth/me` with that token 200.
**FE action:** none. Do not add a delay or retry loop after a revoke.

A refresh, `/auth/pin-login` or biometric unlock that is in flight while the account is signed out everywhere now fails with
the path's normal invalid-token error (401 `INVALID_TOKEN` on `/auth/refresh`, the existing `/auth/pin-login` and unlock
error) instead of returning a pair that survives the revoke. Same codes and bodies as today, so the existing "session
ended, sign in again" handling applies. (Backend tests only: the interleaving cannot be produced reliably over HTTP.)

Capture [89]:

```json
{"success": false, "data": null, "error": {"code": "TOKEN_REVOKED", "message": "Token has been revoked", "details": null}, "request_id": "47cc2857df6f4863801f173b10c4bd36"}
```

Capture [90]:

```json
{"success": false, "data": null, "error": {"code": "INVALID_TOKEN", "message": "Invalid or expired token", "details": null}, "request_id": "985847c9621c4180a6f6ff826a6157ee"}
```

Errors, all 410 with the same body (the endpoint reveals nothing beyond "expired"): [88] reuse of the same token,
[83] garbage, [84] an expired token, [85] a token with the wrong scope. Capture [88]:

```json
{"success": false, "data": null, "error": {"code": "NOT_ME_LINK_INVALID", "message": "This link has expired or was already used", "details": null}, "request_id": "ca3bdce524c64eb3a7fc67fa25bcff66"}
```

An empty `token` is a 422 (capture [86]). The endpoint stays reachable with biometrics switched off (capture [104] returns the same 410 for a garbage token).

Not captured live: the real link inside a delivered email. The token for [87] was minted in the capture script with
`create_bio_not_me_token` (the email goes to a fake provider); the endpoint call itself is real HTTP. The expired
token ([84]) was crafted with the same secret and an expiry in the past, not a real 7 day wait. The link format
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
   `PIN_REQUIRED` ([16]). Open the PIN sheet, call `/auth/pin/verify`, then biometric pay works. Do not show this as an error.
2. **Alert email.** Every biometric sign in sends the user a security alert (push, plus email if verified) with a
   "This was not me" link. Tell users in the enrol offer that they will get this.
3. **30 day inactivity.** A key with no biometric unlock, login or pay for 30 days stops working: the next challenge
   returns 404 `BIOMETRIC_NOT_ENROLLED` and the server deletes the key ([67], reached by backdating the row). The user then signs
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
| Enroll returns `key_id`; new value on every enroll | Live | [04], [74] |
| Status GET: this device vs another device | Live | [05], [06] |
| `/me.biometric_login_available` true with both flags | Live | [02], [07], [14] |
| `/me` with login flag off, and with biometric off | Live | [96], [101] |
| Unlock response has `key_id`, no `next_action` | Live | [10] |
| Login challenge 200, login 200 (`tokens_issued`) | Live | [12], [13] |
| Logout (flag on) keeps key; login works again | Live | [11], [24], [25] |
| Logout (flag off) deletes key | Live | [99], [100] |
| `PIN_REQUIRED`, then `/pin/verify`, then biometric pay 200 | Live | [16], [18], [21] |
| Old `pin_token` on `POST /wallet/fund` after a biometric sign in: 403 `PIN_REQUIRED`; after `/pin/verify` the same call 200 | Live (fake payment provider) | [17], [19] |
| PIN typed in another session (password sign in) does not clear the biometric session's block: pay 403, fund with the other session's `pin_token` 403 | Live (fake payment provider) | [110], [112], [113] |
| `bsid` survives `/auth/refresh` (still blocked after rotation); PIN in the same session clears it, pay 200, fund 200 | Live | [114], [116], [117], [119], [120] |
| `bsid` survives `/auth/pin-login` and `/auth/biometric/unlock` rotation; `/auth/pin-login` clears only its own session's block | **Not captured**; backend tests only (`tests/api/test_biometric_login_endpoints.py`) | |
| Same block on bill payment routes | **Not captured**; same dependency (`require_pin_token`), covered by a backend test on `/wallet/fund` only | |
| Capture values redacted to placeholders at write time | Done by the script; placeholders do not verify | all |
| Bad signatures do not touch PIN counter | Live | [43] |
| Gate routing (email unverified): `tokens` null, `key_id` null | Live (email gate, state set in Postgres) | [65], [66] |
| Gate routing: phone verification, PIN setup | **Not captured**; shape from `LoginResponse` schema | |
| 404 unknown key, device mismatch, replaced, other phone enrolled | Live | [26], [27], [74], [77] |
| 404 after 30 day inactivity | Live via backdated DB row; the 30 day timer was **not** waited | [67], [68] |
| 403 `ACCOUNT_DISABLED` | Live via `is_active=false` in Postgres | [63] |
| 423 `PIN_LOCKED` | Live (five real wrong PINs) | [57] to [62] |
| 423 `BIOMETRIC_PAUSED` via five real bad signatures | Live | [44] to [54] |
| 423 on login with a pre-pause nonce | Live, pause key set in Redis | [56] |
| Pause expiring after 30 minutes | **Not captured** (timer) | |
| 429 with `Retry-After` | Live | [71] |
| 422 shapes | Live | [28], [29], [30], [86] |
| 410 nonce reuse, unknown, wrong purpose | Live | [33], [34], [36] |
| 401 other key, v1 message, uppercase `key_id` | Live | [38], [40], [42] |
| 503 login flag off, 503 biometric off | Live (server restarted with flag off) | [97], [98], [102], [103] |
| Not-me 200, reuse 410, garbage 410, wrong scope 410, 422 | Live (token minted in script) | [83] to [88] |
| Not-me expired token 410 | Live with a crafted past-expiry token, **not** a real 7 day wait | [84] |
| Not-me effects: old tokens dead, key gone, password still works | Live | [89], [90], [91], [92], [93] |
| Not-me with the real token from a delivered email | **Not captured** (email to fake provider; link format from code) | |
| Push and email delivery of the sign-in alert | **Not captured** (fake providers; worker not run) | |
| Real Secure Enclave or Keystore signing, biometric prompt, key invalidation on a new fingerprint | **Not captured**; needs a real device (the script uses a software P-256 key) | |
| Block survives with no Redis key at all (fail closed, 2026-12-02) | Live | [126] |
| Enrol with the PIN lifts this session's block (2026-12-02) | Live | [128], [130] |
| 30 day PIN-confirmation expiry; `/auth/pin-login` lifting the block | **Not captured** (tests only; the `/auth/pin/verify` path is captured) | |
| Sign in straight after a not-me revoke works (2026-12-02) | Live, no wait between the calls | [131], [132], [133] |
| Same-second login after password change, reset, PIN change, admin phone change | Backend tests only (`tests/api/test_subsecond_revocation.py`) | |
| Refresh / pin-login / unlock racing a revoke fails with the existing invalid-token error | Backend tests only (`tests/services/test_rotation_revoke_race.py`); not reproducible over HTTP | |
| Concurrency races (re-enrol or revoke during login) | **Not captured**, backend tests only | |
