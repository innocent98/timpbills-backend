# FE Integration Guide: pin_token is no longer accepted as a bearer (2026-10-13)

The `pin_token` returned by `POST /auth/pin/verify` (and by biometric verify)
is a payment credential. It is sent ONLY in the `X-Pin-Token` header. Before
this change the API would also accept it as `Authorization: Bearer`; it no
longer does.

> Every body and status below was CAPTURED LIVE: uvicorn + Postgres 15 + Redis 7
> via `scripts/capture_pin_token_bearer.py` on 2026-10-13. Raw captures are in
> `docs/fe-integration-captures/pin-token-bearer/`. JWTs are trimmed to 12
> chars; the user id / phone / email are placeholders.

## What the FE must do

Nothing, if the app already sends the *access token* as `Authorization` and the
*pin_token* as `X-Pin-Token` (the documented contract). Verify no call site
reuses the pin_token as a bearer (e.g. a retry helper that swaps tokens).

## Behaviour

| Request | Result | Capture |
|---|---|---|
| `GET /auth/me`, `Authorization: Bearer <pin_token>` | 401 `INVALID_TOKEN` | `02-error-pin-token-as-bearer-me.json` |
| `POST /auth/logout`, bearer = pin_token | 401 `INVALID_TOKEN` | `03-error-pin-token-as-bearer-logout.json` |
| `POST /wallet/fund`, bearer = pin_token AND `X-Pin-Token` = pin_token | 401 `INVALID_TOKEN` | `04-...-fund.json` |
| `GET /auth/me`, bearer = access token | 200 (unchanged) | `05-me-with-access-token.json` |
| `POST /wallet/fund`, bearer = access token + `X-Pin-Token` = pin_token | 200 (unchanged) | `06-fund-with-access-bearer-and-x-pin-token.json` |

## Error shape (verbatim from capture 02)

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "INVALID_TOKEN",
    "message": "Invalid or expired token",
    "details": null
  },
  "request_id": "aff0c42d50354c51a499384e375ea03d"
}
```

This is the SAME code and message the API already returns for a malformed or
expired bearer, so existing 401 `INVALID_TOKEN` handling applies. How the app's
Dio interceptors react to it (refresh attempt vs. logout) was NOT verified here.

Same rule for the short-lived `pin_setup` token: it only goes in
`X-Pin-Setup-Token`, and is now rejected as a bearer with the same 401. Not
captured live (needs a registration round-trip); covered by
`tests/api/test_pin_token_not_bearer.py::test_pin_setup_scoped_token_as_bearer_rejected`.

## Verification table

| Claim | Status |
|---|---|
| pin_token as bearer on /auth/me, /auth/logout, /wallet/fund -> 401 INVALID_TOKEN | verified-live |
| access token + X-Pin-Token still works on /wallet/fund | verified-live |
| access token on /auth/me still 200 | verified-live |
| pin_setup token rejected as bearer | tests only (not live) |
| Dio interceptor reaction to INVALID_TOKEN | not checked; confirm in the app |
