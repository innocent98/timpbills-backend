# SOP: Showing the card details with a reveal token (virtual cards plan Task C7, 2026-12-10)

> Status: **built on `feature/cards-reveal`, held local** (stacked on
> `feature/cards-freeze`, C6, held with C4 and C5 for develop's head and the C2
> migration re-chain). Behind `cards_enabled` (off). Built against the FAKE Anchor card
> client. No migration.

## What shipped
- `POST /api/v1/cards/{id}/reveal` (headers: a PIN token minted in the last 60 seconds)
  answers `{reveal_token, expires_at, expires_in_seconds, details_url}` with
  `Cache-Control: no-store`. The app calls `GET details_url` with `Authorization: Bearer
  <reveal_token>` and gets the number, expiry, CVV and PIN straight from Anchor.
- New errors: 401 `PIN_TOKEN_STALE` (PIN token older than a minute, or already used to
  open the details), 429 `CARD_REVEAL_LIMIT` (more than 5 an hour).

## Why
Decision C7 and Review Focus 5: card numbers never touch our servers, which keeps
Timpbills out of PCI card data scope. A reveal token is a 5 minute key to the card's
details, so it is minted only after a user present check, only for the user's own usable
card, and never kept.

## How
`app/services/card_reveal_service.py`, `CardRevealService.reveal`, in order:
1. Flag on (403 `FEATURE_DISABLED`), the user's own card (404), not held for compliance and
   the account not limited (423 `CARD_UNAVAILABLE`, neutral), card `active` and not frozen
   by the user (409 `CARD_NOT_ACTIVE`). No database transaction is held across the
   Anchor call.
2. **Fresh check:** the PIN token's `iat_ms` (or `iat`) at most 60 seconds old. Both
   user present checks mint one: `POST /auth/pin/verify` and the biometric payment
   approval (`biometric_service.verify_for_payment`). The normal `require_pin_token`
   checks still apply first (scope `money-ops`, same user, the first payment after a
   biometric sign in needs the PIN).
3. **Quota check first:** `GET card_reveal_count:<user>`; already 5 → 429, before the
   PIN token is spent (a refused attempt leaves the token usable for a payment).
4. **One reveal per PIN token:** `SET NX card_reveal_pin:<sha256(jti)[:32]>` (6 minutes);
   taken already → 401 `PIN_TOKEN_STALE`. Two requests racing with one token: one wins.
5. **Count it:** `SET card_reveal_count:<user> 0 NX EX 3600`, then `INCR`. The window is
   created with its TTL in one command, so a crash can never leave a counter without
   one. Above 5 (a race) → undo and 429. The route also carries a slowapi `10/hour` limit.
6. `create_reveal_token` at Anchor. Any `AnchorError` → undo (decrement the count, delete
   the spent marker) and 503 `CARD_PROVIDER_UNAVAILABLE`, logged with the error type and
   status only. A failed attempt never uses up the quota.
7. **Re-check after the mint:** the card is read again; if it was frozen, held or closed
   while Anchor was answering, the token is dropped and the matching error is answered.
8. `RevealToken.token` is a `SecretStr`; its value is read once, into the answer.
   `details_url` comes from the client (`ANCHOR_CARDS_BASE_URL`, else `ANCHOR_BASE_URL`,
   plus `/api/v1/cards/details`).

**Decisions and tradeoffs:**
- **The fresh check uses the existing PIN token, not a `{pin}` body** (the plan's table
  said `{pin}` or a biometric assertion). Both PIN entry and biometric approval already
  mint a PIN token through the existing, rate limited, lockout protected flows; a second
  PIN path would duplicate the lockout. Freshness (60 s) plus one use per token gives the
  same guarantee as a PIN in the body.
- **The flag gates reveal.** With `cards_enabled` off a holder can still see, freeze and
  empty the card, but not open its details (rollback should stop new exposure).
- **No audit row per reveal** beyond the `card_reveal_issued card=<id> user=<id>` log line
  (ids only). Admin visibility of reveals can come with C8 if wanted.

## What's involved
| Area | Files |
|---|---|
| Service | `app/services/card_reveal_service.py` (new), `app/services/card_errors.py` (`CardRevealStalePin`, `CardRevealLimit`) |
| API | `app/api/v1/endpoints/cards.py` (`reveal_card`, `_NO_STORE`) |
| Tests | `tests/services/test_card_reveal.py` (10), `tests/api/test_cards.py` (+2) |
| Captures | `docs/captures/cards/70` to `74`, `scripts/capture_cards.py` phase K (the reveal token is redacted to a placeholder; `cache-control` is recorded) |

## Verification
- Plan tests: `test_reveal_requires_fresh_pin_or_biometric`, `test_reveal_only_own_active_card`,
  `test_reveal_token_not_stored_or_logged` (loguru sink, caplog, every table, every Redis
  key), `test_reveal_rate_limited`, `test_frozen_card_cannot_reveal`,
  `test_details_url_from_settings`, plus flag off and Anchor down. Review fixes: the
  counter always has a TTL, failed attempts do not use the quota, a freeze during the
  Anchor call drops the token. API: no-store header, one reveal per PIN token, PIN
  required, another user's card 404, flag off 403.
- Opus review (feature-dev:code-reviewer): no high or medium findings; 3 lows (counter
  TTL, quota used by failed attempts, freeze racing the mint) fixed in `f56b5f7c`, each
  with a test.
- Live captures 70 to 74 (fake card client): 200 with `cache-control: no-store`, 401
  stale, 401 required, 409 frozen, 404 another user's card.
- Local checks: ruff check and format on touched files; `test_card_reveal.py`,
  `test_card_freeze.py`, `tests/api/test_cards.py` 62 passed.

## Operate / roll back
- Set `ANCHOR_CARDS_BASE_URL` to Anchor's details host (`apiv2`) once Anchor confirms it.
- Roll back: revert the commit. Nothing is stored.

## Follow-ups
- Anchor question A8: may the app call the details host directly with a token we mint?
  Until answered, this is built as the plan's default.
- C9 (mobile): hold the details in memory only, hide them after 60 seconds or on
  backgrounding, secure flag on the screen, never log the token or the details.
