# SOP: auth hardening, refresh replay and forgot-password (2026-12-09)

> Status: PR open against `develop` (branch `fix/auth-hardening`). Staging check listed under Verification.

## What shipped
| Item | Before | After |
|---|---|---|
| (a) Refresh-token replay | The two replay branches (`AuthService.refresh`, `PinService.verify_refresh_for_login`, which also serves biometric unlock) cleared the refresh keyspace and the biometric key, but left `users.tokens_revoked_at` untouched. A stolen-and-replayed refresh token killed every refresh token while the victim's and thief's access tokens kept working until they expired | Both branches stamp `tokens_revoked_at` first (new helper `stamp_tokens_revoked`, `app/services/token_store.py`), then commit with the biometric delete, then `revoke_all`. Every access token issued before the replay is refused at the gate |
| (b1) Timing enumeration | `POST /auth/password/forgot` did the user lookup, an argon2 code hash, DB writes and the SMS/email sends inline for a known identifier, and returned instantly for an unknown one | The handler returns the same envelope immediately and runs everything in a `BackgroundTasks` task. Response time no longer depends on whether the account exists |
| (b2) Unverified phone | A reset SMS went to whatever phone was on the account | SMS only to a phone with `is_phone_verified`. Email still goes to a verified email. No verified route at all: silent, no code minted |
| (b3) Grace-window accounts | A soft-deleted account (`deleted_at` set) still received a code | `forgot_password` is silent and `reset_password` answers `USER_NOT_FOUND` for it |

## Why
(a) Replay detection exists to contain a stolen refresh token. Leaving access tokens alive for their full lifetime (20 minutes today, 7 days in config) made the containment partial. (b1) Anyone could test whether a phone or email has an account by timing the endpoint. (b2) Anyone can type a phone number at sign-up; a reset code to an unproven number hands the account to whoever holds that number. (b3) A reset code is a way back into a profile the owner asked us to delete.

## Decisions and tradeoffs
- **Background send, not a constant sleep.** Padding the unknown branch to match the known one is fragile (provider latency varies from 100 ms to seconds). Deferring both is exact. FastAPI 0.133 keeps the request-scoped session and provider clients open until the background task ends (yield-dependency exit runs after the response), so the task reuses the injected service.
- **Behaviour change the FE must know:** `/password/forgot` no longer returns 5xx when every channel fails. The failure is logged (`auth: password reset send failed`) and the failed code is still dropped, so an immediate retry sends a fresh one. The guide is updated.
- **Both unverified means nothing.** A user who registered but verified neither email nor phone cannot reset a password by code. They finish sign-up first (phone resend exists). Rejected alternative: SMS to the unverified phone as a last resort (it is the takeover vector).
- **Stale tokens are not replays.** Both replay branches first compare the token's `iat` with `tokens_revoked_at`: a refresh token minted before the user's last log-out-everywhere (password reset, PIN change) is refused with no side effects. Without that guard a dead token from an old device would stamp again and kill the session the user opened after the reset (found by the adversarial review). `revoke_all` runs in a `finally`, so a DB failure in the stamp or commit still clears the refresh keyspace.
- **Known, unchanged semantics:** logout drops the refresh jti from the store without stamping, and a later reuse of that jti is by design a replay (see the logout docstring), so it nukes the sessions. The stamp makes that immediate for access tokens too. Making logout blocklist the jti instead would change the documented behaviour; left for a decision.
- Stamp order: stamp, delete biometric key, commit, then `revoke_all`. Matches the credential-change paths (`pin_service`, `reset_password`): a crash between steps leaves access tokens revoked, never the reverse.

## What's involved
| File | Change |
|---|---|
| `app/services/token_store.py` | `stamp_tokens_revoked(db, user_id)` |
| `app/services/auth_service.py` | refresh replay stamps; `forgot_password` deleted/phone-verified rules; `reset_password` refuses deleted |
| `app/services/pin_service.py` | PIN-login/biometric replay stamps |
| `app/api/v1/endpoints/auth.py` | `/password/forgot` runs in `BackgroundTasks` (`_send_password_reset`) |
| `scripts/capture_password_reset_delivery.py` | three new capture cases |
| No migration, no config |

## Verification
- Tests: `tests/api/test_refresh_reuse_interval.py`, `tests/api/test_pin_login.py` (replay stamps `tokens_revoked_at`, red first), `tests/api/test_forgot_password_background.py` (handler defers all work, background failure never raises), `tests/services/test_auth_service_forgot_password.py` (deleted, unverified phone, nothing verified, reset refuses deleted), plus the reset, case-insensitivity, credential-revocation and OTP-log files that seed phones. Existing tests that registered a user without verifying the phone now mark it verified, which is the realistic fully-signed-up state.
- Live capture (scratch Postgres + Redis + uvicorn, fake providers): `docs/fe-integration-captures/password-reset-delivery/`, guide `docs/fe-integration-guide-password-reset-delivery.md`.
- Not exercised live: the replay stamp over HTTP (covered by the two API tests above on the real routes with a real token store).

## Operate / roll back
No flags. Revert the PR to restore inline sending. Watch for `auth: password reset send failed` in logs: it is now the only signal of a total delivery failure.

## Follow-ups
- Per-identifier throttling already exists (60 s cooldown, daily cap) and still applies inside the background task.
- A user whose phone and email are both unverified (for example an admin changed the phone, which clears `is_phone_verified`, and the email was never verified) gets no code and no message: support must verify one channel.
- The handler's background task reuses the request session (confirmed in the installed FastAPI 0.133 source); its sync DB calls block the event loop for the task's duration, a coarse global signal only.
- Admin-disabled accounts (`is_active=False`, `deleted_at` NULL) still receive reset codes; out of scope here.
