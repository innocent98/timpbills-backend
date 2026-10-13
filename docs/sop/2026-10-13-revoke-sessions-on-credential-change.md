# SOP: revoke sessions on password reset and PIN change (2026-10-13)

## What shipped
* `reset_password` stamps `users.tokens_revoked_at` (plus the existing `revoke_all`).
* `change_pin` revokes all sessions and returns a fresh token pair for the caller.
Branch `fix/revoke-sessions-on-credential-change` -> `develop`.

## Why
Pre-existing gaps.
* Reset: `revoke_all` killed refresh tokens (and grace keys) but not access tokens, which live 7 days (`ACCESS_TOKEN_EXPIRE_MINUTES`). A stolen access token survived the account-recovery flow whose whole purpose is to evict an attacker.
* PIN: rotation deliberately revoked nothing, so a session on another device kept working after the owner rotated a compromised PIN.

## How
| Decision | Why |
|---|---|
| Reset uses the same stamp + `revoke_all` as `/password/change` | One revocation mechanism; `revoke_all` already deletes `refresh_grace:*` keys, so a replay cannot be answered from cache. |
| `change_pin` revokes everything, then mints a new pair for the caller | Access tokens carry no session id and `/pin/change` does not receive the caller's refresh token, so "all but this one" cannot be expressed. The gate compares the token `iat` with the stamp, so the caller's own old pair dies too; reissuing keeps the user signed in. |
| Response gains `data.tokens` (additive; `data.ok` unchanged) | The app must store it. Old builds that ignore it are signed out on their next request (documented in the FE guide). |
| Stamp = whole second; wait for the next second before minting | The gate is `iat <= stamp` on integer seconds, so a pair minted inside the stamp second would be born revoked. Costs up to 1 s on a rare operation. Rejected: stamping `now - 1s` (leaves tokens minted in the last second alive), future-dated `iat`. |
| Wrong old PIN revokes nothing | Revocation happens only after the PIN verifies. |

Judgement call for review: the alternative (keep the old behaviour, no revocation on PIN change) leaves a 7-day window; the alternative of revoking only refresh tokens does nothing useful with 7-day access tokens.

## What's involved
- `app/services/auth_service.py` (`change_pin`, `reset_password`)
- `app/api/v1/endpoints/auth.py` (`/pin/change` response)
- `tests/api/test_credential_change_revocation.py` (4 tests), `tests/api/test_pin_change.py` (2 updated: the old "does not revoke session" contract was replaced)
- `docs/fe-integration-guide-credential-change-sessions.md`, `docs/fe-integration-captures/credential-change-revocation/`, `scripts/capture_credential_change_revocation.py`

## Verification
Red first: reset left the old access token valid (200) and `/pin/change` had no `tokens`. Green: other device -> `TOKEN_REVOKED` + refresh 401, caller continues on the returned pair, failed PIN change revokes nothing, reset revokes access + refresh + grace. Full suite green; live captures in the FE guide.

## Operate / roll back
No migration, no config. Revert the commit to roll back. Deploy ordering: ship the mobile change (store `data.tokens` after `/pin/change`) first or together, otherwise users on old builds are signed out after changing their PIN.

## Follow-ups
- Mobile: store `data.tokens` from `/auth/pin/change`.
- PR #31 (biometric): consider revoking the enrolled biometric key on PIN change, since biometric verify mints a pin_token without the PIN.
- Revoked-refresh retries trigger replay detection that signs out all sessions (pre-existing); consider not escalating when the stamp already explains the rejection.
