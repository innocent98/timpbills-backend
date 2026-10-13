# FE Integration Guide: sessions after PIN change and password reset (2026-10-13)

* `POST /auth/pin/change` - **request carries `refresh_token`** (required for updated builds). Success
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

Request (updated builds send all three fields):

```json
{"old_pin": "<current 4 digits>", "new_pin": "<new 4 digits>", "refresh_token": "<this device's current refresh token>"}
```

Order of checks: refresh token first (401 `INVALID_TOKEN`, nothing happens, no
PIN attempt is counted), then the shared PIN lockout, then the old PIN.
Rate limit: 10 requests/minute per user (429, standard `RATE_LIMITED` envelope).

200, capture `08-pin-change-success.json`:

```json
{"success": true, "data": {"ok": true, "tokens": {"access_token": "eyJhbGciOiJI...", "refresh_token": "eyJhbGciOiJI...", "expires_in": 604800}}, "error": null, "request_id": "7aab6d540bc44ddc88d5384079edf76e"}
```

Nesting trap: tokens are at `data.tokens.*` here (like `/auth/login`); `/auth/refresh` returns them at `data.*`.

| Case | Status / code | Capture |
|---|---|---|
| `refresh_token` ABSENT (legacy build, see below) | 200 `{"ok": true}`, PIN changed, nothing revoked, no `tokens` | 02, 04 |
| `refresh_token` is `""` | 401 `INVALID_TOKEN` (empty is present-but-bad, never legacy) | 01 |
| `refresh_token` is an access token / garbage / revoked / stale-rotated / another user's | 401 `INVALID_TOKEN`, no side effects | 05 (access token); the rest tests only |
| Wrong `old_pin` | 401 `INVALID_PIN` | 06, 10-14 |
| 5 wrong PINs (shared counter with pin-login and `/pin/verify`, legacy path included) | 423 `PIN_LOCKED` for 30 min, even for the correct PIN | 15 |
| Malformed pin (not 4 digits) | 422 (unchanged) | tests only |

## Legacy transition path (temporary)

Builds older than app 1.2.5+8 send no `refresh_token`. For an ABSENT field the
server still applies the rate limit and the shared PIN lockout and verifies
`old_pin`, changes the PIN, but revokes NOTHING and returns the old body
(capture 02):

```json
{"success": true, "data": {"ok": true}, "error": null, "request_id": "43ba296a753f41d48f0029e4323f62ea"}
```

Other devices stay signed in on this path (capture 03: `/auth/me` still 200).
The server logs `pin_change_legacy_no_refresh_token` per use; the branch is
marked for removal once 1.2.5+8 is the minimum supported version. Updated
builds MUST send the field (any present-but-bad value is a hard 401).

Verbatim errors:

```json
{"success": false, "data": null, "error": {"code": "INVALID_TOKEN", "message": "Invalid or expired token", "details": null}, "request_id": "80b25c24ca094bc296b8f43a8d7313e1"}
{"success": false, "data": null, "error": {"code": "INVALID_PIN", "message": "Invalid PIN", "details": null}, "request_id": "f31ed970d9474b21b4f833ca73f0b19b"}
{"success": false, "data": null, "error": {"code": "PIN_LOCKED", "message": "PIN is locked due to too many attempts", "details": null}, "request_id": "fe73ea0aa6b1491eae2d19f36364223f"}
```

## UX consequences the FE must surface

1. **Replace both stored tokens from `data.tokens` immediately**, before any other request (including `/auth/pin/verify` with the new PIN). The pair the app used for this call is dead afterwards (capture 16 `TOKEN_REVOKED`).
2. **Every other device is signed out** (captures 17, 18). Tell the user: "Your other devices will be signed out."
3. **PIN_LOCKED (423)**: show the lockout state used for pin-login; the same counter, so wrong attempts here also lock the lock screen and payments for 30 minutes.
4. **Stale refresh token after an expiry-triggered refresh**: if the interceptor refreshes (rotating the refresh token) and replays the `/pin/change` body, the body still holds the old refresh token and the server answers 401 `INVALID_TOKEN` with NO side effects (nothing revoked, no PIN attempt counted). Retry once with the freshly stored refresh token. Covered by tests, not captured live.
5. **401 `INVALID_TOKEN` on `/pin/change`** (after that one retry) means the stored refresh token is no longer valid: treat like any dead session and go to login (do not retry).
6. **Password reset** signs out all devices including any open one: after a 200 send the user to login. Allow a second between the reset and the next login (a token issued in the same second as the reset stamp is treated as revoked; real users cannot type that fast).

## After a PIN change (captures 09, 16-18)

| Call | Result |
|---|---|
| New access token on `/auth/me` | 200 (capture 09) |
| Old access token of this device | 401 `TOKEN_REVOKED` (16) |
| Other device access token | 401 `TOKEN_REVOKED` (17) |
| Other device refresh token | 401 `INVALID_TOKEN` (18) |

```json
{"success": false, "data": null, "error": {"code": "TOKEN_REVOKED", "message": "Token has been revoked", "details": null}, "request_id": "12fe080040cd4cb0adb6f827e1ca4e0a"}
{"success": false, "data": null, "error": {"code": "INVALID_TOKEN", "message": "Invalid or expired token", "details": null}, "request_id": "e45cb9fffcde45269b30eac0c8af1e88"}
```

## POST /auth/password/reset (no auth, unchanged shape)

```json
{"success": true, "data": {"ok": true}, "error": null, "request_id": "9006174c2e3c45fc9247f84d2d25d246"}
```

Afterwards `/auth/me` -> 401 `TOKEN_REVOKED` (20), `/auth/refresh` -> 401 `INVALID_TOKEN` (21).

## Traps

* Refreshing an already-revoked refresh token is handled as a replay and revokes ALL the user's sessions (existing behaviour; observed while capturing: it killed the caller's fresh pair). Clear tokens and go to login on the first `INVALID_TOKEN` from `/auth/refresh`; never retry a dead refresh token.
* Old app builds that omit `refresh_token` use the legacy path above: the PIN changes but other devices are NOT signed out. Do not rely on revocation until the legacy branch is removed.

## Verification table

| Behaviour | Status |
|---|---|
| Success shape and new pair works | verified-live (08, 09) |
| Legacy: absent field -> 200 `{ok:true}`, nothing revoked | verified-live (02-04) |
| Empty string / access-token-as-refresh -> 401 INVALID_TOKEN | verified-live (01, 05) |
| Wrong PIN -> INVALID_PIN; 5 wrong -> 423 PIN_LOCKED | verified-live (06, 10-15) |
| Old caller + other device dead | verified-live (16-18) |
| Password reset revokes everything | verified-live (19-21); OTP row seeded in DB |
| Garbage / revoked / stale-rotated / other-user refresh token rejected, nothing revoked | tests only |
| Legacy wrong PIN counts toward lockout; 429 on the 11th request | tests only |
| Real SMS OTP delivery for reset | not exercised (third party) |
| App handling of the new request field and `data.tokens` | not checked, mobile change required |
