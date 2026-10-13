# FE Integration Guide: sessions after PIN change and password reset (2026-10-13)

* `POST /auth/pin/change` - **request now requires `refresh_token`**. Success
  revokes EVERY session (including the one that called) and returns a fresh
  pair the app MUST store.
* `POST /auth/password/reset` - revokes every session. Request/response unchanged.

> Every body and status below was CAPTURED LIVE: uvicorn + Postgres 15 + Redis 7
> via `scripts/capture_credential_change_revocation.py` on 2026-10-13. Raw
> captures: `docs/fe-integration-captures/credential-change-revocation/`. JWTs trimmed to 12 chars;
> user id / phone / email are placeholders. Non-live input: the password-reset
> OTP row was inserted into the DB (the real code only arrives by SMS); the
> reset call itself is real HTTP.

## Contract: POST /auth/pin/change (auth: bearer access token)

Request (all three fields required):

```json
{"old_pin": "<current 4 digits>", "new_pin": "<new 4 digits>", "refresh_token": "<this device's current refresh token>"}
```

Order of checks: refresh token first (401 `INVALID_TOKEN`, nothing happens, no
PIN attempt is counted), then the shared PIN lockout, then the old PIN.
Rate limit: 10 requests/minute per user (429, standard `RATE_LIMITED` envelope).

200, capture `05-pin-change-success.json`:

```json
{"success": true, "data": {"ok": true, "tokens": {"access_token": "eyJhbGciOiJI...", "refresh_token": "eyJhbGciOiJI...", "expires_in": 604800}}, "error": null, "request_id": "f7fca51ff62d48a288a066330e922f0c"}
```

Nesting trap: tokens are at `data.tokens.*` here (like `/auth/login`); `/auth/refresh` returns them at `data.*`.

| Case | Status / code | Capture |
|---|---|---|
| `refresh_token` missing | 401 `INVALID_TOKEN` | 01 |
| `refresh_token` is an access token / garbage / revoked / another user's | 401 `INVALID_TOKEN` | 02 (access token); garbage, revoked and other user: tests only |
| Wrong `old_pin` | 401 `INVALID_PIN` | 03, 07-11 |
| 5 wrong PINs (shared counter with pin-login and `/pin/verify`) | 423 `PIN_LOCKED` for 30 min, even for the correct PIN | 12 |
| Malformed pin (not 4 digits) | 422 (unchanged) | tests only |

Verbatim errors:

```json
{"success": false, "data": null, "error": {"code": "INVALID_TOKEN", "message": "Invalid or expired token", "details": null}, "request_id": "ec3e9cb845214464bb9aba94e93d357e"}
{"success": false, "data": null, "error": {"code": "INVALID_PIN", "message": "Invalid PIN", "details": null}, "request_id": "eca54229d68545e899e46f1c71dbb94f"}
{"success": false, "data": null, "error": {"code": "PIN_LOCKED", "message": "PIN is locked due to too many attempts", "details": null}, "request_id": "356571f10c1344619867b00fae49839d"}
```

## UX consequences the FE must surface

1. **Replace both stored tokens from `data.tokens` immediately**, before any other request (including `/auth/pin/verify` with the new PIN). The pair the app used for this call is dead afterwards (capture 13 `TOKEN_REVOKED`).
2. **Every other device is signed out** (captures 14, 15). Tell the user: "Your other devices will be signed out."
3. **PIN_LOCKED (423)**: show the lockout state used for pin-login; the same counter, so wrong attempts here also lock the lock screen and payments for 30 minutes.
4. **Stale refresh token after an expiry-triggered refresh**: if the interceptor refreshes (rotating the refresh token) and replays the `/pin/change` body, the body still holds the old refresh token and the server answers 401 `INVALID_TOKEN` with NO side effects (nothing revoked, no PIN attempt counted). Retry once with the freshly stored refresh token. Covered by tests, not captured live.
5. **401 `INVALID_TOKEN` on `/pin/change`** (after that one retry) means the stored refresh token is no longer valid: treat like any dead session and go to login (do not retry).
6. **Password reset** signs out all devices including any open one: after a 200 send the user to login. Allow a second between the reset and the next login (a token issued in the same second as the reset stamp is treated as revoked; real users cannot type that fast).

## After a PIN change (captures 13-15)

| Call | Result |
|---|---|
| New access token on `/auth/me` | 200 (capture 06) |
| Old access token of this device | 401 `TOKEN_REVOKED` (13) |
| Other device access token | 401 `TOKEN_REVOKED` (14) |
| Other device refresh token | 401 `INVALID_TOKEN` (15) |

```json
{"success": false, "data": null, "error": {"code": "TOKEN_REVOKED", "message": "Token has been revoked", "details": null}, "request_id": "0b5c7400ed9d4b37bfa46a3ed7e04091"}
{"success": false, "data": null, "error": {"code": "INVALID_TOKEN", "message": "Invalid or expired token", "details": null}, "request_id": "b6623ca85f774f48abea37fb4cff4d74"}
```

## POST /auth/password/reset (no auth, unchanged shape)

```json
{"success": true, "data": {"ok": true}, "error": null, "request_id": "cd1ae49c8e194528bf361f6d733c22da"}
```

Afterwards `/auth/me` -> 401 `TOKEN_REVOKED` (17), `/auth/refresh` -> 401 `INVALID_TOKEN` (18).

## Traps

* Refreshing an already-revoked refresh token is handled as a replay and revokes ALL the user's sessions (existing behaviour; observed while capturing: it killed the caller's fresh pair). Clear tokens and go to login on the first `INVALID_TOKEN` from `/auth/refresh`; never retry a dead refresh token.
* Old app builds do not send `refresh_token`: their PIN change returns 401 `INVALID_TOKEN`. Ship the mobile change before or with this backend.

## Verification table

| Behaviour | Status |
|---|---|
| Success shape and new pair works | verified-live (05, 06) |
| Missing / access-token-as-refresh -> 401 INVALID_TOKEN | verified-live (01, 02) |
| Wrong PIN -> INVALID_PIN; 5 wrong -> 423 PIN_LOCKED | verified-live (03, 07-12) |
| Old caller + other device dead | verified-live (13-15) |
| Password reset revokes everything | verified-live (16-18); OTP row seeded in DB |
| Garbage / revoked / other-user refresh token rejected, nothing revoked | tests only |
| 429 on the 11th request in a minute | tests only |
| Real SMS OTP delivery for reset | not exercised (third party) |
| App handling of `data.tokens` / new request field | not checked, mobile change required |
