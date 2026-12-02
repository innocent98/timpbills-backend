# SOP: Passwordless biometric sign in, backend (2026-11-27)

## What shipped
A user who enrolled Face ID or a fingerprint can sign in with it alone, with no phone
number and no password, even after the session expired or after a deliberate sign out.
Two public endpoints (`POST /auth/biometric/login/challenge`, `POST /auth/biometric/login`),
a status call (`GET /auth/biometric?device_id=`), a `key_id` on every enrolled key, a security
alert with a single use "This was not me" link (`POST /auth/biometric/not-me`), and the
first-payment-needs-PIN rule (`403 PIN_REQUIRED` on `/auth/biometric/verify` and on every `X-Pin-Token` money route).
Branch `feature/biometric-passwordless-login`, commits `1490a78..212cec0` (plan `1490a78`;
B1 `fe64deb`; B2 `78273d1`, `bb0e66d`; B3 `dbbd358`; B4 `591a02e`, `c5d21a2`; B5 `212cec0`),
plus the captures, guide, this SOP and the checklist. PR to `develop` (not merged at time of writing).
Final-review fix wave: `14b6ea3` (PIN enforcement on money routes, M-a, atomic counter, `_expire_row`, copy, config, format),
the follow-up commit "read raw body in login rate-limit dependency", then a formatting/capture/docs commit (re-captured with redaction).
Spec: `docs/specs/2026-11-27-biometric-passwordless-login.md` in the `timp` workspace
(approved by Adebayo 2026-11-27, Opus security review folded in). FE contract:
`docs/fe-integration-guide-biometric-login.md`. Builds on `docs/sop/2026-10-13-biometric-backend.md`.

## Why
Today `/auth/biometric/unlock` needs the stored refresh token. When that is gone (30 day expiry,
sign out, dead session) biometrics stops working and the user must type phone and password, which
is not how OPay, Access or GTBank behave. Rejected alternatives: a long lived biometric gated
"device token" (a bearer secret; anyone who extracts it signs in forever, and the server cannot tell
a biometric happened) and never expiring refresh tokens (breaks "sign out ends the session").

## How
- **Device key login.** The phone signs `timpbills-bio-v2|login|{nonce}|{key_id}|{device_id}` with the
  existing Secure Enclave or Keystore key. The message is built from the STORED challenge, never from
  client fields. The user id is not in the message: the phone identifies itself by a server issued
  `key_id` (UUIDv4, regenerated on every enrol) plus `device_id`. v1 and v2 messages are disjoint.
- **Challenge.** Redis `bio_chal:{nonce}`, 60 s, `GETDEL` before any check, payload
  `{v:2, purpose:login, key_id, device_id, user_id}`.
- **Same gates as password login**, through the new shared `AuthService.login_gates`
  (email, phone, PIN routing via `next_action`). A routed login issues nothing and returns
  `tokens: null, key_id: null`. Same `LoginResponse` plus `key_id`.
- **Pause, not revoke.** 5 bad signatures on a key within 30 min set `bio_login_paused:{key_id}`
  (30 min, `423 BIOMETRIC_PAUSED`) with an ops warning (`alert=biometric_login_paused`). Bad
  signatures never touch the PIN counters. A revoke would be a denial of service lever with no security gain.
- **Inactivity expiry.** 30 days since `max(enrolled_at, last_used_at, last_login_at)` deletes the row on the next
  attempt (`404 BIOMETRIC_NOT_ENROLLED`). `BIOMETRIC_LOGIN_INACTIVITY_DAYS`.
- **First payment needs the PIN.** Login sets `bio_pay_block:{user_id}` (30 days); `/auth/biometric/verify` returns
  `403 PIN_REQUIRED` while it exists; `/auth/pin/verify` and `/auth/pin-login` clear it. **Fix wave:** `require_pin_token`
  (`app/api/deps.py`, now async) also returns `403 PIN_REQUIRED` while the block exists, after the scope/sub check (garbage tokens keep
  `401 INVALID_PIN_TOKEN`). Without this a `pin_token` minted before the sign in (5 min TTL) approved the first payment. The block is set
  right after the signature verifies, so a gate routed login (verify email or phone first) has it too. Key format lives in
  `app/core/redis_keys.py` (`bio_pay_block_key`), used by deps, `biometric_service.py` and `pin_service.py`. Reason: the device key accepts
  any face or finger enrolled on the phone, so on a shared phone another person could otherwise sign in and pay.
- **Bound to the sign-in session (I2 fix, `7979f4e`).** See the section below: the block key is
  `bio_pay_block:{user_id}:{bsid}`, so the text above reads per session, not per user.
- **Fail closed (2026-12-02).** The bound block is now the ABSENCE of `bio_pay_ok:{user_id}:{bsid}`, set by a PIN in that session
  (including enrol). See "Known gaps closed" at the end; the key names above are historical.
- **Defence in depth (L10).** Reject a key with `enrolled_at <= users.tokens_revoked_at`; after saving the new refresh jti,
  a conditional `UPDATE ... WHERE id AND key_id AND public_key` (0 rows: revoke the jti) and a re-read of
  `tokens_revoked_at` (moved: revoke the jti).
- **Rate limits.** `login/challenge` + `login` share 10/min under `bio-login:{user_id}`, applied only to a DB confirmed
  `key_id` + `device_id` pair (`app/api/v1/endpoints/biometric.py: _bio_login_bucket`, which reads the raw JSON body so a 422 is not duplicated or polluted with the other route's fields; `app/core/limiter.py`), else only the
  30/min per IP bucket applies; so knowing a `key_id` alone burns only your own IP. `not-me` 5/min per IP.
- **Alert and not-me.** Every success enqueues `BIOMETRIC_SIGN_IN` (always on `security` category, push, plus email
  if verified; enqueue failure never fails the login, logged at error with metric `biometric_sign_in_alert_enqueue_failed`).
  The email link `{MARKETING_BASE_URL}/not-me#t=<jwt>` carries a JWT (`scope: bio-not-me`, `sub`, `jti`, 7 days). The
  endpoint claims `bio_not_me_used:{jti}` (SET NX) before side effects, deletes the key, stamps `tokens_revoked_at`,
  `revoke_all`. If the DB step fails the claim is released so the link can be pressed again. No token is minted for an
  unverified email. The marketing page (`timpbills-marketing`, branch `feature/biometric-not-me-page`) calls it on a button press only.
- **Logout** keeps the key when both flags are on; with the login flag off it deletes it as before, so behaviour does not change
  until the flag is turned on. **Admin email change** now deletes the key (so the alert cannot fall back to push only).
- **Kill switch** `AUTH_BIOMETRIC_LOGIN_ENABLED` (default `False`; also needs `AUTH_BIOMETRIC_ENABLED`). `/auth/me` adds
  `biometric_login_available`.

Rulings taken during the build (from the SDD ledger):
- Kill switches are checked in the endpoint (`_login_enabled()`), not in the service. A future non-HTTP caller of
  `BiometricService.login` would skip them.
- Gates run AFTER signature verification, not before as spec 6.3 step 5 lists: no email OTP or gate information goes to an unsigned caller.
- 10/min per-user bucket is exempt for unconfirmed pairs (`exempt_when`), so only 30/min per IP applies, as the spec says.
- `ruff format --check` failures on untouched files pre-exist (257 files at the time of the fix wave; the two biometric files are now formatted); `mypy` cannot run locally on py3.14 (CI step is continue-on-error).

## What's involved
| Area | Path |
|---|---|
| Migration | `alembic/versions/202611270001_biometric_login_key_id.py` (down_revision `202611270100`, re-parented 2026-11-27 onto the gift-card migration): `key_id` unique not null, `enrolled_at` not null, `last_login_at` nullable; backfills existing rows |
| Model | `app/db/models/biometric_key.py` |
| Crypto | `app/services/biometric_crypto.py` (`build_message_v2`) |
| Service | `app/services/biometric_service.py` (`create_login_challenge`, `login`, `not_me`, `resolve_login_key`, `status_for_device`), `app/services/auth_service.py` (`login_gates`, unlock returns `key_id`), `app/services/pin_service.py` (clears the block on PIN success), `app/core/redis_keys.py` (`bio_pay_block_key`), `app/api/deps.py` (`require_pin_token` block check) |
| Endpoints, schemas | `app/api/v1/endpoints/biometric.py`, `app/schemas/biometric.py`, error map and `/auth/me` and logout in `app/api/v1/endpoints/auth.py` |
| Rate limits | `app/core/limiter.py` (`bio_login_key`, `bio_login_unverified`) |
| Token | `app/core/security.py` (`create_bio_not_me_token`, `verify_bio_not_me_token`) |
| Notification | `app/services/notification_service.py` (`BIOMETRIC_SIGN_IN`, `build_biometric_sign_in_context`), `app/integrations/email/templates/files/biometric_sign_in.{html,txt}` |
| Admin | `app/services/admin_service.py`, `app/schemas/user_update.py` (email change revokes the key) |
| Config | `AUTH_BIOMETRIC_LOGIN_ENABLED`, `BIOMETRIC_LOGIN_INACTIVITY_DAYS` in `app/core/config.py` |
| Tests | `tests/services/test_biometric_login.py`, `tests/api/test_biometric_login_endpoints.py`, `tests/api/test_biometric_not_me.py`, `tests/services/test_biometric_revocation.py`, `tests/services/test_notification_biometric.py`, extensions to `test_biometric_api.py`, `test_biometric_service.py`, `test_biometric_crypto.py` |
| Dev tool + captures | `scripts/capture_biometric_login.py`, `docs/fe-integration-captures/biometric-login/` (104 captures, ids and crypto values redacted to placeholders at write time) |

New error codes (`_ERROR_MAP`): `BIOMETRIC_LOGIN_DISABLED` 503, `BIOMETRIC_PAUSED` 423, `NOT_ME_LINK_INVALID` 410, `PIN_REQUIRED` 403.

## Verification
- Live: `scripts/capture_biometric_login.py` ran the protocol over HTTP against uvicorn, Postgres 15, Redis 7 (104 captures):
  enroll with `key_id`, status (match and other device), `/me`, login challenge and login 200, logout then login again with the same key,
  first payment `PIN_REQUIRED` then PIN then pay 200, an old `pin_token` on `/wallet/fund` refused with 403 `PIN_REQUIRED` then 200 after the PIN, every spec 6.3 error row (404, 403, 423 `PIN_LOCKED`, 423 `BIOMETRIC_PAUSED`
  via five real bad signatures, 429, 422, 410, 401, 503 both codes), gate routing (email), not-me 200, reuse 410, old tokens dead.
  The guide's verification table lists what was and was not live.
- Not captured live: push and email delivery, real Secure Enclave or Keystore signing, the 30 day inactivity timer (state set by
  backdating the row), the 30 minute pause expiry, a real 7 day expired link (crafted expired token used), the not-me token minted in
  the script, phone and PIN gate routing, concurrency races (backend tests only).
- Unit and API tests were run per task by the implementers (named files only); CI runs the full suite.
- Surprises found live (no contradictions with the spec status codes): the 5th bad signature returns 401, and the pause shows from the next call;
  a dead access token after logout or not-me returns 401 `TOKEN_REVOKED` (not `INVALID_TOKEN`); the 422 on `login/challenge` listed
  errors for both request models (fixed in the fix wave); a password login in the same second as a not-me revoke got a dead token
  (JWT `iat` has one second resolution and revocation compared with `<=`). Fixed 2026-12-02 (millisecond `iat_ms`, see below); the script no longer waits.
- Fix wave tests (named files only): `tests/api/test_biometric_login_endpoints.py` (old token 403, unaffected user, single 422 error),
  `tests/services/test_biometric_login.py` (gate routed login sets the block, `_expire_row` scope, counter TTL), `test_biometric_not_me.py` (copy).

## Operate / roll back
- **Turn on:** `AUTH_BIOMETRIC_LOGIN_ENABLED=true` (and `AUTH_BIOMETRIC_ENABLED=true`) and restart the API. **Turning it on changes logout
  behaviour:** from then on, sign out keeps the key. Order: ship backend flag off, ship the app, then staging on, device smoke (iPhone and Android), then production.
- **Turn off:** flag false. The button disappears (`/me.biometric_login_available false`), password and `/unlock` are unaffected, keys stay in
  the table, logout deletes keys again. `POST /auth/biometric/not-me` stays reachable on purpose.
- **Migration:** `alembic downgrade -1` drops `key_id`, `enrolled_at`, `last_login_at`; enrolled phones lose `key_id` and re-enrol. No incident rollback needs it.
- **Alembic order (resolved 2026-11-27):** the gift-card PR #47 merged first with `202611270100_add_gift_card_tx_type.py` on
  `202610310100`, so this branch merged `develop` and re-parented `202611270001` onto `202611270100`. `alembic heads` shows one head;
  upgrade, downgrade and upgrade round trip passed on scratch Postgres 16.
- **Env on staging and production:** staging MUST set `MARKETING_BASE_URL` to the staging marketing origin: the default
  `https://timpbills.com` would send staging alert links to production, where the token does not exist (410). `MARKETING_BASE_URL` must be correct (the link target); `BACKEND_CORS_ORIGINS` must include the FINAL marketing
  origin, after any apex to www redirect (already needed for `/delete-account`); the marketing site reads `NEXT_PUBLIC_API_BASE` (production must be `https://api.timpbills.com/api/v1`).
- **Ops signals:** warning log `alert=biometric_login_paused`; error log metric `biometric_sign_in_alert_enqueue_failed`.

## Follow-ups
From spec section 15 and the SDD ledger:
- Android Key Attestation and iOS App Attest at enrol.
- Admin "disable user" path must delete the key when it is built.
- Stamp `tokens_revoked_at` in the refresh replay `revoke_all` paths (`auth_service.py`, `pin_service.py`); L10 covers biometric login only.
- Alert on key revocation by password reset or phone change (silent today).
- I2 (a PIN on another session cleared the block) is fixed: see "First-payment block bound to the sign-in session" below.
- Deferred minors: a DB error after the token save leaves an undelivered live jti (wrap and revoke); a gate routed sign in does not
  clear `bio_login_fail`; the not-me token is not bound to a key or event (any unexpired alert email can wipe a later key, needs mailbox access, by design);
  mixed loguru and stdlib logging in `biometric.py`; the status route reads the key twice;
  no test of the shared 10/min bucket spanning challenge and login; no status-route flag-off or unauthenticated tests.
- Device smoke (iPhone Face ID, Android fingerprint) and `.well-known` / marketing hosting are required before production.

## First-payment block bound to the sign-in session (I2 fix)
Branch `fix/biometric-pin-block-session` (stacked on `feature/biometric-passwordless-login`), commit `7979f4e`.

**Why.** `bio_pay_block:{user_id}` was per user, so a PIN typed in ANY session (`/auth/pin/verify`, `/auth/pin-login`) cleared the
block for a freshly signed-in biometric session. On a shared phone, someone who signs in with their own face got biometric pay as soon as the
owner typed a PIN on another device.

**How.**
| Piece | Change |
|---|---|
| Claim | `BiometricService.login` mints `bsid = secrets.token_hex(16)` and stamps it on the access AND refresh token (`create_refresh_token(bsid=)`, access via `extra`; `_issue_token_pair(user_id, bsid)`, `AuthService.login_gates(user, bsid)`). Password, OTP and PIN-setup sessions never carry one. |
| Key | `bio_pay_block_key(user_id, bsid)` = `bio_pay_block:{user_id}:{bsid}` in `app/core/redis_keys.py` (one format; TTL unchanged, 30 days). `bsid_from_claims` reads a claim safely. |
| Rotation | `AuthService.refresh`, `PinService.pin_login` and `BiometricService.unlock` (both via `rotate_after_login(bsid=)`) copy the consumed refresh token's `bsid`. The grace pair is the cached pair minted from that same token, so it already carries it (test covers it). |
| Check | `require_pin_token` (`app/api/deps.py`) and `/auth/biometric/verify` read `bsid` from the bearer's claims (`get_current_token_claims`, the same decode `get_current_user` uses). A caller WITH a `bsid` checks only its own bound key. A caller with NO `bsid` checks the unbound per-user key `bio_pay_block:{uid}` (set by a gate-routed login, or left over from before this deploy). |
| Clear | `/auth/pin/verify` clears only the bearer's `bio_pay_block:{uid}:{bsid}`; `/auth/pin-login` clears only the refresh token's. Each also deletes the unbound `bio_pay_block:{uid}` key. `enroll` verifies the PIN through `verify_async` with no `bsid`: it clears the unbound key but not the caller's own bound key. |
| Gate-routed login | No tokens are issued, so no `bsid` exists, but the follow-on OTP or PIN-setup session has none either while the device key still exists. Controller ruling: set the UNBOUND per-user block `bio_pay_block:{user_id}` (30 days; the original key format, also honours legacy keys from before this deploy). It applies only to callers whose bearer has no `bsid` (`require_pin_token`, `/auth/biometric/verify`); a caller with a `bsid` checks only its own bound key. Any successful PIN check (`/pin/verify`, `/pin-login`, and `enroll`, which reuses `verify_async`) also deletes the unbound key. The bound key is set before `login_gates` (fail closed) and deleted when the gate routes elsewhere or an abort path revokes the new jti. |
| Not changed | not-me and `revoke_all` (they kill the sessions); `pin_token` (does not carry `bsid`; `require_pin_token` checks the bearer session). No migration. |

**Verification.** New `tests/services/test_biometric_pin_block_session.py` (11) and 5 API tests in `tests/api/test_biometric_login_endpoints.py`
(PIN in another session does not clear, same session clears, rotation via refresh, pin-login and unlock rotation, password session never blocked,
`pin-login` clears only its `bsid`). RED confirmed on the old source (13 failures), GREEN after. Existing biometric, refresh, pin-login, pin-verify,
wallet-fund test files re-run (220 passed). Live: `CAPTURE_ONLY=pin-block-session python scripts/capture_biometric_login.py` against uvicorn, Postgres 16, Redis 7
(captures 105 to 120, two sessions of one user).

**Operate / roll back.** Deploys with the feature branch, no config. Sessions minted before the deploy have no `bsid`, so a pre-deploy
biometric session is checked against the unbound per-user key only: a legacy `bio_pay_block:{uid}` key left from before the deploy still blocks it until any PIN check or the 30 day expiry (the feature is still flag-off on production). Roll back by reverting `7979f4e`; stale
`bio_pay_block:{uid}:{bsid}` keys expire after 30 days.

**Follow-ups.**
- ~~`enroll`'s PIN check does not clear the caller's own bound block~~ closed 2026-12-02 (see "Known gaps closed" below).
- The unbound block (gate-routed path) is cleared by a PIN in any session of the user: a narrow residual, by design of the controller ruling. Still open (2026-12-02: not cheap, see below).
- ~~The 30 day block TTL can expire while a rotated session lives on~~ closed 2026-12-02: the bound block now fails closed (see below).
- `/auth/pin-login` and unlock `bsid` propagation are covered by tests only, not captured live.

## Known gaps closed (2026-12-02)
Branch `fix/biometric-known-gaps` (from `develop` `7152d30`), PR to `develop`. Commits `dcffaca`, `519110b`, `eb86413`, `d4e1c7e`, plus a docs commit.
Ledger: `timp/docs/ledgers/2026-12-02-biometric-known-gaps/`. No migration, no config change.

**What shipped.**
| Gap | Problem | Fix |
|---|---|---|
| Block TTL vs rotated session | `bio_pay_block:{uid}:{bsid}` lived 30 days from sign in, but rotation keeps a session alive indefinitely, so an old session lost its block and paid by biometric without a PIN. Any Redis eviction or flush did the same. | **Fail closed.** A session whose bearer carries `bsid` is blocked UNLESS `bio_pay_ok:{uid}:{bsid}` exists. A successful PIN in that session (`/auth/pin/verify`, `/auth/pin-login`, `/auth/biometric/enroll`) sets the marker with the refresh lifetime (30 days). Login no longer writes a bound key. Any lost key now costs one extra PIN prompt, never a skipped one. Rejected: TTL = refresh lifetime plus `EXPIRE` on every rotation (still presence-based, so a missed rotation path or eviction fails open). |
| Enroll did not clear its own block | Enrol needs the PIN, yet the session was asked for it again at the first payment. | `/auth/biometric/enroll` passes the bearer's `bsid` to `verify_async`, which sets only that session's marker. |
| Same-second revoke | A password login in the same second as a not-me revoke (or any revoke) got 401 `TOKEN_REVOKED`: `iat` is whole seconds and the compare is `<=`. | Every access and refresh token also carries `iat_ms` (int ms, from the token's final `iat`). One helper `token_issued_at_or_before(payload, revoked_at)` in `app/core/security.py` replaces all four compare sites (`deps.get_current_user`, `AuthService` refresh, `PinService.check_not_revoked`, `PinService.change_pin`): ms `<=` when `iat_ms` is present (same ms still revoked), whole-second `<=` for tokens minted before the deploy. Tokens without `iat` are now rejected everywhere (none are minted). PIN change stamps at full precision and dates its own new pair 1 ms later (the old whole-second stamp would let a token minted later in that second survive under the ms compare). |
| Rotation racing a revoke (found in the Opus review) | The ms compare made a real race reliable: `/auth/refresh`, `/auth/pin-login` or unlock checks the stamp, a revoke commits its stamp and runs `revoke_all`, then the rotation saves a new pair dated after the stamp, which would survive "sign out everywhere". The old second compare hid most of these by accident. | `revoked_since_rotation` (`app/services/token_store.py`): after `commit_rotation`, `db.refresh(user)` re-reads `tokens_revoked_at`; if it moved since the check, the new jti is revoked and the request fails with the path's existing invalid-token error. Sound because every revoker commits the stamp before `revoke_all`: a stamp the re-read misses was committed after the save, so the pair predates it and the compare revokes it. No row lock (would hold the user row across the argon2 PIN check). |

**Files.** `app/core/redis_keys.py` (`bio_pay_ok_key`; `bio_pay_block_key` removed, unbound key kept), `app/api/deps.py` (`require_pin_token`, access gate),
`app/services/biometric_service.py` (login, `_verify_with_key` check, enroll, unlock), `app/services/pin_service.py` (`_mark_bio_pay_ok`, `rotate_after_login`, `change_pin`),
`app/services/auth_service.py` (refresh), `app/core/security.py` (`iat_ms`, helper), `app/services/token_store.py` (`revoked_since_rotation`),
`app/api/v1/endpoints/biometric.py` (enroll reads the bearer claims), `scripts/capture_biometric_login.py` (`CAPTURE_ONLY=known-gaps`, no sleep after not-me).

**Verification.** TDD, RED first for each gap. New tests: `tests/core/test_token_issued_at_or_before.py` (10), `tests/api/test_subsecond_revocation.py`
(password change, password reset, PIN change, admin phone change, not-me: a token right after the revoke works, one before is dead; account deletion at
helper level because the user is deactivated; wiring tests for each compare site), `tests/services/test_rotation_revoke_race.py` (refresh, pin-login,
unlock, stamp injected between check and save, no timing), plus fail-closed and enrol cases in `test_biometric_pin_block_session.py` and
`test_biometric_login_endpoints.py`. Named files only locally (142 to 210 per set); CI runs the full suite. Opus review: 0 Critical, 1 Important (the
race, fixed in `d4e1c7e`). Live: `CAPTURE_ONLY=known-gaps` against uvicorn, Postgres 16, Redis 7 (captures 121 to 133): biometric session 403
`PIN_REQUIRED` with no Redis key, re-enrol with PIN in the same session, then biometric pay 200; not-me then an immediate password login and `/auth/me` 200.

**Operate / roll back.** Deploys with `develop`, no config. Prod flag is off, so no prod `bsid` sessions exist. Staging biometric sessions are asked for the
PIN once more (no marker yet); old `bio_pay_block:{uid}:{bsid}` keys expire within 30 days. Tokens minted before the deploy have no `iat_ms` and keep the
whole-second compare until they expire. The ms compare assumes the worker that stamps and the worker that mints share a clock (true on the single VPS;
across hosts, more than 1 ms of skew would let a pre-stamp token survive). Roll back by reverting the four commits; a revert puts the presence-based
block back, so staging sessions that have only a marker would pay without a PIN until their next sign in: revert only with the flag off.

**Follow-ups.**
- Unbound block residual stays open: binding the gate-routed follow-on session needs the OTP / PIN-setup flow to carry a `bsid` into the shared
  password-login issuance. Narrow path (biometric-enrolled user whose email or phone is unverified at sign-in time).
- `scripts/capture_credential_change_revocation.py` still sleeps 1.2 s before its post-revoke login (harmless, can go).
- A biometric session older than 30 days since its last PIN is asked for the PIN once more (by design of fail closed).
