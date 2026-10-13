# SOP: scoped tokens rejected as bearer (2026-10-13)

## What shipped
`get_current_token_claims` (and so `get_current_user` and `/auth/logout`)
now returns 401 `INVALID_TOKEN` for any JWT carrying a `scope` claim.
Branch `fix/reject-pin-token-bearer` -> `develop`.

## Why
Pre-existing hole. The money-ops `pin_token` (`scope=money-ops`, 5 min TTL) is
signed with the same key as access tokens and has `sub` + `jti`, and the bearer
check only rejected `typ=refresh`. So a pin_token alone was a valid session for
5 minutes, and `Authorization: Bearer <pin_token>` + `X-Pin-Token: <pin_token>`
authorised a money write with a single stolen string (reproduced: the new test
returned 200 on `/wallet/fund` before the fix).

## How
| Decision | Why |
|---|---|
| Check `payload.get("scope") is not None` in `get_current_token_claims` | Real access tokens carry no `scope`; every purpose-scoped token (`money-ops`, `pin_setup`) does. One check, one place, covers `/auth/logout` too. A blocklist of known scopes would silently allow the next one added. |
| Same envelope as other bad tokens (`INVALID_TOKEN`, "Invalid or expired token") | Does not tell an attacker which token type they hold; mobile's existing 401 handling applies. |
| `require_pin_token` untouched | It reads `X-Pin-Token` and checks `scope == money-ops` + subject match; that path is unchanged. |

Judgement call: `pin_setup` tokens are also rejected as bearer. They are
accepted only via `X-Pin-Setup-Token`, so this closes the same class of hole
with no behaviour change for the app.

## What's involved
- `app/api/deps.py` (`get_current_token_claims`)
- `tests/api/test_pin_token_not_bearer.py` (6 tests)
- `docs/fe-integration-guide-pin-token-bearer.md`, `docs/fe-integration-captures/pin-token-bearer/`, `scripts/capture_pin_token_bearer.py`

## Verification
Tests: pin_token as bearer on `/auth/me`, `/auth/logout`, `/wallet/fund` (the bypass) -> 401; pin_setup token as bearer -> 401; normal access token -> 200; pin_token as `X-Pin-Token` -> 200. Four were red before the fix. Full suite green; live captures in the FE guide.

## Operate / roll back
No config or migration. Revert the commit to roll back. Watch 401 `INVALID_TOKEN` rate after deploy: a spike means some client still sends the pin_token as a bearer.

## Follow-ups
- Confirm in the mobile repo that no call site sends the pin_token as a bearer.
