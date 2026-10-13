# FE Integration Guide: sessions after PIN change and password reset (2026-10-13)

Two credential changes now sign out other devices:

* `POST /auth/pin/change` - every OTHER session is revoked. **This device is
  also revoked, but the response carries a fresh token pair that the app MUST
  store immediately.**
* `POST /auth/password/reset` (forgot-password flow) - every session is
  revoked, including any the caller holds. Response shape is unchanged.

> Every body and status below was CAPTURED LIVE: uvicorn + Postgres 15 + Redis 7
> via `scripts/capture_credential_change_revocation.py` on 2026-10-13. Raw
> captures: `docs/fe-integration-captures/credential-change-revocation/`. JWTs
> trimmed to 12 chars; user id / phone / email are placeholders. The one
> non-live input: the password-reset OTP row was inserted straight into the DB
> (the real code is only delivered by SMS), then `/auth/password/reset` was
> called over real HTTP.

## UX consequences the FE must surface

1. **PIN change: replace stored tokens.** After a 200 from `/auth/pin/change`
   the access and refresh token the app used for that call are dead
   (`TOKEN_REVOKED`). Overwrite both stored tokens with `data.tokens` BEFORE
   making any other request, including the new-PIN `/auth/pin/verify`. An app
   that ignores `data.tokens` will be signed out on its next request.
2. **PIN change can take up to ~1 second**: the server waits for the next
   wall-clock second so the new pair is not issued inside the revocation
   second. Show the normal button spinner; do not time out under 5 s.
3. **Other devices get signed out silently.** Their next call gets 401
   `TOKEN_REVOKED` and their refresh gets 401 `INVALID_TOKEN`. Copy for the
   user who changes the PIN: "Your other devices will be signed out."
4. **Password reset signs out every device**, including one that is open on
   some other screen; after a successful reset send the user to the login
   screen, do not try to reuse tokens.
5. A wrong current PIN revokes nothing (capture 01 then 02).

## Endpoints

### POST /auth/pin/change (auth: bearer access token)

Request: `{"old_pin": "<current>", "new_pin": "<new>"}`

200, capture `03-pin-change-success.json`. NEW: `data.tokens`.

```json
{
  "success": true,
  "data": {
    "ok": true,
    "tokens": {
      "access_token": "eyJhbGciOiJI...",
      "refresh_token": "eyJhbGciOiJI...",
      "expires_in": 604800
    }
  },
  "error": null,
  "request_id": "ef859b6a1ec240e6a5df9abacef025bc"
}
```

Field nesting trap: tokens are at `data.tokens.*` here (same nesting as
`/auth/login`), but `/auth/refresh` returns them directly at `data.*`
(capture 05). `ok` is unchanged.

401 wrong current PIN, capture `01-error-pin-change-wrong-old-pin.json`:

```json
{"success": false, "data": null, "error": {"code": "INVALID_PIN", "message": "Invalid PIN", "details": null}, "request_id": "2ef985f7044147129b242ed80e8ae87e"}
```

### Session state after a PIN change

| Call | Result | Capture |
|---|---|---|
| This device, NEW access token, `GET /auth/me` | 200 | 04 |
| This device, NEW refresh token, `POST /auth/refresh` | 200, rotated pair at `data.*` | 05 |
| This device, OLD access token | 401 `TOKEN_REVOKED` | 06 |
| Other device, access token | 401 `TOKEN_REVOKED` | 07 |
| Other device, refresh token | 401 `INVALID_TOKEN` | 08 |

`TOKEN_REVOKED` (verbatim, capture 06):

```json
{"success": false, "data": null, "error": {"code": "TOKEN_REVOKED", "message": "Token has been revoked", "details": null}, "request_id": "2ddbf996baf945b7957e3f24cc614f84"}
```

`INVALID_TOKEN` on refresh (verbatim, capture 08):

```json
{"success": false, "data": null, "error": {"code": "INVALID_TOKEN", "message": "Invalid or expired token", "details": null}, "request_id": "68a2923055db4f9c99094f2baa50c539"}
```

### POST /auth/password/reset (no auth)

Request `{"identifier": "<phone or email>", "code": "<6 digits>", "new_password": "..."}`.
Response unchanged, capture `09-password-reset-success.json`:

```json
{"success": true, "data": {"ok": true}, "error": null, "request_id": "b5efa433c1134b5489ff9d9bbd045a56"}
```

Afterwards, previously issued tokens: `/auth/me` -> 401 `TOKEN_REVOKED` (capture
10), `/auth/refresh` -> 401 `INVALID_TOKEN` (capture 11). Log in again with the
new password; allow at least one second between the reset and the login
(a token issued in the same second as the reset is treated as revoked; real
users cannot type that fast, but automated flows can).

## Traps

* A refresh attempt with an already-revoked refresh token is handled as a
  replay and revokes ALL the user's sessions (existing behaviour, observed in
  tests, not captured live). So a stale second device that keeps retrying its
  dead refresh token can sign the first device out too. The app must clear its
  tokens and go to login on the first `INVALID_TOKEN` from `/auth/refresh`
  rather than retry.
* Old app builds that do not read `data.tokens` are signed out on the first
  request after a PIN change. Ship the app change before or with this backend.

## Verification table

| Behaviour | Status |
|---|---|
| PIN change 200 shape incl. `data.tokens` | verified-live (03) |
| New pair works for `/auth/me` and `/auth/refresh` | verified-live (04, 05) |
| Old caller access token and other device access token -> `TOKEN_REVOKED` | verified-live (06, 07) |
| Other device refresh -> 401 `INVALID_TOKEN` | verified-live (08) |
| Wrong PIN revokes nothing | verified-live (01, 02) |
| Password reset response and revoked tokens | verified-live (09-11); OTP row seeded directly in DB |
| Real SMS OTP delivery for the reset | not exercised (third-party) |
| Replay-revokes-everything trap | tests only (`tests/api/test_credential_change_revocation.py`) |
| App-side handling of `data.tokens` | not checked, mobile change required |
