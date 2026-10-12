# Session resilience (Phase 1) + token share & receipt — design

Date: 2026-10-03 · Status: approved by Adebayo (Phase 1 + share/receipt); Phase 2 to be specced separately.

## Problem

Users are sent back to the full phone + password login "at the slightest glitch". Root cause:
every error path deletes the local refresh token, and without it only password login is possible.
Separately, the electricity token **Share** button silently does nothing on iOS, and users want a
shareable receipt that carries the token.

## Core rule (UX)

**The app never navigates away from the cold-start PIN screen on its own.**

| Failure class | Examples | Behaviour |
|---|---|---|
| Transient | timeout, no connection, 5xx, 429, nginx HTML, unknown/unparseable code | Stay. Inline "Couldn't connect" + retry. Never counts as an attempt. Tokens kept. |
| Wrong PIN / locked | `INVALID_PIN`, `PIN_LOCKED` | Stay. Attempts left / live countdown. "Forgot PIN?" emphasised when locked. Tokens kept. |
| Definitively dead session | `INVALID_TOKEN`, `TOKEN_REVOKED`, `ACCOUNT_DISABLED`, `USER_NOT_FOUND`, `PIN_NOT_SET` | Keypad replaced by an explanation card ("For your security, please sign in again.") with ONE button. User taps when ready. Phone number kept for prefill. |
| `PIN_LOGIN_DISABLED` (ops kill switch) | 503 | Card: "PIN unlock is temporarily unavailable" + "Sign in with password" button. |

Rejected: a client-side "N failed attempts then go to login" counter. It would count network
failures (re-creating the bug for weak-signal users), duplicate the server's 5-try lockout, and
in the dead-session case leave users typing a correct PIN that can never work.

Mid-session (interceptor): only a refresh that returns a definitive-dead code clears the session.
The resulting redirect lands on login with phone prefilled and a reason banner.

## Mobile changes (timpbills)

- **A** `cold_start_pin_controller.dart` `_mapError`: classify per the table; `NETWORK_ERROR`,
  `INTERNAL_ERROR`, rate-limit and unknown codes become a transient result, not `SessionExpired`.
- **B** `auth_interceptor.dart` `_runRefresh`: return a tri-state (ok / dead / transient). Only
  `dead` clears the session; transient passes the original error through, tokens kept.
- **D** `_refreshing` poisoning: early return before first `await` lets `finally` run before
  `??=` assigns. Restructure so the in-flight future is always cleared after completion.
- **E** Only start a refresh on 401 whose `error.code` is `INVALID_TOKEN` (or no parseable code).
  `INVALID_PIN`, `PIN_TOKEN_REQUIRED`, `INVALID_PIN_TOKEN`, `UNAUTHORIZED` pass straight through.
- **G** Push-tap on cold start: wait for the session to load before routing; a stored session
  routes via the PIN screen (carrying the intended destination), never straight to login or past PIN.
- **H** `session_service.dart` read: retry transient secure-storage read errors (short backoff)
  before falling back to the existing purge-and-null behaviour (keeps the boot-hang fix).
- Persist last login phone (secure storage) on successful login/PIN unlock; do not wipe it on
  dead-session; "Not you? Switch" DOES wipe it. Login page prefills it and shows a reason banner
  when arriving from a dead session.
- `cable_status_page.dart` / `electricity_status_page.dart`: remove manual `go(login)` on 401;
  the interceptor + router own that.

## Backend changes (timpbills-backend)

- **C** Refresh rotation reuse interval: on rotation, cache `{new pair}` keyed by old jti for 60s.
  A replay of the old token within 60s returns the cached pair (idempotent) instead of
  `revoke_all`. Outside the window, replay detection behaves as today. Mint + save the new pair
  BEFORE revoking the old jti so a 500 mid-way cannot burn the token. Same for `/auth/pin-login`
  (PIN still verified on the replay).
- **F** Rate limiting: verify the real client IP reaches the app behind nginx → Docker (gunicorn
  `--forwarded-allow-ips` scoped safely); key `/auth/pin-login` limits by the refresh token's
  `sub` (fallback IP). 429 body must use the standard envelope so mobile sees `RATE_LIMITED`.
- Electricity purchase: copy `customer_name` from the 5-min per-user meter-validation cache into
  `tx.meta` (best-effort; absent on cache miss). Address deliberately NOT stored on the receipt.

## Share + receipt (timpbills)

- Share fix: pass `sharePositionOrigin` (button rect) at all 3 call sites (token, referral,
  receipt); replace silent `catch (_) {}` with a user-visible SnackBar.
- Electricity receipt image (PNG via existing `RepaintBoundary` path): token is the hero, then
  units, meter number, DisCo, customer name (if present), amount, date, reference, brand lockup.
  "Share receipt" on the electricity success screen and on transaction detail.
- Fix meta key mismatches: detail reads `meta['meter']` (backend: `meter_number`), title reads
  `meta['disco']` (backend: `service_id`). Show token + units on electricity transaction detail.

## Phase 2 (separate spec, not in this pass)

Biometric unlock (`local_auth`, opt-in, PIN fallback, backend biometric-unlock path) and SMS-code
login replacing password when the session is dead.
