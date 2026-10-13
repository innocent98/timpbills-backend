# SOP: revoke sessions on password reset and PIN change (2026-10-13)

## What shipped
* `reset_password` stamps `users.tokens_revoked_at` (plus the existing `revoke_all`).
* `/auth/pin/change` verifies the caller's refresh token and old PIN (shared lockout, rate limited), revokes all sessions and returns a fresh pair for the caller.
Branch `fix/revoke-sessions-on-credential-change` -> `develop`.

## Why
Pre-existing gaps.
* Reset: `revoke_all` killed refresh tokens (and grace keys) but not access tokens, which live 7 days (`ACCESS_TOKEN_EXPIRE_MINUTES`). A stolen access token survived the account-recovery flow whose whole purpose is to evict an attacker.
* PIN: rotation deliberately revoked nothing, so a session on another device kept working after the owner rotated a compromised PIN.

## How
| Decision | Why |
|---|---|
| Reset uses the same stamp + `revoke_all` as `/password/change` | One revocation mechanism; `revoke_all` also deletes `refresh_grace:*` keys. |
| `/pin/change` now requires the caller's live `refresh_token` and verifies it BEFORE the PIN (signature, `typ=refresh`, `sub` == current user, live in the token store, not older than the revocation stamp) | A bearer access token plus a guessed PIN must not be enough to rotate the PIN, mint a 30-day refresh token and evict the owner. Review found this as an account-takeover path in the first version. Bad token: 401 `INVALID_TOKEN`, nothing revoked, no PIN attempt counted. An unknown jti does not escalate to replay-revoke-all here (an attacker could use that to log the owner out). |
| Stale / already-rotated refresh token on `/pin/change`: plain 401 `INVALID_TOKEN`, no side effects (no replay detection, no `revoke_all`, no PIN attempt) | The app refreshes on access-token expiry (rotating the refresh token) and replays the `/pin/change` body with the stale token, then retries once with the fresh one. Rejecting is simpler and safer than also honouring the 60s reuse-grace window (a grace hit would let a just-rotated, possibly leaked, token authorise a PIN change). Test: `test_pin_change_stale_rotated_refresh_token_is_side_effect_free`. |
| Old PIN goes through `PinService` (new `PinService.change_pin`): same Redis counter and 30-minute lockout as pin-login and `/pin/verify`, same codes (`INVALID_PIN` 401, `PIN_LOCKED` 423) | Brute force on any entry point trips one lock. Rejected: a separate counter (would multiply the guess budget). |
| Rate limit `10/minute` keyed per user (`per_user_or_ip`), own bucket | pin-login's key is derived from the refresh token in its own body model and its bucket is for the lock screen; sharing it would let PIN changes starve cold-start login. |
| On success: whole-second stamp, `revoke_all`, then a new pair for this device dated `stamp + 1s` | The gate is integer-second `iat <= stamp`. A pair minted in the stamp second would be born revoked. Rather than sleeping (removed: it held the request up to 1s) the new pair is dated one second after the stamp: it is newer than the stamp, and every token issued up to and including the stamp second is still revoked. `create_refresh_token` gained an optional `issued_at`. Rejected: sub-second stamp (JWT `iat` is whole seconds, so the gate cannot compare finer), stamping `now - 1s` (leaves tokens minted in the last second alive). Side effect: the new pair's `iat` is up to 1s in the future; nothing validates `iat` except this gate. |
| Transition fallback (Adebayo's call): `refresh_token` ABSENT (null/missing) -> rate limit, shared lockout and old-PIN check as normal, PIN changes, NOTHING is revoked, body is the legacy `{ok:true}`, and `pin_change_legacy_no_refresh_token user_id=...` is logged. An empty or invalid value is present-but-bad: 401, never legacy (no downgrade by sending `""`). Marked `TODO(remove once app >= 1.2.5+8 is the minimum supported)` in `PinService.change_pin` and the endpoint. | Old builds keep working while the app rolls out. Cost: until removed, a stolen access token plus the PIN can still change the PIN (lockout and rate limit apply) without revoking anyone; it cannot mint tokens or evict the owner. |

## What's involved
- `app/services/pin_service.py` (`PinService.change_pin`), `app/services/auth_service.py` (`reset_password`; the old `AuthService.change_pin` is removed), `app/core/security.py` (`issued_at`), `app/schemas/pin_change.py`, `app/api/v1/endpoints/auth.py`
- `tests/api/test_credential_change_revocation.py` (7 tests incl. brute-force lockout, bad/other-user refresh token, rate limit), `tests/api/test_pin_change.py` (2 updated: the old "does not revoke session" contract was replaced)
- `docs/fe-integration-guide-credential-change-sessions.md`, `docs/fe-integration-captures/credential-change-revocation/`, `scripts/capture_credential_change_revocation.py`

## Verification
Red first: reset left the old access token valid (200) and `/pin/change` had no `tokens`. Green: other device -> `TOKEN_REVOKED` + refresh 401, caller continues on the returned pair, failed PIN change revokes nothing, reset revokes access + refresh + grace. Full suite green; live captures in the FE guide.

## Operate / roll back
No migration, no config. Revert the commit to roll back. Ship the mobile change (send `refresh_token`, store `data.tokens`); old builds use the legacy path meanwhile. Watch the `pin_change_legacy_no_refresh_token` log line for adoption, then delete the branch.

## Follow-ups
- Remove the legacy no-`refresh_token` branch once app >= 1.2.5+8 is the minimum supported.
- Mobile: send `refresh_token` and store `data.tokens` for `/auth/pin/change`.
- PR #31 (feat/biometric, not on develop so not done here): revoke the enrolled biometric key(s) on PIN change (call `delete_biometric_key` from `PinService.change_pin`), since biometric verify mints a pin_token without the PIN.
- Revoked-refresh retries trigger replay detection that signs out all sessions (pre-existing); consider not escalating when the stamp already explains the rejection.

## Known limitations
- TOCTOU: a concurrent `/auth/refresh` that passed `is_valid` before `revoke_all` ran, and mints its pair in a later second than the stamp, survives the revocation. Same pre-existing race as `/password/change`; window about 1 s, low likelihood.
- Legacy path (above) revokes nothing until removed.
